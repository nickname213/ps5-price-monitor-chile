"""YAML seed catalog loading with referential-integrity validation.

The CLI ``seed`` command reads this module so adding a store or a product is a
configuration change, never a code change. Validation happens before any Firestore
write, which keeps a typo in ``sources.yaml`` from corrupting the catalog.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ps5_monitor.models import Edition, Product, Source, Store
from ps5_monitor.price_sources import ADAPTERS

_REQUIRED_SECTIONS: tuple[str, ...] = ("products", "stores", "sources")


@dataclass(frozen=True, slots=True)
class Catalog:
    """Validated seed data ready to be upserted into Firestore."""

    products: tuple[Product, ...]
    stores: tuple[Store, ...]
    sources: tuple[Source, ...]


class CatalogError(ValueError):
    """Raised when the seed catalog is missing data or is internally inconsistent."""


def load_catalog(path: str | Path) -> Catalog:
    """Load and validate the YAML catalog at ``path``.

    Raises ``CatalogError`` with an actionable message when an id is missing or
    duplicated, a reference points at an unknown document, an adapter is not
    registered, a target price is not a positive integer, or a top-level section is
    absent.
    """
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    data = _require_mapping(raw, "catalog")
    products = _load_products(_section(data, "products"))
    stores = _load_stores(_section(data, "stores"))
    sources = _load_sources(_section(data, "sources"), products, stores)
    return Catalog(
        products=tuple(products.values()),
        stores=tuple(stores.values()),
        sources=tuple(sources),
    )


def _require_mapping(value: Any, label: str) -> Mapping[str, Any]:
    """Return ``value`` as a mapping or raise ``CatalogError``."""
    if not isinstance(value, Mapping):
        raise CatalogError(f"{label} must be a mapping, got {type(value).__name__}")
    return value


def _section(data: Mapping[str, Any], key: str) -> list[Any]:
    """Return one required top-level list section."""
    if key not in data:
        raise CatalogError(f"catalog is missing required top-level key {key!r}")
    value = data[key]
    if not isinstance(value, list):
        raise CatalogError(
            f"catalog key {key!r} must be a list, got {type(value).__name__}"
        )
    return value


def _entry(entry: Any, kind: str, index: int) -> Mapping[str, Any]:
    """Return a catalog entry as a mapping or raise ``CatalogError``."""
    if not isinstance(entry, Mapping):
        raise CatalogError(
            f"{kind} entry {index} must be a mapping, got {type(entry).__name__}"
        )
    return entry


def _entry_id(entry: Mapping[str, Any], kind: str, index: int) -> str:
    """Return a non-empty entry id or raise ``CatalogError``."""
    value = entry.get("id")
    if not isinstance(value, str) or not value.strip():
        raise CatalogError(f"{kind} entry {index} is missing a non-empty 'id'")
    return value.strip()


def _edition(value: Any) -> Edition:
    """Parse the edition, falling back to ``Edition.STANDARD`` when absent or unknown."""
    if isinstance(value, Edition):
        return value
    try:
        return Edition(str(value))
    except ValueError:
        return Edition.STANDARD


def _target_price(entry: Mapping[str, Any], product_id: str) -> int:
    """Return a positive integer target price or raise ``CatalogError``."""
    value = entry.get("target_price_clp")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise CatalogError(
            f"product {product_id!r} target_price_clp must be a positive integer, "
            f"got {value!r}"
        )
    return value


def _options(entry: Mapping[str, Any], source_id: str) -> dict[str, Any]:
    """Copy the source options into a plain dict."""
    value = entry.get("options")
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise CatalogError(
            f"source {source_id!r} options must be a mapping, got {type(value).__name__}"
        )
    return dict(value)


def _adapter(entry: Mapping[str, Any], source_id: str) -> str:
    """Validate the adapter name against the registry."""
    value = entry.get("adapter")
    if not isinstance(value, str) or value not in ADAPTERS:
        known = ", ".join(sorted(ADAPTERS))
        raise CatalogError(
            f"source {source_id!r} has unknown adapter {value!r}; known adapters: {known}"
        )
    return value


def _load_products(entries: list[Any]) -> dict[str, Product]:
    products: dict[str, Product] = {}
    for index, entry in enumerate(entries):
        item = _entry(entry, "product", index)
        product_id = _entry_id(item, "product", index)
        if product_id in products:
            raise CatalogError(f"duplicate product id {product_id!r}")
        products[product_id] = Product(
            id=product_id,
            name=_as_str(item.get("name")),
            edition=_edition(item.get("edition")),
            target_price_clp=_target_price(item, product_id),
            active=_as_bool(item.get("active"), True),
        )
    return products


def _load_stores(entries: list[Any]) -> dict[str, Store]:
    stores: dict[str, Store] = {}
    for index, entry in enumerate(entries):
        item = _entry(entry, "store", index)
        store_id = _entry_id(item, "store", index)
        if store_id in stores:
            raise CatalogError(f"duplicate store id {store_id!r}")
        stores[store_id] = Store(
            id=store_id,
            name=_as_str(item.get("name")),
            base_url=_as_str(item.get("base_url")),
            enabled=_as_bool(item.get("enabled"), True),
        )
    return stores


def _load_sources(
    entries: list[Any],
    products: Mapping[str, Product],
    stores: Mapping[str, Store],
) -> list[Source]:
    sources: list[Source] = []
    seen: set[str] = set()
    for index, entry in enumerate(entries):
        item = _entry(entry, "source", index)
        source_id = _entry_id(item, "source", index)
        if source_id in seen:
            raise CatalogError(f"duplicate source id {source_id!r}")
        seen.add(source_id)
        product_id = item.get("product_id")
        if not isinstance(product_id, str) or product_id not in products:
            raise CatalogError(
                f"source {source_id!r} references unknown product_id {product_id!r}"
            )
        store_id = item.get("store_id")
        if not isinstance(store_id, str) or store_id not in stores:
            raise CatalogError(
                f"source {source_id!r} references unknown store_id {store_id!r}"
            )
        sources.append(
            Source(
                id=source_id,
                store_id=store_id,
                store_name=stores[store_id].name,
                product_id=product_id,
                adapter=_adapter(item, source_id),
                url=_as_str(item.get("url")),
                enabled=_as_bool(item.get("enabled"), True),
                options=_options(item, source_id),
            )
        )
    return sources


def _as_str(value: Any, default: str = "") -> str:
    """Return ``value`` when it is a string, else ``default``."""
    return value if isinstance(value, str) else default


def _as_bool(value: Any, default: bool) -> bool:
    """Return ``value`` when it is a bool, else ``default``."""
    return value if isinstance(value, bool) else default
