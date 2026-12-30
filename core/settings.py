"""Налаштування квізу. Усе змінне читається з .env, зразок у .env.example."""

import hashlib
import os
import socket
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.urls import reverse_lazy

BASE_DIR = Path(__file__).resolve().parent.parent

# Автоматичне завантаження змінних з .env (якщо файл існує)
env_file = BASE_DIR / '.env'
if env_file.exists():
    with open(env_file, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, v = line.split('=', 1)
                # Змінні середовища мають пріоритет над .env
                os.environ.setdefault(k.strip(), v.strip().strip("'\""))


def env_list(name, default=''):
    return [v.strip() for v in os.environ.get(name, default).split(',') if v.strip()]


def env_flag(name, default='False'):
    return os.environ.get(name, default).strip().lower() in ('1', 'true', 'yes')


def lan_addresses():
    """IP цього компʼютера в локальній мережі: за ними заходять гравці з того самого Wi-Fi."""
    try:
        addresses = socket.gethostbyname_ex(socket.gethostname())[2]
    except OSError:
        return []
    addresses = [a for a in addresses if not a.startswith('127.')]
    return sorted(addresses, key=lambda a: not a.startswith('192.168.'))


DEBUG = env_flag('DEBUG')

# Де лежать база й завантажені файли. Типово — папка проєкту
DATA_DIR = Path(os.environ.get('DATA_DIR', '').strip() or BASE_DIR)

SECRET_KEY = os.environ.get('SECRET_KEY', '').strip()
if not SECRET_KEY:
    if not DEBUG:
        raise ImproperlyConfigured('Задайте SECRET_KEY у .env (start.bat створює його сам)')
    SECRET_KEY = 'django-insecure-local-development-only'

LAN_ADDRESSES = lan_addresses()
# Адреса тунелю щоразу нова, тому дозволено весь домен quick-тунелів cloudflared
ALLOWED_HOSTS = env_list('ALLOWED_HOSTS', '127.0.0.1,localhost,testserver,.trycloudflare.com') + LAN_ADDRESSES
CSRF_TRUSTED_ORIGINS = env_list('CSRF_TRUSTED_ORIGINS', 'https://*.trycloudflare.com')

INSTALLED_APPS = [
    'unfold',
    'unfold.contrib.filters',
    'unfold.contrib.forms',
    'unfold.contrib.inlines',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'allauth',
    'allauth.account',
    'allauth.socialaccount',
    'allauth.socialaccount.providers.discord',
    'allauth.socialaccount.providers.google',
    'allauth.socialaccount.providers.twitch',
    'quiz',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    # Статика (CSS/JS) без окремого веб-сервера
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'allauth.account.middleware.AccountMiddleware',
]

ROOT_URLCONF = 'core.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'core.wsgi.application'

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': DATA_DIR / 'db.sqlite3',
    }
}
# У Docker база окрема: PostgreSQL у сусідньому контейнері (docker-compose.yml)
if os.environ.get('POSTGRES_HOST', '').strip():
    DATABASES['default'] = {
        'ENGINE': 'django.db.backends.postgresql',
        'HOST': os.environ['POSTGRES_HOST'].strip(),
        'PORT': os.environ.get('POSTGRES_PORT', '5432').strip(),
        'NAME': os.environ.get('POSTGRES_DB', 'kvizi').strip(),
        'USER': os.environ.get('POSTGRES_USER', 'kvizi').strip(),
        'PASSWORD': os.environ.get('POSTGRES_PASSWORD', ''),
        # Зʼєднання закривається після кожного запиту: потоків сервера більше, ніж дозволених зʼєднань
        'CONN_MAX_AGE': 0,
    }

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# Вхід паролем із блокуванням після 5 невдалих спроб на 15 хв: адмінка доступна й через тунель
AUTHENTICATION_BACKENDS = [
    'quiz.login_throttle.ThrottledModelBackend',
    'allauth.account.auth_backends.AuthenticationBackend',
]

LANGUAGE_CODE = 'uk'
TIME_ZONE = 'Europe/Kyiv'
USE_I18N = True
USE_TZ = True


def static_version(folder):
    digest = hashlib.sha256()
    for path in sorted(folder.rglob('*')):
        if path.is_file():
            digest.update(path.relative_to(folder).as_posix().encode() + b'\0' + path.read_bytes())
    return digest.hexdigest()[:12]


# Cloudflare дозволяє браузеру 4 години не перепитувати про скрипти й стилі, хоч би що просив сайт.
# Відбиток вмісту в адресі змінюється з кожним оновленням, тому старий код не лишається. Він стоїть на місці теки,
# а не наприкінці адреси: так нову адресу отримують і скрипти, що завантажують один одного через import
STATIC_URL = f"/static/{static_version(BASE_DIR / 'static')}/"
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATIC_ROOT.mkdir(exist_ok=True)  # WhiteNoise попереджає, якщо папки немає
STATICFILES_DIRS = [BASE_DIR / 'static']
# WhiteNoise бере файли прямо зі static/, тож collectstatic не потрібен
WHITENOISE_USE_FINDERS = True
WHITENOISE_MAX_AGE = 0


def static_cache_headers(headers, path, url):
    # Без Cloudflare: no-cache дозволяє зберігати файл, але перед використанням браузер звіряє його із сервером
    headers['Cache-Control'] = 'no-cache'


WHITENOISE_ADD_HEADERS_FUNCTION = static_cache_headers

