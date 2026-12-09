"""Monitor orchestration and command-line entrypoint.

``run_monitor`` is the single place where a fetch, persistence, alert evaluation, and
notification pipeline is assembled. Every collaborator is injected so the whole flow is
testable offline: the CLI only wires the concrete Firestore repository, HTTP client, and
notifier from ``Settings``.

The CLI exposes three subcommands: ``run`` (one monitoring pass), ``seed`` (upsert the
YAML catalog), and ``check-config`` (offline configuration validation). Exit codes are
stable so a scheduled task can alert on them: ``0`` ok, ``1`` partial, ``2`` failed /
usage error / unexpected crash, ``3`` configuration error.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from ps5_monitor.alert_service import (
    AlertDecision,
    AlertPolicy,
    apply_offer,
    format_alert_message,
    format_daily_summary,
    register_alert,
)
from ps5_monitor.catalog import Catalog, CatalogError, load_catalog
from ps5_monitor.config import ConfigError, Settings
from ps5_monitor.firebase_service import FirestorePriceStore, PriceStore
from ps5_monitor.models import AlertStatus, Offer, Product, RunSummary, Source, utcnow
from ps5_monitor.notifications import (
    Notifier,
    TelegramNotifier,
    build_email_notifier,
    build_notifier,
)
from ps5_monitor.price_sources import PriceSourceAdapter, build_adapter, fetch_all

LOGGER = logging.getLogger("ps5_monitor")

_EXIT_CODES = {"ok": 0, "partial": 1, "failed": 2}
_CONFIG_EXIT_CODE = 3
_TELEGRAM_TEST_MESSAGE = "ps5-price-monitor-chile: prueba de configuración"
# The Telegram Bot API puts the bot token in the request URL, and the HTTP client loggers
# print full URLs at INFO. Pinning them to WARNING keeps a credential out of every log.
_HTTP_CLIENT_LOGGERS = ("httpx", "httpcore")


def _as_utc(value: datetime) -> datetime:
    """Return ``value`` as an aware UTC datetime, assuming UTC when naive."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def build_run_id(now: datetime) -> str:
    """Return the compact UTC run id used for the ``runs/{run_id}`` document."""
    return _as_utc(now).strftime("%Y%m%dT%H%M%SZ")


def configure_logging(level: str) -> None:
    """Configure root logging with the format used by scheduled tasks."""
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Applied after basicConfig so even a DEBUG root level cannot leak a bot token, which
    # lives inside the request URL those loggers print.
    for name in _HTTP_CLIENT_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


# --- orchestration -----------------------------------------------------------


def _select_products(
    products: Sequence[Product],
    requested: Sequence[str] | None,
) -> list[Product]:
    """Return the active products, optionally restricted to ``requested`` ids."""
    active = [product for product in products if product.active]
    if requested is None:
        return active
    wanted = set(requested)
    known = {product.id for product in active}
    for missing in sorted(wanted - known):
        LOGGER.warning("ignoring unknown product id %s", missing)
    return [product for product in active if product.id in wanted]


def _select_sources(
    sources: Sequence[Source],
    requested: Sequence[str] | None,
) -> list[Source]:
    """Return the enabled sources, optionally restricted to ``requested`` ids."""
    enabled = [source for source in sources if source.enabled]
    if requested is None:
        return enabled
    wanted = set(requested)
    known = {source.id for source in enabled}
    for missing in sorted(wanted - known):
        LOGGER.warning("ignoring unknown source id %s", missing)
    return [source for source in enabled if source.id in wanted]


