"""Правила гри: хто коли може натиснути кнопку, як іде текст і відео, як змінюються бали. Без Django і без потоків."""
import math
import re
import secrets
import statistics
import time
from dataclasses import asdict, dataclass, field

CODE_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ'
MAX_PLAYERS_LIMIT = 50
MAX_NAME_LENGTH = 20
MAX_SCORE = 100_000_000
MAX_CHAT_LENGTH = 300
CHAT_HISTORY = 200
PLAYER_HISTORY = 1000
MAX_SAID = 10  # скільки повідомлень гравця памʼятати як одну відповідь
MIN_SPEED = 1
MAX_SPEED = 100
DEFAULT_SPEED = 20  # символів за секунду
MAX_ANSWER_SECONDS = 300
DEFAULT_ANSWER_SECONDS = 20  # 0 вимикає таймер
# Після першого натискання сервер ще стільки чекає на натискання гравців із більшим пінгом.
# Поправка не більша за вікно: натискання, що прийшло вже після вікна, не може перемогти чесно.
BUZZ_WINDOW_SECONDS = 0.25
MAX_PING_COMPENSATION = BUZZ_WINDOW_SECONDS
# Хто натиснув уже після вікна, відповідати не буде, але ще стільки часу всі бачать, наскільки він спізнився
LATE_PRESS_SECONDS = 2
LATENCY_SAMPLES = 7
# Годинники звірені неідеально, тому час із браузера може бути трохи пізнішим за прихід на сервер
CLOCK_TOLERANCE_SECONDS = 0.05
MAX_REACTION_MS = 600_000
HOST_NAME = 'Ведучий'
# Питання, що грають самі: їхній годинник іде в секундах, а довжину файлу сервер не знає
PLAYING_KINDS = ('video', 'audio')
# Скільки найдовше чекати, поки всі гравці завантажать картинку, відео чи звук питання.
# Далі питання відкривається для всіх, щоб один повільний інтернет не зупиняв гру
LOAD_WAIT_SECONDS = 5
MAX_MEDIA_SECONDS = 24 * 60 * 60
FINAL_KEY = 'final'
FINAL_HISTORY_NOTE = 'супер гра'
MAX_MULTIPLIER = 1000
MIN_MULTIPLIER = 1 / MAX_MULTIPLIER


class GameError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


@dataclass
class Player:
    name: str
    id: str = field(default_factory=lambda: secrets.token_hex(16))
    token: str = field(default_factory=lambda: secrets.token_hex(16))
    score: int = 0
    connections: int = 0
    # Зареєстрований гравець повертається в кімнату зі своїм рахунком навіть з іншого пристрою
    user_id: int | None = None
    # Відповіді й зміни балів для ведучого. Питання записане місцем на табло, а не текстом: стан кімнати
    # зберігається після кожної дії й не має розростатися
    history: list = field(default_factory=list)
    # Останні заміри пінгу в секундах. Живуть лише в памʼяті: після перезапуску пінг вимірюється заново
    latency_samples: list = field(default_factory=list)
    # Заміри годинника браузера: [пінг, різниця з годинником сервера]
    clock_samples: list = field(default_factory=list)


@dataclass
class Current:
    t: int
    q: int
    phase: str = 'open'  # open: кнопки відкриті, buzzed: хтось відповідає, revealed: відповідь показано
    buzzer: str | None = None
    locked_out: list = field(default_factory=list)
    last: dict | None = None
    # Що написав у чат гравець, який зараз відповідає
    said: list = field(default_factory=list)
    # Скільки вже показано: символів для тексту, секунд для відео. Поки йде показ, running_since — час старту
    shown: float = 0
    running_since: float | None = None
    # Ведучий зупинив гру: текст, відео й таймер стоять, кнопка закрита
    paused: bool = False
    # Секунд на таймері. Поки гравець відповідає, timer_since — час старту, інакше відлік залежить від показу
    timer_left: float = DEFAULT_ANSWER_SECONDS
    timer_since: float | None = None
    # Вікно натискань: хто встиг натиснути й коли натискання прийшло на сервер
    pressed: list = field(default_factory=list)
    window_ends: float | None = None
    # Хто й на скільки спізнився за тим, хто відповідає: [{id, name, gapMs}], переможець перший
    race: list = field(default_factory=list)
    race_started: float | None = None  # поправлений час натискання переможця
    race_ends: float | None = None
    # Гравці, чий браузер ще завантажує файл питання. Поки список не порожній, показ і кнопка стоять
    loading: list = field(default_factory=list)
    loading_until: float | None = None
    # Питання-дарунок: хто дарує (None — обирає ведучий), кому подаровано й за скільки балів він відповідає.
    # Поки йде вибір, фаза gift: питання ще закрите, кнопка теж
    gift_from: str | None = None
    gift_to: str | None = None
    gift_stake: int | None = None
    # Відео чи звук: питання відкрито, але гравці бачать заставку, поки ведучий не запустить файл
    waiting: bool = False
    # Ведучий зупинив саме відео чи звук. Гра йде, і кнопка в гравців відкрита
    media_paused: bool = False
    # Скільки разів ведучий перемотував: за зміною числа браузери знають, що треба стрибнути навіть на секунду
    seeks: int = 0


@dataclass
class Final:
    """Супер гра: ставки наосліп, потім питання, письмові відповіді й оцінка ведучого по одній."""
    players: list  # хто грає: гравці, у яких на старті супер гри було більше нуля балів
    phase: str = 'bets'  # bets: ставки, question: питання й відповіді, judging: ведучий оцінює, done: усе оцінено
    bets: dict = field(default_factory=dict)
    answers: dict = field(default_factory=dict)
    results: dict = field(default_factory=dict)  # id гравця: чи правильна відповідь
    order: list = field(default_factory=list)  # у якому порядку ведучий оцінює відповіді
    deadline: float | None = None
    loading: list = field(default_factory=list)
    loading_until: float | None = None
    started_at: float | None = None  # коли гравці побачили питання
    # Відео чи звук, як у Current: заставка до запуску, скільки вже зіграно й коли запущено
    waiting: bool = False
    shown: float = 0
    running_since: float | None = None
    seeks: int = 0


