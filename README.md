# Ticket API (BE-014)

Standalone FastAPI + SQLite Ticket API prototype with strict status transition enforcement and `Idempotency-Key` support.

## Features

- **SQLite persistence** configurable via `DB_PATH` environment variable (defaults to `tickets.db`)
- **Strict ticket lifecycle state machine**:
  - `OPEN` -> `IN_PROGRESS`
  - `IN_PROGRESS` -> `OPEN` | `RESOLVED`
  - `RESOLVED` -> `IN_PROGRESS` | `CLOSED`
  - `CLOSED` -> *(terminal state; no transitions allowed)*
- **Idempotent ticket creation** via `Idempotency-Key` header (returns the existing ticket on matching retries, or `409 Conflict` if reused with a different payload)
- **Automated pytest suite** covering lifecycle transitions, validation/error handling, 404s, persistence, and idempotency

## Setup

1. Create and activate a virtual environment (optional, recommended):

   ```bash
   python -m venv .venv
   # Windows PowerShell
   .venv\Scripts\Activate.ps1
   # Linux/macOS
   source .venv/bin/activate
   ```

2. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

3. Configure environment variables:

   ```bash
   cp .env.example .env
   ```

   Edit `.env` if you want a custom SQLite database path (`DB_PATH=tickets.db` by default).

## Running the API

```bash
uvicorn main:app --reload
```

Interactive API docs are available at `http://127.0.0.1:8000/docs`.

## Endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/` | Health check |
| `POST` | `/tickets` | Create a ticket (`title`, `description`, `priority` [`LOW`/`MEDIUM`/`HIGH`], default `OPEN`; optional `Idempotency-Key` header) |
| `GET` | `/tickets` | List all tickets (optional `status_filter` query parameter) |
| `GET` | `/tickets/{ticket_id}` | Get a single ticket (`404` if not found) |
| `PATCH` | `/tickets/{ticket_id}/status` | Transition ticket status (`400` on invalid transition, `404` if not found) |

## Running Tests

```bash
pytest -v
```

