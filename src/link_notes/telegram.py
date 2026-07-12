from __future__ import annotations

import urllib.parse
import urllib.request

from .config import TelegramConfig


class TelegramNotifier:
    def __init__(self, config: TelegramConfig):
        self.config = config

    def send(self, text: str) -> None:
        if not self.config.enabled:
            return
        if not self.config.bot_token or not self.config.chat_id:
            return
        data = urllib.parse.urlencode(
            {
                "chat_id": self.config.chat_id,
                "text": text[:3900],
                "disable_web_page_preview": "true",
            }
        ).encode("utf-8")
        url = f"https://api.telegram.org/bot{self.config.bot_token}/sendMessage"
        req = urllib.request.Request(url, data=data, method="POST")
        with urllib.request.urlopen(req, timeout=30):
            pass
