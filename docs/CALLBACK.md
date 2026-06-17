# Callback scheduling and auto-dial

This document describes how **scheduled callbacks** work in the LTFS survey stack: from the customer asking to be called later on a live call, through database storage, to **automatic or manual outbound dialing** when the scheduled time arrives.

All times use **Asia/Kolkata (IST)**.

---

## Overview

| Stage | What happens |
|-------|----------------|
| **1. Capture** | During a live call, the voice agent detects a callback request and stores `callback_date`, `callback_time`, and disposition `Call Back`. |
| **2. Persist** | On call end, `agent/db_storage.py` writes a `customer_feedback` row with `callback_status = scheduled`. |
| **3. Wait** | Background scheduler polls every 60s (configurable) for due callbacks. |
| **4. Dial** | When `callback_date + callback_time ≤ now`, the system places an outbound call (same path as manual/auto-dialer). |
| **5. Complete** | Callback row moves to `completed` or `missed` based on call outcome. |

---

## End-to-end flow

```mermaid
sequenceDiagram
    participant C as Customer
    participant AG as SurveyAssistant
    participant P as callback_schedule.py
    participant DB as customer_feedback
    participant SCH as callback_scheduler
    participant API as outbound_calls
    participant LK as LiveKit
    participant SF as SmartFlo

    C->>AG: "das minute baad call kijiye"
    AG->>P: store_callback_from_phrase(phrase)
    P-->>AG: date + time (IST)
    AG->>C: Confirms time in Hindi
    AG->>AG: end_call()
    AG->>DB: Persist feedback (Call Back, scheduled)

    Note over SCH: Every CALLBACK_SCHEDULER_INTERVAL_SECONDS
    SCH->>DB: Claim due rows (FOR UPDATE SKIP LOCKED)
    SCH->>DB: status → dialing
    SCH->>API: initiate_outbound_call(...)
    API->>LK: create room + dispatch agent
    API->>SF: click-to-call
    SF->>C: Rings customer
    SCH->>DB: status → completed / missed
```

---

## Phase 1 — Capturing a callback on a live call

**Files:** `agent/survey_agent.py`, `agent/callback_schedule.py`

When the customer asks to be called later, the agent follows the **CALLBACK RULE** in the system prompt:

1. **Do not** ask for separate date/time if they already gave a hint (e.g. “adhe ghante baad”, “kal 3 baje”, “10 minute baad”).
2. Call **`store_callback_from_phrase(phrase)`** with their exact words — the **server** computes the schedule.
3. Confirm once in natural Hindi (no `dd-mm-yyyy` spoken aloud).
4. Call **`end_call()`** — the survey does not continue.

### Agent tools

| Tool | When to use |
|------|-------------|
| `store_callback_from_phrase(phrase)` | **Preferred.** Server parses Hindi/Hinglish relative times. |
| `store_callback_schedule(date, time)` | Fallback when the model already has `dd-mm-yyyy` and `HH:MM` (24h IST). |
| `store_callback_requested(True)` | Vague request only (e.g. “baad mein call karna”) after 2 failed clarifications → schedules **~2 hours later**. |

All three set:

- `disposition` = `Call Back`
- `sub_disposition` / `sub_sub_disposition` = `Scheduled Call Back`
- `callback_date`, `callback_time`
- `callback_status` = `scheduled` (in session, then DB)

### Server-side phrase parser

**File:** `agent/callback_schedule.py`

Examples handled deterministically (reference = current IST at parse time):

| Customer phrase | Inferred schedule |
|-----------------|-------------------|
| adhe / aadhe ghante baad | +30 minutes |
| ek ghante baad | +1 hour |
| thodi der baad | +15 minutes |
| 10 minute baad / 30 min baad | +N minutes |
| kal subah / dopahar / shaam | Tomorrow ~10:00 / 14:00 / 18:00 |
| kal 3 baje | Tomorrow 15:00 (baje → PM unless “subah”) |
| kal isi time pe | Tomorrow at current call time |
| baad mein (no time) | Fallback: +2 hours via `store_callback_requested` |

The LLM may also compute time itself and call `store_callback_schedule` directly when parsing fails or STT uses mixed script (e.g. Devanagari “दस minute”).

---

## Phase 2 — Persisting to the database

**Files:** `agent/db_storage.py`, `db/models/customer_feedback.py`

When the call ends, `_persist_feedback_to_db_sync` upserts `customer_feedback`:

