# Database Schema — LTFS Survey Platform

PostgreSQL database used by the LiveKit voice survey stack. All tables are defined as SQLAlchemy ORM models under `db/models/` and created via `python -m db.init_db` or API startup (`Base.metadata.create_all`).

**Connection:** `DATABASE_URL` environment variable (see `.env`).

**Timezone convention:** Application timestamps use **Asia/Kolkata (IST)** where explicitly set (`customer_feedback.created_at`, `telephonic_report.created_at`, callback fields). Postgres `TIMESTAMPTZ` columns store UTC internally.

---

## Entity relationship overview

```mermaid
erDiagram
    customer_data ||--o{ call_metadata : "agreement_no"
    customer_data ||--o{ conversation : "agreement_no"
    customer_data ||--o{ customer_feedback : "agreement_no"
    call_metadata ||--o{ conversation : "call_id"
    call_metadata ||--o{ customer_feedback : "call_id"
    telephonic_report }o--|| call_metadata : "call_id (SmartFlo, logical)"
```

**Note:** `telephonic_report.call_id` stores the **SmartFlo call SID** (not always the LiveKit room name `call-{phone}`). It is not a formal FK to `call_metadata`.

---

## Tables

| Table | ORM model | Primary key | Purpose |
|-------|-----------|-------------|---------|
| `customer_data` | `Customer` | `agreement_no` | Customer master from Excel upload |
| `call_metadata` | `CallMetadata` | `call_id` | Per-call lifecycle and status |
| `conversation` | `Conversation` | `id` | Transcript turns (one row per utterance) |
| `customer_feedback` | `CustomerFeedback` | `id` | Structured survey results + disposition |
| `telephonic_report` | `TelephonicReport` | `id` | Tata Tele SmartFlo CDR / telephony report |

---

## 1. `customer_data`

Customer master list uploaded from Excel.

| Column | Type | Nullable | Default | Description |
|--------|------|----------|---------|-------------|
| `agreement_no` | VARCHAR(64) | NO | — | **PK.** Loan agreement number |
| `id` | BIGINT | YES | sequence | Auto-increment display id |
| `upload_id` | VARCHAR(64) | YES | — | Batch id from same Excel upload |
| `branch` | VARCHAR(100) | YES | — | Branch |
| `zone` | VARCHAR(100) | YES | — | Zone |
| `product` | VARCHAR(100) | YES | — | Product |
| `bkt_grp_may` | VARCHAR(50) | YES | — | Bucket group (May) |
| `bkt_grp_june` | VARCHAR(50) | YES | — | Bucket group (June) |
| `ncm_name` | VARCHAR(100) | YES | — | NCM name |
| `agency_code` | VARCHAR(50) | YES | — | Agency code |
| `agency_name` | VARCHAR(150) | YES | — | Agency name |
| `roll` | VARCHAR(50) | YES | — | Roll |
| `am_name` | VARCHAR(100) | YES | — | AM name |
| `rcm_name` | VARCHAR(100) | YES | — | RCM name |
| `zcm_name` | VARCHAR(100) | YES | — | ZCM name |
| `customer_name` | VARCHAR(150) | NO | — | Customer name |
| `contact_number` | VARCHAR(20) | NO | — | Phone number |
| `emi` | TEXT | YES | — | EMI amount from upload |
| `state` | VARCHAR(50) | YES | — | State |
| `area` | VARCHAR(100) | YES | — | Area |
| `dealer_name` | VARCHAR(150) | YES | — | Dealer name |
| `asset` | VARCHAR(100) | YES | — | Asset |
| `registration_no` | VARCHAR(50) | YES | — | Registration number |
| `repo_status` | VARCHAR(30) | YES | — | Repo status |
| `repo_intimation_date` | DATE | YES | — | Repo intimation date |
| `settlement_done` | BOOLEAN | YES | — | Settlement flag |
| `receipt_date` | DATE | YES | — | Receipt date |
| `deposition_date` | DATE | YES | — | Deposition date |
| `payment_amount` | TEXT | YES | — | Payment amount from upload |
| `uploaded_at` | TIMESTAMPTZ | NO | now() | Upload timestamp |
| `updated_at` | TIMESTAMPTZ | NO | now() | Last update |