MEDIA_URL = '/media/'
MEDIA_ROOT = DATA_DIR / 'media'
QUESTION_IMAGE_MAX_MB = 10
QUESTION_VIDEO_MAX_MB = int(os.environ.get('QUESTION_VIDEO_MAX_MB', '200'))
QUESTION_AUDIO_MAX_MB = int(os.environ.get('QUESTION_AUDIO_MAX_MB', '50'))
USER_UPLOAD_QUOTA_MB = int(os.environ.get('USER_UPLOAD_QUOTA_MB', '2048'))
UPLOAD_MIN_FREE_DISK_MB = int(os.environ.get('UPLOAD_MIN_FREE_DISK_MB', '5120'))

LOGIN_URL = 'login'
LOGIN_REDIRECT_URL = 'profile'
LOGOUT_REDIRECT_URL = 'home'
# Реєстрація авторів квізів. False — нові акаунти створюються лише в адмінці
REGISTRATION_OPEN = env_flag('REGISTRATION_OPEN', 'True')

# Вхід через Google, Discord і Twitch. Кнопка сервісу зʼявляється, лише коли в .env є його ключі
SOCIALACCOUNT_PROVIDERS = {
    provider: {'APP': {'client_id': os.environ[f'{prefix}_CLIENT_ID'].strip(),
                       'secret': os.environ[f'{prefix}_SECRET'].strip()}}
    for provider, prefix in (('google', 'GOOGLE'), ('discord', 'DISCORD'), ('twitch', 'TWITCH'))
    # Без секрету сервіс відмовляє на останньому кроці, тож кнопку без нього не показуємо
    if os.environ.get(f'{prefix}_CLIENT_ID', '').strip() and os.environ.get(f'{prefix}_SECRET', '').strip()
}
ACCOUNT_ADAPTER = 'quiz.social.AccountAdapter'
SOCIALACCOUNT_ADAPTER = 'quiz.social.SocialAccountAdapter'
# Пошту сайт не надсилає, тож і не перевіряє. Акаунти за поштою не зʼєднуються: інакше чужий сервіс
# з тією самою адресою відкрив би доступ до акаунта
ACCOUNT_EMAIL_VERIFICATION = 'none'
SOCIALACCOUNT_EMAIL_AUTHENTICATION = False
SOCIALACCOUNT_AUTO_SIGNUP = True

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

SESSION_COOKIE_AGE = 12 * 60 * 60
SESSION_COOKIE_HTTPONLY = True
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = 'same-origin'

UNFOLD = {
    'SITE_TITLE': 'Квіз',
    'SITE_HEADER': 'Квіз',
    'SITE_SUBHEADER': 'Квізи, користувачі й кімнати',
    'SITE_URL': '/',
    'SITE_FAVICONS': [
        {'rel': 'icon', 'type': 'image/svg+xml', 'href': lambda request: STATIC_URL + 'quiz/favicon.svg'},
    ],
    'SHOW_HISTORY': True,
    'SHOW_VIEW_ON_SITE': False,
    # Темна тема, а фіолетовий основний колір Unfold уже збігається з дизайном сайту
    'THEME': 'dark',
    'DASHBOARD_CALLBACK': 'quiz.admin.dashboard_callback',
    'SIDEBAR': {
        'show_search': False,
        'show_all_applications': False,
        'navigation': [
            {
                'title': 'Квіз',
                'separator': True,
                'items': [
                    {'title': 'Огляд', 'icon': 'dashboard', 'link': reverse_lazy('admin:index')},
                    {'title': 'Квізи', 'icon': 'inventory_2', 'link': reverse_lazy('admin:quiz_quiz_changelist')},
                    {'title': 'Раунди', 'icon': 'layers', 'link': reverse_lazy('admin:quiz_round_changelist')},
                    {'title': 'Теми', 'icon': 'category', 'link': reverse_lazy('admin:quiz_theme_changelist')},
                    {'title': 'Хештеги', 'icon': 'tag', 'link': reverse_lazy('admin:quiz_tag_changelist')},
                    {'title': 'Кімнати', 'icon': 'meeting_room', 'link': reverse_lazy('admin:quiz_gameroom_changelist')},
                    {'title': 'Завантаження', 'icon': 'upload_file', 'link': reverse_lazy('admin:quiz_mediaupload_changelist')},
                ],
            },
            {
                'title': 'Користувачі та права',
                'separator': True,
                'items': [
                    {'title': 'Користувачі', 'icon': 'person', 'link': reverse_lazy('admin:auth_user_changelist')},
                    {'title': 'Профілі', 'icon': 'badge', 'link': reverse_lazy('admin:quiz_profile_changelist')},
                    {'title': 'Групи', 'icon': 'group', 'link': reverse_lazy('admin:auth_group_changelist')},
                ],
            },
        ],
    },
}

# На хостингу за HTTPS: лише захищені куки й переадресація. Локально й через тунель вимкнено,
# бо ведучий заходить на http://localhost
if env_flag('HTTPS_ONLY'):
    # Адреса повернення після входу через Google, Discord чи Twitch теж має бути https
    ACCOUNT_DEFAULT_HTTP_PROTOCOL = 'https'
    SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

# Помилки — у файл logs/django.log
if not DEBUG:
    (BASE_DIR / 'logs').mkdir(exist_ok=True)
    LOGGING = {
        'version': 1,
        'disable_existing_loggers': False,
        'formatters': {'plain': {'format': '{asctime} {levelname} {name}: {message}', 'style': '{'}},
        'handlers': {
            'file': {
                'class': 'logging.handlers.RotatingFileHandler',
                'filename': BASE_DIR / 'logs' / 'django.log',
                'maxBytes': 10 * 1024 * 1024,
                'backupCount': 3,
                'formatter': 'plain',
                'encoding': 'utf-8',
                'level': 'WARNING',
            },
        },
        'root': {'handlers': ['file'], 'level': 'WARNING'},
    }
