"""In-memory test doubles for the storage, notifier, and price-source protocols.

Everything here is offline and framework-free so the unit suite never needs
Firestore, network access, or credentials.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from ps5_monitor.models import (
    AlertDecision,
    AlertStatus,
    NotificationResult,
    Offer,
    PriceStats,
    Product,
    RunSummary,
    Source,
    Store,
    stats_key,
    utcnow,
)


class InMemoryPriceStore:
    """Dependency-free stand-in for the Firestore repository.

    The constructor mirrors the seed data. ``heartbeat_hours`` controls the history
    dedup window so tests can exercise the heartbeat rule without touching Firestore.
    """

    def __init__(
        self,
        products: Sequence[Product],
        stores: Sequence[Store],
        sources: Sequence[Source],
        *,
        heartbeat_hours: int = 24,
    ) -> None:
        self.products = list(products)
        self.stores = list(stores)
        self.sources = list(sources)
        self.heartbeat_hours = heartbeat_hours
        self.history: list[Offer] = []
        self.stats: dict[str, PriceStats] = {}
        self.runs: dict[str, dict[str, Any]] = {}
        self.alerts: list[dict[str, Any]] = []
        self.source_status: dict[str, dict[str, Any]] = {}
        self._history_by_key: dict[str, list[Offer]] = {}

    def list_products(self) -> list[Product]:
        return list(self.products)

    def list_stores(self) -> list[Store]:
        return list(self.stores)

    def list_sources(self) -> list[Source]:
        return list(self.sources)

    def get_stats(self, product_id: str, store_id: str) -> PriceStats:
        """Return a copy of the stored stats, or empty stats when nothing was saved."""
        existing = self.stats.get(stats_key(product_id, store_id))
        if existing is None:
            return PriceStats(product_id=product_id, store_id=store_id)
        return replace(existing)

    def record_offer(self, offer: Offer) -> bool:
        """Persist an offer following the history dedup rule.

        A record is written when the price changed, the availability changed, or the
        heartbeat interval elapsed since the last persisted observation. Returns True
        when a new history entry was written.
        """
        key = stats_key(offer.product_id, offer.store_id)
        entries = self._history_by_key.setdefault(key, [])
        if entries:
            last = entries[-1]
            changed = last.price_clp != offer.price_clp or last.availability != offer.availability
            heartbeat_due = offer.observed_at - last.observed_at >= timedelta(
                hours=self.heartbeat_hours
            )
            if not changed and not heartbeat_due:
                return False
        entries.append(offer)
        self.history.append(offer)
        return True

    def save_stats(self, stats: PriceStats) -> None:
        self.stats[stats_key(stats.product_id, stats.store_id)] = replace(stats)

    def update_source_status(
        self,
        source_id: str,
        *,
        ok: bool,
        at: datetime,
        error: str | None = None,
        price_clp: int | None = None,
    ) -> None:
        """Record the latest fetch outcome, mirroring the Firestore merge semantics."""
        status = self.source_status.setdefault(
            source_id,
            {
                "last_run_at": None,
                "last_success_at": None,
                "last_error": None,
                "consecutive_failures": 0,
                "last_price_clp": None,
            },
        )
        status["last_run_at"] = at
        if ok:
            status["last_success_at"] = at
            status["last_error"] = None
            status["consecutive_failures"] = 0
        else:
            status["last_error"] = error
            status["consecutive_failures"] += 1
        if price_clp is not None:
            status["last_price_clp"] = price_clp

    def start_run(self, run_id: str, started_at: datetime) -> None:
        self.runs[run_id] = {
            "run_id": run_id,
            "started_at": started_at,
            "finished_at": None,
            "status": "running",
            "products": 0,
            "sources_total": 0,
            "sources_ok": 0,
            "sources_failed": 0,
            "offers_persisted": 0,
            "alerts_sent": 0,
            "alerts_failed": 0,
            "errors": [],
        }

    def finish_run(self, summary: RunSummary) -> None:
        self.runs[summary.run_id] = {
            "run_id": summary.run_id,
            "started_at": summary.started_at,
            "finished_at": summary.finished_at,
            "status": summary.status,
            "products": summary.products,
            "sources_total": summary.sources_total,
            "sources_ok": summary.sources_ok,
            "sources_failed": summary.sources_failed,
            "offers_persisted": summary.offers_persisted,
            "alerts_sent": summary.alerts_sent,
            "alerts_failed": summary.alerts_failed,
            "errors": list(summary.errors),
            "alerts_detected": summary.alerts_detected,
            "dry_run": summary.dry_run,
        }

    def record_alert(
        self,
        decision: AlertDecision,
        channel: str,
        status: AlertStatus,
        error: str | None = None,
    ) -> str:
        """Append an alert record and return its generated id."""
        alert_id = f"alert-{len(self.alerts) + 1:04d}"
        self.alerts.append(
            {
                "alert_id": alert_id,
                "product_id": decision.product.id,
                "store_id": decision.offer.store_id,
                "reason": decision.reason,
                "price_clp": decision.offer.price_clp,
                "target_price_clp": decision.product.target_price_clp,
                "savings_clp": decision.savings_clp,
                "savings_pct": decision.savings_pct,
                "is_new_low": decision.is_new_low,
                "channel": channel,
                "status": status,
                "error": error,
                "url": decision.offer.url,
                "created_at": utcnow(),
            }
        )
        return alert_id


class RecordingNotifier:
    """Notifier double that records every message it sends."""

    def __init__(self, channel: str = "recording") -> None:
        self.channel = channel
        self.messages: list[str] = []

    def send(self, text: str) -> NotificationResult:
        self.messages.append(text)
        return NotificationResult(ok=True, channel=self.channel)


class FailingNotifier:
    """Notifier double that always reports a delivery failure."""

    def __init__(self, channel: str = "failing", detail: str = "boom") -> None:
        self.channel = channel
        self.detail = detail
        self.messages: list[str] = []

    def send(self, text: str) -> NotificationResult:
        self.messages.append(text)
        return NotificationResult(ok=False, channel=self.channel, detail=self.detail)


class FakeAdapter:
    """Price-source adapter double: returns a fixed offer or raises a fixed error."""

    def __init__(
        self,
        offer: Offer | None = None,
        *,
        name: str = "fake",
        error: Exception | str | None = None,
    ) -> None:
        self.name = name
        self.offer = offer
        self.error = error
        self.calls: list[Source] = []

    def fetch(self, source: Source, client: Any) -> Offer:
        self.calls.append(source)
        if self.error is not None:
            if isinstance(self.error, Exception):
                raise self.error
            raise RuntimeError(self.error)
        if self.offer is None:
            raise AssertionError("FakeAdapter requires either an offer or an error")
        return self.offer