**Indexes:** `contact_number`, `customer_name`, `uploaded_at`, `upload_id`

**Relationships:** → `call_metadata`, `conversation`, `customer_feedback`

---

## 2. `call_metadata`

Tracks outbound call lifecycle. Primary key is the LiveKit room name: `call-{10_digit_phone}`.

| Column | Type | Nullable | Default | Description |
|--------|------|----------|---------|-------------|
| `call_id` | VARCHAR(64) | NO | — | **PK.** e.g. `call-9876543210` |
| `agreement_no` | VARCHAR(64) | YES | — | **FK → customer_data.agreement_no** (ON DELETE SET NULL) |
| `phone_number` | VARCHAR(20) | YES | — | Customer phone (runtime lookup) |
| `call_status` | VARCHAR(30) | YES | `pending` | See status values below |
| `last_call_at` | TIMESTAMPTZ | YES | — | Last dial attempt |
| `scheduled_time` | TIMESTAMPTZ | YES | — | Scheduled dial time |
| `manually_enabled` | BOOLEAN | YES | false | Manual call flag |
| `call_count` | INTEGER | YES | 0 | Number of dial attempts |
| `call_duration` | INTEGER | YES | — | Duration in seconds |
| `created_at` | TIMESTAMPTZ | NO | now() | Row created |
| `updated_at` | TIMESTAMPTZ | NO | now() | Row updated |

### `call_status` values

| Status | Meaning |
|--------|---------|
| `pending` | Room/agent prepared; SmartFlo not yet triggered |
| `calling` | SmartFlo outbound call initiated (ringing) |
| `active` | Customer answered; conversation in progress |
| `completed` | Connected call; survey finished successfully |
| `incomplete` | Connected but survey not fully completed |
| `missedcall` | Call attempted; customer never connected |

**Indexes:** `phone_number`, `call_status`, `agreement_no`, `created_at`

**Relationships:** → `customer_data`; ← `conversation`, `customer_feedback`

---

## 3. `conversation`

One row per transcript turn (user or agent utterance).

| Column | Type | Nullable | Default | Description |
|--------|------|----------|---------|-------------|
| `id` | BIGINT | NO | autoincrement | **PK.** |
| `call_id` | VARCHAR(64) | YES | — | **FK → call_metadata.call_id** (ON DELETE SET NULL) |
| `agreement_no` | VARCHAR(64) | YES | — | **FK → customer_data.agreement_no** (ON DELETE SET NULL) |
| `customer_phone` | VARCHAR(20) | YES | — | Denormalised phone |
| `customer_transcript` | TEXT | YES | — | User speech text |
| `agent_transcript` | TEXT | YES | — | Agent speech text |
| `speaker_id` | VARCHAR(20) | YES | — | Speaker identifier |
| `language` | VARCHAR(20) | YES | — | Language code (e.g. `hi`) |
| `created_at` | TIMESTAMPTZ | NO | now() | Turn timestamp |

**Indexes:** `call_id`, `agreement_no`, `customer_phone`, `created_at`

---

## 4. `customer_feedback`

Structured survey outcome — one row per call result (upserted by agreement_no or call_id).

