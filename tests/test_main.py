"""Offline end-to-end tests for the monitor orchestration and CLI."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from fakes import FailingNotifier, FakeAdapter, InMemoryPriceStore, RecordingNotifier
from ps5_monitor.catalog import Catalog
from ps5_monitor.config import ConfigError, Settings
from ps5_monitor.main import (
    build_run_id,
    configure_logging,
    main,
    run_monitor,
    seed_catalog,
)
from ps5_monitor.models import (
    AlertStatus,
    Availability,
    Edition,
    Offer,
    Product,
    RunSummary,
    Source,
    Store,
    stats_key,
)
from ps5_monitor.notifications import Notifier, TelegramNotifier

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)
PRODUCT_ID = "ps5-slim-standard"
STORE_ID = "paris"
SOURCE_ID = "paris-ps5-slim-standard"
DEFAULT_URL = "https://www.paris.cl/playstation-5-slim"
REPO_ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = REPO_ROOT / "config" / "sources.yaml"


def make_product(
    product_id: str = PRODUCT_ID,
    target_price_clp: int = 500_000,
) -> Product:
    """Return the tracked product used by these tests."""
    return Product(
        id=product_id,
        name="PlayStation 5 Slim",
        edition=Edition.STANDARD,
        target_price_clp=target_price_clp,
    )


def make_store(store_id: str = STORE_ID, name: str = "París") -> Store:
    """Return one retailer."""
    return Store(id=store_id, name=name)


def make_source(
    source_id: str = SOURCE_ID,
    *,
    product_id: str = PRODUCT_ID,
    store_id: str = STORE_ID,
    store_name: str = "París",
    adapter: str = "fake",
    enabled: bool = True,
) -> Source:
    """Return one price source for the tracked product."""
    return Source(
        id=source_id,
        store_id=store_id,
        store_name=store_name,
        product_id=product_id,
        adapter=adapter,
        url=DEFAULT_URL,
        enabled=enabled,
        options={},
    )


def make_offer(
    price_clp: int = 450_000,
    *,
    observed_at: datetime = NOW,
    availability: Availability = Availability.IN_STOCK,
    product_id: str = PRODUCT_ID,
    source_id: str = SOURCE_ID,
    store_id: str = STORE_ID,
    store_name: str = "París",
) -> Offer:
    """Return one normalized offer."""
    return Offer(
        product_id=product_id,
        source_id=source_id,
        store_id=store_id,
        store_name=store_name,
        price_clp=price_clp,
        availability=availability,
        url=DEFAULT_URL,
        observed_at=observed_at,
    )


def make_settings(*, dry_run: bool = False) -> Settings:
    """Return settings with rate limiting disabled so tests stay fast."""
    return Settings(request_delay_seconds=0.0, dry_run=dry_run)


def make_client() -> httpx.Client:
    """Return an HTTP client that fails loudly if the adapter really performs I/O."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected HTTP request: {request.url}")

    return httpx.Client(transport=httpx.MockTransport(handler))


def run_once(
    store: InMemoryPriceStore,
    adapter: FakeAdapter,
    notifier: Notifier | None = None,
    *,
    now: datetime = NOW,
    settings: Settings | None = None,
    dry_run: bool = False,
    product_ids: Sequence[str] | None = None,
    source_ids: Sequence[str] | None = None,
) -> RunSummary:
    """Run the monitor with one fixed adapter and a recording notifier by default."""
    client = make_client()
    try:
        return run_monitor(
            settings=settings or make_settings(),
            store=store,
            notifier=notifier if notifier is not None else RecordingNotifier(),
            client=client,
            adapter_factory=lambda name: adapter,
            now=now,
            product_ids=product_ids,
            source_ids=source_ids,
            dry_run=dry_run,
        )
    finally:
        client.close()


# --- orchestration -----------------------------------------------------------


