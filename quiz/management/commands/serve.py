import socket

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from waitress import serve

from core.wsgi import application

# Кожен відкритий екран гри тримає один потік, тому їх більше, ніж гравців у кімнаті
THREADS = 128


class Command(BaseCommand):
    help = 'Запускає квіз на waitress (один процес, відкриті кімнати працюють у його памʼяті)'

    def add_arguments(self, parser):
        parser.add_argument('--host', default='0.0.0.0')
        parser.add_argument('--port', type=int, default=3000)

    def handle(self, *args, host, port, **options):
        # Новий код зі старою базою віддає помилку 500 на кожній сторінці квіза, тому краще не запускатися
        executor = MigrationExecutor(connection)
        if executor.migration_plan(executor.loader.graph.leaf_nodes()):
            raise CommandError('База не оновлена. Спершу виконай: venv\\Scripts\\python.exe manage.py migrate')

        # На Windows waitress мовчки займає вже зайнятий порт, і запити далі йшли б у старий процес
        with socket.socket() as probe:
            probe.settimeout(0.5)
            if probe.connect_ex(('127.0.0.1', port)) == 0:
                raise CommandError(f'Порт {port} уже зайнятий: можливо, квіз уже запущено')

        self.stdout.write(f'Квіз запущено: http://localhost:{port}/')
        # send_bytes=1: події гри йдуть у браузер одразу, а не накопичуються в буфері
        # clear_untrusted_proxy_headers=False: інакше waitress прибирає X-Forwarded-Proto, і за проксі
        # з HTTPS_ONLY сайт нескінченно переадресовує на https
        # max_request_body_size: завеликий запит відхиляється одразу, ще до запису на диск
        largest_file_mb = max(settings.QUESTION_IMAGE_MAX_MB, settings.QUESTION_VIDEO_MAX_MB,
                              settings.QUESTION_AUDIO_MAX_MB)
        serve(application, host=host, port=port, threads=THREADS, send_bytes=1, clear_untrusted_proxy_headers=False,
              max_request_body_size=(largest_file_mb + 1) * 1024 * 1024)
