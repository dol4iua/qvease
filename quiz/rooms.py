"""
Кімнати гри під час роботи живуть у памʼяті одного процесу: кожне натискання кнопки йде під одним замком,
тому відповідати завжди буде лише один гравець. Після кожної зміни стан записується в базу, тож гра переживає
перезапуск. Запускати сервер потрібно одним процесом (manage.py serve).
"""
import json
import secrets
import threading
import time
from dataclasses import dataclass, field

from django.contrib.auth.hashers import make_password
from django.utils import timezone

from . import game
from .game import GameError
from .models import FinalQuestion, GameRoom

IDLE_EVICT_SECONDS = 12 * 60 * 60
PING_SECONDS = 10
MIN_TICK_SECONDS = 0.1
LATENCY_PROBE_SECONDS = 5
# Одразу після входу браузер ще малює сторінку, і замір показав би час малювання, а не пінг
LATENCY_FIRST_PROBE_SECONDS = 1
# Кожен потік тримає один із 128 потоків сервера: решта лишається для натискань і сторінок
MAX_STREAMS = 100
MAX_STREAMS_PER_ADDRESS = 20
STREAM_RETRY_MS = 5000


@dataclass
class _Entry:
    room: game.Room
    host_id: int
    version: int = 0
    last_active: float = 0.0
    streams: int = 0
    # Заміри пінгу, на які гравець ще не відповів: {id гравця: (мітка, час відправки, час сервера)}
    probes: dict = field(default_factory=dict)


_entries = {}
_changed = threading.Condition()
_streams_by_address = {}


def _load(code):
    code = str(code).upper()
    entry = _entries.get(code)
    if entry is None:
        record = GameRoom.objects.filter(code=code).first()
        if record is None:
            raise GameError('Кімнату не знайдено', 404)
        entry = _Entry(room=game.from_state(record.state), host_id=record.host_id)
        _entries[code] = entry
    entry.last_active = time.monotonic()
    return entry


def _commit(entry):
    GameRoom.objects.filter(code=entry.room.code).update(state=game.to_state(entry.room), updated_at=timezone.now())
    entry.version += 1
    _changed.notify_all()


def _settle_due(entry, force=False):
    now = time.time()
    settled = game.settle_buzz(entry.room, now, force=force)
    if game.advance(entry.room, now) or settled:
        _commit(entry)


def _evict_idle():
    now = time.monotonic()
    for code, entry in list(_entries.items()):
        if not entry.streams and now - entry.last_active > IDLE_EVICT_SECONDS:
            del _entries[code]


def quiz_snapshot(quiz):
    return [
        {
            'name': round_.name or f'Раунд {index}',
            'themes': [
                {
                    'name': theme.name,
                    'questions': [
                        {
                            'points': question.points,
                            'kind': question.kind,
                            'text': question.text,
                            'answer': question.answer,
                            'media': question.media.url if question.media else '',
                            'answer_media': question.answer_media.url if question.answer_media else '',
                            'gift': question.is_gift,
                        }
                        for question in theme.questions.all()
                    ],
                }
                for theme in round_.themes.all()
            ],
        }
        for index, round_ in enumerate(quiz.rounds.prefetch_related('themes__questions'), start=1)
    ]


def final_snapshot(quiz):
    final = FinalQuestion.objects.filter(quiz=quiz).first()
    if final is None:
        return None
    return {
        'theme': final.theme,
        'kind': final.kind,
        'text': final.text,
        'answer': final.answer,
        'media': final.media.url if final.media else '',
        'answer_media': final.answer_media.url if final.answer_media else '',
    }


def active_code(host_id):
    """Код незавершеної кімнати цього ведучого. Завершена кімната місця не займає."""
    record = GameRoom.objects.filter(host_id=host_id, state__finished=False).first()
    return record.code if record else None


def one_room_error(code):
    return GameError(f'У тебе вже є відкрита кімната {code}. Заверши або видали її, щоб відкрити іншу.', 409)


