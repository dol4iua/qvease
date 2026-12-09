from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = 'Під час першого запуску просить створити обліковий запис власника сайту'

    def handle(self, *args, **options):
        if get_user_model().objects.filter(is_superuser=True).exists():
            return
        self.stdout.write('Створи обліковий запис власника сайту для входу в адмінку:')
        call_command('createsuperuser')
