"""Offline tests for the Firestore repository and its pure document mappers.

No test opens a connection or needs credentials: the client is a ``MagicMock`` and
``firebase_admin`` is only exercised through a fake module.
"""

from __future__ import annotations

import importlib
import sys
import types
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from ps5_monitor import firebase_service
from ps5_monitor.config import Settings
from ps5_monitor.firebase_service import (
    ALERTS,
    PRICE_HISTORY,
    PRICE_STATS,
    PRODUCTS,
    RUNS,
    SOURCE_STATUS,
    SOURCES,
    STORES,
    FirestorePriceStore,
    offer_to_doc,
    product_from_doc,
    product_to_doc,
    should_persist_offer,
    source_from_doc,
    source_to_doc,
    stats_from_doc,
    stats_to_doc,
    store_from_doc,
    store_to_doc,
)
from ps5_monitor.models import (
    AlertDecision,
    AlertReason,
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
)

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _clear_google_application_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)


class FirestoreHarness:
    """Give every Firestore collection its own mock so assertions stay precise."""

    def __init__(self) -> None:
        self.client = MagicMock()
        self.collections: dict[str, MagicMock] = {}
        self.client.collection.side_effect = self.collection

    def collection(self, name: str) -> MagicMock:
        if name not in self.collections:
            self.collections[name] = MagicMock()
        return self.collections[name]


def stub_stats_document(
    harness: FirestoreHarness,
    *,
    exists: bool,
    data: Mapping[str, Any] | None = None,
) -> MagicMock:
    """Configure the shared ``price_stats`` document mock used by the store."""
    snapshot = MagicMock()
    snapshot.exists = exists
    snapshot.to_dict.return_value = data
    document = MagicMock()
    document.get.return_value = snapshot
    harness.collection(PRICE_STATS).document.return_value = document
    return document


def stream_doc(doc_id: str, data: Mapping[str, Any]) -> SimpleNamespace:
    """Return a tiny stand-in for a Firestore ``DocumentSnapshot``."""
    return SimpleNamespace(id=doc_id, to_dict=lambda: data)


def make_offer(
    *,
    price_clp: int = 549990,
    availability: Availability = Availability.IN_STOCK,
    observed_at: datetime = NOW,
) -> Offer:
    return Offer(
        product_id="ps5-slim-standard",
        source_id="mercadolibre-ps5-slim-standard",
        store_id="mercadolibre",
        store_name="Mercado Libre Chile",
        price_clp=price_clp,
        availability=availability,
        url="https://articulo.mercadolibre.cl/MLC-1",
        observed_at=observed_at,
        title="PlayStation 5 Slim",
        raw_price="549990",
    )


def make_stats(**overrides: Any) -> PriceStats:
    values: dict[str, Any] = {
        "product_id": "ps5-slim-standard",
        "store_id": "mercadolibre",
        "last_price_clp": 549990,
        "last_availability": Availability.IN_STOCK,
        "last_observed_at": NOW - timedelta(hours=1),
    }
    values.update(overrides)
    return PriceStats(**values)


# --- import laziness --------------------------------------------------------


def test_module_has_no_top_level_firebase_admin_import() -> None:
    module = importlib.import_module("ps5_monitor.firebase_service")

    assert not hasattr(module, "firebase_admin")
    assert not hasattr(module, "firestore")
    assert not hasattr(module, "credentials")
    assert not hasattr(module, "initialize_app")


# --- should_persist_offer ---------------------------------------------------


def test_should_persist_first_observation() -> None:
    empty = PriceStats(product_id="ps5-slim-standard", store_id="mercadolibre")

    assert should_persist_offer(make_offer(), empty, 24) is True


def test_should_not_persist_identical_offer_inside_the_window() -> None:
    stats = make_stats(last_observed_at=NOW - timedelta(hours=23))

    assert should_persist_offer(make_offer(), stats, 24) is False


def test_should_persist_on_price_change() -> None:
    stats = make_stats(last_price_clp=599990, last_observed_at=NOW - timedelta(hours=1))

    assert should_persist_offer(make_offer(price_clp=549990), stats, 24) is True


def test_should_persist_on_availability_change() -> None:
    stats = make_stats(last_observed_at=NOW - timedelta(hours=1))

    offer = make_offer(availability=Availability.OUT_OF_STOCK)

    assert should_persist_offer(offer, stats, 24) is True


