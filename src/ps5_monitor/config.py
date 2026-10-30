"""Environment-driven configuration.

``Settings.from_env`` is pure and testable: it never reads module-level state.
``Settings.load`` is the only entry point that touches ``.env`` files.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_DEFAULT_USER_AGENT = (
    "ps5-price-monitor-chile/0.1 (+https://github.com/nickname213/ps5-price-monitor-chile)"
)


class ConfigError(ValueError):
    """Raised when an environment variable is missing or has an invalid value."""


def _read(env: Mapping[str, str], key: str) -> str | None:
    """Return a stripped value, treating missing and blank values as absent."""
    raw = env.get(key)
    if raw is None:
        return None
    value = raw.strip()
    return value or None


def _read_str(env: Mapping[str, str], key: str, default: str) -> str:
    value = _read(env, key)
    return default if value is None else value


def _read_optional_str(env: Mapping[str, str], key: str) -> str | None:
    return _read(env, key)


def _read_int(env: Mapping[str, str], key: str, default: int) -> int:
    value = _read(env, key)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise ConfigError(f"{key} must be an integer, got {value!r}") from exc


def _read_float(env: Mapping[str, str], key: str, default: float) -> float:
    value = _read(env, key)
    if value is None:
        return default
    try:
        parsed = float(value)
    except ValueError as exc:
        raise ConfigError(f"{key} must be a number, got {value!r}") from exc
    if not math.isfinite(parsed):
        raise ConfigError(f"{key} must be a finite number, got {value!r}")
    return parsed


def _read_bool(env: Mapping[str, str], key: str, default: bool) -> bool:
    value = _read(env, key)
    if value is None:
        return default
    normalized = value.lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise ConfigError(f"{key} must be a boolean (true/false), got {value!r}")


@dataclass(frozen=True)
class Settings:
    """Runtime configuration resolved from environment variables."""

    firebase_credentials_path: str | None = None
    firebase_project_id: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    # Email (SMTP) notifications
    email_to: str | None = None
    email_from: str | None = None
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_user: str | None = None
    smtp_password: str | None = None
    # SMS (Twilio) notifications
    sms_to: str | None = None
    twilio_account_sid: str | None = None
    twilio_auth_token: str | None = None
    twilio_from_number: str | None = None
    sources_config_path: str = "config/sources.yaml"
    alert_cooldown_hours: int = 24
    drop_alert_pct: float = 0.0
    min_repeat_delta_clp: int = 1000
    history_heartbeat_hours: int = 24
    http_timeout_seconds: float = 20.0
    request_delay_seconds: float = 0.5
    http_user_agent: str = _DEFAULT_USER_AGENT
    log_level: str = "INFO"
    dry_run: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        """Build settings from a mapping (``os.environ`` by default) without side effects."""
        source = os.environ if env is None else env
        settings = cls(
            firebase_credentials_path=_read_optional_str(source, "FIREBASE_CREDENTIALS_PATH"),
            firebase_project_id=_read_optional_str(source, "FIREBASE_PROJECT_ID"),
            telegram_bot_token=_read_optional_str(source, "TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=_read_optional_str(source, "TELEGRAM_CHAT_ID"),
            email_to=_read_optional_str(source, "EMAIL_TO"),
            email_from=_read_optional_str(source, "EMAIL_FROM"),
            smtp_host=_read_optional_str(source, "SMTP_HOST"),
            smtp_port=_read_int(source, "SMTP_PORT", 587),
            smtp_user=_read_optional_str(source, "SMTP_USER"),
            smtp_password=_read_optional_str(source, "SMTP_PASSWORD"),
            sms_to=_read_optional_str(source, "SMS_TO"),
            twilio_account_sid=_read_optional_str(source, "TWILIO_ACCOUNT_SID"),
            twilio_auth_token=_read_optional_str(source, "TWILIO_AUTH_TOKEN"),
            twilio_from_number=_read_optional_str(source, "TWILIO_FROM_NUMBER"),
            sources_config_path=_read_str(source, "SOURCES_CONFIG_PATH", "config/sources.yaml"),
            alert_cooldown_hours=_read_int(source, "ALERT_COOLDOWN_HOURS", 24),
            drop_alert_pct=_read_float(source, "DROP_ALERT_PCT", 0.0),
            min_repeat_delta_clp=_read_int(source, "MIN_REPEAT_DELTA_CLP", 1000),
            history_heartbeat_hours=_read_int(source, "HISTORY_HEARTBEAT_HOURS", 24),
            http_timeout_seconds=_read_float(source, "HTTP_TIMEOUT_SECONDS", 20.0),
            request_delay_seconds=_read_float(source, "REQUEST_DELAY_SECONDS", 0.5),
            http_user_agent=_read_str(source, "HTTP_USER_AGENT", _DEFAULT_USER_AGENT),
            log_level=_read_str(source, "LOG_LEVEL", "INFO"),
            dry_run=_read_bool(source, "DRY_RUN", False),
        )
        settings._validate()
        return settings

    @classmethod
    def load(cls, dotenv_path: str = ".env") -> Settings:
        """Load ``dotenv_path`` when it exists, then read ``os.environ``.

        Existing environment variables take precedence over the file, which keeps
        scheduled-task overrides working.
        """
        if Path(dotenv_path).is_file():
            load_dotenv(dotenv_path, override=False)
        return cls.from_env(os.environ)

    def require_telegram(self) -> tuple[str, str]:
        """Return ``(bot_token, chat_id)`` or raise an actionable ``ConfigError``."""
        token = self.telegram_bot_token
        chat_id = self.telegram_chat_id
        if not token or not chat_id:
            missing = [
                name
                for name, value in (("TELEGRAM_BOT_TOKEN", token), ("TELEGRAM_CHAT_ID", chat_id))
                if not value
            ]
            raise ConfigError(
                "Telegram notifications are not configured; missing "
                f"{', '.join(missing)}. Set them in .env (see .env.example) or in the "
                "environment before sending alerts."
            )
        return token, chat_id

    def resolve_credentials_path(self) -> str | None:
        """Return the explicit credentials path, else ``GOOGLE_APPLICATION_CREDENTIALS``."""
        if self.firebase_credentials_path:
            return self.firebase_credentials_path
        fallback = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        if fallback is None:
            return None
        return fallback.strip() or None

    def _validate(self) -> None:
        if self.alert_cooldown_hours < 0:
            raise ConfigError("ALERT_COOLDOWN_HOURS must be >= 0")
        if self.drop_alert_pct < 0:
            raise ConfigError("DROP_ALERT_PCT must be >= 0")
        if self.min_repeat_delta_clp < 0:
            raise ConfigError("MIN_REPEAT_DELTA_CLP must be >= 0")
        if self.history_heartbeat_hours < 0:
            raise ConfigError("HISTORY_HEARTBEAT_HOURS must be >= 0")
        if self.http_timeout_seconds <= 0:
            raise ConfigError("HTTP_TIMEOUT_SECONDS must be > 0")
        if self.request_delay_seconds < 0:
            raise ConfigError("REQUEST_DELAY_SECONDS must be >= 0")
        if self.smtp_port <= 0:
            raise ConfigError("SMTP_PORT must be > 0")
