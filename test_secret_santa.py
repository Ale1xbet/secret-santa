import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import secret_santa as santa
from telegram_api import Telegram


class Chat:
    def __init__(self):
        self.messages = []

    def send(self, person, text, *, keyboard=None):
        self.messages.append((person, text, keyboard))


class KeyboardFlowTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        santa.initialize(self.db)
        self.bot = Chat()
        self.update_id = 0

    def send(self, person, text, chat_type="private"):
        self.update_id += 1
        santa.handle(self.db, self.bot, {
            "update_id": self.update_id,
            "message": {"chat": {"type": chat_type}, "text": text,
                        "from": {"id": person, "first_name": f"Telegram {person}"}},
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
        self.assertIn((giver, santa.gift(self.db, code, giver), None), self.bot.messages)
        result = santa.gift(self.db, code, giver)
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
        self.assertEqual(santa.member_details(self.db, code, 1), ("", ""))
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
                    self.assertEqual(santa.member_details(restarted, code, 2), ("", ""))
                finally:
                    self.db = original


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
            self.assertIn("Пожелание — Книга", santa.gift(db, code, giver))
            self.assertEqual(santa.member_details(db, code, 2), ("Книга", ""))

    def test_reply_keyboard_sent_as_button_rows(self):
        telegram = Telegram("123:test")
        with patch.object(telegram, "call") as call:
            telegram.send(1, "Меню", keyboard=santa.MAIN_KEYS)
        self.assertEqual(call.call_args.kwargs["reply_markup"],
                         {"keyboard": santa.MAIN_KEYS, "resize_keyboard": True})


if __name__ == "__main__":
    unittest.main()
