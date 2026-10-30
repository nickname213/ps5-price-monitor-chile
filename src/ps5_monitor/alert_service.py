"""Alert policy, price-stat updates, and Telegram-ready message formatting.

``AlertPolicy.evaluate`` is pure: callers pass the stored ``PriceStats`` and the fresh
``Offer`` and receive an ``AlertDecision``. ``apply_offer`` and ``register_alert`` return
new ``PriceStats`` values so orchestration can persist them without in-place mutation.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone as dt_timezone, tzinfo
from html import escape
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ps5_monitor.config import Settings
from ps5_monitor.models import (
    AlertDecision,
    AlertReason,
    Availability,
    Offer,
    PriceStats,
    Product,
    utcnow,
)

_REASON_EMOJI = {
    AlertReason.TARGET_REACHED: "🎯",
    AlertReason.PRICE_DROP: "📉",
    AlertReason.BACK_IN_STOCK: "🔄",
    AlertReason.NO_ALERT: "ℹ️",
}


def format_clp(value: int) -> str:
    """Format an integer CLP amount with Chilean thousands separators."""
    return f"${value:,}".replace(",", ".")


def _as_utc(value: datetime) -> datetime:
    """Return ``value`` as an aware UTC datetime, assuming UTC when naive."""
    if value.tzinfo is None:
        return value.replace(tzinfo=dt_timezone.utc)
    return value.astimezone(dt_timezone.utc)


def _format_pct(value: float) -> str:
    """Render a percentage with one decimal place and a percent sign."""
    return f"{value:.1f}%"


def _resolve_zone(name: str) -> tzinfo:
    """Return the requested IANA zone, falling back to UTC when unavailable."""
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return dt_timezone.utc


def _format_timestamp(value: datetime, zone_name: str) -> str:
    """Render ``value`` in ``zone_name`` using the alert message layout."""
    return _as_utc(value).astimezone(_resolve_zone(zone_name)).strftime("%Y-%m-%d %H:%M")


class AlertPolicy:
    """Decide whether an offer deserves a notification."""

    def __init__(
        self,
        *,
        cooldown_hours: int = 24,
        drop_alert_pct: float = 0.0,
        min_repeat_delta_clp: int = 1000,
    ) -> None:
        self.cooldown_hours = cooldown_hours
        self.drop_alert_pct = drop_alert_pct
        self.min_repeat_delta_clp = min_repeat_delta_clp

    @classmethod
    def from_settings(cls, settings: Settings) -> AlertPolicy:
        """Build a policy from the runtime settings."""
        return cls(
            cooldown_hours=settings.alert_cooldown_hours,
            drop_alert_pct=settings.drop_alert_pct,
            min_repeat_delta_clp=settings.min_repeat_delta_clp,
        )

    def evaluate(
        self,
        product: Product,
        offer: Offer,
        stats: PriceStats,
        *,
        now: datetime | None = None,
    ) -> AlertDecision:
        """Evaluate ``offer`` against ``product`` and the stored ``stats``."""
        price = offer.price_clp
        target = product.target_price_clp
        savings_clp = max(target - price, 0)
        savings_pct = round(savings_clp / target * 100, 1) if target > 0 else 0.0
        is_new_low = stats.lowest_price_clp is None or price < stats.lowest_price_clp
        drop_pct = self._drop_pct(stats.last_price_clp, price)
        restocked = (
            offer.availability is Availability.IN_STOCK
            and stats.last_availability is Availability.OUT_OF_STOCK
        )
        evaluated_at = utcnow() if now is None else now

        if price <= target:
            reason = AlertReason.BACK_IN_STOCK if restocked else AlertReason.TARGET_REACHED
        elif (
            self.drop_alert_pct > 0
            and drop_pct is not None
            and drop_pct >= self.drop_alert_pct
        ):
            reason = AlertReason.PRICE_DROP
        else:
            return AlertDecision(
                should_notify=False,
                reason=AlertReason.NO_ALERT,
                product=product,
                offer=offer,
                savings_clp=savings_clp,
                savings_pct=savings_pct,
                drop_pct=drop_pct,
                is_new_low=is_new_low,
                suppressed_reason="price_above_target",
            )

        suppressed_reason = self._suppression(
            stats,
            offer,
            evaluated_at,
            self.cooldown_hours,
            self.min_repeat_delta_clp,
            ignore_price_improvement=reason is AlertReason.BACK_IN_STOCK,
        )
        return AlertDecision(
            should_notify=suppressed_reason is None,
            reason=reason,
            product=product,
            offer=offer,
            savings_clp=savings_clp,
            savings_pct=savings_pct,
            drop_pct=drop_pct,
            is_new_low=is_new_low,
            suppressed_reason=suppressed_reason,
        )

    @staticmethod
    def _drop_pct(last_price_clp: int | None, price_clp: int) -> float | None:
        """Return the fall since the last observation, or ``None`` when unusable."""
        if last_price_clp is None or isinstance(last_price_clp, bool) or last_price_clp <= 0:
            return None
        return round((last_price_clp - price_clp) / last_price_clp * 100, 1)

    @staticmethod
    def _suppression(
        stats: PriceStats,
        offer: Offer,
        now: datetime,
        cooldown_hours: int,
        min_repeat_delta_clp: int,
        *,
        ignore_price_improvement: bool,
    ) -> str | None:
        """Return the machine-readable suppression reason, if any."""
        last_alert_at = stats.last_alert_at
        if last_alert_at is None:
            return None

        elapsed = _as_utc(now) - _as_utc(last_alert_at)
        price = offer.price_clp
        last_price = stats.last_alert_price_clp
        if elapsed < timedelta(hours=cooldown_hours):
            improved = (
                last_price is not None and price <= last_price - min_repeat_delta_clp
            )
            return None if improved else "cooldown_active"
        if ignore_price_improvement:
            return None
        if last_price is not None and price >= last_price:
            return "no_price_improvement"
        return None


def apply_offer(stats: PriceStats, offer: Offer) -> PriceStats:
    """Return new stats updated with ``offer``, preserving alert bookkeeping."""
    previous_price_clp = stats.previous_price_clp
    if stats.last_price_clp is not None and stats.last_price_clp != offer.price_clp:
        previous_price_clp = stats.last_price_clp

    lowest_price_clp = stats.lowest_price_clp
    lowest_price_at = stats.lowest_price_at
    if lowest_price_clp is None or offer.price_clp < lowest_price_clp:
        lowest_price_clp = offer.price_clp
        lowest_price_at = offer.observed_at

    return replace(
        stats,
        previous_price_clp=previous_price_clp,
        last_price_clp=offer.price_clp,
        last_availability=offer.availability,
        last_observed_at=offer.observed_at,
        lowest_price_clp=lowest_price_clp,
        lowest_price_at=lowest_price_at,
    )


def register_alert(
    stats: PriceStats,
    decision: AlertDecision,
    at: datetime | None = None,
) -> PriceStats:
    """Return new stats recording that ``decision`` was delivered."""
    return replace(
        stats,
        last_alert_at=at if at is not None else decision.offer.observed_at,
        last_alert_price_clp=decision.offer.price_clp,
    )


def format_alert_message(
    decision: AlertDecision,
    *,
    timezone: str = "America/Santiago",
) -> str:
    """Render a Telegram HTML message ready for ``parse_mode="HTML"``."""
    product_name = escape(decision.product.name, quote=False)
    store_name = escape(decision.offer.store_name, quote=False)
    url = escape(decision.offer.url, quote=False)
    emoji = _REASON_EMOJI.get(decision.reason, "ℹ️")

    lines = [
        f"{emoji} <b>{product_name}</b>",
        f"{format_clp(decision.offer.price_clp)} en <b>{store_name}</b>",
    ]

    if decision.reason in (AlertReason.TARGET_REACHED, AlertReason.BACK_IN_STOCK):
        lines.append(
            f"Objetivo: {format_clp(decision.product.target_price_clp)}"
            f" · Ahorro: {format_clp(decision.savings_clp)}"
            f" ({_format_pct(decision.savings_pct)})"
        )
    elif decision.reason is AlertReason.PRICE_DROP:
        drop_pct = decision.drop_pct if decision.drop_pct is not None else 0.0
        lines.append(
            f"Bajó {_format_pct(drop_pct)} respecto de la última consulta"
        )

    if decision.is_new_low:
        lines.append("Mínimo histórico")

    lines.append("Ver oferta:")
    lines.append(url)
    lines.append(_format_timestamp(decision.offer.observed_at, timezone))
    return "\n".join(lines)



from datetime import datetime


def format_daily_summary(
    entries,
    *,
    started_at,
    timezone="America/Santiago",
    errors=(),
    alerts_sent=0,
):
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(timezone)
    except Exception:  # noqa: BLE001
        tz = started_at.tzinfo or __import__("datetime").timezone.utc
    local = started_at.astimezone(tz) if started_at.tzinfo else started_at
    date_str = local.strftime("%Y-%m-%d")
    time_str = local.strftime("%H:%M")

    from html import escape

    lines = [
        "<h2>Resumen diario - PS5 Price Monitor Chile</h2>",
        "<p>Consulta del %s a las %s (%s).</p>" % (date_str, time_str, timezone),
    ]

    if entries:
        lines.append("<table border='1' cellpadding='4' cellspacing='0'>")
        lines.append(
            "<tr><th>Producto</th><th>Tienda</th><th>Precio</th>"
            "<th>Objetivo</th><th>Estado</th><th>Comprar</th></tr>"
        )
        for product, offer, decision in entries:
            status = "OFERTA" if decision.should_notify else "sin oferta"
            safe_url = escape(offer.url, quote=True)
            lines.append(
                "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td>"
                "<td><a href=\"%s\">Link</a></td></tr>"
                % (
                    escape(product.name, quote=False),
                    escape(offer.store_name, quote=False),
                    format_clp(offer.price_clp),
                    format_clp(product.target_price_clp),
                    status,
                    safe_url,
                )
            )
        lines.append("</table>")
    else:
        lines.append("<p>No se obtuvieron ofertas en esta consulta.</p>")

    detected = sum(1 for _, _, d in entries if d.should_notify)
    lines.append(
        "<p>Ofertas detectadas: %d &middot; Alertas enviadas: %d</p>"
        % (detected, alerts_sent)
    )
    if errors:
        lines.append("<p>Fuentes con error:</p><ul>")
        for error in errors:
            lines.append("<li>%s</li>" % escape(str(error), quote=False))
        lines.append("</ul>")
    lines.append("<p>Proxima consulta manana a las 08:00 (hora de Chile).</p>")
    return "\n".join(lines)
