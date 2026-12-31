"""Обмін квізами з Buzzinga через її CSV: назви й порядок колонок, рядків і значення такі самі, як в експорті Buzzinga."""
import csv
import io
import re

from django.core.files.storage import default_storage

from .editor import MEDIA_PATH
from .game import GameError, _is_filled
from .media_links import is_youtube, youtube_url
from .models import FinalQuestion, Question

COLUMNS = [
    'round', 'col', 'cat', 'catDescription', 'row', 'customValue', 'clueText', 'correctResponse', 'isDailyDouble',
    'clueType', 'topCaption', 'bottomCaption', 'answerType', 'answerTopCaption', 'answerBottomCaption',
    'buzzerActivationMode', 'isAudioOnly', 'isAnswerAudioOnly',
]
# Короткі назви колонок зі старих таблиць Buzzinga
ALIASES = {'val': 'row', 'q': 'cluetext', 'a': 'correctresponse', 'dd': 'isdailydouble', 'type': 'cluetype'}
ROUNDS = {'1': 0, 'jeopardy': 0, '2': 1, 'double': 1, '3': 2, 'triple': 2}
TRUE = {'TRUE', 'YES', 'Y', '1'}
KINDS = {'TEXT': 'text', 'IMAGE': 'image', 'AUDIO': 'audio', 'VIDEO': 'video'}
MAX_ROUNDS, MAX_CATEGORIES, MAX_CLUES, MAX_VALUE = 3, 6, 5, 9999
MAX_CSV_MB = 5
# Завантажені в Buzzinga файли лежать у її сховищі, а в таблиці записано лише ключ
STORAGE = 'https://buzzinga.s3.us-east-2.amazonaws.com/'
STORAGE_KEY = re.compile(r'[0-9a-f]{64}')


# Buzzinga → квіз

def _decode(raw):
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        # Excel в українській Windows зберігає CSV у старому кодуванні
        return raw.decode('cp1251', errors='replace')


def _rows(raw):
    text = _decode(raw)
    header = text.split('\n', 1)[0]
    delimiter = max(',;\t', key=header.count)
    reader = csv.reader(io.StringIO(text, newline=''), delimiter=delimiter)
    try:
        names = [re.sub(r'\s+', '', name).lower() for name in next(reader, [])]
        names = [ALIASES.get(name, name) for name in names]
        if not {'round', 'cat', 'row', 'cluetext', 'correctresponse'} <= set(names):
            raise GameError('Це не таблиця Buzzinga: немає потрібних колонок')
        for cells in reader:
            if len(cells) > len(names):
                raise GameError(f'Рядок {reader.line_num}: забагато колонок')
            row = {name: cell.strip() for name, cell in zip(names, cells)}
            if row.get('round'):
                yield reader.line_num, row
    except csv.Error as err:
        raise GameError(f'Не вдалося прочитати таблицю: {err}')


def _value(row, line):
    raw = row.get('customvalue', '')
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        value = 0
    if not value.is_integer() or not 1 <= value <= MAX_VALUE:
        raise GameError(f'Рядок {line}: бали мають бути цілим числом від 1 до {MAX_VALUE}')
    return int(value)


def _kind(raw, line):
    try:
        return KINDS[raw.upper() or 'TEXT']
    except KeyError:
        raise GameError(f'Рядок {line}: невідомий тип «{raw}». Потрібен TEXT, IMAGE, AUDIO або VIDEO')


def _captions(*parts):
    return '\n'.join(part for part in parts if part)


def _media(kind, value, audio_only, media_root):
    """Повертає (шлях чи посилання YouTube, адреса, адреса файлу, який ще треба скопіювати до нас)."""
    if kind == 'video':
        link = youtube_url(value, audio=audio_only)
        if link:
            return link, link, ''
    path = value.removeprefix(media_root)
    # Власний файл сайту: квіз вивантажили звідси й повертають назад
    if path != value and MEDIA_PATH.match(path) and default_storage.exists(path):
        return path, default_storage.url(path), ''
    return '', '', STORAGE + value if STORAGE_KEY.fullmatch(value) else value


def _question(row, line, points, media_root):
    kind, answer_kind = _kind(row.get('cluetype', ''), line), _kind(row.get('answertype', ''), line)
    clue, answer = row.get('cluetext', ''), row.get('correctresponse', '')
    question = {
        'points': points, 'kind': kind, 'text': clue, 'answer': answer, 'media': '', 'mediaUrl': '',
        'answerMedia': '', 'answerMediaUrl': '', 'gift': row.get('isdailydouble', '').upper() in TRUE | {'DD'},
    }
    if kind != 'text':
        question['text'] = _captions(row.get('topcaption'), row.get('bottomcaption'))
        audio_only = row.get('isaudioonly', '').upper() in TRUE
        question['media'], question['mediaUrl'], question['mediaSource'] = _media(kind, clue, False, media_root)
        if audio_only and is_youtube(question['media']):
            question['kind'] = 'audio'
    if answer_kind != 'text':
        question['answer'] = _captions(row.get('answertopcaption'), row.get('answerbottomcaption'))
        audio_only = row.get('isansweraudioonly', '').upper() in TRUE
        question['answerMedia'], question['answerMediaUrl'], question['answerMediaSource'] = _media(
            answer_kind, answer, audio_only, media_root)
        question['answerMediaKind'] = answer_kind
    return question


