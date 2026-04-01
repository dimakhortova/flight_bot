# Flight Bot Track Monitoring Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add per-user continuous flight monitoring configured via `/track` dialog, with SQLite persistence and “notify once” deduplication.

**Architecture:** Add a persistent storage layer (SQLite) for per-user active watch + sent-variants history, extend flight search to accept per-watch parameters, implement a `/track` conversation and a background monitoring loop (max delay ~5 hours). Notifications are sent only for newly discovered matching variants.

**Tech Stack:** Python 3, `python-telegram-bot` v21 (`Application`, `job_queue`), `requests`, `sqlite3` (stdlib), `python-dotenv`, `pytz`.

---

## File Structure (new/modified units)

**Modify**
- `main.py` — add `/track` conversation, `/stop` handler, start monitoring loop, keep `/start` and (optionally) `/check`.
- `flight_api.py` — generalize flight fetching/filtering by exact date range, max price, max duration (hours), transfers <= 1; remove top-N truncation for monitoring; expose helper for building a dedupe key fields.

**Create**
- `storage.py` — SQLite schema init + repositories:
  - `WatchRepository` (get/set active watch by user)
  - `SentVariantsRepository` (check/insert sent variant keys with `UNIQUE(user_id, variant_key)`)
- `models.py` — lightweight dataclasses/TypedDicts for watch settings and flight ticket records (keeps types centralized).
- `monitoring.py` — monitoring loop logic: select due watches, fetch flights, compute variant keys, send notifications, update `last_checked_at`, expire after `date_end`.
- `city_resolver.py` — city-name → candidate codes resolver + dialog helper utilities (API-backed if available, with fallback prompts).
- `tests/test_dedupe.py` — unit tests for variant key generation + dedupe rules.
- `tests/test_storage.py` — unit tests for SQLite repositories (in-memory DB).
- `tests/test_flight_filtering.py` — unit tests for date range + duration + transfers + price filtering.

Notes:
- This repo currently has no tests folder; we will add `tests/` and adopt `pytest` if not present. If adding a new dependency is undesirable, we can use stdlib `unittest`, but `pytest` is recommended for ergonomics.
- This workspace is currently **not** a git repo. All “Commit” steps are **optional** unless you initialize git (`git init`). If you want commits, add a preliminary step to initialize git and create a `.gitignore` that excludes `venv/`, `.env`, and the SQLite DB.

---

### Task 1: Add test harness and decide test framework

**Files:**
- Create: `tests/`
- Modify: `requirements.txt` (only if adding pytest)

- [ ] **Step 1: Check whether tests already exist**
  - Inspect repository for any existing testing setup.
- [ ] **Step 2: Choose framework**
  - Prefer `pytest` unless user constraints forbid adding dependencies.
- [ ] **Step 3: If using pytest, add dependency**
  - Add `pytest` to `requirements.txt`.
- [ ] **Step 4: Create a trivial passing test**
  - File: `tests/test_smoke.py`
  - Test: `assert True`
- [ ] **Step 5: Run the test**
  - Run: `pytest -q`
  - Expected: PASS
- [ ] **Step 6: Commit**
  - (Optional) Commit message: `test: add smoke test scaffold`

---

### Task 2: Define models and dedupe-key logic (unit-tested)

**Files:**
- Create: `models.py`
- Modify: `flight_api.py` (or create a new helper module if cleaner)
- Test: `tests/test_dedupe.py`

- [ ] **Step 1: Write failing tests for variant key normalization**
  - Ensure trimming/case normalization for `airline`, `flight_number`.
  - Ensure key includes: `from_code|to_code|departure_date|price|airline|flight_number`.
  - Ensure fallback behavior: when airline/flight_number missing, include transfers+duration in key.
- [ ] **Step 2: Run tests, confirm failing**
  - Run: `pytest tests/test_dedupe.py -q`
  - Expected: FAIL (function missing).
- [ ] **Step 3: Implement `build_variant_key(flight, from_code, to_code)`**
  - Deterministic string key as per spec.
  - Normalize strings; include fallback augment.
- [ ] **Step 4: Run tests, confirm passing**
  - Run: `pytest tests/test_dedupe.py -q`
  - Expected: PASS
- [ ] **Step 5: Commit**
  - (Optional) Commit message: `feat: add variant-key dedupe helper`

---

### Task 3: Implement SQLite storage layer (unit-tested)

