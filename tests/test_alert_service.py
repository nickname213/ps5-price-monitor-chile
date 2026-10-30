"""Offline tests for the alert policy, stats updates, and message formatting."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ps5_monitor.alert_service import (
    AlertPolicy,
    apply_offer,
    format_alert_message,
    format_clp,
    register_alert,
)
from ps5_monitor.config import Settings
from ps5_monitor.models import (
    AlertReason,
    Availability,
    Edition,
    Offer,
    PriceStats,
    Product,
)

NOW = datetime(2026, 10, 30, 12, 0, tzinfo=timezone.utc)
PRODUCT_ID = "ps5-slim-standard"
STORE_ID = "paris"
DEFAULT_URL = "https://www.paris.cl/playstation-5-slim"


def make_product(
    target_price_clp: int = 500_000,
    *,
    name: str = "PlayStation 5 Slim",
) -> Product:
    """Return the tracked product used by these tests."""
    return Product(
        id=PRODUCT_ID,
        name=name,
        edition=Edition.STANDARD,
        target_price_clp=target_price_clp,
    )


def make_offer(
    price_clp: int = 450_000,
    *,
    availability: Availability = Availability.IN_STOCK,
    observed_at: datetime = NOW,
    store_name: str = "París",
    url: str = DEFAULT_URL,
) -> Offer:
    """Return one normalized offer for the tracked product."""
    return Offer(
        product_id=PRODUCT_ID,
        source_id="paris-ps5-slim-standard",
        store_id=STORE_ID,
        store_name=store_name,
        price_clp=price_clp,
        availability=availability,
        url=url,
        observed_at=observed_at,
    )


def make_stats(
    *,
    last_price_clp: int | None = None,
    previous_price_clp: int | None = None,
    last_availability: Availability | None = None,
    last_observed_at: datetime | None = None,
    lowest_price_clp: int | None = None,
    lowest_price_at: datetime | None = None,
    last_alert_at: datetime | None = None,
    last_alert_price_clp: int | None = None,
) -> PriceStats:
    """Return per-store stats with only the fields a test cares about set."""
    return PriceStats(
        product_id=PRODUCT_ID,
        store_id=STORE_ID,
        last_price_clp=last_price_clp,
        previous_price_clp=previous_price_clp,
        last_availability=last_availability,
        last_observed_at=last_observed_at,
        lowest_price_clp=lowest_price_clp,
        lowest_price_at=lowest_price_at,
        last_alert_at=last_alert_at,
        last_alert_price_clp=last_alert_price_clp,
    )


def expected_timestamp(value: datetime) -> str:
    """Render ``value`` the same way the message formatter should."""
    try:
        zone = ZoneInfo("America/Santiago")
    except ZoneInfoNotFoundError:
        zone = timezone.utc
    return value.astimezone(zone).strftime("%Y-%m-%d %H:%M")


# --- decision order and savings ---------------------------------------------


def test_first_offer_below_target_is_a_target_reached_alert() -> None:
    decision = AlertPolicy().evaluate(
        make_product(target_price_clp=500_000),
        make_offer(450_000),
        make_stats(),
        now=NOW,
    )

    assert decision.should_notify is True
    assert decision.reason is AlertReason.TARGET_REACHED
    assert decision.savings_clp == 50_000
    assert decision.savings_pct == 10.0
    assert decision.drop_pct is None
    assert decision.is_new_low is True
    assert decision.suppressed_reason is None


def test_offer_above_target_without_drop_alerts_is_not_notified() -> None:
    decision = AlertPolicy(drop_alert_pct=0.0).evaluate(
        make_product(target_price_clp=400_000),
        make_offer(450_000),
        make_stats(last_price_clp=460_000),
        now=NOW,
    )

    assert decision.should_notify is False
    assert decision.reason is AlertReason.NO_ALERT
    assert decision.suppressed_reason == "price_above_target"
    assert decision.savings_clp == 0
    assert decision.savings_pct == 0.0
    assert decision.drop_pct == 2.2


def test_savings_percentage_guards_non_positive_targets() -> None:
    decision = AlertPolicy().evaluate(
        make_product(target_price_clp=0),
        make_offer(100_000),
        make_stats(),
        now=NOW,
    )

    assert decision.savings_clp == 0
    assert decision.savings_pct == 0.0


# --- cooldown and repeat suppression ----------------------------------------


def test_repeated_price_inside_the_cooldown_is_suppressed() -> None:
    decision = AlertPolicy().evaluate(
        make_product(target_price_clp=600_000),
        make_offer(500_000),
        make_stats(
            last_price_clp=500_000,
            last_alert_at=NOW - timedelta(hours=1),
            last_alert_price_clp=500_000,
        ),
        now=NOW,
    )

    assert decision.should_notify is False
    assert decision.reason is AlertReason.TARGET_REACHED
    assert decision.suppressed_reason == "cooldown_active"


def test_materially_cheaper_price_inside_the_cooldown_still_notifies() -> None:
    decision = AlertPolicy(min_repeat_delta_clp=1000).evaluate(
        make_product(target_price_clp=600_000),
        make_offer(498_000),
        make_stats(
            last_price_clp=500_000,
            last_alert_at=NOW - timedelta(hours=1),
            last_alert_price_clp=500_000,
        ),
        now=NOW,
    )

    assert decision.should_notify is True
    assert decision.reason is AlertReason.TARGET_REACHED
    assert decision.suppressed_reason is None


def test_same_price_outside_the_cooldown_has_no_improvement() -> None:
    decision = AlertPolicy().evaluate(
        make_product(target_price_clp=600_000),
        make_offer(500_000),
        make_stats(
            last_price_clp=500_000,
            last_alert_at=NOW - timedelta(hours=25),
            last_alert_price_clp=500_000,
        ),
        now=NOW,
    )

    assert decision.should_notify is False
    assert decision.reason is AlertReason.TARGET_REACHED
    assert decision.suppressed_reason == "no_price_improvement"


def test_lower_price_outside_the_cooldown_notifies() -> None:
    decision = AlertPolicy().evaluate(
        make_product(target_price_clp=600_000),
        make_offer(490_000),
        make_stats(
            last_price_clp=500_000,
            last_alert_at=NOW - timedelta(hours=25),
            last_alert_price_clp=500_000,
        ),
        now=NOW,
    )

    assert decision.should_notify is True
    assert decision.reason is AlertReason.TARGET_REACHED
    assert decision.suppressed_reason is None


def test_naive_last_alert_timestamp_is_treated_as_utc() -> None:
    decision = AlertPolicy().evaluate(
        make_product(target_price_clp=600_000),
        make_offer(500_000),
        make_stats(
            last_price_clp=500_000,
            last_alert_at=datetime(2026, 10, 30, 11, 0),
            last_alert_price_clp=500_000,
        ),
        now=NOW,
    )

    assert decision.should_notify is False
    assert decision.suppressed_reason == "cooldown_active"


# --- price-drop alerts -------------------------------------------------------


def test_drop_alert_fires_at_or_above_the_configured_threshold() -> None:
    decision = AlertPolicy(drop_alert_pct=10.0).evaluate(
        make_product(target_price_clp=400_000),
        make_offer(425_000),
        make_stats(last_price_clp=500_000, lowest_price_clp=410_000),
        now=NOW,
    )

    assert decision.should_notify is True
    assert decision.reason is AlertReason.PRICE_DROP
    assert decision.drop_pct == 15.0
    assert decision.is_new_low is False


def test_drop_alert_does_not_fire_below_the_configured_threshold() -> None:
    decision = AlertPolicy(drop_alert_pct=10.0).evaluate(
        make_product(target_price_clp=400_000),
        make_offer(475_000),
        make_stats(last_price_clp=500_000, lowest_price_clp=410_000),
        now=NOW,
    )

    assert decision.should_notify is False
    assert decision.reason is AlertReason.NO_ALERT
    assert decision.suppressed_reason == "price_above_target"
    assert decision.drop_pct == 5.0


# --- restock alerts ----------------------------------------------------------


def test_restock_below_target_is_a_back_in_stock_alert() -> None:
    decision = AlertPolicy().evaluate(
        make_product(target_price_clp=600_000),
        make_offer(500_000, availability=Availability.IN_STOCK),
        make_stats(
            last_price_clp=520_000,
            last_availability=Availability.OUT_OF_STOCK,
            lowest_price_clp=510_000,
        ),
        now=NOW,
    )

    assert decision.should_notify is True
    assert decision.reason is AlertReason.BACK_IN_STOCK
    assert decision.suppressed_reason is None


def test_restock_is_still_suppressed_inside_the_cooldown() -> None:
    decision = AlertPolicy().evaluate(
        make_product(target_price_clp=600_000),
        make_offer(500_000, availability=Availability.IN_STOCK),
        make_stats(
            last_price_clp=520_000,
            last_availability=Availability.OUT_OF_STOCK,
            last_alert_at=NOW - timedelta(hours=1),
            last_alert_price_clp=500_000,
        ),
        now=NOW,
    )

    assert decision.should_notify is False
    assert decision.reason is AlertReason.BACK_IN_STOCK
    assert decision.suppressed_reason == "cooldown_active"


def test_restock_outside_the_cooldown_ignores_price_improvement() -> None:
    decision = AlertPolicy().evaluate(
        make_product(target_price_clp=600_000),
        make_offer(500_000, availability=Availability.IN_STOCK),
        make_stats(
            last_price_clp=520_000,
            last_availability=Availability.OUT_OF_STOCK,
            last_alert_at=NOW - timedelta(hours=25),
            last_alert_price_clp=500_000,
        ),
        now=NOW,
    )

    assert decision.should_notify is True
    assert decision.reason is AlertReason.BACK_IN_STOCK
    assert decision.suppressed_reason is None


# --- new-low detection -------------------------------------------------------


def test_is_new_low_is_false_when_a_lower_price_was_already_seen() -> None:
    decision = AlertPolicy().evaluate(
        make_product(target_price_clp=500_000),
        make_offer(450_000),
        make_stats(lowest_price_clp=400_000),
        now=NOW,
    )

    assert decision.is_new_low is False


# --- price stats updates -----------------------------------------------------


def test_apply_offer_tracks_prices_without_mutating_the_input() -> None:
    observed = NOW + timedelta(hours=1)
    stats = make_stats(
        last_price_clp=500_000,
        previous_price_clp=480_000,
        last_availability=Availability.OUT_OF_STOCK,
        last_observed_at=NOW - timedelta(days=1),
        lowest_price_clp=450_000,
        lowest_price_at=NOW - timedelta(days=2),
        last_alert_at=NOW - timedelta(hours=3),
        last_alert_price_clp=500_000,
    )
    offer = make_offer(490_000, observed_at=observed)

    updated = apply_offer(stats, offer)

    assert updated is not stats
    assert updated.previous_price_clp == 500_000
    assert updated.last_price_clp == 490_000
    assert updated.last_availability is Availability.IN_STOCK
    assert updated.last_observed_at == observed
    assert updated.lowest_price_clp == 450_000
    assert updated.lowest_price_at == NOW - timedelta(days=2)
    assert updated.last_alert_at == NOW - timedelta(hours=3)
    assert updated.last_alert_price_clp == 500_000

    assert stats.last_price_clp == 500_000
    assert stats.previous_price_clp == 480_000
    assert stats.last_observed_at == NOW - timedelta(days=1)


def test_apply_offer_records_a_new_all_time_low() -> None:
    stats = make_stats(
        last_price_clp=460_000,
        lowest_price_clp=470_000,
        lowest_price_at=NOW - timedelta(days=1),
    )

    updated = apply_offer(stats, make_offer(450_000, observed_at=NOW))

    assert updated.lowest_price_clp == 450_000
    assert updated.lowest_price_at == NOW
    assert updated.previous_price_clp == 460_000


def test_apply_offer_keeps_previous_price_when_the_price_is_unchanged() -> None:
    stats = make_stats(
        last_price_clp=460_000,
        previous_price_clp=440_000,
        lowest_price_clp=400_000,
        lowest_price_at=NOW - timedelta(days=2),
    )

    updated = apply_offer(stats, make_offer(460_000, observed_at=NOW))

    assert updated.previous_price_clp == 440_000
    assert updated.lowest_price_clp == 400_000
    assert updated.lowest_price_at == NOW - timedelta(days=2)


def test_apply_offer_on_empty_stats_sets_the_first_low() -> None:
    updated = apply_offer(make_stats(), make_offer(500_000, observed_at=NOW))

    assert updated.previous_price_clp is None
    assert updated.last_price_clp == 500_000
    assert updated.lowest_price_clp == 500_000
    assert updated.lowest_price_at == NOW


def test_register_alert_sets_both_alert_fields() -> None:
    decision = AlertPolicy().evaluate(
        make_product(target_price_clp=600_000),
        make_offer(500_000),
        make_stats(),
        now=NOW,
    )
    alert_at = NOW + timedelta(minutes=5)

    updated = register_alert(make_stats(last_price_clp=500_000), decision, alert_at)

    assert updated.last_alert_at == alert_at
    assert updated.last_alert_price_clp == 500_000
    assert updated.last_price_clp == 500_000
    assert updated.product_id == PRODUCT_ID


def test_register_alert_defaults_to_the_observation_timestamp() -> None:
    decision = AlertPolicy().evaluate(
        make_product(target_price_clp=600_000),
        make_offer(500_000),
        make_stats(),
        now=NOW,
    )

    updated = register_alert(make_stats(), decision)

    assert updated.last_alert_at == decision.offer.observed_at


# --- formatting --------------------------------------------------------------


def test_format_clp_uses_chilean_thousands_separators() -> None:
    assert format_clp(499_990) == "$499.990"
    assert format_clp(0) == "$0"


def test_format_alert_message_is_html_safe_and_complete() -> None:
    product = make_product(549_990, name="PS5 <Slim> & Co")
    offer = make_offer(
        499_990,
        store_name="Falabella & Cía",
        url="https://www.falabella.com/ps5?ref=alert",
    )
    decision = AlertPolicy().evaluate(product, offer, make_stats(), now=NOW)

    message = format_alert_message(decision)

    assert "<b>PS5 &lt;Slim&gt; &amp; Co</b>" in message
    assert "<Slim>" not in message
    assert "$499.990 en <b>Falabella &amp; Cía</b>" in message
    assert "Objetivo: $549.990" in message
    assert "Ahorro: $50.000" in message
    assert "(9.1%)" in message
    assert "Mínimo histórico" in message
    assert "Ver oferta:" in message
    assert "https://www.falabella.com/ps5?ref=alert" in message
    assert expected_timestamp(NOW) in message


def test_format_alert_message_renders_the_drop_line() -> None:
    decision = AlertPolicy(drop_alert_pct=10.0).evaluate(
        make_product(target_price_clp=400_000),
        make_offer(425_000),
        make_stats(last_price_clp=500_000),
        now=NOW,
    )

    message = format_alert_message(decision)

    assert "Bajó 15.0% respecto de la última consulta" in message
    assert "Objetivo:" not in message
    assert "Mínimo histórico" in message


def test_format_alert_message_omits_new_low_when_not_a_record() -> None:
    decision = AlertPolicy().evaluate(
        make_product(target_price_clp=500_000),
        make_offer(450_000),
        make_stats(lowest_price_clp=300_000),
        now=NOW,
    )

    assert "Mínimo histórico" not in format_alert_message(decision)


def test_format_alert_message_renders_the_requested_timezone() -> None:
    decision = AlertPolicy().evaluate(
        make_product(target_price_clp=600_000),
        make_offer(500_000),
        make_stats(),
        now=NOW,
    )

    message = format_alert_message(decision, timezone="UTC")

    assert message.splitlines()[-1] == "2026-10-30 12:00"


# --- settings mapping --------------------------------------------------------


def test_alert_policy_from_settings_maps_every_alert_value() -> None:
    settings = Settings(
        alert_cooldown_hours=6,
        drop_alert_pct=12.5,
        min_repeat_delta_clp=2_000,
    )

    policy = AlertPolicy.from_settings(settings)

    assert policy.cooldown_hours == 6
    assert policy.drop_alert_pct == 12.5
    assert policy.min_repeat_delta_clp == 2_000