def create(quiz, host, password, max_players, speed, is_public=False, answer_seconds=game.DEFAULT_ANSWER_SECONDS):
    rounds = quiz_snapshot(quiz)
    hashed = '' if is_public else make_password(password)
    with _changed:
        # Під замком: два одночасні запити не створять дві кімнати
        active = active_code(host.pk)
        if active:
            raise one_room_error(active)
        _evict_idle()
        code = game.generate_code(lambda c: c in _entries or GameRoom.objects.filter(code=c).exists())
        room = game.create_room(quiz.title or 'Квіз', rounds, code, max_players=max_players, speed=speed,
                                is_public=is_public, answer_seconds=answer_seconds, final=final_snapshot(quiz))
        GameRoom.objects.create(code=code, quiz=quiz, host=host, password=hashed, is_public=is_public,
                                state=game.to_state(room))
    return code


def delete(record):
    with _changed:
        _entries.pop(record.code, None)
        record.delete()
        _changed.notify_all()


def is_host(code, user):
    if not user.is_authenticated:
        return False
    with _changed:
        return _load(code).host_id == user.pk


def has_user(code, user_id):
    with _changed:
        return game.find_by_user(_load(code).room, user_id) is not None


def join(code, name, user_id=None):
    with _changed:
        entry = _load(code)
        player = game.find_by_user(entry.room, user_id) if user_id else None
        if player is None:
            player = game.add_player(entry.room, name, user_id=user_id)
            _commit(entry)
        return {'code': entry.room.code, 'token': player.token}


def _player_entry(code, token):
    entry = _load(code)
    player = game.find_by_token(entry.room, token)
    if player is None:
        raise GameError('Немає доступу', 403)
    return entry, player


def buzz(code, token, client_time=None, reaction_ms=None):
    with _changed:
        entry, player = _player_entry(code, token)
        _settle_due(entry)
        game.buzz(entry.room, player, client_time=client_time, reaction_ms=reaction_ms)
        _commit(entry)


def pong(code, token, nonce, client_time=None):
    """Браузер відповів на замір: час від відправки до відповіді — це шлях і питання до гравця, і натискання назад."""
    with _changed:
        entry, player = _player_entry(code, token)
        probe = entry.probes.get(player.id)
        if probe and probe[0] == nonce:
            del entry.probes[player.id]
            rtt = time.monotonic() - probe[1]
            game.record_latency(player, rtt)
            game.record_clock(player, client_time, probe[2], rtt)


def loaded(code, token, key):
    with _changed:
        entry, player = _player_entry(code, token)
        _settle_due(entry)
        if game.mark_loaded(entry.room, player, str(key)):
            _commit(entry)


def final_bet(code, token, amount):
    with _changed:
        entry, player = _player_entry(code, token)
        _settle_due(entry)
        game.final_bet(entry.room, player, amount)
        _commit(entry)


def final_answer(code, token, text):
    with _changed:
        entry, player = _player_entry(code, token)
        _settle_due(entry)
        game.final_answer(entry.room, player, text)
        _commit(entry)


def gift_choose(code, token, player_id):
    with _changed:
        entry, player = _player_entry(code, token)
        _settle_due(entry)
        game.gift_choose(entry.room, player, player_id)
        _commit(entry)


def gift_bet(code, token, double):
    with _changed:
        entry, player = _player_entry(code, token)
        _settle_due(entry)
        game.gift_bet(entry.room, player, double)
        _commit(entry)


def player_chat(code, token, text):
    with _changed:
        entry, player = _player_entry(code, token)
        game.add_chat(entry.room, player.name, 'player', text, player_id=player.id)
        _commit(entry)


def host_chat(code, text):
    with _changed:
        entry = _load(code)
        game.add_chat(entry.room, game.HOST_NAME, 'host', text)
        _commit(entry)


def host_action(code, action):
    with _changed:
        entry = _load(code)
        if action.get('type') == 'resume' and entry.room.finished:
            active = active_code(entry.host_id)
            if active:
                raise one_room_error(active)
        # Окремо від дії: якщо дія не вдасться, гравці все одно мають дізнатися, хто відповідає
        _settle_due(entry, force=True)
        game.host_action(entry.room, action)
        _commit(entry)


def player_history(code, player_id):
    with _changed:
        return game.player_history(_load(code).room, player_id)