def test_should_persist_when_the_heartbeat_elapsed() -> None:
    stats = make_stats(last_observed_at=NOW - timedelta(hours=24))

    assert should_persist_offer(make_offer(), stats, 24) is True


def test_should_treat_naive_observed_at_as_utc() -> None:
    stats = make_stats(last_observed_at=NOW)
    naive_offer = make_offer(observed_at=datetime(2026, 10, 30, 12, 30))

    assert should_persist_offer(naive_offer, stats, 24) is False


def test_should_treat_naive_last_observed_at_as_utc() -> None:
    stats = make_stats(last_observed_at=datetime(2026, 10, 30, 12, 0))
    aware_offer = make_offer(observed_at=datetime(2026, 10, 30, 12, 30, tzinfo=timezone.utc))

    assert should_persist_offer(aware_offer, stats, 24) is False


# --- document mappers -------------------------------------------------------


def test_product_doc_round_trip() -> None:
    product = Product(
        id="ps5-pro",
        name="PlayStation 5 Pro",
        edition=Edition.PRO,
        target_price_clp=749990,
        active=False,
    )

    doc = product_to_doc(product)

    assert doc == {
        "name": "PlayStation 5 Pro",
        "edition": "pro",
        "target_price_clp": 749990,
        "active": False,
    }
    assert product_from_doc(product.id, doc) == product


def test_product_from_doc_falls_back_on_unknown_edition_and_missing_fields() -> None:
    parsed = product_from_doc(
        "legacy",
        {"name": "Legacy", "target_price_clp": 500000, "edition": "collector"},
    )

    assert parsed.edition is Edition.STANDARD
    assert parsed.active is True
    assert product_from_doc("legacy", {}).edition is Edition.STANDARD


def test_store_doc_round_trip() -> None:
    store = Store(
        id="falabella",
        name="Falabella",
        base_url="https://www.falabella.com",
        enabled=False,
    )

    doc = store_to_doc(store)

    assert doc == {
        "name": "Falabella",
        "base_url": "https://www.falabella.com",
        "enabled": False,
    }
    assert store_from_doc(store.id, doc) == store


def test_store_from_doc_defaults_base_url_and_enabled() -> None:
    parsed = store_from_doc("paris", {"name": "Paris"})

    assert parsed.base_url == ""
    assert parsed.enabled is True


def test_source_doc_round_trip_with_options() -> None:
    source = Source(
        id="mercadolibre-ps5-pro",
        store_id="mercadolibre",
        store_name="Mercado Libre Chile",
        product_id="ps5-pro",
        adapter="mercadolibre",
        url="https://api.mercadolibre.com/sites/MLC/search",
        enabled=False,
        options={"query": "playstation 5 pro", "limit": 50, "terms": ["playstation 5"]},
    )

    doc = source_to_doc(source)

    assert doc["store_name"] == "Mercado Libre Chile"
    assert doc["options"] == {
        "query": "playstation 5 pro",
        "limit": 50,
        "terms": ["playstation 5"],
    }
    assert source_from_doc(source.id, doc) == source


def test_source_from_doc_defaults_enabled_and_options() -> None:
    parsed = source_from_doc(
        "src",
        {
            "store_id": "mercadolibre",
            "product_id": "ps5-pro",
            "adapter": "mercadolibre",
            "url": "https://example.cl",
        },
    )

    assert parsed.enabled is True
    assert parsed.options == {}
    assert parsed.store_name == ""


def test_offer_to_doc_includes_every_history_field() -> None:
    offer = make_offer()
    doc = offer_to_doc(offer)

    assert doc == {
        "product_id": "ps5-slim-standard",
        "store_id": "mercadolibre",
        "source_id": "mercadolibre-ps5-slim-standard",
        "price_clp": 549990,
        "raw_price": "549990",
        "currency": "CLP",
        "availability": "in_stock",
        "url": "https://articulo.mercadolibre.cl/MLC-1",
        "title": "PlayStation 5 Slim",
        "observed_at": NOW,
    }


def test_offer_to_doc_normalizes_naive_datetimes_to_utc() -> None:
    offer = make_offer(observed_at=datetime(2026, 10, 30, 12, 0))

    assert offer_to_doc(offer)["observed_at"] == NOW


def test_mappers_reject_float_prices() -> None:
    product = Product(
        id="ps5-pro",
        name="PlayStation 5 Pro",
        edition=Edition.PRO,
        target_price_clp=749990.0,  # type: ignore[arg-type]
    )

    with pytest.raises(ValueError, match="integer CLP amount"):
        product_to_doc(product)


