# ps5-price-monitor-chile

A Python monitor that tracks PlayStation 5 prices in Chilean stores, stores the price
history in Firebase Cloud Firestore, and notifies you through Telegram when a price
reaches your target or drops significantly.

Built to run on free-tier infrastructure (PythonAnywhere scheduled task + Firestore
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
cp .env.example .env                  # then fill in your values
```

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

For a daily digest email (even when there is no offer), add `--daily-summary`:

```bash
python -m ps5_monitor.main run --daily-summary
```

Validate the setup:

```bash
python -m ps5_monitor.main check-config
python -m ps5_monitor.main check-config --test-telegram
```

Exit codes: `0` ok, `1` partial failure, `2` failed / usage error, `3` config error.

## Deploying on PythonAnywhere

1. Create a free account and upload the project (or clone it).
2. Create a virtualenv and install `requirements.txt`.
3. Upload your Firebase service account JSON and set
   `FIREBASE_CREDENTIALS_PATH` in the scheduled task environment.
4. Create a **Scheduled Task** (free tier allows daily execution) that runs:

   ```bash
   /home/<user>/.virtualenvs/ps5/bin/python -m ps5_monitor.main run --daily-summary
   ```

   with the working directory set to the project root and the schedule set to
   **daily at 08:00 (Chile time)**. The `--daily-summary` flag sends a daily
   digest email even when no offer is detected; immediate alert emails are still
   sent whenever a real offer appears.
5. Create a Telegram bot with @BotFather, send it a message once, and obtain your
   `chat_id` (for example with `https://api.telegram.org/bot<TOKEN>/getUpdates`).
6. Set `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` in the task environment.

No home computer needs to stay on: PythonAnywhere runs the task for you.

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
