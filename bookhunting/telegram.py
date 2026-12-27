"""Client minimal de l'API Bot Telegram (HTTP + JSON, sans dépendance externe).

Toutes les méthodes sont des appels https://api.telegram.org/bot<TOKEN>/<méthode>.
Le token vient d'une variable d'environnement et n'est jamais écrit dans les logs.
"""
from __future__ import annotations

import html
import re

import requests

API = "https://api.telegram.org/bot{token}/{method}"


class TelegramError(RuntimeError):
    pass


class Telegram:
    def __init__(self, token: str, session: requests.Session | None = None):
        if not token:
            raise TelegramError("TELEGRAM_BOT_TOKEN manquant")
        self.token = token
        self.http = session or requests.Session()

    def call(self, method: str, **payload):
        try:
            r = self.http.post(API.format(token=self.token, method=method), json=payload, timeout=30)
        except requests.RequestException as exc:
            # coupure réseau : l'appelant continue (Momox, e-mails...) au lieu de perdre tout le passage
            raise TelegramError(f"{method} : réseau ({type(exc).__name__})") from None
        try:
            body = r.json()
        except ValueError:
            raise TelegramError(f"{method} : réponse non JSON ({r.status_code})")
        if not body.get("ok"):
            # on retire le token d'un éventuel message d'erreur
            desc = str(body.get("description", "")).replace(self.token, "***")
            raise TelegramError(f"{method} : {desc}")
        return body["result"]

    def get_me(self):
        return self.call("getMe")

    def get_updates(self, offset: int | None = None):
        payload = {"timeout": 0, "allowed_updates": ["message", "callback_query"]}
        if offset is not None:
            payload["offset"] = offset
        return self.call("getUpdates", **payload)

    def send_text(self, chat_id, text, buttons=None, preview_url=None):
        payload = {"chat_id": chat_id, "text": text[:4096], "parse_mode": "HTML"}
        if preview_url:
            payload["link_preview_options"] = {"url": preview_url, "show_above_text": True,
                                               "prefer_large_media": True}
        else:
            payload["link_preview_options"] = {"is_disabled": True}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        return self.call("sendMessage", **payload)

    def send_photo(self, chat_id, photo_url, caption, buttons=None):
        payload = {"chat_id": chat_id, "photo": photo_url, "caption": caption, "parse_mode": "HTML"}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        return self.call("sendPhoto", **payload)

    def send_alert(self, chat_id, text, image_url=None, buttons=None):
        """Photo + légende si ça tient dans 1024 caractères, sinon texte avec aperçu de l'image."""
        if image_url and visible_len(text) <= 1000:
            try:
                return self.send_photo(chat_id, image_url, text, buttons)
            except TelegramError:
                pass  # image refusée par Telegram : on retombe sur le texte
        return self.send_text(chat_id, text, buttons, preview_url=image_url)

    def answer_callback(self, callback_id, text=""):
        try:
            return self.call("answerCallbackQuery", callback_query_id=callback_id, text=text[:200])
        except TelegramError:
            return None  # callback trop ancien (> quelques minutes) : sans gravité


def esc(value) -> str:
    return html.escape(str(value), quote=False) if value is not None else ""


def visible_len(text: str) -> int:
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))
