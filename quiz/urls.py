from django.contrib.auth import views as auth_views
from django.urls import path
from django.views.generic import RedirectView

from . import views

urlpatterns = [
    path('', views.home, name='home'),
    path('signup', views.signup, name='signup'),
    path('login', auth_views.LoginView.as_view(), name='login'),
    path('logout', auth_views.LogoutView.as_view(), name='logout'),

    path('profile', views.profile, name='profile'),
    path('quizzes', RedirectView.as_view(pattern_name='profile')),
    path('quizzes/new', views.quiz_new, name='quiz_new'),
    path('quizzes/<int:pk>/edit', views.quiz_edit, name='quiz_edit'),
    path('quizzes/<int:pk>/visibility', views.quiz_visibility, name='quiz_visibility'),
    path('quizzes/<int:pk>/delete', views.quiz_delete, name='quiz_delete'),
    path('quizzes/<int:pk>/room', views.room_new, name='room_new'),

    path('games', views.public_games, name='public_games'),
    path('rooms', views.my_rooms, name='my_rooms'),
    path('rooms/<str:code>/delete', views.room_delete, name='room_delete'),
    path('host/<str:code>', views.host_page, name='host'),
    path('r/<str:code>', views.play_page, name='play'),

    path('api/quizzes/<int:pk>', views.quiz_api),
    path('api/quizzes/<int:pk>/buzzinga', views.quiz_buzzinga),
    path('api/media', views.upload_media),
    path('api/media/import', views.import_media),
    path('api/rooms/<str:code>/info', views.info),
    path('api/rooms/<str:code>/join-info', views.join_info),
    path('api/rooms/<str:code>/join', views.join),
    path('api/rooms/<str:code>/pong', views.pong),
    path('api/rooms/<str:code>/buzz', views.buzz),
    path('api/rooms/<str:code>/chat', views.player_chat),
    path('api/rooms/<str:code>/loaded', views.loaded),
    path('api/rooms/<str:code>/final-bet', views.final_bet),
    path('api/rooms/<str:code>/final-answer', views.final_answer),
    path('api/rooms/<str:code>/gift-choose', views.gift_choose),
    path('api/rooms/<str:code>/gift-bet', views.gift_bet),
    path('api/rooms/<str:code>/host-action', views.host_action),
    path('api/rooms/<str:code>/players/<str:player_id>/history', views.player_history),
    path('api/rooms/<str:code>/events', views.events),
]
