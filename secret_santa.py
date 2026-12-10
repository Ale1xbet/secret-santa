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
LOG = logging.getLogger("secret_santa")
ADMIN_ID = None
CREATE = "Создать игру"
GAMES = "Мои игры"
EDIT = "Редактировать анкету"
MANAGE = "Управление игрой"
NAME = "Имя"
DONE = "Готово"
WISH = "Пожелание"
EXCLUSIONS = "Что не дарить"
INVITE = "Пригласить друзей"
DRAW = "Провести жеребьёвку"
CONFIRM = "Да, провести"
RESEND = "Повторить рассылку"
MENU = "Главное меню"
BACK = "Назад"
CLEAR = "Очистить"
REMOVE_PHOTO = "Убрать фото"
DEADLINE = "Установить дедлайн"
GIFTED = "Я подарил"
PROGRESS = "Сколько осталось?"
MAIN_KEYS = [[CREATE], [GAMES]]
CODE_PATTERN = r"(?:[0-9A-F]{8}|[0-9A-F]{32})"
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
        code = secrets.token_hex(16).upper()
        while db.execute("SELECT 1 FROM games WHERE code = ?", (code,)).fetchone():
            code = secrets.token_hex(16).upper()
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
            raise GameError("Открой ссылку-приглашение, чтобы вступить в игру.")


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
    header = game_heading(title, budget, deadline)
    return f"{header}\n\nТвой получатель\n{card_text(name, wishlist, exclusions)}", photo


def send_gift(db, bot, code, giver):
    message, photo = gift(db, code, giver)
    keys = game_keys(db, code, giver)
    send_card(bot, giver, message, photo, keys)
    set_dialog(db, giver, "game", code)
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
                   "Уже подарил? Открой эту игру в боте и нажми «Я подарил».")
        try:
            bot.send(giver, message)
        except TelegramError:
            LOG.warning("Could not send gift reminder (game %s)", code)
            continue
        with db:
            db.execute("INSERT INTO reminders (code, giver, days_left) VALUES (?, ?, ?)",
                       (code, giver, days))


def profile_name(db, person):
    row = db.execute("SELECT name FROM profiles WHERE id = ?", (person,)).fetchone()
    return row[0] if row else None


def set_dialog(db, person, step, code="", draft=""):
    with db:
        db.execute("""INSERT INTO dialogs (id, step, code, draft) VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET step = excluded.step,
            code = excluded.code, draft = excluded.draft""", (person, step, code, draft))


def member_details(db, code, person):
    row = db.execute("SELECT wish, exclusions, wish_photo FROM members WHERE code = ? AND id = ?",
                     (code, person)).fetchone()
    if row is None:
        raise GameError("Эта игра доступна по ссылке-приглашению.")
    return row


def joined_games(db, person):
    return db.execute("""SELECT g.title, g.code FROM games g JOIN members m ON m.code = g.code
        WHERE m.id = ? ORDER BY g.drawn, g.rowid DESC""", (person,)).fetchall()


def invite(username, code):
    return f"Перешли друзьям эту ссылку:\nhttps://t.me/{username}?start={code}"


def game_heading(title, budget, deadline):
    heading = f"Тайный Санта · {title}\nБюджет — {budget} ₽"
    if deadline:
        heading += f"\nПодарить до {deadline_label(deadline)} включительно"
    return heading


def card_text(name, wishlist, exclusions):
    return (f"Имя — {name}\n"
            f"Пожелание — {wishlist or '—'}\n"
            f"Что не дарить — {exclusions or '—'}")


def send_card(bot, person, text, photo, keyboard):
    if photo and len(text.encode("utf-16-le")) // 2 <= 1024:
        bot.send_photo(person, photo, text, keyboard=keyboard)
    else:
        bot.send(person, text, keyboard=keyboard)
        if photo:
            bot.send_photo(person, photo, "Фото из анкеты")


def game_keys(db, code, person):
    _, owner, _, drawn, _ = game(db, code)
    if drawn:
        marked = db.execute("SELECT gifted FROM assignments WHERE code = ? AND giver = ?",
                            (code, person)).fetchone()
        keys = [[GIFTED]] if marked and not marked[0] else []
    else:
        keys = [[EDIT]]
    if person == ADMIN_ID == owner:
        keys.append([MANAGE])
    if person == ADMIN_ID:
        keys.append([MENU])
    elif len(joined_games(db, person)) > 1:
        keys.append([GAMES])
    return keys


def own_card(db, code, person):
    wishlist, exclusions, photo = member_details(db, code, person)
    name = db.execute("SELECT name FROM members WHERE code = ? AND id = ?",
                      (code, person)).fetchone()[0]
    return card_text(name, wishlist, exclusions), photo


