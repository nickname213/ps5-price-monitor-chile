"""Offline tests for the SMTP email notifier."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from ps5_monitor.notifications.email import EmailNotifier
from ps5_monitor.models import NotificationResult


def test_send_success_calls_smtp_with_tls_and_login() -> None:
    notifier = EmailNotifier(
        smtp_host="smtp.example.com",
        email_to="to@example.com",
        smtp_port=587,
        smtp_user="user@example.com",
        smtp_password="secret",
        email_from="from@example.com",
    )
    fake_server = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = fake_server
    cm.__exit__.return_value = False
    with patch("smtplib.SMTP", return_value=cm) as smtp_cls:
        result = notifier.send("<b>hello</b>")
    assert result == NotificationResult(ok=True, channel="email")
    smtp_cls.assert_called_once_with("smtp.example.com", 587, timeout=20.0)
    fake_server.starttls.assert_called_once()
    fake_server.login.assert_called_once_with("user@example.com", "secret")
    fake_server.send_message.assert_called_once()
    sent = fake_server.send_message.call_args.args[0]
    assert sent["To"] == "to@example.com"
    assert sent["From"] == "from@example.com"
    assert sent["Subject"] == "PS5 Price Monitor Chile"
    assert "<b>hello</b>" in sent.get_content()


def test_send_without_credentials_skips_login_and_tls() -> None:
    notifier = EmailNotifier(
        smtp_host="smtp.example.com",
        email_to="to@example.com",
        use_tls=False,
    )
    fake_server = MagicMock()
    cm = MagicMock()
    cm.__enter__.return_value = fake_server
    cm.__exit__.return_value = False
    with patch("smtplib.SMTP", return_value=cm):
        result = notifier.send("plain text")
    assert result.ok is True
    fake_server.starttls.assert_not_called()
    fake_server.login.assert_not_called()


def test_send_failure_returns_error_detail() -> None:
    notifier = EmailNotifier(smtp_host="smtp.example.com", email_to="to@example.com")
    fake_server = MagicMock()
    fake_server.__enter__.return_value = fake_server
    fake_server.__exit__.return_value = False
    fake_server.send_message.side_effect = RuntimeError("boom")
    cm = MagicMock()
    cm.__enter__.return_value = fake_server
    cm.__exit__.return_value = False
    with patch("smtplib.SMTP", return_value=cm):
        result = notifier.send("hi")
    assert result.ok is False
    assert result.channel == "email"
    assert "RuntimeError" in (result.detail or "")
    assert "boom" in (result.detail or "")