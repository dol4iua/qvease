"""Створює .env із випадковим SECRET_KEY під час першого запуску."""
import secrets
from pathlib import Path

env_file = Path(__file__).resolve().parent.parent / '.env'
if not env_file.exists():
    env_file.write_text(f'SECRET_KEY={secrets.token_urlsafe(64)}\n', encoding='utf-8')