**Files:**
- Create: `storage.py`
- Test: `tests/test_storage.py`

- [ ] **Step 1: Write failing tests for repositories**
  - `WatchRepository.upsert_watch(...)` replaces previous watch for a user.
  - `WatchRepository.get_active_watch(user_id)` returns active watch.
  - `SentVariantsRepository.has(user_id, variant_key)` and `.insert(user_id, variant_key)` enforce dedupe.
  - Ensure DB constraint: duplicate insert for same `(user_id, variant_key)` is ignored or raises controlled error.
- [ ] **Step 2: Run tests, confirm failing**
  - Run: `pytest tests/test_storage.py -q`
  - Expected: FAIL.
- [ ] **Step 3: Implement schema init**
  - Tables: `watches`, `sent_variants`.
  - Constraint: `UNIQUE(user_id, variant_key)` (or `PRIMARY KEY (user_id, variant_key)`).
  - Store times as ISO strings or epoch; keep consistent.
- [ ] **Step 4: Implement repository methods**
  - `init_db(db_path)`
  - `get_due_watches(now, max_delay_hours=5)` (or leave to monitoring module; choose one place).
  - `mark_stopped(user_id)`, `mark_expired(user_id)`, `update_last_checked(user_id, ts)`
- [ ] **Step 5: Run tests, confirm passing**
  - Run: `pytest tests/test_storage.py -q`
  - Expected: PASS
- [ ] **Step 6: Commit**
  - (Optional) Commit message: `feat: add sqlite storage for watches and sent variants`

---

### Task 4: Generalize flight fetching/filtering to match spec (unit-tested)

**Files:**
- Modify: `flight_api.py`
- Test: `tests/test_flight_filtering.py`

- [ ] **Step 1: Write failing tests for filtering**
  - Given a list of ticket dicts, filter by:
    - departure_date in `[date_start, date_end]` inclusive
    - `price <= max_price`
    - `duration_minutes <= max_duration_hours * 60`
    - `transfers <= 1`
  - Ensure past dates are excluded when window starts in past: `[max(date_start, today), date_end]`.
- [ ] **Step 2: Run tests, confirm failing**
  - Run: `pytest tests/test_flight_filtering.py -q`
  - Expected: FAIL.
- [ ] **Step 3: Refactor `flight_api.get_cheap_flights`**
  - New signature suggestion:
    - `get_matching_flights(origin_code, destination_code, date_start, date_end, max_price, max_duration_hours, max_transfers=1) -> list[dict]`
  - Ensure we do NOT truncate to top 5 (`filtered[:5]`) for monitoring use.
  - Keep formatting function `format_flight_message` compatible or extend it.
- [ ] **Step 4: Run tests, confirm passing**
  - Run: `pytest tests/test_flight_filtering.py -q`
  - Expected: PASS
- [ ] **Step 5: Commit**
  - (Optional) Commit message: `feat: generalize flight search for monitoring filters`

---

### Task 5: City resolver module and dialog selection helpers

**Files:**
- Create: `city_resolver.py`
- Test: `tests/test_city_resolver.py` (optional if we can mock the API cleanly)

- [ ] **Step 1: Implement resolver interface**
  - `resolve_city(query: str) -> list[CityCandidate]` where candidate contains display name + code.
- [ ] **Step 1a: Make resolver buildable with an explicit backend**
  - Preferred backend: Travelpayouts/Aviasales “places/locations autocomplete” endpoint (validate in implementation against current Travelpayouts docs).
  - Implementation must define:
    - request URL + auth param
    - required query params (e.g., `term`/`query`, language)
    - response parsing to candidates (name + code)
  - Candidate code semantics (must be locked in during implementation verification):
    - `candidate.code` must be acceptable by the existing cheap-prices API call as `origin`/`destination`.
    - Prefer **city IATA codes** when available (e.g., `MOW`), otherwise accept **airport IATA codes** (e.g., `SVO`) and store as-is.
  - If Travelpayouts does not provide a usable city→code API for this token, implement a reliable fallback so `/track` is never blocked:
    - Fallback A (recommended): accept IATA codes when resolution fails (user enters `MOW`, `BCN`, etc.).
    - Fallback B: maintain a small built-in mapping for common cities (e.g., Москва→MOW) and expand over time.
- [ ] **Step 2: Implement multi-candidate selection formatting**
  - Format 2–5 candidates with numeric selection.
