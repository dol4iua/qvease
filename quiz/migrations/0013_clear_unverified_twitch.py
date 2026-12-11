from django.db import migrations


def clear_unverified(apps, schema_editor):
    # Раніше Twitch вписували вручну. Тепер посилання лише з підключеного акаунта Twitch
    Profile = apps.get_model('quiz', 'Profile')
    SocialAccount = apps.get_model('socialaccount', 'SocialAccount')
    verified = SocialAccount.objects.filter(provider='twitch').values('user_id')
    Profile.objects.exclude(twitch='').exclude(user_id__in=verified).update(twitch='')


class Migration(migrations.Migration):
    dependencies = [
        ('quiz', '0012_question_gift'),
        ('socialaccount', '0006_alter_socialaccount_extra_data'),
    ]

    operations = [migrations.RunPython(clear_unverified, migrations.RunPython.noop)]