def run_monitor(
    *,
    settings: Settings,
    store: PriceStore,
    notifier: Notifier,
    client: httpx.Client,
    policy: AlertPolicy | None = None,
    adapter_factory: Callable[[str], PriceSourceAdapter] = build_adapter,
    now: datetime | None = None,
    product_ids: Sequence[str] | None = None,
    source_ids: Sequence[str] | None = None,
    dry_run: bool = False,
    send_daily_summary: bool = False,
) -> RunSummary:
    """Run one monitoring pass and return its aggregated summary.

    Each source failure is recorded and reported without aborting the run. When
    ``dry_run`` is set, no writes happen through ``store`` and the notifier is never
    called, but the summary still reports what would have happened.
    """
    started_at = utcnow() if now is None else _as_utc(now)
    run_id = build_run_id(started_at)
    if policy is None:
        policy = AlertPolicy.from_settings(settings)

    products = _select_products(store.list_products(), product_ids)
    sources = _select_sources(store.list_sources(), source_ids)
    products_by_id = {product.id: product for product in products}
    sources = [source for source in sources if source.product_id in products_by_id]

    if not dry_run:
        store.start_run(run_id, started_at)

    results = fetch_all(
        sources,
        client,
        adapter_factory=adapter_factory,
        delay_seconds=settings.request_delay_seconds,
    )

    errors: list[str] = []
    offers_persisted = 0
    alerts_detected = 0
    alerts_sent = 0
    alerts_failed = 0
    sources_ok = 0
    seen_entries: list[tuple[Product, Offer, AlertDecision]] = []

    for result in results:
        if not dry_run:
            store.update_source_status(
                result.source.id,
                ok=result.ok,
                at=started_at,
                error=result.error,
                price_clp=result.offer.price_clp if result.offer is not None else None,
            )
        if result.ok:
            sources_ok += 1
            continue
        error_text = result.error or "unknown error"
        errors.append(f"{result.source.id}: {error_text}")
        LOGGER.warning("source %s failed: %s", result.source.id, error_text)

    for result in results:
        if not result.ok or result.offer is None:
            continue
        offer = result.offer
        product = products_by_id.get(offer.product_id)
        if product is None:
            message = f"unknown product {offer.product_id!r}"
            errors.append(f"{result.source.id}: {message}")
            LOGGER.warning("source %s returned an offer for %s", result.source.id, message)
            continue

        stats = store.get_stats(product.id, offer.store_id)
        decision = policy.evaluate(product, offer, stats, now=started_at)

        seen_entries.append((product, offer, decision))

        if not dry_run and store.record_offer(offer):
            offers_persisted += 1

        if decision.should_notify:
            alerts_detected += 1
            if dry_run:
                LOGGER.info(
                    "dry-run: would notify %s at %s (%s)",
                    product.id,
                    offer.store_id,
                    decision.reason.value,
                )
            else:
                text = format_alert_message(decision)
                delivery = notifier.send(text)
                if delivery.ok:
                    store.record_alert(decision, delivery.channel, AlertStatus.SENT)
                    alerts_sent += 1
                    stats = register_alert(stats, decision, at=started_at)
                else:
                    store.record_alert(
                        decision,
                        delivery.channel,
                        AlertStatus.FAILED,
                        delivery.detail,
                    )
                    alerts_failed += 1
                    errors.append(
                        f"notify {product.id}@{offer.store_id}: {delivery.detail}"
                    )
                    LOGGER.warning(
                        "notification for %s at %s failed: %s",
                        product.id,
                        offer.store_id,
                        delivery.detail,
                    )

        # Save stats even when the history dedup rule skipped the offer so the heartbeat
        # and the last-seen state stay fresh.
        if not dry_run:
            store.save_stats(apply_offer(stats, offer))

        suppressed = (
            f" suppressed={decision.suppressed_reason}"
            if decision.suppressed_reason
            else ""
        )
        LOGGER.info(
            "offer %s at %s: %s CLP reason=%s%s",
            product.id,
            offer.store_id,
            offer.price_clp,
            decision.reason.value,
            suppressed,
        )

    sources_total = len(sources)
    if send_daily_summary:
        digest_notifier = build_email_notifier(settings)
        if digest_notifier is None:
            digest_notifier = notifier
        digest_text = format_daily_summary(
            seen_entries,
            started_at=started_at,
            errors=errors,
            alerts_sent=alerts_sent,
        )
        if dry_run:
            LOGGER.info("dry-run: would send daily summary (%d entries)", len(seen_entries))
        else:
            delivery = digest_notifier.send(digest_text)
            if not delivery.ok:
                errors.append(f"daily summary: {delivery.detail}")
                LOGGER.warning("daily summary delivery failed: %s", delivery.detail)
            else:
                LOGGER.info("daily summary sent via %s", delivery.channel)

    if not errors:
        status = "ok"
    elif sources_ok > 0:
        status = "partial"
    else:
        status = "failed" if sources_total > 0 else "ok"

    summary = RunSummary(
        run_id=run_id,
        started_at=started_at,
        finished_at=utcnow(),
        status=status,
        products=len(products),
        sources_total=sources_total,
        sources_ok=sources_ok,
        sources_failed=sources_total - sources_ok,
        offers_persisted=offers_persisted,
        alerts_sent=alerts_sent,
        alerts_failed=alerts_failed,
        errors=tuple(errors),
        alerts_detected=alerts_detected,
        dry_run=dry_run,
    )
    if not dry_run:
        store.finish_run(summary)
    return summary


def seed_catalog(*, store: Any, catalog: Catalog, dry_run: bool = False) -> dict[str, int]:
    """Upsert stores, products, and sources into ``store`` and return the counts.

    ``store`` is typed as ``Any`` because the CLI may receive a lightweight fake; the
    upsert methods are validated up front so a read-only store fails before any write.
    """
    for method_name in ("upsert_store", "upsert_product", "upsert_source"):
        if not callable(getattr(store, method_name, None)):
            raise RuntimeError(
                f"store does not implement {method_name}(); seeding needs a writable store"
            )
    if not dry_run:
        for store_item in catalog.stores:
            store.upsert_store(store_item)
        for product in catalog.products:
            store.upsert_product(product)
        for source in catalog.sources:
            store.upsert_source(source)
    return {
        "stores": len(catalog.stores),
        "products": len(catalog.products),
        "sources": len(catalog.sources),
    }