def show_game(db, bot, person, code, note="", *, reveal=True):
    member_details(db, code, person)
    title, owner, budget, drawn, deadline = game(db, code)
    if drawn and reveal:
        send_gift(db, bot, code, person)
        return
    if person == ADMIN_ID == owner:
        text = f"Тайный Санта · {title}" if not note else f"{note}\n\nТайный Санта · {title}"
        set_dialog(db, person, "game", code)
        bot.send(person, text, keyboard=game_keys(db, code, person))
        return
    text = game_heading(title, budget, deadline)
    photo = ""
    if not drawn:
        card, photo = own_card(db, code, person)
        text += f"\n\nТвоя анкета\n{card}"
    if note:
        text = f"{note}\n\n{text}"
    set_dialog(db, person, "game", code)
    send_card(bot, person, text, photo, game_keys(db, code, person))


def show_management(db, bot, person, code, note=""):
    title, owner, budget, drawn, deadline = game(db, code)
    if person != ADMIN_ID or person != owner:
        raise GameError("Управление доступно только организатору.")
    text = game_heading(title, budget, deadline)
    if drawn:
        total, done = db.execute("SELECT COUNT(*), SUM(gifted) FROM assignments WHERE code = ?",
                                 (code,)).fetchone()
        text += f"\nПодарили — {done} из {total}. Осталось — {total - done}."
        keys = [[PROGRESS, RESEND]]
    else:
        count = db.execute("SELECT COUNT(*) FROM members WHERE code = ?", (code,)).fetchone()[0]
        text += f"\nУчастников — {count}"
        keys = [[INVITE, DRAW]]
    if not deadline:
        keys.append([DEADLINE])
    if note:
        text = f"{note}\n\n{text}"
    set_dialog(db, person, "manage", code)
    bot.send(person, text, keyboard=keys + [[BACK]])


def show_editor(db, bot, person, code, note="", *, show_photo=True):
    if game(db, code)[3]:
        show_game(db, bot, person, code)
        return
    card, photo = own_card(db, code, person)
    text = f"Твоя анкета\n{card}"
    if note:
        text = f"{note}\n\n{text}"
    set_dialog(db, person, "edit", code)
    send_card(bot, person, text, photo if show_photo else "", [[NAME, WISH], [EXCLUSIONS, DONE]])


def list_games(db, bot, person):
    games = joined_games(db, person)
    if not games:
        set_dialog(db, person, "home")
        if person == ADMIN_ID:
            bot.send(person, "У тебя пока нет игр.", keyboard=MAIN_KEYS)
        else:
            bot.send(person, "Чтобы вступить, открой ссылку от организатора.", keyboard=[])
    elif len(games) == 1 and person != ADMIN_ID:
        show_game(db, bot, person, games[0][1])
    else:
        set_dialog(db, person, "pick")
        keys = [[f"{title[:45]} · {code}"] for title, code in games]
        if person == ADMIN_ID:
            keys.append([MENU])
        bot.send(person, "Какую игру открыть?", keyboard=keys)


def name_prompt(db, bot, person, code=""):
    set_dialog(db, person, "name", code)
    bot.send(person, "Как тебя подписать? Напиши имя для анкеты.",
             keyboard=[["Использовать имя из Telegram"]])


def start_game(db, bot, person, code):
    if not re.fullmatch(CODE_PATTERN, code):
        raise GameError("Ссылка выглядит неполной. Попроси организатора прислать её ещё раз.")
    _, _, _, drawn, _ = game(db, code)
    if db.execute("SELECT 1 FROM members WHERE code = ? AND id = ?", (code, person)).fetchone():
        show_game(db, bot, person, code)
    elif drawn:
        raise GameError("Жеребьёвка уже состоялась. В эту игру вступить нельзя.")
    elif (name := profile_name(db, person)):
        join(db, code, person, name)
        show_game(db, bot, person, code, "Ты в игре!")
    else:
        name_prompt(db, bot, person, code)


def validate_name(text):
    if not 1 <= len(text) <= 80 or "\n" in text or "\r" in text:
        raise GameError("Напиши имя одной строкой, до 80 символов.")
    return text


def game_action(db, bot, person, code, text):
    member_details(db, code, person)
    _, owner, _, drawn, _ = game(db, code)
    if text == EDIT and not drawn:
        show_editor(db, bot, person, code)
    elif text == GIFTED and drawn:
        mark_gifted(db, code, person)
        show_game(db, bot, person, code, "Отметил, что ты подарил.", reveal=False)
    elif text == MANAGE and person == ADMIN_ID == owner:
        show_management(db, bot, person, code)
    else:
        show_game(db, bot, person, code, reveal=False)


