"""Price-source adapters that convert remote listings into normalized offers.

Adapters never touch global state: the caller injects an ``httpx.Client`` so the whole
module is testable with ``httpx.MockTransport``. Adapter failures raise ``SourceError``;
``fetch_source`` and ``fetch_all`` turn those into ``SourceResult`` values so one broken
store cannot abort a monitor run.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from html import unescape as _html_unescape
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable

import httpx
from bs4 import BeautifulSoup

from ps5_monitor.models import Availability, Offer, Source, SourceResult, utcnow

MERCADOLIBRE_TOKEN_ENV = "MERCADOLIBRE_ACCESS_TOKEN"
_MAX_BODY_PREVIEW = 200
_NON_PRICE_CHARS_RE = re.compile(r"[^0-9.,]")

_OUT_OF_STOCK_MARKERS: tuple[str, ...] = (
    "outofstock",
    "out of stock",
    "out_of_stock",
    "agotado",
    "sin stock",
    "no disponible",
    "soldout",
    "sold out",
    "unavailable",
)
_IN_STOCK_MARKERS: tuple[str, ...] = (
    "instock",
    "in stock",
    "in_stock",
    "disponible",
    "available",
    "con stock",
    "hay stock",
)


class SourceError(RuntimeError):
    """Raised when a source cannot produce a usable offer."""


@dataclass(frozen=True, slots=True)
class ExtractedPrice:
    """A price extracted from HTML before it is tied to a specific ``Source``."""

    price_clp: int
    raw_price: str | None = None
    in_stock: bool | None = None
    url: str | None = None
    title: str | None = None
    currency: str = "CLP"


def normalize_text(value: str) -> str:
    """Return a lowercase, accent-free, whitespace-collapsed version of ``value``."""
    decomposed = unicodedata.normalize("NFKD", value)
    without_marks = "".join(char for char in decomposed if not unicodedata.combining(char))
    return " ".join(without_marks.lower().split())


def parse_clp(raw: str | int | float | None) -> int | None:
    """Parse a Chilean peso amount into a positive integer, or ``None`` when unusable."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, float):
        if not math.isfinite(raw) or raw <= 0:
            return None
        return int(round(raw))
    if not isinstance(raw, str):
        return None
    return _parse_clp_text(raw)


def _parse_clp_text(raw: str) -> int | None:
    text = raw.strip()
    if not text:
        return None
    negative = text.startswith("-")
    cleaned = _NON_PRICE_CHARS_RE.sub("", text)
    if not any(char.isdigit() for char in cleaned):
        return None
    cleaned = _normalize_price_separators(cleaned)
    try:
        value = float(cleaned)
    except ValueError:
        return None
    if negative:
        value = -value
    result = int(round(value))
    return result if result > 0 else None


def _normalize_price_separators(cleaned: str) -> str:
    """Turn locale-formatted thousands/decimal separators into a plain float string."""
    has_dot = "." in cleaned
    has_comma = "," in cleaned
    if has_dot and has_comma:
        decimal_sep = "." if cleaned.rfind(".") > cleaned.rfind(",") else ","
        thousands_sep = "," if decimal_sep == "." else "."
        without_thousands = cleaned.replace(thousands_sep, "")
        return without_thousands.replace(decimal_sep, ".")
    separator = "." if has_dot else ("," if has_comma else "")
    if not separator:
        return cleaned
    if cleaned.count(separator) > 1:
        return cleaned.replace(separator, "")
    before, _, after = cleaned.partition(separator)
    if len(after) == 3 and before:
        return before + after
    if len(after) in (1, 2):
        return before + "." + after
    return before + after


def parse_availability(raw: str | None) -> Availability:
    """Map free-form availability text to ``Availability``, preferring out-of-stock markers."""
    if raw is None:
        return Availability.UNKNOWN
    normalized = normalize_text(raw)
    if not normalized:
        return Availability.UNKNOWN
    if any(marker in normalized for marker in _OUT_OF_STOCK_MARKERS):
        return Availability.OUT_OF_STOCK
    if any(marker in normalized for marker in _IN_STOCK_MARKERS):
        return Availability.IN_STOCK
    return Availability.UNKNOWN


