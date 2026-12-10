import uuid
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone


def question_media_path(instance, filename):
    # Випадкове імʼя: гравець не вгадає адресу файлу до того, як питання відкриють
    return f'questions/{uuid.uuid4().hex}{Path(filename).suffix.lower()}'


# Дві функції нижче потрібні лише старій міграції 0001
def question_image_path(instance, filename):
    return question_media_path(instance, filename)


def validate_image_size(image):
    if image.size > settings.QUESTION_IMAGE_MAX_MB * 1024 * 1024:
        raise ValidationError(f'Картинка більша за {settings.QUESTION_IMAGE_MAX_MB} МБ')


class Tag(models.Model):
    name = models.CharField('Назва', max_length=40, unique=True)
    slug = models.SlugField('Адреса', max_length=40, unique=True)
    order = models.PositiveIntegerField('Порядок', default=0)

    class Meta:
        verbose_name = 'хештег'
        verbose_name_plural = 'хештеги'
        ordering = ['order', 'name']

    def __str__(self):
        return self.name


class Profile(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, verbose_name='Користувач', on_delete=models.CASCADE,
                                related_name='profile')
    nickname = models.CharField('Нікнейм', max_length=20, blank=True,
                                help_text='Під цим ніком ти заходиш у кімнати. Якщо порожньо, береться логін.')
    twitch = models.URLField('Twitch', blank=True)
    youtube = models.URLField('YouTube', blank=True)
    tiktok = models.URLField('TikTok', blank=True)

    class Meta:
        verbose_name = 'профіль'
        verbose_name_plural = 'профілі'

    def __str__(self):
        return str(self.user)

    def links(self):
        return [
            (label, url)
            for label, url in (('Twitch', self.twitch), ('YouTube', self.youtube), ('TikTok', self.tiktok))
            if url
        ]


def nickname_of(user):
    profile = getattr(user, 'profile', None)
    return (profile.nickname if profile else '') or user.get_username()[:20]


class Quiz(models.Model):
    title = models.CharField('Назва', max_length=120, blank=True)
    # Квіз без автора — приклад: його бачать усі, але редагувати може лише адмінка
    author = models.ForeignKey(settings.AUTH_USER_MODEL, verbose_name='Автор', null=True, blank=True,
                               on_delete=models.CASCADE, related_name='quizzes')
    is_public = models.BooleanField('Доступний всім', default=False)
    tags = models.ManyToManyField(Tag, verbose_name='Хештеги', blank=True, related_name='quizzes')
    created_at = models.DateTimeField('Створено', auto_now_add=True)
    updated_at = models.DateTimeField('Змінено', auto_now=True)

    class Meta:
        verbose_name = 'квіз'
        verbose_name_plural = 'квізи'
        ordering = ['-updated_at']

    def __str__(self):
        return self.title or 'Без назви'


class Round(models.Model):
    quiz = models.ForeignKey(Quiz, verbose_name='Квіз', on_delete=models.CASCADE, related_name='rounds')
    name = models.CharField('Назва раунду', max_length=120, blank=True)
    order = models.PositiveIntegerField('Порядок', default=0)

    class Meta:
        verbose_name = 'раунд'
        verbose_name_plural = 'раунди'
        ordering = ['order', 'id']

    def __str__(self):
        return f'{self.quiz}: {self.name or "Раунд"}'


class Theme(models.Model):
    round = models.ForeignKey(Round, verbose_name='Раунд', on_delete=models.CASCADE, related_name='themes')
    name = models.CharField('Назва теми', max_length=120, blank=True)
    order = models.PositiveIntegerField('Порядок', default=0, help_text='Менше число стоїть вище на табло')

    class Meta:
        verbose_name = 'тема'
        verbose_name_plural = 'теми'
        ordering = ['order', 'id']

    def __str__(self):
        return self.name or 'Без назви'


