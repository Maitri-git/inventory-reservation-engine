# Inventory Reservation Engine — Design Note

**Stack:** Python 3.12 · FastAPI · PostgreSQL · SQLAlchemy 2.0 · Pytest  
**Domain:** Real Estate Rental and Resale Agency  
**Status:** Design Draft (Pending Review)

---

## 1. Project Overview

A real estate agency manages both **unique single-unit properties** (quantity = 1, such as individual resale homes or apartments) and **multi-unit listings** (quantity = N, such as identical units in a residential building). When a client places a hold (e.g., submitting a booking deposit or offer), the system must reserve those units temporarily until the booking is confirmed, cancelled, or expires.

Without strict database concurrency controls, simultaneous requests for the same property can cause **overselling**. The **Inventory Reservation Engine** solves this by providing:
- **Atomic, lock-safe reservations** backed by PostgreSQL transactions and row-level locks.
- **Automatic hold expiration** via a background job that releases unclaimed inventory exactly once.
- **Full reservation lifecycle** (create, confirm, cancel, expire, soft-delete, restore) with idempotent retries.
- **Immutable append-only audit history** and **7-year data retention safeguards**.

---

## 2. Data Model

All primary keys use `UUID`, timestamps use `TIMESTAMPTZ` (UTC), and foreign keys use `ON DELETE RESTRICT` so database cascades never bypass retention rules.

```text
properties (1) ────────< (N) reservation_items (N) >──────── (1) reservations
     │                                                                │
     └──────────────────────> audit_logs <────────────────────────────┘
```

### 2.1 `properties`
Tracks sellable/rentable listings and their live inventory buckets.

| Column | Type | Constraints / Default | Description |
| :--- | :--- | :--- | :--- |
| `id` | `UUID` | `PK` | Unique property identifier. |
| `sku` | `VARCHAR(64)` | `UNIQUE, NOT NULL` | Agency listing code (e.g., `PROP-2026-041`). |
| `title` | `VARCHAR(255)` | `NOT NULL` | Listing title or unit group name. |
| `listing_type` | `VARCHAR(16)` | `NOT NULL, CHECK (listing_type IN ('RENTAL', 'RESALE'))` | Rental or resale listing. |
| `unit_price` | `NUMERIC(14, 2)` | `NOT NULL, CHECK (unit_price >= 0)` | Listing price or monthly rent. |
| `total_quantity` | `INTEGER` | `NOT NULL, CHECK (total_quantity >= 0)` | Total physical units in listing. |
| `available_quantity` | `INTEGER` | `NOT NULL, CHECK (available_quantity >= 0)` | Units open for new reservations. |
| `reserved_quantity` | `INTEGER` | `NOT NULL, CHECK (reserved_quantity >= 0)` | Units held by `PENDING` reservations. |
| `committed_quantity` | `INTEGER` | `NOT NULL, CHECK (committed_quantity >= 0)` | Units finalized by `CONFIRMED` reservations. |
| `is_active` | `BOOLEAN` | `NOT NULL, DEFAULT TRUE` | Operational flag to pause new bookings. |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL, DEFAULT NOW()` | Record creation time. |
| `updated_at` | `TIMESTAMPTZ` | `NOT NULL, DEFAULT NOW()` | Last update time. |
| `deleted_at` | `TIMESTAMPTZ` | `NULL` | Soft-deletion timestamp. |
| `deleted_by` | `VARCHAR(128)` | `NULL` | Actor who soft-deleted the record. |
| `retention_until` | `TIMESTAMPTZ` | `NOT NULL, DEFAULT NOW() + INTERVAL '7 years'` | Earliest physical deletion date. |

**Database Invariant (`CHECK`):**
```sql
CHECK (available_quantity + reserved_quantity + committed_quantity = total_quantity)
```
This guarantees at the storage layer that inventory can never go negative or drift out of balance.

### 2.2 `reservations`
Tracks customer holds and lifecycle state.

| Column | Type | Constraints / Default | Description |
| :--- | :--- | :--- | :--- |
| `id` | `UUID` | `PK` | Unique reservation identifier. |
| `customer_id` | `VARCHAR(128)` | `NOT NULL` | External customer or client ID. |
| `idempotency_key` | `VARCHAR(128)` | `UNIQUE, NULL` | Client-provided key for safe request retries. |
| `request_hash` | `VARCHAR(64)` | `NULL` | SHA-256 of request payload to detect conflicting key reuse. |
| `status` | `VARCHAR(16)` | `NOT NULL, CHECK (status IN ('PENDING', 'CONFIRMED', 'CANCELLED', 'EXPIRED'))` | Current lifecycle status. |
| `expires_at` | `TIMESTAMPTZ` | `NOT NULL` | Hold expiration deadline. |
| `confirmed_at` | `TIMESTAMPTZ` | `NULL` | Timestamp of confirmation. |
| `cancelled_at` | `TIMESTAMPTZ` | `NULL` | Timestamp of cancellation. |
| `expired_at` | `TIMESTAMPTZ` | `NULL` | Timestamp of automatic expiration. |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL, DEFAULT NOW()` | Record creation time. |
| `updated_at` | `TIMESTAMPTZ` | `NOT NULL, DEFAULT NOW()` | Last update time. |
| `deleted_at` | `TIMESTAMPTZ` | `NULL` | Soft-deletion timestamp. |
| `deleted_by` | `VARCHAR(128)` | `NULL` | Actor who soft-deleted the record. |
| `retention_until` | `TIMESTAMPTZ` | `NOT NULL, DEFAULT NOW() + INTERVAL '7 years'` | Earliest physical deletion date. |

