from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from enum import Enum
import hashlib
import json
import os
import sqlite3
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator

load_dotenv()


class TicketPriority(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"


class TicketStatus(str, Enum):
    OPEN = "OPEN"
    IN_PROGRESS = "IN_PROGRESS"
    RESOLVED = "RESOLVED"
    CLOSED = "CLOSED"


ALLOWED_TRANSITIONS: dict[TicketStatus, set[TicketStatus]] = {
    TicketStatus.OPEN: {TicketStatus.IN_PROGRESS},
    TicketStatus.IN_PROGRESS: {TicketStatus.OPEN, TicketStatus.RESOLVED},
    TicketStatus.RESOLVED: {TicketStatus.IN_PROGRESS, TicketStatus.CLOSED},
    TicketStatus.CLOSED: set(),
}


class TicketCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=200)
    description: str = Field(default="", max_length=5000)
    priority: TicketPriority = Field(default=TicketPriority.MEDIUM)

    @field_validator("title")
    @classmethod
    def title_must_not_be_blank(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("title must not be empty or whitespace")
        return stripped


class TicketStatusUpdate(BaseModel):
    status: TicketStatus


class TicketResponse(BaseModel):
    id: int
    title: str
    description: str
    priority: TicketPriority
    status: TicketStatus
    created_at: str
    updated_at: str


class HealthResponse(BaseModel):
    status: str
    service: str


def get_db_path() -> str:
    """Return the configured SQLite database path from DB_PATH or default."""
    db_path = os.getenv("DB_PATH", "").strip()
    return db_path or "tickets.db"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            priority TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS idempotency_keys (
            key TEXT PRIMARY KEY,
            request_hash TEXT NOT NULL,
            ticket_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (ticket_id) REFERENCES tickets (id) ON DELETE CASCADE
        )
        """
    )
    conn.commit()


@contextmanager
def get_connection():
    """Open a SQLite connection, ensure schema tables exist, and close on exit."""
    db_path = get_db_path()
    parent_dir = os.path.dirname(db_path)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        _ensure_schema(conn)
        yield conn
    finally:
        conn.close()


def init_db() -> None:
    """Initialize the SQLite database schema."""
    with get_connection():
        pass


def _row_to_ticket(row: sqlite3.Row) -> TicketResponse:
    return TicketResponse(
        id=row["id"],
        title=row["title"],
        description=row["description"],
        priority=TicketPriority(row["priority"]),
        status=TicketStatus(row["status"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _hash_create_payload(payload: TicketCreate) -> str:
    canonical = json.dumps(
        {
            "title": payload.title,
            "description": payload.description,
            "priority": payload.priority.value,
        },
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="Ticket API",
    description="Standalone FastAPI + SQLite Ticket API prototype (BE-014).",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/", response_model=HealthResponse, tags=["health"])
def health_check() -> HealthResponse:
    """Health check endpoint."""
    return HealthResponse(status="ok", service="ticket-api")


@app.post(
    "/tickets",
    response_model=TicketResponse,
    status_code=status.HTTP_201_CREATED,
    tags=["tickets"],
)
def create_ticket(
    payload: TicketCreate,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
) -> TicketResponse:
    """Create a new ticket, supporting Idempotency-Key for safe retries."""
    normalized_key = idempotency_key.strip() if idempotency_key else None
    request_hash = _hash_create_payload(payload) if normalized_key else None
    now = _utc_now_iso()

    with get_connection() as conn:
        if normalized_key:
            existing_key = conn.execute(
                "SELECT key, request_hash, ticket_id FROM idempotency_keys WHERE key = ?",
                (normalized_key,),
            ).fetchone()
            if existing_key is not None:
                if existing_key["request_hash"] != request_hash:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=(
                            f"Idempotency-Key '{normalized_key}' was already used "
                            "with a different request payload."
                        ),
                    )
                existing_ticket = conn.execute(
                    "SELECT * FROM tickets WHERE id = ?",
                    (existing_key["ticket_id"],),
                ).fetchone()
                if existing_ticket is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Ticket associated with Idempotency-Key was not found.",
                    )
                return _row_to_ticket(existing_ticket)

        try:
            cursor = conn.execute(
                """
                INSERT INTO tickets (title, description, priority, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    payload.title,
                    payload.description,
                    payload.priority.value,
                    TicketStatus.OPEN.value,
                    now,
                    now,
                ),
            )
            ticket_id = cursor.lastrowid
            if normalized_key and request_hash is not None:
                conn.execute(
                    """
                    INSERT INTO idempotency_keys (key, request_hash, ticket_id, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (normalized_key, request_hash, ticket_id, now),
                )
            conn.commit()
        except sqlite3.IntegrityError:
            conn.rollback()
            if normalized_key:
                existing_key = conn.execute(
                    "SELECT key, request_hash, ticket_id FROM idempotency_keys WHERE key = ?",
                    (normalized_key,),
                ).fetchone()
                if existing_key is not None:
                    if existing_key["request_hash"] != request_hash:
                        raise HTTPException(
                            status_code=status.HTTP_409_CONFLICT,
                            detail=(
                                f"Idempotency-Key '{normalized_key}' was already used "
                                "with a different request payload."
                            ),
                        )
                    existing_ticket = conn.execute(
                        "SELECT * FROM tickets WHERE id = ?",
                        (existing_key["ticket_id"],),
                    ).fetchone()
                    if existing_ticket is not None:
                        return _row_to_ticket(existing_ticket)
            raise

        created = conn.execute(
            "SELECT * FROM tickets WHERE id = ?", (ticket_id,)
        ).fetchone()
        return _row_to_ticket(created)


@app.get("/tickets", response_model=list[TicketResponse], tags=["tickets"])
def list_tickets(
    status_filter: Optional[TicketStatus] = Query(default=None),
) -> list[TicketResponse]:
    """List all tickets, optionally filtered by status_filter."""
    with get_connection() as conn:
        if status_filter is not None:
            rows = conn.execute(
                "SELECT * FROM tickets WHERE status = ? ORDER BY id ASC",
                (status_filter.value,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM tickets ORDER BY id ASC").fetchall()
        return [_row_to_ticket(row) for row in rows]


@app.get("/tickets/{ticket_id}", response_model=TicketResponse, tags=["tickets"])
def get_ticket(ticket_id: int) -> TicketResponse:
    """Retrieve a single ticket by ID."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM tickets WHERE id = ?", (ticket_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Ticket {ticket_id} not found.",
            )
        return _row_to_ticket(row)


@app.patch(
    "/tickets/{ticket_id}/status",
    response_model=TicketResponse,
    tags=["tickets"],
)
def update_ticket_status(
    ticket_id: int,
    payload: TicketStatusUpdate,
) -> TicketResponse:
    """Transition a ticket status following the strict lifecycle state machine."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM tickets WHERE id = ?", (ticket_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Ticket {ticket_id} not found.",
            )

        current_status = TicketStatus(row["status"])
        target_status = payload.status
        allowed = ALLOWED_TRANSITIONS[current_status]

        if target_status not in allowed:
            if not allowed:
                detail = (
                    f"Invalid status transition from '{current_status.value}' "
                    f"to '{target_status.value}'. Ticket is CLOSED and cannot "
                    "transition to any other status."
                )
            else:
                allowed_str = ", ".join(sorted(s.value for s in allowed))
                detail = (
                    f"Invalid status transition from '{current_status.value}' "
                    f"to '{target_status.value}'. Allowed transitions from "
                    f"'{current_status.value}': {allowed_str}."
                )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=detail,
            )

        now = _utc_now_iso()
        conn.execute(
            "UPDATE tickets SET status = ?, updated_at = ? WHERE id = ?",
            (target_status.value, now, ticket_id),
        )
        conn.commit()
        updated = conn.execute(
            "SELECT * FROM tickets WHERE id = ?", (ticket_id,)
        ).fetchone()
        return _row_to_ticket(updated)
