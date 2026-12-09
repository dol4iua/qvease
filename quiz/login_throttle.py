"""
Захист входу за паролем від перебору.
Після MAX_FAILURES невдалих спроб для одного логіна з однієї адреси вхід для них блокується на LOCK_SECONDS.
Блокування привʼязане до адреси, щоб сторонній не міг закрити власнику вхід у його акаунт.
Перебір багатьох логінів з однієї адреси зупиняє MAX_ADDRESS_FAILURES.
"""
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.signals import user_logged_in, user_login_failed
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.dispatch import receiver

MAX_FAILURES = 5
MAX_ADDRESS_FAILURES = 30
LOCK_SECONDS = 15 * 60


def client_address(request):
    """IP відвідувача. Заголовок виставляють Cloudflare і nginx, тому сервер не можна відкривати напряму в інтернет."""
    if request is None:
        return ''
    return request.headers.get('Cf-Connecting-Ip') or request.META.get('REMOTE_ADDR', '')


def _key(username, address):
    return f"login_failures:{address}:{(username or '').strip().lower()}"


def _address_key(address):
    return f'login_failures_address:{address}'


def is_locked(username, address):
    return (cache.get(_key(username, address), 0) >= MAX_FAILURES
            or cache.get(_address_key(address), 0) >= MAX_ADDRESS_FAILURES)


def _increment(key):
    cache.add(key, 0, LOCK_SECONDS)
    try:
        cache.incr(key)
    except ValueError:
        cache.set(key, 1, LOCK_SECONDS)
    cache.touch(key, LOCK_SECONDS)


class ThrottledModelBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, **kwargs):
        if username and is_locked(username, client_address(request)):
            # PermissionDenied зупиняє перевірку — пароль навіть не звіряється
            raise PermissionDenied("Забагато невдалих спроб входу")
        return super().authenticate(request, username=username, password=password, **kwargs)


@receiver(user_login_failed)
def _count_failure(sender, credentials, request=None, **kwargs):
    username = credentials.get('username')
    if not username:
        return
    address = client_address(request)
    _increment(_key(username, address))
    _increment(_address_key(address))


@receiver(user_logged_in)
def _reset_failures(sender, user, request=None, **kwargs):
    cache.delete(_key(user.get_username(), client_address(request)))
