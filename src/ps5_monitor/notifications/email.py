"""Email notifier built on the standard library SMTP client."""

from __future__ import annotations

import smtplib
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any

from ps5_monitor.models import NotificationResult


@dataclass
class EmailNotifier:
    """Deliver messages through an SMTP server (Gmail, Resend, etc.)."""

    smtp_host: str
    email_to: str
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    email_from: str | None = None
    use_tls: bool = True
    timeout: float = 20.0
    channel: str = "email"

    def send(self, text: str) -> NotificationResult:
        sender = self.email_from or self.smtp_user or "ps5-price-monitor-chile"
        try:
            with smtplib.SMTP(self.smtp_host, self.smtp_port, timeout=self.timeout) as server:
                if self.use_tls:
                    server.starttls()
                if self.smtp_user and self.smtp_password:
                    server.login(self.smtp_user, self.smtp_password)
                message = EmailMessage()
                message["From"] = sender
                message["To"] = self.email_to
                message["Subject"] = "PS5 Price Monitor Chile"
                message.set_content(text, subtype="html")
                server.send_message(message)
            return NotificationResult(ok=True, channel=self.channel)
        except Exception as exc:  # noqa: BLE001 - notifier must never raise
            return NotificationResult(
                ok=False,
                channel=self.channel,
                detail=f"{type(exc).__name__}: {exc}",
            )

    def close(self) -> None:
        return None