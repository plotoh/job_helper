from __future__ import annotations

import json
import logging
import urllib.request
from dataclasses import dataclass

from app.config import settings

logger = logging.getLogger(__name__)


@dataclass
class NotifyResult:
    sent: bool
    reason: str


class TelegramNotifier:
    """Minimal Telegram notifier (issue #14).

    No-op when alerts/token/chat are not configured.
    """

    def __init__(self, *, token: str | None = None, chat_id: str | None = None, enabled: bool | None = None):
        self.token = (token if token is not None else settings.TELEGRAM_BOT_TOKEN) or ""
        self.chat_id = (chat_id if chat_id is not None else settings.TELEGRAM_CHAT_ID) or ""
        self.enabled = settings.ALERTS_ENABLED if enabled is None else bool(enabled)

    def is_configured(self) -> bool:
        return bool(self.enabled and self.token and self.chat_id)

    async def send_message(self, text: str) -> NotifyResult:
        if not self.enabled:
            return NotifyResult(False, "alerts_disabled")
        if not self.token or not self.chat_id:
            return NotifyResult(False, "not_configured")

        payload = json.dumps({"chat_id": self.chat_id, "text": text}).encode("utf-8")
        req = urllib.request.Request(
            f"https://api.telegram.org/bot{self.token}/sendMessage",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        def _do() -> None:
            with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 - configured Telegram endpoint
                resp.read()

        try:
            import asyncio

            await asyncio.to_thread(_do)
            return NotifyResult(True, "sent")
        except Exception as e:
            logger.warning("Telegram notify failed: %s", e)
            return NotifyResult(False, f"error:{type(e).__name__}")
