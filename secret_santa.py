"""Run a private-chat Secret Santa bot with durable assignments."""

import argparse
from contextlib import contextmanager, closing
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time

from telegram_api import Telegram, TelegramError


SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    code TEXT PRIMARY KEY, title TEXT NOT NULL, owner INTEGER NOT NULL,
    budget INTEGER NOT NULL, drawn INTEGER NOT NULL DEFAULT 0,
    request_id INTEGER UNIQUE
);
CREATE TABLE IF NOT EXISTS members (
    code TEXT NOT NULL REFERENCES games(code), id INTEGER NOT NULL,
    name TEXT NOT NULL, wish TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (code, id)
);
CREATE TABLE IF NOT EXISTS assignments (
    code TEXT NOT NULL, giver INTEGER NOT NULL, recipient INTEGER NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0, CHECK (giver <> recipient),
    PRIMARY KEY (code, giver), UNIQUE (code, recipient),
    FOREIGN KEY (code, giver) REFERENCES members(code, id),
    FOREIGN KEY (code, recipient) REFERENCES members(code, id)
);
"""
HELP = """Тайный Санта
/new Название | бюджет — создать игру и вступить
/join КОД — вступить по коду
/wish КОД текст — сохранить пожелание
/status КОД — посмотреть число участников
/draw КОД — провести жеребьёвку, только для организатора
/gift КОД — открыть своё назначение в личке
/resend КОД — повторить недоставленные сообщения, только для организатора"""
LOG = logging.getLogger("secret_santa")


class GameError(Exception):
    pass


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def initialize(db):
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)


def game(db, code):
    row = db.execute("SELECT title, owner, budget, drawn FROM games WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise GameError("Игра с таким кодом не найдена.")
    return row


def add_member(db, code, person, name):
    db.execute("INSERT OR IGNORE INTO members (code, id, name) VALUES (?, ?, ?)",
               (code, person, name))


def new_game(db, owner, name, title, budget, request_id=None):
    with transaction(db):
        existing = db.execute("SELECT code FROM games WHERE request_id = ?", (request_id,)).fetchone()
        if existing:
            return existing[0]
        code = secrets.token_hex(4).upper()
        while db.execute("SELECT 1 FROM games WHERE code = ?", (code,)).fetchone():
            code = secrets.token_hex(4).upper()
        db.execute("INSERT INTO games (code, title, owner, budget, request_id) VALUES (?, ?, ?, ?, ?)",
                   (code, title, owner, budget, request_id))
        add_member(db, code, owner, name)
    return code


def join(db, code, person, name):
    with transaction(db):
        _, _, _, drawn = game(db, code)
        if drawn:
            raise GameError("Жеребьёвка уже состоялась.")
        add_member(db, code, person, name)


def wish(db, code, person, text):
    with transaction(db):
        _, _, _, drawn = game(db, code)
        if drawn:
            raise GameError("Пожелания закрыты после жеребьёвки.")
        changed = db.execute("UPDATE members SET wish = ? WHERE code = ? AND id = ?",
                             (text, code, person)).rowcount
        if not changed:
            raise GameError("Сначала вступи в игру через /join.")


def draw(db, code, person):
    with transaction(db):
        _, owner, _, drawn = game(db, code)
        if person != owner:
            raise GameError("Команда доступна организатору.")
        if drawn:
            return
        members = [r[0] for r in db.execute("SELECT id FROM members WHERE code = ?", (code,))]
        if len(members) < 3:
            raise GameError("Нужно минимум три участника.")
        secrets.SystemRandom().shuffle(members)
        db.executemany("INSERT INTO assignments (code, giver, recipient) VALUES (?, ?, ?)",
                       ((code, giver, recipient) for giver, recipient
                        in zip(members, members[1:] + members[:1])))
        db.execute("UPDATE games SET drawn = 1 WHERE code = ?", (code,))


def gift(db, code, giver):
    row = db.execute("""SELECT g.title, g.budget, m.name, m.wish
        FROM assignments a
        JOIN members m ON m.code = a.code AND m.id = a.recipient
        JOIN games g ON g.code = a.code
        WHERE a.code = ? AND a.giver = ?""", (code, giver)).fetchone()
    if row is None:
        raise GameError("Для тебя пока нет назначения в этой игре.")
    title, budget, name, wishlist = row
    message = f"Тайный Санта · {title}\nТвой получатель — {name}\nБюджет — {budget} ₽"
    if wishlist:
        message += f"\nПожелание — {wishlist}"
    return message


def deliver_pending(db, code, send):
    waiting = db.execute("SELECT giver FROM assignments WHERE code = ? AND delivered = 0",
                         (code,)).fetchall()
    for (giver,) in waiting:
        try:
            send(giver, gift(db, code, giver))
        except TelegramError:
            LOG.warning("Some assignment deliveries failed (game %s)", code)
            continue
        db.execute("UPDATE assignments SET delivered = 1 WHERE code = ? AND giver = ?",
                   (code, giver))
        db.commit()
    return db.execute("SELECT COUNT(*) FROM assignments WHERE code = ? AND delivered = 0",
                      (code,)).fetchone()[0]


def display_name(person):
    name = " ".join(person.get(key, "") for key in ("first_name", "last_name")).strip()
    username = person.get("username")
    if username:
        return (name + " @" + username).strip()[:150]
    return (name or f"Участник {person['id']}")[:150]


def handle(db, bot, update, username):
    message = update.get("message", {})
    if message.get("chat", {}).get("type") != "private":
        return
    text = message.get("text", "").strip()
    if not text.startswith("/"):
        return
    person = message["from"]
    person_id = person["id"]
    name = display_name(person)
    command, *args = text.split(maxsplit=1)
    command = command.split("@", 1)[0].lower()
    raw = args[0].strip() if args else ""
    if command == "/start":
        if not raw:
            bot.send(person_id, HELP)
            return
        command = "/join"
    if command == "/help":
        bot.send(person_id, HELP)
        return
    try:
        if command == "/new":
            title, sep, budget = raw.rpartition("|")
            title, budget = title.strip(), budget.strip()
            if not sep or not 1 <= len(title) <= 80 or not re.fullmatch(r"[1-9][0-9]{0,6}", budget):
                raise GameError("Формат: /new Название | бюджет в рублях. Например: /new Новый год | 1500")
            code = new_game(db, person_id, name, title, int(budget), update.get("update_id"))
            bot.send(person_id, f"Игра создана. Код {code}.\n"
                     f"Приглашение: https://t.me/{username}?start={code}")
            return

        if command not in {"/join", "/wish", "/status", "/draw", "/resend", "/gift"}:
            bot.send(person_id, HELP)
            return
        if not raw:
            raise GameError("Укажи код игры из приглашения.")
        code, *tail = raw.split(maxsplit=1)
        code = code.upper()
        if not re.fullmatch(r"[0-9A-F]{8}", code):
            raise GameError("Укажи код игры из приглашения.")

        if command == "/join":
            join(db, code, person_id, name)
            reply = f"Ты в игре {code}. Добавь пожелание через /wish {code} текст."
        elif command == "/wish":
            note = tail[0] if tail else ""
            if not 1 <= len(note) <= 500:
                raise GameError("Укажи пожелание длиной от 1 до 500 символов.")
            wish(db, code, person_id, note)
            reply = "Пожелание сохранено."
        elif command == "/gift":
            reply = gift(db, code, person_id)
            bot.send(person_id, reply)
            db.execute("UPDATE assignments SET delivered = 1 WHERE code = ? AND giver = ?",
                       (code, person_id))
            db.commit()
            return
        elif command == "/status":
            title, _, budget, drawn = game(db, code)
            count = db.execute("SELECT COUNT(*) FROM members WHERE code = ?", (code,)).fetchone()[0]
            state = "жеребьёвка состоялась" if drawn else "идёт набор"
            reply = f"{title}\nУчастников — {count}\nБюджет — {budget} ₽\nСостояние — {state}"
        else:
            if command == "/draw":
                draw(db, code, person_id)
            else:
                _, owner, _, drawn = game(db, code)
                if owner != person_id:
                    raise GameError("Команда доступна организатору.")
                if not drawn:
                    raise GameError("Сначала проведи жеребьёвку.")
            pending = deliver_pending(db, code, bot.send)
            reply = (f"Осталось доставить личных сообщений: {pending}. "
                     f"Можно повторить /resend {code}." if pending
                     else "Все назначения доступны участникам в личном чате.")
        bot.send(person_id, reply)
    except GameError as exc:
        bot.send(person_id, str(exc))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("santa.sqlite3"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        bot = Telegram(os.environ.get("TELEGRAM_BOT_TOKEN"))
        username = bot.call("getMe")["username"]
        with closing(sqlite3.connect(args.db)) as db:
            initialize(db)
            offset = None
            LOG.info("Listening for private Telegram messages")
            while True:
                try:
                    for update in bot.updates(offset):
                        try:
                            handle(db, bot, update, username)
                        except TelegramError:
                            LOG.warning("Reply failed; use /gift or /resend for assignment delivery")
                        offset = update["update_id"] + 1
                except TelegramError:
                    LOG.warning("Polling interrupted; retrying in 45 seconds")
                    time.sleep(45)
    except (ValueError, TelegramError, sqlite3.Error) as exc:
        parser.exit(2, f"{type(exc).__name__}: {exc}\n")
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

