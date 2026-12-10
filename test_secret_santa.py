import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import secret_santa as santa
from telegram_api import Telegram, TelegramError


class Chat:
    def __init__(self):
        self.messages = []
        self.photos = []

    def send(self, person, text, *, keyboard=None):
        self.messages.append((person, text, keyboard))

    def send_photo(self, person, file_id, caption, *, keyboard=None):
        self.photos.append((person, file_id, caption))
        if keyboard is not None:
            self.messages.append((person, caption, keyboard))


class KeyboardFlowTests(unittest.TestCase):
    def setUp(self):
        admin = patch.object(santa, "ADMIN_ID", 1)
        admin.start()
        self.addCleanup(admin.stop)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        santa.initialize(self.db)
        self.bot = Chat()
        self.update_id = 0

    def send(self, person, text=None, chat_type="private", **media):
        self.update_id += 1
        message = {"chat": {"type": chat_type}, **media,
                   "from": {"id": person, "first_name": f"Telegram {person}"}}
        if text is not None:
            message["text"] = text
        santa.handle(self.db, self.bot, {
            "update_id": self.update_id, "message": message,
        }, "test_santa_bot")

    def create_game(self):
        for text in ("/start", "Саша", santa.CREATE, "Новый год", "1 500", "28.12.2099"):
            self.send(1, text)
        return self.db.execute("SELECT code FROM games").fetchone()[0]

    def test_create_join_wishes_and_draw(self):
        code = self.create_game()
        self.assertEqual(len(code), 32)
        self.assertIn(f"https://t.me/test_santa_bot?start={code}", self.bot.messages[-2][1])
        self.send(1, santa.MANAGE)
        self.assertIn([santa.INVITE, santa.DRAW], self.bot.messages[-1][2])
        self.send(1, santa.DRAW)
        self.send(1, santa.CONFIRM)
        self.assertIn("минимум три", self.bot.messages[-1][1])

        self.send(2, f"/start {code}")
        self.assertIsNone(self.db.execute("SELECT 1 FROM members WHERE id = 2").fetchone())
        self.send(2, "Маша")
        self.assertEqual(self.bot.messages[-1][2], [[santa.EDIT]])
        self.send(2, santa.EDIT)
        self.send(2, santa.WISH)
        self.send(2, "Книга")
        self.send(2, santa.EXCLUSIONS)
        self.send(2, "Без орехов")
        for text in (f"/start {code}", "Использовать имя из Telegram"):
            self.send(3, text)

        self.send(2, santa.DRAW)
        self.assertEqual(self.db.execute("SELECT drawn FROM games").fetchone(), (0,))
        self.send(1, santa.DRAW)
        self.send(1, santa.CONFIRM)
        assignments = self.db.execute("SELECT giver, recipient FROM assignments").fetchall()
        self.assertEqual(len(assignments), 3)
        giver = next(giver for giver, recipient in assignments if recipient == 2)
        result, photo = santa.gift(self.db, code, giver)
        self.assertFalse(photo)
        self.assertIn((giver, result, santa.game_keys(self.db, code, giver)), self.bot.messages)
        for participant in (2, 3):
            messages = [entry for entry in self.bot.messages if entry[0] == participant]
            self.assertEqual(messages[-1][2], [[santa.GIFTED]])
        for text in ("Маша", "Книга", "Без орехов", "1500"):
            self.assertIn(text, result)
        self.send(giver, f"/start {code}")
        self.assertEqual(self.bot.messages[-1][1], result)

    def test_change_name_clear_exclusion_and_ignore_groups(self):
        code = self.create_game()
        self.assertEqual(self.bot.messages[-1][2], [[santa.EDIT], [santa.MANAGE], [santa.MENU]])
        self.send(1, santa.EDIT)
        self.assertIn("Имя — Саша", self.bot.messages[-1][1])
        self.assertNotIn("Бюджет", self.bot.messages[-1][1])
        self.assertNotIn("Участников", self.bot.messages[-1][1])
        self.send(1, santa.EXCLUSIONS)
        self.send(1, "Носки")
        self.send(1, santa.EXCLUSIONS)
        self.send(1, santa.CLEAR)
        for text in (santa.NAME, "Александр"):
            self.send(1, text)
        self.assertEqual(santa.member_details(self.db, code, 1), ("", "", ""))
        self.assertEqual(self.db.execute("SELECT name FROM members").fetchone(), ("Александр",))
        self.send(1, santa.DONE)
        self.send(1, santa.MANAGE)
        self.assertIn("Участников — 1", self.bot.messages[-1][1])
        self.assertNotIn("Александр", self.bot.messages[-1][1])
        self.send(1, santa.BACK)
        self.assertIn([santa.EDIT], self.bot.messages[-1][2])
        self.send(3, f"/start {code}", chat_type="group")
        self.assertIsNone(santa.profile_name(self.db, 3))

    def test_invite_survives_restart(self):
        code = self.create_game()
        self.send(2, f"/start {code}")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "santa.sqlite3"
            with closing(sqlite3.connect(path)) as saved:
                self.db.backup(saved)
            with closing(sqlite3.connect(path)) as restarted:
                santa.initialize(restarted)
                original = self.db
                self.db = restarted
                try:
                    self.send(2, "Маша")
                    self.assertEqual(santa.member_details(restarted, code, 2), ("", "", ""))
                finally:
                    self.db = original

    def test_saving_exclusions_replies_without_resending_wish_photo(self):
        code = self.create_game()
        santa.wish(self.db, code, 1, "Книга", photo="photo")
        self.send(1, santa.EDIT)
        for value, expected in (("Носки", "Носки"), (santa.CLEAR, "")):
            with self.subTest(value=value):
                self.send(1, santa.EXCLUSIONS)
                self.bot.messages.clear()
                with patch.object(self.bot, "send_photo", side_effect=TelegramError("offline")) as send_photo:
                    self.send(1, value)
                send_photo.assert_not_called()
                self.assertEqual(len(self.bot.messages), 1)
                _, reply, keyboard = self.bot.messages[0]
                self.assertIn(f"Что не дарить — {expected or '—'}", reply)
                self.assertIn("Сохранил.", reply)
                self.assertEqual(keyboard, [[santa.NAME, santa.WISH], [santa.EXCLUSIONS, santa.DONE]])
                self.assertEqual(santa.member_details(self.db, code, 1), ("Книга", expected, "photo"))

    def test_photo_wish_is_editable_and_only_sent_to_the_giver(self):
        code = self.create_game()
        for person, name in [(2, "Маша"), (3, "Паша")]:
            self.send(person, f"/start {code}")
            self.send(person, name)
        sizes = [{"width": 20, "height": 20, "file_id": "thumbnail"},
                 {"width": 200, "height": 200, "file_id": "photo"}]
        self.send(2, photo=sizes)
        self.assertEqual(santa.member_details(self.db, code, 2), ("", "", ""))
        self.send(2, santa.EDIT)
        self.send(2, santa.WISH)
        self.send(2, "Книга")
        self.send(2, santa.WISH)
        self.send(2, photo=sizes)
        self.assertEqual(santa.member_details(self.db, code, 2), ("Книга", "", "photo"))
        self.send(2, santa.WISH)
        self.send(2, santa.REMOVE_PHOTO)
        self.assertEqual(santa.member_details(self.db, code, 2), ("Книга", "", ""))
        self.send(2, santa.WISH)
        self.send(2, photo=sizes, caption="Хочу что-нибудь в таком стиле")
        self.assertTrue(self.bot.photos)
        self.assertEqual({entry[0] for entry in self.bot.photos}, {2})
        self.bot.photos.clear()
        self.send(2, santa.WISH)  # Keep a photo editor open over the draw.
        self.send(1, santa.MANAGE)
        self.send(1, santa.DRAW)
        with patch.object(self.bot, "send_photo", side_effect=TelegramError("offline")):
            self.send(1, santa.CONFIRM)
        giver, delivered = self.db.execute(
            "SELECT giver, delivered FROM assignments WHERE recipient = 2").fetchone()
        self.assertEqual(delivered, 0)
        self.send(1, santa.RESEND)
        self.assertEqual(len(self.bot.photos), 1)
        self.assertEqual(self.bot.photos[0][:2], (giver, "photo"))
        self.assertIn("Хочу что-нибудь в таком стиле", self.bot.photos[0][2])
        self.send(giver, f"/start {code}")
        self.assertEqual(self.bot.photos[0], self.bot.photos[1])
        self.send(2, photo=sizes, caption="Подмена после жеребьёвки")
        self.assertEqual(santa.member_details(self.db, code, 2),
                         ("Хочу что-нибудь в таком стиле", "", "photo"))

    def test_long_gift_details_are_sent_separately_from_photo(self):
        code = self.create_game()
        for person, name in [(2, "Маша"), (3, "Паша")]:
            self.send(person, f"/start {code}")
            self.send(person, name)
        santa.wish(self.db, code, 2, "🎁" * 500, photo="photo")
        santa.draw(self.db, code, 1)
        giver = self.db.execute("SELECT giver FROM assignments WHERE recipient = 2").fetchone()[0]
        santa.send_gift(self.db, self.bot, code, giver)
        self.assertIn("🎁" * 500, self.bot.messages[-1][1])
        self.assertEqual(self.bot.photos, [(giver, "photo", "Фото из анкеты")])

    def test_deadline_is_visible_and_organizer_sees_remaining_count(self):
        code = self.create_game()
        self.send(1, santa.MANAGE)
        self.assertIn("Подарить до 28.12.2099", self.bot.messages[-1][1])
        for person, name in [(2, "Маша"), (3, "Паша")]:
            self.send(person, f"/start {code}")
            self.send(person, name)
        self.send(2, santa.GIFTED)
        self.send(1, santa.DRAW)
        self.send(1, santa.CONFIRM)
        self.assertIn("Осталось — 3", self.bot.messages[-1][1])
        self.send(2, santa.GIFTED)
        self.send(2, santa.GIFTED)
        self.assertIn("Отметил, что ты подарил", self.bot.messages[-1][1])
        self.assertEqual(self.bot.messages[-1][2], [])
        self.assertNotIn("Осталось", self.bot.messages[-1][1])
        self.send(1, santa.BACK)
        self.send(1, santa.GIFTED)
        self.assertNotIn("Осталось", self.bot.messages[-1][1])
        self.send(1, santa.MANAGE)
        self.send(1, santa.PROGRESS)
        self.assertIn("Подарили — 2 из 3. Осталось — 1", self.bot.messages[-1][1])

    def test_reminders_fire_only_on_schedule_and_skip_gifted_players(self):
        code = santa.new_game(self.db, 1, "Саша", "Новый год", 1500, deadline="2099-12-28")
        for person in (2, 3):
            santa.join(self.db, code, person, f"Участник {person}")
        day = datetime(2099, 12, 28, 7, tzinfo=timezone.utc)
        santa.send_due_reminders(self.db, self.bot, day - timedelta(days=7))
        self.assertFalse(self.bot.messages)
        santa.draw(self.db, code, 1)
        santa.mark_gifted(self.db, code, 3)
        for days_left in range(8, -2, -1):
            check_time = day - timedelta(days=days_left)
            before = len(self.bot.messages)
            santa.send_due_reminders(self.db, self.bot, check_time - timedelta(minutes=1))
            self.assertEqual(len(self.bot.messages), before)
            santa.send_due_reminders(self.db, self.bot, check_time)
            expected = 0 if days_left not in santa.REMINDER_DAYS else (2 if days_left == 7 else 1)
            self.assertEqual(len(self.bot.messages) - before, expected)
            santa.send_due_reminders(self.db, self.bot, check_time)
            self.assertEqual(len(self.bot.messages) - before, expected)
            if days_left == 7:
                santa.mark_gifted(self.db, code, 2)
        self.assertCountEqual([person for person, _, _ in self.bot.messages], [1, 2, 1, 1, 1, 1, 1])
        self.assertIn("последний день", self.bot.messages[-1][1])

    def test_only_organizer_can_set_deadline_for_an_existing_game(self):
        code = santa.new_game(self.db, 1, "Саша", "Старая игра", 1500)
        santa.join(self.db, code, 2, "Маша")
        with self.assertRaises(santa.GameError):
            santa.set_deadline(self.db, code, 2, "2099-12-28")
        self.send(1, f"/start {code}")
        self.send(1, santa.MANAGE)
        self.send(1, santa.DEADLINE)
        self.send(1, "31.11.2099")
        self.assertIsNone(santa.game(self.db, code)[4])
        self.send(1, "28.12.2099")
        self.assertEqual(santa.game(self.db, code)[4], "2099-12-28")
        with self.assertRaises(santa.GameError):
            santa.set_deadline(self.db, code, 1, "2099-12-29")

    def test_strangers_cannot_join_or_open_admin_menu_without_an_invite(self):
        code = self.create_game()
        for text in ("/start", "/help", "/new Подмена | 1500", f"/join {code}",
                     santa.CREATE, santa.MENU, code):
            self.send(90, text)
            self.assertEqual(self.bot.messages[-1][2], [])
        self.assertIsNone(santa.profile_name(self.db, 90))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM members").fetchone(), (1,))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM games").fetchone(), (1,))
        self.send(90, f"/start {code}")
        self.send(90, "Гость")
        self.send(90, santa.CREATE)
        self.send(90, santa.MANAGE)
        self.send(90, santa.DRAW)
        self.assertEqual(self.bot.messages[-1][2], [[santa.EDIT]])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM games").fetchone(), (1,))
        self.assertEqual(self.db.execute("SELECT drawn FROM games").fetchone(), (0,))


