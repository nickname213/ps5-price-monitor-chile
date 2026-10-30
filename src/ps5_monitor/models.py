"""Domain models shared by the whole monitor pipeline.

The models are deliberately framework-free: no Firestore, HTTP, or Telegram types
leak into this module so every layer can be tested offline.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping


class Availability(str, Enum):
    """Whether an offer can be purchased right now."""

    IN_STOCK = "in_stock"
    OUT_OF_STOCK = "out_of_stock"
    UNKNOWN = "unknown"


class Edition(str, Enum):
    """Console edition. Prices are only comparable within the same edition."""

    STANDARD = "standard"  # PS5 Slim with disc drive
    DIGITAL = "digital"  # PS5 Slim Digital Edition
    PRO = "pro"  # PS5 Pro


class AlertReason(str, Enum):
    """Why an alert was (or was not) produced."""

    TARGET_REACHED = "target_reached"
    PRICE_DROP = "price_drop"
    BACK_IN_STOCK = "back_in_stock"
    NO_ALERT = "no_alert"


class AlertStatus(str, Enum):
    """Delivery outcome of an alert."""

    SENT = "sent"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class Product:
    """A console model being tracked."""

    id: str
    name: str
    edition: Edition
    target_price_clp: int
    active: bool = True


@dataclass(frozen=True, slots=True)
class Store:
    """A retailer that sells the tracked products."""

    id: str
    name: str
    base_url: str = ""
    enabled: bool = True


@dataclass(frozen=True, slots=True)
class Source:
    """A concrete place to fetch a price for one product from one store."""

    id: str
    store_id: str
    store_name: str
    product_id: str
    adapter: str  # "mercadolibre" | "html_product" | "jsonld_listing"
    url: str
    enabled: bool = True
    options: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Offer:
    """A single price observation for a product in a store."""

    product_id: str
    source_id: str
    store_id: str
    store_name: str
    price_clp: int  # integer CLP, never float
    availability: Availability
    url: str
    observed_at: datetime  # timezone-aware UTC
    title: str | None = None
    raw_price: str | None = None
    currency: str = "CLP"


@dataclass(frozen=True, slots=True)
class SourceResult:
    """Outcome of fetching one source, keeping failures isolated from the run."""

    source: Source
    offer: Offer | None = None
    error: str | None = None
    duration_ms: int = 0

    @property
    def ok(self) -> bool:
        """Return True when the source produced an offer and no error."""
        return self.offer is not None and self.error is None


@dataclass(slots=True)
class PriceStats:
    """Per (product, store) state used for alert deduplication and history rules."""

    product_id: str
    store_id: str
    last_price_clp: int | None = None
    previous_price_clp: int | None = None
    last_availability: Availability | None = None
    last_observed_at: datetime | None = None
    lowest_price_clp: int | None = None
    lowest_price_at: datetime | None = None
    last_alert_at: datetime | None = None
    last_alert_price_clp: int | None = None


@dataclass(frozen=True, slots=True)
class AlertDecision:
    """The result of evaluating an offer against the alert policy."""

    should_notify: bool
    reason: AlertReason
    product: Product
    offer: Offer
    savings_clp: int
    savings_pct: float
    drop_pct: float | None
    is_new_low: bool
    suppressed_reason: str | None = None


@dataclass(frozen=True, slots=True)
class NotificationResult:
    """Outcome of delivering one message through a notifier channel."""

    ok: bool
    channel: str
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class RunSummary:
    """Aggregated outcome of one monitor run."""

    run_id: str
    started_at: datetime
    finished_at: datetime
    status: str  # "ok" | "partial" | "failed"
    products: int
    sources_total: int
    sources_ok: int
    sources_failed: int
    offers_persisted: int
    alerts_sent: int
    alerts_failed: int
    errors: tuple[str, ...] = ()
    alerts_detected: int = 0
    dry_run: bool = False


def stats_key(product_id: str, store_id: str) -> str:
    """Return the composite key used for the ``price_stats`` documents."""
    return f"{product_id}__{store_id}"


def utcnow() -> datetime:
    """Return the current time as a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)