@dataclass
class Room:
    code: str
    title: str
    rounds: list
    max_players: int = MAX_PLAYERS_LIMIT
    speed: int = DEFAULT_SPEED
    answer_seconds: int = DEFAULT_ANSWER_SECONDS
    is_public: bool = False
    round_index: int = 0
    players: list = field(default_factory=list)
    used: list = field(default_factory=list)
    current: Current | None = None
    finished: bool = False
    chat: list = field(default_factory=list)
    next_chat_id: int = 1
    final_question: dict | None = None
    final: Final | None = None
    # Ведучий може помножити бали всіх питань, наприклад подвоїти їх у другому раунді. 1 — бали як у квізі
    multiplier: float = 1
    # Хто останнім відповів правильно: він дарує питання-дарунок
    last_correct: str | None = None
    # Представлення категорій: номер теми раунду, яку всі бачать замість табло. None — звичайна гра
    intro: int | None = None


def generate_code(is_taken):
    while True:
        code = ''.join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        if not is_taken(code):
            return code


def _is_filled(question):
    return bool(question['media'] if question['kind'] != 'text' else question['text'].strip())


def create_room(title, rounds, code, max_players=MAX_PLAYERS_LIMIT, speed=DEFAULT_SPEED, is_public=False,
                answer_seconds=DEFAULT_ANSWER_SECONDS, final=None):
    """rounds: [{'name', 'themes': [{'name', 'questions': [{'points', 'kind', 'text', 'answer', 'media', 'answer_media'}]}]}]

    final: супер питання {'theme', 'kind', 'text', 'answer', 'media', 'answer_media'} або None
    """
    playable = []
    for round_ in rounds:
        themes = [
            {'name': theme['name'], 'questions': [q for q in theme['questions'] if _is_filled(q)]}
            for theme in round_['themes']
        ]
        themes = [theme for theme in themes if theme['questions']]
        if themes:
            playable.append({'name': round_['name'], 'themes': themes})
    if not playable:
        raise GameError('У квізі немає жодного заповненого питання')
    return Room(code=code, title=title, rounds=playable, max_players=max_players, speed=_clean_speed(speed),
                is_public=is_public, answer_seconds=_clean_answer_seconds(answer_seconds),
                final_question=final if final and _is_filled(final) else None)


def points_of(room, question):
    """Бали питання з урахуванням множника ведучого."""
    return round(question['points'] * room.multiplier)


def _multiply(room, value):
    """Множники накопичуються: двічі по 2 дає 4. Повернення до балів квізу — множник 1."""
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise GameError('Множник має бути числом більше нуля')
    multiplier = round(room.multiplier * value, 4)
    if not MIN_MULTIPLIER <= multiplier <= MAX_MULTIPLIER:
        raise GameError(f'Разом бали можна змінити щонайбільше в {MAX_MULTIPLIER:g} раз')
    room.multiplier = multiplier


def _clean_answer_seconds(seconds):
    if type(seconds) is not int or not 0 <= seconds <= MAX_ANSWER_SECONDS:
        raise GameError('Некоректний час на відповідь')
    return seconds


def _clean_speed(speed):
    if type(speed) is not int or not MIN_SPEED <= speed <= MAX_SPEED:
        raise GameError(f'Швидкість має бути від {MIN_SPEED} до {MAX_SPEED} символів за секунду')
    return speed


def add_player(room, raw_name, user_id=None):
    name = str(raw_name or '').strip()[:MAX_NAME_LENGTH]
    if not name:
        raise GameError('Вкажи нікнейм')
    # У чаті ведучий підписаний цим словом, тож гравець не може видавати себе за нього
    if name.lower() == HOST_NAME.lower():
        raise GameError('Цей нікнейм не можна використати', 409)
    if len(room.players) >= room.max_players:
        raise GameError('Кімната вже заповнена', 409)
    if any(p.name.lower() == name.lower() for p in room.players):
        raise GameError('Такий нікнейм уже зайнятий у цій кімнаті', 409)
    player = Player(name=name, user_id=user_id)
    room.players.append(player)
    return player


def find_by_user(room, user_id):
    return next((player for player in room.players if player.user_id == user_id), None)


def find_player(room, player_id):
    for player in room.players:
        if player.id == player_id:
            return player
    raise GameError('Гравця не знайдено', 404)


def find_by_token(room, token):
    for player in room.players:
        if token and secrets.compare_digest(player.token, str(token)):
            return player
    return None


def current_round(room):
    return room.rounds[room.round_index]


def current_question(room):
    return current_round(room)['themes'][room.current.t]['questions'][room.current.q]


def _used_key(room, t, q):
    return f'{room.round_index}-{t}-{q}'


def _rate(room, question):
    if question['kind'] == 'text':
        return room.speed
    return 1 if question['kind'] in PLAYING_KINDS else 0


def _limit(question):
    return len(question['text']) if question['kind'] == 'text' else float('inf')


def shown_amount(room, now):
    """Символів тексту або секунд відео, показаних на цю мить."""
    cur = room.current
    question = current_question(room)
    amount = cur.shown
    if cur.running_since is not None:
        amount += (now - cur.running_since) * _rate(room, question)
    return min(amount, _limit(question))


def is_revealing(room, now):
    """Чи ще зʼявляється текст, тобто чи треба надсилати гравцям нові символи."""
    if not room.current or room.current.running_since is None:
        return False
    question = current_question(room)
    return question['kind'] == 'text' and shown_amount(room, now) < len(question['text'])


def _timer_start(room):
    """Коли таймер почав або почне рахувати. None, якщо він зараз стоїть."""
    cur = room.current
    if cur.phase == 'buzzed':
        return cur.timer_since
    if cur.running_since is None:
        return None
    question = current_question(room)
    if question['kind'] == 'text':
        # Поки текст зʼявляється, людина ще читає питання, тому час не йде
        return cur.running_since + max(0, len(question['text']) - cur.shown) / room.speed
    return cur.running_since


def timer_left(room, now):
    """Секунд до кінця або None, якщо таймера немає. Довжину ролика сервер не знає, тому до натискання його немає."""
    cur = room.current
    if not room.answer_seconds or cur is None or cur.phase in ('revealed', 'gift'):
        return None
    if cur.phase == 'open' and current_question(room)['kind'] in PLAYING_KINDS:
        return None
    start = _timer_start(room)
    elapsed = 0 if start is None else max(0, now - start)
    return max(0, cur.timer_left - elapsed)


