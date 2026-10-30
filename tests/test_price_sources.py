"""Offline tests for the price-source adapters.

Every HTTP call is served by ``httpx.MockTransport``; no test touches the network.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from fakes import FakeAdapter
from ps5_monitor import price_sources
from ps5_monitor.models import Availability, Offer, Source, utcnow
from ps5_monitor.price_sources import (
    ADAPTERS,
    HtmlProductAdapter,
    JsonLdListingAdapter,
    MercadoLibreAdapter,
    SourceError,
    build_adapter,
    fetch_all,
    fetch_source,
    normalize_text,
    parse_availability,
    parse_clp,
)

ML_URL = "https://api.mercadolibre.com/sites/MLC/search"
STORE_URL = "https://store.cl/playstation-5-slim"
FALABELLA_URL = "https://www.falabella.com/falabella-cl/search?Ntt=playstation+5+slim"


def make_source(
    *,
    adapter: str = "mercadolibre",
    url: str = ML_URL,
    options: dict[str, Any] | None = None,
    enabled: bool = True,
    source_id: str = "src-1",
    product_id: str = "ps5-slim-standard",
    store_id: str = "mercadolibre",
    store_name: str = "Mercado Libre Chile",
) -> Source:
    return Source(
        id=source_id,
        store_id=store_id,
        store_name=store_name,
        product_id=product_id,
        adapter=adapter,
        url=url,
        enabled=enabled,
        options=options or {},
    )


def make_client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def make_offer(source: Source, price_clp: int = 499990) -> Offer:
    return Offer(
        product_id=source.product_id,
        source_id=source.id,
        store_id=source.store_id,
        store_name=source.store_name,
        price_clp=price_clp,
        availability=Availability.IN_STOCK,
        url=source.url,
        observed_at=utcnow(),
    )


def ml_result(
    title: str,
    price: int | str,
    *,
    quantity: int = 5,
    condition: str | None = "new",
    permalink: str = "https://articulo.mercadolibre.cl/MLC-1",
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "title": title,
        "price": price,
        "available_quantity": quantity,
        "permalink": permalink,
    }
    if condition is not None:
        result["condition"] = condition
    return result


def ml_payload(*results: dict[str, Any]) -> dict[str, Any]:
    return {"site_id": "MLC", "results": list(results)}


class _EchoAdapter:
    """Adapter double that derives its offer from the source it receives."""

    name = "echo"

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail

    def fetch(self, source: Source, client: Any) -> Offer:
        if self.fail:
            raise RuntimeError("boom")
        return make_offer(source)


@pytest.fixture(autouse=True)
def _clear_mercadolibre_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MERCADOLIBRE_ACCESS_TOKEN", raising=False)


# --- normalization helpers -------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("$529.990", 529990),
        ("529990", 529990),
        ("529,990", 529990),
        ("CLP 529.990", 529990),
        ("$ 1.299.000", 1299000),
        ("1.299.000", 1299000),
        ("529.99", 530),
        ("0", None),
        ("-300", None),
        ("", None),
        ("precio no disponible", None),
        (None, None),
        (529990, 529990),
        (529990.0, 529990),
    ],
)
def test_parse_clp(raw: str | int | float | None, expected: int | None) -> None:
    assert parse_clp(raw) == expected


def test_parse_clp_rejects_non_numeric_and_booleans() -> None:
    assert parse_clp(True) is None
    assert parse_clp(False) is None
    assert parse_clp([]) is None  # type: ignore[arg-type]
    assert parse_clp("sin digitos") is None


def test_parse_clp_mixed_separators() -> None:
    assert parse_clp("1.299,50") == 1300
    assert parse_clp("1,299.50") == 1300


def test_normalize_text_removes_accents_case_and_extra_spaces() -> None:
    assert normalize_text("PlayStation 5 Pro") == "playstation 5 pro"
    assert normalize_text("Audífonos") == "audifonos"
    assert normalize_text("  PS5   Edición   Digital  ") == "ps5 edicion digital"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("In Stock", Availability.IN_STOCK),
        ("in_stock", Availability.IN_STOCK),
        ("Disponible", Availability.IN_STOCK),
        ("hay stock", Availability.IN_STOCK),
        ("out of stock", Availability.OUT_OF_STOCK),
        ("OUT_OF_STOCK", Availability.OUT_OF_STOCK),
        ("Agotado", Availability.OUT_OF_STOCK),
        ("sin stock", Availability.OUT_OF_STOCK),
        ("no disponible", Availability.OUT_OF_STOCK),
        ("unavailable", Availability.OUT_OF_STOCK),
        ("sold out", Availability.OUT_OF_STOCK),
        (None, Availability.UNKNOWN),
        ("", Availability.UNKNOWN),
        ("consultar", Availability.UNKNOWN),
    ],
)
def test_parse_availability(raw: str | None, expected: Availability) -> None:
    assert parse_availability(raw) == expected


# --- Mercado Libre ---------------------------------------------------------


def test_mercadolibre_picks_the_cheapest_candidate() -> None:
    payload = ml_payload(
        ml_result("PlayStation 5 Slim", 579990, permalink="https://a/1"),
        ml_result("PlayStation 5 Slim 1TB", 529990, permalink="https://a/2"),
        ml_result("PlayStation 5 Slim Digital", 499990, permalink="https://a/3"),
    )
    source = make_source(options={"query": "playstation 5 slim"})
    with make_client(lambda request: httpx.Response(200, json=payload)) as client:
        offer = MercadoLibreAdapter().fetch(source, client)

    assert offer.price_clp == 499990
    assert offer.url == "https://a/3"
    assert offer.raw_price == "499990"
    assert offer.title == "PlayStation 5 Slim Digital"
    assert offer.availability is Availability.IN_STOCK
    assert offer.currency == "CLP"
    assert offer.product_id == "ps5-slim-standard"
    assert offer.source_id == "src-1"
    assert offer.store_id == "mercadolibre"
    assert offer.store_name == "Mercado Libre Chile"


def test_mercadolibre_excludes_accessories() -> None:
    payload = ml_payload(
        ml_result("Funda PlayStation 5 Slim", 9990),
        ml_result("Carcasa protectora PlayStation 5", 19990),
        ml_result("PlayStation 5 Slim", 549990),
    )
    source = make_source(
        options={
            "query": "playstation 5 slim",
            "exclude_title_terms": ["funda", "carcasa"],
        }
    )
    with make_client(lambda request: httpx.Response(200, json=payload)) as client:
        offer = MercadoLibreAdapter().fetch(source, client)

    assert offer.price_clp == 549990
    assert offer.title == "PlayStation 5 Slim"


def test_mercadolibre_required_title_terms_are_accent_insensitive() -> None:
    payload = ml_payload(
        ml_result("PlayStation 5 Pro", 649990),
        ml_result("PlayStation 5 Edición Estándar", 529990),
    )
    source = make_source(
        options={
            "query": "playstation 5",
            "required_title_terms": ["playstation 5", "estandar"],
        }
    )
    with make_client(lambda request: httpx.Response(200, json=payload)) as client:
        offer = MercadoLibreAdapter().fetch(source, client)

    assert offer.price_clp == 529990


def test_mercadolibre_zero_quantity_maps_to_out_of_stock() -> None:
    payload = ml_payload(ml_result("PlayStation 5 Slim", 549990, quantity=0))
    source = make_source(options={"query": "playstation 5 slim"})
    with make_client(lambda request: httpx.Response(200, json=payload)) as client:
        offer = MercadoLibreAdapter().fetch(source, client)

    assert offer.availability is Availability.OUT_OF_STOCK


@pytest.mark.parametrize("status", [401, 403])
def test_mercadolibre_auth_errors_point_to_the_token_env_var(status: int) -> None:
    source = make_source(options={"query": "playstation 5 slim"})
    with make_client(
        lambda request: httpx.Response(status, json={"message": "unauthorized"})
    ) as client:
        with pytest.raises(SourceError, match="MERCADOLIBRE_ACCESS_TOKEN"):
            MercadoLibreAdapter().fetch(source, client)


def test_mercadolibre_non_2xx_error_includes_status_and_truncated_body() -> None:
    body = "upstream exploded " + ("x" * 300)
    source = make_source(options={"query": "playstation 5 slim"})
    with make_client(lambda request: httpx.Response(503, text=body)) as client:
        with pytest.raises(SourceError) as excinfo:
            MercadoLibreAdapter().fetch(source, client)

    message = str(excinfo.value)
    assert "503" in message
    assert "upstream exploded" in message
    assert "x" * 201 not in message


def test_mercadolibre_empty_results_raise() -> None:
    source = make_source(options={"query": "playstation 5 slim"})
    with make_client(lambda request: httpx.Response(200, json=ml_payload())) as client:
        with pytest.raises(SourceError, match="0 results"):
            MercadoLibreAdapter().fetch(source, client)


def test_mercadolibre_reports_sample_titles_when_nothing_survives() -> None:
    payload = ml_payload(
        ml_result("PlayStation 5 Pro", 749990),
        ml_result("PS5 Pro", 699990),
    )
    source = make_source(
        options={"query": "playstation 5 slim", "required_title_terms": ["slim"]}
    )
    with make_client(lambda request: httpx.Response(200, json=payload)) as client:
        with pytest.raises(SourceError) as excinfo:
            MercadoLibreAdapter().fetch(source, client)

    message = str(excinfo.value)
    assert "returned 2 results" in message
    assert "PlayStation 5 Pro" in message
    assert "749990" in message


def test_mercadolibre_invalid_json_raises() -> None:
    source = make_source(options={"query": "playstation 5 slim"})
    response = httpx.Response(200, text="not json", headers={"content-type": "application/json"})
    with make_client(lambda request: response) as client:
        with pytest.raises(SourceError, match="invalid JSON"):
            MercadoLibreAdapter().fetch(source, client)


def test_mercadolibre_sends_query_limit_and_no_auth_by_default() -> None:
    captured: dict[str, httpx.Request] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(200, json=ml_payload(ml_result("PlayStation 5 Slim", 519990)))

    source = make_source(options={"query": "playstation 5 slim", "limit": 7})
    with make_client(handler) as client:
        MercadoLibreAdapter().fetch(source, client)

    request = captured["request"]
    assert request.url.params["q"] == "playstation 5 slim"
    assert request.url.params["limit"] == "7"
    assert dict(request.url.params) == {"q": "playstation 5 slim", "limit": "7"}
    assert "Authorization" not in request.headers


def test_mercadolibre_sends_bearer_token_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MERCADOLIBRE_ACCESS_TOKEN", "env-token")
    captured: dict[str, httpx.Request] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(200, json=ml_payload(ml_result("PlayStation 5 Slim", 519990)))

    source = make_source(options={"query": "playstation 5 slim"})
    with make_client(handler) as client:
        MercadoLibreAdapter().fetch(source, client)

    assert captured["request"].headers["Authorization"] == "Bearer env-token"


def test_mercadolibre_option_token_takes_precedence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MERCADOLIBRE_ACCESS_TOKEN", "env-token")
    captured: dict[str, httpx.Request] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(200, json=ml_payload(ml_result("PlayStation 5 Slim", 519990)))

    source = make_source(options={"query": "playstation 5 slim", "access_token": "option-token"})
    with make_client(handler) as client:
        MercadoLibreAdapter().fetch(source, client)

    assert captured["request"].headers["Authorization"] == "Bearer option-token"


def test_mercadolibre_requires_a_query() -> None:
    source = make_source(options={})
    with make_client(lambda request: httpx.Response(200, json=ml_payload())) as client:
        with pytest.raises(SourceError, match="query"):
            MercadoLibreAdapter().fetch(source, client)


def test_mercadolibre_required_any_terms_filters_candidates() -> None:
    payload = ml_payload(
        ml_result("PlayStation 5 Slim", 549990),
        ml_result("PlayStation 5 Slim Digital", 499990),
    )
    source = make_source(
        options={
            "query": "playstation 5 slim",
            "required_title_terms": ["playstation 5"],
            "required_any_terms": ["digital"],
        }
    )
    with make_client(lambda request: httpx.Response(200, json=payload)) as client:
        offer = MercadoLibreAdapter().fetch(source, client)

    assert offer.price_clp == 499990
    assert offer.title == "PlayStation 5 Slim Digital"


def test_mercadolibre_without_required_any_terms_keeps_every_candidate() -> None:
    payload = ml_payload(
        ml_result("PlayStation 5 Slim Digital", 559990),
        ml_result("PlayStation 5 Slim", 499990),
    )
    source = make_source(options={"query": "playstation 5 slim"})
    with make_client(lambda request: httpx.Response(200, json=payload)) as client:
        offer = MercadoLibreAdapter().fetch(source, client)

    assert offer.price_clp == 499990
    assert offer.title == "PlayStation 5 Slim"


# --- HTML product pages ----------------------------------------------------

JSONLD_SINGLE = """
<!doctype html>
<html><head>
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": "Product",
  "name": "PlayStation 5 Slim 1TB",
  "url": "https://store.cl/ps5-slim",
  "offers": {
    "@type": "Offer",
    "price": "529990",
    "priceCurrency": "CLP",
    "availability": "https://schema.org/InStock"
  }
}
</script>
</head><body></body></html>
"""

JSONLD_OFFER_LIST = """
<script type="application/ld+json">
{
  "@context": "https://schema.org",
  "@type": ["Product", "IndividualProduct"],
  "name": "PlayStation 5 Pro",
  "offers": [
    {
      "@type": "Offer",
      "price": "699990",
      "priceCurrency": "CLP",
      "availability": "https://schema.org/OutOfStock"
    },
    {
      "@type": "Offer",
      "lowPrice": "649990",
      "priceCurrency": "CLP",
      "availability": "https://schema.org/InStock"
    }
  ]
}
</script>
"""

HTML_META = """
<html><head>
<script type="application/ld+json">{ this is not valid json }</script>
<meta property="product:price:amount" content="529.990">
<meta property="product:price:currency" content="CLP">
<meta property="og:title" content="PlayStation 5 Slim Digital">
<meta property="product:availability" content="in stock">
</head><body></body></html>
"""

HTML_CSS = """
<html><body>
<h1 class="product-title">PlayStation 5 Slim</h1>
<span class="price">$ 549.990</span>
<span class="stock">Disponible</span>
</body></html>
"""

HTML_WITHOUT_PRICE = "<html><body><p>Sin resultados</p></body></html>"


def fetch_html(html: str, *, options: dict[str, Any] | None = None) -> Offer:
    source = make_source(adapter="html_product", url=STORE_URL, options=options)
    with make_client(lambda request: httpx.Response(200, text=html)) as client:
        return HtmlProductAdapter().fetch(source, client)


def test_html_jsonld_single_offer() -> None:
    offer = fetch_html(JSONLD_SINGLE)

    assert offer.price_clp == 529990
    assert offer.title == "PlayStation 5 Slim 1TB"
    assert offer.url == "https://store.cl/ps5-slim"
    assert offer.raw_price == "529990"
    assert offer.currency == "CLP"
    assert offer.availability is Availability.IN_STOCK
    assert offer.source_id == "src-1"
    assert offer.store_name == "Mercado Libre Chile"


def test_html_jsonld_offer_list_uses_lowest_price() -> None:
    offer = fetch_html(JSONLD_OFFER_LIST)

    assert offer.title == "PlayStation 5 Pro"
    assert offer.price_clp == 649990
    assert offer.raw_price == "649990"
    assert offer.availability is Availability.IN_STOCK
    assert offer.url == STORE_URL


def test_html_meta_fallback_skips_malformed_jsonld() -> None:
    offer = fetch_html(HTML_META)

    assert offer.price_clp == 529990
    assert offer.raw_price == "529.990"
    assert offer.title == "PlayStation 5 Slim Digital"
    assert offer.currency == "CLP"
    assert offer.availability is Availability.IN_STOCK
    assert offer.url == STORE_URL


def test_html_css_fallback() -> None:
    options = {
        "price_selector": "span.price",
        "availability_selector": "span.stock",
        "title_selector": "h1.product-title",
    }
    offer = fetch_html(HTML_CSS, options=options)

    assert offer.price_clp == 549990
    assert offer.title == "PlayStation 5 Slim"
    assert offer.availability is Availability.IN_STOCK
    assert offer.url == STORE_URL


def test_html_raises_when_no_strategy_matches() -> None:
    source = make_source(
        adapter="html_product",
        url=STORE_URL,
        options={"price_selector": ".price"},
    )
    with make_client(lambda request: httpx.Response(200, text=HTML_WITHOUT_PRICE)) as client:
        with pytest.raises(SourceError, match="attempted") as excinfo:
            HtmlProductAdapter().fetch(source, client)

    message = str(excinfo.value)
    assert "JSON-LD" in message
    assert "meta tags" in message
    assert "CSS selector '.price'" in message


def test_html_non_2xx_raises() -> None:
    source = make_source(adapter="html_product", url=STORE_URL)
    with make_client(lambda request: httpx.Response(500, text="boom")) as client:
        with pytest.raises(SourceError, match="500"):
            HtmlProductAdapter().fetch(source, client)


# --- JSON-LD search listings -----------------------------------------------


def jsonld_offer(
    price: str | int,
    *,
    currency: str | None = "CLP",
    availability: str | None = None,
    url: str | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {"@type": "Offer", "price": price}
    if currency is not None:
        data["priceCurrency"] = currency
    if availability is not None:
        data["availability"] = availability
    if url is not None:
        data["url"] = url
    return data


def jsonld_product(
    name: str,
    offers: dict[str, Any] | list[dict[str, Any]],
    *,
    url: str = "https://www.falabella.com/falabella-cl/product/1/ps5",
) -> dict[str, Any]:
    return {"@type": "Product", "name": name, "url": url, "offers": offers}


def item_list(*products: dict[str, Any]) -> dict[str, Any]:
    return {
        "@context": "https://schema.org",
        "@type": "ItemList",
        "itemListElement": [
            {"@type": "ListItem", "position": index, "item": product}
            for index, product in enumerate(products, start=1)
        ],
    }


def listing_html(*payloads: Any, raw_blocks: tuple[str, ...] = ()) -> str:
    blocks = "".join(
        '<script type="application/ld+json">' + json.dumps(payload) + "</script>"
        for payload in payloads
    )
    blocks += "".join(
        '<script type="application/ld+json">' + block + "</script>"
        for block in raw_blocks
    )
    return f"<html><head>{blocks}</head><body></body></html>"


def listing_source(options: dict[str, Any] | None = None) -> Source:
    return make_source(
        adapter="jsonld_listing",
        url=FALABELLA_URL,
        options=options,
        store_id="falabella",
        store_name="Falabella",
    )


def fetch_listing(html: str, *, options: dict[str, Any] | None = None) -> Offer:
    with make_client(lambda request: httpx.Response(200, text=html)) as client:
        return JsonLdListingAdapter().fetch(listing_source(options), client)


STANDARD_FILTERS: dict[str, Any] = {
    "required_title_terms": ["playstation 5", "slim"],
    "exclude_title_terms": [
        "digital",
        "edicion digital",
        "edición digital",
        "pro",
        "volante",
        "mando",
    ],
}

DIGITAL_FILTERS: dict[str, Any] = {
    "required_title_terms": ["playstation 5"],
    "required_any_terms": ["digital", "edicion digital", "edición digital"],
}

GRAPH_WRAPPED = {
    "@context": "https://schema.org",
    "@graph": [
        {"@type": "WebPage", "name": "Resultados"},
        item_list(jsonld_product("Consola PlayStation 5 Slim", [jsonld_offer("599990")])),
    ],
}

TOP_LEVEL_PRODUCT = jsonld_product(
    "Consola PlayStation 5 Pro", [jsonld_offer("799990")]
)


def test_jsonld_listing_picks_the_cheapest_surviving_product() -> None:
    html = listing_html(
        item_list(
            jsonld_product(
                "Consola PS5 PlayStation 5 Slim (Edición Digital)",
                [jsonld_offer("499990")],
            ),
            jsonld_product(
                "Mando inalámbrico DualSense PlayStation 5 Slim",
                [jsonld_offer("59990")],
            ),
            jsonld_product(
                "CONSOLA PLAYSTATION 5 SLIM NUEVA",
                [jsonld_offer("1067990")],
            ),
            jsonld_product(
                "Consola PlayStation 5 Slim",
                [jsonld_offer("589990")],
                url="https://www.falabella.com/falabella-cl/product/2/ps5-slim",
            ),
        )
    )
    offer = fetch_listing(html, options=STANDARD_FILTERS)

    assert offer.price_clp == 589990
    assert offer.title == "Consola PlayStation 5 Slim"
    assert offer.url == "https://www.falabella.com/falabella-cl/product/2/ps5-slim"
    assert offer.raw_price == "589990"
    assert offer.currency == "CLP"
    assert offer.product_id == "ps5-slim-standard"
    assert offer.source_id == "src-1"
    assert offer.store_id == "falabella"
    assert offer.store_name == "Falabella"


def test_jsonld_listing_excludes_accessories_by_title() -> None:
    html = listing_html(
        item_list(
            jsonld_product(
                "Volante de carreras para PlayStation 5 Slim",
                [jsonld_offer("129990")],
            ),
            jsonld_product(
                "Mando inalámbrico DualSense PlayStation 5 Slim",
                [jsonld_offer("59990")],
            ),
            jsonld_product("Consola PlayStation 5 Slim", [jsonld_offer("549990")]),
        )
    )
    offer = fetch_listing(html, options=STANDARD_FILTERS)

    assert offer.price_clp == 549990
    assert offer.title == "Consola PlayStation 5 Slim"


def test_jsonld_listing_required_any_terms_selects_the_digital_edition() -> None:
    html = listing_html(
        item_list(
            jsonld_product("Consola PlayStation 5 Slim", [jsonld_offer("549990")]),
            jsonld_product(
                "Consola PlayStation 5 Slim Edición Digital",
                [jsonld_offer("499990")],
            ),
        )
    )
    offer = fetch_listing(html, options=DIGITAL_FILTERS)

    assert offer.price_clp == 499990
    assert offer.title == "Consola PlayStation 5 Slim Edición Digital"


def test_jsonld_listing_required_any_terms_misses_the_standard_edition() -> None:
    html = listing_html(
        item_list(
            jsonld_product("Consola PlayStation 5 Slim", [jsonld_offer("549990")]),
        )
    )
    with pytest.raises(SourceError) as excinfo:
        fetch_listing(html, options=DIGITAL_FILTERS)

    message = str(excinfo.value)
    assert "returned 1 products" in message
    assert "0 survived" in message


def test_jsonld_listing_standard_filter_rejects_the_digital_edition() -> None:
    html = listing_html(
        item_list(
            jsonld_product(
                "PlayStation 5 Slim (Edición Digital)", [jsonld_offer("499990")]
            ),
            jsonld_product("PlayStation 5 Slim", [jsonld_offer("569990")]),
        )
    )
    offer = fetch_listing(html, options=STANDARD_FILTERS)

    assert offer.price_clp == 569990
    assert offer.title == "PlayStation 5 Slim"


def test_jsonld_listing_uses_the_cheapest_clp_offer_per_product() -> None:
    html = listing_html(
        item_list(
            jsonld_product(
                "Consola PlayStation 5 Slim",
                [
                    jsonld_offer("749990"),
                    jsonld_offer("689990"),
                    jsonld_offer("669990"),
                ],
            )
        )
    )
    offer = fetch_listing(html, options=STANDARD_FILTERS)

    assert offer.price_clp == 669990
    assert offer.raw_price == "669990"


def test_jsonld_listing_prefers_a_clp_offer_over_a_cheaper_foreign_price() -> None:
    html = listing_html(
        item_list(
            jsonld_product(
                "Consola PlayStation 5 Slim",
                [
                    jsonld_offer("699", currency="USD"),
                    jsonld_offer("649990", currency="CLP"),
                ],
            )
        )
    )
    offer = fetch_listing(html, options=STANDARD_FILTERS)

    assert offer.price_clp == 649990
    assert offer.currency == "CLP"


def test_jsonld_listing_falls_back_to_the_cheapest_non_clp_offer() -> None:
    html = listing_html(
        item_list(
            jsonld_product(
                "Consola PlayStation 5 Slim",
                [
                    jsonld_offer("799", currency="USD"),
                    jsonld_offer("699", currency="USD"),
                ],
            )
        )
    )
    offer = fetch_listing(html, options=STANDARD_FILTERS)

    assert offer.price_clp == 699
    assert offer.currency == "USD"


def test_jsonld_listing_max_price_filters_overpriced_listings() -> None:
    html = listing_html(
        item_list(
            jsonld_product("Consola PlayStation 5 Slim", [jsonld_offer("1199990")]),
            jsonld_product("Consola PlayStation 5 Slim 1TB", [jsonld_offer("699990")]),
        )
    )
    offer = fetch_listing(
        html, options={**STANDARD_FILTERS, "max_price_clp": 800000}
    )

    assert offer.price_clp == 699990


@pytest.mark.parametrize(
    ("payload", "expected_price"),
    [
        (GRAPH_WRAPPED, 599990),
        (TOP_LEVEL_PRODUCT, 799990),
    ],
)
def test_jsonld_listing_parses_graph_and_top_level_product_blocks(
    payload: Any, expected_price: int
) -> None:
    offer = fetch_listing(listing_html(payload))

    assert offer.price_clp == expected_price


def test_jsonld_listing_skips_malformed_blocks_next_to_valid_ones() -> None:
    html = listing_html(
        item_list(
            jsonld_product("Consola PlayStation 5 Slim", [jsonld_offer("599990")])
        ),
        raw_blocks=("{ this is not valid json }",),
    )
    offer = fetch_listing(html)

    assert offer.price_clp == 599990


def test_jsonld_listing_parses_html_escaped_jsonld_blocks() -> None:
    payload = item_list(
        jsonld_product(
            "Consola PS5 PlayStation 5 Slim (Edición Digital)",
            [jsonld_offer("669990")],
        )
    )
    escaped = json.dumps(payload).replace('"', "&quot;")
    html = (
        '<html><head><script type="application/ld+json">'
        + escaped
        + "</script></head></html>"
    )
    offer = fetch_listing(html, options=DIGITAL_FILTERS)

    assert offer.price_clp == 669990


def test_jsonld_listing_prefers_a_url_match_before_choosing_the_cheapest() -> None:
    html = listing_html(
        item_list(
            jsonld_product(
                "Consola PlayStation 5 Slim Digital",
                [jsonld_offer("499990")],
                url="https://www.falabella.com/falabella-cl/product/1/digital",
            ),
            jsonld_product(
                "Consola PlayStation 5 Slim Digital",
                [jsonld_offer("519990")],
                url="https://www.falabella.com/falabella-cl/product/2/oferta-oficial",
            ),
        )
    )
    offer = fetch_listing(
        html, options={**DIGITAL_FILTERS, "prefer_url_contains": "oferta-oficial"}
    )

    assert offer.price_clp == 519990


def test_jsonld_listing_raises_when_the_listing_is_empty() -> None:
    with pytest.raises(SourceError) as excinfo:
        fetch_listing("<html><body>Sin resultados</body></html>")

    message = str(excinfo.value)
    assert "returned 0 products" in message
    assert "0 survived" in message


def test_jsonld_listing_reports_counts_and_samples_when_filtered_out() -> None:
    html = listing_html(
        item_list(
            jsonld_product("Consola PlayStation 5 Pro", [jsonld_offer("749990")]),
            jsonld_product("Consola PlayStation 5 Digital", [jsonld_offer("699990")]),
        )
    )
    with pytest.raises(SourceError) as excinfo:
        fetch_listing(html, options=STANDARD_FILTERS)

    message = str(excinfo.value)
    assert "returned 2 products" in message
    assert "0 survived" in message
    assert "Consola PlayStation 5 Pro" in message
    assert "749990" in message


def test_jsonld_listing_non_2xx_raises_with_status_and_body_preview() -> None:
    body = "upstream exploded " + ("x" * 300)
    with make_client(lambda request: httpx.Response(503, text=body)) as client:
        with pytest.raises(SourceError) as excinfo:
            JsonLdListingAdapter().fetch(listing_source(), client)

    message = str(excinfo.value)
    assert "503" in message
    assert "upstream exploded" in message
    assert "x" * 201 not in message


# --- fetch_source / fetch_all / build_adapter ------------------------------


def test_fetch_source_returns_the_offer_on_success() -> None:
    source = make_source(adapter="fake")
    offer = make_offer(source)
    adapter = FakeAdapter(offer=offer)
    with make_client(lambda request: httpx.Response(500)) as client:
        result = fetch_source(source, client, adapter=adapter)

    assert result.ok is True
    assert result.offer is offer
    assert result.error is None
    assert isinstance(result.duration_ms, int)


def test_fetch_source_converts_exceptions_into_error_results() -> None:
    source = make_source(adapter="fake")
    adapter = FakeAdapter(error=RuntimeError("boom"))
    with make_client(lambda request: httpx.Response(500)) as client:
        result = fetch_source(source, client, adapter=adapter)

    assert result.ok is False
    assert result.offer is None
    assert result.error == "RuntimeError: boom"
    assert isinstance(result.duration_ms, int)
    assert result.duration_ms >= 0


def test_fetch_source_handles_unknown_adapter_names() -> None:
    source = make_source(adapter="does-not-exist")
    with make_client(lambda request: httpx.Response(500)) as client:
        result = fetch_source(source, client)

    assert result.ok is False
    assert result.error is not None
    assert result.error.startswith("SourceError:")


def test_fetch_all_skips_disabled_sources_and_preserves_order() -> None:
    first = make_source(source_id="src-1")
    failing = make_source(source_id="src-fail", adapter="failing")
    disabled = make_source(source_id="src-disabled", enabled=False)
    second = make_source(source_id="src-2")

    def factory(name: str) -> _EchoAdapter:
        return _EchoAdapter(fail=name == "failing")

    sources = [first, failing, disabled, second]
    with make_client(lambda request: httpx.Response(500)) as client:
        results = fetch_all(sources, client, adapter_factory=factory)

    assert [result.source.id for result in results] == ["src-1", "src-fail", "src-2"]
    assert results[0].ok is True
    assert results[1].ok is False
    assert results[1].error == "RuntimeError: boom"
    assert results[2].ok is True


def test_fetch_all_sleeps_only_between_fetches(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(price_sources.time, "sleep", sleeps.append)
    sources = [
        make_source(adapter="echo", source_id=f"src-{index}") for index in range(3)
    ]
    with make_client(lambda request: httpx.Response(500)) as client:
        results = fetch_all(
            sources,
            client,
            adapter_factory=lambda name: _EchoAdapter(),
            delay_seconds=0.5,
        )

    assert len(results) == 3
    assert sleeps == [0.5, 0.5]


def test_fetch_all_does_not_sleep_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(price_sources.time, "sleep", sleeps.append)
    sources = [make_source(adapter="echo"), make_source(adapter="echo", source_id="src-2")]
    with make_client(lambda request: httpx.Response(500)) as client:
        fetch_all(sources, client, adapter_factory=lambda name: _EchoAdapter())

    assert sleeps == []


def test_build_adapter_returns_registered_adapters() -> None:
    assert isinstance(build_adapter("mercadolibre"), MercadoLibreAdapter)
    assert isinstance(build_adapter("html_product"), HtmlProductAdapter)
    assert isinstance(build_adapter("jsonld_listing"), JsonLdListingAdapter)
    assert set(ADAPTERS) == {"mercadolibre", "html_product", "jsonld_listing"}


def test_build_adapter_unknown_name_lists_known_adapters() -> None:
    with pytest.raises(SourceError) as excinfo:
        build_adapter("scraper")

    message = str(excinfo.value)
    assert "scraper" in message
    assert "mercadolibre" in message
    assert "html_product" in message