**Indexes:**
- Partial index for expiration polling: `(expires_at) WHERE status = 'PENDING' AND deleted_at IS NULL`
- Partial index for active customer queries: `(customer_id) WHERE deleted_at IS NULL`

### 2.3 `reservation_items`
Links a reservation to one or more properties (e.g., a condo unit plus a parking bay reserved atomically).

| Column | Type | Constraints / Default | Description |
| :--- | :--- | :--- | :--- |
| `id` | `UUID` | `PK` | Line item identifier. |
| `reservation_id` | `UUID` | `FK -> reservations.id ON DELETE RESTRICT, NOT NULL` | Parent reservation. |
| `property_id` | `UUID` | `FK -> properties.id ON DELETE RESTRICT, NOT NULL` | Reserved property. |
| `quantity` | `INTEGER` | `NOT NULL, CHECK (quantity > 0)` | Number of units held. |
| `unit_price_snapshot` | `NUMERIC(14, 2)` | `NOT NULL` | Property price captured at reservation time. |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL, DEFAULT NOW()` | Record creation time. |
| `deleted_at` | `TIMESTAMPTZ` | `NULL` | Soft-deletion timestamp (mirrors parent). |
| `retention_until` | `TIMESTAMPTZ` | `NOT NULL, DEFAULT NOW() + INTERVAL '7 years'` | Earliest physical deletion date. |

**Constraint:** `UNIQUE (reservation_id, property_id)` to avoid duplicate property entries in one reservation.

### 2.4 `audit_logs`
Permanently append-only compliance ledger recording every state change, inventory adjustment, soft-delete, and restoration. Rows are never soft-deleted, updated, or deleted—even after seven years.

| Column | Type | Constraints / Default | Description |
| :--- | :--- | :--- | :--- |
| `id` | `UUID` | `PK` | Audit record identifier. |
| `entity_type` | `VARCHAR(32)` | `NOT NULL` | `'PROPERTY'` or `'RESERVATION'`. |
| `entity_id` | `UUID` | `NOT NULL` | Target entity UUID. |
| `action` | `VARCHAR(48)` | `NOT NULL` | `CREATED`, `CONFIRMED`, `CANCELLED`, `EXPIRED`, `SOFT_DELETED`, `RESTORED`. |
| `actor_type` | `VARCHAR(16)` | `NOT NULL, CHECK (actor_type IN ('USER', 'ADMIN', 'SYSTEM'))` | Origin of the action. |
| `actor_id` | `VARCHAR(128)` | `NULL` | User/agent ID or `'expiration_worker'`. |
| `previous_state` | `JSONB` | `NULL` | Relevant fields before change. |
| `new_state` | `JSONB` | `NOT NULL` | Relevant fields after change. |
| `reason` | `VARCHAR(255)` | `NULL` | Optional context (e.g., cancellation or restoration reason). |
| `created_at` | `TIMESTAMPTZ` | `NOT NULL, DEFAULT NOW()` | Immutable event timestamp. |
| `retention_until` | `TIMESTAMPTZ` | `NOT NULL, DEFAULT NOW() + INTERVAL '7 years'` | Minimum 7-year compliance timestamp (rows remain permanently protected). |

**Index:** `(entity_type, entity_id, created_at)`

---

## 3. Reservation Algorithm

All mutations run inside a single PostgreSQL transaction.

### 3.1 State Machine & Business Rules

```text
               ┌── confirm (expires_at > NOW) ──> CONFIRMED ── cancel (deal fell through) ──> CANCELLED
               │
  [CREATE] ──> PENDING ── cancel ──────────────────────────────────────────────────────────> CANCELLED
               │
               └── expiration worker (expires_at <= NOW) ──────────────────────────────────> EXPIRED
