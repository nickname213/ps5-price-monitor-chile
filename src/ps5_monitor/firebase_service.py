"""Firestore-backed persistence for the monitor pipeline.

``firebase_admin`` is imported lazily inside :meth:`FirestorePriceStore.from_settings`,
so importing this module never requires the package or Google credentials. The unit
tests use an in-memory fake or a ``MagicMock`` client and stay fully offline.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol, runtime_checkable

from ps5_monitor.config import Settings
from ps5_monitor.models import (
    AlertDecision,
    AlertStatus,
    Availability,
    Edition,
    Offer,
    PriceStats,
    Product,
    RunSummary,
    Source,
    Store,
    stats_key,
    utcnow,
)

PRODUCTS = "products"
STORES = "stores"
SOURCES = "sources"
PRICE_HISTORY = "price_history"
PRICE_STATS = "price_stats"
ALERTS = "alerts"
RUNS = "runs"
SOURCE_STATUS = "source_status"


@runtime_checkable
class PriceStore(Protocol):
    """Storage contract used by the monitor orchestration."""

    def list_products(self) -> list[Product]: ...

    def list_stores(self) -> list[Store]: ...

    def list_sources(self) -> list[Source]: ...

    def get_stats(self, product_id: str, store_id: str) -> PriceStats: ...

    def record_offer(self, offer: Offer) -> bool: ...

    def save_stats(self, stats: PriceStats) -> None: ...

    def update_source_status(
        self,
        source_id: str,
        *,
        ok: bool,
        at: datetime,
        error: str | None = None,
        price_clp: int | None = None,
    ) -> None: ...

    def start_run(self, run_id: str, started_at: datetime) -> None: ...

    def finish_run(self, summary: RunSummary) -> None: ...

    def record_alert(
        self,
        decision: AlertDecision,
        channel: str,
        status: AlertStatus,
        error: str | None = None,
    ) -> str: ...


# --- pure helpers -----------------------------------------------------------


def _as_utc(value: datetime) -> datetime:
    """Return ``value`` as a timezone-aware UTC datetime, assuming UTC when naive."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _as_str(value: Any, default: str = "") -> str:
    """Return ``value`` when it is a string, else ``default``."""
    return value if isinstance(value, str) else default


def _as_bool(value: Any, default: bool) -> bool:
    """Return ``value`` when it is a bool, else ``default``."""
    return value if isinstance(value, bool) else default


def _as_int(value: Any, default: int = 0) -> int:
    """Return ``value`` when it is a non-bool integer, else ``default``."""
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value


def _as_optional_int(value: Any) -> int | None:
    """Return ``value`` when it is a non-bool integer, else ``None``."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _as_optional_datetime(value: Any) -> datetime | None:
    """Return ``value`` when it is a datetime, else ``None``."""
    return value if isinstance(value, datetime) else None


def _int_price(value: int, label: str) -> int:
    """Reject non-integer CLP amounts so float prices can never reach Firestore."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be an integer CLP amount, got {value!r}")
    return value


def _edition_from(value: Any) -> Edition:
    """Parse a stored edition, falling back to ``Edition.STANDARD`` when unknown."""
    if isinstance(value, Edition):
        return value
    try:
        return Edition(str(value))
    except ValueError:
        return Edition.STANDARD


def _availability_from(value: Any, *, default: Availability) -> Availability:
    """Parse a stored availability, falling back to ``default`` when unknown."""
    if isinstance(value, Availability):
        return value
    try:
        return Availability(str(value))
    except ValueError:
        return Availability.UNKNOWN


def _optional_availability_from(value: Any) -> Availability | None:
    """Parse an optional stored availability, keeping ``None`` when absent."""
    if value is None:
        return None
    return _availability_from(value, default=Availability.UNKNOWN)


def _options_from(value: Any) -> dict[str, Any]:
    """Copy a stored options mapping into a plain dict."""
    if isinstance(value, Mapping):
        return dict(value)
    return {}


# --- document mappers -------------------------------------------------------


