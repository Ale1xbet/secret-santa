"""Small Telegram Bot API client shared by the two command-line apps."""

import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class TelegramError(Exception):
    pass


def reply_markup(keyboard):
    if keyboard is None:
        return {}
    if not keyboard:
        return {"reply_markup": {"remove_keyboard": True}}
    return {"reply_markup": {"keyboard": keyboard, "resize_keyboard": True}}


class Telegram:
    def __init__(self, token):
        if not token or ":" not in token or any(char.isspace() for char in token):
            raise ValueError("Set TELEGRAM_BOT_TOKEN to your BotFather token.")
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, **payload):
        request = Request(self.base + method, data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=40) as response:
                result = json.load(response)
        except HTTPError as exc:
            with exc:
                try:
                    api_error = json.load(exc)
                except (ValueError, OSError):
                    api_error = {}
            retry_after = api_error.get("parameters", {}).get("retry_after")
            hint = f"; retry in {retry_after}s" if retry_after else ""
            raise TelegramError(f"{method} failed (HTTP {exc.code}{hint})") from None
        except (URLError, OSError, ValueError):
            raise TelegramError(f"{method} did not return a valid response") from None
        if not result.get("ok"):
            raise TelegramError(f"{method} failed")
        return result["result"]

    def send(self, chat_id, text, *, keyboard=None):
        self.call("sendMessage", chat_id=chat_id, text=text,
                  link_preview_options={"is_disabled": True}, **reply_markup(keyboard))

    def send_photo(self, chat_id, file_id, caption, *, keyboard=None):
        self.call("sendPhoto", chat_id=chat_id, photo=file_id, caption=caption,
                  **reply_markup(keyboard))

    def updates(self, offset):
        payload = {"timeout": 25, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        return self.call("getUpdates", **payload)