| Column | Type | Nullable | Default | Description |
|--------|------|----------|---------|-------------|
| `id` | BIGINT | NO | autoincrement | **PK.** |
| `call_id` | VARCHAR(64) | YES | — | **FK → call_metadata.call_id** (ON DELETE SET NULL) |
| `agreement_no` | VARCHAR(64) | YES | — | **FK → customer_data.agreement_no** (ON DELETE SET NULL) |
| `customer_phone` | VARCHAR(32) | YES | — | Customer phone |
| `identity_confirmed` | BOOLEAN | YES | — | Identity confirmed (YES → true) |
| `loan_taken` | BOOLEAN | YES | — | Customer has loan |
| `last_month_payment` | BOOLEAN | YES | — | Paid last month |
| `payee` | VARCHAR(100) | YES | — | Who paid (self/relative/third_party) |
| `payee_name` | VARCHAR(100) | YES | — | Third-party payee name |
| `payee_contact` | TEXT | YES | — | Payee contact |
| `payment_date` | DATE | YES | — | Payment date |
| `payment_amount` | TEXT | YES | — | Payment amount |
| `payment_mode` | VARCHAR(50) | YES | — | UPI/cash/NACH/field_executive/etc. |
| `payment_reason` | VARCHAR(150) | YES | — | EMI/settlement/etc. |
| `field_executive_name` | VARCHAR(100) | YES | — | FE name |
| `field_executive_contact` | TEXT | YES | — | FE mobile (10 digits) |
| `fe_payment_channel` | VARCHAR(50) | YES | — | `online` / `cash` |
| `fe_online_payment_to` | VARCHAR(50) | YES | — | `lan_account` / `fe_account` |
| `fe_cash_receipt_provided` | VARCHAR(20) | YES | — | `yes` / `no` |
| `customer_name` | VARCHAR(150) | YES | — | Customer name |
| `disposition` | VARCHAR(100) | YES | — | Top-level disposition |
| `sub_disposition` | VARCHAR(100) | YES | — | Second level |
| `sub_sub_disposition` | VARCHAR(100) | YES | — | Third level |
| `remark` | TEXT | YES | — | Notes / LLM backfill rationale |
| `campaign_name` | VARCHAR(100) | YES | `PL` | Campaign identifier |
| `callback_date` | DATE | YES | — | Scheduled callback date (IST calendar) |
| `callback_time` | TIME | YES | — | Scheduled callback time (IST, 24h) |
| `callback_status` | VARCHAR(20) | YES | — | Callback dial state (see below) |
| `callback_dialed_at` | TIMESTAMPTZ | YES | — | When callback dial started |
| `started_at` | TIMESTAMPTZ | YES | — | Call start (IST) |
| `created_at` | TIMESTAMPTZ | NO | IST now | Row created |
| `call_timestamp` | TIMESTAMPTZ | YES | — | Call end / persist time (IST) |
| `conversation_json` | JSON | YES | — | Full transcript blob |
| `conversation_id` | VARCHAR(64) | YES | — | SmartFlo call SID reference |

### Disposition hierarchy (examples)

```
Connect > Complete Call > Full Survey Completed
Connect > Incomplete Call > Customer Refusal
Connect > Call Disconnected > During Conversation
Wrong Number > Not the Customer > Not the Customer
Call Back > Scheduled Call Back > Scheduled Call Back
```

### `callback_status` values

| Status | Meaning |
|--------|---------|
| `scheduled` | Waiting for callback_date + callback_time |
| `dialing` | Outbound callback in progress |
| `completed` | Callback connected and finished |
| `missed` | Callback dial failed or not answered |
| `cancelled` | Ops cancelled the callback |

**Indexes:** `call_id`, `agreement_no`, `customer_phone`, `created_at`, `disposition`, `callback_status`

---

## 5. `telephonic_report`

Tata Tele SmartFlo CDR data — populated from click-to-call, WebSocket bridge, webhook, and CDR API.

