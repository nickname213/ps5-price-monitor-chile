"""Offline tests for the notification channels.

Every HTTP call is served by ``httpx.MockTransport``; no test touches the network and
no test needs real Telegram or Twilio credentials.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

from fakes import FailingNotifier, RecordingNotifier
from ps5_monitor.config import Settings
from ps5_monitor.notifications import (
    EmailNotifier,
    MultiNotifier,
    NullNotifier,
    TelegramNotifier,
    TwilioSmsNotifier,
    build_notifier,
)

TELEGRAM_TOKEN = "123456:secret-token"
CHAT_ID = "-100200300"
TWILIO_SID = "AC1234567890"
TWILIO_TOKEN = "twilio-auth-token"
FROM_NUMBER = "+15550001111"
TO_NUMBER = "+15550002222"
TELEGRAM_URL = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
TWILIO_URL = f"https://api.twilio.com/2010-04-01/Accounts/{TWILIO_SID}/Messages.json"


def make_client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    """Return a client whose transport is a deterministic mock."""
    return httpx.Client(transport=httpx.MockTransport(handler))


def form_fields(request: httpx.Request) -> dict[str, list[str]]:
    """Decode a form-urlencoded request body."""
    return parse_qs(request.content.decode("utf-8"))


# --- Telegram ----------------------------------------------------------------


def test_telegram_send_posts_html_message() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    with make_client(handler) as client:
        result = TelegramNotifier(TELEGRAM_TOKEN, CHAT_ID, client=client).send(
            "<b>hola</b>"
        )

    assert result.ok is True
    assert result.channel == "telegram"
    assert result.detail is None

    request = captured[0]
    assert request.method == "POST"
    assert str(request.url) == TELEGRAM_URL
    assert json.loads(request.content) == {
        "chat_id": CHAT_ID,
        "text": "<b>hola</b>",
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }


def test_telegram_error_reports_status_without_leaking_the_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text=f"bad request for bot{TELEGRAM_TOKEN}")

    with make_client(handler) as client:
        result = TelegramNotifier(TELEGRAM_TOKEN, CHAT_ID, client=client).send("hola")

    assert result.ok is False
    assert result.channel == "telegram"
    assert result.detail is not None
    assert "HTTP 400" in result.detail
    assert "bad request" in result.detail
    assert TELEGRAM_TOKEN not in result.detail


def test_telegram_transport_error_is_reported_without_the_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"could not reach bot{TELEGRAM_TOKEN}")

    with make_client(handler) as client:
        result = TelegramNotifier(TELEGRAM_TOKEN, CHAT_ID, client=client).send("hola")

    assert result.ok is False
    assert result.detail is not None
    assert result.detail.startswith("ConnectError: ")
    assert "could not reach" in result.detail
    assert TELEGRAM_TOKEN not in result.detail


# --- Twilio SMS --------------------------------------------------------------


def test_twilio_send_posts_form_fields_with_basic_auth() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(201, json={"sid": "SM123"})

    with make_client(handler) as client:
        notifier = TwilioSmsNotifier(
            TWILIO_SID,
            TWILIO_TOKEN,
            FROM_NUMBER,
            TO_NUMBER,
            client=client,
        )
        result = notifier.send("Alerta PS5")

    assert result.ok is True
    assert result.channel == "sms"
    assert result.detail is None

    request = captured[0]
    assert request.method == "POST"
    assert str(request.url) == TWILIO_URL
    expected_auth = base64.b64encode(
        f"{TWILIO_SID}:{TWILIO_TOKEN}".encode("utf-8")
    ).decode("utf-8")
    assert request.headers["authorization"] == f"Basic {expected_auth}"
    assert form_fields(request) == {
        "From": [FROM_NUMBER],
        "To": [TO_NUMBER],
        "Body": ["Alerta PS5"],
    }


def test_twilio_truncates_the_body_to_320_characters() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(201, json={"sid": "SM123"})

    with make_client(handler) as client:
        notifier = TwilioSmsNotifier(
            TWILIO_SID,
            TWILIO_TOKEN,
            FROM_NUMBER,
            TO_NUMBER,
            client=client,
        )
        result = notifier.send("x" * 400)

    assert result.ok is True
    assert len(form_fields(captured[0])["Body"][0]) == 320


def test_twilio_error_never_echoes_the_auth_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"denied for {TWILIO_TOKEN}")

    with make_client(handler) as client:
        notifier = TwilioSmsNotifier(
            TWILIO_SID,
            TWILIO_TOKEN,
            FROM_NUMBER,
            TO_NUMBER,
            client=client,
        )
        result = notifier.send("hola")

    assert result.ok is False
    assert result.channel == "sms"
    assert result.detail is not None
    assert "HTTP 401" in result.detail
    assert TWILIO_TOKEN not in result.detail


def test_twilio_transport_error_is_reported() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    with make_client(handler) as client:
        notifier = TwilioSmsNotifier(
            TWILIO_SID,
            TWILIO_TOKEN,
            FROM_NUMBER,
            TO_NUMBER,
            client=client,
        )
        result = notifier.send("hola")

    assert result.ok is False
    assert result.detail == "ConnectError: boom"


def test_notifier_close_releases_its_client() -> None:
    client = make_client(lambda request: httpx.Response(200))
    notifier = TelegramNotifier(TELEGRAM_TOKEN, CHAT_ID, client=client)

    notifier.close()

    assert client.is_closed


# --- null and multi-channel notifiers ----------------------------------------


def test_null_notifier_reports_a_dry_run() -> None:
    result = NullNotifier().send("hola")

    assert result.ok is True
    assert result.channel == "none"
    assert result.detail == "dry-run"


def test_multi_notifier_sends_every_child_and_aggregates_channels() -> None:
    telegram = RecordingNotifier("telegram")
    sms = RecordingNotifier("sms")
    notifier = MultiNotifier([telegram, sms])

    result = notifier.send("hola")

    assert result.ok is True
    assert result.channel == "telegram+sms"
    assert result.detail is None
    assert telegram.messages == ["hola"]
    assert sms.messages == ["hola"]


def test_multi_notifier_fails_when_any_child_fails() -> None:
    telegram = RecordingNotifier("telegram")
    sms = FailingNotifier("sms", "sms down")
    notifier = MultiNotifier([telegram, sms])

    result = notifier.send("hola")

    assert result.ok is False
    assert result.channel == "telegram+sms"
    assert result.detail == "sms down"
    assert telegram.messages == ["hola"]


def test_multi_notifier_joins_every_failure_detail() -> None:
    notifier = MultiNotifier(
        [
            FailingNotifier("telegram", "telegram down"),
            FailingNotifier("sms", "sms down"),
        ]
    )

    result = notifier.send("hola")

    assert result.ok is False
    assert result.channel == "telegram+sms"
    assert result.detail == "telegram down; sms down"


# --- settings-driven selection -----------------------------------------------


def test_build_notifier_uses_null_for_dry_run() -> None:
    settings = Settings(
        telegram_bot_token="token",
        telegram_chat_id="chat",
        dry_run=True,
    )

    assert isinstance(build_notifier(settings), NullNotifier)


def test_build_notifier_uses_null_when_nothing_is_configured() -> None:
    assert isinstance(build_notifier(Settings()), NullNotifier)


def test_build_notifier_requires_both_telegram_values() -> None:
    assert isinstance(build_notifier(Settings(telegram_bot_token="token")), NullNotifier)


def test_build_notifier_builds_telegram_when_token_and_chat_are_present() -> None:
    notifier = build_notifier(
        Settings(telegram_bot_token="token", telegram_chat_id="chat")
    )

    assert isinstance(notifier, TelegramNotifier)
    assert notifier.channel == "telegram"


def test_build_notifier_builds_sms_when_only_twilio_is_configured() -> None:
    settings = SimpleNamespace(
        dry_run=False,
        telegram_bot_token=None,
        telegram_chat_id=None,
        twilio_account_sid=TWILIO_SID,
        twilio_auth_token=TWILIO_TOKEN,
        twilio_from_number=FROM_NUMBER,
        twilio_to_number=TO_NUMBER,
    )

    notifier = build_notifier(settings)  # type: ignore[arg-type]

    assert isinstance(notifier, TwilioSmsNotifier)
    assert notifier.channel == "sms"



def test_build_notifier_combines_telegram_and_sms() -> None:
    settings = SimpleNamespace(
        dry_run=False,
        telegram_bot_token="token",
        telegram_chat_id="chat",
        twilio_account_sid=TWILIO_SID,
        twilio_auth_token=TWILIO_TOKEN,
        twilio_from_number=FROM_NUMBER,
        twilio_to_number=TO_NUMBER,
    )

    notifier = build_notifier(settings)  # type: ignore[arg-type]

    assert isinstance(notifier, MultiNotifier)
    assert notifier.channel == "telegram+sms"

def test_build_notifier_builds_email_when_smtp_and_recipient_are_configured() -> None:
    settings = Settings(
        smtp_host="smtp.example.com",
        email_to="to@example.com",
        smtp_port=587,
        smtp_user="user@example.com",
        smtp_password="secret",
        email_from="from@example.com",
    )

    notifier = build_notifier(settings)

    assert isinstance(notifier, EmailNotifier)
    assert notifier.channel == "email"
    assert notifier.email_to == "to@example.com"
    assert notifier.smtp_host == "smtp.example.com"
