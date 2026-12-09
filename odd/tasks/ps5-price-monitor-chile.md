# ODD Feature: ps5-price-monitor-chile

## Objective

Build a Python service that monitors PlayStation 5 prices in Chilean stores, persists
the price history in Firebase Cloud Firestore, and notifies the user through Telegram
when a configured target price is reached or a meaningful drop happens. Everything must
run on free-tier infrastructure (PythonAnywhere scheduled task), with no always-on
machine at home.

## Problem

PS5 prices in Chile move constantly across retailers and across three different models
(Slim with disc drive, Slim Digital, Pro). Comparing them manually is slow and the good
discounts disappear in hours. A cron-driven monitor removes the manual checking, keeps a
comparable per-model/per-store history, and reports only real opportunities instead of
spamming every price tick.

## Why

- Prices are only comparable per model, so the monitor must never mix editions.
- Free hosting means the job must be resilient: one failing store cannot break the run.
- Alert fatigue is the main failure mode of price monitors, so deduplication and a
  cooldown are first-class behavior, not an afterthought.

## Scope

In scope:

- Python package `src/ps5_monitor` with config, models, source adapters, Firestore
  repository, alert policy, notifiers, and a CLI entrypoint.
- Two source adapters: MercadoLibre Chile public search API (real, no auth by default)
  and a generic HTML product adapter that reads schema.org JSON-LD, then Open Graph /
  product meta tags, then optional CSS selectors.
- Firestore schema, security-relevant config, composite index definitions, and a seed
  command that loads products/sources from a versioned YAML file.
- Telegram notifier plus an optional Twilio SMS notifier behind the same interface.
- Pytest suite that runs offline (no Firestore, no network) using fakes.
- README with setup, deployment, and troubleshooting.
- Project skill at `.opencode/skills/ps5-price-monitor/SKILL.md`.

Out of scope:

- Buying automation, captcha solving, or scraping pages that forbid it.
- A web UI or dashboard.
- Paid notification providers (SMS stays optional/pluggable).

## Constraints

- Python 3.11+ (local runtime is 3.14).
- Free tier only: PythonAnywhere scheduled task, Firestore free quota, Telegram Bot API.
- Firebase service account JSON must never be committed (`credential-json/` is ignored).
- All network I/O goes through `httpx` so tests can inject `httpx.MockTransport`.
- Price values are stored as integer CLP, never float.
- Selectors for real stores are configuration, not code: a store change must be a YAML
  edit, not a code change.

## Design Decisions

| Decision | Choice | Rationale |
| --- | --- | --- |
| Architecture | Monitor orchestration separated from sources, storage, alerts, notifications | Allows swapping scheduler, adding stores, or changing the notifier without touching the rest |
| Price model | Single integer `price_clp` plus the raw string | Avoids float rounding and keeps traceability |
| Source adapters | Protocol + registry (`mercadolibre`, `html_product`) | New store = new adapter or new YAML entry |
| HTML extraction order | JSON-LD -> meta tags -> CSS selector | Durability: JSON-LD is a published standard, CSS classes change every redesign |
| Storage interface | `PriceStore` protocol with `FirestorePriceStore` and an in-memory fake for tests | Unit tests stay offline and fast |
| History dedup | Persist only on price change, availability change, or heartbeat interval | Satisfies "avoid unnecessary duplicate records" without losing the time series |
| Alert dedup | Per (product, store) state: `last_alert_at`, `last_alert_price_clp`, plus cooldown and minimum delta | Prevents repeated alerts for the same price |
| Alert reasons | `target_reached`, `price_drop`, `back_in_stock` | Matches the offer-detection requirements |
| Failure isolation | Each source fetch is wrapped; failures recorded in `runs` and `source_status` | A broken store must not stop the other stores |
| Notifier | `Notifier` protocol, `MultiNotifier`, `NullNotifier` for dry runs | Telegram now, SMS later, no coupling |
| Idempotent runs | `run_id` derived from UTC timestamp; every write tagged with it | Makes a re-run auditable |
| Scheduler | PythonAnywhere scheduled task calling `python -m ps5_monitor.main run` | Free, no home machine required |

## Firestore Schema

```
products/{product_id}
  name, edition ("standard" | "digital" | "pro"), target_price_clp, active,
  created_at, updated_at

stores/{store_id}
  name, base_url, enabled

sources/{source_id}
  store_id, product_id, adapter, url, enabled, options (map)

price_history/{entry_id}
  product_id, store_id, source_id, price_clp, raw_price, currency,
  availability, url, title, observed_at, run_id

price_stats/{product_id}__{store_id}
  last_price_clp, previous_price_clp, last_availability, last_observed_at,
  lowest_price_clp, lowest_price_at, last_alert_at, last_alert_price_clp

alerts/{alert_id}
  product_id, store_id, reason, price_clp, target_price_clp, savings_clp,
  savings_pct, is_new_low, channel, status, error, url, created_at

runs/{run_id}
  started_at, finished_at, status, products, sources_total, sources_ok,
  sources_failed, offers_persisted, alerts_sent, alerts_failed, errors

source_status/{source_id}
  last_run_at, last_success_at, last_error, consecutive_failures, last_price_clp
```

