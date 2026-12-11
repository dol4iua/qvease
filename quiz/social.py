"""Вхід через Google, Discord і Twitch (django-allauth)."""
from allauth.account.adapter import DefaultAccountAdapter
from allauth.socialaccount.adapter import DefaultSocialAccountAdapter
from django.conf import settings


class AccountAdapter(DefaultAccountAdapter):
    def is_open_for_signup(self, request):
        # Реєстрація з паролем іде через власну сторінку сайту з лімітом акаунтів на адресу
        return False


class SocialAccountAdapter(DefaultSocialAccountAdapter):
    def is_open_for_signup(self, request, sociallogin):
        return settings.REGISTRATION_OPEN
