"""Notification channels and settings-driven notifier selection.

The monitor only depends on the small ``Notifier`` protocol: a ``channel`` name and
``send(text) -> NotificationResult``. HTTP details stay inside the concrete channels,
and ``build_notifier`` maps runtime settings to the configured set of channels without
ever logging credentials.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from ps5_monitor.config import Settings
from ps5_monitor.models import NotificationResult
from ps5_monitor.notifications.email import EmailNotifier
from ps5_monitor.notifications.sms import TwilioSmsNotifier
from ps5_monitor.notifications.telegram import TelegramNotifier

__all__ = [
    "EmailNotifier",
    "MultiNotifier",
    "Notifier",
    "NullNotifier",
    "TelegramNotifier",
    "TwilioSmsNotifier",
    "build_email_notifier",
    "build_notifier",
]


@runtime_checkable
class Notifier(Protocol):
    """Delivery contract shared by every notification channel."""

    channel: str

    def send(self, text: str) -> NotificationResult: ...


class NullNotifier:
    """No-op notifier used for dry runs and unconfigured environments."""

    channel = "none"

    def send(self, text: str) -> NotificationResult:
        """Report success without delivering anything."""
        return NotificationResult(ok=True, channel=self.channel, detail="dry-run")

    def close(self) -> None:
        """Release resources; the null notifier owns none."""
        return None


class MultiNotifier:
    """Fan out one message to several channels and aggregate the outcomes."""

    def __init__(self, notifiers: Sequence[Notifier]) -> None:
        self._notifiers = list(notifiers)
        self.channel = "+".join(notifier.channel for notifier in self._notifiers)

    def send(self, text: str) -> NotificationResult:
        """Send ``text`` to every child and join the failure details."""
        results = [notifier.send(text) for notifier in self._notifiers]
        failures = [
            result.detail for result in results if not result.ok and result.detail
        ]
        return NotificationResult(
            ok=all(result.ok for result in results),
            channel=self.channel,
            detail="; ".join(failures) or None,
        )

    def close(self) -> None:
        """Close every child that owns resources."""
        for notifier in self._notifiers:
            close = getattr(notifier, "close", None)
            if callable(close):
                close()


def _setting_text(settings: Settings, name: str) -> str | None:
    """Return a non-blank string setting, treating missing values as absent.

    Twilio settings are not declared on ``Settings`` yet, so they are read
    defensively instead of importing names that may not exist.
    """
    value = getattr(settings, name, None)
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def build_email_notifier(settings: Settings) -> EmailNotifier | None:
    """Return an email notifier when SMTP is configured, else None."""
    smtp_host = _setting_text(settings, "smtp_host")
    email_to = _setting_text(settings, "email_to")
    if not (smtp_host and email_to):
        return None
    return EmailNotifier(
        smtp_host=smtp_host,
        email_to=email_to,
        smtp_port=getattr(settings, "smtp_port", 587) or 587,
        smtp_user=_setting_text(settings, "smtp_user"),
        smtp_password=_setting_text(settings, "smtp_password"),
        email_from=_setting_text(settings, "email_from"),
    )
def build_notifier(settings: Settings) -> Notifier:
    """Return the notifier matching ``settings``.

    Telegram is used when both the bot token and the chat id are present. Twilio SMS
    is added when all four Twilio values exist on the settings object. With nothing
    configured (or during a dry run) the null notifier keeps the pipeline side-effect
    free.
    """
    if settings.dry_run:
        return NullNotifier()

    notifiers: list[Notifier] = []
    token = _setting_text(settings, "telegram_bot_token")
    chat_id = _setting_text(settings, "telegram_chat_id")
    if token and chat_id:
        notifiers.append(TelegramNotifier(token, chat_id))

    smtp_host = _setting_text(settings, "smtp_host")
    email_to = _setting_text(settings, "email_to")
    if smtp_host and email_to:
        notifiers.append(
            EmailNotifier(
                smtp_host=smtp_host,
                email_to=email_to,
                smtp_port=getattr(settings, "smtp_port", 587) or 587,
                smtp_user=_setting_text(settings, "smtp_user"),
                smtp_password=_setting_text(settings, "smtp_password"),
                email_from=_setting_text(settings, "email_from"),
            )
        )

    account_sid = _setting_text(settings, "twilio_account_sid")
    auth_token = _setting_text(settings, "twilio_auth_token")
    from_number = _setting_text(settings, "twilio_from_number")
    to_number = _setting_text(settings, "sms_to") or _setting_text(settings, "twilio_to_number")
    if account_sid and auth_token and from_number and to_number:
        notifiers.append(
            TwilioSmsNotifier(account_sid, auth_token, from_number, to_number)
        )

    if not notifiers:
        return NullNotifier()
    if len(notifiers) == 1:
        return notifiers[0]
    return MultiNotifier(notifiers)