def _pause(room, now):
    cur = room.current
    left = timer_left(room, now)
    if left is not None:
        cur.timer_left = left
    cur.shown = shown_amount(room, now)
    cur.running_since = None
    cur.timer_since = None


def _resume(room, now):
    # Поки файл питання завантажується чи дарунок ще не віддано, показ не починається навіть після паузи
    cur = room.current
    if not cur.loading and cur.phase != 'gift' and not cur.waiting and not cur.media_paused:
        cur.running_since = now


def _waiting_for_media(room, question, ids):
    """Хто з цих гравців зараз онлайн і має спершу завантажити файл питання."""
    if question['kind'] == 'text' or not question['media']:
        return []
    online = {player.id for player in room.players if player.connections > 0}
    return [player_id for player_id in ids if player_id in online]


def _finish_loading(room, target, now):
    target.loading = []
    target.loading_until = None
    if target is room.final:
        if not target.waiting:
            _start_final_question(room, now)
    elif not target.paused:
        _resume(room, now)


def mark_loaded(room, player, key, now=None):
    """Браузер гравця завантажив файл питання. True, якщо стан гри змінився."""
    now = time.time() if now is None else now
    if key == FINAL_KEY:
        target = room.final if room.final and room.final.phase == 'question' else None
    else:
        cur = room.current
        target = cur if cur and _used_key(room, cur.t, cur.q) == key else None
    if target is None or player.id not in target.loading:
        return False
    target.loading.remove(player.id)
    if not target.loading:
        _finish_loading(room, target, now)
    return True


def advance(room, now):
    """Строки, що минають без дій людей: очікування завантаження й час супер гри. True, якщо щось змінилося."""
    changed = False
    for target in (room.current, room.final):
        if target and target.loading and now >= target.loading_until:
            _finish_loading(room, target, now)
            changed = True
    final = room.final
    if final and final.phase in ('bets', 'question') and final.deadline is not None and now >= final.deadline:
        _final_next(room, now)
        changed = True
    return changed


def next_deadline(room):
    """Найближча мить, коли гра зміниться сама. Потоки подій прокидаються до неї."""
    times = []
    if room.current:
        times += [room.current.window_ends, room.current.loading_until if room.current.loading else None]
    if room.final:
        times.append(room.final.loading_until if room.final.loading else None)
        if room.final.phase in ('bets', 'question'):
            times.append(room.final.deadline)
    times = [moment for moment in times if moment is not None]
    return min(times) if times else None


def _restart_timer(room, now):
    cur = room.current
    if cur.phase == 'open' and cur.running_since is not None:
        _pause(room, now)
        _resume(room, now)
    if cur.phase == 'buzzed' and not cur.paused:
        cur.timer_since = now
    cur.timer_left = room.answer_seconds


def _reopen(room, now):
    """Кнопка знову відкрита для інших. Пауза ведучого лишається, поки він сам її не зніме."""
    cur = room.current
    cur.buzzer = None
    cur.said = []
    cur.phase = 'open'
    cur.timer_since = None
    cur.timer_left = room.answer_seconds
    if not cur.paused:
        _resume(room, now)


def _add_history(room, player, delta, text, now):
    room.chat.append({
        'id': room.next_chat_id, 'name': player.name, 'role': 'score', 'text': text, 'isAnswer': False,
        'delta': delta, 'time': now,
    })
    room.next_chat_id += 1
    del room.chat[:-CHAT_HISTORY]


def _remember(room, player, result, now, delta=0, **details):
    player.history.append({'result': result, 'delta': delta, 'score': player.score, 'time': now, **details})
    del player.history[:-PLAYER_HISTORY]


def _remember_answer(room, player, result, now, delta=0):
    cur = room.current
    _remember(room, player, result, now, delta, place=[room.round_index, cur.t, cur.q], said=list(cur.said),
              gift=bool(cur.gift_to))


def _remember_unjudged(room, now):
    """Гравець відповідав, але ведучий закрив питання без оцінки."""
    cur = room.current
    if cur and cur.phase == 'buzzed':
        _remember_answer(room, find_player(room, cur.buzzer), 'pass', now)


def player_history(room, player_id):
    """Усі відповіді гравця разом із питаннями, від найновішої. Лише для ведучого: тут є правильні відповіді."""
    entries = []
    for entry in reversed(find_player(room, player_id).history):
        entry = dict(entry)
        place = entry.pop('place', None)
        question = None
        if place:
            round_ = room.rounds[place[0]]
            theme = round_['themes'][place[1]]
            question = theme['questions'][place[2]]
            entry.update(round=round_['name'], theme=theme['name'])
        elif entry['result'].startswith('final'):
            question = room.final_question
            entry['theme'] = question['theme']
        if question:
            entry.update(kind=question['kind'], text=question['text'], answer=question['answer'])
        entries.append(entry)
    return entries


def _add_buzz_log(room, presses, now):
    room.chat.append({
        'id': room.next_chat_id, 'name': presses[0]['name'], 'role': 'buzz', 'text': '', 'isAnswer': False,
        'presses': presses, 'time': now,
    })
    room.next_chat_id += 1
    del room.chat[:-CHAT_HISTORY]


def _show_everything(room, now):
    room.current.loading = []
    room.current.loading_until = None
    room.current.waiting = False
    _pause(room, now)
    room.current.paused = False
    room.current.media_paused = True
    question = current_question(room)
    if question['kind'] == 'text':
        room.current.shown = len(question['text'])


def _require_phase(room, phase):
    if not room.current or room.current.phase != phase:
        raise GameError('Зараз цю дію виконати не можна', 409)
    return room.current


def record_latency(player, seconds):
    player.latency_samples.append(seconds)
    del player.latency_samples[:-LATENCY_SAMPLES]


def ping_of(player):
    """Медіана, щоб один випадковий стрибок мережі не вирішував, хто відповідає."""
    return statistics.median(player.latency_samples) if player.latency_samples else 0


def _is_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def record_clock(player, client_time, sent_at, rtt):
    """Браузер запамʼятав свій час, коли отримав замір. На сервері тоді було приблизно sent_at + половина пінгу."""
    if _is_number(client_time):
        player.clock_samples.append([rtt, client_time - (sent_at + rtt / 2)])
        del player.clock_samples[:-LATENCY_SAMPLES]


