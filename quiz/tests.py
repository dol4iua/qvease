import codecs
import csv
import io
import json
import re
import shutil
import os
import socket
import struct
import subprocess
import sys
import tempfile
import time
from datetime import timedelta
from importlib import import_module
from io import BytesIO, StringIO
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from allauth.socialaccount.models import SocialAccount

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from core.settings import static_version

from . import buzzinga, editor, game, media_links, mp4, rooms
from .game import GameError
from .login_throttle import MAX_FAILURES
from .forms import ProfileForm
from .models import FinalQuestion, GameRoom, MediaUpload, Profile, Question, Quiz, Round, Tag, Theme
from .views import CATALOG_PAGE_SIZE, JOIN_MAX_FAILURES, PUBLIC_GAME_TTL, SIGNUP_MAX_PER_HOUR

PASSWORD = 'room-pass'


def question(points=100, kind='text', text='Питання', answer='Відповідь', media=''):
    return {'points': points, 'kind': kind, 'text': text, 'answer': answer, 'media': media}


ROUNDS = [
    {
        'name': 'Перший',
        'themes': [
            {
                'name': 'Тема',
                'questions': [
                    question(100, text='Питання 1', answer='Відповідь 1'),
                    question(250, text='0123456789', answer='Відповідь 2'),
                    question(500, text='   '),
                    question(300, kind='video', text='Що за фільм?', media='/media/v.mp4'),
                    question(400, kind='image', text='', media='/media/i.png'),
                ],
            },
            {'name': 'Порожня', 'questions': [question(100, text=' ')]},
        ],
    },
    {'name': 'Другий', 'themes': [{'name': 'Тема 2', 'questions': [question(1000, text='Другий раунд')]}]},
    {'name': 'Порожній', 'themes': []},
]


def make_game(max_players=50, speed=10):
    room = game.create_room('Тест', ROUNDS, 'ABCDEF', max_players=max_players, speed=speed)
    return room, game.add_player(room, 'Аня'), game.add_player(room, 'Богдан')


def press(room, player, now=None):
    now = time.time() if now is None else now
    game.buzz(room, player, now=now)
    game.settle_buzz(room, now, force=True)


class GameRulesTests(TestCase):
    def test_empty_questions_themes_and_rounds_are_dropped(self):
        room, _, _ = make_game()
        self.assertEqual([round_['name'] for round_ in room.rounds], ['Перший', 'Другий'])
        self.assertEqual(len(room.rounds[0]['themes']), 1)
        self.assertEqual(len(room.rounds[0]['themes'][0]['questions']), 4)

    def test_media_question_needs_file(self):
        rounds = [{'name': 'r', 'themes': [{'name': 't', 'questions': [question(kind='video', media='')]}]}]
        with self.assertRaises(GameError):
            game.create_room('x', rounds, 'ABCDEF')

    def test_quiz_without_questions_does_not_start(self):
        with self.assertRaises(GameError):
            game.create_room('x', [], 'ABCDEF')

    def test_correct_adds_points_and_reveals(self):
        room, a, _ = make_game()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 1})
        press(room, a)
        game.host_action(room, {'type': 'correct'})
        self.assertEqual(a.score, 250)
        self.assertEqual(room.current.phase, 'revealed')

    def test_wrong_subtracts_below_zero_locks_player_and_lets_others_answer(self):
        room, a, b = make_game()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 0})
        press(room, a)
        game.host_action(room, {'type': 'wrong'})
        self.assertEqual(a.score, -100)
        self.assertEqual(room.current.phase, 'open')
        with self.assertRaises(GameError):
            press(room, a)
        press(room, b)
        self.assertEqual(room.current.buzzer, b.id)

    def test_only_first_buzz_wins(self):
        room, a, b = make_game()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 0})
        press(room, a)
        press(room, b)  # спізніле натискання лише показує різницю в часі
        self.assertEqual(room.current.buzzer, a.id)

    def test_answer_hidden_from_player_until_revealed(self):
        room, a, _ = make_game()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 0})
        self.assertNotIn('answer', game.view_for(room, 'player', a.id)['current'])
        self.assertEqual(game.view_for(room, 'host')['current']['answer'], 'Відповідь 1')
        game.host_action(room, {'type': 'reveal'})
        self.assertEqual(game.view_for(room, 'player', a.id)['current']['answer'], 'Відповідь 1')

    def answer_media_room(self, answer_media):
        rounds = [{'name': 'Р', 'themes': [{'name': 'Т', 'questions': [
            {**question(100), 'answer_media': answer_media},
        ]}]}]
        room = game.create_room('Тест', rounds, 'ABCDEF', speed=10)
        player = game.add_player(room, 'Аня')
        game.host_action(room, {'type': 'open', 't': 0, 'q': 0})
        return room, player

    def test_answer_media_is_secret_until_revealed(self):
        room, player = self.answer_media_room('/media/questions/a.png')
        self.assertNotIn('/media/questions/a.png', json.dumps(game.view_for(room, 'player', player.id)))
        self.assertEqual(game.view_for(room, 'host')['current']['answerMedia'], '/media/questions/a.png')
        game.host_action(room, {'type': 'reveal'})
        current = game.view_for(room, 'player', player.id)['current']
        self.assertEqual(current['answerMedia'], '/media/questions/a.png')
        self.assertEqual(current['answerMediaKind'], 'image')

    def test_answer_media_kind_follows_file_type(self):
        for path in ('/media/questions/a.mp4', '/media/questions/a.webm'):
            room, _ = self.answer_media_room(path)
            self.assertEqual(game.view_for(room, 'host')['current']['answerMediaKind'], 'video', path)
        for path in ('/media/questions/a.mp3', '/media/questions/a.m4a', '/media/questions/a.ogg',
                     '/media/questions/a.wav', '/media/questions/a.flac'):
            room, _ = self.answer_media_room(path)
            self.assertEqual(game.view_for(room, 'host')['current']['answerMediaKind'], 'audio', path)

    def test_room_from_before_answer_media_still_works(self):
        room, a, _ = make_game()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 0})
        self.assertNotIn('answer_media', game.current_question(room))
        self.assertEqual(game.view_for(room, 'host')['current']['answerMedia'], '')

    def test_view_contains_no_tokens(self):
        room, a, _ = make_game()
        self.assertNotIn(a.token, json.dumps(game.view_for(room, 'player', a.id), ensure_ascii=False))

    def test_duplicate_names_rejected(self):
        room, _, _ = make_game()
        with self.assertRaises(GameError):
            game.add_player(room, 'аня')

    def test_room_full_rejects_new_player(self):
        room, _, _ = make_game(max_players=2)
        with self.assertRaisesMessage(GameError, 'заповнена'):
            game.add_player(room, 'Третій')

    def test_kicking_answering_player_reopens_buzzers(self):
        room, a, _ = make_game()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 0})
        press(room, a)
        game.host_action(room, {'type': 'kick', 'playerId': a.id})
        self.assertEqual(room.current.phase, 'open')
        self.assertEqual(len(room.players), 1)

    def test_score_edit_validates_input(self):
        room, a, _ = make_game()
        game.host_action(room, {'type': 'setScore', 'playerId': a.id, 'score': -700})
        self.assertEqual(a.score, -700)
        with self.assertRaises(GameError):
            game.host_action(room, {'type': 'setScore', 'playerId': a.id, 'score': 'abc'})

    def test_open_rejects_bad_coordinates(self):
        room, _, _ = make_game()
        for t, q in ((5, 0), (0, 9), (-1, 0), ('0', 0), (True, 0)):
            with self.assertRaises(GameError):
                game.host_action(room, {'type': 'open', 't': t, 'q': q})


class TextRevealTests(TestCase):
    def open_text(self, speed=2):
        room, a, b = make_game(speed=speed)
        game.host_action(room, {'type': 'open', 't': 0, 'q': 1}, now=100)
        return room, a, b

    def player_text(self, room, player, now):
        return game.view_for(room, 'player', player.id, now=now)['current']['text']

    def test_player_receives_only_shown_part_of_text(self):
        room, a, _ = self.open_text(speed=2)
        self.assertEqual(self.player_text(room, a, 100), '')
        self.assertEqual(self.player_text(room, a, 102), '0123')
        self.assertEqual(self.player_text(room, a, 200), '0123456789')

    def test_mask_keeps_layout_but_hides_letters(self):
        text = 'Хто став\nпершим-другим?'
        rounds = [{'name': 'Р', 'themes': [{'name': 'Т', 'questions': [question(100, text=text)]}]}]
        room = game.create_room('Тест', rounds, 'ABCDEF', speed=1)
        player = game.add_player(room, 'Аня')
        game.host_action(room, {'type': 'open', 't': 0, 'q': 0}, now=100)
        for role, player_id in (('player', player.id), ('host', None)):
            current = game.view_for(room, role, player_id, now=102)['current']
            self.assertEqual(current['text'], 'Хт')
            self.assertEqual(current['textMask'], 'н нннн\nнннннн-ннннннн')
        game.host_action(room, {'type': 'showText'}, now=103)
        self.assertEqual(game.view_for(room, 'host', now=103)['current']['textMask'], '')

    def test_mask_is_empty_for_media_questions(self):
        room, a, _ = make_game()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 2}, now=100)
        game.host_action(room, {'type': 'mediaStart'}, now=100)
        current = game.view_for(room, 'player', a.id, now=100)['current']
        self.assertEqual(current['text'], 'Що за фільм?')
        self.assertEqual(current['textMask'], '')

    def test_host_also_receives_only_shown_part_of_text(self):
        room, _, _ = self.open_text(speed=2)
        current = game.view_for(room, 'host', now=101)['current']
        self.assertEqual(current['text'], '01')
        self.assertNotIn('23456789', json.dumps(current))

    def test_buzz_pauses_text_and_wrong_answer_continues_it(self):
        room, a, _ = self.open_text(speed=2)
        press(room, a, now=101)
        self.assertEqual(self.player_text(room, a, 150), '01')
        self.assertEqual(game.view_for(room, 'host', now=150)['current']['text'], '01')
        self.assertFalse(game.is_revealing(room, 150))
        game.host_action(room, {'type': 'wrong'}, now=150)
        self.assertEqual(self.player_text(room, a, 151), '0123')
        self.assertTrue(game.is_revealing(room, 151))

    def test_correct_answer_shows_whole_text(self):
        room, a, _ = self.open_text(speed=1)
        press(room, a, now=101)
        game.host_action(room, {'type': 'correct'}, now=102)
        self.assertEqual(self.player_text(room, a, 102), '0123456789')

    def test_changing_speed_keeps_shown_part(self):
        room, a, _ = self.open_text(speed=1)
        game.host_action(room, {'type': 'setSpeed', 'speed': 4}, now=102)
        self.assertEqual(self.player_text(room, a, 102), '01')
        self.assertEqual(self.player_text(room, a, 103), '012345')
        for bad in (0, 1000, '5', True):
            with self.assertRaises(GameError):
                game.host_action(room, {'type': 'setSpeed', 'speed': bad})

    def test_show_text_reveals_everything_without_closing(self):
        room, a, _ = self.open_text(speed=1)
        game.host_action(room, {'type': 'showText'}, now=101)
        self.assertEqual(self.player_text(room, a, 101), '0123456789')
        self.assertEqual(room.current.phase, 'open')

    def test_video_clock_runs_in_seconds_and_pauses_on_buzz(self):
        room, a, _ = make_game(speed=50)
        game.host_action(room, {'type': 'open', 't': 0, 'q': 2}, now=100)
        game.host_action(room, {'type': 'mediaStart'}, now=100)
        current = game.view_for(room, 'player', a.id, now=103)['current']
        self.assertEqual(current['mediaTime'], 3)
        self.assertEqual(current['text'], 'Що за фільм?')
        press(room, a, now=104)
        current = game.view_for(room, 'player', a.id, now=120)['current']
        self.assertEqual(current['mediaTime'], 4)
        self.assertFalse(current['playing'])

    def test_audio_plays_like_video(self):
        rounds = [{'name': 'Р', 'themes': [{'name': 'Т', 'questions': [
            question(100, kind='audio', text='Що за пісня?', media='/media/questions/a.mp3'),
        ]}]}]
        room = game.create_room('Тест', rounds, 'ABCDEF')
        a = game.add_player(room, 'Аня')
        game.host_action(room, {'type': 'open', 't': 0, 'q': 0}, now=100)
        game.host_action(room, {'type': 'mediaStart'}, now=100)
        current = game.view_for(room, 'player', a.id, now=103)['current']
        self.assertEqual(current['kind'], 'audio')
        self.assertEqual(current['media'], '/media/questions/a.mp3')
        self.assertEqual(current['mediaTime'], 3)
        # Довжини пісні сервер не знає, тому таймера до натискання немає
        self.assertIsNone(current['timerLeft'])
        press(room, a, now=104)
        current = game.view_for(room, 'player', a.id, now=120)['current']
        self.assertEqual(current['mediaTime'], 4)
        self.assertFalse(current['playing'])

    def test_audio_question_without_file_is_skipped(self):
        rounds = [{'name': 'Р', 'themes': [{'name': 'Т', 'questions': [
            question(100, kind='audio', text='Без файлу'), question(200),
        ]}]}]
        room = game.create_room('Тест', rounds, 'ABCDEF')
        self.assertEqual([q['points'] for q in room.rounds[0]['themes'][0]['questions']], [200])


class RoundsTests(TestCase):
    def test_second_round_shows_its_own_board(self):
        room, a, _ = make_game()
        game.host_action(room, {'type': 'round', 'index': 1})
        view = game.view_for(room, 'player', a.id)
        self.assertEqual(view['themes'][0]['name'], 'Тема 2')
        game.host_action(room, {'type': 'open', 't': 0, 'q': 0})
        press(room, a)
        game.host_action(room, {'type': 'correct'})
        self.assertEqual(a.score, 1000)

    def test_used_cells_are_tracked_per_round(self):
        room, _, _ = make_game()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 0})
        game.host_action(room, {'type': 'close'})
        view = game.view_for(room, 'host')
        self.assertTrue(view['themes'][0]['cells'][0]['used'])
        self.assertEqual([round_['left'] for round_ in view['rounds']], [3, 1])
        game.host_action(room, {'type': 'round', 'index': 1})
        self.assertFalse(game.view_for(room, 'host')['themes'][0]['cells'][0]['used'])

    def test_cannot_switch_round_during_question_or_to_missing_one(self):
        room, _, _ = make_game()
        with self.assertRaises(GameError):
            game.host_action(room, {'type': 'round', 'index': 9})
        game.host_action(room, {'type': 'open', 't': 0, 'q': 0})
        with self.assertRaises(GameError):
            game.host_action(room, {'type': 'round', 'index': 1})


class TimerAndPauseTests(TestCase):
    def open_text(self, seconds=10, speed=2):
        room, a, b = make_game(speed=speed)
        room.answer_seconds = seconds
        game.host_action(room, {'type': 'open', 't': 0, 'q': 1}, now=100)  # 10 символів: текст іде 5 секунд
        return room, a, b

    def left(self, room, now):
        return game.view_for(room, 'host', now=now)['current']['timerLeft']

    def test_timer_waits_for_text_then_counts(self):
        room, _, _ = self.open_text()
        self.assertEqual(self.left(room, 103), 10)
        self.assertEqual(self.left(room, 105), 10)
        self.assertEqual(self.left(room, 108), 7)
        current = game.view_for(room, 'host', now=103)['current']
        self.assertEqual(current['timerStartsIn'], 2)

    def test_button_closes_when_time_is_out_until_host_adds_time(self):
        room, a, _ = self.open_text()
        self.assertEqual(self.left(room, 200), 0)
        with self.assertRaises(GameError) as caught:
            press(room, a, now=200)
        self.assertIn('Час', caught.exception.message)
        game.host_action(room, {'type': 'restartTimer'}, now=200)
        self.assertEqual(self.left(room, 203), 7)
        press(room, a, now=204)
        self.assertEqual(room.current.buzzer, a.id)

    def test_buzz_gives_full_time_for_answer_and_expiry_changes_nothing_by_itself(self):
        room, a, _ = self.open_text()
        press(room, a, now=108)
        self.assertEqual(self.left(room, 108), 10)
        self.assertEqual(self.left(room, 112), 6)
        self.assertEqual(self.left(room, 500), 0)
        self.assertEqual(room.current.phase, 'buzzed')
        self.assertEqual(a.score, 0)

    def test_wrong_answer_gives_others_fresh_time_after_text(self):
        room, a, b = self.open_text()
        press(room, a, now=101)  # показано 2 символи
        game.host_action(room, {'type': 'wrong'}, now=150)
        self.assertEqual(self.left(room, 152), 10)  # ще 4 секунди йде текст
        self.assertEqual(self.left(room, 156), 8)
        press(room, b, now=156)

    def test_pause_stops_text_timer_and_button(self):
        room, a, _ = self.open_text()
        game.host_action(room, {'type': 'pause', 'paused': True}, now=101)
        for now in (101, 150):
            view = game.view_for(room, 'player', a.id, now=now)['current']
            self.assertEqual(view['text'], '01')
            self.assertTrue(view['paused'])
            self.assertFalse(view['playing'])
            self.assertIsNone(view['timerStartsIn'])
        self.assertFalse(game.is_revealing(room, 150))
        with self.assertRaises(GameError) as caught:
            press(room, a, now=150)
        self.assertIn('паузу', caught.exception.message)
        game.host_action(room, {'type': 'pause', 'paused': False}, now=200)
        self.assertEqual(game.view_for(room, 'player', a.id, now=201)['current']['text'], '0123')
        press(room, a, now=201)

    def test_pause_keeps_time_left_during_counting(self):
        room, _, _ = self.open_text()
        game.host_action(room, {'type': 'pause', 'paused': True}, now=108)
        self.assertEqual(self.left(room, 500), 7)
        game.host_action(room, {'type': 'pause', 'paused': False}, now=500)
        self.assertEqual(self.left(room, 502), 5)

    def test_pause_during_answer_gives_more_time(self):
        room, a, _ = self.open_text()
        press(room, a, now=108)
        game.host_action(room, {'type': 'pause', 'paused': True}, now=112)
        self.assertEqual(self.left(room, 900), 6)
        game.host_action(room, {'type': 'pause', 'paused': False}, now=900)
        self.assertEqual(self.left(room, 901), 5)
        self.assertEqual(room.current.buzzer, a.id)

    def test_pause_survives_judging_until_host_removes_it(self):
        room, a, b = self.open_text()
        press(room, a, now=101)
        game.host_action(room, {'type': 'pause', 'paused': True}, now=102)
        game.host_action(room, {'type': 'wrong'}, now=103)
        self.assertTrue(room.current.paused)
        with self.assertRaises(GameError):
            press(room, b, now=104)
        self.assertEqual(game.view_for(room, 'host', now=150)['current']['text'], '01')

    def test_reveal_clears_pause_and_pause_needs_open_question(self):
        room, _, _ = self.open_text()
        game.host_action(room, {'type': 'pause', 'paused': True}, now=101)
        game.host_action(room, {'type': 'reveal'}, now=102)
        self.assertFalse(room.current.paused)
        self.assertIsNone(self.left(room, 102))
        with self.assertRaises(GameError):
            game.host_action(room, {'type': 'pause', 'paused': True}, now=103)
        game.host_action(room, {'type': 'close'}, now=103)
        with self.assertRaises(GameError):
            game.host_action(room, {'type': 'pause', 'paused': True}, now=103)

    def test_no_timer_when_disabled(self):
        room, a, _ = self.open_text(seconds=0)
        self.assertIsNone(self.left(room, 500))
        press(room, a, now=500)
        self.assertIsNone(self.left(room, 600))

    def test_host_changes_duration_live_and_bad_values_fail(self):
        room, a, _ = self.open_text()
        game.host_action(room, {'type': 'setAnswerSeconds', 'seconds': 30}, now=200)
        self.assertEqual(room.answer_seconds, 30)
        self.assertEqual(self.left(room, 205), 25)
        for bad in (-1, game.MAX_ANSWER_SECONDS + 1, '5', True, None):
            with self.assertRaises(GameError):
                game.host_action(room, {'type': 'setAnswerSeconds', 'seconds': bad})

    def test_video_has_timer_only_after_buzz(self):
        room, a, _ = make_game()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 2}, now=100)
        game.host_action(room, {'type': 'mediaStart'}, now=100)
        self.assertIsNone(self.left(room, 500))
        press(room, a, now=500)
        self.assertEqual(self.left(room, 505), game.DEFAULT_ANSWER_SECONDS - 5)

    def test_image_timer_starts_at_once(self):
        room, _, _ = make_game()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 3}, now=100)
        self.assertEqual(self.left(room, 105), game.DEFAULT_ANSWER_SECONDS - 5)

    def test_timer_and_pause_survive_restart(self):
        room, a, _ = self.open_text()
        press(room, a, now=108)
        game.host_action(room, {'type': 'pause', 'paused': True}, now=112)
        restored = game.from_state(json.loads(json.dumps(game.to_state(room))), now=5000)
        self.assertEqual(game.timer_left(restored, 6000), 6)
        self.assertTrue(restored.current.paused)
        room, a, _ = self.open_text()
        press(room, a, now=108)
        game.host_action(room, {'type': 'pause', 'paused': False}, now=109)
        room.current.timer_left = 4
        restored = game.from_state(json.loads(json.dumps(game.to_state(room))), now=5000)
        self.assertEqual(game.timer_left(restored, 5001), 3)

    def test_old_saved_room_without_timer_fields_loads(self):
        room, a, _ = self.open_text()
        state = json.loads(json.dumps(game.to_state(room)))
        del state['answer_seconds']
        for key in ('paused', 'timer_left', 'timer_since'):
            del state['current'][key]
        restored = game.from_state(state, now=200)
        self.assertEqual(restored.answer_seconds, game.DEFAULT_ANSWER_SECONDS)
        self.assertFalse(restored.current.paused)


