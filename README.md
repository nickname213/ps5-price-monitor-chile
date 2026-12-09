# ps5-price-monitor-chile

A Python monitor that tracks PlayStation 5 prices in Chilean stores, stores the price
history in Firebase Cloud Firestore, and notifies you through Telegram when a price
reaches your target or drops significantly.

Built to run on free-tier infrastructure (GitHub Actions scheduled workflow + Firestore
free quota + Telegram Bot API) with no computer left on at home.

## What it does

- Tracks the three comparable editions separately: **PS5 Slim (disc drive)**,
  **PS5 Slim Digital**, and **PS5 Pro**.
- Fetches prices from Chilean stores without credentials where possible (Falabella
  via schema.org JSON-LD) and through pluggable adapters otherwise.
- Persists every observation to Firestore with a deduplication rule: a record is
  written only on a price change, an availability change, or once per heartbeat
  window (default 24 h).
- Keeps the historical minimum per product and store.
- Detects three kinds of alert: `target_reached`, `price_drop`, `back_in_stock`.
- Deduplicates alerts per `(product, store)` with a cooldown and a minimum price
  delta so you do not get spammed.
- Sends a Spanish HTML message to Telegram with store, model, price, savings and a
  direct link.
- Leaves SMS (Twilio) and email (SMTP) as optional additional channels behind the
  same interface.
- Records a run summary per execution, including which sources failed and why.

## Architecture

```text
config/sources.yaml  ->  catalog.py  ->  FirestorePriceStore
                                              |
main.run_monitor  ->  price_sources (adapters)  ->  offers
                                              |
                                              +-> alert_service (policy)
                                              +-> notifications (telegram / sms)
                                              +-> Firestore (history, stats, alerts, runs, source_status)
```

The monitor, the sources, the storage and the notifiers are decoupled behind
protocols (`PriceSourceAdapter`, `PriceStore`, `Notifier`), so you can swap the
scheduler, add a store or change the notification channel without rewriting the
project.

## Quick start

```bash
python -m venv .venv
# Windows
.\.venv\Scripts\activate
# Linux / macOS
source .venv/bin/activate

pip install -r requirements-dev.txt   # runtime + pytest
pip install -e .                      # makes `python -m ps5_monitor.main` importable
cp .env.example .env                  # then fill in your values
```

Without the editable install the package is not importable from the repository root and
`python -m ps5_monitor.main` fails with `ModuleNotFoundError: No module named
'ps5_monitor'`; in that case prefix the commands with `PYTHONPATH=src`.

Validate the project without touching the network or Firestore:

```bash
python -m ps5_monitor.main check-config
python -m pytest -q
```

## Configuration

All configuration comes from environment variables (see `.env.example`) and from
`config/sources.yaml`.

| Variable | Purpose |
| --- | --- |
| `FIREBASE_CREDENTIALS_PATH` | Path to a Firebase service account JSON |
| `FIREBASE_PROJECT_ID` | Firebase project id (also read from the JSON) |
| `TELEGRAM_BOT_TOKEN` | Telegram bot token from @BotFather |
| `TELEGRAM_CHAT_ID` | Chat or group id that receives the alerts |
| `EMAIL_TO` | Recipient address for email alerts (optional) |
| `EMAIL_FROM` | Sender address (defaults to `SMTP_USER`) |
| `SMTP_HOST` | SMTP server (e.g. `smtp.gmail.com`) |
| `SMTP_PORT` | SMTP port (default `587`) |
| `SMTP_USER` | SMTP login (Gmail: your address) |
| `SMTP_PASSWORD` | SMTP password or Gmail app password |
| `SMS_TO` | Recipient phone in E.164 (e.g. `+56975644617`) |
| `TWILIO_ACCOUNT_SID` | Twilio account SID (optional) |
| `TWILIO_AUTH_TOKEN` | Twilio auth token (optional) |
| `TWILIO_FROM_NUMBER` | Twilio sender number (optional) |
| `SOURCES_CONFIG_PATH` | Path to the YAML catalog (default `config/sources.yaml`) |
| `ALERT_COOLDOWN_HOURS` | Hours between repeated alerts for the same product/store |
| `DROP_ALERT_PCT` | Minimum drop percentage to alert even above target (0 disables it) |
| `MIN_REPEAT_DELTA_CLP` | Price improvement required to re-alert inside the cooldown |
| `HISTORY_HEARTBEAT_HOURS` | Minimum interval between identical heartbeat records |
| `HTTP_TIMEOUT_SECONDS` | Per-request timeout |
| `REQUEST_DELAY_SECONDS` | Delay between source fetches |
| `DRY_RUN` | `true` runs the pipeline without writing to Firestore or sending alerts |

