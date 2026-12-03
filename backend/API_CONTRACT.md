# Backend API contract

This file mirrors the backend MVP routes from `.omo/plans/stock-data-monitor-build.md` and the Todo 9 operational surfaces.

| Method | Path | Behavior |
| --- | --- | --- |
| GET | `/health` | Returns `{ status: "ok", telegram_ready: boolean }` without requiring optional Telegram env. |
| GET | `/api/auth/session` | Returns `{ authenticated, auth_enabled }`. Auth endpoints stay public. |
| POST | `/api/auth/login` | Accepts `{ password }`, validates the configured shared password, and issues a 7-day `HttpOnly` `wavemonitor_session` cookie when valid. |
| POST | `/api/auth/logout` | Clears the `wavemonitor_session` cookie. |
| GET | `/api/symbols/query` | Query params: `provider`, `market_type`, `q` (non-blank). Returns up to 25 `{ symbol, label, provider, market_type }` entries in `{ options: [...] }`. Binance USD-M / coin-M filters `exchange_info()` to TRADING symbols; Hyperliquid perpetual includes default and HIP-3 symbols from `all_mids()` and `perp_dexs()`. Both use substring matching on short-lived, per-market directories. Yahoo Finance equity (`provider=yfinance`) queries Yahoo Finance Search. No matches yield an empty array. An unavailable Binance directory yields a normalized symbol suggestion (USD-M appends `USDT` when absent); an unavailable Yahoo Finance or Hyperliquid directory yields no suggestions, or partial Hyperliquid results when available. The UI still allows manual entry. |
| GET | `/api/instruments` | Lists configured instruments with source mappings. |
| POST | `/api/instruments` | Creates an instrument and source mappings. `supports` and `resistances` are arrays of decimal strings; an unset side is `[]`, never `null`. `alert_mode` is `static` (default) or `fixed_drawdown`. In `static` mode, at least one array must be non-empty, every level must be positive, `max(supports) < min(resistances)` when both sides are set, and `high_water` / `fixed_drawdown` must be omitted. In `fixed_drawdown` mode, `high_water` and `fixed_drawdown` are required absolute price amounts, `supports` must be omitted or empty because the single support is derived as `high_water - fixed_drawdown`, and `resistances` accepts at most one level. `near_support_threshold` is required when support exists (including derived support); `risk_reward_threshold` is required only when both sides exist. Inapplicable thresholds may be `null`. Returns **409** with `detail: "Source mapping already exists"` when the request contains duplicate source identities. |
| PUT | `/api/instruments/{instrument_id}` | Replaces instrument fields and source mappings atomically. Uses the same conditional level/threshold contract and **409** semantics as create; failed updates do not partially apply field changes. A successful replacement starts a new rule-evaluation cycle only when rule fields change (`alert_mode`, `supports`, `resistances`, `high_water`, `fixed_drawdown`, `near_support_threshold`, `risk_reward_threshold`). Name, enabled, and source-mapping-only replacements keep the current cycle and `LastRuleState`. |
| PATCH | `/api/instruments/{instrument_id}` | Body `{ enabled: boolean }` only. Toggles monitoring pause/resume without replacing source mappings, rule fields, or the current rule-evaluation cycle. |
| DELETE | `/api/instruments/{instrument_id}` | Deletes an instrument and its source mappings. |
| GET | `/api/instruments/{instrument_id}/status` | Returns the instrument enabled flag, per-source in-memory latest price/error/`last_invalid_state` (rule invalid reason when price is not above support), and recent alerts for that instrument. Latest price/error state is empty after process restart until that source is polled. |
| GET | `/api/prices/latest` | Returns in-memory latest successful prices for **enabled** instruments and **enabled** source mappings only (paused instruments are omitted). `effective_support` is the greatest configured support below the latest price that has never been breached by that source in the current rule-evaluation cycle, or `null`; breached levels remain excluded after price recovery. Required boolean fields `support_breached` / `resistance_broken` are sticky per source only within the current cycle: events from before the latest rule-field `PUT` are ignored, while a post-edit breach/breakout sets its flag for the rest of that cycle. Empty when none qualify or before the first successful poll after process start. |
| GET | `/api/alerts` | Returns recent alert events. Empty when no alerts exist. |
| GET | `/api/source-errors` | Returns collection-level source mappings whose most recent in-memory polling attempt is an error. Empty when no source errors exist; errors reset on process restart. |
| GET | `/api/runtime` | Returns scheduler/provider/Telegram readiness, polling counters, alert/delivery counters, and last tick timestamps. The backward-compatible `observations_written` field counts successful in-memory latest-price updates; it does not represent database writes. |
| GET | `/api/telegram/readiness` | Returns Telegram readiness only; secrets are never exposed. |
| POST | `/api/telegram/test` | Sends a Telegram test only when credentials are configured; response/logs redact secrets. |

## Manual price refresh

`POST /api/prices/refresh` requests a new tick on the existing serial scheduler and
waits for that tick to finish before returning **204** (no body). Requests queued
before a tick starts are coalesced. A request during an existing tick waits for the
next tick, so all enabled sources are attempted after the request. Normal rule
evaluation and notification behavior applies. GET endpoints remain read-only.
The caller then reads `/api/prices/latest` and `/api/runtime` as usual.

Monitoring disabled or a failed tick returns **503**; waiting longer than 45 seconds
returns **504**, without cancelling the background tick. Individual provider failures
do not fail the whole tick: inspect `/api/source-errors` and quote timestamps; a 204
does not guarantee that every provider returned a fresh quote. Authentication is the
same as other `/api/*` routes.

## Historical crossing levels

Each `/api/prices/latest` row includes required `breached_supports` and `broken_resistances` arrays of decimal strings. These contain the distinct support-breach and resistance-breakout event thresholds recorded for that source in the current rule-evaluation cycle, sorted numerically ascending; no events means `[]`. They retain the actual event values after price recovery and exclude prior-cycle events. A single observation crossing several levels records only the threshold selected by the existing rule engine, not every intermediate level. The existing boolean flags are true exactly when their corresponding arrays are non-empty.

## Source mapping identity

- Uniqueness is **per instrument**: `(instrument_id, provider, market_type, symbol)` where `symbol` is normalized to uppercase on input.
- Different instruments may share the same global source triple (e.g. two strategies both monitoring Binance `BTCUSDT`).
- Within one create/update payload, two mappings that normalize to the same triple are rejected with **409** on create (via DB) and should not be sent on update; the scheduler only polls sources whose **instrument** and **source mapping** are both `enabled`.

## Authentication

When `WAVEMONITOR_WEB_PASSWORD` is unset, `/api/*` remains public for local/development compatibility. When it is set, every `/api/*` route requires the signed `wavemonitor_session` cookie except `/api/auth/session`, `/api/auth/login`, and `/api/auth/logout`. `/health` is always public.

The cookie is signed with `WAVEMONITOR_SESSION_SECRET` when set; otherwise the backend generates a random secret on first start and persists it beside the SQLite database file (`session_secret` next to the DB path, or `/data/session_secret` in the default Docker layout).