| Column | Description |
|--------|-------------|
| `disposition` | `Call Back` |
| `sub_disposition` | `Scheduled Call Back` |
| `callback_date` | Date (IST calendar) |
| `callback_time` | Time (24h, no tz — interpreted as IST) |
| `callback_status` | `scheduled` when a valid schedule exists |
| `callback_dialed_at` | Set when an outbound callback dial starts |
| `agreement_no` | Links to customer for later dialing |

Schema patches for legacy DBs run on API startup via `db/init_db.py` → `apply_customer_feedback_schema_patches()`.

---

## Phase 3 — Automatic callback triggering (scheduler)

**Files:** `api/callback_scheduler.py`, `api/main.py` (lifespan)

On API startup, `periodic_callback_scheduler` runs as a background asyncio task (same process as FastAPI).

### Scheduler loop

1. Sleep `CALLBACK_SCHEDULER_INTERVAL_SECONDS` (default **60**).
2. Try Postgres **advisory lock** (one worker runs the tick when multiple processes exist).
3. Query rows where:
   - `disposition = Call Back`
   - `callback_status = scheduled`
   - `callback_date` and `callback_time` are set
4. Filter to **due** rows: `callback_date + callback_time ≤ now` (IST).
5. Claim up to `CALLBACK_SCHEDULER_MAX_CONCURRENT` rows with **`SELECT … FOR UPDATE SKIP LOCKED`**, set `callback_status = dialing`.
6. For each claimed row, run the **outbound call pipeline** (below).
7. Update status:
   - Call connected (`completed` / `incomplete` on `call_metadata`) → `callback_status = completed`
   - Failed / no answer → `callback_status = missed`

### Environment variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `ENABLE_CALLBACK_SCHEDULER` | `true` | Set `false` to disable auto-dial |
| `CALLBACK_SCHEDULER_INTERVAL_SECONDS` | `60` | Poll interval (min 15) |
| `CALLBACK_SCHEDULER_MAX_CONCURRENT` | `2` | Max simultaneous callback dials (1–5) |
| `UVICORN_WORKERS` | `1` | Prefer **1** worker so one scheduler runs in-process |

Check scheduler health:

```http
GET /api/callbacks/scheduler/status
```

---

## Phase 4 — Outbound call triggering (technical steps)

**File:** `api/outbound_calls.py` → `initiate_outbound_call()`

Used by:

- **Callback scheduler** (`dial_callback_feedback` / `_dial_claimed_callback`)
- **Auto-dialer** (`api/auto_dialer.py`)
- **Manual dial** (`api/customer_api.py` → `/calls/context` + `/calls/trigger`)

Callback and manual flows share the same core steps:

```text
1. Normalize phone → room_name = "call-{10-digit}"
2. Upsert call_metadata (status = pending)
3. Delete existing LiveKit room (if any)
4. Create LiveKit room with metadata (agreement_no, customer_name, phone)
5. Dispatch agent job: LTFS_SurveyAgent-Soma
6. Wait ~5s for agent worker to connect
7. Set call_metadata status = calling
8. SmartFlo initiate_call (PSTN outbound)
9. (Scheduler only) Poll until terminal status: completed | incomplete | missedcall
```

Then the normal call path runs:

```text
SmartFlo WebSocket → smart-flo/smartflow_bridge.py → LiveKit room
Agent worker → greeting → survey (or another callback request)
Session end → transcript + feedback persisted
```

**Important:** Room names are keyed by **phone number**. Do not run auto-dialer and callback scheduler on the **same number** at the same time.

---

## Phase 5 — Manual trigger (UI and API)

### Dashboard UI

1. Open **http://localhost:8000**
2. Go to the **Callbacks** tab
3. Filter: `scheduled`, `due`, `completed`, `missed`, `cancelled`, or `All`
4. Actions on **scheduled** rows:
   - **Dial Now** — triggers immediate outbound call (does not wait for schedule time)
   - **Cancel** — sets `callback_status = cancelled`

The UI refreshes every 30 seconds and shows **Due** badge when `scheduled_at ≤ now`.