def clock_offset(player):
    """Найточніший замір той, що пройшов найшвидше: у нього найменша похибка."""
    return min(player.clock_samples)[1] if player.clock_samples else None


def _trusted_press_time(room, player, client_time, now):
    """Час натискання за годинником сервера або None, якщо браузеру тут вірити не можна.

    Гравець керує своїм браузером, тому час приймається лише в межах поправки. У публічній грі зайти може будь-хто,
    тож там браузеру не віримо взагалі.
    """
    offset = clock_offset(player)
    if room.is_public or offset is None or not _is_number(client_time):
        return None
    claimed = client_time - offset
    if not now - MAX_PING_COMPENSATION <= claimed <= now + CLOCK_TOLERANCE_SECONDS:
        return None
    return min(claimed, now)


def _press(room, player, now, client_time, reaction_ms):
    trusted = _trusted_press_time(room, player, client_time, now)
    valid_reaction = trusted is not None and _is_number(reaction_ms) and 0 <= reaction_ms <= MAX_REACTION_MS
    return {'id': player.id, 'at': now, 'claimed': trusted, 'reactionMs': round(reaction_ms) if valid_reaction else None}


def _pressed_at(room, press):
    # Гравець бачить питання із запізненням і його натискання йде із запізненням: разом це цілий пінг.
    # Точний час із браузера вже прибрав шлях натискання, тому лишається половина пінгу
    ping = ping_of(find_player(room, press['id']))
    earliest = press['at'] - MAX_PING_COMPENSATION
    if press['claimed'] is None:
        return press['at'] - min(ping, MAX_PING_COMPENSATION)
    return max(press['claimed'] - ping / 2, earliest)


def _add_to_race(room, player, press):
    race = room.current.race
    gap = max(0, _pressed_at(room, press) - room.current.race_started)
    race.append({'id': player.id, 'name': player.name, 'gapMs': round(gap * 1000)})
    # Переможця вже обрано, тож він лишається першим за будь-якої поправки
    race[1:] = sorted(race[1:], key=lambda entry: entry['gapMs'])


def _is_late_press(room, player, now):
    cur = room.current
    return bool(cur and cur.phase == 'buzzed' and cur.race_ends is not None and now <= cur.race_ends
                and not cur.gift_to and player.id not in cur.locked_out)


def buzz(room, player, now=None, client_time=None, reaction_ms=None):
    now = time.time() if now is None else now
    if room.finished:
        raise GameError('Гру завершено', 409)
    settle_buzz(room, now)
    if _is_late_press(room, player, now):
        if all(entry['id'] != player.id for entry in room.current.race):
            _add_to_race(room, player, _press(room, player, now, client_time, reaction_ms))
        return
    cur = _require_phase(room, 'open')
    if cur.gift_to and player.id != cur.gift_to:
        raise GameError('Це питання-дарунок: відповідає гравець, якому його подарували', 409)
    if player.id in cur.locked_out:
        raise GameError('Твоя спроба на це питання вже використана', 409)
    if cur.paused:
        raise GameError('Ведучий поставив гру на паузу', 409)
    if cur.waiting:
        raise GameError('Ведучий ще не запустив питання', 409)
    if cur.loading:
        raise GameError('Питання ще завантажується', 409)
    if cur.window_ends is not None:
        if all(press['id'] != player.id for press in cur.pressed):
            cur.pressed.append(_press(room, player, now, client_time, reaction_ms))
        return
    if timer_left(room, now) == 0:
        raise GameError('Час на відповідь вийшов', 409)
    # Поки гравець відповідає, текст і відео стоять, щоб решта не отримала підказку
    _pause(room, now)
    cur.pressed = [_press(room, player, now, client_time, reaction_ms)]
    cur.window_ends = now + BUZZ_WINDOW_SECONDS


def settle_buzz(room, now, force=False):
    """Закриває вікно натискань і обирає того, хто натиснув раніше з поправкою на пінг. True, якщо щось змінилося."""
    cur = room.current
    if not cur or cur.window_ends is None or (not force and now < cur.window_ends):
        return False

    def pressed_at(press):
        return _pressed_at(room, press)

    order = sorted(cur.pressed, key=pressed_at)
    presses = []
    for press in order:
        player = find_player(room, press['id'])
        presses.append({
            'name': player.name,
            'gapMs': round((pressed_at(press) - pressed_at(order[0])) * 1000),
            'pingMs': round(ping_of(player) * 1000) if player.latency_samples else None,
            # Скільки натискання йшло до сервера за даними браузера: велике число теж видно всім
            'travelMs': None if press['claimed'] is None else round((press['at'] - press['claimed']) * 1000),
            'reactionMs': press['reactionMs'],
        })
    _add_buzz_log(room, presses, now)
    cur.race = []
    cur.race_started = pressed_at(order[0])
    cur.race_ends = now + LATE_PRESS_SECONDS
    for press in order:
        _add_to_race(room, find_player(room, press['id']), press)
    cur.buzzer = order[0]['id']
    cur.pressed = []
    cur.window_ends = None
    cur.phase = 'buzzed'
    cur.timer_left = room.answer_seconds
    cur.timer_since = now
    return True


def add_chat(room, name, role, raw_text, player_id=None):
    text = str(raw_text or '').strip()[:MAX_CHAT_LENGTH]
    if not text:
        raise GameError('Порожнє повідомлення')
    cur = room.current
    is_answer = bool(player_id and cur and cur.buzzer == player_id)
    # Отримувач дарунка відповідає й без натискання кнопки
    if is_answer or (player_id and cur and cur.gift_to == player_id and cur.phase == 'open' and not cur.waiting):
        cur.said.append(text)
        del cur.said[:-MAX_SAID]
    room.chat.append({'id': room.next_chat_id, 'name': name, 'role': role, 'text': text, 'isAnswer': is_answer})
    room.next_chat_id += 1
    del room.chat[:-CHAT_HISTORY]


def _final_deadline(room, now):
    room.final.deadline = now + room.answer_seconds if room.answer_seconds else None


def _start_final_question(room, now):
    room.final.started_at = now
    room.final.running_since = now
    _final_deadline(room, now)


