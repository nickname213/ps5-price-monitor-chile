---
name: ps5-price-monitor
description: "Trigger: ps5 price monitor, playstation 5 chile, precio ps5, monitor precios, falabella ps5, mercadolibre ps5. Maintain and extend the PS5 price monitor for Chilean stores, its Firestore schema, alert policy, and source adapters."
license: Apache-2.0
metadata:
  author: "nickname213"
  version: "1.0"
---

# ps5-price-monitor

## Activation Contract

Load this skill when working on the `ps5-price-monitor-chile` repository: adding a
store, changing the alert policy, editing the Firestore schema, debugging a price
source, or running a monitoring pass.

## Hard Rules

- Prices are always stored as integer CLP. Never introduce floats into Firestore.
- The three editions (`standard`, `digital`, `pro`) are never mixed. A source always
  targets one edition; filters in `config/sources.yaml` enforce it.
- `firebase_admin` is imported lazily inside `FirestorePriceStore.from_settings`.
  Do not move it to module level or tests break.
- Network I/O goes through an injected `httpx.Client` so tests use
  `httpx.MockTransport`.
- One failing source must not stop the run: wrap per-source work in `fetch_source`
  and record the failure in `source_status` and the run summary.
- Alert dedup lives in `alert_service.AlertPolicy`; do not re-implement it in
  notifiers or storage.
- Secrets never appear in logs, commits, or alert messages.

## Decision Gates

| Need | Action |
| --- | --- |
| Add a store that publishes schema.org `ItemList` | Add a `jsonld_listing` source in YAML, no code change |
| Add a store needing auth or a bespoke API | Implement a new `PriceSourceAdapter` and register it in `ADAPTERS` |
| Change target prices or cooldowns | Edit `config/sources.yaml` or `.env`, then `seed` |
| Change the Firestore schema | Update `firebase_service.py`, `firestore.indexes.json`, and this skill |
| Add a notification channel | Implement `Notifier` in `notifications/` and wire it in `build_notifier` |

## Execution Steps

1. Read `odd/tasks/ps5-price-monitor-chile.md` for the design and pending tasks.
2. Run `python -m ps5_monitor.main check-config` to confirm the environment.
3. Run `python -m ps5_monitor.main run --dry-run` to exercise the pipeline offline.
4. Run `python -m pytest -q` before committing; the suite must stay fully offline.
5. Seed after changing the catalog: `python -m ps5_monitor.main seed`.

## Output Contract

Return: files changed, test counts, and the live output of `run --dry-run` when a
source was touched. Never commit credentials or `.env`.

## References

- `odd/tasks/ps5-price-monitor-chile.md` — design, schema, task list
- `README.md` — setup, deployment, troubleshooting
- `config/sources.yaml` — products, stores, sources
- `firestore.indexes.json` — composite indexes