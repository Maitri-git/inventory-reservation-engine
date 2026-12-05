# Inventory Reservation Engine — Real Estate

A backend inventory reservation system for real-estate rental and resale properties, built with Python, FastAPI, SQLAlchemy, and PostgreSQL.

The system manages property inventory and reservations while preventing overselling during concurrent requests. It also supports automatic expiration of pending reservations, soft deletion, restoration, audit logging, and seven-year data retention.

## Features

- Property creation, retrieval, listing, updating, and soft deletion.
- Property restoration without physically deleting database records.
- Reservation creation, confirmation, cancellation, and restoration.
- Concurrency-safe inventory management using PostgreSQL row-level locking (`FOR UPDATE`).
- Protection against overselling during simultaneous reservation requests.
- Idempotency-key support for reservation requests.
- Automatic expiration of stale pending reservations.
- Background expiration worker.
- Inventory consistency checks.
- Audit logs for important property and reservation operations.
- Seven-calendar-year retention timestamps.
- PostgreSQL triggers to protect retained records and prevent audit-log modification.
- Database-backed integration tests.

## Technology Stack

- Python 3.12
- FastAPI
- SQLAlchemy
- PostgreSQL
- Pydantic
- Pytest
- pytest-html

## Project Structure

```text
inventory-reservation-engine/
│
├── app/
│   ├── routers/
│   │   ├── properties.py
│   │   └── reservations.py
│   ├── services/
│   │   ├── property_service.py
│   │   └── reservation_service.py
│   ├── models.py
│   ├── schemas.py
│   ├── database.py
│   ├── config.py
│   ├── exceptions.py
│   ├── worker.py
│   └── main.py
│
├── migrations/
│   ├── 001_retention_and_audit_triggers.sql
│   └── 002_role_privileges_template.sql
│
├── tests/
│   ├── conftest.py
│   ├── test_concurrency.py
│   ├── test_expiration.py
│   ├── test_properties.py
│   ├── test_reservations.py
│   └── test_retention.py
│
├── submission_evidence/
│   └── test_report.html
│
├── design.md
├── create_tables.py
├── README.md
└── .gitignore
```

## Setup and Installation

### 1. Clone the repository

```bash
git clone YOUR_GITHUB_REPOSITORY_URL
cd inventory-reservation-engine
```

### 2. Create a virtual environment

```bash
python -m venv .venv
```

Activate it on Windows PowerShell:

```powershell
.\.venv\Scripts\Activate.ps1
```

### 3. Install dependencies

Install the project dependencies using the dependency list provided in the repository.

```bash
pip install -r requirements.txt
```

### 4. Configure PostgreSQL

Create the development database:

```sql
CREATE DATABASE inventory_reservation_db;
```

Configure the database connection in a local `.env` file.

Example format:

```env
DATABASE_URL=postgresql+psycopg://postgres:YOUR_PASSWORD@localhost:5432/inventory_reservation_db
```

Replace the placeholder with your local PostgreSQL credentials. Never commit `.env` files or database passwords.

### 5. Create database tables

```bash
python create_tables.py
```

### 6. Apply database migrations

Apply the following SQL migration to the development database using PostgreSQL or pgAdmin:

```text
migrations/001_retention_and_audit_triggers.sql
```

The second migration is a least-privilege SQL template:

```text
migrations/002_role_privileges_template.sql
```

Customize the database role before applying it in a production or staging environment. Do not apply it blindly to the development or test database.

## Run the Application

Start the FastAPI server:

```bash
uvicorn app.main:app --reload
```

Open the interactive API documentation:

```text
http://127.0.0.1:8000/docs
```

Health endpoint:

```text
http://127.0.0.1:8000/health
```

## API Endpoints

### Properties

| Method | Endpoint | Purpose |
|---|---|---|
| POST | `/properties/` | Create a property |
| GET | `/properties/` | List properties |
| GET | `/properties/{property_id}` | Retrieve a property |
| PATCH | `/properties/{property_id}` | Update a property |
| DELETE | `/properties/{property_id}` | Soft-delete a property |
| POST | `/properties/{property_id}/restore` | Restore a property |

### Reservations

| Method | Endpoint | Purpose |
|---|---|---|
| POST | `/reservations/` | Create a reservation |
| GET | `/reservations/{reservation_id}` | Retrieve a reservation |
| POST | `/reservations/{reservation_id}/confirm` | Confirm a reservation |
| POST | `/reservations/{reservation_id}/cancel` | Cancel a reservation |
| DELETE | `/reservations/{reservation_id}` | Soft-delete a reservation |
| POST | `/reservations/{reservation_id}/restore` | Restore a reservation |

## Inventory Consistency

The system maintains the following inventory invariant:

```text
available_quantity
+ reserved_quantity
+ committed_quantity
= total_quantity
```

Property rows are locked in a consistent sorted order during inventory-changing operations to reduce concurrency conflicts and prevent overselling.

## Reservation Expiration

Pending reservations have an expiration time. The background worker identifies expired reservations and releases their reserved inventory.

The worker uses PostgreSQL row locking with `SKIP LOCKED` to avoid processing the same reservation concurrently.

## Data Retention and Audit Protection

- Business records have seven-calendar-year retention timestamps.
- Soft deletion preserves database records.
- Restoration workflows are provided for properties and reservations.
- PostgreSQL triggers protect records from physical deletion during the retention period.
- Audit logs are protected against updates and deletes.
- A least-privilege SQL template is provided for application database roles.

Database superusers can still bypass or modify database protections; production deployments should use appropriately restricted application roles.

## Running Tests

The integration tests use a separate PostgreSQL database named:

```text
inventory_reservation_test_db
```

Configure the local `.env.test` file according to the test database settings in `tests/conftest.py`.

The test setup validates the database connection and automatically prepares the test schema and retention triggers.

Run the complete test suite:

```bash
python -m pytest tests/ -v
```

Generate an HTML test report:

```bash
python -m pytest tests/ -v --html=submission_evidence/test_report.html --self-contained-html
```

## Test Results

**Latest verified test execution:**

- Total tests: 25
- Passed: 25
- Failed: 0
- Skipped: 0
- Errors: 0

Execution time: approximately 2 seconds.

The generated HTML report is available at:

```text
submission_evidence/test_report.html
```

## Design Documentation

Refer to `design.md` for the system's design decisions, data model, reservation workflow, concurrency strategy, edge cases, and retention approach.

## Security Notes

- Keep `.env` and `.env.test` out of version control.
- Never publish database credentials.
- Use a dedicated, restricted database role for application deployments.
- Use the separate test database for automated integration tests.

## Project Status

The backend implementation and PostgreSQL integration test suite have been completed. The latest full test run passed all 25 tests.