def test_happy_path_persists_offer_and_sends_one_alert() -> None:
    store = InMemoryPriceStore([make_product()], [make_store()], [make_source()])
    notifier = RecordingNotifier()
    adapter = FakeAdapter(make_offer(450_000))

    summary = run_once(store, adapter, notifier)

    assert summary.status == "ok"
    assert summary.products == 1
    assert summary.sources_total == 1
    assert summary.sources_ok == 1
    assert summary.sources_failed == 0
    assert summary.offers_persisted == 1
    assert summary.alerts_detected == 1
    assert summary.alerts_sent == 1
    assert summary.alerts_failed == 0
    assert summary.errors == ()
    assert summary.dry_run is False
    assert summary.run_id == "20261030T120000Z"

    assert len(notifier.messages) == 1
    assert len(store.history) == 1
    assert len(store.alerts) == 1
    assert store.alerts[0]["status"] is AlertStatus.SENT
    assert store.alerts[0]["channel"] == notifier.channel

    stats = store.stats[stats_key(PRODUCT_ID, STORE_ID)]
    assert stats.last_price_clp == 450_000
    assert stats.last_alert_price_clp == 450_000
    assert stats.last_alert_at == NOW

    run = store.runs[summary.run_id]
    assert run["status"] == "ok"
    assert run["alerts_detected"] == 1
    assert run["dry_run"] is False


def test_second_run_at_the_same_price_is_suppressed() -> None:
    store = InMemoryPriceStore([make_product()], [make_store()], [make_source()])
    adapter = FakeAdapter(make_offer(450_000))

    first = run_once(store, adapter)
    second = run_once(store, adapter, now=NOW + timedelta(hours=1))

    assert first.alerts_sent == 1
    assert second.offers_persisted == 0
    assert second.alerts_detected == 0
    assert second.alerts_sent == 0
    assert second.status == "ok"
    assert len(store.history) == 1
    assert len(store.alerts) == 1


def test_price_above_target_does_not_alert_but_still_persists() -> None:
    store = InMemoryPriceStore(
        [make_product(target_price_clp=500_000)],
        [make_store()],
        [make_source()],
    )
    notifier = RecordingNotifier()

    summary = run_once(store, FakeAdapter(make_offer(550_000)), notifier)

    assert summary.status == "ok"
    assert summary.offers_persisted == 1
    assert summary.alerts_detected == 0
    assert summary.alerts_sent == 0
    assert notifier.messages == []
    assert store.alerts == []
    assert store.history[0].price_clp == 550_000
    assert store.stats[stats_key(PRODUCT_ID, STORE_ID)].last_price_clp == 550_000


def test_one_failing_source_yields_partial_status_and_keeps_the_working_one() -> None:
    sources = [
        make_source("paris-ok", adapter="ok"),
        make_source(
            "falabella-fails",
            store_id="falabella",
            store_name="Falabella",
            adapter="fail",
        ),
    ]
    store = InMemoryPriceStore([make_product()], [make_store()], sources)
    working = FakeAdapter(
        make_offer(450_000, source_id="paris-ok", store_id=STORE_ID, store_name="París"),
        name="ok",
    )
    failing = FakeAdapter(name="fail", error="boom")

    def factory(name: str) -> FakeAdapter:
        return working if name == "ok" else failing

    client = make_client()
    try:
        summary = run_monitor(
            settings=make_settings(),
            store=store,
            notifier=RecordingNotifier(),
            client=client,
            adapter_factory=factory,
            now=NOW,
        )
    finally:
        client.close()

    assert summary.status == "partial"
    assert summary.sources_total == 2
    assert summary.sources_ok == 1
    assert summary.sources_failed == 1
    assert len(summary.errors) == 1
    assert summary.errors[0] == "falabella-fails: RuntimeError: boom"
    assert len(store.history) == 1
    assert store.history[0].source_id == "paris-ok"
    assert store.source_status["falabella-fails"]["last_error"] == "RuntimeError: boom"
    assert store.source_status["falabella-fails"]["consecutive_failures"] == 1


