"""Генератор квізів: перетворення квіза в JSON для редактора й назад і перевірка завантажених файлів."""
import re
import shutil
import uuid
from pathlib import Path

from django.conf import settings
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Sum
from PIL import Image, UnidentifiedImageError

from .game import GameError
from .media_links import fetch, fetch_limit, is_youtube, media_url, youtube_url
from .models import FinalQuestion, MediaUpload, Question, Round, Tag, Theme
from .mp4 import fix_recorded_mp4

MAX_TAGS = 5
MAX_ROUNDS = 20
MAX_THEMES = 50
MAX_QUESTIONS = 50
MAX_POINTS = 1_000_000
MEDIA_PATH = re.compile(r'^questions/[a-f0-9]{32}\.(png|jpg|webp|gif|mp4|webm|mp3|m4a|ogg|wav|flac)$')
IMAGE_EXTENSIONS = {'PNG': 'png', 'JPEG': 'jpg', 'WEBP': 'webp', 'GIF': 'gif'}


def _text(value, limit):
    return str(value if value is not None else '')[:limit]


def _points(value):
    try:
        points = int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(-MAX_POINTS, min(MAX_POINTS, points))


def _list(value, limit):
    return value[:limit] if isinstance(value, list) else []


def quiz_to_json(quiz):
    return {
        'id': quiz.pk,
        'title': quiz.title,
        'isPublic': quiz.is_public,
        'tags': [tag.slug for tag in quiz.tags.all()],
        'allTags': [{'slug': tag.slug, 'name': tag.name} for tag in Tag.objects.all()],
        'maxTags': MAX_TAGS,
        'rounds': [
            {
                'name': round_.name,
                'themes': [
                    {
                        'name': theme.name,
                        'questions': [
                            {
                                'points': question.points,
                                'kind': question.kind,
                                'text': question.text,
                                'answer': question.answer,
                                'media': question.media.name,
                                'mediaUrl': media_url(question.media),
                                'answerMedia': question.answer_media.name,
                                'answerMediaUrl': media_url(question.answer_media),
                                'gift': question.is_gift,
                            }
                            for question in theme.questions.all()
                        ],
                    }
                    for theme in round_.themes.all()
                ],
            }
            for round_ in quiz.rounds.prefetch_related('themes__questions')
        ],
        'final': _final_to_json(quiz),
    }


def _final_to_json(quiz):
    final = FinalQuestion.objects.filter(quiz=quiz).first()
    if final is None:
        return None
    return {
        'theme': final.theme,
        'kind': final.kind,
        'text': final.text,
        'answer': final.answer,
        'media': final.media.name,
        'mediaUrl': media_url(final.media),
        'answerMedia': final.answer_media.name,
        'answerMediaUrl': media_url(final.answer_media),
    }


def _media_path(value):
    return value if isinstance(value, str) and (MEDIA_PATH.match(value) or is_youtube(value)) else ''


def _clean_question(data):
    data = data if isinstance(data, dict) else {}
    kinds = {value for value, _ in Question.KINDS}
    kind = data.get('kind') if data.get('kind') in kinds else Question.TEXT
    media = _media_path(data.get('media'))
    if kind == Question.IMAGE and is_youtube(media):
        media = ''
    return {
        'points': _points(data.get('points')),
        'kind': kind,
        'text': _text(data.get('text'), 2000),
        'answer': _text(data.get('answer'), 1000),
        'media': media if kind != Question.TEXT else '',
        'answer_media': _media_path(data.get('answerMedia')),
    }


def _is_gift(data):
    return isinstance(data, dict) and data.get('gift') is True


@transaction.atomic
def save_quiz(quiz, data):
    """Редактор надсилає квіз цілком, тому раунди, теми й питання замінюються разом."""
    if not isinstance(data, dict):
        raise GameError('Некоректні дані квіза')
    quiz.title = _text(data.get('title'), 120).strip()
    if isinstance(data.get('isPublic'), bool):
        quiz.is_public = data['isPublic']
    quiz.save()
    if isinstance(data.get('tags'), list):
        slugs = [slug for slug in data['tags'] if isinstance(slug, str)][:MAX_TAGS]
        quiz.tags.set(Tag.objects.filter(slug__in=slugs))
    quiz.rounds.all().delete()
    for r, round_data in enumerate(_list(data.get('rounds'), MAX_ROUNDS)):
        round_data = round_data if isinstance(round_data, dict) else {}
        round_ = Round.objects.create(quiz=quiz, name=_text(round_data.get('name'), 120), order=r)
        for t, theme_data in enumerate(_list(round_data.get('themes'), MAX_THEMES)):
            theme_data = theme_data if isinstance(theme_data, dict) else {}
            theme = Theme.objects.create(round=round_, name=_text(theme_data.get('name'), 120), order=t)
            Question.objects.bulk_create([
                Question(theme=theme, order=q, is_gift=_is_gift(question), **_clean_question(question))
                for q, question in enumerate(_list(theme_data.get('questions'), MAX_QUESTIONS))
            ])
    # Старий редактор поля final не надсилає: тоді супер питання лишається як було
    if 'final' in data:
        FinalQuestion.objects.filter(quiz=quiz).delete()
        if isinstance(data['final'], dict):
            fields = _clean_question(data['final'])
            del fields['points']
            FinalQuestion.objects.create(quiz=quiz, theme=_text(data['final'].get('theme'), 120), **fields)
    return quiz