def _final_check(room, now):
    """Переходить далі, щойно всі гравці зробили свій крок, не чекаючи кінця часу."""
    final = room.final
    if final.phase == 'bets' and all(p in final.bets for p in final.players):
        _final_next(room, now)
    elif (final.phase == 'question' and final.started_at is not None
          and all(p in final.answers for p in final.players)):
        _final_next(room, now)
    elif final.phase == 'judging' and all(p in final.results for p in final.order):
        final.phase = 'done'


def _final_next(room, now):
    final = room.final
    if final.phase == 'bets':
        # Хто не встиг поставити, грає зі ставкою 0
        for player_id in final.players:
            final.bets.setdefault(player_id, 0)
        final.phase = 'question'
        final.deadline = None
        final.loading = _waiting_for_media(room, room.final_question, final.players)
        # Без гравців запускати питання немає для кого
        final.waiting = room.final_question['kind'] in PLAYING_KINDS and bool(final.players)
        if final.loading:
            final.loading_until = now + LOAD_WAIT_SECONDS
        elif not final.waiting:
            _start_final_question(room, now)
    elif final.phase == 'question':
        if final.waiting:
            raise GameError('Спочатку запусти питання', 409)
        if final.loading:
            _finish_loading(room, final, now)
            return
        final.phase = 'judging'
        final.deadline = None
        _set_media_playing(final, False, now)
        # Як у телегрі: першими оцінюються ті, у кого менше балів, найцікавіше лишається наприкінці
        scores = {player.id: player.score for player in room.players}
        final.order = sorted(final.players, key=lambda player_id: scores.get(player_id, 0))
    else:
        raise GameError('Зараз цю дію виконати не можна', 409)
    _final_check(room, now)


def _media_target(room):
    """Поточне питання чи супер гра, якщо в них відео або звук, яким зараз може керувати ведучий."""
    if room.current and room.current.phase != 'gift' and current_question(room)['kind'] in PLAYING_KINDS:
        return room.current
    if room.final and room.final.phase != 'bets' and room.final_question['kind'] in PLAYING_KINDS:
        return room.final
    raise GameError('Зараз немає відео чи звуку, яким можна керувати', 409)


def _set_media_playing(target, playing, now):
    if target.running_since is not None:
        target.shown += now - target.running_since
    target.running_since = now if playing else None


def _media_start(room, now):
    """Ведучий запускає відео чи звук. Хто ще вантажить файл, того чекають не довше за звичайний строк."""
    target = _media_target(room)
    if not target.waiting:
        raise GameError('Питання вже запущено', 409)
    target.waiting = False
    if target is room.current:
        target.paused = False
    if not target.loading:
        _finish_loading(room, target, now)
        if target is room.final:
            _final_check(room, now)


def _media_play(room, playing, now):
    target = _media_target(room)
    if type(playing) is not bool:
        raise GameError('Некоректна дія')
    if target.waiting or target.loading:
        raise GameError('Спочатку запусти питання', 409)
    if target is room.current:
        if playing and (target.paused or target.phase == 'buzzed'):
            raise GameError('Поки гравець відповідає або гра на паузі, файл стоїть', 409)
        target.media_paused = not playing
    _set_media_playing(target, playing, now)


def _media_seek(room, seconds, now):
    target = _media_target(room)
    if not _is_number(seconds) or not 0 <= seconds <= MAX_MEDIA_SECONDS:
        raise GameError('Некоректний час')
    target.shown = seconds
    if target.running_since is not None:
        target.running_since = now
    target.seeks += 1


def _require_final(room, *phases):
    if not room.final or room.final.phase not in phases:
        raise GameError('Зараз цю дію виконати не можна', 409)
    return room.final


def final_bet(room, player, amount, now=None):
    now = time.time() if now is None else now
    advance(room, now)
    final = _require_final(room, 'bets')
    if player.id not in final.players:
        raise GameError('Ставки роблять гравці, у яких більше нуля балів', 409)
    if player.id in final.bets:
        raise GameError('Ставку вже зроблено', 409)
    if type(amount) is not int or not 0 <= amount <= player.score:
        raise GameError(f'Ставка має бути цілим числом від 0 до {player.score}')
    final.bets[player.id] = amount
    _final_check(room, now)


def final_answer(room, player, raw_text, now=None):
    """Відповідь можна змінювати, поки час не вийшов і не всі відповіли."""
    now = time.time() if now is None else now
    advance(room, now)
    final = _require_final(room, 'question')
    if player.id not in final.players:
        raise GameError('Відповідають гравці, які робили ставку', 409)
    if final.started_at is None:
        raise GameError('Питання ще завантажується', 409)
    text = str(raw_text or '').strip()[:MAX_CHAT_LENGTH]
    if not text:
        raise GameError('Напиши відповідь')
    final.answers[player.id] = text
    _final_check(room, now)


def _final_judge(room, correct, now):
    final = _require_final(room, 'judging')
    if type(correct) is not bool:
        raise GameError('Некоректна оцінка')
    player_id = next(p for p in final.order if p not in final.results)
    player = find_player(room, player_id)
    bet = final.bets.get(player_id, 0)
    delta = bet if correct else -bet
    player.score += delta
    final.results[player_id] = correct
    _add_history(room, player, delta, FINAL_HISTORY_NOTE, now)
    said = final.answers.get(player_id)
    _remember(room, player, 'finalCorrect' if correct else 'finalWrong', now, delta, said=[said] if said else [])
    _final_check(room, now)


def _final_drop(room, player_id, now):
    final = room.final
    was_loading = bool(final.loading)
    for ids in (final.players, final.loading, final.order):
        if player_id in ids:
            ids.remove(player_id)
    for values in (final.bets, final.answers, final.results):
        values.pop(player_id, None)
    if was_loading and not final.loading:
        _finish_loading(room, final, now)
    if final.phase != 'done':
        _final_check(room, now)


def _start_question(room, now):
    """Питання видно гравцям: показ іде, а якщо є файл, спершу всі його завантажують."""
    cur = room.current
    cur.phase = 'open'
    cur.timer_left = room.answer_seconds
    cur.waiting = current_question(room)['kind'] in PLAYING_KINDS
    cur.loading = _waiting_for_media(room, current_question(room), [player.id for player in room.players])
    if cur.loading:
        cur.loading_until = now + LOAD_WAIT_SECONDS
    elif not cur.paused:
        _resume(room, now)