| Column | Type | Nullable | Default | Description |
|--------|------|----------|---------|-------------|
| `id` | BIGINT | NO | autoincrement | **PK.** |
| `direction` | VARCHAR(30) | YES | — | `inbound` / `outbound` |
| `call_status` | VARCHAR(50) | YES | — | SmartFlo call status |
| `call_id` | VARCHAR(64) | YES | — | SmartFlo call SID (**unique** when not null) |
| `report_time` | TIMESTAMPTZ | YES | — | Report / end time (IST) |
| `customer_number` | VARCHAR(32) | YES | — | Customer phone |
| `did` | VARCHAR(32) | YES | — | Caller ID / DID |
| `hangup_cause` | VARCHAR(100) | YES | — | Hangup reason |
| `call_start_time` | TIMESTAMPTZ | YES | — | Call start (IST) |
| `call_end_time` | TIMESTAMPTZ | YES | — | Call end (IST) |
| `conversation_duration` | INTEGER | YES | — | Billable / talk seconds (`billsec`) |
| `call_duration` | INTEGER | YES | — | Total call seconds |
| `recording` | TEXT | YES | — | Recording URL |
| `reason_key` | VARCHAR(100) | YES | — | SmartFlo reason key |
| `circle` | VARCHAR(100) | YES | — | Telecom circle |
| `operator` | VARCHAR(100) | YES | — | Telecom operator |
| `hold_duration` | INTEGER | YES | — | Hold time (seconds) |
| `hold_count` | INTEGER | YES | — | Number of holds |
| `created_at` | TIMESTAMPTZ | NO | IST now | Row created |

**Indexes:** `customer_number`, `created_at`, unique partial index on `call_id`

**Upsert key:** SmartFlo `call_id` (one row per call, merged across webhook/bridge/CDR sources)

---

## Foreign keys

| Child table | Column | Parent table | Parent column | On delete |
|-------------|--------|--------------|---------------|-----------|
| `call_metadata` | `agreement_no` | `customer_data` | `agreement_no` | SET NULL |
| `conversation` | `call_id` | `call_metadata` | `call_id` | SET NULL |
| `conversation` | `agreement_no` | `customer_data` | `agreement_no` | SET NULL |
| `customer_feedback` | `call_id` | `call_metadata` | `call_id` | SET NULL |
| `customer_feedback` | `agreement_no` | `customer_data` | `agreement_no` | SET NULL |

---

## Sequences

| Sequence | Used by |
|----------|---------|
| `customer_id_seq` | `customer_data.id` |

---

## Schema migrations (idempotent patches)

Run automatically on API startup and via `python -m db.init_db`.

### `apply_customer_data_schema_patches()`

- Adds columns if missing: `emi`, `payment_amount`

### `apply_customer_feedback_schema_patches()`

- Adds columns if missing: `sub_sub_disposition`, `remark`, FE columns, callback columns
- Widens column types: `customer_phone`, `payee_contact`, `payment_amount`, `field_executive_contact`, `remark`
- Creates index `idx_feedback_callback_status`
- Backfills `callback_status = 'scheduled'` for existing Call Back rows with date/time set

### `apply_telephonic_report_schema_patches()`

- Removes duplicate `telephonic_report` rows (keeps highest `id` per `call_id`)
- Creates unique partial index `uq_telephonic_report_call_id` on `call_id`

---

## Export mapping (dashboard download)

| UI label | `table` param | Date filter column |
|----------|---------------|-------------------|
| Customer Master | `customer` | `uploaded_at` |
| Call History | `call_metadata` | `created_at` |
| Chat Transcripts | `conversation` | `created_at` |
| Feedback Data | `customer_feedback` | `created_at` |
| Telephonic Report | `telephonic_report` | `created_at` |

Endpoint: `GET /api/customers/download?table=...&start=...&end=...`

---

## Key identifiers

| Identifier | Format | Used in |
|------------|--------|---------|
| LiveKit room / `call_metadata.call_id` | `call-{10_digit_phone}` | Agent, auto-dialer, manual calls |
| SmartFlo call SID | opaque string | `telephonic_report.call_id`, `customer_feedback.conversation_id` |
| Business key | `agreement_no` | Customer linking, feedback upsert |
| Callback schedule | `callback_date` + `callback_time` (IST) | Callback scheduler |

---

## ORM source files

| Table | File |
|-------|------|
| `customer_data` | `db/models/customer.py` |
| `call_metadata` | `db/models/call_metadata.py` |
| `conversation` | `db/models/conversation.py` |
| `customer_feedback` | `db/models/customer_feedback.py` |
| `telephonic_report` | `db/models/telephonic_report.py` |
| Init / patches | `db/init_db.py` |
| Export helpers | `db/export_utils.py` |