Composite indexes: `price_history(product_id ASC, observed_at DESC)` and
`alerts(product_id ASC, created_at DESC)`.

## Tasks

| ID | Task | Route | Trigger evidence | Checks |
| --- | --- | --- | --- | --- |
| T1 | Scaffold project: package layout, `config.py`, `models.py`, CLI-free foundation, `.env.example`, `.gitignore`, `requirements.txt`, `config/sources.yaml`, `firestore.indexes.json` | delegated | Writer trigger: 2+ non-trivial files | `python -m compileall src` |
| T2 | Implement `price_sources.py`: CLP parsing, availability parsing, `mercadolibre` adapter, `html_product` adapter, adapter registry, parallel-safe `fetch_all`; tests with fixtures and `httpx.MockTransport` | delegated | Writer trigger: 2+ non-trivial files | `pytest tests/test_price_sources.py` |
| T3 | Implement `firebase_service.py`: `PriceStore` protocol, `FirestorePriceStore`, history dedup rule, stats persistence, run and alert records, source status | delegated | Writer trigger: 2+ non-trivial files | `pytest tests/test_firebase_service.py` |
| T4 | Implement `alert_service.py` + `notifications/telegram.py` + `notifications/sms.py`: alert policy, message formatting, notifier protocol, Telegram and Twilio senders; tests | delegated | Writer trigger: 2+ non-trivial files | `pytest tests/test_alert_service.py tests/test_notifications.py` |
| T5 | Implement `main.py`: `run`, `seed`, `check-config` commands, orchestration, exit codes, dry run; end-to-end tests with fakes | delegated | Writer trigger: 2+ non-trivial files | `pytest tests/test_main.py` |
| T6 | Docs: `README.md`, `.opencode/skills/ps5-price-monitor/SKILL.md`, refresh `.atl/skill-registry.md` | delegated | Writer trigger: 2+ non-trivial files | `pytest` full suite |
| T7 | Scheduled deployment: GitHub Actions workflow (`monitor.yml`) plus truthful deployment docs; free-tier alternatives evaluated and rejected with evidence | inline | Writer trigger not fired: one non-trivial file (the workflow) plus a mechanical README correction | `gh workflow run monitor.yml -f dry_run=true` green on the runner |

## Delivery

- Delivery strategy: `ask-on-risk` (default).
- Chain strategy: pending user decision at delivery time (push/PR are user decisions).
- Forecast at creation: ~1900 authored changed lines, above the ~400 review budget, so
  the feature is sliced into six work units that can map to chained PRs later.
- Work units are committed on `feature/ps5-price-monitor-chile` as they close.

## Acceptance Criteria

- `python -m ps5_monitor.main run --dry-run` executes offline-capable sources and reports
  a run summary without writing to Firestore.
- `parse_clp` handles `$529.990`, `529990`, `529,990`, `CLP 529.990`, and rejects junk.
- A cheaper offer for the same product and store sends exactly one Telegram message, and
  a repeated run inside the cooldown sends none.
- One failing source is recorded as failed while the rest of the run completes.
- History does not grow with duplicate identical observations inside the heartbeat window.
- The full test suite passes with no network access and no Firebase credentials.

## Progress

- [x] T1 Scaffold — commit `fdfeb75`
- [x] T2 Price sources
- [x] T3 Firestore repository
- [x] T4 Alerts and notifications
- [x] T5 Orchestration CLI
- [x] T6 Docs and skill
- [x] T7 Scheduled deployment on GitHub Actions — commits `b14c9d8`, `574853b` (branch
  `feat/github-actions-monitor`); merge to `Main` is a user decision and is what activates
  the schedule

## Verification Evidence