def management_action(db, bot, person, code, text, username):
    _, owner, _, drawn, deadline = game(db, code)
    if person != ADMIN_ID or person != owner:
        raise GameError("Управление доступно только организатору.")
    if text == BACK:
        show_game(db, bot, person, code, reveal=False)
    elif text == DEADLINE and not deadline:
        set_dialog(db, person, "set_deadline", code)
        bot.send(person, DEADLINE_PROMPT, keyboard=[[BACK]])
    elif text == INVITE and not drawn:
        bot.send(person, invite(username, code))
    elif text == DRAW and not drawn:
        set_dialog(db, person, "confirm", code)
        bot.send(person, "Все уже вступили? После жеребьёвки анкеты закроются.",
                 keyboard=[[CONFIRM, BACK]])
    elif text == RESEND and drawn:
        pending = deliver_pending(db, code, bot)
        show_management(db, bot, person, code, f"Осталось доставить сообщений: {pending}.")
    else:
        show_management(db, bot, person, code)


def edit_field(db, bot, person, code, text):
    wishlist, exclusions, photo = member_details(db, code, person)
    if text == NAME:
        set_dialog(db, person, "edit_name", code)
        bot.send(person, "Напиши имя, которое увидит твой Санта.", keyboard=[[BACK]])
    elif text == WISH:
        set_dialog(db, person, "wish", code)
        keys = [[REMOVE_PHOTO]] if photo else []
        keys.append([CLEAR, BACK] if wishlist or photo else [BACK])
        bot.send(person, "Пришли текст, ссылку или одно фото. К фото можно добавить подпись.",
                 keyboard=keys)
    elif text == EXCLUSIONS:
        set_dialog(db, person, "exclusions", code)
        bot.send(person, "Что тебе точно не дарить? Например, «орехи, у меня аллергия».",
                 keyboard=[[CLEAR, BACK]] if exclusions else [[BACK]])
    elif text in {DONE, BACK}:
        show_game(db, bot, person, code)
    else:
        show_editor(db, bot, person, code)


def handle_photo(db, bot, person, code, message):
    caption = message.get("caption", "").strip()
    if len(caption) > 500:
        raise GameError("Сократи подпись до 500 символов и пришли фото ещё раз.")
    photo = max(message["photo"], key=lambda size: size["width"] * size["height"])
    wish(db, code, person, caption or None, photo=photo["file_id"])
    show_editor(db, bot, person, code, "Фото добавлено.")


def handle(db, bot, update, username):
    message = update.get("message", {})
    if message.get("chat", {}).get("type") != "private":
        return
    text = message.get("text", "").strip()
    if not text and not message.get("photo"):
        return
    person = message["from"]["id"]
    row = db.execute("SELECT step, code, draft FROM dialogs WHERE id = ?", (person,)).fetchone()
    step, code, draft = row or ("home", "", "")
    command, _, argument = text.partition(" ")
    try:
        if command.split("@", 1)[0].lower() == "/start":
            target = argument.strip().upper() or (code if step == "name" else "")
            if target:
                start_game(db, bot, person, target)
            elif person == ADMIN_ID and not profile_name(db, person):
                name_prompt(db, bot, person)
            elif person == ADMIN_ID:
                set_dialog(db, person, "home")
                bot.send(person, "Меню организатора", keyboard=MAIN_KEYS)
            else:
                list_games(db, bot, person)
            return
        if text.startswith("/"):
            if not joined_games(db, person) and person != ADMIN_ID:
                bot.send(person, "Чтобы вступить, открой ссылку от организатора.", keyboard=[])
            return
        if message.get("photo"):
            if step != "wish":
                raise GameError("Чтобы добавить фото, открой анкету и нажми «Пожелание».")
            handle_photo(db, bot, person, code, message)
            return
        if text == GAMES:
            list_games(db, bot, person)
            return
        if text == MENU and person == ADMIN_ID:
            set_dialog(db, person, "home")
            bot.send(person, "Меню организатора", keyboard=MAIN_KEYS)
            return
        if step == "name" and (code or person == ADMIN_ID):
            chosen = (message["from"].get("first_name", "").strip()
                      if text == "Использовать имя из Telegram" else text)
            name = validate_name(chosen)
            with db:
                db.execute("""INSERT INTO profiles (id, name) VALUES (?, ?)
                    ON CONFLICT(id) DO UPDATE SET name = excluded.name""", (person, name))
            if code:
                start_game(db, bot, person, code)
            else:
                set_dialog(db, person, "home")
                bot.send(person, f"Привет, {name}!", keyboard=MAIN_KEYS)
            return
        if person == ADMIN_ID and (step in {"title", "budget", "new_deadline"} or
                                    (step in {"home", "pick"} and text == CREATE)):
            create_step(db, bot, person, step, text, draft, update.get("update_id"), username)
            return
        if step == "pick":
            selected = text.rsplit(" · ", 1)[-1]
            if not re.fullmatch(CODE_PATTERN, selected):
                raise GameError("Нажми на игру в списке.")
            show_game(db, bot, person, selected)
            return
        if not code:
            list_games(db, bot, person)
            return

        member_details(db, code, person)
        _, owner, _, drawn, _ = game(db, code)
        if step in {"edit", "edit_name", "wish", "exclusions"}:
            if drawn:
                show_game(db, bot, person, code)
            elif step == "edit":
                edit_field(db, bot, person, code, text)
            elif text == BACK:
                show_editor(db, bot, person, code)
            else:
                save_field(db, bot, person, step, code, text)
        elif step in {"confirm", "set_deadline"} and person == ADMIN_ID == owner:
            if text == BACK:
                show_management(db, bot, person, code)
            elif step == "set_deadline":
                set_deadline(db, code, person, parse_deadline(text))
                show_management(db, bot, person, code, "Дедлайн установлен.")
            elif text == CONFIRM:
                try:
                    draw(db, code, person)
                except GameError as exc:
                    show_management(db, bot, person, code, str(exc))
                else:
                    pending = deliver_pending(db, code, bot)
                    note = (f"Жеребьёвка прошла. Осталось доставить сообщений: {pending}."
                            if pending else "Жеребьёвка прошла. Отправил результаты в личку.")
                    show_management(db, bot, person, code, note)
            else:
                raise GameError("Нажми «Да, провести» или «Назад».")
        elif step == "manage" and person == ADMIN_ID == owner:
            management_action(db, bot, person, code, text, username)
        else:
            game_action(db, bot, person, code, text)
    except GameError as exc:
        bot.send(person, str(exc))