The YAML catalog defines the products, stores and sources. Edit it to change
target prices or to enable/disable a source.

## Running

Seed the catalog into Firestore once (or after changing `config/sources.yaml`):

```bash
python -m ps5_monitor.main seed
python -m ps5_monitor.main seed --dry-run   # preview the counts only
```

Run a single monitoring pass:

```bash
python -m ps5_monitor.main run
python -m ps5_monitor.main run --dry-run
python -m ps5_monitor.main run --product ps5-pro --source falabella-ps5-pro
```

For a daily digest (even when there is no offer), add `--daily-summary`. It is delivered
through the email channel when SMTP is configured and falls back to the main notifier
otherwise:

```bash
python -m ps5_monitor.main run --daily-summary
```

Validate the setup:

```bash
python -m ps5_monitor.main check-config
python -m ps5_monitor.main check-config --test-telegram
```

Exit codes: `0` ok, `1` partial failure, `2` failed / usage error / unexpected crash,
`3` config error. An error the CLI does not recognize is logged with its traceback and
reported as `2`, so a schedule can never mistake a crash for a partial pass.

## Deploying on GitHub Actions

`.github/workflows/monitor.yml` runs one monitoring pass on a schedule (every two hours,
plus a morning digest at 08:03 `America/Santiago`) and can also be started manually from
the **Actions** tab. Public repositories get free Actions minutes with no monthly cap.

Two scheduling rules decide whether the pass ever runs: scheduled workflows only run from
the repository's **default branch**, so this file has to be merged there first; and GitHub
automatically **disables a scheduled workflow in a public repository after 60 days with no
repository activity**, which you then re-enable from the Actions tab.

1. Create the Telegram bot with @BotFather, send it a message once, and read your
   `chat_id` from `https://api.telegram.org/bot<TOKEN>/getUpdates`.
2. Set the repository secrets. The service account is passed base64-encoded so a trailing
   newline or a CRLF conversion can never mangle the JSON on its way into the secret.
   (Actions does accept multi-line secret values; base64 is simply the reproducible path.)

   ```bash
   # Linux / macOS
   base64 -w0 credential-json/<service-account>.json | gh secret set FIREBASE_CREDENTIALS_JSON_B64
   # Windows PowerShell
   [Convert]::ToBase64String([IO.File]::ReadAllBytes("credential-json/<service-account>.json")) | gh secret set FIREBASE_CREDENTIALS_JSON_B64

   gh secret set FIREBASE_PROJECT_ID
   gh secret set TELEGRAM_BOT_TOKEN
   gh secret set TELEGRAM_CHAT_ID
   ```

   Optional: `MERCADOLIBRE_ACCESS_TOKEN`, and `EMAIL_TO`, `EMAIL_FROM`, `SMTP_HOST`,
   `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` to enable the email channel. An unset secret
   resolves to an empty string, which the configuration treats as "not configured".
3. Trigger a manual run with **dry_run** enabled and confirm the stores answer, then
   disable it on the next run to start persisting.