def product_to_doc(product: Product) -> dict[str, Any]:
    """Map a :class:`Product` to its Firestore document payload (id excluded)."""
    return {
        "name": product.name,
        "edition": product.edition.value,
        "target_price_clp": _int_price(product.target_price_clp, "target_price_clp"),
        "active": product.active,
    }


def product_from_doc(doc_id: str, data: Mapping[str, Any]) -> Product:
    """Build a :class:`Product` from a Firestore document, tolerating old docs."""
    data = data or {}
    return Product(
        id=doc_id,
        name=_as_str(data.get("name")),
        edition=_edition_from(data.get("edition")),
        target_price_clp=_as_int(data.get("target_price_clp")),
        active=_as_bool(data.get("active"), True),
    )


def store_to_doc(store: Store) -> dict[str, Any]:
    """Map a :class:`Store` to its Firestore document payload (id excluded)."""
    return {
        "name": store.name,
        "base_url": store.base_url,
        "enabled": store.enabled,
    }


def store_from_doc(doc_id: str, data: Mapping[str, Any]) -> Store:
    """Build a :class:`Store` from a Firestore document, tolerating old docs."""
    data = data or {}
    return Store(
        id=doc_id,
        name=_as_str(data.get("name")),
        base_url=_as_str(data.get("base_url")),
        enabled=_as_bool(data.get("enabled"), True),
    )


def source_to_doc(source: Source) -> dict[str, Any]:
    """Map a :class:`Source` to its Firestore document payload (id excluded).

    ``store_name`` is denormalized so ``list_sources`` can build complete sources
    without joining the ``stores`` collection on every run.
    """
    return {
        "store_id": source.store_id,
        "store_name": source.store_name,
        "product_id": source.product_id,
        "adapter": source.adapter,
        "url": source.url,
        "enabled": source.enabled,
        "options": dict(source.options),
    }


def source_from_doc(doc_id: str, data: Mapping[str, Any]) -> Source:
    """Build a :class:`Source` from a Firestore document, tolerating old docs."""
    data = data or {}
    return Source(
        id=doc_id,
        store_id=_as_str(data.get("store_id")),
        store_name=_as_str(data.get("store_name")),
        product_id=_as_str(data.get("product_id")),
        adapter=_as_str(data.get("adapter")),
        url=_as_str(data.get("url")),
        enabled=_as_bool(data.get("enabled"), True),
        options=_options_from(data.get("options")),
    )


def offer_to_doc(offer: Offer) -> dict[str, Any]:
    """Map an :class:`Offer` to its ``price_history`` document payload."""
    return {
        "product_id": offer.product_id,
        "store_id": offer.store_id,
        "source_id": offer.source_id,
        "price_clp": _int_price(offer.price_clp, "price_clp"),
        "raw_price": offer.raw_price,
        "currency": offer.currency,
        "availability": offer.availability.value,
        "url": offer.url,
        "title": offer.title,
        "observed_at": _as_utc(offer.observed_at),
    }


def stats_to_doc(stats: PriceStats) -> dict[str, Any]:
    """Map :class:`PriceStats` to Firestore, omitting ``None`` fields.

    Omitting absent values matters because every save uses ``set(merge=True)``: a
    stored ``None`` would erase a previously recorded value.
    """
    doc: dict[str, Any] = {}
    if stats.last_price_clp is not None:
        doc["last_price_clp"] = _int_price(stats.last_price_clp, "last_price_clp")
    if stats.previous_price_clp is not None:
        doc["previous_price_clp"] = _int_price(
            stats.previous_price_clp, "previous_price_clp"
        )
    if stats.last_availability is not None:
        doc["last_availability"] = stats.last_availability.value
    if stats.last_observed_at is not None:
        doc["last_observed_at"] = _as_utc(stats.last_observed_at)
    if stats.lowest_price_clp is not None:
        doc["lowest_price_clp"] = _int_price(stats.lowest_price_clp, "lowest_price_clp")
    if stats.lowest_price_at is not None:
        doc["lowest_price_at"] = _as_utc(stats.lowest_price_at)
    if stats.last_alert_at is not None:
        doc["last_alert_at"] = _as_utc(stats.last_alert_at)
    if stats.last_alert_price_clp is not None:
        doc["last_alert_price_clp"] = _int_price(
            stats.last_alert_price_clp, "last_alert_price_clp"
        )
    return doc


