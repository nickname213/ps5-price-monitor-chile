"""Telegram Bot API notifier.

Messages are rendered as Telegram HTML by ``alert_service``. The bot token is only
ever used to build the request URL and is redacted from every returned diagnostic so
it cannot leak into logs or alert records.
"""

from __future__ import annotations

import httpx

from ps5_monitor.models import NotificationResult

_TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"
_MAX_BODY_PREVIEW = 200


class TelegramNotifier:
    """Deliver HTML messages through the Telegram Bot API."""

    channel = "telegram"

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = 20.0,
    ) -> None:
        self._bot_token = bot_token
        self._chat_id = chat_id
        self._client = client
        self._timeout = timeout

    def _get_client(self) -> httpx.Client:
        """Return the injected client or lazily create the owned one."""
        if self._client is None:
            self._client = httpx.Client(timeout=self._timeout)
        return self._client

    def _redact(self, detail: str) -> str:
        """Remove the bot token from diagnostic text."""
        if not self._bot_token:
            return detail
        return detail.replace(self._bot_token, "[redacted]")

    def send(self, text: str) -> NotificationResult:
        """Post ``text`` to the configured chat using HTML parse mode."""
        payload = {
            "chat_id": self._chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        }
        url = _TELEGRAM_API.format(token=self._bot_token)
        try:
            response = self._get_client().post(url, json=payload)
        except httpx.HTTPError as exc:
            detail = self._redact(f"{type(exc).__name__}: {exc}")
            return NotificationResult(ok=False, channel=self.channel, detail=detail)
        if not 200 <= response.status_code < 300:
            preview = response.text[:_MAX_BODY_PREVIEW]
            detail = self._redact(f"HTTP {response.status_code}: {preview}")
            return NotificationResult(ok=False, channel=self.channel, detail=detail)
        return NotificationResult(ok=True, channel=self.channel)

    def close(self) -> None:
        """Close the underlying HTTP client, when one exists."""
        if self._client is not None:
            self._client.close()