def _require_gift(room, *, chosen):
    cur = room.current
    if not cur or cur.phase != 'gift' or bool(cur.gift_to) != chosen:
        raise GameError('Зараз цю дію виконати не можна', 409)
    return cur


def _gift_choose(room, giver_id, target_id):
    """giver_id — хто дарує, або None, коли обирає ведучий."""
    cur = _require_gift(room, chosen=False)
    if giver_id is not None and giver_id != cur.gift_from:
        raise GameError('Кому подарувати питання, обирає гравець, який останнім відповів правильно', 403)
    target = find_player(room, target_id)
    # Дарунок — для іншого гравця. Лише коли більше нікого немає, гравець відповідає сам
    if giver_id is not None and target.id == giver_id and len(room.players) > 1:
        raise GameError('Подаруй питання іншому гравцеві')
    cur.gift_to = target.id


def gift_choose(room, player, target_id, now=None):
    _gift_choose(room, player.id, target_id)


def _gift_bet(room, player_id, double, now):
    cur = _require_gift(room, chosen=True)
    if player_id is not None and player_id != cur.gift_to:
        raise GameError('Ціну обирає гравець, якому подарували питання', 403)
    if type(double) is not bool:
        raise GameError('Обери номінал або подвійну ціну')
    cur.gift_stake = points_of(room, current_question(room)) * (2 if double else 1)
    _start_question(room, now)


def gift_bet(room, player, double, now=None):
    now = time.time() if now is None else now
    _gift_bet(room, player.id, double, now)


def host_action(room, action, now=None):
    now = time.time() if now is None else now
    kind = action.get('type')
    settle_buzz(room, now, force=True)

    advance(room, now)

    if kind == 'open':
        if room.finished or room.current:
            raise GameError('Спочатку закрий поточне питання', 409)
        if room.final:
            raise GameError('Іде супер гра', 409)
        t, q = action.get('t'), action.get('q')
        themes = current_round(room)['themes']
        valid = (
            type(t) is int and type(q) is int
            and 0 <= t < len(themes)
            and 0 <= q < len(themes[t]['questions'])
        )
        if not valid:
            raise GameError('Питання не знайдено', 404)
        key = _used_key(room, t, q)
        if key not in room.used:
            room.used.append(key)
        room.current = Current(t=t, q=q, timer_left=room.answer_seconds)
        if themes[t]['questions'][q].get('gift'):
            # Питання поки закрите: спершу його дарують, потім обирають ціну
            room.current.phase = 'gift'
            giver = room.last_correct
            room.current.gift_from = giver if any(p.id == giver for p in room.players) else None
        else:
            _start_question(room, now)
    elif kind == 'giftChoose':
        _gift_choose(room, None, action.get('playerId'))
    elif kind == 'giftBet':
        _gift_bet(room, None, action.get('double'), now)
    elif kind == 'startNow':
        # Ведучий не чекає гравців, у яких файл питання ще вантажиться
        targets = [target for target in (room.current, room.final) if target and target.loading]
        if not targets:
            raise GameError('Ніхто не чекає завантаження', 409)
        _finish_loading(room, targets[0], now)
    elif kind == 'mediaStart':
        _media_start(room, now)
    elif kind == 'mediaPlay':
        _media_play(room, action.get('playing'), now)
    elif kind == 'mediaSeek':
        _media_seek(room, action.get('time'), now)
    elif kind == 'finalStart':
        if not room.final_question:
            raise GameError('У цьому квізі немає супер гри', 409)
        if room.finished or room.current or room.final:
            raise GameError('Спочатку закрий поточне питання', 409)
        room.final = Final(players=[player.id for player in room.players if player.score > 0])
        _final_deadline(room, now)
        _final_check(room, now)
    elif kind == 'finalNext':
        _require_final(room, 'bets', 'question')
        _final_next(room, now)
    elif kind == 'finalJudge':
        _final_judge(room, action.get('correct'), now)
    elif kind == 'finalCancel':
        # Після початку оцінювання бали вже змінюються, тому скасувати можна лише до нього
        _require_final(room, 'bets', 'question')
        room.final = None
    elif kind in ('correct', 'wrong'):
        cur = room.current
        if cur and cur.gift_to and cur.phase == 'open' and not cur.waiting and any(p.id == cur.gift_to for p in room.players):
            # Відповідь на дарунок ведучий оцінює й без натискання кнопки: відповідати однаково лише одному
            _pause(room, now)
            cur.buzzer = cur.gift_to
            cur.phase = 'buzzed'
        cur = _require_phase(room, 'buzzed')
        player = find_player(room, cur.buzzer)
        points = cur.gift_stake if cur.gift_to else points_of(room, current_question(room))
        delta = points if kind == 'correct' else -points
        player.score += delta
        cur.last = {'name': player.name, 'delta': delta}
        theme = current_round(room)['themes'][cur.t]['name']
        _add_history(room, player, delta, f'{theme}, {points}' + (', дарунок' if cur.gift_to else ''), now)
        _remember_answer(room, player, kind, now, delta)
        if kind == 'correct':
            room.last_correct = player.id
        if kind == 'correct' or cur.gift_to:
            # На дарунок відповідає лише один гравець, тож після помилки питання закривається
            if kind == 'wrong':
                cur.locked_out.append(player.id)
            cur.buzzer = None
            _show_everything(room, now)
            cur.phase = 'revealed'
        else:
            cur.locked_out.append(player.id)
            _reopen(room, now)
    elif kind == 'pass':
        _require_phase(room, 'buzzed')
        _remember_unjudged(room, now)
        _reopen(room, now)
    elif kind == 'reveal':
        if not room.current:
            raise GameError('Немає відкритого питання', 409)
        _remember_unjudged(room, now)
        _show_everything(room, now)
        room.current.buzzer = None
        room.current.phase = 'revealed'
    elif kind == 'showText':
        cur = _require_phase(room, 'open')
        question = current_question(room)
        if question['kind'] == 'text':
            left = timer_left(room, now)
            if left is not None:
                cur.timer_left = left
            cur.shown = len(question['text'])
            if cur.running_since is not None:
                cur.running_since = now
    elif kind == 'pause':
        cur = room.current
        if not cur or cur.phase == 'revealed':
            raise GameError('Зараз паузу поставити не можна', 409)
        if action.get('paused') is True and not cur.paused:
            _pause(room, now)
            cur.paused = True
        elif action.get('paused') is False and cur.paused:
            cur.paused = False
            if cur.phase == 'buzzed':
                cur.timer_since = now
            else:
                _resume(room, now)
    elif kind == 'restartTimer':
        if not room.current or room.current.phase == 'revealed':
            raise GameError('Немає питання, для якого йде час', 409)
        _restart_timer(room, now)
    elif kind == 'setAnswerSeconds':
        room.answer_seconds = _clean_answer_seconds(action.get('seconds'))
        if room.current and room.current.phase != 'revealed':
            _restart_timer(room, now)
    elif kind == 'multiplyPoints':
        _multiply(room, action.get('value'))
    elif kind == 'resetPoints':
        room.multiplier = 1
    elif kind == 'close':
        _remember_unjudged(room, now)
        room.current = None
    elif kind == 'setSpeed':
        speed = _clean_speed(action.get('speed'))
        if room.current and room.current.running_since is not None:
            _pause(room, now)
            room.speed = speed
            _resume(room, now)
        else:
            room.speed = speed
    elif kind == 'round':
        index = action.get('index')
        if room.current:
            raise GameError('Спочатку закрий поточне питання', 409)
        if type(index) is not int or not 0 <= index < len(room.rounds):
            raise GameError('Раунд не знайдено', 404)
        room.round_index = index
    elif kind == 'setScore':
        score = action.get('score')
        if type(score) is not int or abs(score) > MAX_SCORE:
            raise GameError('Бали мають бути цілим числом')
        player = find_player(room, action.get('playerId'))
        delta = score - player.score
        player.score = score
        if delta:
            _add_history(room, player, delta, 'зміна ведучим', now)
            _remember(room, player, 'manual', now, delta)
    elif kind == 'kick':
        player = find_player(room, action.get('playerId'))
        room.players.remove(player)
        if room.last_correct == player.id:
            room.last_correct = None
        if room.current:
            cur = room.current
            if cur.gift_from == player.id:
                cur.gift_from = None
            # Подарунок ще не зіграно: його знову дарують, тепер уже ведучий чи той самий гравець
            if cur.gift_to == player.id and cur.phase == 'gift':
                cur.gift_to = None
            if player.id in room.current.locked_out:
                room.current.locked_out.remove(player.id)
            if player.id in room.current.loading:
                room.current.loading.remove(player.id)
                if not room.current.loading:
                    _finish_loading(room, room.current, now)
            if room.current.buzzer == player.id:
                _reopen(room, now)
        if room.final:
            _final_drop(room, player.id, now)
    elif kind == 'intro':
        # Ведучий гортає назви категорій раунду, порожній index повертає табло
        index = action.get('index')
        if room.current or room.final or room.finished:
            raise GameError('Спочатку закрий поточне питання', 409)
        if index is not None and (type(index) is not int or not 0 <= index < len(current_round(room)['themes'])):
            raise GameError('Категорію не знайдено', 404)
        room.intro = index
    elif kind == 'finish':
        _remember_unjudged(room, now)
        room.current = None
        room.finished = True
    elif kind == 'resume':
        room.finished = False
    else:
        raise GameError('Невідома дія')

    if kind in ('open', 'round', 'finalStart', 'finish'):
        room.intro = None