def resolve_stream(code, token, as_host):
    """Перевіряє доступ ще до відкриття потоку, щоб браузер отримав справжній код помилки."""
    with _changed:
        entry = _load(code)
        if as_host:
            return entry.room.code, None
        player = game.find_by_token(entry.room, token)
        if player is None:
            raise GameError('Немає доступу до кімнати', 403)
        return entry.room.code, player


def stream_allowed(address):
    with _changed:
        return (sum(_streams_by_address.values()) < MAX_STREAMS
                and _streams_by_address.get(address, 0) < MAX_STREAMS_PER_ADDRESS)


def _event(name, data):
    payload = json.dumps(data, ensure_ascii=False)
    return f'event: {name}\ndata: {payload}\n\n' if name else f'data: {payload}\n\n'


def stream(code, player, address=''):
    """Потік подій для одного браузера. Закінчується, коли кімнати більше немає або гравця прибрали."""
    role = 'player' if player else 'host'
    player_id = player.id if player else None
    seen_version = None
    seen_chat = 0
    sent_chars = 0
    last_sent = time.monotonic()
    next_probe = time.monotonic() + LATENCY_FIRST_PROBE_SECONDS

    def is_gone():
        entry = _entries.get(code)
        return entry is None or (player is not None and player not in entry.room.players)

    with _changed:
        _streams_by_address[address] = _streams_by_address.get(address, 0) + 1
        entry = _entries.get(code)
        if entry:
            entry.streams += 1
            if player:
                player.connections += 1
                entry.version += 1
                _changed.notify_all()
    try:
        while True:
            events = []
            with _changed:
                if is_gone():
                    return
                entry = _entries[code]
                room = entry.room
                now = time.time()
                timeout = PING_SECONDS
                if game.is_revealing(room, now):
                    timeout = max(MIN_TICK_SECONDS, 1 / room.speed)
                if player:
                    timeout = min(timeout, max(0, next_probe - time.monotonic()))
                deadline = game.next_deadline(room)
                if deadline is not None:
                    timeout = min(timeout, max(0, deadline - now))
                if entry.version == seen_version:
                    _changed.wait(timeout)
                    if is_gone():
                        return
                    entry = _entries[code]
                    room = entry.room
                    now = time.time()

                _settle_due(entry)
                if entry.version != seen_version:
                    seen_version = entry.version
                    view = game.view_for(room, role, player_id, now)
                    sent_chars = len(view['current']['text']) if view['current'] else 0
                    events.append(_event(None, view))
                elif room.current and game.current_question(room)['kind'] == 'text':
                    amount = int(game.shown_amount(room, now))
                    if amount > sent_chars:
                        text = game.current_question(room)['text']
                        events.append(_event('reveal', {'start': sent_chars, 'text': text[sent_chars:amount]}))
                        sent_chars = amount

                fresh = [message for message in room.chat if message['id'] > seen_chat]
                if fresh:
                    seen_chat = fresh[-1]['id']
                    events.append(_event('chat', fresh))

                # Окремо від стану гри: браузер спершу малював би новий стан, і пінг вийшов би завищеним
                if player and not events and time.monotonic() >= next_probe:
                    sent_at = time.monotonic()
                    next_probe = sent_at + LATENCY_PROBE_SECONDS
                    nonce = secrets.token_hex(8)
                    entry.probes[player.id] = (nonce, sent_at, time.time())
                    events.append(_event('latency', {'nonce': nonce}))

            if not events and time.monotonic() - last_sent >= PING_SECONDS:
                events.append(': ping\n\n')
            if events:
                last_sent = time.monotonic()
                # Відправка йде вже поза замком: повільний клієнт не гальмує решту гри
                yield ''.join(events)
    finally:
        with _changed:
            left = _streams_by_address.get(address, 1) - 1
            if left:
                _streams_by_address[address] = left
            else:
                _streams_by_address.pop(address, None)
            entry = _entries.get(code)
            if entry:
                entry.streams -= 1
                if player:
                    player.connections -= 1
                    if player in entry.room.players:
                        entry.version += 1
                        _changed.notify_all()


def _reset_for_tests():
    with _changed:
        _entries.clear()
        _streams_by_address.clear()