```

- **Confirmed Cancellation Policy:** Cancelling a `CONFIRMED` reservation is permitted prior to legal closing (for example, if buyer financing fails or an inspection falls through). It requires a `reason` (logged in `audit_logs`) and atomically returns `committed_quantity` back to `available_quantity`.
- **Terminal States:** `EXPIRED` and `CANCELLED` cannot be confirmed. Cancelling an already `CANCELLED` reservation is idempotent (`200 OK`); cancelling an `EXPIRED` reservation is rejected (`409 Conflict`) because its inventory was already released.

### 3.2 Create Reservation (`POST /reservations`)
1. **Validate Input:** Require non-empty items, `quantity > 0`, and unique `property_id`s per request. Compute `request_hash`.
2. **Begin Transaction.**
3. **Idempotency Check:** If `Idempotency-Key` header is provided, look up `reservations.idempotency_key`.
   - Match with same `request_hash` → return existing reservation (`200 OK`).
   - Match with different `request_hash` → abort (`409 Conflict`).
4. **Lock Properties (Sorted):** Sort requested `property_id`s ascending and execute:
   ```sql
   SELECT * FROM properties
   WHERE id = ANY(:sorted_ids)
   ORDER BY id ASC
   FOR UPDATE;
   ```
5. **Check Stock:** For every item, verify the property exists, `deleted_at IS NULL`, `is_active = TRUE`, and `available_quantity >= item.quantity`. If any item fails, raise `InsufficientInventoryError` and roll back.
6. **Update Inventory & Persist:** Deduct `available_quantity -= quantity`, add `reserved_quantity += quantity`, insert `reservations` (`status = 'PENDING'`, `expires_at = NOW() + ttl`) and `reservation_items`, and append an `audit_logs` entry (`CREATED`).
   - *Race guard:* If a concurrent identical retry inserts the same `idempotency_key` first, catch `IntegrityError`, roll back, and return the committed reservation.
7. **Commit** and return `201 Created`.

### 3.3 Confirm Reservation (`POST /reservations/{id}/confirm`)
1. **Begin Transaction.**
2. **Lock Reservation (`FOR UPDATE`):** Verify it exists and `deleted_at IS NULL` (`404` otherwise).
3. **Validate State & Deadline:**
   - `status == 'CONFIRMED'` → return idempotently (`200 OK`).
   - `status != 'PENDING'` → raise `InvalidStateTransitionError` (`409`).
   - `expires_at <= NOW()` → raise `ReservationExpiredError` (`409`). Confirmation is blocked even if the background worker has not marked it `EXPIRED` yet.
4. **Lock Properties (Sorted `FOR UPDATE`)** for all `reservation_items`.
5. **Move Stock:** `reserved_quantity -= quantity`, `committed_quantity += quantity`.
6. **Update & Audit:** Set `status = 'CONFIRMED'`, `confirmed_at = NOW()`, insert `audit_logs` (`CONFIRMED`), and **Commit**.

### 3.4 Cancel Reservation (`POST /reservations/{id}/cancel`)
1. **Begin Transaction.**
2. **Lock Reservation (`FOR UPDATE`):** Verify existence and `deleted_at IS NULL`.
3. **Validate State:**
   - `status == 'CANCELLED'` → return idempotently (`200 OK`).
   - `status == 'EXPIRED'` → raise `InvalidStateTransitionError` (`409`).
   - `status == 'CONFIRMED'` → require non-empty `reason` (enforcing the pre-closing cancellation rule).
4. **Lock Properties (Sorted `FOR UPDATE`).**
5. **Release Stock:**
   - From `PENDING`: `reserved_quantity -= quantity`, `available_quantity += quantity`.
   - From `CONFIRMED`: `committed_quantity -= quantity`, `available_quantity += quantity`.
6. **Update & Audit:** Set `status = 'CANCELLED'`, `cancelled_at = NOW()`, insert `audit_logs` (`CANCELLED`), and **Commit**.

---

## 4. Concurrency Control

### 4.1 Pessimistic Row-Level Locking (`SELECT ... FOR UPDATE`)
Under PostgreSQL's default `READ COMMITTED` isolation, concurrent transactions checking `available_quantity` without locks would read stale pre-commit counts and oversell. Using `SELECT ... FOR UPDATE` forces concurrent transactions targeting the same `properties` row to serialize:
1. Transaction A acquires the exclusive row lock, updates `available_quantity` (`1 → 0`), and commits.
2. Transaction B waits at `SELECT ... FOR UPDATE`, then reads the newly committed `available_quantity = 0`, fails validation, and rolls back cleanly.

**Why not Optimistic Locking?** Real estate listings often have `total_quantity = 1`. High contention on a single unit causes retry storms under optimistic locking, whereas `SELECT FOR UPDATE` resolves contention deterministically in one pass.

### 4.2 Deadlock Prevention & Timeouts
- **Table lock order:** Operations on existing reservations (`confirm`, `cancel`, `expire`, `restore`) always lock `reservations` **before** `properties`. Reservation creation only locks `properties`. No table-level cycle exists.
- **Row lock order:** Multi-property locks always sort `property_id` ascending (`ORDER BY id ASC`).
- **Fail-fast timeout:** Sessions execute `SET LOCAL lock_timeout = '3000ms'` so stalled lock waits fail fast (`503`) rather than hanging requests.

---

## 5. Automatic Expiration

A lightweight background job runs inside FastAPI's `lifespan` (e.g., every 15 seconds via `asyncio.to_thread`) and invokes the synchronous expiration service.

### 5.1 Per-Reservation Exact-Once Expiration (`FOR UPDATE SKIP LOCKED`)
On each poll cycle, the worker loops (up to a per-tick cap, e.g., 50 iterations) and processes **each expired reservation in its own independent transaction** using `LIMIT 1` with `FOR UPDATE SKIP LOCKED`:

```sql
SELECT id FROM reservations
WHERE status = 'PENDING'
  AND expires_at <= NOW()
  AND deleted_at IS NULL
