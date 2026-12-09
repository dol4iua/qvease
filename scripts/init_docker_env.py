"""Створює .env.docker для запуску в Docker: окремі ключ сайту й пароль бази.

python scripts/init_docker_env.py [--domain kvizi.example.com]
З доменом сайт чекає запитів через HTTPS (Cloudflare чи інший проксі), без нього — лише на цьому компʼютері.
Наявний файл не перезаписується, щоб пароль бази не розійшовся з уже створеною базою.
"""
import argparse
import secrets
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parent.parent / '.env.docker'


def render(domain=''):
    hosts = 'localhost,127.0.0.1' + (f',{domain}' if domain else '')
    lines = [
        '# Налаштування квізу в Docker. Файл НІКОЛИ не потрапляє в git і не пересилається в месенджерах',
        f'SECRET_KEY={secrets.token_urlsafe(64)}',
        f'POSTGRES_PASSWORD={secrets.token_urlsafe(32)}',
        'DEBUG=False',
        f'ALLOWED_HOSTS={hosts}',
        # Сайт у Docker приймає запити з будь-якої адреси, а перевірку робить ALLOWED_HOSTS
        f'CSRF_TRUSTED_ORIGINS=https://{domain}' if domain else '#CSRF_TRUSTED_ORIGINS=https://quiz.example.com',
        f'HTTPS_ONLY={"True" if domain else "False"}',
        # Безкоштовний Cloudflare пропускає запити до 100 МБ
        'QUESTION_VIDEO_MAX_MB=100',
        '# Порт на цьому компʼютері, на який роутер переадресовує гравців',
        'KVIZI_PORT=3100',
    ]
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--domain', default='', help='домен сайту, наприклад kvizi.example.com')
    args = parser.parse_args()
    if ENV_FILE.exists():
        print('.env.docker уже є, лишаю як є')
        return
    ENV_FILE.write_text(render(args.domain.strip()), encoding='utf-8')
    print('Створено .env.docker')


if __name__ == '__main__':
    main()
