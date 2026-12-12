from fastapi.testclient import TestClient
import pytest

from main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    """Provide a TestClient backed by an isolated temporary SQLite database."""
    db_file = tmp_path / "test_tickets.db"
    monkeypatch.setenv("DB_PATH", str(db_file))
    with TestClient(app) as test_client:
        yield test_client


def _create_ticket(
    client: TestClient,
    title: str = "Login page throws 500",
    description: str = "Clicking submit causes an internal server error.",
    priority: str = "HIGH",
    headers: dict[str, str] | None = None,
) -> dict:
    response = client.post(
        "/tickets",
        json={
            "title": title,
            "description": description,
            "priority": priority,
        },
        headers=headers or {},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_health_check(client: TestClient):
    response = client.get("/")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "service": "ticket-api"}


@pytest.mark.parametrize("priority", ["LOW", "MEDIUM", "HIGH"])
def test_create_ticket_all_priorities_and_default_open(
    client: TestClient, priority: str
):
    response = client.post(
        "/tickets",
        json={
            "title": f"Sample {priority} ticket",
            "description": "Investigate issue",
            "priority": priority,
        },
    )
    assert response.status_code == 201
    data = response.json()
    assert isinstance(data["id"], int)
    assert data["title"] == f"Sample {priority} ticket"
    assert data["description"] == "Investigate issue"
    assert data["priority"] == priority
    assert data["status"] == "OPEN"
    assert data["created_at"]
    assert data["updated_at"]


def test_create_ticket_validation_errors(client: TestClient):
    blank_title = client.post(
        "/tickets",
        json={"title": "   ", "description": "desc", "priority": "LOW"},
    )
    assert blank_title.status_code == 422

    bad_priority = client.post(
        "/tickets",
        json={"title": "Valid", "description": "desc", "priority": "URGENT"},
    )
    assert bad_priority.status_code == 422


def test_get_ticket_and_404(client: TestClient):
    created = _create_ticket(client)
    ticket_id = created["id"]

    fetched = client.get(f"/tickets/{ticket_id}")
    assert fetched.status_code == 200
    assert fetched.json() == created

    missing = client.get("/tickets/99999")
    assert missing.status_code == 404
    assert "not found" in missing.json()["detail"].lower()


def test_list_tickets_and_status_filter(client: TestClient):
    t1 = _create_ticket(client, title="Ticket 1", priority="LOW")
    t2 = _create_ticket(client, title="Ticket 2", priority="MEDIUM")
    t3 = _create_ticket(client, title="Ticket 3", priority="HIGH")

    # Move t2 to IN_PROGRESS and t3 to RESOLVED
    assert (
        client.patch(f"/tickets/{t2['id']}/status", json={"status": "IN_PROGRESS"}).status_code
        == 200
    )
    assert (
        client.patch(f"/tickets/{t3['id']}/status", json={"status": "IN_PROGRESS"}).status_code
        == 200
    )
    assert (
        client.patch(f"/tickets/{t3['id']}/status", json={"status": "RESOLVED"}).status_code
        == 200
    )

    all_resp = client.get("/tickets")
    assert all_resp.status_code == 200
    assert [item["id"] for item in all_resp.json()] == [t1["id"], t2["id"], t3["id"]]

    open_resp = client.get("/tickets", params={"status_filter": "OPEN"})
    assert open_resp.status_code == 200
    assert [item["id"] for item in open_resp.json()] == [t1["id"]]

    in_progress_resp = client.get("/tickets", params={"status_filter": "IN_PROGRESS"})
    assert in_progress_resp.status_code == 200
    assert [item["id"] for item in in_progress_resp.json()] == [t2["id"]]

    resolved_resp = client.get("/tickets", params={"status_filter": "RESOLVED"})
    assert resolved_resp.status_code == 200
    assert [item["id"] for item in resolved_resp.json()] == [t3["id"]]

    closed_resp = client.get("/tickets", params={"status_filter": "CLOSED"})
    assert closed_resp.status_code == 200
    assert closed_resp.json() == []


def test_valid_full_lifecycle_and_allowed_backtracks(client: TestClient):
    ticket = _create_ticket(client)
    tid = ticket["id"]
    assert ticket["status"] == "OPEN"

    # OPEN -> IN_PROGRESS
    r1 = client.patch(f"/tickets/{tid}/status", json={"status": "IN_PROGRESS"})
    assert r1.status_code == 200
    assert r1.json()["status"] == "IN_PROGRESS"

    # IN_PROGRESS -> OPEN (allowed backtrack)
    r2 = client.patch(f"/tickets/{tid}/status", json={"status": "OPEN"})
    assert r2.status_code == 200
    assert r2.json()["status"] == "OPEN"

    # OPEN -> IN_PROGRESS -> RESOLVED
    assert (
        client.patch(f"/tickets/{tid}/status", json={"status": "IN_PROGRESS"}).status_code
        == 200
    )
    r3 = client.patch(f"/tickets/{tid}/status", json={"status": "RESOLVED"})
    assert r3.status_code == 200
    assert r3.json()["status"] == "RESOLVED"

    # RESOLVED -> IN_PROGRESS (allowed reopen)
    r4 = client.patch(f"/tickets/{tid}/status", json={"status": "IN_PROGRESS"})
    assert r4.status_code == 200
    assert r4.json()["status"] == "IN_PROGRESS"

    # IN_PROGRESS -> RESOLVED -> CLOSED
    assert (
        client.patch(f"/tickets/{tid}/status", json={"status": "RESOLVED"}).status_code
        == 200
    )
    r5 = client.patch(f"/tickets/{tid}/status", json={"status": "CLOSED"})
    assert r5.status_code == 200
    assert r5.json()["status"] == "CLOSED"