def test_stats_doc_round_trip() -> None:
    stats = PriceStats(
        product_id="ps5-slim-standard",
        store_id="mercadolibre",
        last_price_clp=549990,
        previous_price_clp=599990,
        last_availability=Availability.OUT_OF_STOCK,
        last_observed_at=NOW,
        lowest_price_clp=499990,
        lowest_price_at=NOW - timedelta(days=3),
        last_alert_at=NOW - timedelta(hours=5),
        last_alert_price_clp=529990,
    )

    doc = stats_to_doc(stats)

    assert doc["last_availability"] == "out_of_stock"
    assert stats_from_doc(stats.product_id, stats.store_id, doc) == stats


def test_stats_to_doc_omits_none_values() -> None:
    assert stats_to_doc(PriceStats(product_id="p", store_id="s")) == {}
    assert stats_to_doc(PriceStats(product_id="p", store_id="s", last_price_clp=1000)) == {
        "last_price_clp": 1000
    }


def test_stats_from_doc_handles_missing_document_and_unknown_availability() -> None:
    empty = stats_from_doc("ps5-pro", "falabella", None)

    assert empty == PriceStats(product_id="ps5-pro", store_id="falabella")

    parsed = stats_from_doc(
        "ps5-pro",
        "falabella",
        {"last_price_clp": 700000, "last_availability": "discontinued"},
    )

    assert parsed.last_price_clp == 700000
    assert parsed.last_availability is Availability.UNKNOWN


# --- FirestorePriceStore ----------------------------------------------------


def test_get_stats_returns_empty_stats_when_the_document_is_missing() -> None:
    harness = FirestoreHarness()
    stub_stats_document(harness, exists=False)
    store = FirestorePriceStore(harness.client)

    stats = store.get_stats("ps5-slim-standard", "mercadolibre")

    assert stats == PriceStats(product_id="ps5-slim-standard", store_id="mercadolibre")
    harness.collection(PRICE_STATS).document.assert_called_once_with(
        stats_key("ps5-slim-standard", "mercadolibre")
    )


def test_get_stats_reads_the_expected_document() -> None:
    harness = FirestoreHarness()
    stats = make_stats()
    stub_stats_document(harness, exists=True, data=stats_to_doc(stats))
    store = FirestorePriceStore(harness.client)

    assert store.get_stats(stats.product_id, stats.store_id) == stats


def test_record_offer_writes_history_for_the_first_observation() -> None:
    harness = FirestoreHarness()
    stub_stats_document(harness, exists=False)
    store = FirestorePriceStore(harness.client)
    offer = make_offer()

    assert store.record_offer(offer) is True

    harness.collection(PRICE_HISTORY).add.assert_called_once_with(offer_to_doc(offer))
    harness.collection(PRICE_STATS).document.assert_called_once_with(
        stats_key(offer.product_id, offer.store_id)
    )


def test_record_offer_skips_duplicates_inside_the_heartbeat_window() -> None:
    harness = FirestoreHarness()
    stats = make_stats(last_observed_at=NOW - timedelta(hours=1))
    stub_stats_document(harness, exists=True, data=stats_to_doc(stats))
    store = FirestorePriceStore(harness.client)

    assert store.record_offer(make_offer()) is False

    harness.collection(PRICE_HISTORY).add.assert_not_called()


def test_record_offer_writes_after_a_price_change() -> None:
    harness = FirestoreHarness()
    stats = make_stats(last_price_clp=599990, last_observed_at=NOW - timedelta(hours=1))
    stub_stats_document(harness, exists=True, data=stats_to_doc(stats))
    store = FirestorePriceStore(harness.client)
    offer = make_offer(price_clp=549990)

    assert store.record_offer(offer) is True
    harness.collection(PRICE_HISTORY).add.assert_called_once_with(offer_to_doc(offer))


def test_save_stats_merges_into_the_composite_key() -> None:
    harness = FirestoreHarness()
    store = FirestorePriceStore(harness.client)
    stats = make_stats(last_price_clp=529990)

    store.save_stats(stats)

    document = harness.collection(PRICE_STATS).document.return_value
    harness.collection(PRICE_STATS).document.assert_called_once_with(
        stats_key(stats.product_id, stats.store_id)
    )
    document.set.assert_called_once_with(stats_to_doc(stats), merge=True)