_HIDDEN_LETTER = re.compile(r'[^\s\-–—/]')
VIDEO_EXTENSIONS = ('.mp4', '.webm')
AUDIO_EXTENSIONS = ('.mp3', '.m4a', '.ogg', '.wav', '.flac')


def _media_kind(path):
    if path.startswith('https://www.youtube.com/'):
        return 'youtube'
    path = path.partition('?')[0]
    if path.endswith(VIDEO_EXTENSIONS):
        return 'video'
    return 'audio' if path.endswith(AUDIO_EXTENSIONS) else 'image'


def _current_view(room, role, player_id, now):
    cur = room.current
    question = current_question(room)
    is_host = role == 'host'
    shown = shown_amount(room, now)
    kind = question['kind']
    # Ще не показаний текст не надсилається взагалі, інакше його видно в інструментах браузера
    visible_text = question['text'][:int(shown)] if kind == 'text' else question['text']
    # Підпис до картинки чи відео гравці побачать разом із файлом, коли його завантажать усі
    if (cur.loading or cur.waiting) and not is_host:
        visible_text = ''
    hidden_text = question['text'][int(shown):] if kind == 'text' else ''
    # Дарунок ще не віддано: гравці не бачать ні тексту, ні файлу питання
    secret = cur.phase == 'gift' and not is_host
    if secret:
        visible_text = hidden_text = ''
    elif cur.phase == 'gift':
        # Ведучий читає питання заздалегідь, поки його дарують
        visible_text, hidden_text = question['text'], ''
    left = timer_left(room, now)
    start = _timer_start(room)
    view = {
        't': cur.t,
        'q': cur.q,
        'theme': current_round(room)['themes'][cur.t]['name'],
        'points': points_of(room, question),
        'kind': kind,
        'text': visible_text,
        # Невидима заглушка з тими самими розривами рядків, щоб показані літери не зсувалися
        'textMask': _HIDDEN_LETTER.sub('н', hidden_text),
        'textLength': 0 if secret else len(question['text']),
        'media': '' if secret else question['media'],
        'mediaTime': shown if kind in PLAYING_KINDS else 0,
        'mediaSeeks': cur.seeks,
        'waiting': cur.waiting,
        'playing': cur.running_since is not None,
        'paused': cur.paused,
        # Чи вже натиснув цей гравець, поки сервер чекає на інших
        'pressed': any(press['id'] == player_id for press in cur.pressed),
        'timerLeft': left,
        # Через скільки секунд таймер піде далі. None означає, що він стоїть
        'timerStartsIn': None if start is None else max(0, start - now),
        'phase': cur.phase,
        'buzzer': cur.buzzer,
        'race': cur.race if cur.phase == 'buzzed' else [],
        'lockedOut': list(cur.locked_out),
        'last': cur.last,
        'loadKey': _used_key(room, cur.t, cur.q),
        'loading': bool(cur.loading),
        'mustLoad': player_id in cur.loading,
        'loadingNames': _names(room, cur.loading) if is_host else [],
        'gift': _gift_view(room, question) if question.get('gift') else None,
    }
    # Адреса файлу теж секрет: гравець не отримує її, поки відповідь не показана. У старих кімнатах файлу немає
    if is_host or cur.phase == 'revealed':
        answer_media = question.get('answer_media', '')
        view['answer'] = question['answer']
        view['answerMedia'] = answer_media
        view['answerMediaKind'] = _media_kind(answer_media)
    return view