### REST API

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/callbacks` | List callbacks. Query: `status`, `due_only`, `limit` |
| `GET` | `/api/callbacks/due` | Due scheduled callbacks only |
| `GET` | `/api/callbacks/scheduler/status` | Scheduler state |
| `POST` | `/api/callbacks/{feedback_id}/dial` | Dial now |
| `POST` | `/api/callbacks/{feedback_id}/cancel` | Cancel scheduled callback |

Example — list due callbacks:

```bash
curl "http://localhost:8000/api/callbacks/due"
```

Example — dial immediately:

```bash
curl -X POST "http://localhost:8000/api/callbacks/42/dial"
```

---

## Callback status state machine

```text
                    ┌─────────────┐
                    │  scheduled  │◄─── saved on live call / backfill
                    └──────┬──────┘
                           │ due time reached OR "Dial Now"
                           ▼
                    ┌─────────────┐
                    │   dialing   │
                    └──────┬──────┘
           ┌───────────────┼───────────────┐
           ▼               ▼               ▼
    ┌─────────────┐ ┌─────────────┐ ┌─────────────┐
    │  completed  │ │   missed    │ │  cancelled  │
    └─────────────┘ └─────────────┘ └─────────────┘
         (manual            (failed dial;      (user Cancel
          redial OK)        scheduler skips)   in UI)
```

| Status | Meaning |
|--------|---------|
| `scheduled` | Waiting for `callback_date` + `callback_time` |
| `dialing` | Outbound call in progress |
| `completed` | Callback call connected (`completed` or `incomplete` survey) |
| `missed` | SmartFlo/LiveKit dial failed or no answer |
| `cancelled` | Ops cancelled in UI |

---

## Backfill (historical transcripts)

**File:** `scripts/backfill_feedback_with_llm.py`

For calls without feedback disposition, the LLM backfill can classify `Call Back`. Callback times are inferred from the transcript using the same parser (`extract_callback_phrase_from_transcript` + `infer_callback_schedule`), with fallback to +2 hours from the call timestamp.

Enable periodic backfill:

```env
ENABLE_LLM_FEEDBACK_BACKFILL=true
LLM_FEEDBACK_BACKFILL_INTERVAL_SECONDS=300
```

---

## Worked example

**Customer (12:54 IST):** “आप मुझे दस minute बाद call कर सकते ho?”

1. Agent calls `store_callback_from_phrase` or `store_callback_schedule` → ~**13:04 IST**
2. Agent confirms in Hindi and `end_call()`
3. DB row: `Call Back`, `callback_status=scheduled`, `callback_date=2026-05-28`, `callback_time=13:04:00`
4. At **13:04**, scheduler claims the row → `dialing`
5. `initiate_outbound_call` creates room `call-{phone}`, dispatches agent, SmartFlo rings customer
6. On answer, survey runs again; on hangup → `callback_status=completed` (or `missed` if no answer)

---

## Operations checklist

- [ ] API running (`./start.sh` or `python api/main.py`) — scheduler starts with lifespan
- [ ] Agent worker running (`python agent/web_rtc_server.py dev`)
- [ ] `ENABLE_CALLBACK_SCHEDULER=true` in `.env`
- [ ] SmartFlo credentials configured for outbound
- [ ] PostgreSQL reachable; `customer_feedback` has callback columns
- [ ] Monitor **Callbacks** tab or `GET /api/callbacks/due`

---

## Troubleshooting

| Symptom | Likely cause |
|---------|----------------|
| Callback saved but never dialed | Scheduler disabled; time not yet due; row not `scheduled` |
| Stuck in `dialing` | Process crash mid-dial — manually set back to `scheduled` or use **Dial Now** after fix |
| Duplicate dials | Same phone dialed by auto-dialer and callback at once — avoid overlapping |
| Wrong callback time | Phrase not parsed — check agent used `store_callback_from_phrase`; STT may need roman digits |
| `Customer not found for callback` | `agreement_no` or phone mismatch in `customer_data` |
| No row in Callbacks tab | Feedback not persisted; disposition not `Call Back`; export filter |

---

## Related files

| Path | Role |
|------|------|
| `agent/survey_agent.py` | Callback prompt + tools |
| `agent/callback_schedule.py` | Hindi/Hinglish time parser |
| `agent/db_storage.py` | Session → DB persist |
| `api/callback_scheduler.py` | Periodic due-callback dialer |
| `api/callback_api.py` | REST + UI backend |
| `api/outbound_calls.py` | LiveKit + SmartFlo outbound |
| `frontend/src/components/CallbackQueue.jsx` | Callbacks dashboard tab |
| `db/models/customer_feedback.py` | ORM columns |
| `db/init_db.py` | Schema patches |