def stats_from_doc(
    product_id: str,
    store_id: str,
    data: Mapping[str, Any] | None,
) -> PriceStats:
    """Build :class:`PriceStats` from a ``price_stats`` document or ``None``."""
    data = data or {}
    return PriceStats(
        product_id=product_id,
        store_id=store_id,
        last_price_clp=_as_optional_int(data.get("last_price_clp")),
        previous_price_clp=_as_optional_int(data.get("previous_price_clp")),
        last_availability=_optional_availability_from(data.get("last_availability")),
        last_observed_at=_as_optional_datetime(data.get("last_observed_at")),
        lowest_price_clp=_as_optional_int(data.get("lowest_price_clp")),
        lowest_price_at=_as_optional_datetime(data.get("lowest_price_at")),
        last_alert_at=_as_optional_datetime(data.get("last_alert_at")),
        last_alert_price_clp=_as_optional_int(data.get("last_alert_price_clp")),
    )


def should_persist_offer(offer: Offer, stats: PriceStats, heartbeat_hours: int) -> bool:
    """Return True when an offer deserves a new ``price_history`` entry.

    A record is written on the first observation, on a price change, on an
    availability change, or when the heartbeat interval elapsed. Naive datetimes are
    treated as UTC so mixed inputs never raise.
    """
    if stats.last_observed_at is None:
        return True
    observed_at = _as_utc(offer.observed_at)
    last_observed_at = _as_utc(stats.last_observed_at)
    if stats.last_price_clp != offer.price_clp:
        return True
    if stats.last_availability != offer.availability:
        return True
    return observed_at - last_observed_at >= timedelta(hours=heartbeat_hours)


# --- Firestore repository ---------------------------------------------------


