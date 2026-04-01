# Design: continuous flight monitoring with per-user `/track` and dedupe

## Date
2026-03-27

## Topic
Continuous monitoring for `flight_bot` with a conversational `/track` dialog, per-user settings, and “notify once” deduplication.

## Overview
Today `flight_bot` sends daily results for a fixed route and fixed filters. We will extend it to support **continuous monitoring**: users configure a set of search parameters via a dialog, the bot periodically checks for matching flights, and sends Telegram notifications **only when new matching offers appear**.

Key requirements (confirmed):
- Per-user monitoring settings (each user has their own configuration).
- `/track` starts monitoring via a multi-step dialog.
- Re-running `/track` replaces the previous active monitoring for that user.
- `/stop` is manual and disables monitoring immediately.
- Monitoring auto-stops after the configured `date_end`.
- “Notify once” deduplication: if the same flight variant appears again, it is not re-sent.
- City inputs are **free-form city names**; if city-name → code resolution produces multiple options, the bot shows a list and asks the user to choose.
- Transfers constraint: allow **direct only or up to one transfer** (`transfers <= 1`).
- Price constraint: `price <= max_price`.
- Duration constraint: `duration_hours <= max_duration_hours` where `max_duration_hours` is provided in the dialog as a numeric hours value (e.g. `15`).
- Search date constraint: only departures in `[date_start, date_end]` (inclusive).
- “Matching new offers”: send **all** newly discovered matching variants (not only cheapest).
- Check frequency: guarantee that a user is checked with a maximum delay of ~5 hours (best-effort scheduling; see below).
- Dedup history must persist across bot restarts (stored on disk).

## Goals
1. Add `/track` dialog flow for collecting per-user monitoring parameters.
2. Implement a continuous monitoring loop that periodically checks Travelpayouts for flights matching the saved parameters.
3. Notify users only for new matching “flight variants” (deduped by a stable key).
4. Persist both monitoring state and dedup history across restarts (so `/stop` and restarts do not re-send already notified variants).

## Non-Goals (explicitly out of scope)
- Ticket purchase / booking flows.
- Complex itinerary constraints (multiple segments beyond what Travelpayouts returns).
- Multi-watch per user (not required; `/track` replaces the active one).
- Searching “always on” without respecting `date_end` (auto-stop required).

## User Interaction Design

### Commands
- `/track`
  - Starts a dialog that collects and validates:
    1. `from_city` (city name)
    2. `to_city` (city name)
    3. `date_start` (YYYY-MM-DD)
    4. `date_end` (YYYY-MM-DD)
    5. `max_price` (integer rubles)
    6. `max_duration_hours` (numeric hours, e.g. `15`)
    7. (Optional step when city-name resolution yields multiple codes) show candidates and ask user to pick by number.
    8. Confirmation summary + activation message
  - After confirmation: saves a new active watch for that user (replacing any previous active watch).
- `/stop`
  - Disables monitoring immediately for that user.
  - Does not clear dedup history.
- Existing commands:
  - `/start` should remain as a help/landing command.
  - `/check` can remain as a manual “single run” command (implementation choice: keep current behavior or adapt to use the new search parameters).

### Dialog semantics
- “Replace” behavior: a second `/track` overwrites the active watch settings for that user and sets `last_checked_at = now - 5 hours` (the same value as the maximum delay target). This guarantees the next monitoring iteration can check the user immediately.
- “Notify once”: dedup history is independent from active monitoring state.

### City resolution in the dialog
Problem: Travelpayouts APIs often expect location/codes rather than arbitrary city names.

Plan:
1. The bot tries to resolve each city name into one or more candidate codes Travelpayouts accepts.
2. Outcomes for each city input:
   - 1 candidate: accept automatically and continue the dialog.
   - 2–5 candidates: show the list and ask the user to pick by number.
   - 0 candidates (or only unusable candidates): ask the user to re-enter the city name (shorter/English/RU variant), or temporarily request IATA codes to proceed.
3. The chosen codes are stored in the user watch so that subsequent monitoring does not require repeated resolution.

Implementation note (to validate during implementation):
- City resolution can be implemented using:
  - Travelpayouts/partner “locations” search endpoint if available for free-form city names, and/or
  - fallback heuristics and user selection if the API does not return usable results.

## Monitoring & Scheduling Design

### State model
We need persistent storage for:
1. Active watch per user (parameters + status).
2. Sent-variant dedup history (variant keys).

Proposed storage: SQLite file (using Python’s built-in `sqlite3` module; no new dependencies).

Tables (conceptual):
- `watches`
  - `user_id` (Telegram user identifier, unique)
  - `chat_id` (where to send notifications; might be equal to user chat)
  - `from_code`, `to_code` (resolved travel codes)
  - `date_start` (YYYY-MM-DD)
  - `date_end` (YYYY-MM-DD)
  - `max_price` (integer)
  - `max_duration_hours` (integer or real)
  - `max_transfers` (fixed to `1` per confirmed requirement)
  - `status` (`active` | `stopped` | `expired`)
  - `last_checked_at` (timestamp)
  - `created_at`, `updated_at`
- `sent_variants`
  - `variant_key` (string; de-duplication key)
  - `user_id` (scopes dedupe per user)
  - `sent_at` (timestamp)

ДБ-констрейнты (обязательно для корректной дедупликации):
- `UNIQUE(user_id, variant_key)` — один пользователь получит уведомление по одному и тому же варианту только один раз.
- Добавить индекс на `(user_id, variant_key)` для быстрых проверок существования ключа.

Dedupe scope decision (final):
- Confirmed: “notify once on one variant per flight option”.
- Dedupe is scoped per user (`sent_variants.user_id`), so different users can be notified independently.