def test_every_source_failing_yields_failed_status() -> None:
    sources = [
        make_source("source-a", adapter="fail-a"),
        make_source("source-b", adapter="fail-b", store_id="falabella"),
    ]
    store = InMemoryPriceStore([make_product()], [make_store()], sources)

    def factory(name: str) -> FakeAdapter:
        return FakeAdapter(name=name, error=f"{name} down")

    client = make_client()
    try:
        summary = run_monitor(
            settings=make_settings(),
            store=store,
            notifier=RecordingNotifier(),
            client=client,
            adapter_factory=factory,
            now=NOW,
        )
    finally:
        client.close()

    assert summary.status == "failed"
    assert summary.sources_total == 2
    assert summary.sources_ok == 0
    assert summary.sources_failed == 2
    assert len(summary.errors) == 2
    assert summary.offers_persisted == 0
    assert summary.alerts_detected == 0
    assert store.history == []
    assert store.alerts == []


def test_notifier_failure_records_a_failed_alert_and_partial_status() -> None:
    store = InMemoryPriceStore([make_product()], [make_store()], [make_source()])
    notifier = FailingNotifier(detail="telegram is down")

    summary = run_once(store, FakeAdapter(make_offer(450_000)), notifier)

    assert summary.status == "partial"
    assert summary.alerts_detected == 1
    assert summary.alerts_sent == 0
    assert summary.alerts_failed == 1
    assert summary.errors == (
        "notify ps5-slim-standard@paris: telegram is down",
    )
    assert len(store.history) == 1
    assert len(store.alerts) == 1
    assert store.alerts[0]["status"] is AlertStatus.FAILED
    assert store.alerts[0]["error"] == "telegram is down"

    stats = store.stats[stats_key(PRODUCT_ID, STORE_ID)]
    assert stats.last_price_clp == 450_000
    assert stats.last_alert_at is None
    assert stats.last_alert_price_clp is None


def test_dry_run_writes_nothing_but_reports_would_be_alerts() -> None:
    store = InMemoryPriceStore([make_product()], [make_store()], [make_source()])
    notifier = RecordingNotifier()

    summary = run_once(store, FakeAdapter(make_offer(450_000)), notifier, dry_run=True)

    assert summary.status == "ok"
    assert summary.dry_run is True
    assert summary.alerts_detected == 1
    assert summary.alerts_sent == 0
    assert summary.alerts_failed == 0
    assert summary.offers_persisted == 0
    assert notifier.messages == []
    assert store.history == []
    assert store.stats == {}
    assert store.alerts == []
    assert store.runs == {}
    assert store.source_status == {}


def test_product_and_source_filters_restrict_the_run() -> None:
    second_product = make_product("ps5-pro", target_price_clp=800_000)
    second_source = make_source(
        "paris-ps5-pro",
        product_id="ps5-pro",
        adapter="fake",
    )
    store = InMemoryPriceStore(
        [make_product(), second_product],
        [make_store()],
        [make_source(), second_source],
    )
    adapter = FakeAdapter(make_offer(450_000))

    summary = run_once(
        store,
        adapter,
        product_ids=[PRODUCT_ID],
        source_ids=[SOURCE_ID],
    )

    assert summary.products == 1
    assert summary.sources_total == 1
    assert [source.id for source in adapter.calls] == [SOURCE_ID]


def test_unknown_filter_ids_only_log_warnings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = InMemoryPriceStore([make_product()], [make_store()], [make_source()])
    caplog.set_level(logging.WARNING, logger="ps5_monitor")

    summary = run_once(
        store,
        FakeAdapter(make_offer(450_000)),
        product_ids=["ghost-product", PRODUCT_ID],
        source_ids=["ghost-source", SOURCE_ID],
    )

    assert summary.status == "ok"
    assert summary.products == 1
    assert summary.sources_total == 1
    assert "ghost-product" in caplog.text
    assert "ghost-source" in caplog.text


def test_sources_for_untracked_products_are_dropped() -> None:
    orphan = make_source("orphan", product_id="not-tracked")
    store = InMemoryPriceStore([make_product()], [make_store()], [orphan])
    adapter = FakeAdapter(make_offer(450_000))

    summary = run_once(store, adapter)

    assert summary.sources_total == 0
    assert summary.status == "ok"
    assert adapter.calls == []


def test_run_ids_use_compact_utc_timestamps() -> None:
    assert build_run_id(datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)) == (
        "20261030T120000Z"
    )
    assert build_run_id(datetime(2026, 10, 30, 12, 0)) == "20261030T120000Z"


# --- seed --------------------------------------------------------------------


