from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from quiz.models import Quiz, Tag


class Command(BaseCommand):
    help = 'Переносить квізи, акаунти й кімнати з вивантаження dumpdata в нову базу (наприклад, у Docker)'

    def add_arguments(self, parser):
        parser.add_argument('dump', help='файл, створений manage.py dumpdata')

    def handle(self, *args, dump, **options):
        # Перенесення в базу, де вже є акаунти, змішало б дві різні копії сайту
        if get_user_model().objects.exists():
            raise CommandError('Нова база вже не порожня, перенесення скасовано')
        with transaction.atomic():
            # Демо-квіз і хештеги в новій базі створили міграції, а у вивантаженні вже є свої:
            # без очищення демо-квіз задвоївся б, а хештеги зіткнулися б за назвою
            Quiz.objects.all().delete()
            Tag.objects.all().delete()
            call_command('loaddata', dump, stdout=self.stdout)
        self.stdout.write(f'Перенесено: користувачів {get_user_model().objects.count()}, '
                          f'квізів {Quiz.objects.count()}')
