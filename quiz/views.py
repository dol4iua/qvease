import json
import mimetypes
import re
from datetime import timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import urlencode

from allauth.socialaccount.models import SocialAccount
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.hashers import check_password
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import FileResponse, Http404, HttpResponse, HttpResponseNotAllowed, JsonResponse, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils._os import safe_join
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import buzzinga, editor, rooms
from .forms import ProfileForm, RoomForm
from .game import GameError
from .login_throttle import client_address
from .models import GameRoom, Profile, Question, Quiz, Tag, nickname_of

CATALOG_PAGE_SIZE = 24
HOME_GAMES = 5
# Покинуті публічні кімнати зникають зі списку, а не висять там назавжди
PUBLIC_GAME_TTL = timedelta(hours=12)
MAX_SEARCH_LENGTH = 100
JOIN_MAX_FAILURES = 10
JOIN_LOCK_SECONDS = 10 * 60
SIGNUP_MAX_PER_HOUR = 10
SIGNUP_WINDOW_SECONDS = 60 * 60
STREAM_CHUNK = 256 * 1024
# Обмеження довжини: число з тисяч цифр Python відмовляється перетворювати, і запит падав би з помилкою 500
RANGE_HEADER = re.compile(r'^bytes=(\d{0,18})-(\d{0,18})$')
# Типи звуку задано явно: Windows бере їх із реєстру, а там вони бувають іншими або відсутніми
AUDIO_TYPES = {'.mp3': 'audio/mpeg', '.m4a': 'audio/mp4', '.ogg': 'audio/ogg', '.wav': 'audio/wav',
               '.flac': 'audio/flac'}