class Question(models.Model):
    TEXT = 'text'
    IMAGE = 'image'
    VIDEO = 'video'
    AUDIO = 'audio'
    KINDS = [(TEXT, 'Текст'), (IMAGE, 'Картинка'), (VIDEO, 'Відео'), (AUDIO, 'Музика або звук')]

    theme = models.ForeignKey(Theme, verbose_name='Тема', on_delete=models.CASCADE, related_name='questions')
    order = models.PositiveIntegerField('Порядок', default=0)
    points = models.IntegerField('Бали', default=100)
    kind = models.CharField('Тип', max_length=10, choices=KINDS, default=TEXT)
    text = models.TextField('Питання', max_length=2000, blank=True)
    media = models.FileField('Картинка, відео або звук', upload_to=question_media_path, blank=True)
    answer = models.TextField('Відповідь', max_length=1000, blank=True)
    answer_media = models.FileField('Картинка, відео або звук до відповіді', upload_to=question_media_path,
                                    blank=True)
    # Гравець, який останнім відповів правильно, віддає питання іншому, а той обирає ціну: номінал чи подвійну
    is_gift = models.BooleanField('Питання-дарунок', default=False)

    class Meta:
        verbose_name = 'питання'
        verbose_name_plural = 'питання'
        ordering = ['-points', 'order', 'id']

    def __str__(self):
        return f'{self.points}: {self.text[:50]}'

    def clean(self):
        if self.kind == self.TEXT and not self.text.strip():
            raise ValidationError('Додай текст питання')
        if self.kind != self.TEXT and not self.media:
            raise ValidationError('Додай файл до питання')


class FinalQuestion(models.Model):
    """Супер питання наприкінці гри: гравці ставлять бали, ще не бачачи його."""
    quiz = models.OneToOneField(Quiz, verbose_name='Квіз', on_delete=models.CASCADE, related_name='final')
    theme = models.CharField('Тема', max_length=120, blank=True,
                             help_text='Гравці бачать її, поки роблять ставки')
    kind = models.CharField('Тип', max_length=10, choices=Question.KINDS, default=Question.TEXT)
    text = models.TextField('Питання', max_length=2000, blank=True)
    media = models.FileField('Картинка, відео або звук', upload_to=question_media_path, blank=True)
    answer = models.TextField('Відповідь', max_length=1000, blank=True)
    answer_media = models.FileField('Картинка, відео або звук до відповіді', upload_to=question_media_path,
                                    blank=True)

    class Meta:
        verbose_name = 'супер питання'
        verbose_name_plural = 'супер питання'

    def __str__(self):
        return self.theme or self.text[:50] or 'Супер питання'


class MediaUpload(models.Model):
    """Облік завантажених файлів: за ним рахується місце, яке зайняв кожен користувач."""
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, verbose_name='Хто завантажив', on_delete=models.CASCADE,
                              related_name='media_uploads')
    path = models.CharField('Файл', max_length=100)
    size = models.PositiveBigIntegerField('Розмір, байт')
    created_at = models.DateTimeField('Завантажено', auto_now_add=True)

    class Meta:
        verbose_name = 'завантаження'
        verbose_name_plural = 'завантаження'
        ordering = ['-created_at']

    def __str__(self):
        return self.path


class GameRoom(models.Model):
    code = models.CharField('Код', max_length=8, unique=True)
    # Копія квіза лежить у state, тому видалення квіза не ламає вже створену кімнату
    quiz = models.ForeignKey(Quiz, verbose_name='Квіз', null=True, on_delete=models.SET_NULL, related_name='game_rooms')
    host = models.ForeignKey(settings.AUTH_USER_MODEL, verbose_name='Ведучий', on_delete=models.CASCADE,
                             related_name='game_rooms')
    # Публічна гра не має пароля й показується в списку публічних ігор
    is_public = models.BooleanField('Публічна гра', default=False)
    password = models.CharField('Пароль кімнати (хеш)', max_length=128, blank=True)
    state = models.JSONField('Стан гри', default=dict)
    created_at = models.DateTimeField('Створено', auto_now_add=True)
    updated_at = models.DateTimeField('Остання дія', default=timezone.now)

    class Meta:
        verbose_name = 'кімната'
        verbose_name_plural = 'кімнати'
        ordering = ['-created_at']

    def __str__(self):
        return self.code
