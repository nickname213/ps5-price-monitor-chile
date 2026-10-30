"""Offline tests for the YAML seed catalog loader."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml

from ps5_monitor.catalog import Catalog, CatalogError, load_catalog
from ps5_monitor.models import Edition

REPO_ROOT = Path(__file__).resolve().parents[1]
CATALOG_PATH = REPO_ROOT / "config" / "sources.yaml"


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    """Load the versioned seed catalog once for all read-only assertions."""
    return load_catalog(CATALOG_PATH)


def valid_data() -> dict[str, list[dict[str, Any]]]:
    """Return the smallest catalog that passes every validation rule."""
    return {
        "products": [
            {
                "id": "ps5",
                "name": "PlayStation 5",
                "edition": "standard",
                "target_price_clp": 500000,
            }
        ],
        "stores": [{"id": "store", "name": "Store", "base_url": "https://store.cl"}],
        "sources": [
            {
                "id": "source",
                "store_id": "store",
                "product_id": "ps5",
                "adapter": "mercadolibre",
                "url": "https://store.cl/ps5",
            }
        ],
    }


def write_catalog(tmp_path: Path, data: Mapping[str, Any]) -> Path:
    """Write ``data`` as YAML and return its path."""
    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump(dict(data), sort_keys=False), encoding="utf-8")
    return path


def expect_error(tmp_path: Path, data: Mapping[str, Any], *fragments: str) -> None:
    """Assert that loading ``data`` raises ``CatalogError`` with every fragment."""
    with pytest.raises(CatalogError) as excinfo:
        load_catalog(write_catalog(tmp_path, data))

    message = str(excinfo.value)
    for fragment in fragments:
        assert fragment in message


# --- the real seed catalog --------------------------------------------------


def test_seed_catalog_products(catalog) -> None:
    assert [product.id for product in catalog.products] == [
        "ps5-slim-standard",
        "ps5-slim-digital",
        "ps5-pro",
    ]
    assert [product.edition for product in catalog.products] == [
        Edition.STANDARD,
        Edition.DIGITAL,
        Edition.PRO,
    ]
    assert [product.target_price_clp for product in catalog.products] == [
        549990,
        449990,
        749990,
    ]
    assert all(product.active for product in catalog.products)


def test_seed_catalog_stores(catalog) -> None:
    assert len(catalog.stores) == 6
    assert {store.id for store in catalog.stores} == {
        "mercadolibre",
        "falabella",
        "paris",
        "pcfactory",
        "ripley",
        "lider",
    }
    assert all(store.base_url.startswith("https://") for store in catalog.stores)
    assert all(store.enabled for store in catalog.stores)


def test_seed_catalog_mercadolibre_sources(catalog) -> None:
    sources = [source for source in catalog.sources if source.adapter == "mercadolibre"]

    assert len(sources) == 3
    assert all(not source.enabled for source in sources)
    assert {source.product_id for source in sources} == {
        "ps5-slim-standard",
        "ps5-slim-digital",
        "ps5-pro",
    }
    assert all(source.store_id == "mercadolibre" for source in sources)
    assert all(source.store_name == "Mercado Libre Chile" for source in sources)
    assert all(isinstance(source.options, dict) for source in sources)
    assert all(isinstance(source.options.get("query"), str) for source in sources)


def test_seed_catalog_falabella_jsonld_sources(catalog) -> None:
    sources = [source for source in catalog.sources if source.adapter == "jsonld_listing"]

    assert len(sources) == 3
    assert all(source.enabled for source in sources)
    assert all(source.store_id == "falabella" for source in sources)
    assert all(source.store_name == "Falabella" for source in sources)
    assert {source.product_id for source in sources} == {
        "ps5-slim-standard",
        "ps5-slim-digital",
        "ps5-pro",
    }
    assert all(source.url.startswith("https://www.falabella.com/") for source in sources)
    assert all(source.options.get("required_title_terms") for source in sources)

    digital = next(source for source in sources if source.product_id == "ps5-slim-digital")
    assert "digital" in digital.options["required_any_terms"]

    standard = next(
        source for source in sources if source.product_id == "ps5-slim-standard"
    )
    assert "digital" in standard.options["exclude_title_terms"]
    assert "pro" in standard.options["exclude_title_terms"]


def test_seed_catalog_html_templates_are_disabled(catalog) -> None:
    sources = [source for source in catalog.sources if source.adapter == "html_product"]

    assert len(sources) == 4
    assert all(not source.enabled for source in sources)
    assert all(source.product_id == "ps5-slim-standard" for source in sources)
    assert {source.store_id for source in sources} == {
        "paris",
        "pcfactory",
        "ripley",
        "lider",
    }
    assert all(source.options.get("price_selector") is None for source in sources)


def test_seed_catalog_resolves_store_names(catalog) -> None:
    by_id = {source.id: source for source in catalog.sources}

    assert by_id["mercadolibre-ps5-pro"].store_name == "Mercado Libre Chile"
    assert by_id["falabella-ps5-pro"].store_name == "Falabella"
    assert by_id["paris-ps5-slim-standard"].store_name == "París"
    assert by_id["lider-ps5-slim-standard"].store_name == "Lider"


def test_seed_catalog_has_no_unexpected_sources(catalog) -> None:
    assert len(catalog.sources) == 10
    assert all(source.id and source.url for source in catalog.sources)


# --- validation branches ----------------------------------------------------


def test_loads_a_minimal_valid_catalog(tmp_path: Path) -> None:
    loaded = load_catalog(write_catalog(tmp_path, valid_data()))

    assert loaded.products[0].id == "ps5"
    assert loaded.stores[0].id == "store"
    assert loaded.sources[0].store_name == "Store"
    assert loaded.sources[0].enabled is True
    assert loaded.sources[0].options == {}


def test_product_without_id_raises(tmp_path: Path) -> None:
    data = valid_data()
    del data["products"][0]["id"]

    expect_error(tmp_path, data, "product entry 0 is missing a non-empty 'id'")


def test_duplicate_product_ids_raise(tmp_path: Path) -> None:
    data = valid_data()
    data["products"].append(dict(data["products"][0]))

    expect_error(tmp_path, data, "duplicate product id 'ps5'")


def test_store_without_id_raises(tmp_path: Path) -> None:
    data = valid_data()
    del data["stores"][0]["id"]

    expect_error(tmp_path, data, "store entry 0 is missing a non-empty 'id'")


def test_duplicate_store_ids_raise(tmp_path: Path) -> None:
    data = valid_data()
    data["stores"].append(dict(data["stores"][0]))

    expect_error(tmp_path, data, "duplicate store id 'store'")


def test_source_without_id_raises(tmp_path: Path) -> None:
    data = valid_data()
    del data["sources"][0]["id"]

    expect_error(tmp_path, data, "source entry 0 is missing a non-empty 'id'")


def test_duplicate_source_ids_raise(tmp_path: Path) -> None:
    data = valid_data()
    data["sources"].append(dict(data["sources"][0]))

    expect_error(tmp_path, data, "duplicate source id 'source'")


def test_source_with_unknown_product_raises(tmp_path: Path) -> None:
    data = valid_data()
    data["sources"][0]["product_id"] = "missing"

    expect_error(
        tmp_path,
        data,
        "source 'source' references unknown product_id 'missing'",
    )


def test_source_with_unknown_store_raises(tmp_path: Path) -> None:
    data = valid_data()
    data["sources"][0]["store_id"] = "missing"

    expect_error(
        tmp_path,
        data,
        "source 'source' references unknown store_id 'missing'",
    )


def test_source_with_unknown_adapter_raises(tmp_path: Path) -> None:
    data = valid_data()
    data["sources"][0]["adapter"] = "scraper"

    expect_error(
        tmp_path,
        data,
        "source 'source' has unknown adapter 'scraper'",
        "mercadolibre",
        "html_product",
    )


@pytest.mark.parametrize("target", [0, -1000, 499990.5, "499990", None, True])
def test_invalid_target_price_raises(tmp_path: Path, target: Any) -> None:
    data = valid_data()
    data["products"][0]["target_price_clp"] = target

    expect_error(
        tmp_path,
        data,
        "product 'ps5' target_price_clp must be a positive integer",
    )


@pytest.mark.parametrize("section", ["products", "stores", "sources"])
def test_missing_top_level_section_raises(tmp_path: Path, section: str) -> None:
    data = valid_data()
    del data[section]

    expect_error(
        tmp_path,
        data,
        f"catalog is missing required top-level key '{section}'",
    )


def test_non_mapping_top_level_raises(tmp_path: Path) -> None:
    path = tmp_path / "sources.yaml"
    path.write_text("- just\n- a list\n", encoding="utf-8")

    with pytest.raises(CatalogError, match="catalog must be a mapping"):
        load_catalog(path)


def test_non_list_section_raises(tmp_path: Path) -> None:
    data = valid_data()
    data["products"] = "not-a-list"  # type: ignore[assignment]

    expect_error(tmp_path, data, "catalog key 'products' must be a list")