def _gift_view(room, question):
    cur = room.current
    names = {player.id: player.name for player in room.players}
    return {
        'stage': 'choose' if cur.phase == 'gift' and not cur.gift_to else 'bet' if cur.phase == 'gift' else 'play',
        'from': cur.gift_from,
        'fromName': names.get(cur.gift_from),
        'to': cur.gift_to,
        'toName': names.get(cur.gift_to),
        'points': points_of(room, question),
        'stake': cur.gift_stake,
    }


def _names(room, ids):
    names = {player.id: player.name for player in room.players}
    return [names[player_id] for player_id in ids if player_id in names]


def _final_view(room, role, player_id, now):
    final = room.final
    question = room.final_question
    is_host = role == 'host'
    me = next((player for player in room.players if player.id == player_id), None)
    names = {player.id: player.name for player in room.players}
    shown =final.phase != 'bets' and final.started_at is not None
    current = next((p for p in final.order if p not in final.results), None) if final.phase == 'judging' else None

    def visible(target_id):
        # Чужі ставки й відповіді відкриваються лише тоді, коли ведучий доходить до них
        return target_id in final.results or target_id == current or target_id == player_id

    view = {
        'phase': final.phase,
        'theme': question['theme'],
        'timerLeft': None if final.deadline is None else max(0, final.deadline - now),
        'timerStartsIn': 0,
        'isPlayer': player_id in final.players,
        'maxBet': max(0, me.score) if me else 0,
        'myBet': final.bets.get(player_id),
        'myAnswer': final.answers.get(player_id),
        'loading': bool(final.loading),
        'waiting': final.waiting,
        'mustLoad': player_id in final.loading,
        'loadingNames': _names(room, final.loading) if is_host else [],
        'loadKey': FINAL_KEY,
        'current': current,
        'participants': [
            {
                'id': pid,
                'name': names.get(pid, ''),
                'hasBet': pid in final.bets,
                'hasAnswer': pid in final.answers,
                'bet': final.bets.get(pid) if is_host or visible(pid) else None,
                # Ведучий теж бачить відповіді по одній, у порядку оцінювання
                'answer': final.answers.get(pid, '') if visible(pid) and final.phase != 'question' else None,
                'result': final.results.get(pid),
            }
            for pid in final.players
        ],
    }
    # Файл питання потрібен браузеру ще під час завантаження, а текст гравці отримують, коли питання показано
    if is_host or final.phase != 'bets':
        view['kind'] = question['kind']
        view['media'] = question['media']
    if is_host or shown:
        view['text'] = question['text']
    running = final.running_since is not None
    view['mediaTime'] = final.shown + (now - final.running_since if running else 0)
    view['mediaSeeks'] = final.seeks
    view['playing'] = running
    if is_host or final.phase == 'done':
        view['answer'] = question['answer']
        view['answerMedia'] = question['answer_media']
        view['answerMediaKind'] = _media_kind(question['answer_media'])
    return view


def view_for(room, role, player_id=None, now=None):
    now = time.time() if now is None else now
    themes = current_round(room)['themes']
    return {
        'role': role,
        'me': player_id,
        'code': room.code,
        'title': room.title,
        'finished': room.finished,
        'maxPlayers': room.max_players,
        'isPublic': room.is_public,
        'speed': room.speed,
        'answerSeconds': room.answer_seconds,
        'multiplier': room.multiplier,
        'roundIndex': room.round_index,
        'intro': room.intro,
        'rounds': [
            {
                'name': round_['name'],
                'left': sum(
                    f'{r}-{t}-{q}' not in room.used
                    for t, theme in enumerate(round_['themes'])
                    for q in range(len(theme['questions']))
                ),
            }
            for r, round_ in enumerate(room.rounds)
        ],
        'themes': [
            {
                'name': theme['name'],
                'cells': [
                    {'points': points_of(room, question), 'kind': question['kind'],
                     'used': _used_key(room, t, q) in room.used,
                     # Гравці дізнаються про дарунок, лише коли його відкриють
                     'gift': bool(question.get('gift')) and role == 'host'}
                    for q, question in enumerate(theme['questions'])
                ],
            }
            for t, theme in enumerate(themes)
        ],
        'players': [
            {'id': p.id, 'name': p.name, 'score': p.score, 'online': p.connections > 0}
            for p in room.players
        ],
        'current': _current_view(room, role, player_id, now) if room.current else None,
        'hasFinal': room.final_question is not None,
        'final': _final_view(room, role, player_id, now) if room.final else None,
    }


def to_state(room):
    state = asdict(room)
    for player in state['players']:
        del player['connections']
        del player['latency_samples']
        del player['clock_samples']
    return state


def from_state(state, now=None):
    now = time.time() if now is None else now
    data = dict(state)
    data['players'] = [Player(**player) for player in state['players']]
    current = state.get('current')
    data['current'] = Current(**current) if current else None
    final = state.get('final')
    data['final'] = Final(**final) if final else None
    room = Room(**data)
    # Поки сервер не працював, показ стояв: годинник не має стрибнути вперед
    if room.current and room.current.running_since is not None:
        room.current.running_since = now
    if room.current and room.current.timer_since is not None:
        room.current.timer_since = now
    if room.final and room.final.running_since is not None:
        room.final.running_since = now
    # Строки починаються заново: гравці могли не встигнути через перезапуск
    for target in (room.current, room.final):
        if target and target.loading:
            target.loading_until = now + LOAD_WAIT_SECONDS
    if room.final and room.final.deadline is not None:
        _final_deadline(room, now)
    return room