def test_update_source_status_increments_failures() -> None:
    from firebase_admin import firestore as firebase_firestore

    harness = FirestoreHarness()
    store = FirestorePriceStore(harness.client)

    store.update_source_status("src-1", ok=False, at=NOW, error="timeout")

    collection = harness.collection(SOURCE_STATUS)
    collection.document.assert_called_once_with("src-1")
    payload = collection.document.return_value.set.call_args.args[0]
    assert payload["last_run_at"] == NOW
    assert payload["last_error"] == "timeout"
    assert payload["consecutive_failures"] == firebase_firestore.Increment(1)
    assert "last_success_at" not in payload
    collection.document.return_value.set.assert_called_once_with(payload, merge=True)


def test_update_source_status_resets_failures_and_stores_the_price() -> None:
    harness = FirestoreHarness()
    store = FirestorePriceStore(harness.client)

    store.update_source_status("src-1", ok=True, at=NOW, error="stale", price_clp=529990)

    payload = (
        harness.collection(SOURCE_STATUS).document.return_value.set.call_args.args[0]
    )
    assert payload["last_run_at"] == NOW
    assert payload["last_success_at"] == NOW
    assert payload["last_error"] is None
    assert payload["last_price_clp"] == 529990
    assert payload["consecutive_failures"] == 0


def test_record_alert_returns_the_generated_id_and_stores_enum_values() -> None:
    harness = FirestoreHarness()
    reference = MagicMock()
    reference.id = "alert-42"
    harness.collection(ALERTS).add.return_value = (NOW, reference)
    store = FirestorePriceStore(harness.client)

    product = Product(
        id="ps5-pro",
        name="PlayStation 5 Pro",
        edition=Edition.PRO,
        target_price_clp=749990,
    )
    offer = Offer(
        product_id=product.id,
        source_id="mercadolibre-ps5-pro",
        store_id="mercadolibre",
        store_name="Mercado Libre Chile",
        price_clp=699990,
        availability=Availability.IN_STOCK,
        url="https://articulo.mercadolibre.cl/MLC-2",
        observed_at=NOW,
    )
    decision = AlertDecision(
        should_notify=True,
        reason=AlertReason.TARGET_REACHED,
        product=product,
        offer=offer,
        savings_clp=50000,
        savings_pct=6.67,
        drop_pct=3.2,
        is_new_low=True,
    )

    alert_id = store.record_alert(decision, "telegram", AlertStatus.SENT)

    assert alert_id == "alert-42"
    payload = harness.collection(ALERTS).add.call_args.args[0]
    assert payload["product_id"] == "ps5-pro"
    assert payload["store_id"] == "mercadolibre"
    assert payload["reason"] == "target_reached"
    assert payload["status"] == "sent"
    assert payload["price_clp"] == 699990
    assert payload["target_price_clp"] == 749990
    assert payload["savings_clp"] == 50000
    assert payload["savings_pct"] == 6.67
    assert payload["is_new_low"] is True
    assert payload["channel"] == "telegram"
    assert payload["error"] is None
    assert payload["url"] == offer.url
    assert payload["created_at"].tzinfo is not None


def test_start_run_writes_a_running_document() -> None:
    harness = FirestoreHarness()
    store = FirestorePriceStore(harness.client)

    store.start_run("run-1", NOW)

    collection = harness.collection(RUNS)
    collection.document.assert_called_once_with("run-1")
    payload = collection.document.return_value.set.call_args.args[0]
    assert payload["run_id"] == "run-1"
    assert payload["started_at"] == NOW
    assert payload["finished_at"] is None
    assert payload["status"] == "running"
    assert payload["offers_persisted"] == 0
    assert payload["errors"] == []


def test_finish_run_writes_the_summary() -> None:
    harness = FirestoreHarness()
    store = FirestorePriceStore(harness.client)
    summary = RunSummary(
        run_id="run-1",
        started_at=NOW - timedelta(minutes=2),
        finished_at=NOW,
        status="partial",
        products=3,
        sources_total=8,
        sources_ok=7,
        sources_failed=1,
        offers_persisted=5,
        alerts_sent=1,
        alerts_failed=0,
        errors=("src-2: timeout",),
    )

    store.finish_run(summary)

    harness.collection(RUNS).document.assert_called_once_with("run-1")
    payload = harness.collection(RUNS).document.return_value.set.call_args.args[0]
    assert payload == {
        "run_id": "run-1",
        "started_at": summary.started_at,
        "finished_at": NOW,
        "status": "partial",
        "products": 3,
        "sources_total": 8,
        "sources_ok": 7,
        "sources_failed": 1,
        "offers_persisted": 5,
        "alerts_sent": 1,
        "alerts_failed": 0,
        "errors": ["src-2: timeout"],
    }


