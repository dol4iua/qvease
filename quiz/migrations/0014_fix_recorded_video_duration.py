from django.core.files.storage import default_storage
from django.db import migrations

from quiz.mp4 import fix_recorded_mp4


def fix_uploads(apps, schema_editor):
    for path in apps.get_model('quiz', 'MediaUpload').objects.values_list('path', flat=True):
        if not path.endswith(('.mp4', '.m4a')):
            continue
        try:
            with default_storage.open(path, 'r+b') as file:
                fix_recorded_mp4(file)
        except OSError as err:
            print(f'Відео {path} не виправлено: {err}')


class Migration(migrations.Migration):
    dependencies = [('quiz', '0013_clear_unverified_twitch')]

    operations = [migrations.RunPython(fix_uploads, migrations.RunPython.noop)]