The workflow materializes the service account into the runner's temporary directory, so
no credential is ever committed. Note that Actions runners use datacenter IP addresses:
if a store starts returning `403` or connection errors only in CI, that is the reason.

The job environment is the whole configuration surface of a scheduled pass: it wires
Firebase, Telegram and the optional email channel, and nothing else. The alert policy
(`ALERT_COOLDOWN_HOURS`, `DROP_ALERT_PCT`, `MIN_REPEAT_DELTA_CLP`,
`HISTORY_HEARTBEAT_HOURS`), the HTTP tuning (`HTTP_TIMEOUT_SECONDS`,
`REQUEST_DELAY_SECONDS`, `HTTP_USER_AGENT`) and the Twilio SMS channel are not forwarded, so
they keep their code defaults and SMS alerts never fire from CI. A local `.env` therefore
does not change what the schedule does; add the names you need to the `env:` block of
`monitor.yml` to opt in.

### Why not PythonAnywhere

This project previously documented a free PythonAnywhere scheduled task. That no longer
works, for two independent reasons verified against the PythonAnywhere documentation:

- Scheduled tasks are unavailable on free accounts created after 2026-01-15, and were
  limited to one run per day.
- Free accounts only reach an allowlisted set of outbound hosts. `api.mercadolibre.com`,
  `*.googleapis.com` and `api.telegram.org` are listed; `www.falabella.com`,
  `www.paris.cl`, `www.ripley.cl`, `www.lider.cl` and `www.pcfactory.cl` are not, so the
  scraping sources cannot be reached without a paid plan.

## Adding a store

1. Add a `Store` and one or more `Source` entries to `config/sources.yaml`.
2. Pick an adapter:
   - `jsonld_listing` for any store that publishes schema.org `ItemList` JSON-LD
     (no code change needed).
   - `mercadolibre` for Mercado Libre (requires `MERCADOLIBRE_ACCESS_TOKEN`).
   - `html_product` as a last resort, with `price_selector` / `availability_selector`
     tuned to the page.
3. If none of the adapters fit, implement a new `PriceSourceAdapter` and register it
   in `ADAPTERS` inside `src/ps5_monitor/price_sources.py`.
4. Re-run `seed` and `run --dry-run` before enabling the source.

## Tests

The suite is fully offline (no Firestore, no network):

```bash
python -m pytest -q
```

`httpx.MockTransport` stands in for the HTTP layer and an in-memory repository
stands in for Firestore, so the tests run in CI without credentials.

## Troubleshooting

- **Mercado Libre returns HTTP 403.** The search endpoint requires an access token
  since 2025. Create a free application at `developers.mercadolibre.cl`, obtain a
  token, set `MERCADOLIBRE_ACCESS_TOKEN`, and flip the `mercadolibre` sources to
  `enabled: true` in the YAML.
- **A Falabella price looks wrong.** The adapter takes the cheapest offer whose
  currency is CLP from the `ItemList` JSON-LD. Inspect the page with
  `python -c` over `__NEXT_DATA__` and tighten `required_title_terms` /
  `exclude_title_terms` in the YAML.
- **No alerts arrive.** Check `check-config`, confirm `TELEGRAM_BOT_TOKEN` and
  `TELEGRAM_CHAT_ID`, run with `--test-telegram`, and verify the target prices in
  `config/sources.yaml` (all three are above the current market price by default).
- **Gmail rejects the SMTP login.** Create an app password at
  `myaccount.google.com/apppasswords` (requires 2-Step Verification) and put it in
  `SMTP_PASSWORD`. Regular account passwords do not work over SMTP anymore.
- **Firestore writes fail.** Confirm the service account JSON path and that the
  project id matches. The free tier allows 50 000 reads/day and 20 000 writes/day,
  which is far above what a daily run produces.
- **Repeated identical records.** The heartbeat window is 24 h by default; lower
  `HISTORY_HEARTBEAT_HOURS` only if you want a denser series.