# --- CLI helpers -------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    """Build the argparse tree for the ``run``, ``seed``, and ``check-config`` commands."""
    parser = argparse.ArgumentParser(
        prog="ps5_monitor.main",
        description=(
            "ps5-price-monitor-chile: track PlayStation 5 prices in Chilean stores "
            "and notify through Telegram."
        ),
    )
    parser.add_argument(
        "--log-level",
        default=None,
        metavar="LEVEL",
        help="Logging level: DEBUG, INFO, WARNING, or ERROR.",
    )
    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    run_parser = subparsers.add_parser(
        "run",
        help="Fetch every enabled source once and send alerts.",
    )
    run_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch prices but never write to the store or send notifications.",
    )
    run_parser.add_argument(
        "--product",
        action="append",
        default=None,
        metavar="ID",
        help="Track only this product id. Repeat for several products.",
    )
    run_parser.add_argument(
        "--source",
        action="append",
        default=None,
        metavar="ID",
        help="Fetch only this source id. Repeat for several sources.",
    )
    run_parser.add_argument(
        "--now",
        default=None,
        metavar="ISO8601",
        help="Override the run timestamp. Naive values are assumed to be UTC.",
    )
    run_parser.add_argument(
        "--daily-summary",
        action="store_true",
        help="Send a daily digest email (or via the configured notifier) after the run.",
    )

    seed_parser = subparsers.add_parser(
        "seed",
        help="Upsert the YAML catalog into Firestore.",
    )
    seed_parser.add_argument(
        "--catalog",
        default=None,
        metavar="PATH",
        help="Catalog file to load. Defaults to SOURCES_CONFIG_PATH.",
    )
    seed_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate the catalog without writing anything.",
    )

    check_parser = subparsers.add_parser(
        "check-config",
        help="Validate settings, the catalog, credentials, and Telegram.",
    )
    check_parser.add_argument(
        "--test-telegram",
        action="store_true",
        help="Send a test message through the configured Telegram notifier.",
    )
    return parser


def _parse_now(value: str | None) -> datetime | None:
    """Parse ``--now`` as ISO-8601, assuming UTC when no offset is present."""
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ConfigError(
            f"--now must be an ISO-8601 timestamp, got {value!r}"
        ) from exc
    return _as_utc(parsed)


def _close(resource: Any) -> None:
    """Close ``resource`` when it exposes a callable ``close``."""
    close = getattr(resource, "close", None)
    if callable(close):
        close()


def _print_summary(summary: RunSummary) -> None:
    """Print the human-readable summary block shown after a run."""
    print(f"run {summary.run_id}: {summary.status}")
    print(f"  products: {summary.products}")
    print(f"  sources: {summary.sources_ok} ok, {summary.sources_failed} failed")
    print(f"  offers persisted: {summary.offers_persisted}")
    print(
        f"  alerts: {summary.alerts_detected} detected, "
        f"{summary.alerts_sent} sent, {summary.alerts_failed} failed"
    )
    if summary.dry_run:
        print("  mode: dry run (no writes, no notifications)")
    if summary.errors:
        print("  errors:")
        for error in summary.errors:
            print(f"    - {error}")


def _handle_run(
    args: argparse.Namespace,
    *,
    store: Any | None,
    notifier: Notifier | None,
    http_client: httpx.Client | None,
) -> int:
    """Execute the ``run`` subcommand and return its exit code."""
    settings = Settings.load()
    configure_logging(args.log_level or settings.log_level)
    now = _parse_now(args.now)
    dry_run = bool(args.dry_run or settings.dry_run)

    owned_client: httpx.Client | None = None
    owned_notifier: Notifier | None = None
    try:
        price_store = store
        if price_store is None:
            price_store = FirestorePriceStore.from_settings(settings)

        selected_notifier = notifier
        if selected_notifier is None:
            selected_notifier = build_notifier(settings)
            owned_notifier = selected_notifier

        selected_client = http_client
        if selected_client is None:
            owned_client = httpx.Client(
                timeout=settings.http_timeout_seconds,
                headers={"User-Agent": settings.http_user_agent},
                follow_redirects=True,
            )
            selected_client = owned_client

        summary = run_monitor(
            settings=settings,
            store=price_store,
            notifier=selected_notifier,
            client=selected_client,
            now=now,
            product_ids=args.product,
            source_ids=args.source,
            dry_run=dry_run,
            send_daily_summary=bool(args.daily_summary),
        )
        _print_summary(summary)
        return _EXIT_CODES.get(summary.status, 2)
    finally:
        if owned_client is not None:
            owned_client.close()
        if owned_notifier is not None:
            _close(owned_notifier)