def save_field(db, bot, person, step, code, text):
    if step == "edit_name":
        name = validate_name(text)
        with transaction(db):
            if game(db, code)[3]:
                raise GameError("Анкета закрыта после жеребьёвки.")
            db.execute("UPDATE members SET name = ? WHERE code = ? AND id = ?", (name, code, person))
    elif step == "wish" and text == REMOVE_PHOTO:
        wish(db, code, person, None, photo="")
    else:
        if len(text) > 500:
            raise GameError("Сократи текст до 500 символов.")
        wish(db, code, person, "" if text == CLEAR else text,
             exclusions=step == "exclusions", photo="" if text == CLEAR else None)
    show_editor(db, bot, person, code, "Сохранил.", show_photo=step != "exclusions")


def create_step(db, bot, person, step, text, draft, request_id, username):
    if text == BACK:
        if step == "new_deadline":
            _, title = draft.split("\n", 1)
            set_dialog(db, person, "budget", draft=title)
            bot.send(person, "Какой бюджет в рублях?", keyboard=[[BACK]])
        else:
            set_dialog(db, person, "home")
            bot.send(person, "Меню организатора", keyboard=MAIN_KEYS)
    elif step == "title":
        if not 1 <= len(text) <= 80 or "\n" in text or "\r" in text:
            raise GameError("Напиши название одной строкой, до 80 символов.")
        set_dialog(db, person, "budget", draft=text)
        bot.send(person, "Какой бюджет в рублях? Пришли число, например 1500.", keyboard=[[BACK]])
    elif step == "budget":
        amount = text.replace(" ", "")
        if not re.fullmatch(r"[1-9][0-9]{0,6}", amount):
            raise GameError("Пришли целое положительное число от 1 до 9 999 999.")
        set_dialog(db, person, "new_deadline", draft=f"{amount}\n{draft}")
        bot.send(person, DEADLINE_PROMPT, keyboard=[[BACK]])
    elif step == "new_deadline":
        amount, title = draft.split("\n", 1)
        deadline = parse_deadline(text)
        code = new_game(db, person, profile_name(db, person), title, int(amount), request_id,
                        deadline=deadline)
        bot.send(person, invite(username, code))
        show_game(db, bot, person, code, "Игра создана!")
    elif not profile_name(db, person):
        name_prompt(db, bot, person)
    else:
        set_dialog(db, person, "title")
        bot.send(person, "Как назовём игру?", keyboard=[[BACK]])


def main():
    global ADMIN_ID
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=Path("santa.sqlite3"))
    args = parser.parse_args()
    admin = os.environ.get("SANTA_ADMIN_ID", "")
    if not re.fullmatch(r"[1-9][0-9]{0,15}", admin):
        parser.error("Set SANTA_ADMIN_ID to the organizer's numeric Telegram user ID.")
    ADMIN_ID = int(admin)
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