class PingCompensationTests(TestCase):
    def open_game(self, ping_a=None, ping_b=None):
        room, a, b = make_game(speed=2)
        room.answer_seconds = 10
        for player, ping in ((a, ping_a), (b, ping_b)):
            if ping is not None:
                game.record_latency(player, ping)
        game.host_action(room, {'type': 'open', 't': 0, 'q': 1}, now=100)
        return room, a, b

    def test_lower_real_reaction_wins_despite_later_arrival(self):
        room, a, b = self.open_game(ping_a=0.02, ping_b=0.12)
        game.buzz(room, a, now=101.00)
        game.buzz(room, b, now=101.05)
        self.assertFalse(game.settle_buzz(room, 101.24))
        self.assertEqual(room.current.phase, 'open')
        self.assertTrue(game.settle_buzz(room, 101.25))
        self.assertEqual(room.current.buzzer, b.id)
        self.assertEqual(room.current.phase, 'buzzed')

    def test_first_arrival_wins_when_difference_is_bigger_than_ping(self):
        room, a, b = self.open_game(ping_a=0.02, ping_b=0.12)
        game.buzz(room, a, now=101.00)
        game.buzz(room, b, now=101.20)
        game.settle_buzz(room, 101.25)
        self.assertEqual(room.current.buzzer, a.id)

    def test_unknown_ping_counts_as_zero_and_tie_goes_to_first(self):
        room, a, b = self.open_game()
        game.buzz(room, a, now=101.00)
        game.buzz(room, b, now=101.00)
        game.settle_buzz(room, 101.25)
        self.assertEqual(room.current.buzzer, a.id)

    def test_compensation_is_capped(self):
        room, a, b = self.open_game(ping_a=0, ping_b=30)
        game.buzz(room, a, now=101.00)
        game.buzz(room, b, now=101.24)
        game.settle_buzz(room, 101.25)
        self.assertEqual(room.current.buzzer, b.id)  # 101.24 - 0.25 менше за 101.00
        room, a, b = self.open_game(ping_a=0, ping_b=30)
        game.buzz(room, a, now=101.00)
        game.buzz(room, b, now=101.25)  # вікно вже закрите, і поправка не допоможе
        self.assertEqual(room.current.buzzer, a.id)

    def test_chat_shows_order_gap_and_ping(self):
        room, a, b = self.open_game(ping_a=0.02)
        game.record_latency(b, 0.12)
        game.buzz(room, a, now=101.00)
        game.buzz(room, b, now=101.05)
        game.settle_buzz(room, 101.25)
        log = [message for message in room.chat if message['role'] == 'buzz']
        self.assertEqual(len(log), 1)
        self.assertEqual(log[0]['presses'], [
            {'name': 'Богдан', 'gapMs': 0, 'pingMs': 120, 'travelMs': None, 'reactionMs': None},
            {'name': 'Аня', 'gapMs': 50, 'pingMs': 20, 'travelMs': None, 'reactionMs': None},
        ])
        self.assertEqual(log[0]['time'], 101.25)

    def race(self, room, player, now):
        return [(e['name'], e['gapMs']) for e in game.view_for(room, 'player', player.id, now=now)['current']['race']]

    def test_everyone_sees_how_much_faster_winner_was(self):
        room, a, b = self.open_game(ping_a=0.02, ping_b=0.12)
        game.buzz(room, a, now=101.00)
        game.buzz(room, b, now=101.05)
        self.assertEqual(self.race(room, a, 101.1), [])  # поки переможця не обрано, ніхто нічого не бачить
        game.settle_buzz(room, 101.25)
        self.assertEqual(self.race(room, a, 101.3), [('Богдан', 0), ('Аня', 50)])
        game.host_action(room, {'type': 'wrong'}, now=102)
        self.assertEqual(self.race(room, a, 102), [])

    def test_late_press_is_shown_but_does_not_change_winner(self):
        room, a, b = self.open_game()
        c = game.add_player(room, 'Віра')
        game.buzz(room, a, now=101.00)
        game.buzz(room, c, now=101.90)
        game.buzz(room, b, now=101.60)
        game.buzz(room, b, now=101.95)  # друге натискання того самого гравця нічого не міняє
        self.assertEqual(self.race(room, a, 102), [('Аня', 0), ('Богдан', 600), ('Віра', 900)])
        self.assertEqual(room.current.buzzer, a.id)
        # Спроба тих, хто спізнився, лишається: після помилки вони можуть відповідати
        game.host_action(room, {'type': 'wrong'}, now=102)
        press(room, b, now=103)
        self.assertEqual(self.race(room, a, 103), [('Богдан', 0)])

    def test_press_after_late_window_or_used_attempt_is_rejected(self):
        room, a, b = self.open_game()
        press(room, a, now=101)
        with self.assertRaises(GameError):
            game.buzz(room, b, now=101.1 + game.LATE_PRESS_SECONDS)
        game.host_action(room, {'type': 'wrong'}, now=104)
        press(room, b, now=105)
        with self.assertRaises(GameError):
            game.buzz(room, a, now=105.1)

    def test_browser_shows_race_to_host_and_players(self):
        script = (settings.BASE_DIR / 'static/quiz/js/game.js').read_text(encoding='utf-8')
        self.assertEqual(script.count('this.renderRace(),'), 2)
        self.assertIn(f'const LATE_PRESS_MS = {game.LATE_PRESS_SECONDS * 1000};', script)

    def test_chat_says_when_ping_is_unknown(self):
        room, a, _ = self.open_game()
        press(room, a, now=101)
        self.assertEqual(room.chat[-1]['presses'][0]['pingMs'], None)

    def test_median_ignores_spike_and_old_samples_are_dropped(self):
        _, a, _ = make_game()
        for sample in [0.02] * 3 + [5.0] + [0.04] * 3:
            game.record_latency(a, sample)
        self.assertEqual(game.ping_of(a), 0.04)
        for _ in range(game.LATENCY_SAMPLES):
            game.record_latency(a, 0.1)
        self.assertEqual(len(a.latency_samples), game.LATENCY_SAMPLES)
        self.assertEqual(game.ping_of(a), 0.1)

    def test_first_press_freezes_text_and_only_presser_sees_pressed(self):
        room, a, b = self.open_game()
        game.buzz(room, a, now=101)
        for now in (101.1, 150):
            self.assertEqual(game.view_for(room, 'player', b.id, now=now)['current']['text'], '01')
        self.assertTrue(game.view_for(room, 'player', a.id, now=101.1)['current']['pressed'])
        current = game.view_for(room, 'player', b.id, now=101.1)['current']
        self.assertFalse(current['pressed'])
        self.assertIsNone(current['buzzer'])
        self.assertNotIn('pressed', json.dumps(game.view_for(room, 'host', now=150)['players']))

    def test_repeated_press_does_not_replace_first_time(self):
        room, a, b = self.open_game(ping_a=0.1, ping_b=0.1)
        game.buzz(room, a, now=101.00)
        game.buzz(room, b, now=101.01)
        game.buzz(room, a, now=101.2)
        game.settle_buzz(room, 101.25)
        self.assertEqual(room.current.buzzer, a.id)

    def test_answer_timer_starts_when_window_closes(self):
        room, a, _ = self.open_game()
        game.buzz(room, a, now=101)
        self.assertIsNone(game.view_for(room, 'host', now=101.1)['current']['timerStartsIn'])
        game.settle_buzz(room, 101.25)
        self.assertEqual(game.timer_left(room, 103.25), 8)

    def test_locked_out_player_cannot_join_window(self):
        room, a, b = self.open_game()
        press(room, a, now=101)
        game.host_action(room, {'type': 'wrong'}, now=102)
        game.buzz(room, b, now=103)
        with self.assertRaises(GameError):
            game.buzz(room, a, now=103.1)
        game.settle_buzz(room, 103.25)
        self.assertEqual(room.current.buzzer, b.id)

    def test_host_action_closes_window_at_once(self):
        room, a, _ = self.open_game()
        game.buzz(room, a, now=101)
        game.host_action(room, {'type': 'correct'}, now=101.1)
        self.assertEqual(a.score, 250)
        self.assertEqual(room.current.phase, 'revealed')
        room, a, _ = self.open_game()
        game.buzz(room, a, now=101)
        game.host_action(room, {'type': 'kick', 'playerId': a.id}, now=101.1)
        self.assertEqual(room.current.phase, 'open')
        self.assertIsNone(room.current.window_ends)

    def test_ping_is_private_and_not_saved_but_window_is(self):
        room, a, b = self.open_game(ping_a=0.05)
        game.buzz(room, a, now=101)
        self.assertNotIn('latency', json.dumps(game.view_for(room, 'host', now=101)))
        state = json.loads(json.dumps(game.to_state(room)))
        self.assertNotIn('latency_samples', state['players'][0])
        restored = game.from_state(state, now=500)
        self.assertEqual(restored.players[0].latency_samples, [])
        self.assertTrue(game.settle_buzz(restored, 500))
        self.assertEqual(restored.current.buzzer, a.id)


class ClientPressTimeTests(TestCase):
    CLIENT_AHEAD = 1000  # годинник браузера спішить на стільки секунд

    def open_game(self, is_public=False, ping_a=0.1, ping_b=0.1):
        room, a, b = make_game(speed=2)
        room.is_public = is_public
        room.answer_seconds = 10
        for player, ping in ((a, ping_a), (b, ping_b)):
            game.record_latency(player, ping)
            game.record_clock(player, 50 + ping / 2 + self.CLIENT_AHEAD, 50, ping)
        game.host_action(room, {'type': 'open', 't': 0, 'q': 1}, now=100)
        return room, a, b

    def client_clock(self, server_time):
        return server_time + self.CLIENT_AHEAD

    def last_presses(self, room):
        return room.chat[-1]['presses']

    def test_clock_offset_comes_from_fastest_sample(self):
        _, a, _ = make_game()
        self.assertIsNone(game.clock_offset(a))
        game.record_clock(a, 1050.5, 50, 1.0)  # 1000 плюс шум
        game.record_clock(a, 1060.01, 60, 0.02)
        self.assertEqual(game.clock_offset(a), 1000)
        for bad in (None, 'x', True, float('inf'), float('nan')):
            game.record_clock(a, bad, 70, 0.001)
        self.assertEqual(len(a.clock_samples), 2)

    def test_network_spike_of_one_press_does_not_decide(self):
        # Аня натиснула раніше, але саме це натискання застрягло в мережі. Прихід мінус типовий пінг віддав би Богдану
        room, a, b = self.open_game()
        game.buzz(room, b, now=101.05, client_time=self.client_clock(101.03))
        game.buzz(room, a, now=101.10, client_time=self.client_clock(101.00))
        game.settle_buzz(room, 101.30)
        self.assertEqual(room.current.buzzer, a.id)
        self.assertEqual([p['travelMs'] for p in self.last_presses(room)], [100, 20])
        self.assertEqual([p['gapMs'] for p in self.last_presses(room)], [0, 30])

    def test_time_too_far_in_past_is_ignored(self):
        room, a, b = self.open_game()
        game.buzz(room, a, now=101.00, client_time=self.client_clock(101.00))
        game.buzz(room, b, now=101.05, client_time=self.client_clock(50))
        game.settle_buzz(room, 101.30)
        self.assertEqual(room.current.buzzer, a.id)
        self.assertIsNone(self.last_presses(room)[1]['travelMs'])

    def test_cheater_gains_no_more_than_cap(self):
        room, a, b = self.open_game(ping_b=30)
        game.buzz(room, a, now=101.00, client_time=self.client_clock(101.00))  # 101.00 мінус половина пінгу 0.1
        game.buzz(room, b, now=101.01, client_time=self.client_clock(100.95))  # не раніше за 101.01 мінус 0.25
        self.assertAlmostEqual(room.current.pressed[1]['claimed'], 100.95)
        game.settle_buzz(room, 101.30)
        self.assertEqual(self.last_presses(room)[0]['name'], 'Богдан')
        self.assertEqual(self.last_presses(room)[1]['gapMs'], 190)

    def test_future_time_is_trimmed_within_tolerance_and_ignored_beyond(self):
        room, a, b = self.open_game()
        game.buzz(room, a, now=101.00, client_time=self.client_clock(101.03))
        self.assertEqual(room.current.pressed[0]['claimed'], 101.00)
        game.buzz(room, b, now=101.01, client_time=self.client_clock(102))
        self.assertIsNone(room.current.pressed[1]['claimed'])

    def test_bad_values_fall_back_to_server_time(self):
        for bad in (None, 'зараз', True, float('nan'), float('inf'), [1]):
            room, a, _ = self.open_game()
            game.buzz(room, a, now=101, client_time=bad, reaction_ms=100)
            self.assertIsNone(room.current.pressed[0]['claimed'])
            self.assertIsNone(room.current.pressed[0]['reactionMs'])

    def test_no_clock_samples_falls_back_to_server_time(self):
        room, a, _ = make_game(speed=2)
        game.host_action(room, {'type': 'open', 't': 0, 'q': 1}, now=100)
        game.buzz(room, a, now=101, client_time=101)
        self.assertIsNone(room.current.pressed[0]['claimed'])

    def test_reaction_is_shown_only_when_valid(self):
        room, a, b = self.open_game()
        game.buzz(room, a, now=101, client_time=self.client_clock(101), reaction_ms=340.4)
        game.buzz(room, b, now=101.01, client_time=self.client_clock(101), reaction_ms=-5)
        game.settle_buzz(room, 101.30)
        self.assertEqual(sorted(str(p['reactionMs']) for p in self.last_presses(room)), ['340', 'None'])
        room, a, _ = self.open_game()
        game.buzz(room, a, now=101, client_time=self.client_clock(101), reaction_ms=game.MAX_REACTION_MS + 1)
        self.assertIsNone(room.current.pressed[0]['reactionMs'])

    def test_public_game_never_trusts_browser(self):
        room, a, b = self.open_game(is_public=True)
        game.buzz(room, a, now=101.00, client_time=self.client_clock(101.00), reaction_ms=100)
        game.buzz(room, b, now=101.05, client_time=self.client_clock(100.80), reaction_ms=1)
        self.assertEqual([p['claimed'] for p in room.current.pressed], [None, None])
        game.settle_buzz(room, 101.30)
        self.assertEqual(room.current.buzzer, a.id)
        self.assertEqual(self.last_presses(room)[0]['reactionMs'], None)

    def test_clock_samples_are_private_and_not_saved(self):
        room, a, _ = self.open_game()
        self.assertNotIn('clock', json.dumps(game.view_for(room, 'host', now=100)))
        state = json.loads(json.dumps(game.to_state(room)))
        self.assertNotIn('clock_samples', state['players'][0])
        self.assertEqual(game.from_state(state, now=200).players[0].clock_samples, [])

    def test_open_window_survives_restart(self):
        room, a, _ = self.open_game()
        game.buzz(room, a, now=101)
        restored = game.from_state(json.loads(json.dumps(game.to_state(room))), now=200)
        self.assertTrue(game.settle_buzz(restored, 200))
        self.assertEqual(restored.current.buzzer, a.id)


class ScoreHistoryTests(TestCase):
    def history(self, room):
        return [message for message in room.chat if message['role'] == 'score']

    def test_answers_are_written_with_points_and_time(self):
        room, a, b = make_game()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 1}, now=100)
        press(room, a, now=101)
        game.host_action(room, {'type': 'wrong'}, now=102)
        press(room, b, now=103)
        game.host_action(room, {'type': 'correct'}, now=104)
        lines = self.history(room)
        self.assertEqual([(m['name'], m['delta'], m['time']) for m in lines], [('Аня', -250, 102), ('Богдан', 250, 104)])
        self.assertEqual(lines[0]['text'], 'Тема, 250')

    def test_pass_writes_nothing_and_manual_score_is_written(self):
        room, a, _ = make_game()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 1}, now=100)
        press(room, a, now=101)
        game.host_action(room, {'type': 'pass'}, now=102)
        self.assertEqual(self.history(room), [])
        game.host_action(room, {'type': 'setScore', 'playerId': a.id, 'score': 70}, now=103)
        game.host_action(room, {'type': 'setScore', 'playerId': a.id, 'score': 70}, now=104)
        self.assertEqual([(m['delta'], m['time']) for m in self.history(room)], [(70, 103)])

    def test_history_survives_restart(self):
        room, a, _ = make_game()
        game.host_action(room, {'type': 'setScore', 'playerId': a.id, 'score': 5}, now=103)
        restored = game.from_state(json.loads(json.dumps(game.to_state(room))), now=200)
        self.assertEqual(self.history(restored)[0]['delta'], 5)


class PlayerHistoryTests(TestCase):
    """Ведучий відкриває картку гравця й бачить усі його відповіді та зміни балів."""

    def answer(self, room, player, q, action, said=None, now=100):
        game.host_action(room, {'type': 'open', 't': 0, 'q': q}, now=now)
        press(room, player, now=now + 1)
        if said:
            game.add_chat(room, player.name, 'player', said, player_id=player.id)
        game.host_action(room, {'type': action}, now=now + 2)

    def test_history_has_question_said_answer_and_points(self):
        room, a, b = make_game()
        self.answer(room, a, 1, 'wrong', said='не те')
        press(room, b, now=103)
        game.add_chat(room, b.name, 'player', 'те', player_id=b.id)
        game.host_action(room, {'type': 'correct'}, now=104)
        question = room.rounds[0]['themes'][0]['questions'][1]
        entry, = game.player_history(room, a.id)
        self.assertEqual((entry['result'], entry['delta'], entry['score'], entry['time']), ('wrong', -250, -250, 102))
        self.assertEqual((entry['round'], entry['theme'], entry['text'], entry['answer'], entry['said']),
                         ('Перший', 'Тема', question['text'], question['answer'], ['не те']))
        # Чужа відповідь на те саме питання не потрапляє до іншого гравця
        entry, = game.player_history(room, b.id)
        self.assertEqual((entry['delta'], entry['said']), (250, ['те']))

    def test_newest_first_with_unjudged_and_manual_changes(self):
        room, a, _ = make_game()
        self.answer(room, a, 1, 'pass')
        game.host_action(room, {'type': 'close'}, now=105)
        self.answer(room, a, 3, 'reveal', now=110)
        game.host_action(room, {'type': 'close'}, now=115)
        game.host_action(room, {'type': 'setScore', 'playerId': a.id, 'score': 70}, now=120)
        game.host_action(room, {'type': 'setScore', 'playerId': a.id, 'score': 70}, now=121)
        history = game.player_history(room, a.id)
        self.assertEqual([(e['result'], e['delta']) for e in history], [('manual', 70), ('pass', 0), ('pass', 0)])
        self.assertNotIn('text', history[0])

    def test_gift_answer_written_without_button_is_kept(self):
        room, a, _ = make_game()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 1}, now=100)
        room.current.gift_to, room.current.gift_stake = a.id, 500
        game.add_chat(room, a.name, 'player', 'моя відповідь', player_id=a.id)
        game.host_action(room, {'type': 'correct'}, now=102)
        entry, = game.player_history(room, a.id)
        self.assertEqual((entry['gift'], entry['delta'], entry['said']), (True, 500, ['моя відповідь']))

    def test_final_answer_is_in_history(self):
        room, a, _ = make_game()
        room.final_question = FINAL
        a.score = 100
        game.host_action(room, {'type': 'finalStart'}, now=100)
        game.final_bet(room, a, 40, now=101)
        game.final_answer(room, a, 'Марс', now=102)
        game.host_action(room, {'type': 'finalJudge', 'correct': False}, now=103)
        entry, = game.player_history(room, a.id)
        self.assertEqual((entry['result'], entry['delta'], entry['score'], entry['said'], entry['answer']),
                         ('finalWrong', -40, 60, ['Марс'], 'Юпітер'))

    def test_history_survives_restart_and_old_rooms_open(self):
        room, a, _ = make_game()
        self.answer(room, a, 1, 'correct')
        state = json.loads(json.dumps(game.to_state(room)))
        self.assertEqual(game.player_history(game.from_state(state, now=200), a.id), game.player_history(room, a.id))
        for player in state['players']:
            del player['history']
        del state['current']['said']
        self.assertEqual(game.player_history(game.from_state(state, now=200), a.id), [])

    def test_players_do_not_receive_history(self):
        room, a, b = make_game()
        self.answer(room, a, 1, 'wrong', said='секрет')
        self.assertNotIn('history', json.dumps(game.view_for(room, 'player', b.id, now=103)))
        self.assertNotIn('said', json.dumps(game.view_for(room, 'player', b.id, now=103)))


class ChatTests(TestCase):
    def test_message_from_answering_player_is_marked(self):
        room, a, b = make_game()
        game.add_chat(room, a.name, 'player', 'просто так', player_id=a.id)
        self.assertFalse(room.chat[-1]['isAnswer'])
        game.host_action(room, {'type': 'open', 't': 0, 'q': 0})
        press(room, a)
        game.add_chat(room, b.name, 'player', 'підказка', player_id=b.id)
        self.assertFalse(room.chat[-1]['isAnswer'])
        game.add_chat(room, a.name, 'player', 'моя відповідь', player_id=a.id)
        self.assertTrue(room.chat[-1]['isAnswer'])

    def test_empty_rejected_long_cut_history_limited(self):
        room, a, _ = make_game()
        with self.assertRaises(GameError):
            game.add_chat(room, a.name, 'player', '   ')
        game.add_chat(room, a.name, 'player', 'x' * 1000)
        self.assertEqual(len(room.chat[-1]['text']), game.MAX_CHAT_LENGTH)
        for _ in range(game.CHAT_HISTORY + 5):
            game.add_chat(room, a.name, 'player', 'y')
        self.assertEqual(len(room.chat), game.CHAT_HISTORY)


class CategoryIntroTests(TestCase):
    def setUp(self):
        self.room, self.player, _ = make_game()

    def show(self, index):
        game.host_action(self.room, {'type': 'intro', 'index': index})

    def shown(self):
        return game.view_for(self.room, 'player', self.player.id)['intro']

    def test_everyone_sees_category_until_host_returns_board(self):
        self.assertIsNone(self.shown())
        for index in range(len(self.room.rounds[0]['themes'])):
            self.show(index)
            self.assertEqual(self.shown(), index)
            self.assertEqual(game.view_for(self.room, 'host')['intro'], index)
        self.show(None)
        self.assertIsNone(self.shown())
        self.assertEqual(self.room.used, [])

    def test_wrong_category_is_rejected(self):
        for index in (-1, len(self.room.rounds[0]['themes']), '0', True, 0.0):
            with self.assertRaises(GameError):
                self.show(index)
        self.assertIsNone(self.shown())

    def test_cannot_start_during_question_or_after_finish(self):
        game.host_action(self.room, {'type': 'open', 't': 0, 'q': 0})
        with self.assertRaises(GameError):
            self.show(0)
        game.host_action(self.room, {'type': 'finish'})
        with self.assertRaises(GameError):
            self.show(0)

    def test_next_step_of_game_ends_intro(self):
        for action in ({'type': 'round', 'index': 1}, {'type': 'open', 't': 0, 'q': 0}, {'type': 'finish'}):
            self.show(0)
            game.host_action(self.room, action)
            self.assertIsNone(self.shown(), action)
            game.host_action(self.room, {'type': 'close'})

    def test_survives_restart_and_old_state_without_field(self):
        self.show(0)
        state = json.loads(json.dumps(game.to_state(self.room)))
        self.assertEqual(game.from_state(state).intro, 0)
        del state['intro']
        self.assertIsNone(game.from_state(state).intro)

    def test_script_has_button_and_steps(self):
        script = (settings.BASE_DIR / 'static/quiz/js/game.js').read_text(encoding='utf-8')
        self.assertIn("'Представити категорії питань'", script)
        self.assertIn("index: index < this.state.themes.length ? index : null", script)
        # Та сама картка між оновленнями, інакше поява назви програється знову
        self.assertIn('this.setChildren(this.stageMount, [this.renderStage()]);', script)


class PersistenceTests(TestCase):
    def test_state_round_trip_keeps_game(self):
        room, a, _ = make_game()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 1}, now=100)
        press(room, a, now=101)
        game.host_action(room, {'type': 'wrong'}, now=102)
        restored = game.from_state(json.loads(json.dumps(game.to_state(room))), now=500)
        self.assertEqual(restored.players[0].score, -250)
        self.assertEqual(restored.players[0].token, a.token)
        self.assertEqual(restored.current.locked_out, [a.id])
        self.assertEqual(restored.players[0].connections, 0)

    def test_clock_does_not_jump_after_restart(self):
        room, a, _ = make_game(speed=1)
        game.host_action(room, {'type': 'open', 't': 0, 'q': 1}, now=100)
        room.current.shown = 2
        restored = game.from_state(game.to_state(room), now=9000)
        self.assertEqual(game.view_for(restored, 'player', a.id, now=9000)['current']['text'], '01')


class PointsMultiplierTests(TestCase):
    def test_multiplier_changes_board_question_and_score(self):
        room, a, _ = make_game()
        game.host_action(room, {'type': 'multiplyPoints', 'value': 2})
        view = game.view_for(room, 'host')
        self.assertEqual(view['multiplier'], 2)
        self.assertEqual(view['themes'][0]['cells'][0]['points'], 200)
        game.host_action(room, {'type': 'open', 't': 0, 'q': 0}, now=100)
        self.assertEqual(game.view_for(room, 'host', now=100)['current']['points'], 200)
        press(room, a, now=101)
        game.host_action(room, {'type': 'correct'}, now=102)
        self.assertEqual(a.score, 200)
        self.assertEqual(room.chat[-1]['text'], 'Тема, 200')

    def test_multipliers_add_up_and_reset_returns_quiz_points(self):
        room, _, _ = make_game()
        game.host_action(room, {'type': 'multiplyPoints', 'value': 2})
        game.host_action(room, {'type': 'multiplyPoints', 'value': 1.5})
        self.assertEqual(game.view_for(room, 'host')['themes'][0]['cells'][1]['points'], 750)
        game.host_action(room, {'type': 'resetPoints'})
        self.assertEqual(room.multiplier, 1)
        self.assertEqual(game.view_for(room, 'host')['themes'][0]['cells'][1]['points'], 250)

    def test_fractions_are_rounded(self):
        room, _, _ = make_game()
        game.host_action(room, {'type': 'multiplyPoints', 'value': 0.5})
        self.assertEqual(game.view_for(room, 'host')['themes'][0]['cells'][1]['points'], 125)

    def test_bad_multipliers_are_rejected(self):
        room, _, _ = make_game()
        for bad in (0, -2, '2', None, True, float('inf'), float('nan'), 1001):
            with self.assertRaises(GameError, msg=repr(bad)):
                game.host_action(room, {'type': 'multiplyPoints', 'value': bad})
        self.assertEqual(room.multiplier, 1)

    def test_player_scores_stay_the_same(self):
        room, a, _ = make_game()
        a.score = 300
        game.host_action(room, {'type': 'multiplyPoints', 'value': 3})
        self.assertEqual(a.score, 300)

    def test_multiplier_survives_restart_and_old_rooms_load(self):
        room, _, _ = make_game()
        game.host_action(room, {'type': 'multiplyPoints', 'value': 2})
        self.assertEqual(game.from_state(json.loads(json.dumps(game.to_state(room)))).multiplier, 2)
        state = game.to_state(room)
        del state['multiplier']
        self.assertEqual(game.from_state(state).multiplier, 1)

    def test_host_has_multiply_and_reset_buttons(self):
        script = (settings.BASE_DIR / 'static/quiz/js/game.js').read_text(encoding='utf-8')
        self.assertIn("this.send({ type: 'multiplyPoints', value });", script)
        self.assertIn("'Вернути до сталих балів за питання'", script)


def go_online(*players):
    for player in players:
        player.connections = 1