class FirestorePriceStore:
    """Firestore implementation of :class:`PriceStore`.

    The client is injected so tests can pass a ``MagicMock``; only
    :meth:`from_settings` touches ``firebase_admin``.
    """

    def __init__(self, client: Any, *, heartbeat_hours: int = 24) -> None:
        self._client = client
        self._heartbeat_hours = heartbeat_hours

    @classmethod
    def from_settings(cls, settings: Settings) -> FirestorePriceStore:
        """Initialize (or reuse) the default Firebase app and build the store."""
        from firebase_admin import credentials, firestore, get_app, initialize_app

        credentials_path = settings.resolve_credentials_path()
        if credentials_path is not None:
            cred = credentials.Certificate(credentials_path)
        else:
            cred = credentials.ApplicationDefault()
        options = (
            {"projectId": settings.firebase_project_id}
            if settings.firebase_project_id
            else None
        )
        try:
            initialize_app(cred, options=options)
        except ValueError:
            # A previous call in this process already initialized the default app.
            get_app()
        return cls(firestore.client(), heartbeat_hours=settings.history_heartbeat_hours)

    # --- catalog reads ------------------------------------------------------

    def list_products(self) -> list[Product]:
        products = [
            product_from_doc(doc.id, doc.to_dict() or {})
            for doc in self._client.collection(PRODUCTS).stream()
        ]
        return sorted(products, key=lambda product: product.id)

    def list_stores(self) -> list[Store]:
        stores = [
            store_from_doc(doc.id, doc.to_dict() or {})
            for doc in self._client.collection(STORES).stream()
        ]
        return sorted(stores, key=lambda store: store.id)

    def list_sources(self) -> list[Source]:
        sources = [
            source_from_doc(doc.id, doc.to_dict() or {})
            for doc in self._client.collection(SOURCES).stream()
        ]
        return sorted(sources, key=lambda source: source.id)

    # --- per (product, store) state ----------------------------------------

    def get_stats(self, product_id: str, store_id: str) -> PriceStats:
        """Return the stored stats, or empty stats when no document exists yet."""
        document = self._client.collection(PRICE_STATS).document(
            stats_key(product_id, store_id)
        )
        snapshot = document.get()
        data = snapshot.to_dict() if snapshot.exists else None
        return stats_from_doc(product_id, store_id, data)

    def record_offer(self, offer: Offer) -> bool:
        """Append the offer to history when the dedup rule allows it."""
        stats = self.get_stats(offer.product_id, offer.store_id)
        if not should_persist_offer(offer, stats, self._heartbeat_hours):
            return False
        self._client.collection(PRICE_HISTORY).add(offer_to_doc(offer))
        return True

    def save_stats(self, stats: PriceStats) -> None:
        """Merge the stats document so omitted fields keep their stored value."""
        document = self._client.collection(PRICE_STATS).document(
            stats_key(stats.product_id, stats.store_id)
        )
        document.set(stats_to_doc(stats), merge=True)

    # --- operational records ------------------------------------------------

    def update_source_status(
        self,
        source_id: str,
        *,
        ok: bool,
        at: datetime,
        error: str | None = None,
        price_clp: int | None = None,
    ) -> None:
        """Merge the latest fetch outcome for one source."""
        from firebase_admin import firestore

        payload: dict[str, Any] = {
            "last_run_at": _as_utc(at),
            "consecutive_failures": 0 if ok else firestore.Increment(1),
        }
        if ok:
            payload["last_success_at"] = _as_utc(at)
            payload["last_error"] = None
        else:
            payload["last_error"] = error
        if price_clp is not None:
            payload["last_price_clp"] = _int_price(price_clp, "last_price_clp")
        self._client.collection(SOURCE_STATUS).document(source_id).set(
            payload, merge=True
        )

    def record_alert(
        self,
        decision: AlertDecision,
        channel: str,
        status: AlertStatus,
        error: str | None = None,
    ) -> str:
        """Append an alert delivery record and return the generated document id."""
        payload = {
            "product_id": decision.product.id,
            "store_id": decision.offer.store_id,
            "reason": decision.reason.value,
            "price_clp": _int_price(decision.offer.price_clp, "price_clp"),
            "target_price_clp": _int_price(
                decision.product.target_price_clp, "target_price_clp"
            ),
            "savings_clp": _int_price(decision.savings_clp, "savings_clp"),
            "savings_pct": decision.savings_pct,
            "is_new_low": decision.is_new_low,
            "channel": channel,
            "status": status.value,
            "error": error,
            "url": decision.offer.url,
            "created_at": _as_utc(utcnow()),
        }
        _, reference = self._client.collection(ALERTS).add(payload)
        return str(reference.id)

    def start_run(self, run_id: str, started_at: datetime) -> None:
        """Create the ``runs/{run_id}`` document in the ``running`` state."""
        self._client.collection(RUNS).document(run_id).set(
            {
                "run_id": run_id,
                "started_at": _as_utc(started_at),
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
        )

    def finish_run(self, summary: RunSummary) -> None:
        """Overwrite the run document with the final summary."""
        self._client.collection(RUNS).document(summary.run_id).set(
            {
                "run_id": summary.run_id,
                "started_at": _as_utc(summary.started_at),
                "finished_at": _as_utc(summary.finished_at),
                "status": summary.status,
                "products": summary.products,
                "sources_total": summary.sources_total,
                "sources_ok": summary.sources_ok,
                "sources_failed": summary.sources_failed,
                "offers_persisted": summary.offers_persisted,
                "alerts_sent": summary.alerts_sent,
                "alerts_failed": summary.alerts_failed,
                "errors": list(summary.errors),
            }
        )

    # --- seed writes --------------------------------------------------------

    def upsert_product(self, product: Product) -> None:
        """Merge one product document, used by the seed command."""
        self._client.collection(PRODUCTS).document(product.id).set(
            product_to_doc(product), merge=True
        )

    def upsert_store(self, store: Store) -> None:
        """Merge one store document, used by the seed command."""
        self._client.collection(STORES).document(store.id).set(
            store_to_doc(store), merge=True
        )

    def upsert_source(self, source: Source) -> None:
        """Merge one source document, used by the seed command."""
        self._client.collection(SOURCES).document(source.id).set(
            source_to_doc(source), merge=True
        )