def json_errors(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except GameError as err:
            return JsonResponse({'error': err.message}, status=err.status)
    return wrapper


def post_only(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if request.method != 'POST':
            return HttpResponseNotAllowed(['POST'])
        return view(request, *args, **kwargs)
    return wrapper


def api_login_required(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            raise GameError('Спочатку увійди', 401)
        return view(request, *args, **kwargs)
    return wrapper


def read_json(request):
    try:
        data = json.loads(request.body)
    except ValueError:
        raise GameError('Некоректний JSON')
    if not isinstance(data, dict):
        raise GameError('Некоректний JSON')
    return data


# Сторінки сайту

def _with_counts(queryset):
    # Рахуємо лише заповнені питання: порожні комірки в гру не потрапляють
    prefix = 'rounds__themes__questions__'
    filled = (
        Q(**{f'{prefix}kind': Question.TEXT, f'{prefix}text__regex': r'\S'})
        | (~Q(**{f'{prefix}kind': Question.TEXT}) & ~Q(**{f'{prefix}media': ''}))
    )
    return queryset.annotate(
        num_rounds=Count('rounds', distinct=True),
        num_questions=Count('rounds__themes__questions', filter=filled, distinct=True),
    ).order_by('-updated_at', '-pk')  # Запит із підрахунками не бере порядок із моделі


def _public_games():
    return GameRoom.objects.filter(
        is_public=True, state__finished=False, updated_at__gte=timezone.now() - PUBLIC_GAME_TTL,
    ).select_related('host__profile').order_by('-updated_at')


def _game_card(record):
    players = len(record.state.get('players', []))
    max_players = record.state.get('max_players')
    return {
        'code': record.code,
        'title': record.state.get('title', ''),
        'host': nickname_of(record.host),
        'players': players,
        'max_players': max_players,
        'full': players >= max_players,
    }


def home(request):
    active_tag = request.GET.get('tag', '')
    query = request.GET.get('q', '').strip()[:MAX_SEARCH_LENGTH]
    everything = _with_counts(
        Quiz.objects.filter(Q(is_public=True) | Q(author__isnull=True)).exclude(title='')
    ).filter(num_questions__gt=0).select_related('author__profile').prefetch_related('tags')
    catalog = everything
    if active_tag:
        catalog = catalog.filter(tags__slug=active_tag)
    if query:
        # iregex, бо в SQLite icontains не враховує регістр лише для латиниці
        pattern = re.escape(query.lstrip('#'))
        catalog = catalog.filter(
            Q(title__iregex=pattern) | Q(tags__name__iregex=pattern)
            | Q(author__username__iregex=pattern) | Q(author__profile__nickname__iregex=pattern)
        ).distinct()
    filters = {key: value for key, value in (('q', query), ('tag', active_tag)) if value}
    return render(request, 'quiz/home.html', {
        'tags': Tag.objects.all(),
        'active_tag': active_tag,
        'query': query,
        'base_query': urlencode(filters),
        'total_quizzes': everything.count(),
        'page': Paginator(catalog, CATALOG_PAGE_SIZE).get_page(request.GET.get('page')),
        'games': [_game_card(record) for record in _public_games()[:HOME_GAMES]],
    })


def public_games(request):
    page = Paginator(_public_games(), CATALOG_PAGE_SIZE).get_page(request.GET.get('page'))
    return render(request, 'quiz/public_games.html', {
        'page': page,
        'games': [_game_card(record) for record in page],
    })


def signup(request):
    if not settings.REGISTRATION_OPEN:
        raise Http404
    form = UserCreationForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        key = f'signups:{client_address(request)}'
        if cache.get(key, 0) >= SIGNUP_MAX_PER_HOUR:
            form.add_error(None, 'Забагато нових акаунтів з цієї адреси. Спробуй пізніше')
        else:
            cache.add(key, 0, SIGNUP_WINDOW_SECONDS)
            cache.incr(key)
            login(request, form.save(), backend=settings.AUTHENTICATION_BACKENDS[0])
            return redirect('profile')
    return render(request, 'registration/signup.html', {'form': form})


@login_required
def profile(request):
    record, _ = Profile.objects.get_or_create(user=request.user)
    # Посилання на Twitch лише з підключеного акаунта, щоб ніхто не видав себе за чужого стрімера
    twitch = SocialAccount.objects.filter(user=request.user, provider='twitch').first()
    login_name = twitch.extra_data.get('login') if twitch else ''
    twitch_url = f'https://twitch.tv/{login_name}' if login_name else ''
    if record.twitch != twitch_url:
        record.twitch = twitch_url
        record.save(update_fields=['twitch'])
    form = ProfileForm(request.POST or None, instance=record)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Профіль збережено')
        return redirect('profile')
    return render(request, 'quiz/profile.html', {
        'form': form,
        'twitch_url': twitch_url,
        'twitch_enabled': 'twitch' in settings.SOCIALACCOUNT_PROVIDERS,
        'own': _with_counts(Quiz.objects.filter(author=request.user)).prefetch_related('tags'),
    })


@login_required
@require_POST
def quiz_new(request):
    # Разом: якщо наповнити квіз не вдасться, у профілі не лишиться порожній запис
    with transaction.atomic():
        quiz = Quiz.objects.create(author=request.user)
        editor.save_quiz(quiz, {'title': '', 'rounds': [editor.new_round_data()]})
    # За ?new редактор показує кнопку «Створити квіз», а не «Зберегти»
    return redirect(f"{reverse('quiz_edit', args=[quiz.pk])}?new=1")


@login_required
def quiz_edit(request, pk):
    get_object_or_404(Quiz, pk=pk, author=request.user)
    return render(request, 'quiz/editor.html')


@login_required
@require_POST
def quiz_visibility(request, pk):
    quiz = get_object_or_404(Quiz, pk=pk, author=request.user)
    quiz.is_public = request.POST.get('is_public') == '1'
    # Без updated_at: перемикач не є зміною квіза, тож рядок лишається на своєму місці
    quiz.save(update_fields=['is_public'])
    return redirect('profile')


@login_required
@require_POST
def quiz_delete(request, pk):
    get_object_or_404(Quiz, pk=pk, author=request.user).delete()
    return redirect('profile')


@login_required
def room_new(request, pk):
    available = Quiz.objects.filter(Q(author=request.user) | Q(author__isnull=True) | Q(is_public=True))
    quiz = get_object_or_404(available, pk=pk)
    active = rooms.active_code(request.user.pk)
    if active:
        messages.error(request, rooms.one_room_error(active).message)
        return redirect('my_rooms')
    form = RoomForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            code = rooms.create(
                quiz, request.user,
                password=form.cleaned_data['password'],
                max_players=form.cleaned_data['max_players'],
                speed=form.cleaned_data['speed'],
                is_public=form.cleaned_data['is_public'],
                answer_seconds=form.cleaned_data['answer_seconds'],
            )
        except GameError as err:
            form.add_error(None, err.message)
        else:
            return redirect('host', code)
    return render(request, 'quiz/room_new.html', {'quiz': quiz, 'form': form})


@login_required
def my_rooms(request):
    records = GameRoom.objects.filter(host=request.user)
    return render(request, 'quiz/rooms.html', {
        'rooms': [
            {
                'code': record.code,
                'title': record.state.get('title', ''),
                'players': len(record.state.get('players', [])),
                'max_players': record.state.get('max_players'),
                'finished': record.state.get('finished'),
                'is_public': record.is_public,
                'created_at': record.created_at,
            }
            for record in records
        ],
    })


@login_required
@require_POST
def room_delete(request, code):
    rooms.delete(get_object_or_404(GameRoom, code=code, host=request.user))
    messages.success(request, f'Кімнату {code} видалено')
    return redirect('my_rooms')


def host_page(request, code):
    record = get_object_or_404(GameRoom, code=code.upper())
    # Ведучий міг надіслати адресу зі свого екрана: іншим вона веде у вхід для гравців
    if record.host_id != request.user.pk:
        return redirect('play', record.code)
    return render(request, 'quiz/game.html')


def play_page(request, code):
    record = get_object_or_404(GameRoom, code=code.upper())
    if record.host_id == request.user.pk:
        return redirect('host', record.code)
    return render(request, 'quiz/game.html')


# API генератора

def _own_quiz(request, pk):
    quiz = Quiz.objects.filter(pk=pk, author=request.user).first()
    if quiz is None:
        raise GameError('Квіз не знайдено', 404)
    return quiz


@json_errors
@api_login_required
def quiz_buzzinga(request, pk):
    """GET — квіз у таблиці Buzzinga, POST — прочитати її таблицю. Квіз змінює вже редактор, коли скопіює файли."""
    quiz = _own_quiz(request, pk)
    if request.method == 'GET':
        table, notes = buzzinga.export(quiz, request.build_absolute_uri)
        return JsonResponse({'csv': table, 'notes': notes})
    if request.method == 'POST':
        upload = request.FILES.get('file')
        if upload is None:
            raise GameError('Файл не передано')
        if upload.size > buzzinga.MAX_CSV_MB * 1024 * 1024:
            raise GameError(f'Таблиця більша за {buzzinga.MAX_CSV_MB} МБ', 413)
        return JsonResponse(buzzinga.parse(upload.read(), request.build_absolute_uri(settings.MEDIA_URL)))
    return HttpResponseNotAllowed(['GET', 'POST'])


@json_errors
@api_login_required
def quiz_api(request, pk):
    quiz = _own_quiz(request, pk)
    if request.method == 'GET':
        return JsonResponse(editor.quiz_to_json(quiz))
    if request.method == 'PUT':
        editor.save_quiz(quiz, read_json(request))
        return JsonResponse({'ok': True})
    return HttpResponseNotAllowed(['GET', 'PUT'])


@post_only
@json_errors
@api_login_required
def upload_media(request):
    upload = request.FILES.get('file')
    if upload is None:
        raise GameError('Файл не передано')
    return JsonResponse(editor.save_upload(upload, request.POST.get('kind'), request.user), status=201)


@post_only
@json_errors
@api_login_required
def import_media(request):
    data = read_json(request)
    return JsonResponse(editor.import_media(data.get('url'), data.get('kind'), request.user), status=201)


def _ranged_file(file, start, length):
    try:
        file.seek(start)
        left = length
        while left > 0:
            chunk = file.read(min(STREAM_CHUNK, left))
            if not chunk:
                return
            left -= len(chunk)
            yield chunk
    finally:
        file.close()


def media(request, path):
    """Роздача файлів питань. Запити частинами (Range) потрібні браузеру, щоб перемотувати відео."""
    if request.method not in ('GET', 'HEAD'):
        return HttpResponseNotAllowed(['GET', 'HEAD'])
    full_path = safe_join(settings.MEDIA_ROOT, path)
    try:
        file = open(full_path, 'rb')
    except OSError:
        raise Http404
    size = file.seek(0, 2)
    file.seek(0)
    content_type = AUDIO_TYPES.get(Path(path).suffix) or mimetypes.guess_type(path)[0] or 'application/octet-stream'

    header = request.headers.get('Range')
    match = RANGE_HEADER.match(header) if header else None
    if not match or match.groups() == ('', ''):
        response = FileResponse(file, content_type=content_type)
        response['Accept-Ranges'] = 'bytes'
        return response

    first, last = match.groups()
    if first:
        start = int(first)
        end = min(int(last), size - 1) if last else size - 1
    else:
        start = max(size - int(last), 0)
        end = size - 1
    if start > end or start >= size:
        file.close()
        response = HttpResponse(status=416)
        response['Content-Range'] = f'bytes */{size}'
        return response

    length = end - start + 1
    response = StreamingHttpResponse(_ranged_file(file, start, length), status=206, content_type=content_type)
    response['Content-Length'] = str(length)
    response['Content-Range'] = f'bytes {start}-{end}/{size}'
    response['Accept-Ranges'] = 'bytes'
    return response


# API гри

def _join_key(request, code):
    return f'room_join_failures:{code}:{client_address(request)}'


# join, buzz і player-chat захищені паролем кімнати або токеном гравця, а не сесією, тому CSRF тут не потрібен
# і вони працюють через тунель без куки
@csrf_exempt
@post_only
@json_errors
def join(request, code):
    code = code.upper()
    data = read_json(request)
    record = GameRoom.objects.filter(code=code).first()
    if record is None:
        raise GameError('Кімнату не знайдено', 404)
    user = request.user if request.user.is_authenticated else None
    if user and record.host_id == user.pk:
        raise GameError('Ти ведучий цієї кімнати', 409)

    # Зареєстрований гравець, який уже в кімнаті, повертається без пароля
    returning = user is not None and rooms.has_user(code, user.pk)
    if not record.is_public and not returning:
        key = _join_key(request, code)
        if cache.get(key, 0) >= JOIN_MAX_FAILURES:
            raise GameError('Забагато невдалих спроб. Спробуй за кілька хвилин', 429)
        if not check_password(str(data.get('password') or ''), record.password):
            cache.add(key, 0, JOIN_LOCK_SECONDS)
            cache.incr(key)
            raise GameError('Неправильний пароль кімнати', 403)
        cache.delete(key)
    # Зареєстрований гравець завжди грає під ніком із профілю
    name = nickname_of(user) if user else data.get('name')
    return JsonResponse(rooms.join(code, name, user_id=user.pk if user else None), status=201)


@json_errors
def join_info(request, code):
    code = code.upper()
    record = GameRoom.objects.filter(code=code).first()
    if record is None:
        raise GameError('Кімнату не знайдено', 404)
    user = request.user if request.user.is_authenticated else None
    return JsonResponse({
        'title': record.state.get('title', ''),
        'hasPassword': not record.is_public,
        'players': len(record.state.get('players', [])),
        'maxPlayers': record.state.get('max_players'),
        'nickname': nickname_of(user) if user else None,
        'returning': user is not None and rooms.has_user(code, user.pk),
    })


@csrf_exempt
@post_only
@json_errors
def buzz(request, code):
    data = read_json(request)
    rooms.buzz(code, data.get('token'), client_time=data.get('pressedAt'), reaction_ms=data.get('reactionMs'))
    return JsonResponse({'ok': True})


@csrf_exempt
@post_only
@json_errors
def pong(request, code):
    data = read_json(request)
    rooms.pong(code, data.get('token'), data.get('nonce'), client_time=data.get('clientTime'))
    return JsonResponse({'ok': True})


@csrf_exempt
@post_only
@json_errors
def loaded(request, code):
    data = read_json(request)
    rooms.loaded(code, data.get('token'), data.get('key'))
    return JsonResponse({'ok': True})


@csrf_exempt
@post_only
@json_errors
def final_bet(request, code):
    data = read_json(request)
    rooms.final_bet(code, data.get('token'), data.get('bet'))
    return JsonResponse({'ok': True})


@csrf_exempt
@post_only
@json_errors
def final_answer(request, code):
    data = read_json(request)
    rooms.final_answer(code, data.get('token'), data.get('answer'))
    return JsonResponse({'ok': True})


@csrf_exempt
@post_only
@json_errors
def gift_choose(request, code):
    data = read_json(request)
    rooms.gift_choose(code, data.get('token'), data.get('playerId'))
    return JsonResponse({'ok': True})


@csrf_exempt
@post_only
@json_errors
def gift_bet(request, code):
    data = read_json(request)
    rooms.gift_bet(code, data.get('token'), data.get('double'))
    return JsonResponse({'ok': True})


@csrf_exempt
@post_only
@json_errors
def player_chat(request, code):
    data = read_json(request)
    rooms.player_chat(code, data.get('token'), data.get('text'))
    return JsonResponse({'ok': True})


@post_only
@json_errors
def host_action(request, code):
    if not rooms.is_host(code, request.user):
        raise GameError('Немає доступу', 403)
    data = read_json(request)
    if data.get('type') == 'chat':
        rooms.host_chat(code, data.get('text'))
    else:
        rooms.host_action(code, data)
    return JsonResponse({'ok': True})


@json_errors
def events(request, code):
    token = request.GET.get('token')
    # Токен гравця має перевагу: так ведучий може відкрити вигляд гравця в тому самому браузері
    as_host = not token and rooms.is_host(code, request.user)
    room_code, player = rooms.resolve_stream(code, token, as_host)
    address = client_address(request)
    if not rooms.stream_allowed(address):
        # Статус 200 зі вказівкою повторити: на помилку браузер здається назавжди й показує «Гру завершено»
        return HttpResponse(f'retry: {rooms.STREAM_RETRY_MS}\n\n', content_type='text/event-stream; charset=utf-8')
    response = StreamingHttpResponse(rooms.stream(room_code, player, address),
                                     content_type='text/event-stream; charset=utf-8')
    response['Cache-Control'] = 'no-store'
    response['X-Accel-Buffering'] = 'no'
    return response


@json_errors
def player_history(request, code, player_id):
    if not rooms.is_host(code, request.user):
        raise GameError('Немає доступу', 403)
    return JsonResponse({'history': rooms.player_history(code, player_id)})


@json_errors
def info(request, code):
    if not rooms.is_host(code, request.user):
        raise GameError('Немає доступу', 403)
    port = request.get_port()
    # run_dev слухає лише цей компʼютер, тому мережевих адрес у режимі розробки немає
    lan = [] if settings.DEBUG else [f'http://{address}:{port}' for address in settings.LAN_ADDRESSES]
    return JsonResponse({'lan': lan})