class MediaLoadingTests(TestCase):
    """Питання з файлом відкривається для всіх, лише коли файл завантажили всі гравці онлайн."""

    def open_image(self, now=100):
        room, a, b = make_game()
        go_online(a, b)
        game.host_action(room, {'type': 'open', 't': 0, 'q': 3}, now=now)
        return room, a, b

    def test_question_waits_until_everyone_loaded(self):
        room, a, b = self.open_image()
        view = game.view_for(room, 'player', a.id, now=101)['current']
        self.assertTrue(view['loading'])
        self.assertTrue(view['mustLoad'])
        with self.assertRaisesMessage(GameError, 'завантажується'):
            game.buzz(room, a, now=101)
        self.assertTrue(game.mark_loaded(room, a, view['loadKey'], now=102))
        self.assertTrue(room.current.loading)
        game.mark_loaded(room, b, view['loadKey'], now=103)
        self.assertFalse(game.view_for(room, 'player', a.id, now=103)['current']['loading'])
        press(room, a, now=104)
        self.assertEqual(room.current.buzzer, a.id)

    def test_timer_starts_after_loading(self):
        room, a, b = self.open_image(now=100)
        self.assertEqual(game.timer_left(room, 104), game.DEFAULT_ANSWER_SECONDS)
        for player in (a, b):
            game.mark_loaded(room, player, '0-0-3', now=104)
        self.assertEqual(game.timer_left(room, 106), game.DEFAULT_ANSWER_SECONDS - 2)

    def test_slow_player_does_not_hold_game_forever(self):
        room, a, _ = self.open_image(now=100)
        game.mark_loaded(room, a, '0-0-3', now=101)
        self.assertEqual(game.next_deadline(room), 100 + game.LOAD_WAIT_SECONDS)
        self.assertFalse(game.advance(room, 100 + game.LOAD_WAIT_SECONDS - 0.1))
        self.assertTrue(game.advance(room, 100 + game.LOAD_WAIT_SECONDS))
        self.assertEqual(room.current.loading, [])
        self.assertIsNotNone(room.current.running_since)

    def test_host_can_start_without_waiting(self):
        room, _, _ = self.open_image()
        game.host_action(room, {'type': 'startNow'}, now=101)
        self.assertEqual(room.current.loading, [])
        with self.assertRaises(GameError):
            game.host_action(room, {'type': 'startNow'}, now=102)

    def test_offline_players_and_text_questions_are_not_awaited(self):
        room, a, b = make_game()
        go_online(a)
        game.host_action(room, {'type': 'open', 't': 0, 'q': 3}, now=100)
        self.assertEqual(room.current.loading, [a.id])
        game.host_action(room, {'type': 'close'})
        game.host_action(room, {'type': 'open', 't': 0, 'q': 0}, now=100)
        self.assertEqual(room.current.loading, [])

    def test_report_for_other_question_is_ignored(self):
        room, a, _ = self.open_image()
        self.assertFalse(game.mark_loaded(room, a, '0-0-2', now=101))
        self.assertIn(a.id, room.current.loading)

    def test_caption_is_hidden_from_players_while_loading(self):
        room, a, b = make_game()
        go_online(a, b)
        game.host_action(room, {'type': 'open', 't': 0, 'q': 2}, now=100)
        self.assertEqual(game.view_for(room, 'player', a.id, now=101)['current']['text'], '')
        self.assertEqual(game.view_for(room, 'host', now=101)['current']['text'], 'Що за фільм?')
        self.assertEqual(game.view_for(room, 'host', now=101)['current']['loadingNames'], ['Аня', 'Богдан'])

    def test_video_starts_when_everyone_loaded(self):
        room, a, b = make_game()
        go_online(a, b)
        game.host_action(room, {'type': 'open', 't': 0, 'q': 2}, now=100)
        self.assertEqual(game.view_for(room, 'player', a.id, now=102)['current']['mediaTime'], 0)
        self.assertFalse(game.view_for(room, 'player', a.id, now=102)['current']['playing'])
        game.host_action(room, {'type': 'mediaStart'}, now=102)
        self.assertFalse(game.view_for(room, 'player', a.id, now=103)['current']['playing'])
        game.host_action(room, {'type': 'startNow'}, now=103)
        self.assertEqual(game.view_for(room, 'player', a.id, now=105)['current']['mediaTime'], 2)

    def test_pause_during_loading_does_not_start_question(self):
        room, _, _ = self.open_image()
        game.host_action(room, {'type': 'pause', 'paused': True}, now=101)
        game.host_action(room, {'type': 'pause', 'paused': False}, now=102)
        self.assertIsNone(room.current.running_since)
        self.assertTrue(room.current.loading)

    def test_kicking_last_loading_player_opens_question(self):
        room, a, b = self.open_image()
        game.mark_loaded(room, a, '0-0-3', now=101)
        game.host_action(room, {'type': 'kick', 'playerId': b.id}, now=102)
        self.assertEqual(room.current.loading, [])
        self.assertIsNotNone(room.current.running_since)

    def test_reveal_ends_loading(self):
        room, _, _ = self.open_image()
        game.host_action(room, {'type': 'reveal'}, now=101)
        self.assertEqual(room.current.loading, [])
        self.assertIsNone(game.next_deadline(room))

    def test_wait_restarts_after_server_restart(self):
        room, _, _ = self.open_image(now=100)
        restored = game.from_state(json.loads(json.dumps(game.to_state(room))), now=9000)
        self.assertEqual(restored.current.loading_until, 9000 + game.LOAD_WAIT_SECONDS)


FINAL = {'theme': 'Космос', 'kind': 'text', 'text': 'Найбільша планета?', 'answer': 'Юпітер', 'media': '',
         'answer_media': ''}


GIFT_ROUNDS = [{'name': 'Раунд', 'themes': [{'name': 'Тема', 'questions': [
    question(100, text='Звичайне', answer='Так'),
    {**question(200, text='Дарунок', answer='Так'), 'gift': True},
    {**question(300, kind='image', text='', media='/media/g.png'), 'gift': True},
]}]}]


class GiftGameTests(TestCase):
    def setUp(self):
        self.room = game.create_room('Тест', GIFT_ROUNDS, 'GIFTAA')
        self.anya = game.add_player(self.room, 'Аня')
        self.bohdan = game.add_player(self.room, 'Богдан')
        self.vira = game.add_player(self.room, 'Віра')

    def win_plain_question(self, player):
        game.host_action(self.room, {'type': 'open', 't': 0, 'q': 0}, now=1)
        game.host_action(self.room, {'type': 'showText'}, now=1)
        press(self.room, player, now=2)
        game.host_action(self.room, {'type': 'correct'}, now=3)
        game.host_action(self.room, {'type': 'close'}, now=3)

    def open_gift(self, q=1, now=10):
        game.host_action(self.room, {'type': 'open', 't': 0, 'q': q}, now=now)
        return self.room.current

    def test_last_correct_player_gives_and_receiver_doubles(self):
        self.win_plain_question(self.anya)
        cur = self.open_gift()
        self.assertEqual((cur.phase, cur.gift_from), ('gift', self.anya.id))
        game.gift_choose(self.room, self.anya, self.bohdan.id)
        game.gift_bet(self.room, self.bohdan, True, now=11)
        self.assertEqual((cur.phase, cur.gift_stake), ('open', 400))
        game.host_action(self.room, {'type': 'showText'}, now=11)
        press(self.room, self.bohdan, now=12)
        game.host_action(self.room, {'type': 'correct'}, now=13)
        self.assertEqual(self.bohdan.score, 400)
        self.assertEqual(self.room.last_correct, self.bohdan.id)
        self.assertEqual(self.room.chat[-1]['text'], 'Тема, 400, дарунок')

    def test_wrong_answer_burns_the_stake_and_closes_question(self):
        self.win_plain_question(self.anya)
        self.open_gift()
        game.gift_choose(self.room, self.anya, self.bohdan.id)
        game.gift_bet(self.room, self.bohdan, False, now=11)
        press(self.room, self.bohdan, now=12)
        game.host_action(self.room, {'type': 'wrong'}, now=13)
        self.assertEqual(self.bohdan.score, -200)
        # Інші не можуть перехопити дарунок
        self.assertEqual(self.room.current.phase, 'revealed')

    def test_only_receiver_can_press_the_button(self):
        self.win_plain_question(self.anya)
        self.open_gift()
        game.gift_choose(self.room, self.anya, self.bohdan.id)
        game.gift_bet(self.room, self.bohdan, False, now=11)
        with self.assertRaisesMessage(GameError, 'дарунок'):
            game.buzz(self.room, self.vira, now=12)

    def test_host_judges_receiver_without_buzz(self):
        self.win_plain_question(self.anya)
        self.open_gift()
        game.gift_choose(self.room, self.anya, self.vira.id)
        game.gift_bet(self.room, self.vira, True, now=11)
        game.host_action(self.room, {'type': 'correct'}, now=12)
        self.assertEqual(self.vira.score, 400)

    def test_only_giver_chooses_and_not_himself(self):
        self.win_plain_question(self.anya)
        self.open_gift()
        with self.assertRaises(GameError) as caught:
            game.gift_choose(self.room, self.bohdan, self.vira.id)
        self.assertEqual(caught.exception.status, 403)
        with self.assertRaisesMessage(GameError, 'іншому'):
            game.gift_choose(self.room, self.anya, self.anya.id)

    def test_only_receiver_picks_the_price(self):
        self.win_plain_question(self.anya)
        self.open_gift()
        game.gift_choose(self.room, self.anya, self.bohdan.id)
        with self.assertRaises(GameError):
            game.gift_bet(self.room, self.anya, True)
        with self.assertRaises(GameError):
            game.gift_bet(self.room, self.bohdan, 2)

    def test_host_chooses_when_nobody_answered_yet(self):
        cur = self.open_gift()
        self.assertIsNone(cur.gift_from)
        with self.assertRaises(GameError):
            game.gift_choose(self.room, self.anya, self.bohdan.id)
        game.host_action(self.room, {'type': 'giftChoose', 'playerId': self.anya.id}, now=11)
        game.host_action(self.room, {'type': 'giftBet', 'double': False}, now=11)
        self.assertEqual((cur.gift_to, cur.gift_stake), (self.anya.id, 200))

    def test_stake_follows_points_multiplier(self):
        game.host_action(self.room, {'type': 'multiplyPoints', 'value': 3}, now=1)
        self.open_gift()
        game.host_action(self.room, {'type': 'giftChoose', 'playerId': self.anya.id}, now=11)
        game.host_action(self.room, {'type': 'giftBet', 'double': True}, now=11)
        self.assertEqual(self.room.current.gift_stake, 1200)

    def test_players_see_nothing_until_gift_is_given(self):
        self.win_plain_question(self.anya)
        self.open_gift()
        view = game.view_for(self.room, 'player', self.vira.id, now=11)['current']
        self.assertEqual((view['text'], view['textMask'], view['textLength']), ('', '', 0))
        self.assertNotIn('answer', view)
        self.assertEqual(view['gift']['stage'], 'choose')
        self.assertEqual(view['gift']['fromName'], 'Аня')
        self.assertIsNone(view['timerLeft'])
        host = game.view_for(self.room, 'host', now=11)['current']
        self.assertEqual(host['text'], 'Дарунок')

    def test_board_shows_gift_only_to_host(self):
        self.assertTrue(game.view_for(self.room, 'host')['themes'][0]['cells'][1]['gift'])
        self.assertFalse(game.view_for(self.room, 'player', self.anya.id)['themes'][0]['cells'][1]['gift'])

    def test_media_loads_only_after_price_is_chosen(self):
        for player in (self.anya, self.bohdan, self.vira):
            player.connections = 1
        cur = self.open_gift(q=2)
        self.assertEqual(cur.loading, [])
        view = game.view_for(self.room, 'player', self.anya.id, now=11)['current']
        self.assertEqual(view['media'], '')
        game.host_action(self.room, {'type': 'giftChoose', 'playerId': self.anya.id}, now=11)
        game.host_action(self.room, {'type': 'giftBet', 'double': False}, now=11)
        self.assertEqual(len(cur.loading), 3)
        self.assertEqual(game.view_for(self.room, 'player', self.anya.id, now=11)['current']['media'], '/media/g.png')

    def test_pause_does_not_start_hidden_gift(self):
        cur = self.open_gift()
        game.host_action(self.room, {'type': 'pause', 'paused': True}, now=11)
        game.host_action(self.room, {'type': 'pause', 'paused': False}, now=12)
        self.assertIsNone(cur.running_since)
        self.assertEqual(cur.phase, 'gift')

    def test_kicked_receiver_returns_gift_to_choosing(self):
        self.win_plain_question(self.anya)
        cur = self.open_gift()
        game.gift_choose(self.room, self.anya, self.bohdan.id)
        game.host_action(self.room, {'type': 'kick', 'playerId': self.bohdan.id}, now=11)
        self.assertIsNone(cur.gift_to)
        game.host_action(self.room, {'type': 'kick', 'playerId': self.anya.id}, now=11)
        self.assertIsNone(cur.gift_from)
        self.assertIsNone(self.room.last_correct)

    def test_gift_survives_restart(self):
        self.win_plain_question(self.anya)
        self.open_gift()
        game.gift_choose(self.room, self.anya, self.bohdan.id)
        restored = game.from_state(json.loads(json.dumps(game.to_state(self.room))))
        self.assertEqual(restored.current.gift_to, self.bohdan.id)
        self.assertEqual(restored.last_correct, self.anya.id)
        game.gift_bet(restored, restored.players[1], True, now=20)
        self.assertEqual(restored.current.gift_stake, 400)


class FinalGameTests(TestCase):
    def make_final(self, final=FINAL, scores=(100, 50, 0)):
        room = game.create_room('Тест', ROUNDS, 'ABCDEF', final=final)
        players = [game.add_player(room, name) for name in ('Аня', 'Богдан', 'Віра')]
        for player, score in zip(players, scores):
            player.score = score
        return room, players

    def start(self, room, now=100):
        game.host_action(room, {'type': 'finalStart'}, now=now)
        return room.final

    def test_only_players_with_points_take_part(self):
        room, (a, b, c) = self.make_final()
        final = self.start(room)
        self.assertEqual(final.players, [a.id, b.id])
        self.assertEqual(final.deadline, 100 + game.DEFAULT_ANSWER_SECONDS)
        self.assertFalse(game.view_for(room, 'player', c.id, now=101)['final']['isPlayer'])

    def test_question_is_secret_during_bets(self):
        room, (a, _, _) = self.make_final()
        self.start(room)
        view = game.view_for(room, 'player', a.id, now=101)
        self.assertEqual(view['final']['theme'], 'Космос')
        self.assertEqual(view['final']['maxBet'], 100)
        self.assertNotIn('Найбільша планета', json.dumps(view, ensure_ascii=False))
        self.assertNotIn('Юпітер', json.dumps(view, ensure_ascii=False))
        host = game.view_for(room, 'host', now=101)['final']
        self.assertEqual((host['text'], host['answer']), ('Найбільша планета?', 'Юпітер'))

    def test_bet_must_fit_player_score(self):
        room, (a, b, c) = self.make_final()
        self.start(room)
        for bad in (101, -1, 1.5, '30', None, True):
            with self.assertRaises(GameError, msg=repr(bad)):
                game.final_bet(room, a, bad, now=101)
        with self.assertRaisesMessage(GameError, 'більше нуля'):
            game.final_bet(room, c, 0, now=101)
        game.final_bet(room, a, 100, now=101)
        with self.assertRaisesMessage(GameError, 'вже'):
            game.final_bet(room, a, 10, now=101)

    def test_other_bets_stay_hidden(self):
        room, (a, b, _) = self.make_final()
        self.start(room)
        game.final_bet(room, a, 30, now=101)
        players = game.view_for(room, 'player', b.id, now=102)['final']['participants']
        self.assertEqual([(p['hasBet'], p['bet']) for p in players], [(True, None), (False, None)])
        self.assertEqual(game.view_for(room, 'player', a.id, now=102)['final']['myBet'], 30)
        self.assertEqual(game.view_for(room, 'host', now=102)['final']['participants'][0]['bet'], 30)

    def play_until_judging(self, room, a, b, bets=(30, 50)):
        self.start(room)
        game.final_bet(room, a, bets[0], now=101)
        game.final_bet(room, b, bets[1], now=102)
        self.assertEqual(room.final.phase, 'question')
        self.assertEqual(game.view_for(room, 'player', a.id, now=102)['final']['text'], 'Найбільша планета?')
        game.final_answer(room, a, 'Юпітер', now=103)
        game.final_answer(room, b, 'Сатурн', now=104)
        self.assertEqual(room.final.phase, 'judging')

    def test_example_from_rules(self):
        # 100 балів, ставка 30: правильно — 130, неправильно — 70
        room, (a, b, _) = self.make_final()
        self.play_until_judging(room, a, b)
        # Першим оцінюється той, у кого менше балів
        self.assertEqual(game.view_for(room, 'host', now=105)['final']['current'], b.id)
        game.host_action(room, {'type': 'finalJudge', 'correct': False}, now=105)
        game.host_action(room, {'type': 'finalJudge', 'correct': True}, now=106)
        self.assertEqual((a.score, b.score), (130, 0))
        self.assertEqual(room.final.phase, 'done')
        self.assertEqual([m['text'] for m in room.chat if m['role'] == 'score'], ['супер гра', 'супер гра'])

    def test_wrong_answer_burns_the_bet(self):
        room, (a, b, _) = self.make_final()
        self.play_until_judging(room, a, b)
        game.host_action(room, {'type': 'finalJudge', 'correct': True}, now=105)
        game.host_action(room, {'type': 'finalJudge', 'correct': False}, now=106)
        self.assertEqual((a.score, b.score), (70, 100))

    def test_answers_are_shown_one_by_one(self):
        room, (a, b, c) = self.make_final()
        self.play_until_judging(room, a, b)
        for role, player_id in (('host', None), ('player', c.id)):
            participants = game.view_for(room, role, player_id, now=105)['final']['participants']
            self.assertEqual([p['answer'] for p in participants], [None, 'Сатурн'], role)
        self.assertNotIn('answer', game.view_for(room, 'player', c.id, now=105)['final'])
        game.host_action(room, {'type': 'finalJudge', 'correct': False}, now=105)
        participants = game.view_for(room, 'player', c.id, now=106)['final']['participants']
        self.assertEqual([(p['answer'], p['bet'], p['result']) for p in participants],
                         [('Юпітер', 30, None), ('Сатурн', 50, False)])
        game.host_action(room, {'type': 'finalJudge', 'correct': True}, now=106)
        self.assertEqual(game.view_for(room, 'player', c.id, now=107)['final']['answer'], 'Юпітер')

    def test_judge_needs_real_verdict(self):
        room, (a, b, _) = self.make_final()
        self.play_until_judging(room, a, b)
        with self.assertRaises(GameError):
            game.host_action(room, {'type': 'finalJudge', 'correct': 'так'}, now=105)

    def test_time_runs_out_for_bets_and_answers(self):
        room, (a, b, _) = self.make_final()
        self.start(room, now=100)
        game.final_bet(room, a, 40, now=101)
        game.advance(room, 100 + game.DEFAULT_ANSWER_SECONDS)
        self.assertEqual(room.final.phase, 'question')
        self.assertEqual(room.final.bets, {a.id: 40, b.id: 0})
        started = 100 + game.DEFAULT_ANSWER_SECONDS
        self.assertEqual(room.final.deadline, started + game.DEFAULT_ANSWER_SECONDS)
        game.final_answer(room, a, 'Юпітер', now=started + 1)
        game.advance(room, started + game.DEFAULT_ANSWER_SECONDS)
        self.assertEqual(room.final.phase, 'judging')
        self.assertEqual(game.view_for(room, 'host', now=started + 30)['final']['participants'][1]['answer'], '')

    def test_answer_can_be_changed_until_everyone_answered(self):
        room, (a, b, _) = self.make_final()
        self.start(room)
        game.final_bet(room, a, 1, now=101)
        game.final_bet(room, b, 1, now=101)
        game.final_answer(room, a, 'Сатурн', now=102)
        game.final_answer(room, a, '  Юпітер  ', now=103)
        self.assertEqual(room.final.answers[a.id], 'Юпітер')
        with self.assertRaises(GameError):
            game.final_answer(room, b, '   ', now=103)

    def test_host_can_hurry_and_cancel(self):
        room, (a, b, _) = self.make_final()
        self.start(room)
        game.host_action(room, {'type': 'finalNext'}, now=101)
        self.assertEqual(room.final.phase, 'question')
        game.host_action(room, {'type': 'finalCancel'}, now=102)
        self.assertIsNone(room.final)
        self.assertEqual((a.score, b.score), (100, 50))

    def test_no_cancel_once_scores_change(self):
        room, (a, b, _) = self.make_final()
        self.play_until_judging(room, a, b)
        with self.assertRaises(GameError):
            game.host_action(room, {'type': 'finalCancel'}, now=105)

    def test_board_is_closed_during_final(self):
        room, _ = self.make_final()
        self.start(room)
        with self.assertRaisesMessage(GameError, 'супер гра'):
            game.host_action(room, {'type': 'open', 't': 0, 'q': 0}, now=101)
        with self.assertRaises(GameError):
            game.host_action(room, {'type': 'finalStart'}, now=101)

    def test_final_needs_closed_question(self):
        room, _ = self.make_final()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 0}, now=100)
        with self.assertRaises(GameError):
            game.host_action(room, {'type': 'finalStart'}, now=101)

    def test_quiz_without_final(self):
        room, _, _ = make_game()
        self.assertFalse(game.view_for(room, 'host')['hasFinal'])
        with self.assertRaisesMessage(GameError, 'немає супер гри'):
            game.host_action(room, {'type': 'finalStart'})
        empty = {**FINAL, 'text': ' '}
        self.assertIsNone(game.create_room('Тест', ROUNDS, 'ABCDEF', final=empty).final_question)

    def test_nobody_with_points_goes_straight_to_answer(self):
        room, _ = self.make_final(scores=(0, -10, 0))
        final = self.start(room)
        self.assertEqual(final.phase, 'done')
        self.assertEqual(game.view_for(room, 'player', room.players[0].id, now=101)['final']['answer'], 'Юпітер')

    def test_kicked_player_is_not_awaited(self):
        room, (a, b, _) = self.make_final()
        self.start(room)
        game.final_bet(room, a, 10, now=101)
        game.host_action(room, {'type': 'kick', 'playerId': b.id}, now=102)
        self.assertEqual(room.final.phase, 'question')
        self.assertEqual(room.final.players, [a.id])

    def test_final_media_waits_for_loading(self):
        image = {**FINAL, 'kind': 'image', 'media': '/media/questions/f.png'}
        room, (a, b, _) = self.make_final(final=image)
        go_online(a, b)
        self.start(room)
        self.assertNotIn('media', game.view_for(room, 'player', a.id, now=101)['final'])
        game.host_action(room, {'type': 'finalNext'}, now=101)
        view = game.view_for(room, 'player', a.id, now=101)['final']
        self.assertEqual((view['loading'], view['mustLoad'], view['media']), (True, True, '/media/questions/f.png'))
        self.assertNotIn('text', view)
        with self.assertRaisesMessage(GameError, 'завантажується'):
            game.final_answer(room, a, 'Юпітер', now=101)
        self.assertIsNone(room.final.deadline)
        game.mark_loaded(room, a, game.FINAL_KEY, now=102)
        game.mark_loaded(room, b, game.FINAL_KEY, now=103)
        self.assertEqual(room.final.deadline, 103 + game.DEFAULT_ANSWER_SECONDS)
        self.assertEqual(game.view_for(room, 'player', a.id, now=104)['final']['text'], 'Найбільша планета?')

    def test_final_survives_restart(self):
        room, (a, b, _) = self.make_final()
        self.start(room)
        game.final_bet(room, a, 30, now=101)
        restored = game.from_state(json.loads(json.dumps(game.to_state(room))), now=9000)
        self.assertEqual(restored.final.bets, {a.id: 30})
        self.assertEqual(restored.final.deadline, 9000 + game.DEFAULT_ANSWER_SECONDS)
        self.assertEqual(restored.final_question['answer'], 'Юпітер')

    def test_old_room_without_final_still_loads(self):
        room, _, _ = make_game()
        state = game.to_state(room)
        del state['final'], state['final_question']
        del state['current']
        restored = game.from_state(state)
        self.assertIsNone(restored.final)
        self.assertFalse(game.view_for(restored, 'host')['hasFinal'])

    def test_no_timer_means_host_moves_on(self):
        room = game.create_room('Тест', ROUNDS, 'ABCDEF', final=FINAL, answer_seconds=0)
        a = game.add_player(room, 'Аня')
        a.score = 10
        game.host_action(room, {'type': 'finalStart'}, now=100)
        self.assertIsNone(room.final.deadline)
        self.assertFalse(game.advance(room, 10_000))
        self.assertEqual(room.final.phase, 'bets')


def make_quiz(author=None, title='Квіз'):
    quiz = Quiz.objects.create(title=title, author=author)
    round_ = Round.objects.create(quiz=quiz, name='Раунд 1')
    theme = Theme.objects.create(round=round_, name='Тема')
    Question.objects.create(theme=theme, points=300, text='Питання', answer='Секрет')
    return quiz


def close_stream(response):
    """Закриває потік подій, як це робить сам клієнт тестів Django.

    response.close() надсилає request_finished, і на PostgreSQL Django закрив би зʼєднання з базою
    посеред тестової транзакції: решта тестів класу падала б із «the connection is closed».
    Відключити сигнал не вийде: обгортка потоку в клієнті тестів під час закриття підключає його знову.
    """
    with patch.object(connection, 'close_if_unusable_or_obsolete'):
        response.close()


def post_json(client, url, body):
    return client.post(url, json.dumps(body), content_type='application/json')