class CompatibilityTests(unittest.TestCase):
    def test_old_database_keeps_assignments_and_wishes(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(santa.SCHEMA)
            code = "1234ABCD"
            with db:
                db.execute("""INSERT INTO games (code, title, owner, budget, drawn)
                    VALUES (?, 'Новый год', 1, 1500, 1)""", (code,))
                db.executemany("INSERT INTO members (code, id, name, wish) VALUES (?, ?, ?, ?)",
                               [(code, 1, "Саша", ""), (code, 2, "Маша", "Книга"),
                                (code, 3, "Паша", "")])
                db.executemany("INSERT INTO assignments (code, giver, recipient) VALUES (?, ?, ?)",
                               [(code, 1, 2), (code, 2, 3), (code, 3, 1)])
            santa.initialize(db)
            santa.initialize(db)
            self.assertIn("Пожелание — Книга", santa.gift(db, code, 1)[0])
            self.assertEqual(santa.member_details(db, code, 2), ("Книга", "", ""))
            self.assertIsNone(santa.game(db, code)[4])
            santa.mark_gifted(db, code, 1)
            self.assertEqual(db.execute("SELECT SUM(gifted) FROM assignments").fetchone()[0], 1)

    def test_reply_keyboard_sent_as_button_rows(self):
        telegram = Telegram("123:test")
        with patch.object(telegram, "call") as call:
            telegram.send(1, "Меню", keyboard=santa.MAIN_KEYS)
        self.assertEqual(call.call_args.kwargs["reply_markup"],
                         {"keyboard": santa.MAIN_KEYS, "resize_keyboard": True})

    def test_photo_resends_by_file_id(self):
        telegram = Telegram("123:test")
        with patch.object(telegram, "call") as call:
            telegram.send_photo(1, "telegram-photo-id", "Маша, бюджет 1500 ₽")
        call.assert_called_once_with("sendPhoto", chat_id=1, photo="telegram-photo-id",
                                     caption="Маша, бюджет 1500 ₽")


if __name__ == "__main__":
    unittest.main()