def test_list_products_streams_documents_sorted_by_id() -> None:
    harness = FirestoreHarness()
    first = Product(
        id="ps5-pro",
        name="PlayStation 5 Pro",
        edition=Edition.PRO,
        target_price_clp=749990,
    )
    second = Product(
        id="ps5-slim-digital",
        name="PlayStation 5 Slim Digital",
        edition=Edition.DIGITAL,
        target_price_clp=449990,
    )
    harness.collection(PRODUCTS).stream.return_value = [
        stream_doc("ps5-pro", product_to_doc(first)),
        stream_doc("ps5-slim-digital", product_to_doc(second)),
    ]
    store = FirestorePriceStore(harness.client)

    assert [product.id for product in store.list_products()] == [
        "ps5-pro",
        "ps5-slim-digital",
    ]


def test_list_sources_streams_documents_with_options() -> None:
    harness = FirestoreHarness()
    source = Source(
        id="mercadolibre-ps5-pro",
        store_id="mercadolibre",
        store_name="Mercado Libre Chile",
        product_id="ps5-pro",
        adapter="mercadolibre",
        url="https://api.mercadolibre.com/sites/MLC/search",
        options={"query": "playstation 5 pro"},
    )
    harness.collection(SOURCES).stream.return_value = [
        stream_doc(source.id, source_to_doc(source))
    ]
    store = FirestorePriceStore(harness.client)

    assert store.list_sources() == [source]


def test_list_stores_streams_documents_sorted_by_id() -> None:
    harness = FirestoreHarness()
    store_doc = Store(id="lider", name="Lider", base_url="https://www.lider.cl")
    harness.collection(STORES).stream.return_value = [
        stream_doc("lider", store_to_doc(store_doc))
    ]
    store = FirestorePriceStore(harness.client)

    assert store.list_stores() == [store_doc]


# --- from_settings ----------------------------------------------------------


def install_fake_firebase_admin(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail_initialize: bool = False,
) -> SimpleNamespace:
    """Install a fake ``firebase_admin`` module for ``from_settings`` tests."""
    fake = SimpleNamespace(
        credentials=SimpleNamespace(
            Certificate=MagicMock(return_value="certificate-credential"),
            ApplicationDefault=MagicMock(return_value="adc-credential"),
        ),
        firestore=SimpleNamespace(client=MagicMock(return_value="fake-client")),
        initialize_app=MagicMock(
            side_effect=ValueError("already initialized") if fail_initialize else None
        ),
        get_app=MagicMock(return_value="default-app"),
    )
    module = types.ModuleType("firebase_admin")
    module.credentials = fake.credentials
    module.firestore = fake.firestore
    module.initialize_app = fake.initialize_app
    module.get_app = fake.get_app
    monkeypatch.setitem(sys.modules, "firebase_admin", module)
    return fake


def test_from_settings_uses_the_certificate_and_project_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = install_fake_firebase_admin(monkeypatch)
    settings = Settings(
        firebase_credentials_path="credentials.json",
        firebase_project_id="ps5-monitor",
        history_heartbeat_hours=6,
    )

    store = FirestorePriceStore.from_settings(settings)

    fake.credentials.Certificate.assert_called_once_with("credentials.json")
    fake.credentials.ApplicationDefault.assert_not_called()
    fake.initialize_app.assert_called_once_with(
        "certificate-credential", options={"projectId": "ps5-monitor"}
    )
    fake.firestore.client.assert_called_once_with()
    assert store._heartbeat_hours == 6


def test_from_settings_reuses_an_already_initialized_app(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = install_fake_firebase_admin(monkeypatch, fail_initialize=True)

    store = FirestorePriceStore.from_settings(Settings())

    fake.credentials.ApplicationDefault.assert_called_once_with()
    fake.initialize_app.assert_called_once_with("adc-credential", options=None)
    fake.get_app.assert_called_once_with()
    fake.firestore.client.assert_called_once_with()
    assert store._heartbeat_hours == 24