def _number(raw):
    try:
        return int(float(raw))
    except (ValueError, OverflowError):
        return None


def _position(seen, round_index, row):
    """Колонка категорії: за номером, а без нього — за назвою, як це робить Buzzinga."""
    number = _number(row.get('col', ''))
    if number is not None:
        return min(max(number - 1, 0), MAX_CATEGORIES - 1)
    names = seen.setdefault(round_index, {})
    name = row.get('cat', '')
    if not name:
        return names.get(None, 0)
    names[None] = names.setdefault(name, min(len(names.keys() - {None}), MAX_CATEGORIES - 1))
    return names[None]


def parse(raw, media_root):
    """Таблиця Buzzinga → раунди й супер питання редактора. media_root — адреса файлів питань цього сайту."""
    boards = [[{'name': '', 'clues': {}} for _ in range(MAX_CATEGORIES)] for _ in range(MAX_ROUNDS)]
    values, seen, final, notes = {}, {}, None, []
    for line, row in _rows(raw):
        if row['round'].lower() == 'final':
            if row.get('cluetext') or row.get('correctresponse') or row.get('cat'):
                final = {**_question(row, line, 0, media_root), 'theme': row.get('cat', ''), 'gift': False}
            continue
        index = ROUNDS.get(row['round'].lower(), 0)
        value = _value(row, line)
        if not any(row.get(name) for name in ('cat', 'catdescription', 'cluetext', 'correctresponse')) and value is None:
            continue
        category = boards[index][_position(seen, index, row)]
        category['name'] = row.get('cat') or category['name']
        if row.get('catdescription') and not notes:
            notes.append('Описи категорій не перенесено: у нас їх немає.')
        number = _number(row.get('row', '')) or 0
        defaults = [step * 200 * (index + 1) for step in range(1, MAX_CLUES + 1)]
        place = number - 1 if 1 <= number <= MAX_CLUES else defaults.index(number) if number in defaults else 0
        if value is not None:
            values[index, place] = value
        if row.get('cluetext') or row.get('correctresponse'):
            category['clues'][place] = _question(row, line, value, media_root)
    rounds = []
    for index, board in enumerate(boards):
        themes = []
        for category in board:
            for place, question in category['clues'].items():
                if question['points'] is None:
                    # Бали в Buzzinga спільні для всього ряду табло
                    question['points'] = values.get((index, place), (place + 1) * 200 * (index + 1))
            if category['name'] or category['clues']:
                themes.append({'name': category['name'],
                               'questions': [category['clues'][place] for place in sorted(category['clues'])]})
        if themes:
            rounds.append({'name': f'Раунд {index + 1}', 'themes': themes})
    if not rounds and not final:
        raise GameError('У таблиці немає жодного питання')
    return {'rounds': rounds, 'final': final, 'notes': notes}


# Квіз → Buzzinga

def _chunks(items, size):
    return [items[start:start + size] for start in range(0, len(items), size)]


def _export_media(kind, name, absolute):
    """Повертає (тип, значення комірки, чи грає лише звук)."""
    if is_youtube(name):
        return 'VIDEO', name.removesuffix('&audio=1'), kind == 'audio' or name.endswith('&audio=1')
    if kind is None:
        kind = 'video' if name.endswith(('.mp4', '.webm')) else 'image' if name.endswith(
            ('.png', '.jpg', '.webp', '.gif')) else 'audio'
    return kind.upper(), absolute(default_storage.url(name)), False


def _clue_cells(question, absolute):
    cells = {
        'clueText': question.text, 'correctResponse': question.answer, 'clueType': 'TEXT', 'answerType': 'TEXT',
        'isAudioOnly': 'FALSE', 'isAnswerAudioOnly': 'FALSE', 'isDailyDouble': 'FALSE',
    }
    if question.kind != Question.TEXT:
        cells['topCaption'] = question.text
        cells['clueType'], cells['clueText'], audio = _export_media(question.kind, question.media.name, absolute)
        cells['isAudioOnly'] = str(audio).upper()
    if question.answer_media:
        cells['answerTopCaption'] = question.answer
        cells['answerType'], cells['correctResponse'], audio = _export_media(None, question.answer_media.name, absolute)
        cells['isAnswerAudioOnly'] = str(audio).upper()
    return cells


