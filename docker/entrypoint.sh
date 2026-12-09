#!/bin/sh
# Перед запуском база оновлюється: новий код зі старою базою віддавав би помилку 500
set -e
python manage.py migrate --noinput -v 0
exec "$@"
