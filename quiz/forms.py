from urllib.parse import urlsplit

from django import forms

from . import game
from .models import Profile

SOCIAL_HOSTS = {
    'twitch': ('twitch.tv',),
    'youtube': ('youtube.com', 'youtu.be'),
    'tiktok': ('tiktok.com',),
}


class RoomForm(forms.Form):
    max_players = forms.IntegerField(
        label='Максимум гравців', min_value=1, max_value=game.MAX_PLAYERS_LIMIT, initial=5,
    )
    is_public = forms.BooleanField(
        label='Публічна гра', required=False,
        help_text='Без пароля. Гра зʼявиться в списку публічних ігор, і зайти зможе будь-хто.',
    )
    password = forms.CharField(
        label='Пароль кімнати', min_length=4, max_length=64, required=False,
        help_text='Придумай сам і передай гравцям разом із посиланням, щоб не зайшли зайві люди',
        widget=forms.TextInput(attrs={'autocomplete': 'off'}),
    )
    speed = forms.IntegerField(
        label='Швидкість появи тексту, символів за секунду', min_value=game.MIN_SPEED, max_value=game.MAX_SPEED,
        initial=game.DEFAULT_SPEED, help_text='Її можна змінити й під час гри',
    )
    answer_seconds = forms.IntegerField(
        label='Час на відповідь, секунд', min_value=0, max_value=game.MAX_ANSWER_SECONDS, required=False,
        initial=game.DEFAULT_ANSWER_SECONDS,
        help_text='Стільки часу є, щоб натиснути кнопку після появи питання, і стільки ж на саму відповідь. '
                  '0 вимикає таймер. Його можна змінити й під час гри',
    )

    def clean(self):
        cleaned = super().clean()
        if cleaned.get('answer_seconds') is None and 'answer_seconds' not in self.errors:
            cleaned['answer_seconds'] = game.DEFAULT_ANSWER_SECONDS
        if cleaned.get('is_public'):
            cleaned['password'] = ''
            self.errors.pop('password', None)
        elif not cleaned.get('password') and 'password' not in self.errors:
            self.add_error('password', 'Придумай пароль або зроби гру публічною')
        return cleaned


class ProfileForm(forms.ModelForm):
    class Meta:
        model = Profile
        fields = ('nickname', 'twitch', 'youtube', 'tiktok')
        # Звичайне поле, бо браузер у полі url відмовляє посиланню без https://, а сервер допише його сам
        widgets = {
            'twitch': forms.TextInput(attrs={'inputmode': 'url', 'placeholder': 'twitch.tv/твій_канал'}),
            'youtube': forms.TextInput(attrs={'inputmode': 'url', 'placeholder': 'youtube.com/@твій_канал'}),
            'tiktok': forms.TextInput(attrs={'inputmode': 'url', 'placeholder': 'tiktok.com/@твій_канал'}),
        }

    def clean_nickname(self):
        nickname = self.cleaned_data['nickname']
        if nickname.lower() == game.HOST_NAME.lower():
            raise forms.ValidationError('Цей нікнейм не можна використати')
        return nickname

    def clean(self):
        cleaned = super().clean()
        # Посилання бачать усі на головній, тому під виглядом соцмережі не можна поставити довільний сайт
        for field, hosts in SOCIAL_HOSTS.items():
            url = cleaned.get(field)
            if not url:
                continue
            parts = urlsplit(url)
            host = (parts.hostname or '').lower()
            allowed = parts.scheme == 'https' and any(host == name or host.endswith(f'.{name}') for name in hosts)
            if not allowed:
                self.add_error(field, f'Потрібне посилання https на {hosts[0]}')
        return cleaned
