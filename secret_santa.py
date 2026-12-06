"""Run a private-chat Secret Santa bot with durable assignments."""

import argparse
from contextlib import contextmanager, closing
from datetime import date, datetime, timedelta, timezone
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
CREATE TABLE IF NOT EXISTS profiles (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dialogs (
    id INTEGER PRIMARY KEY, step TEXT NOT NULL,
    code TEXT NOT NULL DEFAULT '', draft TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS reminders (
    code TEXT NOT NULL, giver INTEGER NOT NULL, days_left INTEGER NOT NULL,
    PRIMARY KEY (code, giver, days_left),
    FOREIGN KEY (code, giver) REFERENCES assignments(code, giver)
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
CREATE = "Создать игру"
JOIN = "Вступить"
GAMES = "Мои игры"
NAME = "Изменить имя"
WISH = "Пожелание"
EXCLUSIONS = "Что не дарить"
INVITE = "Пригласить друзей"
DRAW = "Провести жеребьёвку"
CONFIRM = "Да, провести"
GIFT = "Кому дарю?"
RESEND = "Повторить рассылку"
MENU = "Главное меню"
BACK = "Назад"
CLEAR = "Очистить"
REMOVE_PHOTO = "Убрать фото"
DEADLINE = "Установить дедлайн"
GIFTED = "Я подарил"
PROGRESS = "Сколько осталось?"
MAIN_KEYS = [[CREATE, JOIN], [GAMES, NAME]]
CODE_PATTERN = r"[0-9A-F]{8}"
MOSCOW = timezone(timedelta(hours=3), "МСК")
REMINDER_HOUR = 10
REMINDER_DAYS = (7, 5, 3, 2, 1, 0)
DEADLINE_PROMPT = "До какого дня нужно подарить подарок? Напиши дату, например 28.12.2026."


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
    with transaction(db):
        for table, column, definition in (
            ("members", "exclusions", "TEXT NOT NULL DEFAULT ''"),
            ("members", "wish_photo", "TEXT NOT NULL DEFAULT ''"),
            ("games", "deadline", "TEXT"),
            ("assignments", "gifted", "INTEGER NOT NULL DEFAULT 0"),
        ):
            columns = {info[1] for info in db.execute(f"PRAGMA table_info({table})")}
            if column not in columns:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def game(db, code):
    row = db.execute("SELECT title, owner, budget, drawn, deadline FROM games WHERE code = ?",
                     (code,)).fetchone()
    if row is None:
        raise GameError("Игра с таким кодом не найдена.")
    return row


def add_member(db, code, person, name):
    db.execute("INSERT OR IGNORE INTO members (code, id, name) VALUES (?, ?, ?)",
               (code, person, name))


def new_game(db, owner, name, title, budget, request_id=None, *, deadline=None):
    with transaction(db):
        existing = db.execute("SELECT code FROM games WHERE request_id = ?", (request_id,)).fetchone()
        if existing:
            return existing[0]
        code = secrets.token_hex(4).upper()
        while db.execute("SELECT 1 FROM games WHERE code = ?", (code,)).fetchone():
            code = secrets.token_hex(4).upper()
        db.execute("""INSERT INTO games (code, title, owner, budget, request_id, deadline)
            VALUES (?, ?, ?, ?, ?, ?)""", (code, title, owner, budget, request_id, deadline))
        add_member(db, code, owner, name)
    return code


def join(db, code, person, name):
    with transaction(db):
        _, _, _, drawn, _ = game(db, code)
        if drawn:
            raise GameError("Жеребьёвка уже состоялась.")
        add_member(db, code, person, name)


def wish(db, code, person, text, *, exclusions=False, photo=None):
    with transaction(db):
        _, _, _, drawn, _ = game(db, code)
        if drawn:
            raise GameError("Пожелания закрыты после жеребьёвки.")
        if exclusions:
            changed = db.execute("UPDATE members SET exclusions = ? WHERE code = ? AND id = ?",
                                 (text, code, person)).rowcount
        else:
            changed = db.execute("""UPDATE members SET
                wish = COALESCE(?, wish), wish_photo = COALESCE(?, wish_photo)
                WHERE code = ? AND id = ?""", (text, photo, code, person)).rowcount
        if not changed:
            raise GameError("Сначала вступи в игру через /join.")


def draw(db, code, person):
    with transaction(db):
        _, owner, _, drawn, _ = game(db, code)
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


def parse_deadline(text):
    try:
        deadline = datetime.strptime(text, "%d.%m.%Y").date()
    except ValueError:
        raise GameError("Пришли дату в формате ДД.ММ.ГГГГ.") from None
    if deadline < datetime.now(MOSCOW).date():
        raise GameError("Выбери сегодняшнюю дату или позже.")
    return deadline.isoformat()


def deadline_label(value):
    return date.fromisoformat(value).strftime("%d.%m.%Y")


def set_deadline(db, code, person, deadline):
    with transaction(db):
        _, owner, _, _, current = game(db, code)
        if person != owner:
            raise GameError("Дедлайн задаёт организатор игры.")
        if current:
            raise GameError("Дедлайн уже установлен.")
        db.execute("UPDATE games SET deadline = ? WHERE code = ?", (deadline, code))


def mark_gifted(db, code, person):
    with db:
        updated = db.execute("UPDATE assignments SET gifted = 1 WHERE code = ? AND giver = ?",
                             (code, person)).rowcount
        if not updated:
            raise GameError("Отметить подарок можно после жеребьёвки.")


def gift(db, code, giver):
    row = db.execute("""SELECT g.title, g.budget, m.name, m.wish, m.exclusions,
            m.wish_photo, g.deadline
        FROM assignments a
        JOIN members m ON m.code = a.code AND m.id = a.recipient
        JOIN games g ON g.code = a.code
        WHERE a.code = ? AND a.giver = ?""", (code, giver)).fetchone()
    if row is None:
        raise GameError("Для тебя пока нет назначения в этой игре.")
    title, budget, name, wishlist, exclusions, photo, deadline = row
    message = f"Тайный Санта · {title}\nТвой получатель — {name}\nБюджет — {budget} ₽"
    if deadline:
        message += f"\nПодарить до {deadline_label(deadline)} включительно"
    if wishlist:
        message += f"\nПожелание — {wishlist}"
    if exclusions:
        message += f"\nЧто не дарить — {exclusions}"
    return message, photo


def send_gift(db, bot, code, giver):
    message, photo = gift(db, code, giver)
    if photo and len(message.encode("utf-16-le")) // 2 <= 1024:
        bot.send_photo(giver, photo, message)
    else:
        bot.send(giver, message)
        if photo:
            bot.send_photo(giver, photo, "Фото из пожелания")
    with db:
        db.execute("UPDATE assignments SET delivered = 1 WHERE code = ? AND giver = ?",
                   (code, giver))


def deliver_pending(db, code, bot):
    waiting = db.execute("SELECT giver FROM assignments WHERE code = ? AND delivered = 0",
                         (code,)).fetchall()
    for (giver,) in waiting:
        try:
            send_gift(db, bot, code, giver)
        except TelegramError:
            LOG.warning("Some assignment deliveries failed (game %s)", code)
    return db.execute("SELECT COUNT(*) FROM assignments WHERE code = ? AND delivered = 0",
                      (code,)).fetchone()[0]


def send_due_reminders(db, bot, now=None):
    local_now = datetime.now(MOSCOW) if now is None else now.astimezone(MOSCOW)
    if local_now.hour < REMINDER_HOUR:
        return
    today = local_now.date()
    dates = {(today + timedelta(days=days)).isoformat(): days for days in REMINDER_DAYS}
    placeholders = ", ".join("?" for _ in dates)
    waiting = db.execute(f"""SELECT g.code, g.title, g.deadline, a.giver
        FROM games g JOIN assignments a ON a.code = g.code
        WHERE g.drawn = 1 AND a.gifted = 0 AND g.deadline IN ({placeholders})
            AND NOT EXISTS (
                SELECT 1 FROM reminders r WHERE r.code = a.code AND r.giver = a.giver
                    AND r.days_left = CAST(julianday(g.deadline) - julianday(?) AS INTEGER)
            )
        """, (*dates, today.isoformat())).fetchall()
    for code, title, deadline, giver in waiting:
        days = dates[deadline]
        if days == 0:
            timing = f"Сегодня, {deadline_label(deadline)}, последний день для подарка."
        else:
            timing = f"До подарка осталось {days} дн. Дедлайн — {deadline_label(deadline)}."
        message = (f"Тайный Санта · {title}\n{timing}\n\n"
                   "Уже подарил? Открой «Мои игры», выбери эту игру и нажми «Я подарил».")
        try:
            bot.send(giver, message)
        except TelegramError:
            LOG.warning("Could not send gift reminder (game %s)", code)
            continue
        with db:
            db.execute("INSERT INTO reminders (code, giver, days_left) VALUES (?, ?, ?)",
                       (code, giver, days))


def display_name(person):
    name = " ".join(person.get(key, "") for key in ("first_name", "last_name")).strip()
    username = person.get("username")
    if username:
        return (name + " @" + username).strip()[:150]
    return (name or f"Участник {person['id']}")[:150]


def profile_name(db, person):
    row = db.execute("SELECT name FROM profiles WHERE id = ?", (person,)).fetchone()
    return row[0] if row else None


def save_name(db, person, name):
    with transaction(db):
        db.execute("""INSERT INTO profiles (id, name) VALUES (?, ?)
            ON CONFLICT(id) DO UPDATE SET name = excluded.name""", (person, name))
        db.execute("""UPDATE members SET name = ? WHERE id = ? AND code IN
            (SELECT code FROM games WHERE drawn = 0)""", (name, person))


def set_dialog(db, person, step, code="", draft=""):
    with db:
        db.execute("""INSERT INTO dialogs (id, step, code, draft) VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET step = excluded.step,
            code = excluded.code, draft = excluded.draft""", (person, step, code, draft))


def home(db, bot, person, message="Выбирай, что хочешь сделать."):
    set_dialog(db, person, "home")
    bot.send(person, message, keyboard=MAIN_KEYS)


def member_details(db, code, person):
    row = db.execute("SELECT wish, exclusions, wish_photo FROM members WHERE code = ? AND id = ?",
                     (code, person)).fetchone()
    if row is None:
        raise GameError("Этой игры нет в твоём списке. Вступи по ссылке или коду.")
    return row


def invite(username, code):
    return f"Перешли друзьям эту ссылку:\nhttps://t.me/{username}?start={code}\nКод игры — {code}"


def show_game(db, bot, person, code, note="", username=""):
    wishlist, exclusions, photo = member_details(db, code, person)
    title, owner, budget, drawn, deadline = game(db, code)
    count = db.execute("SELECT COUNT(*) FROM members WHERE code = ?", (code,)).fetchone()[0]
    if drawn:
        keys = [[GIFT]]
        gifted = db.execute("SELECT gifted FROM assignments WHERE code = ? AND giver = ?",
                            (code, person)).fetchone()[0]
        details = "Жеребьёвка прошла. Нажми «Кому дарю?», чтобы открыть свой результат."
        if gifted:
            details += "\nТвой подарок отмечен как вручённый."
        else:
            keys[0].append(GIFTED)
        if person == owner:
            keys.append([PROGRESS, RESEND])
            total, done = db.execute("SELECT COUNT(*), SUM(gifted) FROM assignments WHERE code = ?",
                                     (code,)).fetchone()
            details += f"\nПодарили — {done} из {total}. Осталось — {total - done}."
    else:
        keys = [[WISH, EXCLUSIONS]]
        if person == owner:
            keys.append([INVITE, DRAW])
        wish_status = wishlist or ("фото" if photo else "пусто")
        if wishlist and photo:
            wish_status += "\nФото прикреплено"
        details = (f"Пожелание — {wish_status}\n"
                   f"Что не дарить — {exclusions or 'пусто'}")
    if person == owner and not deadline:
        keys.append([DEADLINE])
    text = f"{title}\nБюджет — {budget} ₽\nУчастников — {count}"
    if deadline:
        text += f"\nПодарить до {deadline_label(deadline)} включительно"
    text += f"\n\n{details}"
    if username:
        text += "\n\n" + invite(username, code)
    if note:
        text = f"{note}\n\n{text}"
    set_dialog(db, person, "game", code)
    bot.send(person, text, keyboard=keys + [[GAMES, MENU]])


def enter_game(db, bot, person, code, name):
    if not re.fullmatch(CODE_PATTERN, code):
        raise GameError("Пришли 8-значный код из приглашения.")
    if not db.execute("SELECT 1 FROM members WHERE code = ? AND id = ?", (code, person)).fetchone():
        join(db, code, person, name)
    show_game(db, bot, person, code, "Ты в игре!")


def list_games(db, bot, person):
    games = db.execute("""SELECT g.title, g.code FROM games g JOIN members m ON m.code = g.code
        WHERE m.id = ? ORDER BY g.drawn, g.rowid DESC""", (person,)).fetchall()
    if not games:
        home(db, bot, person, "У тебя пока нет игр. Можешь создать свою или вступить по коду.")
        return
    set_dialog(db, person, "pick")
    keys = [[f"{title[:45]} · {code}"] for title, code in games]
    bot.send(person, "Какую игру открыть?", keyboard=keys + [[MENU]])


def name_prompt(db, bot, person, code="", *, editing=False):
    set_dialog(db, person, "name", code)
    keyboard = [[MENU]] if editing else [["Использовать имя из Telegram"]]
    bot.send(person, "Как тебя подписать? Напиши имя, которое увидит твой Санта.",
             keyboard=keyboard)


def game_action(db, bot, person, code, text, username):
    wishlist, exclusions, photo = member_details(db, code, person)
    _, owner, _, drawn, deadline = game(db, code)
    if text in {WISH, EXCLUSIONS} and not drawn:
        is_exclusion = text == EXCLUSIONS
        set_dialog(db, person, "exclusions" if is_exclusion else "wish", code)
        prompt = ("Что тебе точно не дарить? Например, «орехи, у меня аллергия»."
                  if is_exclusion else "Что тебе хотелось бы получить? Пришли текст, ссылку или одно фото. К фото можно добавить подпись.")
        value = exclusions if is_exclusion else wishlist
        has_photo = bool(photo and not is_exclusion)
        keyboard = [[REMOVE_PHOTO]] if has_photo else []
        keyboard.append([CLEAR, BACK] if value or has_photo else [BACK])
        bot.send(person, prompt, keyboard=keyboard)
    elif text == GIFT and drawn:
        send_gift(db, bot, code, person)
    elif text == GIFTED and drawn:
        mark_gifted(db, code, person)
        show_game(db, bot, person, code, "Отметил, что ты подарил.")
    elif text == DEADLINE and person == owner and not deadline:
        set_dialog(db, person, "set_deadline", code)
        bot.send(person, DEADLINE_PROMPT, keyboard=[[BACK]])
    elif text == INVITE and person == owner and not drawn:
        bot.send(person, invite(username, code))
    elif text == DRAW and person == owner and not drawn:
        set_dialog(db, person, "confirm", code)
        bot.send(person, "Все уже вступили? После жеребьёвки состав игры и пожелания закроются.",
                 keyboard=[[CONFIRM, BACK]])
    elif text == RESEND and person == owner and drawn:
        pending = deliver_pending(db, code, bot)
        show_game(db, bot, person, code, f"Осталось доставить сообщений: {pending}.")
    else:
        show_game(db, bot, person, code)


def handle_buttons(db, bot, update, username, person, text):
    person_id = person["id"]
    row = db.execute("SELECT step, code, draft FROM dialogs WHERE id = ?", (person_id,)).fetchone()
    step, code, draft = row or ("home", "", "")
    name = profile_name(db, person_id)
    action, _, argument = text.partition(" ")
    if action.split("@", 1)[0].lower() == "/start":
        target = argument.strip().upper() or (code if step == "name" else "")
        if target and not re.fullmatch(CODE_PATTERN, target):
            raise GameError("Ссылка выглядит неполной. Попроси организатора прислать её ещё раз.")
        if not name:
            name_prompt(db, bot, person_id, target)
        elif target:
            enter_game(db, bot, person_id, target, name)
        else:
            home(db, bot, person_id)
        return

    if step == "name" and (not name or text != MENU):
        chosen = person.get("first_name", "").strip() if text == "Использовать имя из Telegram" else text
        if not 1 <= len(chosen) <= 80 or "\n" in chosen or "\r" in chosen:
            raise GameError("Напиши имя одной строкой, до 80 символов.")
        save_name(db, person_id, chosen)
        if code:
            try:
                enter_game(db, bot, person_id, code, chosen)
            except GameError as exc:
                home(db, bot, person_id, f"Имя записал. {exc}")
        else:
            home(db, bot, person_id, f"Привет, {chosen}! Создай игру или вступи в чужую.")
        return

    if not name:
        name_prompt(db, bot, person_id)
    elif text == MENU:
        home(db, bot, person_id)
    elif text == BACK:
        if code:
            show_game(db, bot, person_id, code)
        elif step == "new_deadline":
            _, title = draft.split("\n", 1)
            set_dialog(db, person_id, "budget", draft=title)
            bot.send(person_id, "Какой бюджет в рублях? Пришли число, например 1500.",
                     keyboard=[[BACK]])
        else:
            home(db, bot, person_id)
    elif step == "title":
        if not 1 <= len(text) <= 80 or "\n" in text or "\r" in text:
            raise GameError("Напиши название одной строкой, до 80 символов.")
        set_dialog(db, person_id, "budget", draft=text)
        bot.send(person_id, "Какой бюджет в рублях? Пришли число, например 1500.",
                 keyboard=[[BACK]])
    elif step == "budget":
        amount = text.replace(" ", "")
        if not re.fullmatch(r"[1-9][0-9]{0,6}", amount):
            raise GameError("Пришли целое положительное число от 1 до 9 999 999.")
        set_dialog(db, person_id, "new_deadline", draft=f"{amount}\n{draft}")
        bot.send(person_id, DEADLINE_PROMPT, keyboard=[[BACK]])
    elif step == "new_deadline":
        amount, title = draft.split("\n", 1)
        deadline = parse_deadline(text)
        code = new_game(db, person_id, name, title, int(amount), update.get("update_id"),
                        deadline=deadline)
        show_game(db, bot, person_id, code, "Игра создана!", username)
    elif step == "set_deadline":
        set_deadline(db, code, person_id, parse_deadline(text))
        show_game(db, bot, person_id, code, "Дедлайн установлен.")
    elif step == "join":
        enter_game(db, bot, person_id, text.upper(), name)
    elif step in {"wish", "exclusions"}:
        if len(text) > 500:
            raise GameError("Сократи текст до 500 символов.")
        if step == "wish" and text == REMOVE_PHOTO:
            wish(db, code, person_id, None, photo="")
        else:
            wish(db, code, person_id, "" if text == CLEAR else text,
                 exclusions=step == "exclusions", photo="" if text == CLEAR else None)
        show_game(db, bot, person_id, code, "Сохранил.")
    elif step == "confirm":
        if text != CONFIRM:
            raise GameError("Для жеребьёвки нажми «Да, провести». Чтобы вернуться, нажми «Назад».")
        try:
            draw(db, code, person_id)
        except GameError as exc:
            show_game(db, bot, person_id, code, str(exc))
            return
        pending = deliver_pending(db, code, bot)
        note = (f"Жеребьёвка прошла. Осталось доставить сообщений: {pending}."
                if pending else "Жеребьёвка прошла. Отправил результаты в личку.")
        show_game(db, bot, person_id, code, note)
    elif text == GAMES:
        list_games(db, bot, person_id)
    elif step == "pick":
        selected = text.rsplit(" · ", 1)[-1]
        if not re.fullmatch(CODE_PATTERN, selected):
            raise GameError("Нажми на игру в списке.")
        show_game(db, bot, person_id, selected)
    elif step == "game":
        game_action(db, bot, person_id, code, text, username)
    elif text == CREATE:
        set_dialog(db, person_id, "title")
        bot.send(person_id, "Как назовём игру? Например, «Новый год с друзьями».",
                 keyboard=[[BACK]])
    elif text == JOIN:
        set_dialog(db, person_id, "join")
        bot.send(person_id, "Пришли код игры. Он есть в приглашении.", keyboard=[[BACK]])
    elif text == NAME:
        name_prompt(db, bot, person_id, editing=True)
    else:
        home(db, bot, person_id)


def handle_photo(db, bot, person, message):
    row = db.execute("SELECT step, code FROM dialogs WHERE id = ?", (person,)).fetchone()
    if row is None or row[0] != "wish":
        raise GameError("Чтобы добавить фото, открой игру и нажми «Пожелание».")
    code = row[1]
    caption = message.get("caption", "").strip()
    if len(caption) > 500:
        raise GameError("Сократи подпись до 500 символов и пришли фото ещё раз.")
    photo = max(message["photo"], key=lambda size: size["width"] * size["height"])
    wish(db, code, person, caption or None, photo=photo["file_id"])
    show_game(db, bot, person, code, "Фото добавлено.")


def handle(db, bot, update, username):
    message = update.get("message", {})
    if message.get("chat", {}).get("type") != "private":
        return
    text = message.get("text", "").strip()
    if not text and not message.get("photo"):
        return
    person = message["from"]
    if text.startswith("/") and text.split()[0].split("@", 1)[0].lower() != "/start":
        handle_command(db, bot, update, username)
        return
    try:
        if message.get("photo"):
            handle_photo(db, bot, person["id"], message)
        else:
            handle_buttons(db, bot, update, username, person, text)
    except GameError as exc:
        bot.send(person["id"], str(exc))


def handle_command(db, bot, update, username):
    message = update.get("message", {})
    if message.get("chat", {}).get("type") != "private":
        return
    text = message.get("text", "").strip()
    if not text.startswith("/"):
        return
    person = message["from"]
    person_id = person["id"]
    name = profile_name(db, person_id) or display_name(person)
    command, *args = text.split(maxsplit=1)
    command = command.split("@", 1)[0].lower()
    raw = args[0].strip() if args else ""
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
            send_gift(db, bot, code, person_id)
            return
        elif command == "/status":
            title, _, budget, drawn, _ = game(db, code)
            count = db.execute("SELECT COUNT(*) FROM members WHERE code = ?", (code,)).fetchone()[0]
            state = "жеребьёвка состоялась" if drawn else "идёт набор"
            reply = f"{title}\nУчастников — {count}\nБюджет — {budget} ₽\nСостояние — {state}"
        else:
            if command == "/draw":
                draw(db, code, person_id)
            else:
                _, owner, _, drawn, _ = game(db, code)
                if owner != person_id:
                    raise GameError("Команда доступна организатору.")
                if not drawn:
                    raise GameError("Сначала проведи жеребьёвку.")
            pending = deliver_pending(db, code, bot)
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
                send_due_reminders(db, bot)
    except (ValueError, TelegramError, sqlite3.Error) as exc:
        parser.exit(2, f"{type(exc).__name__}: {exc}\n")
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