ORDER BY expires_at ASC
LIMIT 1
FOR UPDATE SKIP LOCKED;
```

Inside that single-reservation transaction:
1. If no row is returned, exit the loop until the next poll cycle.
2. Lock the reservation's associated `properties` rows (sorted ascending) `FOR UPDATE`.
3. Release `reserved_quantity -= quantity` and `available_quantity += quantity`.
4. Update `status = 'EXPIRED'`, `expired_at = NOW()`.
5. Append an `audit_logs` entry (`actor_type = 'SYSTEM'`, `actor_id = 'expiration_worker'`, `action = 'EXPIRED'`).
6. Commit the transaction immediately (or roll back only this reservation if an unexpected error occurs, without affecting others).

**Why inventory is released safely and exactly once:**
- `SKIP LOCKED` skips any reservation currently locked by `/confirm` or `/cancel`.
- Both `/confirm` and expiration require a `FOR UPDATE` lock on the `reservations` row and check `status == 'PENDING'`. Whichever commits first updates `status` (`CONFIRMED` or `EXPIRED`), preventing the other from touching inventory.

---

## 6. Seven-Year Data Retention & Audit Immutability

### 6.1 Soft Deletion
- `DELETE /properties/{id}` and `DELETE /reservations/{id}` never run SQL `DELETE`; they set `deleted_at = NOW()` and `deleted_by`. Standard read queries filter `WHERE deleted_at IS NULL`.
- **Active Reservation Soft-Delete Rule:** Soft-deleting a `PENDING` or `CONFIRMED` reservation must atomically release its held/committed units back to `available_quantity` and transition `status = 'CANCELLED'` before setting `deleted_at`. Deleted records never silently hold live inventory.
- **Property Soft-Delete Rule:** Blocked (`409 Conflict`) if `reserved_quantity > 0` or `committed_quantity > 0` until active reservations are resolved.

### 6.2 Protection Against Unauthorized Deletion & Audit Tampering
Retention and immutability are enforced at **three independent layers**:

1. **Application Layer:** No hard-delete methods or endpoints exist in the application.
2. **Database Role Permissions (Least Privilege):**
   - On `properties`, `reservations`, and `reservation_items`: grant `SELECT, INSERT, UPDATE`; **revoke `DELETE`**.
   - On `audit_logs`: grant `SELECT, INSERT` only; **revoke `UPDATE, DELETE`**.
3. **PostgreSQL Triggers (Defense in Depth):**
   - **7-Year Retention Trigger (`BEFORE DELETE` on `properties`, `reservations`, `reservation_items`):** Rejects physical `DELETE` when `OLD.retention_until > NOW()`:
     ```sql
     CREATE OR REPLACE FUNCTION enforce_retention_policy()
     RETURNS TRIGGER AS $$
     BEGIN
         IF OLD.retention_until > NOW() THEN
             RAISE EXCEPTION 'Physical deletion blocked until % (7-year retention)', OLD.retention_until;
         END IF;
         RETURN OLD;
     END;
     $$ LANGUAGE plpgsql;
     ```
   - **Permanent Audit Log Immutability Trigger (`BEFORE UPDATE OR DELETE` on `audit_logs`):** Unconditionally raises an exception on **both `UPDATE` and `DELETE`**, ensuring `audit_logs` remain permanently append-only—including after seven years:
     ```sql
     CREATE OR REPLACE FUNCTION prevent_audit_log_mutation()
     RETURNS TRIGGER AS $$
     BEGIN
         RAISE EXCEPTION 'audit_logs is permanently append-only (% is prohibited)', TG_OP;
     END;
     $$ LANGUAGE plpgsql;
     ```
4. **Scope & Privilege Boundary:** These database permissions and triggers enforce protections against normal application accounts and standard database roles. PostgreSQL **superusers** (or roles explicitly granted trigger-bypass privileges) can inherently bypass triggers and permissions and must be restricted to trusted database administrators only.
5. **Post-7-Year Archival:** Only an offline administrative maintenance job with a privileged role can archive or purge soft-deleted `properties`, `reservations`, and `reservation_items` once `retention_until <= NOW()`. `audit_logs` are never deleted.

### 6.3 Restoration (`POST /properties/{id}/restore`, `POST /reservations/{id}/restore`)
- **Restoring a Property:** Locks row `FOR UPDATE`, verifies `deleted_at IS NOT NULL`, clears `deleted_at`/`deleted_by`, and logs `RESTORED`.
- **Restoring a Reservation (Fresh Hold After Inventory Check):**
  Restoring a soft-deleted reservation does **not** reuse an old expired hold; it creates a **fresh `PENDING` reservation hold with a new `expires_at` timestamp**, and **only after** verifying sufficient inventory is currently available:
  1. Lock reservation `FOR UPDATE`; verify `deleted_at IS NOT NULL`.
  2. Lock all referenced `properties` rows (sorted) `FOR UPDATE`.
  3. Verify every referenced property is active (`deleted_at IS NULL AND is_active = TRUE`); otherwise reject (`409 Conflict`).
  4. **Check current inventory:** Verify `property.available_quantity >= item.quantity` for every item. If another customer claimed the unit(s) while the reservation was deleted, abort and roll back (`409 Conflict` — `InsufficientInventoryError`).
  5. **Issue Fresh Hold:** Deduct `available_quantity -= item.quantity`, increment `reserved_quantity += item.quantity`, set `status = 'PENDING'` and a new `expires_at = NOW() + ttl`, clear `deleted_at`/`deleted_by`/`cancelled_at`/`expired_at`/`confirmed_at`, log `RESTORED`, and commit.

---

## 7. Edge Cases

| Edge Case | Handling |
| :--- | :--- |
| **Two customers request the last unit simultaneously** | `SELECT FOR UPDATE` serializes the two transactions. First commits `available_quantity: 1 → 0` (`201`); second reads `0`, rolls back, and returns `409 Conflict`. |
| **Multiple units requested when stock is insufficient** | Fails stock validation before commit; transaction rolls back so zero units are partially reserved. |
| **Reservation expiration** | Background job claims one `PENDING` row (`expires_at <= NOW()`) at a time in its own transaction using `FOR UPDATE SKIP LOCKED`, returns stock to `available_quantity`, sets `EXPIRED`, and logs audit event. |
| **Cancellation** | `PENDING` returns `reserved → available`; `CONFIRMED` (pre-closing with reason) returns `committed → available`. Repeat cancels return `200`; cancelling `EXPIRED` returns `409`. |
| **Confirmation after expiration** | `/confirm` checks `expires_at <= NOW()` inside the locked transaction and rejects with `409 Conflict`, even if the worker has not yet run. |
| **Duplicate requests** | `Idempotency-Key` + `request_hash` + `UNIQUE` constraint return the original reservation (`200`) on retry and `409` if payload differs. |
| **Background job failure** | Each reservation runs in its own short transaction that rolls back automatically on crash/disconnect, releasing locks; the next run picks up remaining `PENDING` expired rows cleanly. |
| **Accidental deletion & restoration** | Soft deletion releases active held stock; restoration checks `available_quantity >= quantity` under `FOR UPDATE`, creates a fresh `PENDING` hold with a new `expires_at`, or fails with `409` if stock is gone. |
| **Concurrent confirmation & expiration** | Both lock `reservations` `FOR UPDATE` (`SKIP LOCKED` in worker). Whichever commits first sets the final status; the other skips or returns `409`. |

---

## 8. Error Handling & Rollback Behavior

Domain exceptions inherit from `AppError` and return structured JSON:
```json
{
  "error": {
    "code": "INSUFFICIENT_INVENTORY",
    "message": "Property PROP-2026-041 has 1 unit available, requested 2."
  }
}
```

| Exception | HTTP | Cause |
| :--- | :--- | :--- |
| Pydantic / Input Validation | `422` | `quantity <= 0`, empty items, invalid UUID, missing reason on confirmed cancel. |
| `ResourceNotFoundError` | `404` | Missing or soft-deleted record. |
| `InsufficientInventoryError` | `409` | Not enough `available_quantity` on create or restore. |
| `ReservationExpiredError` | `409` | Confirming past `expires_at` or an `EXPIRED` reservation. |
| `InvalidStateTransitionError` | `409` | Invalid status transition or property not restorable/deletable. |
| `IdempotencyConflictError` | `409` | Same `Idempotency-Key` reused with a different payload. |
| `LockTimeoutError` / DB Error | `503` | `lock_timeout` exceeded or transient database error. |

**Rollback Guarantee:** Every service method runs inside `with db.begin():`. Any raised exception exits the context block, triggering an immediate SQLAlchemy `ROLLBACK` before the FastAPI exception handler formats the response—releasing all row locks immediately.

---

## 9. Testing Strategy

Tests run via **Pytest** against a **real PostgreSQL database** (SQLite cannot validate `SELECT FOR UPDATE`, `SKIP LOCKED`, `CHECK` constraints, or PL/pgSQL triggers). Sequential tests clean up via truncation/rollback; concurrency tests use independent sessions across threads (`ThreadPoolExecutor`).

- **Lifecycle Tests:** Create (single & multi-unit), confirm, cancel (`PENDING` & `CONFIRMED`), idempotency keys, and error responses.
- **Concurrency & No-Overselling:** Fire 10–20 simultaneous requests for 1 unit (and for N units); assert exact success count equals available units, excess requests get `409`, and `available + reserved + committed == total`.
- **Deadlock Safety:** Concurrent multi-property reservations in reverse property order `(A, B)` vs `(B, A)` complete without deadlocks.
- **Expiration & Race Tests:** Backdate `expires_at` and run expiration (verify exact-once release on repeated runs); race `/confirm` against expiration and verify only one wins.
- **Soft Delete & Restoration:** Soft-delete releases held stock; restore succeeds with a fresh `PENDING` hold and new `expires_at` when units remain available, and returns `409` when units were taken elsewhere.
- **Retention & Audit Immutability:** Verify raw SQL `DELETE` fails for non-superuser roles on `properties`, `reservations`, and `reservation_items` while `retention_until > NOW()`, and both `UPDATE` and `DELETE` fail unconditionally on `audit_logs` (even if `retention_until` is in the past).

---

## 10. Project Architecture

A streamlined, beginner-friendly layered structure using synchronous SQLAlchemy 2.0 + `psycopg` with FastAPI `def` endpoints (automatically executed in FastAPI's threadpool) and a lightweight background expiration loop:

```text
inventory-reservation-engine/
├── design.md
├── pyproject.toml
├── alembic.ini
├── alembic/
│   └── versions/                 # Schema migrations, triggers & role permissions
├── app/
│   ├── __init__.py
│   ├── main.py                   # FastAPI app, lifespan (starts expiration worker), error handlers
│   ├── config.py                 # Settings (DATABASE_URL, RESERVATION_TTL_SECONDS, POLL_INTERVAL)
│   ├── database.py               # SQLAlchemy Engine, SessionLocal, get_db() with lock_timeout
│   ├── exceptions.py             # Domain exceptions & JSON error handlers
│   ├── models.py                 # Property, Reservation, ReservationItem, AuditLog ORM models
│   ├── schemas.py                # Pydantic v2 request/response schemas
│   ├── services/
│   │   ├── property_service.py   # Property CRUD, soft-delete, restore
│   │   └── reservation_service.py# Reserve, confirm, cancel, expire_next_due, soft-delete, restore
│   ├── routers/
│   │   ├── properties.py         # /properties endpoints
│   │   └── reservations.py       # /reservations endpoints
│   └── worker.py                 # Periodic asyncio loop calling expire_next_due via asyncio.to_thread
└── tests/
    ├── conftest.py               # PostgreSQL test DB setup & truncation fixtures
    ├── test_properties.py        # Property CRUD, soft delete, restore
    ├── test_reservations.py      # Reserve, confirm, cancel, idempotency
    ├── test_concurrency.py       # ThreadPoolExecutor overselling & deadlock tests
    ├── test_expiration.py        # Expiration worker & confirm-vs-expire race tests
    └── test_retention.py         # 7-year deletion blocks & append-only audit tests