def new_round_data(name='Раунд 1'):
    return {
        'name': name,
        'themes': [{'name': '', 'questions': [{'points': p, 'kind': 'text'} for p in (100, 200, 300, 400, 500)]}],
    }


def _image_extension(upload):
    try:
        image = Image.open(upload)
        image.verify()
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError):
        raise GameError('Файл не є картинкою', 415)
    finally:
        upload.seek(0)
    extension = IMAGE_EXTENSIONS.get(image.format)
    if not extension:
        raise GameError('Підтримуються картинки PNG, JPG, WEBP і GIF', 415)
    return extension


def _video_extension(upload):
    head = upload.read(12)
    upload.seek(0)
    if head[4:8] == b'ftyp':
        return 'mp4'
    if head[:4] == b'\x1a\x45\xdf\xa3':
        return 'webm'
    raise GameError('Підтримується відео MP4 і WEBM', 415)


def _audio_extension(upload):
    head = upload.read(12)
    upload.seek(0)
    if head[:3] == b'ID3' or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return 'mp3'
    if head[4:8] == b'ftyp':
        return 'm4a'
    if head[:4] == b'OggS':
        return 'ogg'
    if head[:4] == b'RIFF' and head[8:12] == b'WAVE':
        return 'wav'
    if head[:4] == b'fLaC':
        return 'flac'
    raise GameError('Підтримується звук MP3, M4A, OGG, WAV і FLAC', 415)


def _check_free_space(upload, user):
    used = MediaUpload.objects.filter(owner=user).aggregate(total=Sum('size'))['total'] or 0
    if used + upload.size > settings.USER_UPLOAD_QUOTA_MB * 1024 * 1024:
        raise GameError(f'Вичерпано місце для файлів: {settings.USER_UPLOAD_QUOTA_MB} МБ на користувача', 413)
    # Захист від багатьох акаунтів одразу: диск компʼютера не має заповнитися повністю
    free = shutil.disk_usage(settings.DATA_DIR).free
    if free - upload.size < settings.UPLOAD_MIN_FREE_DISK_MB * 1024 * 1024:
        raise GameError('На сервері закінчується місце, завантаження тимчасово вимкнено', 507)


def save_upload(upload, kind, user):
    if kind == Question.IMAGE:
        limit = settings.QUESTION_IMAGE_MAX_MB
        extension = _image_extension(upload)
    elif kind == Question.VIDEO:
        limit = settings.QUESTION_VIDEO_MAX_MB
        extension = _video_extension(upload)
    elif kind == Question.AUDIO:
        limit = settings.QUESTION_AUDIO_MAX_MB
        extension = _audio_extension(upload)
    else:
        raise GameError('Невідомий тип файлу')
    if upload.size > limit * 1024 * 1024:
        raise GameError(f'Файл більший за {limit} МБ', 413)
    _check_free_space(upload, user)
    # Розширення визначає вміст файлу, а не імʼя від користувача
    path = default_storage.save(f'questions/{uuid.uuid4().hex}.{extension}', upload)
    if extension in ('mp4', 'm4a'):
        with default_storage.open(path, 'r+b') as file:
            fix_recorded_mp4(file)
    MediaUpload.objects.create(owner=user, path=Path(path).as_posix(), size=upload.size)
    return {'media': Path(path).as_posix(), 'mediaUrl': default_storage.url(path)}


def import_media(url, kind, user):
    """Картинку чи звук за посиланням копіює до нас, щоб гра не залежала від чужого сайту. YouTube лишає посиланням."""
    if not isinstance(url, str):
        raise GameError('Некоректне посилання на файл')
    link = youtube_url(url)
    if link and kind != Question.IMAGE:
        return {'media': link, 'mediaUrl': link}
    if kind == Question.VIDEO:
        raise GameError('Це не посилання на відео YouTube')
    with fetch(url, fetch_limit(kind)) as upload:
        return save_upload(upload, kind, user)