@pytest.mark.parametrize(
    "setup_steps, invalid_target",
    [
        ([], "OPEN"),
        ([], "RESOLVED"),
        ([], "CLOSED"),
        (["IN_PROGRESS"], "IN_PROGRESS"),
        (["IN_PROGRESS"], "CLOSED"),
        (["IN_PROGRESS", "RESOLVED"], "OPEN"),
        (["IN_PROGRESS", "RESOLVED"], "RESOLVED"),
        (["IN_PROGRESS", "RESOLVED", "CLOSED"], "OPEN"),
        (["IN_PROGRESS", "RESOLVED", "CLOSED"], "IN_PROGRESS"),
        (["IN_PROGRESS", "RESOLVED", "CLOSED"], "RESOLVED"),
        (["IN_PROGRESS", "RESOLVED", "CLOSED"], "CLOSED"),
    ],
)
def test_invalid_status_transitions_return_400(
    client: TestClient, setup_steps: list[str], invalid_target: str
):
    ticket = _create_ticket(client)
    tid = ticket["id"]
    current_status = "OPEN"

    for next_status in setup_steps:
        resp = client.patch(f"/tickets/{tid}/status", json={"status": next_status})
        assert resp.status_code == 200
        current_status = next_status

    invalid_resp = client.patch(
        f"/tickets/{tid}/status", json={"status": invalid_target}
    )
    assert invalid_resp.status_code == 400
    detail = invalid_resp.json()["detail"]
    assert current_status in detail
    assert invalid_target in detail
    if current_status == "CLOSED":
        assert "closed" in detail.lower()
    else:
        assert "allowed transitions" in detail.lower()

    # Confirm status did not change after rejected transition
    persisted = client.get(f"/tickets/{tid}")
    assert persisted.status_code == 200
    assert persisted.json()["status"] == current_status


def test_patch_status_404_when_ticket_missing(client: TestClient):
    response = client.patch("/tickets/99999/status", json={"status": "IN_PROGRESS"})
    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


def test_idempotency_key_returns_existing_ticket_without_duplicating(
    client: TestClient,
):
    payload = {
        "title": "Payment webhook timeout",
        "description": "Timeout after 5s on checkout callback",
        "priority": "HIGH",
    }
    headers = {"Idempotency-Key": "req-abc-123"}

    first = client.post("/tickets", json=payload, headers=headers)
    second = client.post("/tickets", json=payload, headers=headers)

    assert first.status_code == 201
    assert second.status_code == 201
    assert second.json() == first.json()

    all_tickets = client.get("/tickets").json()
    assert len(all_tickets) == 1


def test_idempotency_key_conflict_on_different_payload(client: TestClient):
    headers = {"Idempotency-Key": "req-conflict-1"}
    first = client.post(
        "/tickets",
        json={"title": "Original title", "description": "Original", "priority": "LOW"},
        headers=headers,
    )
    assert first.status_code == 201

    conflict = client.post(
        "/tickets",
        json={"title": "Different title", "description": "Original", "priority": "LOW"},
        headers=headers,
    )
    assert conflict.status_code == 409
    assert "idempotency-key" in conflict.json()["detail"].lower()


def test_requests_without_idempotency_key_create_distinct_tickets(client: TestClient):
    payload = {
        "title": "Duplicate allowed without key",
        "description": "Same body",
        "priority": "MEDIUM",
    }
    first = client.post("/tickets", json=payload)
    second = client.post("/tickets", json=payload)

    assert first.status_code == 201
    assert second.status_code == 201
    assert first.json()["id"] != second.json()["id"]
    assert len(client.get("/tickets").json()) == 2


def test_sqlite_persistence_across_client_restarts(tmp_path, monkeypatch):
    db_file = tmp_path / "persistent.db"
    monkeypatch.setenv("DB_PATH", str(db_file))

    with TestClient(app) as client_one:
        created = _create_ticket(
            client_one,
            title="Persist me",
            headers={"Idempotency-Key": "persist-key-1"},
        )
        tid = created["id"]
        assert (
            client_one.patch(
                f"/tickets/{tid}/status", json={"status": "IN_PROGRESS"}
            ).status_code
            == 200
        )

    # New TestClient reading the same SQLite database file
    with TestClient(app) as client_two:
        fetched = client_two.get(f"/tickets/{tid}")
        assert fetched.status_code == 200
        assert fetched.json()["status"] == "IN_PROGRESS"

        replay = client_two.post(
            "/tickets",
            json={
                "title": "Persist me",
                "description": "Clicking submit causes an internal server error.",
                "priority": "HIGH",
            },
            headers={"Idempotency-Key": "persist-key-1"},
        )
        assert replay.status_code == 201
        assert replay.json()["id"] == tid

