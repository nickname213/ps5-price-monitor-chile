"""Twilio SMS notifier.

SMS is a secondary channel: messages are truncated to the 320 characters the Twilio
API accepts for a single segment. The auth token is redacted from every returned
diagnostic so it cannot leak into logs or alert records.
"""

from __future__ import annotations

import httpx

from ps5_monitor.models import NotificationResult

_TWILIO_API = "https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"
_MAX_BODY_CHARS = 320
_MAX_BODY_PREVIEW = 200


class TwilioSmsNotifier:
    """Deliver short text messages through Twilio's REST API."""

    channel = "sms"

    def __init__(
        self,
        account_sid: str,
        auth_token: str,
        from_number: str,
        to_number: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = 20.0,
    ) -> None:
        self._account_sid = account_sid
        self._auth_token = auth_token
        self._from_number = from_number
        self._to_number = to_number
        self._client = client
        self._timeout = timeout

    def _get_client(self) -> httpx.Client:
        """Return the injected client or lazily create the owned one."""
        if self._client is None:
            self._client = httpx.Client(timeout=self._timeout)
        return self._client

    def _redact(self, detail: str) -> str:
        """Remove the auth token from diagnostic text."""
        if not self._auth_token:
            return detail
        return detail.replace(self._auth_token, "[redacted]")

    def send(self, text: str) -> NotificationResult:
        """Post the first 320 characters of ``text`` as one SMS message."""
        url = _TWILIO_API.format(sid=self._account_sid)
        data = {
            "From": self._from_number,
            "To": self._to_number,
            "Body": text[:_MAX_BODY_CHARS],
        }
        try:
            response = self._get_client().post(
                url,
                data=data,
                auth=(self._account_sid, self._auth_token),
            )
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