```

---

## 11. Implementation Steps (Priority Order)

1. **Setup & Database Config:** Create `pyproject.toml`, `app/config.py`, and `app/database.py` (PostgreSQL connection + `lock_timeout`).
2. **Models & Migrations:** Define all 4 tables in `app/models.py` with `CHECK` constraints/indexes; create Alembic migration with `enforce_retention_policy()`, `audit_logs` immutability trigger, and `REVOKE` permissions.
3. **Exceptions & Schemas:** Implement `app/exceptions.py` and Pydantic v2 models in `app/schemas.py`.
4. **Property Service & Router:** Implement property creation, listing, soft deletion, and restoration in `property_service.py` and `routers/properties.py`.
5. **Reservation Service & Router:** Implement transactional reserve (with sorted `FOR UPDATE` + idempotency), confirm, cancel, soft-delete, and inventory-checked restore in `reservation_service.py` and `routers/reservations.py`.
6. **Expiration Worker & App Wiring:** Add `expire_next_due()` (`LIMIT 1 FOR UPDATE SKIP LOCKED`), `app/worker.py`, and wire lifespan/routers/error handlers in `app/main.py`.
7. **Pytest Suite:** Implement and run all tests against PostgreSQL, focusing on concurrency, confirm-vs-expire races, restoration stock checks, and retention triggers.
8. **Final Verification & README:** Add concise run/test instructions in `README.md` and confirm the entire test suite passes cleanly.