def _handle_seed(args: argparse.Namespace, *, store: Any | None) -> int:
    """Execute the ``seed`` subcommand and return its exit code."""
    settings = Settings.load()
    configure_logging(args.log_level or settings.log_level)
    catalog_path = args.catalog or settings.sources_config_path
    catalog = load_catalog(catalog_path)
    dry_run = bool(args.dry_run or settings.dry_run)

    target = store
    if target is None:
        target = FirestorePriceStore.from_settings(settings)

    try:
        counts = seed_catalog(store=target, catalog=catalog, dry_run=dry_run)
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return _CONFIG_EXIT_CODE

    mode = " (dry run)" if dry_run else ""
    print(
        f"seeded{mode}: {counts['stores']} stores, {counts['products']} products, "
        f"{counts['sources']} sources"
    )
    return 0


def _test_telegram(settings: Settings, notifier: Notifier | None) -> int:
    """Send the configuration test message and return the number of problems found."""
    sender = notifier
    owned: Notifier | None = None
    if sender is None:
        try:
            token, chat_id = settings.require_telegram()
        except ConfigError as exc:
            print(f"  telegram test: ERROR: {exc}", file=sys.stderr)
            return 1
        sender = TelegramNotifier(
            token,
            chat_id,
            timeout=settings.http_timeout_seconds,
        )
        owned = sender

    try:
        delivery = sender.send(_TELEGRAM_TEST_MESSAGE)
    finally:
        if owned is not None:
            _close(owned)

    if delivery.ok:
        print(f"  telegram test: OK via {delivery.channel}")
        return 0
    print(
        f"  telegram test: FAILED via {delivery.channel}: {delivery.detail}",
        file=sys.stderr,
    )
    return 1


def _handle_check_config(args: argparse.Namespace, *, notifier: Notifier | None) -> int:
    """Execute the ``check-config`` subcommand and return its exit code."""
    settings = Settings.load()
    configure_logging(args.log_level or settings.log_level)
    problems = 0

    print("Configuration check")
    try:
        catalog = load_catalog(settings.sources_config_path)
    except (CatalogError, OSError) as exc:
        print(f"  catalog: ERROR: {exc}", file=sys.stderr)
        return _CONFIG_EXIT_CODE
    print(
        f"  catalog: OK ({len(catalog.products)} products, "
        f"{len(catalog.stores)} stores, {len(catalog.sources)} sources)"
    )

    credentials = settings.resolve_credentials_path()
    if credentials is None:
        print("  firestore credentials: not set (application default credentials)")
    elif Path(credentials).is_file():
        print(f"  firestore credentials: OK ({credentials})")
    else:
        print(f"  firestore credentials: MISSING ({credentials})", file=sys.stderr)
        problems += 1

    if settings.telegram_bot_token and settings.telegram_chat_id:
        print("  telegram: configured")
    else:
        LOGGER.warning(
            "Telegram is not configured; alerts will be skipped. Set "
            "TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env."
        )

    if args.test_telegram:
        problems += _test_telegram(settings, notifier)

    if problems:
        print(
            f"configuration check failed with {problems} problem(s)",
            file=sys.stderr,
        )
        return _CONFIG_EXIT_CODE
    print("configuration: OK")
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    store: Any | None = None,
    notifier: Notifier | None = None,
    http_client: httpx.Client | None = None,
) -> int:
    """Parse ``argv``, dispatch the requested subcommand, and return its exit code."""
    parser = _build_parser()
    try:
        args = parser.parse_args(None if argv is None else list(argv))
    except SystemExit as exc:
        # argparse exits for ``--help`` and usage errors; keep ``main`` return-based.
        return exc.code if isinstance(exc.code, int) else 0

    if args.command is None:
        parser.print_help()
        return 2

    try:
        if args.command == "run":
            return _handle_run(
                args,
                store=store,
                notifier=notifier,
                http_client=http_client,
            )
        if args.command == "seed":
            return _handle_seed(args, store=store)
        if args.command == "check-config":
            return _handle_check_config(args, notifier=notifier)
    except (ConfigError, CatalogError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return _CONFIG_EXIT_CODE
    except Exception:
        # Anything else is a bug or an upstream failure. Left alone it would exit with the
        # interpreter's default 1, which the contract reserves for a partial pass, so an
        # unattended schedule could never tell a crash from a store that changed its markup.
        LOGGER.exception("unexpected error while running %s", args.command)
        return _EXIT_CODES["failed"]

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
