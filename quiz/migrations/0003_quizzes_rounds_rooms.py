import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models

import quiz.models


def move_themes_to_rounds(apps, schema_editor):
    Quiz = apps.get_model('quiz', 'Quiz')
    Round = apps.get_model('quiz', 'Round')
    Theme = apps.get_model('quiz', 'Theme')
    for quiz in Quiz.objects.all():
        round_ = Round.objects.create(quiz=quiz, name='Раунд 1', order=0)
        Theme.objects.filter(pack=quiz).update(round=round_)


def mark_image_questions(apps, schema_editor):
    Question = apps.get_model('quiz', 'Question')
    Question.objects.exclude(media='').update(kind='image')
    # Раніше порядком на табло були бали
    for question in Question.objects.all():
        question.order = question.points
        question.save(update_fields=['order'])


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('quiz', '0002_demo_pack'),
    ]

    operations = [
        migrations.RenameModel('Pack', 'Quiz'),
        migrations.AlterModelOptions(
            'quiz',
            {'ordering': ['-updated_at'], 'verbose_name': 'квіз', 'verbose_name_plural': 'квізи'},
        ),
        migrations.AlterField('quiz', 'title', models.CharField(blank=True, max_length=120, verbose_name='Назва')),
        migrations.AddField(
            'quiz', 'author',
            models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                              related_name='quizzes', to=settings.AUTH_USER_MODEL, verbose_name='Автор'),
        ),
        migrations.AddField(
            'quiz', 'updated_at',
            models.DateTimeField(auto_now=True, default=django.utils.timezone.now, verbose_name='Змінено'),
            preserve_default=False,
        ),
        migrations.CreateModel(
            name='Round',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(blank=True, max_length=120, verbose_name='Назва раунду')),
                ('order', models.PositiveIntegerField(default=0, verbose_name='Порядок')),
                ('quiz', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='rounds',
                                           to='quiz.quiz', verbose_name='Квіз')),
            ],
            options={'ordering': ['order', 'id'], 'verbose_name': 'раунд', 'verbose_name_plural': 'раунди'},
        ),
        migrations.AddField(
            'theme', 'round',
            models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name='themes',
                              to='quiz.round', verbose_name='Раунд'),
        ),
        migrations.RunPython(move_themes_to_rounds, migrations.RunPython.noop),
        migrations.RemoveField('theme', 'pack'),
        migrations.AlterField(
            'theme', 'round',
            models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='themes',
                              to='quiz.round', verbose_name='Раунд'),
        ),
        migrations.AlterField('theme', 'name', models.CharField(blank=True, max_length=120, verbose_name='Назва теми')),
        migrations.RenameField('question', 'image', 'media'),
        migrations.AlterField(
            'question', 'media',
            models.FileField(blank=True, upload_to=quiz.models.question_media_path, verbose_name='Картинка або відео'),
        ),
        migrations.AddField(
            'question', 'kind',
            models.CharField(choices=[('text', 'Текст'), ('image', 'Картинка'), ('video', 'Відео')], default='text',
                             max_length=10, verbose_name='Тип'),
        ),
        migrations.AddField(
            'question', 'order',
            models.PositiveIntegerField(default=0, verbose_name='Порядок'),
        ),
        migrations.RunPython(mark_image_questions, migrations.RunPython.noop),
        migrations.AlterModelOptions(
            'question',
            {'ordering': ['order', 'id'], 'verbose_name': 'питання', 'verbose_name_plural': 'питання'},
        ),
        migrations.CreateModel(
            name='GameRoom',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('code', models.CharField(max_length=8, unique=True, verbose_name='Код')),
                ('password', models.CharField(max_length=128, verbose_name='Пароль кімнати (хеш)')),
                ('state', models.JSONField(default=dict, verbose_name='Стан гри')),
                ('created_at', models.DateTimeField(auto_now_add=True, verbose_name='Створено')),
                ('host', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='game_rooms',
                                           to=settings.AUTH_USER_MODEL, verbose_name='Ведучий')),
                ('quiz', models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL,
                                           related_name='game_rooms', to='quiz.quiz', verbose_name='Квіз')),
            ],
            options={'ordering': ['-created_at'], 'verbose_name': 'кімната', 'verbose_name_plural': 'кімнати'},
        ),
    ]
