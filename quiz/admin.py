from django.contrib import admin
from django.contrib.auth.admin import GroupAdmin as BaseGroupAdmin, UserAdmin as BaseUserAdmin
from django.contrib.auth.models import Group, User
from django.db import models
from django.db.models import Count
from django.urls import reverse
from unfold.admin import ModelAdmin, StackedInline, TabularInline
from unfold.forms import AdminPasswordChangeForm, UserChangeForm, UserCreationForm
from unfold.widgets import UnfoldAdminTextareaWidget

from .models import FinalQuestion, GameRoom, MediaUpload, Profile, Question, Quiz, Round, Tag, Theme

# Адмінка для власника сайту: користувачі, модерація квізів і кімнат. Квізи створюють у генераторі на сайті
admin.site.unregister(User)
admin.site.unregister(Group)


def dashboard_callback(request, context):
    """Огляд на головній сторінці адмінки: цифри й те, що найчастіше потрібно власнику сайту."""
    public_quizzes = Quiz.objects.filter(is_public=True)
    context.update({
        'stats': [
            {'label': 'Користувачі', 'value': User.objects.count(), 'url': reverse('admin:auth_user_changelist')},
            {'label': 'Квізи', 'value': Quiz.objects.count(), 'url': reverse('admin:quiz_quiz_changelist')},
            {'label': 'Публічні квізи', 'value': public_quizzes.count(),
             'url': f"{reverse('admin:quiz_quiz_changelist')}?is_public__exact=1"},
            {'label': 'Кімнати', 'value': GameRoom.objects.count(), 'url': reverse('admin:quiz_gameroom_changelist')},
            {'label': 'Публічні ігри', 'value': GameRoom.objects.filter(is_public=True).count(),
             'url': f"{reverse('admin:quiz_gameroom_changelist')}?is_public__exact=1"},
        ],
        'recent_quizzes': public_quizzes.select_related('author').order_by('-updated_at')[:8],
        'recent_users': User.objects.order_by('-date_joined')[:8],
    })
    return context


@admin.register(MediaUpload)
class MediaUploadAdmin(ModelAdmin):
    # Видалення запису повертає користувачу місце, але сам файл лишається на диску
    list_display = ('path', 'owner', 'size', 'created_at')
    search_fields = ('path', 'owner__username')
    readonly_fields = ('owner', 'path', 'size', 'created_at')

    def has_add_permission(self, request):
        return False


@admin.register(User)
class UserAdmin(BaseUserAdmin, ModelAdmin):
    form = UserChangeForm
    add_form = UserCreationForm
    change_password_form = AdminPasswordChangeForm


@admin.register(Group)
class GroupAdmin(BaseGroupAdmin, ModelAdmin):
    pass


class QuestionInline(TabularInline):
    model = Question
    fields = ('points', 'kind', 'text', 'answer', 'media', 'answer_media')
    extra = 0
    formfield_overrides = {
        models.TextField: {'widget': UnfoldAdminTextareaWidget(attrs={'rows': 2})},
    }


@admin.register(Theme)
class ThemeAdmin(ModelAdmin):
    list_display = ('__str__', 'round', 'order')
    list_filter = ('round__quiz',)
    search_fields = ('name', 'questions__text', 'questions__answer')
    inlines = [QuestionInline]


class ThemeInline(TabularInline):
    model = Theme
    fields = ('name', 'order')
    extra = 0
    show_change_link = True


@admin.register(Round)
class RoundAdmin(ModelAdmin):
    list_display = ('__str__', 'quiz', 'order')
    list_filter = ('quiz',)
    inlines = [ThemeInline]


class FinalQuestionInline(StackedInline):
    model = FinalQuestion
    fields = ('theme', 'kind', 'text', 'media', 'answer', 'answer_media')
    extra = 0
    formfield_overrides = {
        models.TextField: {'widget': UnfoldAdminTextareaWidget(attrs={'rows': 2})},
    }


class RoundInline(TabularInline):
    model = Round
    fields = ('name', 'order')
    extra = 0
    show_change_link = True


@admin.register(Quiz)
class QuizAdmin(ModelAdmin):
    # Власник сайту може зняти чужий квіз із головної сторінки, прибравши «Доступний всім»
    list_display = ('__str__', 'author', 'is_public', 'round_count', 'question_count', 'updated_at')
    list_editable = ('is_public',)
    list_filter = ('is_public', 'tags')
    search_fields = ('title', 'author__username')
    inlines = [RoundInline, FinalQuestionInline]

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            num_rounds=Count('rounds', distinct=True),
            num_questions=Count('rounds__themes__questions', distinct=True),
        )

    @admin.display(description='Раундів', ordering='num_rounds')
    def round_count(self, obj):
        return obj.num_rounds

    @admin.display(description='Питань', ordering='num_questions')
    def question_count(self, obj):
        return obj.num_questions


@admin.register(Tag)
class TagAdmin(ModelAdmin):
    list_display = ('name', 'slug', 'order')
    prepopulated_fields = {'slug': ('name',)}


@admin.register(Profile)
class ProfileAdmin(ModelAdmin):
    list_display = ('user', 'nickname', 'twitch', 'youtube', 'tiktok')
    search_fields = ('user__username', 'nickname')


@admin.register(GameRoom)
class GameRoomAdmin(ModelAdmin):
    list_display = ('code', 'quiz', 'host', 'is_public', 'created_at', 'updated_at')
    list_filter = ('is_public',)
    search_fields = ('code', 'host__username')
    fields = ('code', 'quiz', 'host', 'is_public', 'created_at', 'updated_at')
    readonly_fields = fields

    def has_add_permission(self, request):
        return False
