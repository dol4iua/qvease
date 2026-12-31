"""Файли питань за посиланням: YouTube вбудовується в гру, а картинки й звук з інших сайтів копіюються до нас."""
import ipaddress
import re
import socket
import time
from urllib.parse import parse_qs, urljoin, urlsplit

import certifi
import urllib3
from django.conf import settings
from django.core.files.uploadedfile import TemporaryUploadedFile

from .game import GameError

YOUTUBE_HOSTS = {'youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com', 'www.youtube-nocookie.com'}
YOUTUBE_PATH = re.compile(r'/(?:shorts|embed|live)/([\w-]{11})(?:/|$)', re.ASCII)
CLOCK = re.compile(r'(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)(?:\.\d+)?s?)?', re.ASCII)
MAX_CLIP_SECONDS = 99_999

MAX_REDIRECTS = 3
FETCH_SECONDS = 60
FETCH_CHUNK = 64 * 1024


def is_youtube(value):
    """Чи це посилання саме в тому вигляді, в якому youtube_url зберігає його в квізі."""
    return isinstance(value, str) and value != '' and youtube_url(value, audio=value.endswith('&audio=1')) == value


def _seconds(value):
    """112, 112s або 1m52s, як у посиланнях YouTube."""
    match = CLOCK.fullmatch(value.strip())
    if not match:
        return 0
    hours, minutes, seconds = (int(part or 0) for part in match.groups())
    return min(hours * 3600 + minutes * 60 + seconds, MAX_CLIP_SECONDS)


def youtube_url(raw, audio=False):
    """Зводить будь-яке посилання на YouTube до одного вигляду. Для інших адрес — порожній рядок.

    audio=True означає, що у відповіді грає лише звук."""
    raw = str(raw or '').strip()
    try:
        parts = urlsplit(raw if '://' in raw else f'https://{raw}')
        host = (parts.hostname or '').lower()
    except ValueError:
        return ''
    query = {key: values[0] for key, values in parse_qs(parts.query).items()}
    if host in ('youtu.be', 'www.youtu.be'):
        video = parts.path[1:]
    elif host in YOUTUBE_HOSTS:
        match = YOUTUBE_PATH.match(parts.path)
        video = match[1] if match else query.get('v', '')
    else:
        return ''
    if not re.fullmatch(r'[\w-]{11}', video, re.ASCII):
        return ''
    start, end = _seconds(query.get('start') or query.get('t', '')), _seconds(query.get('end', ''))
    return (
        f'https://www.youtube.com/watch?v={video}'
        + (f'&start={start}' if start else '')
        + (f'&end={end}' if end > start else '')
        + ('&audio=1' if audio else '')
    )


def media_url(file):
    """Адреса файлу питання для браузера. Посилання на YouTube лежить у тому самому полі, що й шлях до файлу."""
    if not file:
        return ''
    if is_youtube(file.name):
        return file.name
    # Браузери й Cloudflare зберігають файл за адресою, тож виправлений міграцією 0014 файл потребує нової
    return f'{file.url}?v=2' if file.name.endswith(('.mp4', '.m4a')) else file.url


def _public_address(host, port):
    """Адреса сервера в інтернеті. Внутрішні адреси заборонено: інакше через сайт можна читати нашу мережу."""
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)}
    except (OSError, UnicodeError):
        raise GameError('Сайт із файлом не знайдено')
    parsed = [ipaddress.ip_address(address) for address in addresses]
    if not parsed or any(not address.is_global or address.is_multicast for address in parsed):
        raise GameError('З цієї адреси файл узяти не можна')
    return str(parsed[0])


def fetch(url, limit_mb):
    """Завантажує файл з інтернету в тимчасовий файл. Розмір і час обмежено, вміст перевіряє editor.save_upload."""
    deadline = time.monotonic() + FETCH_SECONDS
    for _ in range(MAX_REDIRECTS + 1):
        try:
            parts = urlsplit(url)
            host, port = parts.hostname, parts.port
        except ValueError:
            host = None
        if not host or parts.scheme not in ('http', 'https') or port not in (None, 80, 443):
            raise GameError('Некоректне посилання на файл')
        port = port or (443 if parts.scheme == 'https' else 80)
        options = {'timeout': urllib3.Timeout(connect=5, read=15), 'retries': False}
        # Зʼєднуємося саме з перевіреною адресою: повторний запит DNS міг би дати вже внутрішню
        address = _public_address(host, port)
        if parts.scheme == 'https':
            pool = urllib3.HTTPSConnectionPool(address, port, server_hostname=host, assert_hostname=host,
                                               ca_certs=certifi.where(), **options)
        else:
            pool = urllib3.HTTPConnectionPool(address, port, **options)
        with pool:
            try:
                response = pool.request(
                    'GET', parts._replace(scheme='', netloc='', fragment='').geturl() or '/', redirect=False,
                    preload_content=False, headers={'Host': host, 'User-Agent': 'Mozilla/5.0 (compatible; quiz-import)'})
                if response.status in (301, 302, 303, 307, 308):
                    url = urljoin(url, response.headers.get('Location', ''))
                    continue
                if response.status != 200:
                    raise GameError(f'Файл не віддається (код {response.status})')
                return _store(response, limit_mb, deadline)
            except urllib3.exceptions.HTTPError:
                raise GameError('Не вдалося завантажити файл за посиланням')
    raise GameError('Забагато переадресацій')


def _store(response, limit_mb, deadline):
    upload = TemporaryUploadedFile('media', 'application/octet-stream', 0, None)
    for chunk in response.stream(FETCH_CHUNK, decode_content=True):
        upload.write(chunk)
        upload.size += len(chunk)
        if upload.size > limit_mb * 1024 * 1024:
            upload.close()
            raise GameError(f'Файл більший за {limit_mb} МБ', 413)
        if time.monotonic() > deadline:
            upload.close()
            raise GameError('Файл завантажується надто довго')
    upload.seek(0)
    return upload


def fetch_limit(kind):
    limits = {'image': settings.QUESTION_IMAGE_MAX_MB, 'audio': settings.QUESTION_AUDIO_MAX_MB}
    if kind not in limits:
        raise GameError('За посиланням можна взяти лише картинку або звук')
    return limits[kind]