class SeedStore:
    """Minimal writable store that records what the seed command upserts."""

    def __init__(self) -> None:
        self.stores: list[Store] = []
        self.products: list[Product] = []
        self.sources: list[Source] = []

    def upsert_store(self, store: Store) -> None:
        self.stores.append(store)

    def upsert_product(self, product: Product) -> None:
        self.products.append(product)

    def upsert_source(self, source: Source) -> None:
        self.sources.append(source)


def test_seed_catalog_upserts_stores_then_products_then_sources() -> None:
    catalog = Catalog(
        products=(make_product(),),
        stores=(make_store(),),
        sources=(make_source(),),
    )
    store = SeedStore()

    counts = seed_catalog(store=store, catalog=catalog)

    assert counts == {"stores": 1, "products": 1, "sources": 1}
    assert [item.id for item in store.stores] == [STORE_ID]
    assert [item.id for item in store.products] == [PRODUCT_ID]
    assert [item.id for item in store.sources] == [SOURCE_ID]


def test_seed_catalog_dry_run_writes_nothing() -> None:
    catalog = Catalog(
        products=(make_product(),),
        stores=(make_store(),),
        sources=(make_source(),),
    )
    store = SeedStore()

    counts = seed_catalog(store=store, catalog=catalog, dry_run=True)

    assert counts == {"stores": 1, "products": 1, "sources": 1}
    assert store.stores == []
    assert store.products == []
    assert store.sources == []


def test_seed_catalog_requires_a_writable_store() -> None:
    read_only = InMemoryPriceStore([make_product()], [make_store()], [make_source()])
    catalog = Catalog(
        products=(make_product(),),
        stores=(make_store(),),
        sources=(make_source(),),
    )

    with pytest.raises(RuntimeError, match="upsert_store"):
        seed_catalog(store=read_only, catalog=catalog)


# --- CLI ---------------------------------------------------------------------