- [ ] **Step 3: Define zero-candidate behavior**
  - Prompt user to re-enter.
  - Provide fallback path to enter IATA codes manually.
- [ ] **Step 4: (If possible) Add tests for formatting/branching**
- [ ] **Step 5: Commit**
  - (Optional) Commit message: `feat: add city resolver and selection helpers`

---

### Task 6: Implement `/track` conversation flow

**Files:**
- Modify: `main.py`
- Use: `city_resolver.py`, `storage.py`, `models.py`
- Test: `tests/test_track_flow.py` (optional; conversation tests can be heavier—prefer unit tests on helpers first)

- [ ] **Step 1: Define conversation states and per-user temp context**
  - States: FROM_CITY → TO_CITY → (FROM_PICK?) → (TO_PICK?) → DATE_START → DATE_END → MAX_PRICE → MAX_DURATION → CONFIRM
- [ ] **Step 2: Implement handlers for each state**
  - Validate date format, date_start <= date_end, numeric price and duration.
- [ ] **Step 3: On confirm**
  - Upsert watch in SQLite:
    - set `status=active`
    - set `last_checked_at = now - 5 hours` (so monitoring can run immediately)
    - store resolved `from_code`/`to_code`
- [ ] **Step 4: Add `/stop`**
  - Update watch status `stopped` for user.
  - Do NOT delete sent_variants.
- [ ] **Step 5: Run bot locally and manual test dialog**
  - Run: `python main.py`
  - Expected: `/track` walks through dialog, saves settings, `/stop` stops.
- [ ] **Step 6: Commit**
  - (Optional) Commit message: `feat: add /track dialog and /stop command`

---

### Task 7: Implement monitoring loop and notification sending

**Files:**
- Create: `monitoring.py`
- Modify: `main.py`
- Use: `flight_api.py`, `storage.py`, `models.py`

- [ ] **Step 1: Write unit tests for “due selection” logic** (if implemented outside storage)
  - A watch is due when `now >= last_checked_at + 5 hours` and `status=active` and `today <= date_end`.
- [ ] **Step 2: Implement monitoring function**
  - For each due watch:
    - expire if `today > date_end` (Moscow timezone)
    - fetch matching flights via `flight_api`
    - for each flight, build `variant_key`
    - if not sent: send Telegram message; insert `(user_id, variant_key)` into `sent_variants`
    - update `last_checked_at`
- [ ] **Step 3: Wire into `python-telegram-bot` job queue**
  - Add repeating job with a small tick (e.g., every **15–30 minutes**) that processes due watches.
  - Rationale: to keep worst-case delay bounded (tick interval + scheduling jitter) while still enforcing per-watch `>= 5h` spacing via `last_checked_at`.
  - Clarify guarantee:
    - The “max delay ~5 hours” requirement is implemented as **best-effort** with a practical bound of `5 hours + tick + jitter`.
    - If a strict `<= 5 hours` bound is required, switch to storing `next_due_at` and scheduling eligibility as `now >= next_due_at` where `next_due_at = last_checked_at + 5 hours`, and keep tick small enough that `tick + jitter` is negligible (or use per-watch job scheduling). Decide this at implementation time based on operational needs.
- [ ] **Step 4: Manual test**
  - Set a short max delay for local testing (temporary override) to see it send messages quickly.
- [ ] **Step 5: Commit**
  - (Optional) Commit message: `feat: add continuous monitoring loop with deduped notifications`

---

### Task 8: Update README and remove/disable daily broadcast

**Files:**
- Modify: `README.md`
- Modify: `main.py`

- [ ] **Step 1: Update README with new commands**
  - Document `/track` and `/stop`.
  - Document that monitoring checks up to every ~5 hours.
- [ ] **Step 2: Remove or disable the old `run_daily` job**
  - Avoid duplicate/spam behavior.
- [ ] **Step 3: Manual smoke test**
  - Start bot, ensure no daily job runs.
- [ ] **Step 4: Commit**
  - (Optional) Commit message: `docs: document tracking mode and disable daily broadcast`

---

## Verification Checklist (before declaring done)
- [ ] `pytest -q` passes (or `python -m unittest` if using unittest).
- [ ] Manual: `/track` creates active watch; `/stop` stops it; re-running `/track` replaces previous settings.
- [ ] Manual: monitoring sends only new variants; restarting bot does not resend old variants.
- [ ] Manual: watch auto-expires when `today > date_end` (Europe/Moscow).