| Task | Command | Result | Commit |
| --- | --- | --- | --- |
| T1 | `python -m compileall -q src tests` | exit 0; imports of firebase-admin, httpx, bs4, yaml, dotenv OK | `fdfeb75` |
| T2 | `pytest tests/test_price_sources.py -o addopts="" -q` | 59 passed in 0.29s | `7b851bd` |
| T3 | `pytest -o addopts="" -q` | 122 passed in 1.11s | `bf0f324` |
| T4 | `pytest -o addopts="" -q` | 166 passed in 1.46s | `d7e8225` |
| T5 | `pytest -o addopts="" -q` | 207 passed in 4.17s | `6deabc0` |
| T6 | `pytest -o addopts="" -q` | 207 passed in 4.17s | `51f27b8` |
| Live | `run --dry-run` + `run` (x2) | 3 offers persisted, 0 on 2nd run (dedup verified), 0 alerts (all above target) | `51f27b8` |
| T7 local | `python -m pytest -p no:cacheprovider` | 211 passed in 1.39s, fully offline (corrects the earlier "145 passed" miscount for `b14c9d8`) | `b14c9d8` |
| T7 local | `PYTHONPATH=src python -m ps5_monitor.main check-config` | catalog OK (3 products, 6 stores, 10 sources), firestore OK, telegram OK | `b14c9d8` |
| T7 local | `PYTHONPATH=src python -m ps5_monitor.main run --dry-run` | partial, exit 1: 2 sources ok, `falabella-ps5-slim-standard` 0 of 28 survived filtering | `b14c9d8` |
| T7 CI | `gh workflow run monitor.yml --ref feat/github-actions-monitor -f dry_run=true` (run `48333742396`) | job green in 23s; Falabella returned **HTTP 200** for all three queries from runner IPs; ps5-pro 2449990 and ps5-slim-digital 1149990 CLP read correctly; exit 1 surfaced as a warning, not a red schedule | `574853b` |
| Host evaluation | Vercel and PythonAnywhere official docs (2026-12-09) | Vercel Hobby: daily cron only. PythonAnywhere: no scheduled tasks on free accounts created after 2026-01-15, and the free outbound allowlist excludes falabella.com, paris.cl, ripley.cl, lider.cl, pcfactory.cl | `b14c9d8` |
| T7 review | Blind read-only review of `aaa4a45..b3e0cd1` against the GitHub Actions context-availability table, the schedule docs, and the CLI source | Two real defects: the bot token reaches the pass log through httpx INFO request lines; an unexpected crash exits 1 and the schedule tolerates 1 as "partial" | `b3e0cd1` |
| T7 CI post-fix | `gh workflow run monitor.yml -f dry_run=true` (run `48339368624`) on `7e83195` | job green in 22s; the public log contains neither the real bot token nor the string `api.telegram.org`, and zero `INFO httpx` lines remain; pass still reports 2 ok / 1 failed | `7e83195` |
| T7 review | independent fresh-context verifier over `aaa4a45..b3e0cd1` | runtime is not eligible for immutable receipt review (only claude-code and codex), so the tier stayed `high/unassessable` and review was covered by a separate read-only verifier instead of a native receipt; findings 1, 2, 3, 5 and 6 were accepted and fixed in `7e83195` | `7e83195` |
| T7 review fix | `python -m pytest -p no:cacheprovider` | 215 passed in 1.36s: +2 logging tests (token absent at INFO, still absent at DEBUG), +2 exit-code tests (crash yields 2, `ConfigError` still yields 3) | `7e83195` |
| T7 review fix | Offline `httpx.MockTransport` capture with and without the logger pin | Without the pin the stream holds `.../bot123456789:SECRET-BOT-TOKEN/sendMessage`; with `configure_logging("INFO")` the stream is empty | `7e83195` |
| T7 review fix | `.venv\Scripts\python.exe -c "yaml.safe_load(...)"` on `monitor.yml` | Loads; 10 named steps, `Detect crash` present before the tolerating guard | `7e83195` |
| T7 review fix | `bash` run of the extracted "Resolve pass arguments" script for six event cases | schedule regular -> `run`; schedule digest -> `run --daily-summary`; dispatch dry-run -> `run --dry-run`; dispatch both -> `run --daily-summary --dry-run`; dispatch plain -> `run`; unrecognized cron -> `run` plus `::warning::unrecognized schedule expression...`; `set -euo pipefail` never aborts the step | `7e83195` |
| T7 review fix | `bash` run of the extracted guard predicate for pass logs with and without a traceback | exit 1 with a traceback -> step runs and fails; exit 1 clean -> step skipped; exit 0 -> skipped; exit 2 and 3 -> fail | `7e83195` |

## Review Follow-up (T7)

Two findings from the read-only review of the workflow were fixed on top of `b3e0cd1`:

- **Credential in the log stream.** `configure_logging` set the root level, which enabled
  `httpx` INFO request lines; those print the full Telegram URL and the bot token sits in
  its path. The HTTP client loggers are now pinned to WARNING inside `configure_logging`, so
  no log level can put a credential in the pass log that the summary tails.
- **Crash reported as partial.** `main()` converted only `ConfigError`, `CatalogError` and
  `OSError` to exit 3, so any other exception left the interpreter to exit 1 — the code the
  contract reserves for a partial pass, which the schedule tolerates. `main()` now logs the
  traceback and returns 2. `monitor.yml` additionally greps the pass log for a traceback and
  forces the run red even if a future code path bypasses that handler.

The workflow also stopped interpolating `${{ }}` into a shell command line (arguments now
travel through `env: ARGS`), neutralizes carriage returns and backticks before embedding the
pass log in the public job summary, warns instead of silently dropping the digest when the
triggering cron matches neither known schedule, and drops the per-run `pip` self-upgrade in
favour of `cache: pip`.

## Open Issues Found During T7

- 7 of 10 catalog sources are `enabled: false` (all MercadoLibre, Paris, PCFactory, Ripley
  and Lider sources), so a scheduled pass watches Falabella only.
- `falabella-ps5-slim-standard` fails every run: Falabella Chile now returns the Slim
  *Edición Digital* and accessories for that query, and the `exclude_title_terms` list
  correctly drops them. An empty-but-valid result is reported as a `SourceError`, which
  makes every pass end `partial` instead of "no offer this time".

## Next Step

Merge `feat/github-actions-monitor` into `Main` to activate the schedule, then decide the
two open issues above.
