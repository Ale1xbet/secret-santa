import sqlite3
import tempfile
import unittest
from contextlib import closing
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

    def send_photo(self, person, file_id, caption):
        self.photos.append((person, file_id, caption))


class KeyboardFlowTests(unittest.TestCase):
    def setUp(self):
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
        for text in ("/start", "Саша", santa.CREATE, "Новый год", "1 500"):
            self.send(1, text)
        return self.db.execute("SELECT code FROM games").fetchone()[0]

    def test_create_join_wishes_and_draw(self):
        code = self.create_game()
        self.assertIn(f"https://t.me/test_santa_bot?start={code}", self.bot.messages[-1][1])
        self.assertIn([santa.INVITE, santa.DRAW], self.bot.messages[-1][2])
        self.send(1, santa.DRAW)
        self.send(1, santa.CONFIRM)
        self.assertIn("минимум три", self.bot.messages[-1][1])

        self.send(2, f"/start {code}")
        self.assertIsNone(self.db.execute("SELECT 1 FROM members WHERE id = 2").fetchone())
        self.send(2, "Маша")
        self.send(2, santa.WISH)
        self.send(2, "Книга")
        self.send(2, santa.EXCLUSIONS)
        self.send(2, "Без орехов")
        for text in ("/start", "Использовать имя из Telegram", santa.JOIN, code):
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
        self.assertIn((giver, result, None), self.bot.messages)
        for text in ("Маша", "Книга", "Без орехов", "1500"):
            self.assertIn(text, result)
        self.send(giver, santa.GAMES)
        self.send(giver, f"Новый год · {code}")
        self.send(giver, santa.GIFT)
        self.assertEqual(self.bot.messages[-1][1], result)

    def test_change_name_clear_exclusion_and_ignore_groups(self):
        code = self.create_game()
        self.send(1, santa.EXCLUSIONS)
        self.send(1, "Носки")
        self.send(1, santa.EXCLUSIONS)
        self.send(1, santa.CLEAR)
        for text in (santa.MENU, santa.NAME, "Александр"):
            self.send(1, text)
        self.assertEqual(santa.member_details(self.db, code, 1), ("", "", ""))
        self.assertEqual(self.db.execute("SELECT name FROM members").fetchone(), ("Александр",))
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

    def test_photo_wish_is_editable_and_only_sent_to_the_giver(self):
        code = self.create_game()
        for person, name in [(2, "Маша"), (3, "Паша")]:
            self.send(person, f"/start {code}")
            self.send(person, name)
        sizes = [{"width": 20, "height": 20, "file_id": "thumbnail"},
                 {"width": 200, "height": 200, "file_id": "photo"}]
        self.send(2, photo=sizes)
        self.assertEqual(santa.member_details(self.db, code, 2), ("", "", ""))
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
        self.assertFalse(self.bot.photos)
        self.send(2, santa.WISH)  # Keep a photo editor open over the draw.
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
        self.send(giver, santa.GIFT)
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
        self.assertEqual(self.bot.photos, [(giver, "photo", "Фото из пожелания")])


class CompatibilityTests(unittest.TestCase):
    def test_old_database_keeps_assignments_and_wishes(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(santa.SCHEMA)
            code = santa.new_game(db, 1, "Саша", "Новый год", 1500)
            santa.join(db, code, 2, "Маша")
            santa.join(db, code, 3, "Паша")
            with db:
                db.execute("UPDATE members SET wish = 'Книга' WHERE id = 2")
            santa.draw(db, code, 1)
            santa.initialize(db)
            santa.initialize(db)
            giver = db.execute("SELECT giver FROM assignments WHERE recipient = 2").fetchone()[0]
            self.assertIn("Пожелание — Книга", santa.gift(db, code, giver)[0])
            self.assertEqual(santa.member_details(db, code, 2), ("Книга", "", ""))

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