@runtime_checkable
class PriceSourceAdapter(Protocol):
    """Contract implemented by every concrete price source."""

    name: str

    def fetch(self, source: Source, client: httpx.Client) -> Offer: ...


def _as_text(value: Any) -> str | None:
    """Return a stripped string, treating non-strings and blanks as absent."""
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _option_str(options: Mapping[str, Any], key: str) -> str | None:
    return _as_text(options.get(key))


def _option_identifier(options: Mapping[str, Any], key: str) -> str | None:
    value = options.get(key)
    if value is None or isinstance(value, bool):
        return None
    return str(value).strip() or None


def _option_int(options: Mapping[str, Any], key: str, default: int) -> int:
    value = options.get(key, default)
    if isinstance(value, bool):
        raise SourceError(f"Option {key!r} must be an integer, got {value!r}")
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise SourceError(f"Option {key!r} must be an integer, got {value!r}") from exc


def _option_terms(options: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = options.get(key)
    if isinstance(value, str):
        raw_terms: Sequence[Any] = [value]
    elif isinstance(value, (list, tuple)):
        raw_terms = value
    else:
        return ()
    return tuple(
        normalize_text(term) for term in raw_terms if isinstance(term, str) and term.strip()
    )


def _availability_from_quantity(value: Any) -> Availability:
    try:
        quantity = int(value)
    except (TypeError, ValueError):
        return Availability.OUT_OF_STOCK
    return Availability.IN_STOCK if quantity > 0 else Availability.OUT_OF_STOCK


def _in_stock_flag(value: Any) -> bool | None:
    if not isinstance(value, str):
        return None
    availability = parse_availability(value)
    if availability is Availability.IN_STOCK:
        return True
    if availability is Availability.OUT_OF_STOCK:
        return False
    return None


def _build_offer(
    source: Source,
    *,
    price_clp: int,
    availability: Availability,
    url: str | None,
    title: str | None,
    raw_price: str | None,
    currency: str | None,
) -> Offer:
    return Offer(
        product_id=source.product_id,
        source_id=source.id,
        store_id=source.store_id,
        store_name=source.store_name,
        price_clp=price_clp,
        availability=availability,
        url=url or source.url,
        observed_at=utcnow(),
        title=title,
        raw_price=raw_price,
        currency=currency or "CLP",
    )


def _candidate_seller_id(candidate: Mapping[str, Any]) -> str | None:
    seller = candidate.get("seller")
    if isinstance(seller, Mapping):
        seller_id = seller.get("id")
        if seller_id is not None:
            return str(seller_id).strip() or None
    direct = candidate.get("seller_id")
    if direct is None:
        return None
    return str(direct).strip() or None


def _title_matches(
    title: str,
    required: Sequence[str],
    required_any: Sequence[str],
    excluded: Sequence[str],
) -> bool:
    """Return True when ``title`` satisfies every configured term rule.

    ``title`` and the terms are already normalized, so matching is accent and case
    insensitive. An empty ``required_any`` sequence imposes no constraint.
    """
    if any(term not in title for term in required):
        return False
    if required_any and not any(term in title for term in required_any):
        return False
    return not any(term in title for term in excluded)


@dataclass(frozen=True, slots=True)
class _ListingFilters:
    """Title and price filters shared by every listing adapter."""

    required_title_terms: tuple[str, ...]
    required_any_terms: tuple[str, ...]
    exclude_title_terms: tuple[str, ...]
    min_price_clp: int | None
    max_price_clp: int | None

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> _ListingFilters:
        return cls(
            required_title_terms=_option_terms(options, "required_title_terms"),
            required_any_terms=_option_terms(options, "required_any_terms"),
            exclude_title_terms=_option_terms(options, "exclude_title_terms"),
            min_price_clp=parse_clp(options.get("min_price_clp")),
            max_price_clp=parse_clp(options.get("max_price_clp")),
        )

    def matches(self, title: str, price_clp: int) -> bool:
        """Return True when a normalized title and price pass every configured rule."""
        if not _title_matches(
            title,
            self.required_title_terms,
            self.required_any_terms,
            self.exclude_title_terms,
        ):
            return False
        if self.min_price_clp is not None and price_clp < self.min_price_clp:
            return False
        if self.max_price_clp is not None and price_clp > self.max_price_clp:
            return False
        return True


@dataclass(frozen=True, slots=True)
class _SearchFilters:
    """Local filters applied to Mercado Libre candidates before selecting a price."""

    condition: str
    listing: _ListingFilters
    seller_id: str | None
    official_store_id: str | None

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> _SearchFilters:
        return cls(
            condition=normalize_text(_option_str(options, "condition") or "new"),
            listing=_ListingFilters.from_options(options),
            seller_id=_option_identifier(options, "seller_id"),
            official_store_id=_option_identifier(options, "official_store_id"),
        )

    def matches(self, candidate: Mapping[str, Any], price_clp: int) -> bool:
        title = normalize_text(_as_text(candidate.get("title")) or "")
        if not self.listing.matches(title, price_clp):
            return False
        # Missing condition data is treated as unknown instead of a mismatch.
        candidate_condition = _as_text(candidate.get("condition"))
        if candidate_condition is not None:
            if normalize_text(candidate_condition) != self.condition:
                return False
        if self.seller_id is not None and _candidate_seller_id(candidate) != self.seller_id:
            return False
        if self.official_store_id is not None:
            official = candidate.get("official_store_id")
            if official is None or str(official).strip() != self.official_store_id:
                return False
        return True


def _no_candidates_error(query: str, results: Sequence[Any]) -> SourceError:
    samples: list[str] = []
    for candidate in results[:3]:
        if isinstance(candidate, Mapping):
            samples.append(f"{candidate.get('title')!r} at {candidate.get('price')!r}")
        else:
            samples.append(repr(candidate))
    detail = "; ".join(samples) if samples else "none"
    return SourceError(
        f"MercadoLibre query {query!r} returned {len(results)} results but 0 survived "
        f"filtering; first results: {detail}"
    )


def _decode_mercadolibre_response(response: httpx.Response) -> Any:
    if response.status_code in (401, 403):
        raise SourceError(
            f"MercadoLibre returned HTTP {response.status_code}: the search API now requires "
            "an access token. Set MERCADOLIBRE_ACCESS_TOKEN in .env (see .env.example) or in "
            "the environment with a valid Mercado Libre application token, then retry."
        )
    if not 200 <= response.status_code < 300:
        preview = response.text[:_MAX_BODY_PREVIEW]
        raise SourceError(f"MercadoLibre returned HTTP {response.status_code}: {preview}")
    try:
        return response.json()
    except ValueError as exc:
        raise SourceError(f"MercadoLibre returned invalid JSON: {exc}") from exc


def _mercadolibre_headers(options: Mapping[str, Any]) -> dict[str, str]:
    token = _option_str(options, "access_token")
    if token is None:
        token = _as_text(os.environ.get(MERCADOLIBRE_TOKEN_ENV))
    if token is None:
        return {}
    return {"Authorization": f"Bearer {token}"}


class MercadoLibreAdapter:
    """Search the Mercado Libre Chile API and keep the cheapest matching console.

    Filtering happens locally because the public search endpoint is only queried with
    ``q`` and ``limit``; ``sort`` is accepted in the config but the cheapest surviving
    offer is always selected here.
    """

    name = "mercadolibre"

    def fetch(self, source: Source, client: httpx.Client) -> Offer:
        options = source.options or {}
        query = _option_str(options, "query")
        if query is None:
            raise SourceError(
                f"MercadoLibre source {source.id!r} is missing the required 'query' option"
            )
        limit = _option_int(options, "limit", 50)
        response = client.get(
            source.url,
            params={"q": query, "limit": limit},
            headers=_mercadolibre_headers(options),
        )
        payload = _decode_mercadolibre_response(response)
        if not isinstance(payload, Mapping):
            raise SourceError(
                f"MercadoLibre returned {type(payload).__name__} instead of a JSON object"
            )
        results = payload.get("results")
        if not isinstance(results, list):
            raise SourceError(f"MercadoLibre response for query {query!r} has no 'results' list")
        filters = _SearchFilters.from_options(options)
        survivors: list[tuple[int, Mapping[str, Any]]] = []
        for candidate in results:
            if not isinstance(candidate, Mapping):
                continue
            price = parse_clp(candidate.get("price"))
            if price is None or not filters.matches(candidate, price):
                continue
            survivors.append((price, candidate))
        if not survivors:
            raise _no_candidates_error(query, results)
        price, chosen = min(survivors, key=lambda item: item[0])
        return Offer(
            product_id=source.product_id,
            source_id=source.id,
            store_id=source.store_id,
            store_name=source.store_name,
            price_clp=price,
            availability=_availability_from_quantity(chosen.get("available_quantity")),
            url=_as_text(chosen.get("permalink")) or source.url,
            observed_at=utcnow(),
            title=_as_text(chosen.get("title")),
            raw_price=str(chosen.get("price")),
            currency="CLP",
        )


def _iter_json_nodes(value: Any) -> Iterator[Mapping[str, Any]]:
    """Yield every mapping in a JSON-LD document, depth first."""
    if isinstance(value, Mapping):
        yield value
        for child in value.values():
            yield from _iter_json_nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from _iter_json_nodes(child)


def _is_product_node(node: Mapping[str, Any]) -> bool:
    node_type = node.get("@type")
    if isinstance(node_type, str):
        return node_type.strip().lower() == "product"
    if isinstance(node_type, list):
        return any(
            isinstance(item, str) and item.strip().lower() == "product" for item in node_type
        )
    return False


def _as_offer_dicts(value: Any) -> list[Mapping[str, Any]]:
    """Normalize a JSON-LD ``offers``/``priceSpecification`` value into a list of dicts."""
    if isinstance(value, Mapping):
        return [value]
    if isinstance(value, list):
        return [item for item in value if isinstance(item, Mapping)]
    return []


def _jsonld_offer_price(offer: Mapping[str, Any]) -> tuple[int, Any, Mapping[str, Any]] | None:
    """Return the lowest positive price of one offer plus the node that carries it."""
    candidates: list[tuple[int, Any, Mapping[str, Any]]] = []
    for key in ("price", "lowPrice"):
        price = parse_clp(offer.get(key))
        if price is not None:
            candidates.append((price, offer.get(key), offer))
    for specification in _as_offer_dicts(offer.get("priceSpecification")):
        for key in ("price", "minPrice"):
            price = parse_clp(specification.get(key))
            if price is not None:
                candidates.append((price, specification.get(key), specification))
    if not candidates:
        return None
    return min(candidates, key=lambda item: item[0])


def _extract_jsonld_product(node: Mapping[str, Any]) -> ExtractedPrice | None:
    offers = _as_offer_dicts(node.get("offers"))
    if not offers:
        return None
    best: tuple[int, Any, Mapping[str, Any], Mapping[str, Any]] | None = None
    for offer in offers:
        price_info = _jsonld_offer_price(offer)
        if price_info is None:
            continue
        price, raw_price, owner = price_info
        if best is None or price < best[0]:
            best = (price, raw_price, owner, offer)
    if best is None:
        return None
    price, raw_price, owner, offer = best
    currency = (
        _as_text(offer.get("priceCurrency"))
        or _as_text(owner.get("priceCurrency"))
        or "CLP"
    )
    availability = _as_text(offer.get("availability")) or _as_text(owner.get("availability"))
    return ExtractedPrice(
        price_clp=price,
        raw_price=str(raw_price),
        in_stock=_in_stock_flag(availability),
        url=_as_text(node.get("url")) or _as_text(offer.get("url")),
        title=_as_text(node.get("name")),
        currency=currency,
    )


def extract_jsonld_offer(html: str) -> ExtractedPrice | None:
    """Return the cheapest schema.org ``Product`` offer found in JSON-LD blocks."""
    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string if script.string is not None else script.get_text()
        if not raw or not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        for node in _iter_json_nodes(payload):
            if not _is_product_node(node):
                continue
            extracted = _extract_jsonld_product(node)
            if extracted is not None:
                return extracted
    return None


def _meta_content(soup: BeautifulSoup, *keys: str) -> str | None:
    """Return the first non-empty meta content for the given keys, in priority order."""
    for key in keys:
        tag = soup.find("meta", attrs={"property": key})
        if tag is None:
            tag = soup.find("meta", attrs={"name": key})
        if tag is None:
            continue
        content = _as_text(tag.get("content"))
        if content is not None:
            return content
    return None


def extract_meta_offer(html: str) -> ExtractedPrice | None:
    """Return a price from Open Graph / product meta tags when present."""
    soup = BeautifulSoup(html, "html.parser")
    raw_price = _meta_content(soup, "product:price:amount", "og:price:amount")
    price = parse_clp(raw_price)
    if price is None:
        return None
    availability = _meta_content(soup, "product:availability", "og:availability")
    return ExtractedPrice(
        price_clp=price,
        raw_price=raw_price,
        in_stock=_in_stock_flag(availability),
        title=_meta_content(soup, "og:title"),
        currency=_meta_content(soup, "product:price:currency", "og:price:currency") or "CLP",
    )


def extract_css_offer(html: str, options: Mapping[str, Any]) -> ExtractedPrice | None:
    """Return a price using the configured CSS selectors, if any."""
    selector = _option_str(options, "price_selector")
    if selector is None:
        return None
    soup = BeautifulSoup(html, "html.parser")
    price_node = soup.select_one(selector)
    if price_node is None:
        return None
    raw_price = price_node.get_text(" ", strip=True)
    price = parse_clp(raw_price)
    if price is None:
        return None
    availability_selector = _option_str(options, "availability_selector")
    availability_node = soup.select_one(availability_selector) if availability_selector else None
    title_selector = _option_str(options, "title_selector")
    title_node = soup.select_one(title_selector) if title_selector else None
    availability_text = (
        availability_node.get_text(" ", strip=True) if availability_node is not None else None
    )
    return ExtractedPrice(
        price_clp=price,
        raw_price=raw_price,
        in_stock=_in_stock_flag(availability_text),
        title=title_node.get_text(" ", strip=True) if title_node is not None else None,
    )


class HtmlProductAdapter:
    """Scrape a product page using JSON-LD, then meta tags, then CSS selectors."""

    name = "html_product"

    def fetch(self, source: Source, client: httpx.Client) -> Offer:
        response = client.get(source.url)
        if not 200 <= response.status_code < 300:
            raise SourceError(
                f"{source.store_name} returned HTTP {response.status_code} for {source.url}"
            )
        html = response.text
        options = source.options or {}
        selector = _option_str(options, "price_selector")
        css_label = f"CSS selector {selector!r}" if selector else "CSS selectors (not configured)"
        strategies: list[tuple[str, Callable[[], ExtractedPrice | None]]] = [
            ("JSON-LD", lambda: extract_jsonld_offer(html)),
            ("meta tags", lambda: extract_meta_offer(html)),
            (css_label, lambda: extract_css_offer(html, options)),
        ]
        attempted: list[str] = []
        for label, extractor in strategies:
            attempted.append(label)
            extracted = extractor()
            if extracted is None or extracted.price_clp <= 0:
                continue
            availability = Availability.UNKNOWN
            if extracted.in_stock is True:
                availability = Availability.IN_STOCK
            elif extracted.in_stock is False:
                availability = Availability.OUT_OF_STOCK
            return _build_offer(
                source,
                price_clp=extracted.price_clp,
                availability=availability,
                url=extracted.url,
                title=extracted.title,
                raw_price=extracted.raw_price,
                currency=extracted.currency,
            )
        raise SourceError(
            f"Could not extract a price from {source.url}; attempted strategies: "
            f"{', '.join(attempted)}"
        )


# --- JSON-LD search listings -------------------------------------------------


def _decode_jsonld_blocks(html_text: str) -> Iterator[Any]:
    """Yield every parsed ``application/ld+json`` payload, skipping malformed blocks.

    Some storefronts HTML-escape the JSON inside the script tag, so each block is
    retried after entity unescaping before it is discarded.
    """
    soup = BeautifulSoup(html_text, "html.parser")
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string if script.string is not None else script.get_text()
        if not raw or not raw.strip():
            continue
        for candidate in (raw, _html_unescape(raw)):
            try:
                yield json.loads(candidate)
                break
            except (json.JSONDecodeError, TypeError):
                continue


def _iter_listing_products(payload: Any) -> Iterator[Mapping[str, Any]]:
    """Yield every schema.org ``Product`` reachable from one JSON-LD payload.

    Handles a bare ``Product``, an ``ItemList`` of ``ListItem``/``Product`` entries, a
    top-level list and a ``@graph`` array. Unknown shapes are ignored instead of raising.
    """
    if isinstance(payload, (list, tuple)):
        for entry in payload:
            yield from _iter_listing_products(entry)
        return
    if not isinstance(payload, Mapping):
        return
    if _is_product_node(payload):
        yield payload
    graph = payload.get("@graph")
    if isinstance(graph, (list, tuple)):
        for entry in graph:
            yield from _iter_listing_products(entry)
    elements = payload.get("itemListElement")
    if isinstance(elements, (list, tuple)):
        for entry in elements:
            yield from _iter_listing_products(entry)
    item = payload.get("item")
    if isinstance(item, (list, tuple, Mapping)):
        yield from _iter_listing_products(item)


@dataclass(frozen=True, slots=True)
class _ListingProduct:
    """One product read from a JSON-LD listing before title/price filtering."""

    name: str | None
    url: str | None
    price_clp: int
    raw_price: str
    currency: str
    availability: Availability


def _listing_product(node: Mapping[str, Any]) -> _ListingProduct | None:
    """Collapse one ``Product`` node into its cheapest suitable offer, if any."""
    parsed: list[tuple[int, str, str, Mapping[str, Any]]] = []
    for offer in _as_offer_dicts(node.get("offers")):
        price = parse_clp(offer.get("price"))
        if price is None:
            continue
        raw_price = offer.get("price")
        currency = (_as_text(offer.get("priceCurrency")) or "").upper()
        parsed.append((price, str(raw_price), currency, offer))
    if not parsed:
        return None
    clp_offers = [entry for entry in parsed if entry[2] in ("", "CLP")]
    price, raw_price, currency, chosen = min(
        clp_offers or parsed, key=lambda entry: entry[0]
    )
    return _ListingProduct(
        name=_as_text(node.get("name")),
        url=_as_text(node.get("url")) or _as_text(chosen.get("url")),
        price_clp=price,
        raw_price=raw_price,
        currency=currency or "CLP",
        availability=parse_availability(_as_text(chosen.get("availability"))),
    )


def _no_listing_candidates_error(
    source: Source,
    products: Sequence[_ListingProduct],
    survivors: Sequence[_ListingProduct],
) -> SourceError:
    samples = "; ".join(
        f"{product.name!r} at {product.price_clp}" for product in products[:3]
    ) or "none"
    return SourceError(
        f"{source.store_name} listing {source.url} returned {len(products)} products, "
        f"{len(survivors)} survived filtering; first products: {samples}"
    )


class JsonLdListingAdapter:
    """Read a search listing from schema.org ``ItemList`` JSON-LD blocks.

    Search pages publish this markup for search engines, so it survives visual
    redesigns that break CSS selectors. Every ``Product`` reachable from the blocks is
    filtered with the same title/price rules as Mercado Libre, and the cheapest survivor
    wins.
    """

    name = "jsonld_listing"

    def fetch(self, source: Source, client: httpx.Client) -> Offer:
        response = client.get(source.url)
        if not 200 <= response.status_code < 300:
            preview = response.text[:_MAX_BODY_PREVIEW]
            raise SourceError(
                f"{source.store_name} returned HTTP {response.status_code} for "
                f"{source.url}: {preview}"
            )
        options = source.options or {}
        products = [
            product
            for payload in _decode_jsonld_blocks(response.text)
            for node in _iter_listing_products(payload)
            if (product := _listing_product(node)) is not None
        ]
        filters = _ListingFilters.from_options(options)
        survivors = [
            product
            for product in products
            if filters.matches(normalize_text(product.name or ""), product.price_clp)
        ]
        if not survivors:
            raise _no_listing_candidates_error(source, products, survivors)
        preferred_url_contains = _option_str(options, "prefer_url_contains")
        if preferred_url_contains:
            preferred = [
                product
                for product in survivors
                if product.url and preferred_url_contains in product.url
            ]
            if preferred:
                survivors = preferred
        chosen = min(survivors, key=lambda product: product.price_clp)
        return _build_offer(
            source,
            price_clp=chosen.price_clp,
            availability=chosen.availability,
            url=chosen.url,
            title=chosen.name,
            raw_price=chosen.raw_price,
            currency=chosen.currency,
        )


ADAPTERS: Mapping[str, Callable[[], PriceSourceAdapter]] = MappingProxyType(
    {
        "mercadolibre": MercadoLibreAdapter,
        "html_product": HtmlProductAdapter,
        "jsonld_listing": JsonLdListingAdapter,
    }
)


def build_adapter(name: str) -> PriceSourceAdapter:
    """Return a fresh adapter instance for ``name`` or raise ``SourceError``."""
    factory = ADAPTERS.get(name)
    if factory is None:
        known = ", ".join(sorted(ADAPTERS))
        raise SourceError(f"Unknown price source adapter {name!r}; known adapters: {known}")
    return factory()


def _elapsed_ms(started: float) -> int:
    return max(0, int(round((time.perf_counter() - started) * 1000.0)))


def _error_result(source: Source, exc: BaseException, started: float) -> SourceResult:
    return SourceResult(
        source=source,
        error=f"{type(exc).__name__}: {exc}",
        duration_ms=_elapsed_ms(started),
    )


def fetch_source(
    source: Source,
    client: httpx.Client,
    *,
    adapter: PriceSourceAdapter | None = None,
) -> SourceResult:
    """Fetch one source, converting every failure into an error ``SourceResult``."""
    started = time.perf_counter()
    try:
        selected = adapter if adapter is not None else build_adapter(source.adapter)
        offer = selected.fetch(source, client)
    except Exception as exc:  # noqa: BLE001 - a failing store must not abort the run
        return _error_result(source, exc, started)
    return SourceResult(source=source, offer=offer, duration_ms=_elapsed_ms(started))


def _fetch_with_factory(
    source: Source,
    client: httpx.Client,
    adapter_factory: Callable[[str], PriceSourceAdapter],
) -> SourceResult:
    started = time.perf_counter()
    try:
        adapter = adapter_factory(source.adapter)
    except Exception as exc:  # noqa: BLE001 - adapter construction is part of the fetch
        return _error_result(source, exc, started)
    return fetch_source(source, client, adapter=adapter)


def fetch_all(
    sources: Sequence[Source],
    client: httpx.Client,
    *,
    adapter_factory: Callable[[str], PriceSourceAdapter] = build_adapter,
    delay_seconds: float = 0.0,
) -> list[SourceResult]:
    """Fetch every enabled source in input order, isolating failures and rate limiting."""
    enabled = [source for source in sources if source.enabled is not False]
    results: list[SourceResult] = []
    for index, source in enumerate(enabled):
        results.append(_fetch_with_factory(source, client, adapter_factory))
        is_last = index == len(enabled) - 1
        if delay_seconds > 0 and not is_last:
            time.sleep(delay_seconds)
    return results