class RoomTestCase(TestCase):
    def setUp(self):
        rooms._reset_for_tests()
        self.addCleanup(rooms._reset_for_tests)
        self.user = User.objects.create_user('host', password='host-pass-123')
        self.host = Client()
        self.host.force_login(self.user)
        self.quiz = make_quiz(self.user)
        self.code = rooms.create(self.quiz, self.user, password=PASSWORD, max_players=2, speed=1000 // 10)
        self.base = f'/api/rooms/{self.code}'

    def join(self, name='Гравець', password=PASSWORD):
        return post_json(Client(), f'{self.base}/join', {'name': name, 'password': password})

    def token(self, name='Гравець'):
        response = self.join(name)
        self.assertEqual(response.status_code, 201)
        return response.json()['token']

    def first_event(self, client, query=''):
        response = client.get(f'{self.base}/events{query}')
        self.assertEqual(response.status_code, 200)
        chunk = next(iter(response.streaming_content)).decode()
        close_stream(response)
        return json.loads(chunk.split('\n\n')[0].removeprefix('data: '))


class FinalApiTests(TestCase):
    def setUp(self):
        rooms._reset_for_tests()
        self.addCleanup(rooms._reset_for_tests)
        self.user = User.objects.create_user('host', password='host-pass-123')
        self.host = Client()
        self.host.force_login(self.user)
        quiz = make_quiz(self.user)
        FinalQuestion.objects.create(quiz=quiz, theme='Космос', text='Найбільша планета?', answer='Юпітер')
        self.code = rooms.create(quiz, self.user, password=PASSWORD, max_players=5, speed=20)
        self.base = f'/api/rooms/{self.code}'

    def token(self, name):
        response = post_json(Client(), f'{self.base}/join', {'name': name, 'password': PASSWORD})
        return response.json()['token']

    def act(self, body):
        return post_json(self.host, f'{self.base}/host-action', body)

    def state(self, token):
        response = Client().get(f'{self.base}/events?token={token}')
        chunk = next(iter(response.streaming_content)).decode()
        close_stream(response)
        return json.loads(chunk.split('\n\n')[0].removeprefix('data: '))

    def test_gift_through_api(self):
        quiz = Quiz.objects.create(title='Дарунки', author=self.user)
        theme = Theme.objects.create(round=Round.objects.create(quiz=quiz, name='Р'), name='Тема')
        Question.objects.create(theme=theme, points=100, text='Звичайне', answer='Так')
        Question.objects.create(theme=theme, points=200, text='Дарунок', answer='Так', is_gift=True)
        # У ведучого лише одна кімната: супер гру з setUp прибираємо
        rooms.delete(GameRoom.objects.get(code=self.code))
        self.code = rooms.create(quiz, self.user, password=PASSWORD, max_players=5, speed=20)
        self.base = f'/api/rooms/{self.code}'
        anya, bohdan = self.token('Аня'), self.token('Богдан')
        anya_id, bohdan_id = self.state(anya)['me'], self.state(bohdan)['me']
        # Порядок питань у квізі: від більших балів, тож дарунок — нульове
        self.assertEqual(self.act({'type': 'open', 't': 0, 'q': 0}).status_code, 200)
        state = self.state(bohdan)
        self.assertEqual(state['current']['gift']['stage'], 'choose')
        self.assertEqual(state['current']['text'], '')
        # Ніхто ще не відповідав правильно, тож гравці не дарують
        body = {'token': anya, 'playerId': bohdan_id}
        self.assertEqual(post_json(Client(), f'{self.base}/gift-choose', body).status_code, 403)
        self.assertEqual(self.act({'type': 'giftChoose', 'playerId': bohdan_id}).status_code, 200)
        body = {'token': anya, 'double': True}
        self.assertEqual(post_json(Client(), f'{self.base}/gift-bet', body).status_code, 403)
        body = {'token': bohdan, 'double': True}
        self.assertEqual(post_json(Client(), f'{self.base}/gift-bet', body).status_code, 200)
        self.assertEqual(self.act({'type': 'showText'}).status_code, 200)
        self.assertEqual(self.state(bohdan)['current']['text'], 'Дарунок')
        self.assertEqual(self.act({'type': 'correct'}).status_code, 200)
        self.assertEqual({p['id']: p['score'] for p in self.state(anya)['players']}, {anya_id: 0, bohdan_id: 400})

    def test_player_history_is_only_for_host(self):
        token = self.token('Аня')
        path = f"{self.base}/players/{self.state(token)['me']}/history"
        self.assertEqual(self.host.get(path).json(), {'history': []})
        self.assertEqual(Client().get(f'{path}?token={token}').status_code, 403)
        stranger = Client()
        stranger.force_login(User.objects.create_user('stranger', password='x'))
        self.assertEqual(stranger.get(path).status_code, 403)
        self.assertEqual(self.host.get(f'{self.base}/players/nobody/history').status_code, 404)

    def test_full_final_through_api(self):
        token = self.token('Аня')
        player_id = self.state(token)['me']
        self.assertEqual(self.act({'type': 'setScore', 'playerId': player_id, 'score': 100}).status_code, 200)
        self.assertTrue(self.state(token)['hasFinal'])
        self.assertEqual(self.act({'type': 'finalStart'}).status_code, 200)
        self.assertEqual(post_json(Client(), f'{self.base}/final-bet', {'token': token, 'bet': 500}).status_code, 400)
        self.assertEqual(post_json(Client(), f'{self.base}/final-bet', {'token': token, 'bet': 30}).status_code, 200)
        self.assertEqual(self.state(token)['final']['text'], 'Найбільша планета?')
        body = {'token': token, 'answer': 'Юпітер'}
        self.assertEqual(post_json(Client(), f'{self.base}/final-answer', body).status_code, 200)
        self.assertEqual(self.act({'type': 'finalJudge', 'correct': True}).status_code, 200)
        state = self.state(token)
        self.assertEqual(state['players'][0]['score'], 130)
        self.assertEqual(state['final']['phase'], 'done')

    def test_player_endpoints_need_token(self):
        for path in ('final-bet', 'final-answer', 'loaded'):
            self.assertEqual(post_json(Client(), f'{self.base}/{path}', {'token': 'x'}).status_code, 403, path)

    def test_loaded_report_is_accepted(self):
        token = self.token('Аня')
        response = post_json(Client(), f'{self.base}/loaded', {'token': token, 'key': '0-0-0'})
        self.assertEqual(response.status_code, 200)


class StreamLimitTests(RoomTestCase):
    def open_stream(self, address='203.0.113.9'):
        response = self.host.get(f'{self.base}/events', headers={'Cf-Connecting-Ip': address})
        self.assertEqual(response.status_code, 200)
        return response

    def assert_retry(self, response):
        self.assertFalse(response.streaming)
        self.assertEqual(response.content.decode(), f'retry: {rooms.STREAM_RETRY_MS}\n\n')
        self.assertTrue(response['Content-Type'].startswith('text/event-stream'))

    def test_address_limit_lets_browser_retry_and_frees_on_close(self):
        with patch('quiz.rooms.MAX_STREAMS_PER_ADDRESS', 1):
            first = self.open_stream()
            next(iter(first.streaming_content))
            self.assert_retry(self.open_stream())
            self.assertTrue(self.open_stream('198.51.100.7').streaming)
            close_stream(first)
            self.assertTrue(self.open_stream().streaming)

    def test_total_limit_applies_to_every_address(self):
        with patch('quiz.rooms.MAX_STREAMS', 1):
            first = self.open_stream()
            next(iter(first.streaming_content))
            self.assert_retry(self.open_stream('198.51.100.7'))
            close_stream(first)

    def test_access_is_checked_before_the_limit(self):
        with patch('quiz.rooms.MAX_STREAMS', 0):
            self.assertEqual(Client().get(f'{self.base}/events').status_code, 403)


class RoomApiTests(RoomTestCase):
    def test_full_round_through_api(self):
        token = self.token()
        self.assertEqual(post_json(self.host, f'{self.base}/host-action', {'type': 'open', 't': 0, 'q': 0}).status_code, 200)
        self.assertEqual(post_json(Client(), f'{self.base}/buzz', {'token': token}).status_code, 200)
        self.assertEqual(post_json(self.host, f'{self.base}/host-action', {'type': 'correct'}).status_code, 200)
        state = self.first_event(Client(), f'?token={token}')
        self.assertEqual(state['players'][0]['score'], 300)
        self.assertEqual(state['current']['answer'], 'Секрет')

    def test_join_needs_room_password(self):
        response = self.join(password='wrong')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.join(password='').status_code, 403)
        self.assertEqual(GameRoom.objects.get(code=self.code).state['players'], [])
        self.assertEqual(self.join().status_code, 201)

    def test_password_is_stored_hashed(self):
        self.assertNotIn(PASSWORD, GameRoom.objects.get(code=self.code).password)

    def test_too_many_wrong_passwords_lock_join(self):
        for _ in range(JOIN_MAX_FAILURES):
            self.join(password='wrong')
        self.assertEqual(self.join().status_code, 429)

    def test_player_limit_from_room_settings(self):
        self.token('Один')
        self.token('Два')
        response = self.join('Три')
        self.assertEqual(response.status_code, 409)
        self.assertIn('заповнена', response.json()['error'])

    def test_game_survives_server_restart(self):
        token = self.token()
        post_json(self.host, f'{self.base}/host-action', {'type': 'open', 't': 0, 'q': 0})
        rooms._reset_for_tests()
        with patch.object(game, 'BUZZ_WINDOW_SECONDS', 0):
            self.assertEqual(post_json(Client(), f'{self.base}/buzz', {'token': token}).status_code, 200)
        self.assertEqual(self.first_event(self.host)['current']['phase'], 'buzzed')

    def player_chunk(self, token):
        """Шматок потоку із заміром пінгу. Перший шматок завжди лише стан гри."""
        with patch.object(rooms, 'LATENCY_FIRST_PROBE_SECONDS', 0):
            response = Client().get(f'{self.base}/events?token={token}')
            content = iter(response.streaming_content)
            self.assertNotIn('latency', next(content).decode())
            chunk = next(content).decode()
        close_stream(response)
        return chunk

    def test_stream_measures_ping_through_pong(self):
        token = self.token()
        nonce = re.search(r'event: latency\ndata: \{"nonce": "(\w+)"\}', self.player_chunk(token)).group(1)
        player = rooms._entries[self.code].room.players[0]
        pong = f'{self.base}/pong'
        self.assertEqual(post_json(Client(), pong, {'token': token, 'nonce': 'wrong'}).status_code, 200)
        self.assertEqual(player.latency_samples, [])
        self.assertEqual(post_json(Client(), pong, {'token': 'wrong', 'nonce': nonce}).status_code, 403)
        self.assertEqual(post_json(Client(), pong, {'token': token, 'nonce': nonce}).status_code, 200)
        self.assertEqual(len(player.latency_samples), 1)
        post_json(Client(), pong, {'token': token, 'nonce': nonce})
        self.assertEqual(len(player.latency_samples), 1)

    def test_browser_press_time_reaches_game_over_http(self):
        token = self.token()
        nonce = re.search(r'"nonce": "(\w+)"', self.player_chunk(token)).group(1)
        post_json(Client(), f'{self.base}/pong', {'token': token, 'nonce': nonce, 'clientTime': time.time() + 1000})
        player = rooms._entries[self.code].room.players[0]
        self.assertAlmostEqual(game.clock_offset(player), 1000, delta=5)
        post_json(self.host, f'{self.base}/host-action', {'type': 'open', 't': 0, 'q': 0})
        body = {'token': token, 'pressedAt': time.time() + 1000, 'reactionMs': 300}
        self.assertEqual(post_json(Client(), f'{self.base}/buzz', body).status_code, 200)
        press_data = rooms._entries[self.code].room.current.pressed[0]
        self.assertEqual(press_data['reactionMs'], 300)

    def test_host_stream_has_no_ping_probe(self):
        response = self.host.get(f'{self.base}/events')
        chunk = next(iter(response.streaming_content)).decode()
        close_stream(response)
        self.assertNotIn('latency', chunk)

    def test_second_player_can_press_inside_window_over_http(self):
        first, second = self.token('Перший'), self.token('Другий')
        post_json(self.host, f'{self.base}/host-action', {'type': 'open', 't': 0, 'q': 0})
        self.assertEqual(post_json(Client(), f'{self.base}/buzz', {'token': first}).status_code, 200)
        self.assertEqual(post_json(Client(), f'{self.base}/buzz', {'token': second}).status_code, 200)
        room = rooms._entries[self.code].room
        self.assertEqual(len(room.current.pressed), 2)
        self.assertEqual(post_json(self.host, f'{self.base}/host-action', {'type': 'correct'}).status_code, 200)
        self.assertEqual(room.players[0].score, 300)

    def test_player_stream_hides_answer_host_stream_shows_it(self):
        token = self.token()
        post_json(self.host, f'{self.base}/host-action', {'type': 'open', 't': 0, 'q': 0})
        self.assertNotIn('answer', self.first_event(Client(), f'?token={token}')['current'])
        self.assertEqual(self.first_event(self.host)['current']['answer'], 'Секрет')

    def test_stream_sends_chat_history_as_own_event(self):
        token = self.token()
        post_json(Client(), f'{self.base}/chat', {'token': token, 'text': 'привіт'})
        post_json(self.host, f'{self.base}/host-action', {'type': 'chat', 'text': 'вітаю'})
        response = self.host.get(f'{self.base}/events')
        chunk = next(iter(response.streaming_content)).decode()
        close_stream(response)
        self.assertIn('event: chat', chunk)
        self.assertIn('привіт', chunk)
        self.assertIn('"role": "host"', chunk)

    def test_chat_needs_player_token(self):
        self.assertEqual(post_json(Client(), f'{self.base}/chat', {'token': 'x', 'text': 'hi'}).status_code, 403)

    def test_player_online_status_follows_stream(self):
        token = self.token()
        self.assertTrue(self.first_event(Client(), f'?token={token}')['players'][0]['online'])
        self.assertFalse(self.first_event(self.host)['players'][0]['online'])

    def test_only_room_host_can_act(self):
        stranger = Client()
        stranger.force_login(User.objects.create_user('other', password='x'))
        admin = Client()
        admin.force_login(User.objects.create_superuser('root', password='x'))
        for client in (Client(), stranger, admin):
            self.assertEqual(post_json(client, f'{self.base}/host-action', {'type': 'finish'}).status_code, 403)

    def test_host_action_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(post_json(client, f'{self.base}/host-action', {'type': 'finish'}).status_code, 403)

    def test_player_endpoints_work_without_csrf(self):
        client = Client(enforce_csrf_checks=True)
        response = post_json(client, f'{self.base}/join', {'name': 'Без куки', 'password': PASSWORD})
        self.assertEqual(response.status_code, 201)

    def test_stream_access(self):
        self.assertEqual(Client().get(f'{self.base}/events').status_code, 403)
        self.assertEqual(Client().get(f'{self.base}/events?token=wrong').status_code, 403)

    def test_host_page_only_for_room_host(self):
        self.assertEqual(self.host.get(f'/host/{self.code}').status_code, 200)
        self.assertRedirects(Client().get(f'/host/{self.code}'), f'/r/{self.code}')
        stranger = Client()
        stranger.force_login(User.objects.create_user('other', password='x'))
        self.assertRedirects(stranger.get(f'/host/{self.code}'), f'/r/{self.code}')
        self.assertEqual(Client().get('/host/ZZZZZZ').status_code, 404)

    def test_play_page_opens_by_link_and_unknown_room_is_404(self):
        self.assertEqual(Client().get(f'/r/{self.code}').status_code, 200)
        self.assertEqual(Client().get('/r/ZZZZZZ').status_code, 404)

    def test_kicked_player_loses_access(self):
        token = self.token()
        player_id = self.first_event(Client(), f'?token={token}')['players'][0]['id']
        post_json(self.host, f'{self.base}/host-action', {'type': 'kick', 'playerId': player_id})
        self.assertEqual(Client().get(f'{self.base}/events?token={token}').status_code, 403)

    def test_bad_json_returns_400(self):
        response = Client().post(f'{self.base}/join', 'не json', content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(post_json(Client(), f'{self.base}/join', [1]).status_code, 400)

    def test_room_keeps_working_after_quiz_edit_and_delete(self):
        self.quiz.delete()
        self.assertEqual(post_json(self.host, f'{self.base}/host-action', {'type': 'open', 't': 0, 'q': 0}).status_code, 200)

    def test_host_can_delete_only_own_room(self):
        stranger = Client()
        stranger.force_login(User.objects.create_user('other', password='x'))
        self.assertEqual(stranger.post(f'/rooms/{self.code}/delete').status_code, 404)
        self.assertRedirects(self.host.post(f'/rooms/{self.code}/delete'), '/rooms')
        self.assertFalse(GameRoom.objects.filter(code=self.code).exists())
        self.assertEqual(post_json(Client(), f'{self.base}/buzz', {'token': 'x'}).status_code, 404)

    def test_my_rooms_lists_only_own(self):
        self.assertContains(self.host.get('/rooms'), self.code)
        stranger = Client()
        stranger.force_login(User.objects.create_user('other', password='x'))
        self.assertNotContains(stranger.get('/rooms'), self.code)


class RoomCreateTests(TestCase):
    def setUp(self):
        rooms._reset_for_tests()
        self.addCleanup(rooms._reset_for_tests)
        self.user = User.objects.create_user('host', password='x')
        self.client.force_login(self.user)

    def form(self, **overrides):
        return {'max_players': 5, 'password': PASSWORD, 'speed': 20, **overrides}

    def test_creates_room_and_opens_host_screen(self):
        quiz = make_quiz(self.user)
        response = self.client.post(f'/quizzes/{quiz.pk}/room', self.form())
        room = GameRoom.objects.get()
        self.assertRedirects(response, f'/host/{room.code}')
        self.assertEqual(room.host, self.user)
        self.assertEqual(room.state['max_players'], 5)
        self.assertEqual(room.state['speed'], 20)

    def test_form_limits(self):
        quiz = make_quiz(self.user)
        for bad in ({'max_players': 0}, {'max_players': 999}, {'password': 'abc'}, {'speed': 0}):
            response = self.client.post(f'/quizzes/{quiz.pk}/room', self.form(**bad))
            self.assertEqual(response.status_code, 200, bad)
        self.assertFalse(GameRoom.objects.exists())

    def test_empty_quiz_shows_error(self):
        quiz = Quiz.objects.create(title='Порожній', author=self.user)
        response = self.client.post(f'/quizzes/{quiz.pk}/room', self.form())
        self.assertContains(response, 'жодного заповненого')
        self.assertFalse(GameRoom.objects.exists())

    def test_example_quiz_can_be_played_but_foreign_cannot(self):
        example = Quiz.objects.get(title='Приклад: перша гра')
        self.assertEqual(self.client.post(f'/quizzes/{example.pk}/room', self.form()).status_code, 302)
        foreign = make_quiz(User.objects.create_user('other', password='x'))
        self.assertEqual(self.client.get(f'/quizzes/{foreign.pk}/room').status_code, 404)


class GeneratorTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('author', password='x')
        self.client.force_login(self.user)
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)

    def put(self, quiz, data):
        return self.client.put(f'/api/quizzes/{quiz.pk}', json.dumps(data), content_type='application/json')

    def test_new_quiz_belongs_to_author_and_has_first_round(self):
        response = self.client.post('/quizzes/new')
        quiz = Quiz.objects.get(author=self.user)
        self.assertRedirects(response, f'/quizzes/{quiz.pk}/edit?new=1')
        data = self.client.get(f'/api/quizzes/{quiz.pk}').json()
        self.assertEqual(len(data['rounds']), 1)
        self.assertEqual([q['points'] for q in data['rounds'][0]['themes'][0]['questions']], [500, 400, 300, 200, 100])

    def test_save_rounds_and_question_kinds(self):
        quiz = Quiz.objects.create(author=self.user)
        media = 'questions/' + 'a' * 32 + '.mp4'
        response = self.put(quiz, {
            'title': 'Мій квіз',
            'rounds': [
                {'name': 'Раунд 1', 'themes': [{'name': 'Т1', 'questions': [
                    {'points': 150, 'kind': 'text', 'text': 'Т', 'answer': 'В'},
                    {'points': '777', 'kind': 'video', 'text': 'Відео', 'media': media},
                ]}]},
                {'name': 'Раунд 2', 'themes': [{'name': 'Т2', 'questions': [{'points': -50, 'kind': 'text', 'text': 'Х'}]}]},
            ],
        })
        self.assertEqual(response.status_code, 200)
        data = self.client.get(f'/api/quizzes/{quiz.pk}').json()
        self.assertEqual(data['title'], 'Мій квіз')
        self.assertEqual([round_['name'] for round_ in data['rounds']], ['Раунд 1', 'Раунд 2'])
        questions = data['rounds'][0]['themes'][0]['questions']
        self.assertEqual([q['points'] for q in questions], [777, 150])
        self.assertEqual(questions[0]['media'], media)
        self.assertEqual(data['rounds'][1]['themes'][0]['questions'][0]['points'], -50)

    def test_board_layout_survives_save(self):
        # Порожні комірки й теми без питань мають лишатися на табло генератора, хоча в гру вони не йдуть
        quiz = Quiz.objects.create(author=self.user)
        self.put(quiz, {'rounds': [{'name': 'Р', 'themes': [
            {'name': 'Перша', 'questions': [
                {'points': 200, 'kind': 'text', 'text': ''},
                {'points': 400, 'kind': 'image', 'text': ''},
                {'points': 600, 'kind': 'text', 'text': 'Заповнене'},
            ]},
            {'name': '', 'questions': []},
        ]}]})
        themes = self.client.get(f'/api/quizzes/{quiz.pk}').json()['rounds'][0]['themes']
        self.assertEqual([theme['name'] for theme in themes], ['Перша', ''])
        self.assertEqual([q['points'] for q in themes[0]['questions']], [600, 400, 200])
        self.assertEqual([q['kind'] for q in themes[0]['questions']], ['text', 'image', 'text'])
        self.assertEqual(themes[1]['questions'], [])
        room_themes = rooms.quiz_snapshot(quiz)[0]['themes']
        playable = game.create_room('x', [{'name': 'Р', 'themes': room_themes}], 'ABCDEF')
        self.assertEqual(len(playable.rounds[0]['themes']), 1)
        self.assertEqual(len(playable.rounds[0]['themes'][0]['questions']), 1)

    def test_questions_sorted_by_points_from_highest(self):
        quiz = Quiz.objects.create(author=self.user)
        self.put(quiz, {'rounds': [{'name': 'Р', 'themes': [{'name': 'Т', 'questions': [
            {'points': 200, 'kind': 'text', 'text': 'двісті'},
            {'points': 500, 'kind': 'text', 'text': 'пʼятсот'},
            {'points': 100, 'kind': 'text', 'text': 'сто'},
            {'points': 200, 'kind': 'text', 'text': 'двісті друге'},
            {'points': -50, 'kind': 'text', 'text': 'мінус'},
        ]}]}]})
        expected = ['пʼятсот', 'двісті', 'двісті друге', 'сто', 'мінус']
        editor_questions = self.client.get(f'/api/quizzes/{quiz.pk}').json()['rounds'][0]['themes'][0]['questions']
        self.assertEqual([q['text'] for q in editor_questions], expected)
        # Те саме табло отримує й гра
        room = game.create_room('x', rooms.quiz_snapshot(quiz), 'ABCDEF')
        cells = game.view_for(room, 'host')['themes'][0]['cells']
        self.assertEqual([cell['points'] for cell in cells], [500, 200, 200, 100, -50])

    def test_editor_sorts_cells_after_points_change(self):
        script = (settings.BASE_DIR / 'static' / 'quiz' / 'js' / 'editor.js').read_text(encoding='utf-8')
        self.assertIn('theme.questions.sort((a, b) => b.points - a.points)', script)

    def test_editor_page_loads_board_script_and_styles(self):
        quiz = Quiz.objects.create(author=self.user)
        self.assertContains(self.client.get(f'/quizzes/{quiz.pk}/edit'), 'quiz/js/editor.js')
        script = (settings.BASE_DIR / 'static' / 'quiz' / 'js' / 'editor.js').read_text(encoding='utf-8')
        styles = (settings.BASE_DIR / 'static' / 'quiz' / 'style.css').read_text(encoding='utf-8')
        for name in ('editor-board', 'editor-cell', 'question-dialog'):
            self.assertIn(name, script)
            self.assertIn(f'.{name}', styles)

    def test_save_rejects_forged_media_path_and_kind(self):
        quiz = Quiz.objects.create(author=self.user)
        self.put(quiz, {'rounds': [{'themes': [{'questions': [
            {'kind': 'video', 'media': '../../manage.py'},
            {'kind': 'hack', 'text': 'т', 'media': 'questions/' + 'a' * 32 + '.png'},
        ]}]}]})
        first, second = Question.objects.filter(theme__round__quiz=quiz)
        self.assertEqual(first.media.name, '')
        self.assertEqual(second.kind, 'text')
        self.assertEqual(second.media.name, '')

    def test_save_survives_malformed_data(self):
        quiz = Quiz.objects.create(author=self.user)
        response = self.put(quiz, {'title': 5, 'rounds': [None, {'themes': 'x'}, {'themes': [None, {'questions': [None]}]}]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.put(quiz, {'title': 'x', 'rounds': 'nope'}).status_code, 200)

    def test_author_only_sees_and_edits_own_quiz(self):
        foreign = make_quiz(User.objects.create_user('other', password='x'))
        self.assertEqual(self.client.get(f'/api/quizzes/{foreign.pk}').status_code, 404)
        self.assertEqual(self.put(foreign, {'title': 'зламано'}).status_code, 404)
        self.assertEqual(self.client.get(f'/quizzes/{foreign.pk}/edit').status_code, 404)
        self.assertEqual(self.client.post(f'/quizzes/{foreign.pk}/delete').status_code, 404)
        self.assertEqual(list(self.client.get('/profile').context['own']), [])
        foreign.refresh_from_db()
        self.assertEqual(foreign.title, 'Квіз')

    def test_example_is_listed_but_not_editable(self):
        example = Quiz.objects.get(title='Приклад: перша гра')
        self.assertContains(self.client.get('/'), example.title)
        self.assertEqual(self.client.get(f'/quizzes/{example.pk}/edit').status_code, 404)

    def test_anonymous_is_sent_to_login(self):
        client = Client()
        self.assertIn('/login', client.get('/profile')['Location'])
        self.assertEqual(client.get('/api/quizzes/1').status_code, 401)
        self.assertEqual(client.post('/api/media').status_code, 401)

    def png(self, name='x.png'):
        buffer = io.BytesIO()
        Image.new('RGB', (4, 4)).save(buffer, 'PNG')
        return SimpleUploadedFile(name, buffer.getvalue(), content_type='image/png')

    def upload(self, kind, file):
        return self.client.post('/api/media', {'kind': kind, 'file': file})

    def test_image_upload_uses_extension_from_content(self):
        response = self.upload('image', self.png('evil.html'))
        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.json()['media'].endswith('.png'))
        self.assertTrue(editor.MEDIA_PATH.match(response.json()['media']))

    def test_svg_and_fake_files_are_rejected(self):
        svg = SimpleUploadedFile('x.svg', b'<svg/>', content_type='image/svg+xml')
        self.assertEqual(self.upload('image', svg).status_code, 415)
        fake = SimpleUploadedFile('x.mp4', b'<html>not a video</html>', content_type='video/mp4')
        self.assertEqual(self.upload('video', fake).status_code, 415)
        self.assertEqual(self.upload('hack', self.png()).status_code, 400)

    def test_video_upload_accepts_mp4_and_webm(self):
        mp4 = SimpleUploadedFile('x.mp4', b'\x00\x00\x00\x18ftypmp42' + b'0' * 32, content_type='video/mp4')
        self.assertTrue(self.upload('video', mp4).json()['media'].endswith('.mp4'))
        webm = SimpleUploadedFile('x.webm', b'\x1a\x45\xdf\xa3' + b'0' * 32, content_type='video/webm')
        self.assertTrue(self.upload('video', webm).json()['media'].endswith('.webm'))

    AUDIO_SAMPLES = {
        'mp3': b'ID3\x04\x00\x00' + b'0' * 32,
        'm4a': b'\x00\x00\x00\x20ftypM4A ' + b'0' * 32,
        'ogg': b'OggS\x00\x02' + b'0' * 32,
        'wav': b'RIFF\x24\x00\x00\x00WAVEfmt ' + b'0' * 32,
        'flac': b'fLaC\x00\x00\x00\x22' + b'0' * 32,
    }

    def test_audio_upload_accepts_common_formats(self):
        for extension, content in self.AUDIO_SAMPLES.items():
            # Імʼя файлу навмисно інше: розширення визначає вміст
            response = self.upload('audio', SimpleUploadedFile('song.bin', content))
            self.assertEqual(response.status_code, 201, extension)
            self.assertTrue(response.json()['media'].endswith(f'.{extension}'), extension)
            self.assertTrue(editor.MEDIA_PATH.match(response.json()['media']), extension)

    def test_mp3_without_tags_is_recognised(self):
        response = self.upload('audio', SimpleUploadedFile('x.mp3', b'\xff\xfb\x90\x00' + b'0' * 32))
        self.assertTrue(response.json()['media'].endswith('.mp3'))

    def test_fake_audio_is_rejected(self):
        fake = SimpleUploadedFile('x.mp3', b'<html>not a song</html>', content_type='audio/mpeg')
        self.assertEqual(self.upload('audio', fake).status_code, 415)
        self.assertEqual(self.upload('audio', self.png()).status_code, 415)

    @override_settings(QUESTION_AUDIO_MAX_MB=0)
    def test_oversized_audio_rejected(self):
        self.assertEqual(self.upload('audio', SimpleUploadedFile('x.mp3', self.AUDIO_SAMPLES['mp3'])).status_code, 413)

    @override_settings(QUESTION_VIDEO_MAX_MB=0)
    def test_oversized_upload_rejected(self):
        mp4 = SimpleUploadedFile('x.mp4', b'\x00\x00\x00\x18ftypmp42' + b'0' * 32, content_type='video/mp4')
        self.assertEqual(self.upload('video', mp4).status_code, 413)

    def test_upload_is_recorded_for_its_owner(self):
        media = self.upload('image', self.png()).json()
        record = MediaUpload.objects.get(owner=self.user)
        self.assertEqual(record.path, media['media'])
        self.assertGreater(record.size, 0)

    def test_upload_over_user_quota_rejected(self):
        MediaUpload.objects.create(owner=self.user, path='questions/old.png', size=1024 * 1024)
        with override_settings(USER_UPLOAD_QUOTA_MB=1):
            response = self.upload('image', self.png())
        self.assertEqual(response.status_code, 413)
        self.assertEqual(MediaUpload.objects.filter(owner=self.user).count(), 1)

    def test_quota_is_counted_per_user(self):
        other = User.objects.create_user('other-uploader', password='x')
        MediaUpload.objects.create(owner=other, path='questions/old.png', size=1024 * 1024)
        with override_settings(USER_UPLOAD_QUOTA_MB=1):
            self.assertEqual(self.upload('image', self.png()).status_code, 201)

    def test_upload_refused_when_disk_is_nearly_full(self):
        with patch('quiz.editor.shutil.disk_usage') as usage, override_settings(UPLOAD_MIN_FREE_DISK_MB=100):
            usage.return_value.free = 50 * 1024 * 1024
            response = self.upload('image', self.png())
        self.assertEqual(response.status_code, 507)
        self.assertFalse(MediaUpload.objects.exists())

    def test_failed_new_quiz_leaves_no_empty_record(self):
        before = Quiz.objects.count()
        with patch('quiz.views.editor.save_quiz', side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.client.post('/quizzes/new')
        self.assertEqual(Quiz.objects.count(), before)

    def test_gift_mark_is_saved_and_reaches_the_room(self):
        quiz, saved = self.answer_media_question(gift=True)
        self.assertTrue(saved.is_gift)
        self.assertTrue(editor.quiz_to_json(quiz)['rounds'][0]['themes'][0]['questions'][0]['gift'])
        self.assertTrue(rooms.quiz_snapshot(quiz)[0]['themes'][0]['questions'][0]['gift'])

    def test_gift_mark_needs_real_true(self):
        _, saved = self.answer_media_question(gift='yes')
        self.assertFalse(saved.is_gift)

    def answer_media_question(self, **fields):
        quiz = Quiz.objects.create(author=self.user)
        self.put(quiz, {'rounds': [{'themes': [{'questions': [{'text': 'Питання', **fields}]}]}]})
        return quiz, Question.objects.get(theme__round__quiz=quiz)

    def test_answer_media_is_saved_for_any_question_kind(self):
        media = self.upload('image', self.png()).json()
        quiz, saved = self.answer_media_question(answerMedia=media['media'])
        self.assertEqual(saved.kind, 'text')
        self.assertEqual(saved.answer_media.name, media['media'])
        loaded = editor.quiz_to_json(quiz)['rounds'][0]['themes'][0]['questions'][0]
        self.assertEqual(loaded['answerMedia'], media['media'])
        self.assertEqual(loaded['answerMediaUrl'], media['mediaUrl'])
        self.assertEqual(rooms.quiz_snapshot(quiz)[0]['themes'][0]['questions'][0]['answer_media'], media['mediaUrl'])

    def test_audio_question_and_answer_are_saved(self):
        song = self.upload('audio', SimpleUploadedFile('x.mp3', self.AUDIO_SAMPLES['mp3'])).json()
        sound = self.upload('audio', SimpleUploadedFile('x.ogg', self.AUDIO_SAMPLES['ogg'])).json()
        quiz, saved = self.answer_media_question(kind='audio', media=song['media'], answerMedia=sound['media'])
        self.assertEqual(saved.kind, 'audio')
        self.assertEqual(saved.media.name, song['media'])
        self.assertEqual(saved.answer_media.name, sound['media'])
        snapshot = rooms.quiz_snapshot(quiz)[0]['themes'][0]['questions'][0]
        self.assertEqual(snapshot['media'], song['mediaUrl'])
        self.assertEqual(snapshot['answer_media'], sound['mediaUrl'])

    def test_final_question_is_saved_and_loaded(self):
        song = self.upload('audio', SimpleUploadedFile('x.mp3', self.AUDIO_SAMPLES['mp3'])).json()
        quiz = Quiz.objects.create(author=self.user)
        final = {'theme': 'Музика', 'kind': 'audio', 'text': 'Що за пісня?', 'answer': 'Гімн', 'media': song['media'],
                 'answerMedia': '../evil'}
        self.put(quiz, {'rounds': [], 'final': final})
        saved = FinalQuestion.objects.get(quiz=quiz)
        self.assertEqual((saved.theme, saved.kind, saved.media.name, saved.answer_media.name),
                         ('Музика', 'audio', song['media'], ''))
        loaded = editor.quiz_to_json(quiz)['final']
        self.assertEqual((loaded['theme'], loaded['mediaUrl']), ('Музика', song['mediaUrl']))
        self.assertEqual(rooms.final_snapshot(quiz)['media'], song['mediaUrl'])

    def test_final_question_is_kept_or_removed(self):
        quiz = Quiz.objects.create(author=self.user)
        self.put(quiz, {'rounds': [], 'final': {'theme': 'Т', 'text': 'Питання'}})
        self.put(quiz, {'rounds': []})
        self.assertTrue(FinalQuestion.objects.filter(quiz=quiz).exists())
        self.put(quiz, {'rounds': [], 'final': None})
        self.assertFalse(FinalQuestion.objects.filter(quiz=quiz).exists())
        self.assertIsNone(editor.quiz_to_json(quiz)['final'])
        self.assertIsNone(rooms.final_snapshot(quiz))

    def test_answer_media_rejects_foreign_paths(self):
        for bad in ('../db.sqlite3', 'questions/evil.html', 'https://example.com/a.png', 5, None):
            _, saved = self.answer_media_question(answerMedia=bad)
            self.assertEqual(saved.answer_media.name, '', bad)

    def test_room_snapshot_contains_media_url(self):
        media = self.upload('image', self.png()).json()
        quiz = Quiz.objects.create(author=self.user)
        self.put(quiz, {'rounds': [{'themes': [{'questions': [{'kind': 'image', 'media': media['media']}]}]}]})
        snapshot = rooms.quiz_snapshot(quiz)
        self.assertEqual(snapshot[0]['name'], 'Раунд 1')
        self.assertEqual(snapshot[0]['themes'][0]['questions'][0]['media'], media['mediaUrl'])


class CatalogTests(TestCase):
    def setUp(self):
        self.author = User.objects.create_user('author', password='x')
        self.client.force_login(self.author)

    def titles(self, url='/'):
        return [quiz.title for quiz in self.client.get(url).context['page']]

    def public_quiz(self, title='Публічний', tags=()):
        quiz = make_quiz(self.author, title=title)
        quiz.is_public = True
        quiz.save()
        quiz.tags.set(Tag.objects.filter(slug__in=tags))
        return quiz

    def test_catalog_shows_only_public_playable_quizzes_to_anyone(self):
        self.public_quiz('Публічний')
        make_quiz(self.author, title='Приватний')
        empty = Quiz.objects.create(title='Порожній', author=self.author, is_public=True)
        new_round = Round.objects.create(quiz=empty, name='Р')
        Question.objects.create(theme=Theme.objects.create(round=new_round, name='Т'), text='   ')
        self.public_quiz('')
        titles = [quiz.title for quiz in Client().get('/').context['page']]
        self.assertIn('Публічний', titles)
        self.assertIn('Приклад: перша гра', titles)
        self.assertNotIn('Приватний', titles)
        self.assertNotIn('Порожній', titles)
        self.assertNotIn('', titles)

    def test_recently_updated_quizzes_come_first(self):
        first = self.public_quiz('Старий', tags=['kino'])
        self.public_quiz('Новий', tags=['kino'])
        self.assertEqual(self.titles('/?tag=kino'), ['Новий', 'Старий'])
        first.save()
        self.assertEqual(self.titles('/?tag=kino'), ['Старий', 'Новий'])
        self.assertEqual([quiz.title for quiz in self.client.get('/profile').context['own']], ['Старий', 'Новий'])

    def test_catalog_counts_only_filled_questions(self):
        quiz = self.public_quiz()
        Question.objects.create(theme=quiz.rounds.first().themes.first(), text='')
        card = next(item for item in self.client.get('/').context['page'] if item.pk == quiz.pk)
        self.assertEqual(card.num_questions, 1)

    def test_filter_by_tag(self):
        self.public_quiz('Про кіно', tags=['kino'])
        self.public_quiz('Про ігри', tags=['ihry'])
        self.assertEqual(self.titles('/?tag=kino'), ['Про кіно'])
        self.assertEqual(self.titles('/?tag=nemaie'), [])
        self.assertContains(self.client.get('/?tag=nemaie'), 'За цим запитом квізів не знайдено')

    def test_search_ignores_case_for_cyrillic_and_keeps_filters(self):
        self.public_quiz('Великий Квіз про Кіно', tags=['kino'])
        self.public_quiz('Про ігри', tags=['ihry'])
        self.assertEqual(self.titles('/?q=кВіЗ'), ['Великий Квіз про Кіно'])
        self.assertEqual(self.titles('/?q=%23ігри'), ['Про ігри'])
        self.assertEqual(self.titles('/?q=кіно&tag=ihry'), [])
        self.assertEqual(self.titles('/?q=.*'), [])
        for index in range(CATALOG_PAGE_SIZE + 1):
            self.public_quiz(f'Пошук {index}')
        self.assertContains(self.client.get('/?q=пошук'), 'q=%D0%BF%D0%BE%D1%88%D1%83%D0%BA&amp;page=2')

    def test_search_finds_author_nickname(self):
        Profile.objects.create(user=self.author, nickname='Зоряна')
        self.public_quiz('Без згадки')
        self.assertEqual(self.titles('/?q=зоряна'), ['Без згадки'])
        self.assertContains(Client().get('/'), 'Автор: Зоряна')

    def test_catalog_is_paginated(self):
        for index in range(CATALOG_PAGE_SIZE + 1):
            self.public_quiz(f'Квіз {index}', tags=['kino'])
        response = self.client.get('/?tag=kino')
        self.assertEqual(len(response.context['page']), CATALOG_PAGE_SIZE)
        self.assertContains(response, 'tag=kino&amp;page=2')
        self.assertEqual(len(self.client.get('/?tag=kino&page=2').context['page']), 1)

    def test_other_user_can_play_public_but_not_private_or_edit(self):
        public = self.public_quiz()
        private = make_quiz(self.author, title='Приватний')
        player = Client()
        player.force_login(User.objects.create_user('player', password='x'))
        self.assertEqual(player.get(f'/quizzes/{public.pk}/room').status_code, 200)
        self.assertEqual(player.get(f'/quizzes/{private.pk}/room').status_code, 404)
        self.assertEqual(player.get(f'/quizzes/{public.pk}/edit').status_code, 404)
        self.assertEqual(player.get(f'/api/quizzes/{public.pk}').status_code, 404)
        self.addCleanup(rooms._reset_for_tests)
        response = player.post(f'/quizzes/{public.pk}/room', {'max_players': 2, 'password': PASSWORD, 'speed': 20})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(GameRoom.objects.get().host.username, 'player')

    def test_anonymous_play_goes_to_login(self):
        public = self.public_quiz()
        self.assertIn('/login', Client().get(f'/quizzes/{public.pk}/room')['Location'])

    def test_new_quiz_is_private_until_author_opens_it(self):
        self.client.post('/quizzes/new')
        quiz = Quiz.objects.get(author=self.author)
        data = self.client.get(f'/api/quizzes/{quiz.pk}').json()
        self.assertFalse(data['isPublic'])
        self.assertEqual(data['tags'], [])
        self.assertTrue(any(tag['slug'] == 'kino' for tag in data['allTags']))

    def put(self, quiz, data):
        return self.client.put(f'/api/quizzes/{quiz.pk}', json.dumps(data), content_type='application/json')

    def test_editor_saves_public_flag_and_tags(self):
        quiz = make_quiz(self.author)
        self.put(quiz, {'title': '  Назва  ', 'isPublic': True, 'tags': ['kino', 'ihry', 'nemaie', 5], 'rounds': []})
        quiz.refresh_from_db()
        self.assertTrue(quiz.is_public)
        self.assertEqual(quiz.title, 'Назва')
        self.assertEqual({tag.slug for tag in quiz.tags.all()}, {'kino', 'ihry'})
        self.put(quiz, {'isPublic': 'yes', 'tags': 'kino', 'rounds': []})
        quiz.refresh_from_db()
        self.assertTrue(quiz.is_public)
        self.assertEqual(quiz.tags.count(), 2)
        self.put(quiz, {'isPublic': False, 'tags': [], 'rounds': []})
        quiz.refresh_from_db()
        self.assertFalse(quiz.is_public)
        self.assertEqual(quiz.tags.count(), 0)

    def test_tag_limit(self):
        quiz = make_quiz(self.author)
        slugs = list(Tag.objects.values_list('slug', flat=True))
        self.assertGreater(len(slugs), editor.MAX_TAGS)
        self.put(quiz, {'tags': slugs, 'rounds': []})
        self.assertEqual(quiz.tags.count(), editor.MAX_TAGS)

    def test_tag_names_are_seeded(self):
        self.assertTrue(Tag.objects.filter(slug='kino', name='Кіно').exists())


class NicknameJoinTests(RoomTestCase):
    def logged_in(self, username='registered'):
        client = Client()
        user = User.objects.create_user(username, password='x')
        client.force_login(user)
        return client, user

    def info(self, client):
        return client.get(f'{self.base}/join-info').json()

    def test_anonymous_invents_nickname_and_needs_password(self):
        data = self.info(Client())
        self.assertIsNone(data['nickname'])
        self.assertTrue(data['hasPassword'])
        self.assertEqual(self.join('').status_code, 400)
        self.assertEqual(self.join('Мій нік').status_code, 201)
        self.assertEqual(GameRoom.objects.get(code=self.code).state['players'][0]['name'], 'Мій нік')

    def test_registered_player_gets_profile_nickname(self):
        client, user = self.logged_in()
        self.assertEqual(self.info(client)['nickname'], 'registered')
        Profile.objects.create(user=user, nickname='Зірка')
        self.assertEqual(self.info(client)['nickname'], 'Зірка')
        response = post_json(client, f'{self.base}/join', {'name': 'Підміна', 'password': PASSWORD})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(GameRoom.objects.get(code=self.code).state['players'][0]['name'], 'Зірка')

    def test_registered_player_still_needs_password(self):
        client, _ = self.logged_in()
        self.assertEqual(post_json(client, f'{self.base}/join', {'password': 'wrong'}).status_code, 403)

    def test_registered_player_returns_with_same_score_without_password(self):
        client, _ = self.logged_in()
        token = post_json(client, f'{self.base}/join', {'password': PASSWORD}).json()['token']
        self.assertTrue(self.info(client)['returning'])
        again = post_json(client, f'{self.base}/join', {})
        self.assertEqual(again.status_code, 201)
        self.assertEqual(again.json()['token'], token)
        self.assertEqual(len(GameRoom.objects.get(code=self.code).state['players']), 1)

    def test_taken_nickname_is_reported(self):
        self.token('registered')
        client, _ = self.logged_in()
        response = post_json(client, f'{self.base}/join', {'password': PASSWORD})
        self.assertEqual(response.status_code, 409)
        self.assertIn('зайнятий', response.json()['error'])

    def test_nobody_can_pose_as_host(self):
        self.assertEqual(self.join('ведучий').status_code, 409)
        form = ProfileForm({'nickname': 'Ведучий'})
        self.assertIn('nickname', form.errors)

    def test_host_cannot_join_own_room_as_player(self):
        self.assertEqual(post_json(self.host, f'{self.base}/join', {'password': PASSWORD}).status_code, 409)
        self.assertRedirects(self.host.get(f'/r/{self.code}'), f'/host/{self.code}')

    def test_state_does_not_expose_account_ids(self):
        client, user = self.logged_in()
        token = post_json(client, f'{self.base}/join', {'password': PASSWORD}).json()['token']
        state = self.first_event(Client(), f'?token={token}')
        self.assertNotIn('user_id', state['players'][0])
        self.assertNotIn('token', state['players'][0])

    def test_profile_saves_nickname(self):
        client, user = self.logged_in()
        client.post('/profile', {'nickname': '  Нова зірка  '})
        self.assertEqual(Profile.objects.get(user=user).nickname, 'Нова зірка')
        self.assertContains(client.get('/'), 'Профіль: Нова зірка')
        self.assertFalse(ProfileForm({'nickname': 'x' * 21}).is_valid())


class PublicGameTests(TestCase):
    def setUp(self):
        rooms._reset_for_tests()
        self.addCleanup(rooms._reset_for_tests)
        self.user = User.objects.create_user('host', password='x')
        self.client.force_login(self.user)
        self.quiz = make_quiz(self.user, title='Мій квіз')

    def create(self, **overrides):
        data = {'max_players': 2, 'speed': 20, 'is_public': 'on', **overrides}
        return self.client.post(f'/quizzes/{self.quiz.pk}/room', data)

    def test_public_game_has_no_password_and_anyone_joins(self):
        self.assertEqual(self.create().status_code, 302)
        record = GameRoom.objects.get()
        self.assertTrue(record.is_public)
        self.assertEqual(record.password, '')
        info = Client().get(f'/api/rooms/{record.code}/join-info').json()
        self.assertFalse(info['hasPassword'])
        self.assertEqual(info['title'], 'Мій квіз')
        response = post_json(Client(), f'/api/rooms/{record.code}/join', {'name': 'Гість'})
        self.assertEqual(response.status_code, 201)

    def test_password_is_ignored_for_public_and_required_for_private(self):
        response = self.client.post(f'/quizzes/{self.quiz.pk}/room', {'max_players': 2, 'speed': 20})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Придумай пароль')
        self.assertEqual(GameRoom.objects.count(), 0)
        self.assertEqual(self.create(password='abc').status_code, 302)
        self.assertEqual(GameRoom.objects.get().password, '')

    def test_private_room_with_empty_password_is_not_opened(self):
        code = rooms.create(self.quiz, self.user, password=PASSWORD, max_players=2, speed=20)
        self.assertEqual(post_json(Client(), f'/api/rooms/{code}/join', {'name': 'Гість'}).status_code, 403)
        self.assertNotContains(Client().get('/games'), code)

    def test_list_shows_public_games_and_full_state(self):
        self.create()
        record = GameRoom.objects.get()
        page = Client().get('/games')
        self.assertContains(page, 'Мій квіз')
        self.assertContains(page, f'/r/{record.code}')
        self.assertContains(page, 'гравців: 0 із 2')
        for name in ('Один', 'Два'):
            post_json(Client(), f'/api/rooms/{record.code}/join', {'name': name})
        full = Client().get('/games')
        self.assertContains(full, 'Заповнена')
        self.assertNotContains(full, f'/r/{record.code}')
        self.assertNotContains(full, record.state['players'][0]['token'] if record.state['players'] else 'немає-токена')

    def test_list_hides_finished_and_abandoned_games(self):
        self.create()
        record = GameRoom.objects.get()
        post_json(self.client, f'/api/rooms/{record.code}/host-action', {'type': 'finish'})
        self.assertNotContains(Client().get('/games'), record.code)
        post_json(self.client, f'/api/rooms/{record.code}/host-action', {'type': 'resume'})
        self.assertContains(Client().get('/games'), record.code)
        GameRoom.objects.update(updated_at=timezone.now() - PUBLIC_GAME_TTL - timedelta(minutes=1))
        self.assertNotContains(Client().get('/games'), record.code)

    def test_actions_keep_game_in_list(self):
        self.create()
        GameRoom.objects.update(updated_at=timezone.now() - PUBLIC_GAME_TTL - timedelta(minutes=1))
        code = GameRoom.objects.get().code
        post_json(Client(), f'/api/rooms/{code}/join', {'name': 'Гість'})
        self.assertContains(Client().get('/games'), code)

    def test_home_shows_public_games_widget_and_nav(self):
        self.create()
        code = GameRoom.objects.get().code
        home = Client().get('/')
        self.assertContains(home, f'/r/{code}')
        self.assertContains(home, 'href="/games"')

    def test_room_state_tells_host_it_is_public(self):
        self.create()
        code = GameRoom.objects.get().code
        response = self.client.get(f'/api/rooms/{code}/events')
        chunk = next(iter(response.streaming_content)).decode()
        close_stream(response)
        self.assertTrue(json.loads(chunk.split('\n\n')[0].removeprefix('data: '))['isPublic'])


class OneRoomPerUserTests(TestCase):
    def setUp(self):
        rooms._reset_for_tests()
        self.addCleanup(rooms._reset_for_tests)
        self.user = User.objects.create_user('host', password='x')
        self.client.force_login(self.user)
        self.quiz = make_quiz(self.user)
        self.url = f'/quizzes/{self.quiz.pk}/room'
        self.data = {'max_players': 2, 'speed': 20, 'password': PASSWORD}

    def open_room(self):
        self.assertEqual(self.client.post(self.url, self.data).status_code, 302)
        return GameRoom.objects.filter(host=self.user).latest('created_at').code

    def test_second_room_is_refused_with_link_to_rooms(self):
        code = self.open_room()
        for response in (self.client.get(self.url), self.client.post(self.url, self.data)):
            self.assertRedirects(response, '/rooms')
        self.assertEqual(GameRoom.objects.count(), 1)
        self.assertContains(self.client.get(self.url, follow=True), f'У тебе вже є відкрита кімната {code}')

    def test_public_room_counts_too(self):
        self.client.post(self.url, {'max_players': 2, 'speed': 20, 'is_public': 'on'})
        self.assertRedirects(self.client.post(self.url, self.data), '/rooms')
        self.assertEqual(GameRoom.objects.count(), 1)

    def test_room_is_refused_under_lock_too(self):
        self.open_room()
        with self.assertRaises(GameError) as caught:
            rooms.create(self.quiz, self.user, password=PASSWORD, max_players=2, speed=20)
        self.assertEqual(caught.exception.status, 409)

    def test_other_user_can_open_own_room(self):
        self.open_room()
        other = Client()
        other.force_login(User.objects.create_user('other', password='x'))
        self.assertEqual(other.post(f'/quizzes/{make_quiz(User.objects.get(username="other")).pk}/room', self.data).status_code, 302)
        self.assertEqual(GameRoom.objects.count(), 2)

    def test_finished_or_deleted_room_frees_the_place(self):
        code = self.open_room()
        post_json(self.client, f'/api/rooms/{code}/host-action', {'type': 'finish'})
        second = self.open_room()
        self.assertNotEqual(second, code)
        self.client.post(f'/rooms/{second}/delete')
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_finished_room_cannot_resume_while_other_is_open(self):
        first = self.open_room()
        post_json(self.client, f'/api/rooms/{first}/host-action', {'type': 'finish'})
        second = self.open_room()
        response = post_json(self.client, f'/api/rooms/{first}/host-action', {'type': 'resume'})
        self.assertEqual(response.status_code, 409)
        self.assertIn(second, response.json()['error'])
        self.client.post(f'/rooms/{second}/delete')
        self.assertEqual(post_json(self.client, f'/api/rooms/{first}/host-action', {'type': 'resume'}).status_code, 200)

    def test_anonymous_user_cannot_create_room(self):
        anonymous = Client()
        self.assertIn('/login', anonymous.post(self.url, self.data)['Location'])
        self.assertEqual(GameRoom.objects.count(), 0)


class AdminDashboardTests(TestCase):
    def test_owner_sees_dashboard(self):
        self.client.force_login(User.objects.create_superuser('root', password='x'))
        quiz = make_quiz(title='Публічний для огляду')
        quiz.is_public = True
        quiz.save()
        response = self.client.get('/admin/')
        self.assertContains(response, 'Модерація публічних квізів')
        self.assertContains(response, 'Публічний для огляду')
        self.assertEqual(response.context['stats'][2]['value'], 1)

    def test_regular_user_has_no_admin_or_nav_link(self):
        self.client.force_login(User.objects.create_user('plain', password='x'))
        self.assertEqual(self.client.get('/admin/').status_code, 302)
        self.assertNotContains(self.client.get('/'), 'Адмінка')

    def test_staff_sees_nav_link(self):
        self.client.force_login(User.objects.create_superuser('root', password='x'))
        self.assertContains(self.client.get('/'), 'Адмінка')


class ProfileTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user('author', password='x')
        self.client.force_login(self.user)

    def test_profile_lists_own_quizzes_with_status(self):
        quiz = make_quiz(self.user, title='Мій квіз')
        response = self.client.get('/profile')
        self.assertContains(response, 'Мій квіз')
        self.assertContains(response, f'/quizzes/{quiz.pk}/room')
        self.assertContains(response, 'value="0" aria-pressed="true"')
        self.assertContains(response, 'value="1" aria-pressed="false"')

    def test_visibility_switch_changes_catalog(self):
        quiz = make_quiz(self.user, title='Перемикач')
        before = quiz.updated_at
        self.assertRedirects(self.client.post(f'/quizzes/{quiz.pk}/visibility', {'is_public': '1'}), '/profile')
        quiz.refresh_from_db()
        self.assertTrue(quiz.is_public)
        self.assertEqual(quiz.updated_at, before)
        self.assertContains(self.client.get('/profile'), 'value="1" aria-pressed="true"')
        self.assertContains(Client().get('/'), 'Перемикач')
        self.client.post(f'/quizzes/{quiz.pk}/visibility', {'is_public': '0'})
        quiz.refresh_from_db()
        self.assertFalse(quiz.is_public)
        self.assertNotContains(Client().get('/'), 'Перемикач')

    def test_visibility_switch_is_protected(self):
        quiz = make_quiz(User.objects.create_user('other', password='x'))
        url = f'/quizzes/{quiz.pk}/visibility'
        self.assertEqual(self.client.post(url, {'is_public': '1'}).status_code, 404)
        own = make_quiz(self.user)
        own_url = f'/quizzes/{own.pk}/visibility'
        self.assertEqual(self.client.get(own_url).status_code, 405)
        self.assertIn('/login', Client().post(own_url, {'is_public': '1'})['Location'])
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        self.assertEqual(strict.post(own_url, {'is_public': '1'}).status_code, 403)
        quiz.refresh_from_db()
        own.refresh_from_db()
        self.assertFalse(quiz.is_public)
        self.assertFalse(own.is_public)

    def test_public_quiz_without_questions_gets_warning(self):
        Quiz.objects.create(title='Порожній', author=self.user, is_public=True)
        self.assertContains(self.client.get('/profile'), 'На головну не потрапить')

    def test_old_address_redirects_to_profile(self):
        self.assertRedirects(self.client.get('/quizzes'), '/profile')

    def test_socials_are_saved_and_shown_in_catalog(self):
        SocialAccount.objects.create(user=self.user, provider='twitch', uid='1', extra_data={'login': 'streamer'})
        response = self.client.post('/profile', {
            'twitch': 'https://twitch.tv/typed-by-hand',
            'youtube': 'youtube.com/@channel',
            'tiktok': '',
        })
        self.assertRedirects(response, '/profile')
        record = Profile.objects.get(user=self.user)
        self.assertEqual(record.youtube, 'https://youtube.com/@channel')
        self.assertEqual(record.twitch, 'https://twitch.tv/streamer')
        quiz = make_quiz(self.user, title='Публічний')
        quiz.is_public = True
        quiz.save()
        home = Client().get('/')
        self.assertContains(home, 'href="https://twitch.tv/streamer"')
        self.assertContains(home, 'rel="noopener noreferrer nofollow ugc"')
        self.assertNotContains(home, 'TikTok')

    def test_browser_accepts_links_without_scheme(self):
        # У полі type=url браузер блокує відправку посилання без https://, хоча сервер його приймає
        self.assertNotContains(self.client.get('/profile'), 'type="url"')

    def test_private_quiz_does_not_reveal_socials(self):
        Profile.objects.create(user=self.user, twitch='https://twitch.tv/streamer')
        make_quiz(self.user, title='Приватний')
        self.assertNotContains(Client().get('/'), 'twitch.tv/streamer')

    def test_social_links_only_for_their_sites(self):
        bad = {
            'youtube': 'https://youtube.com.evil.example/',
            'tiktok': 'https://tiktok.com@evil.example/',
        }
        form = ProfileForm(bad)
        self.assertFalse(form.is_valid())
        self.assertEqual(set(form.errors), set(bad))
        for value in ('http://youtube.com/x', 'javascript:alert(1)', 'ftp://youtube.com/x'):
            self.assertIn('youtube', ProfileForm({'youtube': value}).errors, value)
        for field, value in (('youtube', 'https://youtu.be/abc'), ('tiktok', 'https://www.tiktok.com/@me')):
            self.assertTrue(ProfileForm({field: value}).is_valid(), value)

    def test_twitch_is_not_typed_by_hand(self):
        self.client.post('/profile', {'twitch': 'https://twitch.tv/someone-famous'})
        self.assertEqual(Profile.objects.get(user=self.user).twitch, '')
        self.assertNotContains(self.client.get('/profile'), 'name="twitch"')

    def test_disconnected_twitch_disappears(self):
        Profile.objects.create(user=self.user, twitch='https://twitch.tv/old')
        self.client.get('/profile')
        self.assertEqual(Profile.objects.get(user=self.user).twitch, '')

    @override_settings(SOCIALACCOUNT_PROVIDERS={'twitch': {'APP': {'client_id': 'id', 'secret': 's'}}})
    def test_profile_offers_twitch_connect(self):
        page = self.client.get('/profile')
        self.assertContains(page, 'action="/accounts/twitch/login/?process=connect&amp;next=%2Fprofile"')
        SocialAccount.objects.create(user=self.user, provider='twitch', uid='1', extra_data={'login': 'me'})
        page = self.client.get('/profile')
        self.assertContains(page, 'href="https://twitch.tv/me"')
        self.assertNotContains(page, 'Підключити Twitch')

    def test_unverified_twitch_cleared_by_migration(self):
        import importlib
        from django.apps import apps as global_apps
        migration = importlib.import_module('quiz.migrations.0013_clear_unverified_twitch')
        other = User.objects.create_user('verified', password='x')
        Profile.objects.create(user=self.user, twitch='https://twitch.tv/fake')
        Profile.objects.create(user=other, twitch='https://twitch.tv/verified')
        SocialAccount.objects.create(user=other, provider='twitch', uid='2', extra_data={'login': 'verified'})
        migration.clear_unverified(global_apps, None)
        self.assertEqual(Profile.objects.get(user=self.user).twitch, '')
        self.assertEqual(Profile.objects.get(user=other).twitch, 'https://twitch.tv/verified')

    def test_foreign_profile_is_not_changed(self):
        other = User.objects.create_user('other', password='x')
        Profile.objects.create(user=other, twitch='https://twitch.tv/other')
        self.client.post('/profile', {'twitch': 'https://twitch.tv/me'})
        other.profile.refresh_from_db()
        self.assertEqual(other.profile.twitch, 'https://twitch.tv/other')

    def test_editor_button_finishes_into_profile(self):
        script = (settings.BASE_DIR / 'static' / 'quiz' / 'js' / 'editor.js').read_text(encoding='utf-8')
        self.assertIn("this.isNew ? 'Створити квіз' : 'Зберегти'", script)
        self.assertIn("this.leaveTo('/profile')", script)
        self.assertNotIn('Створити кімнату', script)


def mp4_box(kind, body=b''):
    return struct.pack('>I4s', len(body) + 8, kind) + body


def recorded_mp4(version=1, fragmented=True, brands=5, fixed=False):
    """Відео, як його записує Chrome (fixed=False), і яким воно має бути, щоб Firefox знав тривалість."""
    long = 'Q' if version else 'I'
    head = version << 24
    moov = mp4_box(b'mvhd', struct.pack(f'>I{long}{long}I{long}I', head, 7, 7, 1000, 13988, 0))
    mdhd = mp4_box(b'mdhd', struct.pack(f'>I{long}{long}I{long}I', head, 7, 7, 30000, 0 if fixed else 13989, 0))
    moov += mp4_box(b'trak', mp4_box(b'tkhd', b't' * 24) + mp4_box(b'mdia', mdhd))
    has_total = fixed and brands >= 4
    if fragmented:
        total = mp4_box(b'mehd', struct.pack('>II', 0, 13988)) if has_total else b''
        moov += mp4_box(b'mvex', total + mp4_box(b'trex', b'x' * 24))
    ftyp = mp4_box(b'ftyp', b'isom' * (2 + brands - (4 if has_total else 0)))
    return ftyp + mp4_box(b'moov', moov) + mp4_box(b'moof', b'mdhd' * 8) + mp4_box(b'mdat', b'mdhd' * 50)


class RecordedVideoTests(TestCase):
    """Firefox не знає тривалості відео, записаного браузером, доки не виправити його опис."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.root)
        override.enable()
        self.addCleanup(override.disable)
        self.user = User.objects.create_user('recorder', password='x')

    def test_upload_moves_duration_to_its_place(self):
        for version, brands, kind in product((0, 1), (2, 5), ('video', 'audio')):
            data, fixed = recorded_mp4(version, brands=brands), recorded_mp4(version, brands=brands, fixed=True)
            # Кадри мають лишитися на своїх місцях: ці місця записані у файлі
            self.assertEqual((len(data), data.index(b'moof')), (len(fixed), fixed.index(b'moof')))
            with self.subTest(version=version, brands=brands, kind=kind):
                saved = editor.save_upload(SimpleUploadedFile('v.mp4', data), kind, self.user)
                self.assertEqual((Path(self.root) / saved['media']).read_bytes(), fixed)

    def test_ordinary_fixed_or_broken_file_is_left_alone(self):
        recorded = recorded_mp4()
        whole_moov = recorded.index(b'moof') - 4
        for data in [recorded_mp4(fragmented=False), recorded_mp4(fixed=True), b'', b'\x00\x00\x00\x18ftypmp42',
                     *(recorded[:size] for size in range(whole_moov))]:
            with self.subTest(size=len(data)):
                file = BytesIO(data)
                self.assertFalse(mp4.fix_recorded_mp4(file))
                self.assertEqual(file.getvalue(), data)

    def test_migration_fixes_old_uploads_and_skips_missing(self):
        data = recorded_mp4()
        (Path(self.root) / 'questions').mkdir()
        for name in ('old.mp4', 'picture.png'):
            (Path(self.root) / 'questions' / name).write_bytes(data)
        for name in ('gone.mp4', 'old.mp4', 'picture.png'):
            MediaUpload.objects.create(owner=self.user, path=f'questions/{name}', size=1)
        migration = import_module('quiz.migrations.0014_fix_recorded_video_duration')
        with patch('builtins.print') as log:
            migration.fix_uploads(apps, None)
        self.assertIn('gone.mp4', log.call_args.args[0])
        self.assertEqual((Path(self.root) / 'questions/old.mp4').read_bytes(), recorded_mp4(fixed=True))
        self.assertEqual((Path(self.root) / 'questions/picture.png').read_bytes(), data)


class MediaAddressTests(TestCase):
    def test_fixed_recordings_get_new_address_past_caches(self):
        for name, version in (('a.mp4', '?v=2'), ('a.m4a', '?v=2'), ('a.webm', ''), ('a.png', ''), ('a.mp3', '')):
            file = SimpleNamespace(name=f'questions/{name}', url=f'/media/questions/{name}')
            with self.subTest(name=name):
                self.assertEqual(media_links.media_url(file), f'/media/questions/{name}{version}')

    def test_version_does_not_change_kind(self):
        self.assertEqual(game._media_kind('/media/questions/a.mp4?v=2'), 'video')
        self.assertEqual(game._media_kind('/media/questions/a.m4a?v=2'), 'audio')


class MediaServingTests(TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.root)
        override.enable()
        self.addCleanup(override.disable)
        with open(f'{self.root}/v.mp4', 'wb') as file:
            file.write(b'0123456789')

    def body(self, response):
        return b''.join(response.streaming_content)

    def test_full_file_and_type(self):
        response = self.client.get('/media/v.mp4')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'video/mp4')
        self.assertEqual(response['Accept-Ranges'], 'bytes')
        self.assertEqual(self.body(response), b'0123456789')

    def test_audio_types(self):
        expected = {'mp3': 'audio/mpeg', 'm4a': 'audio/mp4', 'ogg': 'audio/ogg', 'wav': 'audio/wav',
                    'flac': 'audio/flac'}
        for extension, content_type in expected.items():
            with open(f'{self.root}/a.{extension}', 'wb') as file:
                file.write(b'0123456789')
            response = self.client.get(f'/media/a.{extension}', headers={'Range': 'bytes=2-5'})
            self.assertEqual(response.status_code, 206, extension)
            self.assertEqual(response['Content-Type'], content_type, extension)
            self.body(response)

    def test_range_requests(self):
        cases = {'bytes=2-5': (b'2345', 'bytes 2-5/10'), 'bytes=7-': (b'789', 'bytes 7-9/10'),
                 'bytes=-2': (b'89', 'bytes 8-9/10'), 'bytes=8-99': (b'89', 'bytes 8-9/10')}
        for header, (expected, content_range) in cases.items():
            response = self.client.get('/media/v.mp4', headers={'Range': header})
            self.assertEqual(response.status_code, 206, header)
            self.assertEqual(response['Content-Range'], content_range)
            self.assertEqual(self.body(response), expected)

    def test_range_out_of_file(self):
        response = self.client.get('/media/v.mp4', headers={'Range': 'bytes=50-60'})
        self.assertEqual(response.status_code, 416)

    def test_absurdly_long_range_is_ignored(self):
        for header in (f'bytes={"9" * 5000}-', f'bytes=-{"9" * 5000}'):
            response = self.client.get('/media/v.mp4', headers={'Range': header})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(self.body(response), b'0123456789')

    def test_cannot_escape_folder_or_list_it(self):
        for url in ('/media/../manage.py', '/media/%2e%2e/manage.py', '/media/', '/media/none.mp4'):
            self.assertIn(self.client.get(url).status_code, (400, 404), url)


class AccountTests(TestCase):
    ATTACKER = {'Cf-Connecting-Ip': '203.0.113.9'}

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def signup(self, username):
        return self.client.post('/signup', {
            'username': username, 'password1': 'long-pass-9271', 'password2': 'long-pass-9271',
        }, headers=self.ATTACKER)

    def test_signups_from_one_address_are_limited(self):
        for number in range(SIGNUP_MAX_PER_HOUR):
            self.assertEqual(self.signup(f'bot{number}').status_code, 302)
            self.client.logout()
        response = self.signup('one-too-many')
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Забагато нових акаунтів')
        self.assertFalse(User.objects.filter(username='one-too-many').exists())
        other = self.client.post('/signup', {
            'username': 'friend', 'password1': 'long-pass-9271', 'password2': 'long-pass-9271',
        })
        self.assertEqual(other.status_code, 302)

    def test_rejected_signup_does_not_use_up_the_limit(self):
        for _ in range(SIGNUP_MAX_PER_HOUR + 1):
            self.client.post('/signup', {'username': 'x', 'password1': 'a', 'password2': 'b'}, headers=self.ATTACKER)
        self.assertEqual(self.signup('real').status_code, 302)

    def test_signup_logs_in_as_non_staff(self):
        response = self.client.post('/signup', {
            'username': 'newauthor', 'password1': 'long-pass-9271', 'password2': 'long-pass-9271',
        })
        self.assertRedirects(response, '/profile')
        user = User.objects.get(username='newauthor')
        self.assertFalse(user.is_staff)
        self.assertEqual(self.client.get('/admin/').status_code, 302)

    @override_settings(REGISTRATION_OPEN=False)
    def test_signup_can_be_closed(self):
        self.assertEqual(self.client.get('/signup').status_code, 404)

    def test_login_locks_after_failures(self):
        User.objects.create_user('locked-user', password='correct-horse')
        for _ in range(MAX_FAILURES):
            self.client.post('/login', {'username': 'locked-user', 'password': 'wrong'})
        response = self.client.post('/login', {'username': 'locked-user', 'password': 'correct-horse'})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_failures_from_other_address_do_not_lock_the_owner(self):
        User.objects.create_user('owner', password='correct-horse')
        credentials = {'username': 'owner', 'password': 'correct-horse'}
        for _ in range(MAX_FAILURES + 1):
            self.client.post('/login', {'username': 'owner', 'password': 'wrong'}, headers=self.ATTACKER)
        # Навіть правильний пароль з адреси нападника вже не перевіряється
        self.assertEqual(Client().post('/login', credentials, headers=self.ATTACKER).status_code, 200)
        self.assertEqual(self.client.post('/login', credentials).status_code, 302)

    def test_guessing_many_logins_from_one_address_is_locked(self):
        User.objects.create_user('victim', password='correct-horse')
        credentials = {'username': 'victim', 'password': 'correct-horse'}
        with patch('quiz.login_throttle.MAX_ADDRESS_FAILURES', 3):
            for number in range(3):
                self.client.post('/login', {'username': f'guess{number}', 'password': 'x'}, headers=self.ATTACKER)
            self.assertEqual(self.client.post('/login', credentials, headers=self.ATTACKER).status_code, 200)
            self.assertEqual(self.client.post('/login', credentials).status_code, 302)

    def test_public_pages_open(self):
        for url in ('/', '/login', '/signup'):
            self.assertEqual(self.client.get(url).status_code, 200, url)


class AdminTests(TestCase):
    def test_admin_pages_open(self):
        self.client.force_login(User.objects.create_superuser('root', password='x'))
        quiz = make_quiz()
        round_ = quiz.rounds.first()
        theme = round_.themes.first()
        for url in (
            reverse('admin:quiz_quiz_changelist'),
            reverse('admin:quiz_quiz_change', args=[quiz.pk]),
            reverse('admin:quiz_round_change', args=[round_.pk]),
            reverse('admin:quiz_theme_change', args=[theme.pk]),
            reverse('admin:quiz_gameroom_changelist'),
            reverse('admin:quiz_mediaupload_changelist'),
            reverse('admin:quiz_tag_changelist'),
            reverse('admin:quiz_profile_changelist'),
            reverse('admin:auth_user_changelist'),
        ):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_demo_quiz_migrated_to_round(self):
        demo = Quiz.objects.get(title='Приклад: перша гра')
        self.assertIsNone(demo.author)
        self.assertEqual(Question.objects.filter(theme__round__quiz=demo).count(), 15)
        points = list(demo.rounds.first().themes.first().questions.values_list('points', flat=True))
        self.assertEqual(points, [500, 400, 300, 200, 100])

    def test_question_validation(self):
        theme = make_quiz().rounds.first().themes.first()
        for bad in (Question(theme=theme, text='  '), Question(theme=theme, kind='video', text='є текст')):
            with self.assertRaises(ValidationError):
                bad.full_clean()


class ManagementCommandTests(TestCase):
    def test_ensure_admin_asks_when_no_superuser(self):
        with patch('quiz.management.commands.ensure_admin.call_command') as create:
            call_command('ensure_admin', stdout=StringIO())
        create.assert_called_once_with('createsuperuser')

    def test_ensure_admin_is_silent_when_superuser_exists(self):
        User.objects.create_superuser('host', password='x')
        with patch('quiz.management.commands.ensure_admin.call_command') as create:
            call_command('ensure_admin', stdout=StringIO())
        create.assert_not_called()

    def test_serve_refuses_busy_port(self):
        with socket.socket() as busy, patch('quiz.management.commands.serve.serve') as serve:
            busy.bind(('127.0.0.1', 0))
            busy.listen()
            with self.assertRaises(CommandError):
                call_command('serve', port=busy.getsockname()[1], stdout=StringIO())
        serve.assert_not_called()

    def test_serve_keeps_forwarded_proto_for_https_behind_proxy(self):
        # Без заголовка сайт за проксі з HTTPS_ONLY вважає кожен запит http і переадресовує без кінця
        with socket.socket() as free:
            free.bind(('127.0.0.1', 0))
            port = free.getsockname()[1]
        with patch('quiz.management.commands.serve.serve') as serve:
            call_command('serve', port=port, stdout=StringIO())
        self.assertIs(serve.call_args.kwargs['clear_untrusted_proxy_headers'], False)

    def test_serve_refuses_database_without_migrations(self):
        with patch('quiz.management.commands.serve.MigrationExecutor') as executor, \
                patch('quiz.management.commands.serve.serve') as serve:
            executor.return_value.migration_plan.return_value = [('migration', False)]
            with self.assertRaisesMessage(CommandError, 'manage.py migrate'):
                call_command('serve', port=1, stdout=StringIO())
        serve.assert_not_called()

    @override_settings(QUESTION_VIDEO_MAX_MB=100)
    def test_serve_rejects_bodies_larger_than_biggest_file(self):
        with socket.socket() as free:
            free.bind(('127.0.0.1', 0))
            port = free.getsockname()[1]
        with patch('quiz.management.commands.serve.serve') as serve:
            call_command('serve', port=port, stdout=StringIO())
        self.assertEqual(serve.call_args.kwargs['max_request_body_size'], 101 * 1024 * 1024)

    @override_settings(QUESTION_VIDEO_MAX_MB=20, QUESTION_AUDIO_MAX_MB=60)
    def test_serve_body_limit_counts_audio(self):
        with socket.socket() as free:
            free.bind(('127.0.0.1', 0))
            port = free.getsockname()[1]
        with patch('quiz.management.commands.serve.serve') as serve:
            call_command('serve', port=port, stdout=StringIO())
        self.assertEqual(serve.call_args.kwargs['max_request_body_size'], 61 * 1024 * 1024)

    def test_serve_flushes_events_immediately(self):
        with socket.socket() as free:
            free.bind(('127.0.0.1', 0))
            port = free.getsockname()[1]
        with patch('quiz.management.commands.serve.serve') as serve:
            call_command('serve', port=port, stdout=StringIO())
        # Без send_bytes=1 waitress затримує події гри в буфері
        self.assertEqual(serve.call_args.kwargs['send_bytes'], 1)


class RoomCodeHidingTests(TestCase):
    def test_game_script_masks_code_on_screen_and_in_invite(self):
        # Логіка лише в браузері: тест стежить, щоб код не показувався повз перемикач
        script = (settings.BASE_DIR / 'static/quiz/js/game.js').read_text(encoding='utf-8')
        self.assertIn("this.codeHidden ? HIDDEN_CODE : s.code", script)
        self.assertIn("this.codeHidden ? `${base}/r/${HIDDEN_CODE}` : link", script)
        self.assertEqual(script.count('}, s.code)'), 0)


class QuestionKindsScriptTests(TestCase):
    def test_editor_offers_every_question_kind(self):
        # Список типів у редакторі задано окремо від моделі: новий тип не має загубитися
        script = (settings.BASE_DIR / 'static/quiz/js/editor.js').read_text(encoding='utf-8')
        for value, label in Question.KINDS:
            self.assertIn(f"['{value}', '{label}']", script)

    def test_game_plays_audio_like_video(self):
        script = (settings.BASE_DIR / 'static/quiz/js/game.js').read_text(encoding='utf-8')
        self.assertIn("const PLAYING_KINDS = ['video', 'audio'];", script)
        self.assertIn("h('audio', { class: 'answer-audio'", script)


class FinalAndLoadingScriptTests(TestCase):
    # Логіка браузера: тести стежать, щоб ключові правила не загубилися під час правок
    def setUp(self):
        self.game = (settings.BASE_DIR / 'static/quiz/js/game.js').read_text(encoding='utf-8')
        self.editor = (settings.BASE_DIR / 'static/quiz/js/editor.js').read_text(encoding='utf-8')

    def test_player_reports_loaded_media(self):
        self.assertIn("api(`/api/rooms/${this.code}/loaded`", self.game)
        self.assertIn("'canplaythrough'", self.game)
        self.assertIn("el.addEventListener('error', done, { once: true });", self.game)

    def test_buzzer_is_closed_while_loading(self):
        can_buzz = self.game.split('canBuzz() {')[1].split('\n  }')[0]
        self.assertIn('!cur.loading', can_buzz)

    def test_final_form_keeps_typed_text(self):
        self.assertIn('if (this.finalForm?.key === formKey) return this.finalForm.el;', self.game)
        self.assertIn('if (!same) mount.replaceChildren(...nodes);', self.game)

    def test_editor_sends_final_question(self):
        self.assertIn('final: this.quiz.final,', self.editor)


class EditorPasteScriptTests(TestCase):
    # Вставка працює лише в браузері: тести стежать, щоб правила вставки не загубилися під час правок
    def setUp(self):
        self.script = (settings.BASE_DIR / 'static/quiz/js/editor.js').read_text(encoding='utf-8')

    def test_question_dialog_accepts_pasted_image(self):
        self.assertIn("dialog.addEventListener('paste', (event) => this.pasteImage(event, question, draw, error));",
                      self.script)
        self.assertIn("this.upload('image', file, button, error,", self.script)

    def test_text_paste_into_field_is_not_taken_over(self):
        self.assertIn("event.target.matches('textarea, input') && data.getData('text/plain').trim()", self.script)

    def test_paste_near_answer_goes_to_answer(self):
        self.assertIn("event.target.closest('.q-answer-text, .q-answer-media')", self.script)
        self.assertIn("class: 'q-answer-text'", self.script)


GOOGLE_APP = {'google': {'APP': {'client_id': 'test-google-id', 'secret': 'test-google-secret'}}}


class SocialLoginTests(TestCase):
    def test_no_buttons_without_keys(self):
        with override_settings(SOCIALACCOUNT_PROVIDERS={}):
            self.assertNotContains(self.client.get('/login'), 'social-login')

    @override_settings(SOCIALACCOUNT_PROVIDERS=GOOGLE_APP)
    def test_configured_service_gets_post_button(self):
        page = self.client.get('/login?next=/rooms').content.decode()
        self.assertIn('action="/accounts/google/login/?process=login&amp;next=%2Frooms"', page)
        self.assertIn('method="post"', page)
        self.assertNotIn('discord', page)

    @override_settings(SOCIALACCOUNT_PROVIDERS=GOOGLE_APP)
    def test_button_sends_user_to_google(self):
        response = self.client.post('/accounts/google/login/')
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith('https://accounts.google.com/'))
        self.assertIn('client_id=test-google-id', response['Location'])

    @override_settings(SOCIALACCOUNT_PROVIDERS=GOOGLE_APP)
    def test_login_does_not_start_on_plain_link(self):
        # Сторонній сайт не може запустити вхід звичайним посиланням чи картинкою
        self.assertEqual(self.client.get('/accounts/google/login/').status_code, 200)

    def test_cancelled_login_page_uses_site_layout(self):
        page = self.client.get('/accounts/3rdparty/login/cancelled/')
        self.assertContains(page, 'Вхід скасовано')
        self.assertContains(page, 'class="center-page"')

    @override_settings(SOCIALACCOUNT_PROVIDERS=GOOGLE_APP)
    def test_failed_login_page_uses_site_layout(self):
        page = self.client.get('/accounts/google/login/callback/?code=x&state=forged')
        self.assertContains(page, 'Не вдалося увійти', status_code=401)
        self.assertContains(page, 'href="/login"', status_code=401)

    def test_social_signup_form_uses_site_layout(self):
        from django import forms
        from django.template.loader import render_to_string

        class Form(forms.Form):
            username = forms.CharField(label='Імʼя користувача')

        account = type('Account', (), {'get_provider': type('P', (), {'name': 'Twitch'})()})()
        page = render_to_string('socialaccount/signup.html', {'form': Form(), 'account': account})
        self.assertIn('class="card"', page)
        self.assertIn('входу через Twitch', page)
        self.assertIn('name="username"', page)

    def test_password_signup_stays_on_own_page(self):
        response = self.client.get('/accounts/signup/')
        self.assertNotContains(response, 'name="password1"')

    def test_social_signup_follows_registration_switch(self):
        from .social import SocialAccountAdapter
        with override_settings(REGISTRATION_OPEN=False):
            self.assertFalse(SocialAccountAdapter().is_open_for_signup(None, None))
        with override_settings(REGISTRATION_OPEN=True):
            self.assertTrue(SocialAccountAdapter().is_open_for_signup(None, None))

    def test_keys_come_from_environment(self):
        script = 'import core.settings as s; print(sorted(s.SOCIALACCOUNT_PROVIDERS))'
        env = {**os.environ, 'DISCORD_CLIENT_ID': 'id', 'DISCORD_SECRET': 'secret', 'TWITCH_CLIENT_ID': '',
               'GOOGLE_CLIENT_ID': 'id-without-secret', 'GOOGLE_SECRET': ' '}
        result = subprocess.run([sys.executable, '-c', script], capture_output=True, text=True, env=env,
                                cwd=settings.BASE_DIR, check=True)
        self.assertEqual(result.stdout.strip(), "['discord']")


class GiftScriptTests(TestCase):
    # Кнопки дарунка живуть лише в браузері: тести стежать, щоб їх не загубили під час правок
    def setUp(self):
        self.game = (settings.BASE_DIR / 'static/quiz/js/game.js').read_text(encoding='utf-8')
        self.editor = (settings.BASE_DIR / 'static/quiz/js/editor.js').read_text(encoding='utf-8')

    def test_editor_has_gift_checkbox_only_for_board_questions(self):
        self.assertIn("isFinal ? null : h('label', { class: 'public-toggle q-gift' }", self.editor)
        self.assertIn('question.gift = event.target.checked;', self.editor)
        self.assertIn("gift: false,", self.editor)

    def test_players_send_choice_and_price_to_their_endpoints(self):
        self.assertIn("'gift-choose' : 'gift-bet'", self.game)
        self.assertIn("act('giftBet', { double: true })", self.game)
        self.assertIn("act('giftBet', { double: false })", self.game)

    def test_only_receiver_can_buzz_and_hidden_gift_is_not_rendered(self):
        self.assertIn("(!cur.gift || cur.gift.to === this.state.me)", self.game)
        self.assertIn("...(hidden ? [] : this.renderQuestionMedia(cur))", self.game)


class NginxConfigTests(TestCase):
    def setUp(self):
        self.config = (settings.BASE_DIR / 'deploy/nginx/kvizi.conf').read_text(encoding='utf-8')

    def test_game_stream_is_not_buffered(self):
        # З буфером події гри й заміри пінгу приходили б пачками
        stream = self.config.split('/events$ {')[1].split('}')[0]
        self.assertIn('proxy_buffering off;', stream)
        self.assertIn('proxy_read_timeout 1h;', stream)

    def test_upload_limit_fits_default_video_size(self):
        limit = int(re.search(r'client_max_body_size (\d+)m;', self.config).group(1))
        self.assertGreaterEqual(limit, 200)

    def test_player_ip_header_is_always_overwritten(self):
        self.assertIn('proxy_set_header Cf-Connecting-Ip $remote_addr;', self.config)

    def test_https_is_reported_to_django(self):
        self.assertIn('proxy_set_header X-Forwarded-Proto $scheme;', self.config)
        self.assertIn('proxy_set_header Host $host;', self.config)

    def test_proxies_to_serve_port(self):
        self.assertIn('server 127.0.0.1:3000;', self.config)


class StaticFilesTests(TestCase):
    def test_browser_must_recheck_site_code(self):
        for path in ('quiz/js/editor.js', 'quiz/js/game.js', 'quiz/style.css'):
            response = self.client.get(settings.STATIC_URL + path)
            self.assertEqual(response.status_code, 200, path)
            self.assertEqual(response['Cache-Control'], 'no-cache', path)
            self.assertTrue(response['ETag'], path)

    def test_unchanged_file_is_not_sent_again(self):
        first = self.client.get(settings.STATIC_URL + 'quiz/style.css')
        second = self.client.get(settings.STATIC_URL + 'quiz/style.css', headers={'If-None-Match': first['ETag']})
        self.assertEqual(second.status_code, 304)

    def test_every_update_changes_address_of_scripts(self):
        # Інакше після оновлення сайту Cloudflare лишає в браузері старий код на 4 години
        self.assertEqual(settings.STATIC_URL, f"/static/{static_version(settings.BASE_DIR / 'static')}/")
        self.assertContains(self.client.get('/'), f'href="{settings.STATIC_URL}quiz/style.css"')
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder) / 'js' / 'game.js'
            script.parent.mkdir()
            script.write_text('old', encoding='utf-8')
            old = static_version(Path(folder))
            self.assertEqual(static_version(Path(folder)), old)
            script.write_text('new', encoding='utf-8')
            self.assertNotEqual(static_version(Path(folder)), old)

    def test_scripts_import_each_other_by_relative_address(self):
        # Лише так відбиток в адресі першого скрипту переходить на решту
        for path in (settings.BASE_DIR / 'static/quiz/js').glob('*.js'):
            for address in re.findall(r"^import .* from '(.+)';", path.read_text(encoding='utf-8'), re.M):
                self.assertTrue(address.startswith('./'), f'{path.name}: {address}')


class CiCdFilesTests(TestCase):
    def workflow(self):
        return (settings.BASE_DIR / '.github' / 'workflows' / 'ci.yml').read_text(encoding='utf-8')

    def test_tests_run_on_postgres_like_in_docker(self):
        workflow = self.workflow()
        self.assertIn('image: postgres:18-alpine', workflow)
        self.assertIn('POSTGRES_HOST: localhost', workflow)
        self.assertIn('pip install -r requirements-docker.txt', workflow)
        self.assertIn('python manage.py test quiz --noinput', workflow)
        self.assertIn('makemigrations --check', workflow)

    def test_deploy_only_after_tests_from_main(self):
        # Репозиторій відкритий: чужі pull request не мають доходити до компʼютера з сайтом
        workflow = self.workflow()
        deploy = workflow[workflow.index('\n  deploy:'):]
        self.assertIn('needs: [tests, docker]', deploy)
        self.assertIn("github.event_name == 'push'", deploy)
        self.assertIn("github.ref == 'refs/heads/main'", deploy)
        self.assertIn("vars.DEPLOY_ENABLED == 'true'", deploy)
        self.assertIn('runs-on: [self-hosted, windows, kvizi]', deploy)
        self.assertIn('permissions:\n  contents: read', workflow)

    def test_workflow_has_no_real_secrets(self):
        workflow = self.workflow()
        self.assertNotIn('.env.docker', workflow.split('deploy:')[0])
        self.assertIn('SECRET_KEY: ci-only-not-a-real-secret', workflow)

    def test_deploy_runs_server_script_over_ssh(self):
        workflow = self.workflow()
        deploy = workflow[workflow.index('\n  deploy:'):]
        # Без BatchMode ssh чекав би пароля, і викладка зависла б замість помилки
        self.assertIn('ssh -o BatchMode=yes', deploy)
        self.assertIn('vars.DEPLOY_SSH', deploy)
        self.assertIn('$env:DEPLOY_PATH/deploy.sh', deploy)
        self.assertIn('$LASTEXITCODE -ne 0', deploy)
        # Адреса сервера й ключ не лежать у відкритому репозиторії
        self.assertNotRegex(workflow, r'\d+\.\d+\.\d+\.\d+')
        self.assertNotIn('PRIVATE KEY', workflow)
        self.assertNotIn('secrets.', workflow)

    def test_deploy_step_is_ascii_for_windows_powershell(self):
        workflow = self.workflow()
        run = workflow[workflow.index('        run: |', workflow.index('\n  deploy:')):]
        self.assertTrue(run.isascii())


class DockerFilesTests(TestCase):
    def read(self, name):
        return (settings.BASE_DIR / name).read_text(encoding='utf-8')

    def test_entrypoint_migrates_before_start_and_has_unix_line_endings(self):
        content = (settings.BASE_DIR / 'docker' / 'entrypoint.sh').read_bytes()
        # З переносами CRLF контейнер не запуститься: sh не знайде «/bin/sh\r»
        self.assertNotIn(b'\r', content)
        self.assertLess(content.index(b'migrate'), content.index(b'exec "$@"'))
        self.assertIn('*.sh text eol=lf', self.read('.gitattributes'))

    def test_image_runs_one_server_process_without_root(self):
        dockerfile = self.read('Dockerfile')
        self.assertIn('USER kvizi', dockerfile)
        self.assertIn('CMD ["python", "manage.py", "serve", "--port", "3000"]', dockerfile)
        self.assertNotIn('gunicorn', dockerfile)

    def test_secrets_and_data_stay_out_of_image(self):
        ignored = self.read('.dockerignore').split()
        for entry in ('.env', '.env.*', '*.sqlite3', 'media/', 'venv/'):
            self.assertIn(entry, ignored)

    def test_database_is_separate_and_closed_to_network(self):
        compose = self.read('docker-compose.yml')
        db = compose.split('  db:')[1].split('  web:')[0]
        self.assertIn('image: postgres:', db)
        self.assertNotIn('ports:', db)
        self.assertIn('POSTGRES_HOST: db', compose)
        self.assertIn('condition: service_healthy', compose)

    def test_database_allows_connection_for_every_server_thread(self):
        from quiz.management.commands import serve
        limit = int(re.search(r'max_connections=(\d+)', self.read('docker-compose.yml')).group(1))
        self.assertGreater(limit, serve.THREADS)

    def test_docker_requirements_add_postgres_driver(self):
        lines = self.read('requirements-docker.txt').split()
        self.assertIn('-r', lines)
        self.assertIn('requirements.txt', lines)
        self.assertTrue(any(line.startswith('psycopg[binary]==') for line in lines))

    def test_launch_scripts_keep_windows_formats(self):
        start = (settings.BASE_DIR / 'docker-start.bat').read_bytes()
        self.assertTrue(start.isascii())
        self.assertEqual(start.count(b'\n'), start.count(b'\r\n'))
        importer = (settings.BASE_DIR / 'scripts' / 'docker_import.ps1').read_bytes()
        self.assertTrue(importer.startswith(codecs.BOM_UTF8))
        self.assertEqual(importer.count(b'\n'), importer.count(b'\r\n'))

    def test_import_script_deletes_dump_with_password_hashes(self):
        script = self.read('scripts/docker_import.ps1').lstrip('﻿')
        self.assertIn('Remove-Item $dump', script.split('} finally {')[1])


class DockerSettingsTests(TestCase):
    def databases_with(self, **env):
        import os
        import subprocess
        import sys
        # Лише читання налаштувань: драйвер PostgreSQL є в образі Docker, а не в venv
        code = 'import json, core.settings as s; print(json.dumps(s.DATABASES["default"], default=str))'
        environ = {**os.environ, 'DJANGO_SETTINGS_MODULE': 'core.settings', 'PYTHONIOENCODING': 'utf-8', **env}
        for name in ('POSTGRES_HOST', 'POSTGRES_PASSWORD'):
            if name not in env:
                environ.pop(name, None)
        result = subprocess.run([sys.executable, '-c', code], cwd=settings.BASE_DIR, env=environ,
                                capture_output=True, text=True, encoding='utf-8', check=True)
        return json.loads(result.stdout)

    def test_postgres_is_used_when_host_is_given(self):
        database = self.databases_with(POSTGRES_HOST='db', POSTGRES_PASSWORD='secret')
        self.assertEqual(database['ENGINE'], 'django.db.backends.postgresql')
        self.assertEqual((database['HOST'], database['NAME'], database['USER']), ('db', 'kvizi', 'kvizi'))
        self.assertEqual(database['CONN_MAX_AGE'], 0)

    def test_sqlite_stays_without_docker(self):
        self.assertEqual(self.databases_with()['ENGINE'], 'django.db.backends.sqlite3')


class DockerEnvFileTests(TestCase):
    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('init_docker_env',
                                                      settings.BASE_DIR / 'scripts' / 'init_docker_env.py')
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def values(self, text):
        return dict(line.split('=', 1) for line in text.splitlines() if line and not line.startswith('#'))

    def test_domain_turns_on_https_and_trusted_origin(self):
        values = self.values(self.module.render('kvizi.example.com'))
        self.assertEqual(values['ALLOWED_HOSTS'], 'localhost,127.0.0.1,kvizi.example.com')
        self.assertEqual(values['CSRF_TRUSTED_ORIGINS'], 'https://kvizi.example.com')
        self.assertEqual((values['HTTPS_ONLY'], values['DEBUG']), ('True', 'False'))

    def test_secrets_are_random(self):
        first, second = self.values(self.module.render()), self.values(self.module.render())
        for name in ('SECRET_KEY', 'POSTGRES_PASSWORD'):
            self.assertGreaterEqual(len(first[name]), 32)
            self.assertNotEqual(first[name], second[name])
        self.assertEqual(first['HTTPS_ONLY'], 'False')

    def test_existing_file_keeps_database_password(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        env_file = settings.BASE_DIR.__class__(folder) / '.env.docker'
        env_file.write_text('POSTGRES_PASSWORD=old\n', encoding='utf-8')
        with patch.object(self.module, 'ENV_FILE', env_file), patch('sys.argv', ['init_docker_env.py']), \
                patch('sys.stdout', StringIO()):
            self.module.main()
        self.assertEqual(env_file.read_text(encoding='utf-8'), 'POSTGRES_PASSWORD=old\n')


class ImportQuizDataTests(TestCase):
    def dump(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        path = f'{folder}/dump.json'
        # Через stdout: dumpdata -o пише в кодуванні системи, а тести не вмикають режим UTF-8, як скрипт перенесення
        output = StringIO()
        call_command('dumpdata', '--natural-foreign', '--natural-primary', '-e', 'contenttypes',
                     '-e', 'auth.permission', '-e', 'admin.logentry', '-e', 'sessions', stdout=output)
        with open(path, 'w', encoding='utf-8') as file:
            file.write(output.getvalue())
        return path

    def test_data_moves_into_empty_database(self):
        user = User.objects.create_user('author', password='author-pass-123')
        quiz = make_quiz(user, title='Мій квіз')
        FinalQuestion.objects.create(quiz=quiz, theme='Космос', text='Питання')
        path = self.dump()
        quizzes = Quiz.objects.count()
        # Нова база після міграцій: акаунтів немає, а демо-квіз і хештеги вже є
        User.objects.all().delete()
        Quiz.objects.filter(pk=quiz.pk).delete()
        make_quiz(None, title='Приклад: перша гра')
        call_command('import_quiz_data', path, stdout=StringIO())
        self.assertEqual(Quiz.objects.count(), quizzes)
        restored = Quiz.objects.get(title='Мій квіз')
        self.assertEqual(restored.author.username, 'author')
        self.assertTrue(restored.author.check_password('author-pass-123'))
        self.assertEqual(restored.final.theme, 'Космос')
        self.assertEqual(Question.objects.get(theme__round__quiz=restored).answer, 'Секрет')

    def test_filled_database_is_not_touched(self):
        User.objects.create_user('someone')
        path = self.dump()
        with self.assertRaisesMessage(CommandError, 'не порожня'):
            call_command('import_quiz_data', path, stdout=StringIO())


class LaunchFilesTests(TestCase):
    def test_start_bat_is_ascii_with_windows_line_endings(self):
        # З переносами LF cmd читає файл хибно: так уже ламався запуск
        content = (settings.BASE_DIR / 'start.bat').read_bytes()
        self.assertTrue(content.isascii())
        self.assertEqual(content.count(b'\n'), content.count(b'\r\n'))

    def test_run_dev_keeps_bom_for_powershell_5(self):
        # PowerShell 5.1 читає .ps1 без BOM як ANSI, і кирилиця ламається
        content = (settings.BASE_DIR / 'scripts' / 'run_dev.ps1').read_bytes()
        self.assertTrue(content.startswith(codecs.BOM_UTF8))
        self.assertEqual(content.count(b'\n'), content.count(b'\r\n'))

    def test_run_dev_binds_only_to_this_computer(self):
        # Режим розробки показує подробиці помилок, тому в мережу його не відкриваємо
        content = (settings.BASE_DIR / 'scripts' / 'run_dev.ps1').read_text(encoding='utf-8-sig')
        self.assertIn('runserver 127.0.0.1:3000', content)


class RedesignTests(TestCase):
    def styles(self):
        return (settings.BASE_DIR / 'static' / 'quiz' / 'style.css').read_text(encoding='utf-8')

    def test_all_colors_live_in_root_variables(self):
        styles = self.styles()
        root_end = styles.index('}', styles.index(':root'))
        rest = styles[root_end:]
        self.assertEqual(re.findall(r'#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(', rest), [])

    def test_interactive_elements_have_all_states(self):
        styles = self.styles()
        self.assertIn(':focus-visible', styles)
        for selector in ('.btn', '.buzz', 'button.tag', '.link-button', '.editor-theme-tools button'):
            for state in (':hover', ':active', ':disabled'):
                self.assertIn(selector + state, styles, selector + state)

    def test_touch_targets_are_at_least_44px(self):
        self.assertIn('--tap: 44px;', self.styles())

    def test_phone_layout_moves_game_actions_to_bottom(self):
        script = (settings.BASE_DIR / 'static' / 'quiz' / 'js' / 'game.js').read_text(encoding='utf-8')
        for name in ('game-top', 'game-actions', 'game-scores'):
            self.assertIn(f"class: '{name}'", script)
        phone = self.styles().split('@media (max-width: 720px)')[1]
        self.assertIn('.game-body, .game-main { display: contents; }', phone)
        self.assertIn('.game-actions { order: 5; }', phone)

    def test_pages_have_skip_link(self):
        page = Client().get('/')
        self.assertContains(page, 'class="skip-link" href="#content"')
        self.assertContains(page, 'id="content"')

    def test_unknown_page_uses_site_layout(self):
        page = Client().get('/no-such-page')
        self.assertContains(page, 'Сторінку не знайдено', status_code=404)
        self.assertContains(page, 'class="center-page"', status_code=404)
        self.assertContains(page, 'class="site-nav"', status_code=404)

    def test_password_help_list_stays_inside_hint(self):
        # Список у <p> браузер виносить за межі абзацу, і підказка втрачає приглушений стиль
        page = Client().get('/signup').content.decode()
        self.assertIn('<div class="field-help"><ul>', page)


class EditorPreviewScriptTests(TestCase):
    # Превʼю живе лише в браузері: тести стежать, щоб воно не загубилося під час правок
    def setUp(self):
        self.script = (settings.BASE_DIR / 'static/quiz/js/editor.js').read_text(encoding='utf-8')
        self.styles = (settings.BASE_DIR / 'static/quiz/style.css').read_text(encoding='utf-8')

    def test_question_dialog_opens_preview_only_for_filled_question(self):
        self.assertIn("if (isFilled(question)) this.openPreview(theme, question);", self.script)
        self.assertIn("}, 'Превʼю'),", self.script)

    def test_preview_looks_like_game_and_hides_answer_first(self):
        preview = self.script.split('  openPreview(theme, question) {')[1].split('\n  }\n')[0]
        for name in ('stage', 'question', 'question-head', 'question-body'):
            self.assertIn(f"class: '{name}'", preview)
        self.assertIn("{ class: 'answer', hidden: true }", preview)

    def test_board_and_final_cells_show_question_content(self):
        self.assertIn('cellBody(question, points)', self.script)
        self.assertIn("cellBody(final, final.theme || 'Без теми')", self.script)
        content = self.script.split('const cellContent = ')[1].split('\n};')[0]
        for part in ("h('img'", "h('video'", 'question.text.trim()'):
            self.assertIn(part, content)
        for name in ('editor-cell-media', 'editor-cell-text', 'preview-dialog'):
            self.assertIn(f'.{name}', self.styles)


class CellKindTests(TestCase):
    def test_players_and_host_get_question_kind_on_board(self):
        room = game.create_room('x', [{'name': 'Р', 'themes': [{'name': 'Т', 'questions': [
            question(100), question(200, kind='image', media='/media/a.png'),
        ]}]}], 'ABCDEF')
        player = game.add_player(room, 'Аня')
        for view in (game.view_for(room, 'host'), game.view_for(room, 'player', player.id)):
            self.assertEqual([cell['kind'] for cell in view['themes'][0]['cells']], ['text', 'image'])

    def test_board_draws_icon_for_every_media_kind_for_both_roles(self):
        script = (settings.BASE_DIR / 'static/quiz/js/game.js').read_text(encoding='utf-8')
        icons = script.split('const CELL_ICONS = {')[1].split('\n};')[0]
        for kind, _ in Question.KINDS:
            if kind != Question.TEXT:
                self.assertIn(f'  {kind}: [', icons)
        for tag in ('button', 'div'):
            self.assertIn(f"h('{tag}', props, label, cellIcon(cell.kind))", script)


class HostMediaControlTests(TestCase):
    """Відео й музику запускає, зупиняє й перемотує ведучий, і в усіх гравців вони йдуть однаково."""
    VIDEO = {**FINAL, 'kind': 'video', 'media': '/media/questions/f.mp4'}

    def open_video(self, start=True):
        room, a, b = make_game()
        game.host_action(room, {'type': 'open', 't': 0, 'q': 2}, now=100)
        if start:
            game.host_action(room, {'type': 'mediaStart'}, now=110)
        return room, a, b

    def view(self, room, player, now):
        return game.view_for(room, 'player', player.id, now=now)['current']

    def test_players_see_nothing_until_host_starts(self):
        room, a, _ = self.open_video(start=False)
        view = self.view(room, a, 109)
        self.assertEqual((view['waiting'], view['text'], view['playing'], view['mediaTime']), (True, '', False, 0))
        self.assertEqual(game.view_for(room, 'host', now=109)['current']['text'], 'Що за фільм?')
        with self.assertRaisesMessage(GameError, 'ще не запустив'):
            game.buzz(room, a, now=109)
        game.host_action(room, {'type': 'mediaStart'}, now=110)
        view = self.view(room, a, 113)
        self.assertEqual((view['waiting'], view['text'], view['playing'], view['mediaTime']),
                         (False, 'Що за фільм?', True, 3))
        with self.assertRaisesMessage(GameError, 'вже запущено'):
            game.host_action(room, {'type': 'mediaStart'}, now=114)

    def test_picture_and_text_open_at_once(self):
        for q in (0, 3):
            room, a, _ = make_game()
            game.host_action(room, {'type': 'open', 't': 0, 'q': q}, now=100)
            self.assertFalse(self.view(room, a, 101)['waiting'])
            for action in ({'type': 'mediaStart'}, {'type': 'mediaPlay', 'playing': True}, {'type': 'mediaSeek', 'time': 1}):
                with self.assertRaises(GameError):
                    game.host_action(room, action, now=101)

    def test_end_of_loading_and_game_pause_do_not_start_video(self):
        room, a, b = make_game()
        go_online(a, b)
        game.host_action(room, {'type': 'open', 't': 0, 'q': 2}, now=100)
        self.assertTrue(game.advance(room, 100 + game.LOAD_WAIT_SECONDS))
        game.host_action(room, {'type': 'pause', 'paused': True}, now=106)
        game.host_action(room, {'type': 'pause', 'paused': False}, now=107)
        view = self.view(room, a, 120)
        self.assertEqual((view['loading'], view['waiting'], view['playing']), (False, True, False))

    def test_seek_moves_everyone(self):
        room, a, b = self.open_video()
        game.host_action(room, {'type': 'mediaSeek', 'time': 50.5}, now=115)
        for player in (a, b):
            view = self.view(room, player, 117)
            self.assertEqual((view['mediaTime'], view['mediaSeeks'], view['playing']), (52.5, 1, True))
        for bad in (-1, None, '5', True, float('nan'), float('inf'), game.MAX_MEDIA_SECONDS + 1):
            with self.assertRaises(GameError):
                game.host_action(room, {'type': 'mediaSeek', 'time': bad}, now=118)

    def test_seek_before_start_chooses_first_moment(self):
        room, a, _ = self.open_video(start=False)
        game.host_action(room, {'type': 'mediaSeek', 'time': 30}, now=105)
        self.assertEqual(self.view(room, a, 109)['mediaTime'], 30)
        game.host_action(room, {'type': 'mediaStart'}, now=110)
        self.assertEqual(self.view(room, a, 111)['mediaTime'], 31)

    def test_stopped_video_keeps_button_open(self):
        room, a, _ = self.open_video()
        game.host_action(room, {'type': 'mediaPlay', 'playing': False}, now=114)
        self.assertEqual(self.view(room, a, 130)['mediaTime'], 4)
        press(room, a, now=131)
        with self.assertRaises(GameError):
            game.host_action(room, {'type': 'mediaPlay', 'playing': True}, now=132)
        game.host_action(room, {'type': 'wrong'}, now=133)
        # Ведучий зупинив відео сам, тож помилка гравця його не запускає
        self.assertFalse(self.view(room, a, 134)['playing'])
        game.host_action(room, {'type': 'mediaPlay', 'playing': True}, now=135)
        self.assertEqual(self.view(room, a, 137)['mediaTime'], 6)

    def test_running_video_goes_on_after_wrong_answer(self):
        room, a, _ = self.open_video()
        press(room, a, now=112)
        game.host_action(room, {'type': 'wrong'}, now=120)
        self.assertEqual(self.view(room, a, 121)['mediaTime'], 3)

    def test_host_can_replay_after_answer(self):
        room, a, _ = self.open_video()
        game.host_action(room, {'type': 'reveal'}, now=115)
        self.assertFalse(self.view(room, a, 120)['playing'])
        game.host_action(room, {'type': 'mediaSeek', 'time': 0}, now=120)
        game.host_action(room, {'type': 'mediaPlay', 'playing': True}, now=120)
        self.assertEqual(self.view(room, a, 122)['mediaTime'], 2)

    def test_reveal_before_start_shows_question(self):
        room, a, _ = self.open_video(start=False)
        game.host_action(room, {'type': 'reveal'}, now=105)
        view = self.view(room, a, 106)
        self.assertEqual((view['waiting'], view['text']), (False, 'Що за фільм?'))

    def test_final_video_waits_for_host(self):
        room, a, _ = make_game()
        room.final_question = self.VIDEO
        a.score = 100
        game.host_action(room, {'type': 'finalStart'}, now=100)
        game.final_bet(room, a, 10, now=101)
        view = game.view_for(room, 'player', a.id, now=102)['final']
        self.assertEqual((view['waiting'], view['playing'], view['timerLeft']), (True, False, None))
        self.assertNotIn('text', view)
        with self.assertRaises(GameError):
            game.host_action(room, {'type': 'finalNext'}, now=103)
        game.host_action(room, {'type': 'mediaStart'}, now=110)
        self.assertEqual(room.final.deadline, 110 + game.DEFAULT_ANSWER_SECONDS)
        game.host_action(room, {'type': 'mediaSeek', 'time': 20}, now=112)
        restored = game.from_state(json.loads(json.dumps(game.to_state(room))), now=9000)
        self.assertEqual(game.view_for(restored, 'player', a.id, now=9003)['final']['mediaTime'], 23)
        game.final_answer(room, a, 'Юпітер', now=114)
        view = game.view_for(room, 'player', a.id, now=130)['final']
        self.assertEqual((view['phase'], view['playing'], view['mediaTime']), ('judging', False, 22))

    def test_final_without_players_does_not_wait(self):
        room, _, _ = make_game()
        room.final_question = self.VIDEO
        game.host_action(room, {'type': 'finalStart'}, now=100)
        self.assertEqual(room.final.phase, 'done')

    def test_room_saved_by_previous_version_still_opens(self):
        room, _, _ = self.open_video()
        state = json.loads(json.dumps(game.to_state(room)))
        for name in ('waiting', 'media_paused', 'seeks'):
            del state['current'][name]
        restored = game.from_state(state, now=9000)
        self.assertTrue(game.view_for(restored, 'host', now=9001)['current']['playing'])

    def test_game_signal_is_quiet_and_can_be_turned_off(self):
        script = (settings.BASE_DIR / 'static/quiz/js/game.js').read_text(encoding='utf-8')
        self.assertLessEqual(float(re.search(r'const CHIME_VOLUME = ([\d.]+);', script).group(1)), 0.05)
        chime = script.split('  chime() {')[1].split('\n  }')[0]
        self.assertIn('if (this.soundsOff) return;', chime)
        # Інших системних звуків повз вимикач немає
        self.assertEqual(script.count('createOscillator'), chime.count('createOscillator'))
        self.assertIn('storageSet(SOUNDS_OFF_KEY', script)
        self.assertIn('this.renderSoundToggle(),', script)

    def test_closing_buttons_stand_apart(self):
        # «Показати відповідь» не можна скасувати, тож поруч із «Запустити» її легко натиснути випадково
        script = (settings.BASE_DIR / 'static/quiz/js/game.js').read_text(encoding='utf-8')
        styles = (settings.BASE_DIR / 'static/quiz/style.css').read_text(encoding='utf-8')
        closing = script.split('  renderClosing(only) {')[1].split('\n  }')[0]
        for action in ("type: 'reveal'", "'До табло без показу'"):
            self.assertEqual((script.count(action), closing.count(action)), (1, 1), action)
        # Головна кнопка по центру, а ці — у правому краї, біля чату
        self.assertRegex(styles, r'\.controls-closing \{ flex: 1 1 0;[^}]*justify-content: flex-end;[^}]*margin-left: 80px')
        self.assertIn(".controls:has(.controls-closing)::before { content: ''; flex: 1 1 0; margin-right: 80px; }", styles)

    def test_player_card_loads_history(self):
        script = (settings.BASE_DIR / 'static/quiz/js/game.js').read_text(encoding='utf-8')
        self.assertIn('/players/${player.id}/history', script)
        self.assertIn('this.loadHistory(player, history);', script)

    def test_browser_has_host_controls_and_own_volume(self):
        script = (settings.BASE_DIR / 'static/quiz/js/game.js').read_text(encoding='utf-8')
        for action in ('mediaStart', 'mediaPlay', 'mediaSeek'):
            self.assertIn(f"type: '{action}'", script)
        self.assertIn('storageSet(VOLUME_KEY', script)
        self.assertIn('hidden: !canSetVolume()', script)
        # Повзунок гучності лишається у фокусі, і пробіл однаково має натискати «ВІДПОВІСТИ»
        self.assertIn('input:not([type=range]), textarea', script)
        self.assertIn('!cur.loading && !cur.waiting', script.split('canBuzz() {')[1].split('\n  }')[0])


CLIP = 'https://www.youtube.com/watch?v=zNO0kxTClYo&start=112&end=126'
BUZZINGA_HEADER = ('round,col,cat,catDescription,row,customValue,clueText,correctResponse,isDailyDouble,clueType,topCaption,'
                   'bottomCaption,answerType,answerTopCaption,answerBottomCaption,buzzerActivationMode,isAudioOnly,'
                   'isAnswerAudioOnly')


class YoutubeLinkTests(TestCase):
    def test_all_link_forms_become_one(self):
        plain = 'https://www.youtube.com/watch?v=zNO0kxTClYo'
        for raw, expected in {
            'https://youtu.be/zNO0kxTClYo?si=abc': plain,
            'youtube.com/shorts/zNO0kxTClYo': plain,
            'https://www.youtube.com/embed/zNO0kxTClYo': plain,
            'https://m.youtube.com/watch?list=x&v=zNO0kxTClYo&t=1m30s': f'{plain}&start=90',
            CLIP: CLIP,
            f'{plain}&start=50&end=40': f'{plain}&start=50',
        }.items():
            with self.subTest(raw=raw):
                self.assertEqual(media_links.youtube_url(raw), expected)

    def test_foreign_and_broken_links_are_rejected(self):
        for raw in ('', None, 'https://evil.com/watch?v=zNO0kxTClYo', 'https://youtube.com.evil.com/watch?v=zNO0kxTClYo',
                    'https://youtu.be/short', 'https://www.youtube.com/watch?v=zNO0kxTClY"', 'http://[bad'):
            with self.subTest(raw=raw):
                self.assertEqual(media_links.youtube_url(raw), '')

    def test_only_canonical_link_can_be_saved(self):
        for value in (CLIP, f'{CLIP}&audio=1'):
            self.assertTrue(media_links.is_youtube(value))
        for value in ('', None, f'{CLIP}&x=1', 'https://youtu.be/zNO0kxTClYo', f'{CLIP}\n',
                      'https://www.youtube.com/watch?v=zNO0kxTClYo&start=9&end=5'):
            self.assertFalse(media_links.is_youtube(value), value)


class YoutubeQuestionTests(RoomTestCase):
    def save(self, **question):
        data = {'points': 100, 'kind': 'video', 'text': '', 'answer': 'Так', 'media': CLIP, 'mediaUrl': CLIP, **question}
        body = {'title': 'Кліпи', 'rounds': [{'name': 'Р', 'themes': [{'name': 'Т', 'questions': [data]}]}],
                'final': {**data, 'theme': 'Фінал'}}
        self.assertEqual(self.host.put(f'/api/quizzes/{self.quiz.pk}', body, content_type='application/json').status_code, 200)
        return self.host.get(f'/api/quizzes/{self.quiz.pk}').json()

    def test_link_is_saved_and_reaches_room(self):
        saved = self.save(answerMedia=f'{CLIP}&audio=1')
        for question in (saved['rounds'][0]['themes'][0]['questions'][0], saved['final']):
            self.assertEqual((question['media'], question['mediaUrl']), (CLIP, CLIP))
            self.assertEqual(question['answerMediaUrl'], f'{CLIP}&audio=1')
        snapshot = rooms.quiz_snapshot(self.quiz)[0]['themes'][0]['questions'][0]
        self.assertEqual((snapshot['media'], snapshot['answer_media']), (CLIP, f'{CLIP}&audio=1'))
        self.assertEqual(rooms.final_snapshot(self.quiz)['media'], CLIP)
        self.assertEqual(game._media_kind(snapshot['answer_media']), 'youtube')

    def test_audio_question_takes_link_and_image_does_not(self):
        first = lambda saved: saved['rounds'][0]['themes'][0]['questions'][0]['media']
        self.assertEqual(first(self.save(kind='audio')), CLIP)
        self.assertEqual(first(self.save(kind='image')), '')
        self.assertEqual(first(self.save(media='https://evil.com/x.mp4')), '')

    def test_import_endpoint_normalizes_link(self):
        response = post_json(self.host, '/api/media/import', {'url': 'https://youtu.be/zNO0kxTClYo?t=5', 'kind': 'video'})
        self.assertEqual(response.json()['media'], 'https://www.youtube.com/watch?v=zNO0kxTClYo&start=5')
        self.assertEqual(post_json(self.host, '/api/media/import', {'url': 'https://x.com/', 'kind': 'video'}).status_code, 400)
        self.assertEqual(post_json(Client(), '/api/media/import', {'url': CLIP, 'kind': 'video'}).status_code, 401)


class MediaFetchTests(TestCase):
    def test_internal_addresses_are_closed(self):
        for url in ('http://127.0.0.1/', 'http://10.0.0.5/x.png', 'http://192.168.1.1/', 'http://169.254.169.254/',
                    'http://0.0.0.0/', 'http://100.64.0.1/', 'file:///etc/passwd', 'http://127.0.0.1:5432/', '', 'http://[x'):
            with self.subTest(url=url), self.assertRaises(GameError):
                media_links.fetch(url, 1)

    def test_redirect_to_internal_address_is_closed(self):
        reply = SimpleNamespace(status=302, headers={'Location': 'http://127.0.0.1/secret'})
        with patch.object(media_links, '_public_address', side_effect=['8.8.8.8', GameError('не можна')]) as check, \
                patch('urllib3.HTTPConnectionPool.request', return_value=reply), self.assertRaisesMessage(GameError, 'не можна'):
            media_links.fetch('http://example.com/a.png', 1)
        self.assertEqual(check.call_args.args, ('127.0.0.1', 80))

    def test_big_file_is_stopped(self):
        reply = SimpleNamespace(stream=lambda *args, **kwargs: iter([b'0' * 700_000] * 5))
        with self.assertRaisesMessage(GameError, 'більший за 1 МБ'):
            media_links._store(reply, 1, time.monotonic() + 60)


class BuzzingaTests(RoomTestCase):
    MEDIA = 'http://testserver/media/'

    def parse(self, *lines):
        return buzzinga.parse('\r\n'.join((BUZZINGA_HEADER, *lines)).encode(), self.MEDIA)

    def fill(self, *rounds, final=None):
        """Раунд — список тем, тема — (назва, [питання])."""
        editor.save_quiz(self.quiz, {'title': 'Пак', 'final': final, 'rounds': [
            {'name': f'Р{number}', 'themes': [{'name': name, 'questions': questions} for name, questions in themes]}
            for number, themes in enumerate(rounds, start=1)]})
        self.quiz.refresh_from_db()

    def export(self):
        table, notes = buzzinga.export(self.quiz, lambda url: f'http://testserver{url}')
        return table, list(csv.DictReader(io.StringIO(table))), notes

    def question(self, points, **data):
        return {'points': points, 'kind': 'text', 'text': f'Питання {points}', 'answer': 'Так', **data}

    def test_export_has_buzzinga_shape(self):
        self.fill([('Музика', [self.question(100), self.question(200, gift=True)])], final=self.question(0, theme='Кіно'))
        table, rows, notes = self.export()
        self.assertTrue(table.startswith(BUZZINGA_HEADER + '\r\n'))
        # 2 раунди × 6 категорій × (5 питань і порожній рядок) + фінал
        self.assertEqual(len(rows), 2 * 6 * 6 + 1)
        self.assertEqual(table.split('\r\n')[1], '1,1,Музика,,1,100,Питання 100,Так,FALSE,TEXT,,,TEXT,,,none,FALSE,FALSE')
        self.assertEqual(rows[1]['isDailyDouble'], 'TRUE')
        self.assertEqual(table.split('\r\n')[6], ',' * 17)
        self.assertEqual(table.split('\r\n')[-2], 'final,,Кіно,,,,Питання 0,Так,FALSE,TEXT,,,TEXT,,,,FALSE,FALSE')
        self.assertEqual(notes, [])

    def test_round_trip_keeps_everything(self):
        image = f'questions/{"a" * 32}.png'
        questions = [
            self.question(100, text='Кома, "лапки"\nй новий рядок'),
            self.question(200, kind='video', text='Що це?', media=CLIP, answerMedia=f'{CLIP}&audio=1'),
            self.question(300, kind='audio', text='', media=CLIP, answer='', answerMedia=image),
            self.question(500, kind='image', text='Хто?', media=image, gift=True),
        ]
        self.fill([('Перша', questions)], [('Друга', [self.question(700)])], final=self.question(0, theme='Фінал'))
        before = editor.quiz_to_json(self.quiz)
        with patch.object(default_storage, 'exists', return_value=True):
            parsed = buzzinga.parse(self.export()[0].encode(), self.MEDIA)
        editor.save_quiz(self.quiz, {'title': 'Пак', **parsed})
        after = editor.quiz_to_json(self.quiz)
        self.assertEqual(before['final'], after['final'])
        for old, new in zip(before['rounds'], after['rounds'], strict=True):
            self.assertEqual(old['themes'], new['themes'])

    def test_equal_points_share_row(self):
        self.fill([('А', [self.question(100), self.question(300)]), ('Б', [self.question(200), self.question(300)])])
        rows = {(row['cat'], row['row']): row['customValue'] for row in self.export()[1]}
        self.assertEqual((rows['А', '1'], rows['А', '2'], rows['А', '3']), ('100', '', '300'))
        self.assertEqual((rows['Б', '1'], rows['Б', '2'], rows['Б', '3']), ('', '200', '300'))
        self.assertEqual(self.export()[2], [])

    def test_big_quiz_is_split_and_too_big_is_refused(self):
        self.fill([('Довга', [self.question(points * 100) for points in range(1, 8)])])
        _, rows, notes = self.export()
        self.assertEqual({row['col'] for row in rows if row['clueText'].startswith('Питання')}, {'1', '2'})
        self.assertIn('поділено на кілька категорій', notes[0])
        self.fill([(f'Т{number}', [self.question(100)]) for number in range(19)])
        with self.assertRaisesMessage(GameError, 'щонайбільше 3 раунди'):
            self.export()

    def test_export_warns_about_what_buzzinga_cannot_play(self):
        self.fill([('А', [self.question(-100, answer=''),
                          self.question(100, kind='video', media=f'questions/{"b" * 32}.mp4'),
                          self.question(200, kind='audio', media=f'questions/{"b" * 32}.ogg')])])
        _, rows, notes = self.export()
        text = ' '.join(notes)
        for part in ('від 1 до 9999', 'відеофайлів: 1', 'не у форматі MP3: 1', 'без відповіді: 1'):
            self.assertIn(part, text)
        self.assertEqual(rows[1]['clueText'], f'{self.MEDIA}questions/{"b" * 32}.mp4')

    def test_import_points_and_defaults(self):
        parsed = self.parse('1,1,А,,1,,Перше,Так,FALSE,TEXT,,,TEXT,,,none,FALSE,FALSE',
                            '1,1,А,,2,,Друге,Так,yes,,,,,,,,,', '1,2,Б,,2,450,Третє,Так,,,,,,,,,,',
                            'double,1,В,Опис,1200,,Четверте,Так,,,,,,,,,,', ',,,,,,,,,,,,,,,,,')
        first, second = parsed['rounds']
        self.assertEqual([[q['points'] for q in theme['questions']] for theme in first['themes']], [[200, 450], [450]])
        self.assertTrue(first['themes'][0]['questions'][1]['gift'])
        self.assertEqual(second['themes'][0]['questions'][0]['points'], 1200)
        self.assertIsNone(parsed['final'])
        self.assertIn('Описи категорій', parsed['notes'][0])

    def test_import_media(self):
        key = 'c' * 64
        parsed = self.parse(f'1,1,А,,1,,{CLIP},{key},FALSE,VIDEO,Вгорі,Внизу,IMAGE,Сова,,none,TRUE,FALSE',
                            f'final,,Ф,,,,https://site.example/a.mp3,{CLIP},FALSE,audio,,,VIDEO,,,,FALSE,TRUE')
        question = parsed['rounds'][0]['themes'][0]['questions'][0]
        self.assertEqual((question['kind'], question['media'], question['text']), ('audio', CLIP, 'Вгорі\nВнизу'))
        self.assertEqual((question['answer'], question['answerMedia'], question['answerMediaKind']), ('Сова', '', 'image'))
        self.assertEqual(question['answerMediaSource'], buzzinga.STORAGE + key)
        self.assertEqual(parsed['final']['mediaSource'], 'https://site.example/a.mp3')
        self.assertEqual(parsed['final']['answerMedia'], f'{CLIP}&audio=1')

    def test_old_short_headers_and_semicolons(self):
        table = 'Round;Cat;Val;Q;A;DD;Type\n1;А;200;Перше;Так;DD;\n1;Б;400;Друге;Так;;TEXT\n1;;400;Третє;Так;;'
        themes = buzzinga.parse(table.encode('cp1251'), self.MEDIA)['rounds'][0]['themes']
        self.assertEqual([theme['name'] for theme in themes], ['А', 'Б'])
        self.assertTrue(themes[0]['questions'][0]['gift'])
        self.assertEqual(themes[1]['questions'][0]['text'], 'Третє')

    def test_bad_tables_are_explained(self):
        with self.assertRaisesMessage(GameError, 'не таблиця Buzzinga'):
            buzzinga.parse(b'\x89PNG\r\n\x1a\n\x00\x00', self.MEDIA)
        with self.assertRaisesMessage(GameError, 'невідомий тип'):
            self.parse('1,1,А,,1,,П,Так,,MOVIE,,,,,,,,')
        with self.assertRaisesMessage(GameError, 'цілим числом'):
            self.parse('1,1,А,,1,12.5,П,Так,,,,,,,,,,')
        with self.assertRaisesMessage(GameError, 'жодного питання'):
            self.parse()

    def test_endpoint_belongs_to_author(self):
        url = f'/api/quizzes/{self.quiz.pk}/buzzinga'
        self.fill([('А', [self.question(100)])])
        table = self.host.get(url).json()['csv']
        response = self.host.post(url, {'file': SimpleUploadedFile('pack.csv', table.encode())})
        self.assertEqual(response.json()['rounds'][0]['themes'][0]['name'], 'А')
        self.assertEqual(self.host.post(url).status_code, 400)
        stranger = Client()
        self.assertEqual(stranger.get(url).status_code, 401)
        stranger.force_login(User.objects.create_user('stranger', password='pass-12345'))
        self.assertEqual(stranger.get(url).status_code, 404)


class YoutubeScriptTests(TestCase):
    # Плеєр живе лише в браузері: тести стежать, щоб ключові правила не загубилися під час правок
    def setUp(self):
        scripts = settings.BASE_DIR / 'static/quiz/js'
        self.player = (scripts / 'youtube.js').read_text(encoding='utf-8')
        self.game = (scripts / 'game.js').read_text(encoding='utf-8')
        self.editor = (scripts / 'editor.js').read_text(encoding='utf-8')

    def test_player_sends_referrer(self):
        # Без адреси сайту YouTube показує помилку 153 замість відео
        self.assertIn("referrerpolicy: 'strict-origin-when-cross-origin'", self.player)

    def test_player_lives_outside_redrawn_question(self):
        self.assertIn("h('div', { class: 'stage' }, this.stageMount, this.youtubeLayer)", self.game)
        self.assertIn("new YoutubeMedia(cur.media, this.youtubeLayer, { audio: isAudio })", self.game)

    def test_cover_with_title_is_hidden_until_clip_starts(self):
        self.assertIn('this.shown = controls;', self.player)
        self.assertIn('const visible = this.shown && ', self.player)

    def test_editor_has_clip_fields_and_exchange(self):
        for text in ("field('Початок', 'start')", "field('Кінець', 'end')", 'Лише звук, без відео',
                     'Завантажити пак Buzzinga', 'Скачати для Buzzinga'):
            self.assertIn(text, self.editor)