@pytest.fixture
def real_catalog_settings(monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Patch ``Settings.load`` to validate the versioned catalog without touching ``.env``."""
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    settings = Settings(sources_config_path=str(CATALOG_PATH))

    def load(cls: type[Settings], dotenv_path: str = ".env") -> Settings:
        return settings

    monkeypatch.setattr(Settings, "load", classmethod(load))
    return settings


def test_main_check_config_accepts_the_real_catalog(
    real_catalog_settings: Settings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notifier = RecordingNotifier()

    code = main(["check-config"], notifier=notifier)

    captured = capsys.readouterr()
    assert code == 0
    assert "catalog: OK" in captured.out
    assert "configuration: OK" in captured.out
    assert notifier.messages == []


def test_main_check_config_can_send_the_telegram_test_message(
    real_catalog_settings: Settings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    notifier = RecordingNotifier()

    code = main(["check-config", "--test-telegram"], notifier=notifier)

    captured = capsys.readouterr()
    assert code == 0
    assert notifier.messages == ["ps5-price-monitor-chile: prueba de configuración"]
    assert "telegram test: OK" in captured.out


def test_main_without_a_subcommand_prints_help_and_returns_two(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main([])

    captured = capsys.readouterr()
    assert code == 2
    assert "usage:" in captured.out
    assert "ps5-price-monitor-chile" in captured.out


def test_main_with_an_unknown_subcommand_returns_two() -> None:
    assert main(["nope"]) == 2


def test_main_seed_dry_run_reports_counts(
    real_catalog_settings: Settings,
    capsys: pytest.CaptureFixture[str],
) -> None:
    store = SeedStore()

    code = main(
        ["seed", "--catalog", str(CATALOG_PATH), "--dry-run"],
        store=store,
    )

    captured = capsys.readouterr()
    assert code == 0
    assert "seeded (dry run): 6 stores, 3 products, 10 sources" in captured.out
    assert store.stores == []


HTML_PRICE_PAGE = """<!doctype html>
<html>
  <head>
    <script type="application/ld+json">
      {
        "@context": "https://schema.org",
        "@type": "Product",
        "name": "PlayStation 5 Slim",
        "offers": {
          "@type": "Offer",
          "price": "450000",
          "priceCurrency": "CLP",
          "availability": "https://schema.org/InStock"
        }
      }
    </script>
  </head>
</html>
"""


def test_main_run_wires_injected_dependencies_and_keeps_them_open(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    settings = Settings(request_delay_seconds=0.0)

    def load(cls: type[Settings], dotenv_path: str = ".env") -> Settings:
        return settings

    monkeypatch.setattr(Settings, "load", classmethod(load))

    source = make_source(adapter="html_product")
    store = InMemoryPriceStore([make_product()], [make_store()], [source])
    notifier = RecordingNotifier()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == DEFAULT_URL
        return httpx.Response(200, text=HTML_PRICE_PAGE)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        code = main(["run"], store=store, notifier=notifier, http_client=client)

        captured = capsys.readouterr()
        assert code == 0
        assert "run " in captured.out and ": ok" in captured.out
        assert "alerts: 1 detected, 1 sent, 0 failed" in captured.out
        assert len(store.history) == 1
        assert store.history[0].price_clp == 450_000
        assert len(notifier.messages) == 1
        assert client.is_closed is False
    finally:
        client.close()


def test_main_run_dry_run_exits_zero_without_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(request_delay_seconds=0.0)

    def load(cls: type[Settings], dotenv_path: str = ".env") -> Settings:
        return settings

    monkeypatch.setattr(Settings, "load", classmethod(load))

    source = make_source(adapter="html_product")
    store = InMemoryPriceStore([make_product()], [make_store()], [source])
    notifier = RecordingNotifier()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=HTML_PRICE_PAGE)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        code = main(
            ["run", "--dry-run", "--now", "2026-10-30T12:00:00Z"],
            store=store,
            notifier=notifier,
            http_client=client,
        )
    finally:
        client.close()

    assert code == 0
    assert store.history == []
    assert store.alerts == []
    assert store.runs == {}
    assert notifier.messages == []


# --- logging and crash exit codes --------------------------------------------


def test_configure_logging_keeps_credentials_out_of_the_log_stream(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The HTTP client logs full URLs, and the Telegram URL carries the bot token."""
    configure_logging("INFO")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        notifier = TelegramNotifier("123456789:SECRET-BOT-TOKEN", "-1001234", client=client)
        with caplog.at_level(logging.INFO):
            delivery = notifier.send("offer detected")
    finally:
        client.close()

    assert delivery.ok
    assert [record.name for record in caplog.records if record.name.startswith("http")] == []
    assert "SECRET-BOT-TOKEN" not in caplog.text


def test_configure_logging_pins_http_client_loggers_even_at_debug(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A DEBUG pass must not start printing request lines again."""
    configure_logging("DEBUG")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        with caplog.at_level(logging.DEBUG):
            response = client.get("https://api.telegram.org/bot123456789:SECRET-BOT-TOKEN")
    finally:
        client.close()

    assert response.status_code == 200
    assert "SECRET-BOT-TOKEN" not in caplog.text


class CrashingStore:
    """Store that fails the way a broken credential or a Firestore error does."""

    def list_products(self) -> list[Product]:
        raise ValueError("Service account info was not in the expected format")


def test_main_returns_failed_when_an_unexpected_error_crashes_a_pass(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A crash must not collide with exit code 1, which means "partial" to a scheduler."""

    def load(cls: type[Settings], dotenv_path: str = ".env") -> Settings:
        return Settings(request_delay_seconds=0.0)

    monkeypatch.setattr(Settings, "load", classmethod(load))
    caplog.set_level(logging.ERROR, logger="ps5_monitor")

    client = make_client()
    try:
        code = main(
            ["run"],
            store=CrashingStore(),
            notifier=RecordingNotifier(),
            http_client=client,
        )
    finally:
        client.close()

    assert code == 2
    assert "unexpected error while running run" in caplog.text
    assert [record for record in caplog.records if record.exc_info]


def test_main_still_maps_a_configuration_error_to_three(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The new catch-all must not swallow the documented configuration exit code."""
    def load(cls: type[Settings], dotenv_path: str = ".env") -> Settings:
        raise ConfigError("TELEGRAM_BOT_TOKEN is required")

    monkeypatch.setattr(Settings, "load", classmethod(load))

    assert main(["run"]) == 3