### “Notify once” variant key
Confirmed dedupe key components:
- `route` (from_code -> to_code)
- `departure_date` (date component only)
- `price`
- `airline + flight_number`

Variant key format (example):
`{from_code}|{to_code}|{departure_date}|{price}|{airline}|{flight_number}`

Clarifications:
- `departure time` is intentionally NOT included in the dedupe key because the confirmed dedupe requirement uses `departure_date` only. The notification message can still include time if available, but de-duplication is date-based.
- Since `price` is part of the key, the bot will treat price changes as new variants (and re-notify if they meet all filters).
- Normalization contract for dedupe key components:
  - `airline` and `flight_number` are trimmed and normalized for case/whitespace before composing `variant_key`.
  - If Travelpayouts responses lack `airline` or `flight_number` for a ticket:
    - use empty-string placeholders for missing parts (so the key is still deterministic),
    - and additionally include `transfers` and `duration` in the key *only for the fallback case* to avoid collapsing distinct offers into one key.

### Continuous monitoring loop
We will introduce a background periodic task in `main.py` (or a dedicated module) that:
1. Runs on a global tick interval (e.g. every 30 minutes).
2. Selects users whose watches are `active` and where:
   - `now >= last_checked_at + 5 hours` (best-effort guarantee)
   - and `now_date <= date_end` (auto-stop/expiry check)
3. For each due watch:
   - fetch candidate flights for the watch’s date window, focusing on upcoming departures:
     - only consider departures in `[max(date_start, today), date_end]` (inclusive),
     - request month partitions that intersect that window, then filter by exact departure date,
   - filter using the AND conditions,
   - send notifications for matching results whose `variant_key` is not in `sent_variants` for the user,
   - update `last_checked_at`.

Auto-stop:
- If `today > date_end` then mark watch as `expired` (stop checking it).
- Dedup history remains in DB.

Timezone rules (important for date boundaries):
- `now_date`, `date_start`, and `date_end` comparisons are evaluated in `Europe/Moscow` timezone to match the user’s intended local dates.

Error handling:
- Travelpayouts/network errors:
  - log error,
  - keep watch active and update `last_checked_at` conservatively (or retry next tick depending on implementation choice).
- Invalid/empty results:
  - no notifications,
  - still update `last_checked_at` to avoid hammering.

## Travelpayouts API Integration Design
Current code already:
- Calls Travelpayouts “cheap prices” endpoint for `origin`, `destination`, and `depart_date` at month granularity.
- Parses tickets, filters by:
  - `price <= MAX_PRICE_RUB`
  - `duration <= MAX_DURATION_MINUTES` (converted)
  - and filters departure date to next 7 days.

Changes required:
1. Generalize `get_cheap_flights(origin, destination)` to accept:
   - `date_start`, `date_end` as exact dates
   - per-watch `max_price` and `max_duration_hours`
2. Filter tickets to the precise date range `[date_start, date_end]`.
3. Enforce `transfers <= 1` (already present in ticket parsing).
4. Return “raw enough” flight data to compute `variant_key` and to format message.
- Remove any “top-N” truncation (e.g., `filtered[:5]`). For monitoring we must consider *all* matching variants returned by the Travelpayouts endpoint and then dedupe them via `sent_variants`.

City resolution integration:
- The resolved `from_code`/`to_code` must match what Travelpayouts cheap-price endpoint accepts.

## Messaging Format Requirements
- Include enough information for a user to identify the offer:
  - departure datetime (or at least departure date + time if available)
  - price
  - duration
  - transfers (direct vs “1 transfer”)
  - airline name and flight number
- The notification should be clear that it’s one of the “new matching offers” discovered by monitoring.

## Testing Plan
Unit tests (fast, no real API calls):
1. Date window filtering:
   - tickets on boundary dates should match/in-match correctly.
2. Duration conversion:
   - `max_duration_hours` correctly converts to minutes and compares with ticket duration.
3. Transfers filtering:
   - `transfers <= 1` enforced.
4. Dedupe key:
   - same input yields same `variant_key`.
   - sending same variant twice results in only one “send” action.
5. Replace behavior:
   - second `/track` updates the watch row and resets status.

Integration tests (mock `requests.get`):
1. City resolver:
   - when multiple candidates are returned, bot asks user to pick.
2. Monitoring loop:
   - when API returns matching flights, first tick sends and second tick does not send duplicates.
3. Auto-stop:
   - once date_end passes, watch becomes expired and is not processed.

## Migration / Compatibility Notes
- Keep existing `/check` behavior if desired:
  - either adapt `/check` to run the new generalized search with default example parameters,
  - or keep it unchanged as “legacy daily style one-off”.
- The daily job (`run_daily`) should be removed or disabled when monitoring becomes available, to avoid spamming.

## Implementation Dependencies / Open Questions
1. City-name → Travelpayouts location/code resolution:
   - Needs to be validated during implementation against Travelpayouts/Kiwi endpoints and the expected auth parameters.
   - If city-name resolution cannot reliably map to acceptable codes, we’ll implement a fallback flow:
     - attempt resolution,
     - if empty/ambiguous: ask user to provide codes manually (temporary fallback).

## Appendix: Example `/track` flow (end-to-end)
User: `/track`
Bot: Откуда (город)? -> `Москва`
Bot: Куда (город)? -> `Барселона`
Bot: Даты старта (YYYY-MM-DD)? -> `2026-04-10`
Bot: Даты конца (YYYY-MM-DD)? -> `2026-04-20`
Bot: Макс. цена? -> `25000`
Bot: Макс. время в пути (часы)? -> `15`
Bot: Резюме: Москва → Барселона, 2026-04-10..2026-04-20, цена <= 25000, длительность <= 15ч, пересадки <= 1. Начинаю мониторинг.