def _filled(question):
    return _is_filled({'kind': question.kind, 'media': question.media, 'text': question.text})


def _places(board):
    """Ряд табло для кожного питання. Однакові бали різних тем стають в один ряд, бо в Buzzinga бали ряду спільні."""
    levels = sorted({question.points for _, questions in board for question in questions})
    distinct = all(len({q.points for q in questions}) == len(questions) for _, questions in board)
    if distinct and len(levels) <= MAX_CLUES:
        return True, [{levels.index(q.points): q for q in questions} for _, questions in board]
    placed = [dict(enumerate(questions)) for _, questions in board]
    same = all(len({row[place].points for row in placed if place in row}) == 1
               for place in range(max(map(len, placed))))
    return same, placed


def export(quiz, absolute):
    """Квіз → (таблиця, примітки). absolute робить з адреси на сайті повну, щоб Buzzinga могла взяти файл."""
    boards, notes, rows = [], [], []
    for round_ in quiz.rounds.prefetch_related('themes__questions'):
        board = []
        for theme in round_.themes.all():
            questions = sorted((q for q in theme.questions.all() if _filled(q)), key=lambda q: q.points)
            board += [(theme.name, part) for part in _chunks(questions, MAX_CLUES)]
            if len(questions) > MAX_CLUES:
                notes.append(f'У темі «{theme.name}» більше {MAX_CLUES} питань, тому її поділено на кілька категорій.')
        parts = _chunks(board, MAX_CATEGORIES)
        if len(parts) > 1:
            notes.append(f'У раунді «{round_.name}» більше {MAX_CATEGORIES} категорій, тому його поділено на кілька раундів.')
        boards += parts
    if not boards:
        raise GameError('У квізі немає жодного заповненого питання')
    if len(boards) > MAX_ROUNDS:
        raise GameError(f'Buzzinga має щонайбільше {MAX_ROUNDS} раунди по {MAX_CATEGORIES} категорій і {MAX_CLUES} питань, '
                        f'а з цього квіза виходить раундів: {len(boards)}. Поділи його на кілька квізів')

    output = io.StringIO(newline='')
    writer = csv.DictWriter(output, COLUMNS, restval='')
    writer.writeheader()
    # Менше двох раундів Buzzinga не приймає
    for r, board in enumerate(boards + [[]] * (2 - len(boards)), start=1):
        same, placed = _places(board) if board else (True, [])
        if not same:
            notes.append(f'Раунд {r}: у темах різні бали, а в Buzzinga вони спільні для всього ряду. Перевір їх там.')
        for c in range(MAX_CATEGORIES):
            name, clues = (board[c][0], placed[c]) if c < len(board) else ('', {})
            for place in range(MAX_CLUES):
                row = {'round': r, 'col': c + 1, 'cat': name, 'row': place + 1, 'clueType': 'TEXT', 'answerType': 'TEXT',
                       'isDailyDouble': 'FALSE', 'isAudioOnly': 'FALSE', 'isAnswerAudioOnly': 'FALSE',
                       'buzzerActivationMode': 'none'}
                question = clues.get(place)
                if question:
                    row |= _clue_cells(question, absolute)
                    row['isDailyDouble'] = str(question.is_gift).upper()
                    if 1 <= question.points <= MAX_VALUE:
                        row['customValue'] = question.points
                    else:
                        notes.append(f'«{name}», {question.points}: у Buzzinga бали бувають лише від 1 до {MAX_VALUE}.')
                    rows.append(row)
                writer.writerow(row)
            writer.writerow({})
    final = FinalQuestion.objects.filter(quiz=quiz).first()
    row = {'round': 'final', 'clueType': 'TEXT', 'answerType': 'TEXT', 'isDailyDouble': 'FALSE', 'isAudioOnly': 'FALSE',
           'isAnswerAudioOnly': 'FALSE'}
    if final and _filled(final):
        row |= {'cat': final.theme, **_clue_cells(final, absolute)}
        rows.append(row)
    writer.writerow(row)
    media = [(row[kind], row[text]) for row in rows
             for kind, text in (('clueType', 'clueText'), ('answerType', 'correctResponse'))]
    for count, note in (
        (sum(kind == 'VIDEO' and not is_youtube(value) for kind, value in media),
         'Власних відеофайлів: {}. Buzzinga грає відео лише з YouTube, там їх треба замінити.'),
        (sum(kind == 'AUDIO' and not value.endswith('.mp3') for kind, value in media),
         'Звукових файлів не у форматі MP3: {}. Buzzinga приймає лише MP3.'),
        (sum(not row['correctResponse'] for row in rows),
         'Питань без відповіді: {}. Buzzinga вважає їх уже зіграними, допиши відповіді.'),
    ):
        if count:
            notes.append(note.format(count))
    return output.getvalue(), notes
