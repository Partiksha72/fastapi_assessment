from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient

import app


def setup_module():
    app.seed()


client = TestClient(app.app)


class RequestStartBarrier:
    """Hold matching ASGI requests until all worker clients have arrived."""

    def __init__(self, asgi_app, path, barrier):
        self.asgi_app = asgi_app
        self.path = path
        self.barrier = barrier

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == self.path:
            self.barrier.wait(timeout=10)
        await self.asgi_app(scope, receive, send)


def headers(tenant=1, user=None):
    h = {"X-Tenant-Id": str(tenant)}
    if user is not None:
        h["X-User-Id"] = str(user)
    return h


def test_apostrophe_search():
    r = client.get("/leads", params={"q": "O'Brien"}, headers=headers())
    assert r.status_code == 200
    assert any("O'Brien" in lead["name"] for lead in r.json())


def test_search_treats_query_as_literal_text():
    r = client.get("/leads", params={"q": "%' OR 1=1 --"}, headers=headers())
    assert r.status_code == 200
    assert r.json() == []


def test_pagination_exact_page_size():
    r1 = client.get("/leads", params={"page": 1, "page_size": 10}, headers=headers())
    r2 = client.get("/leads", params={"page": 2, "page_size": 10}, headers=headers())
    assert r1.status_code == r2.status_code == 200
    p1, p2 = r1.json(), r2.json()
    assert len(p1) == len(p2) == 10
    assert set(x["id"] for x in p1).isdisjoint(x["id"] for x in p2)


def test_cursor_pagination_does_not_repeat_after_insert():
    first_response = client.get("/leads", params={"page": 1, "page_size": 10}, headers=headers())
    first = first_response.json()
    assert len(first) == 10
    cursor = first_response.headers["X-Next-Before-Id"]
    created = client.post("/leads", json={"name": "Inserted between pages"}, headers=headers())
    assert created.status_code == 200

    second = client.get("/leads", params={
        "page": 1, "page_size": 10, "before_id": cursor,
    }, headers=headers())
    assert second.status_code == 200
    second_ids = [lead["id"] for lead in second.json()]
    assert len(second_ids) == 10
    assert set(lead["id"] for lead in first).isdisjoint(second_ids)


def test_followup_timezone_round_trip():
    r = client.post("/leads/3/followups", headers=headers(), json={
        "due_local": "2026-12-15T09:00:00",
        "note": "timezone test",
    })
    assert r.status_code == 200
    body = r.json()
    assert body["due_at_utc"].startswith("2026-12-15T03:30:00")
    assert "09:00 IST" in body["due_local"]


def test_followup_timezone_aware_input_is_normalized_to_utc():
    r = client.post("/leads/3/followups", headers=headers(), json={
        "due_local": "2026-12-15T09:00:00+05:30",
        "note": "aware timezone test",
    })
    assert r.status_code == 200
    body = r.json()
    assert body["due_at_utc"].startswith("2026-12-15T03:30:00")
    assert "09:00 IST" in body["due_local"]


def test_message_idempotency():
    key = "timeout-retry-key"
    payload = {"lead_id": 3, "body": "hello", "channel": "whatsapp"}
    h = headers(user=1)
    h["Idempotency-Key"] = key
    r1 = client.post("/messages", json=payload, headers=h)
    r2 = client.post("/messages", json=payload, headers=h)
    assert r1.status_code == r2.status_code == 200
    assert r1.json()["id"] == r2.json()["id"]


def test_message_idempotency_rejects_reuse_with_different_content():
    request_headers = headers(user=1)
    request_headers["Idempotency-Key"] = "content-conflict-key"
    first = client.post("/messages", json={
        "lead_id": 3, "body": "original", "channel": "whatsapp",
    }, headers=request_headers)
    conflict = client.post("/messages", json={
        "lead_id": 3, "body": "different", "channel": "whatsapp",
    }, headers=request_headers)
    assert first.status_code == 200
    assert conflict.status_code == 409


def test_message_idempotency_is_database_backed_under_concurrency():
    key = "concurrent-timeout-retry-key"
    payload = {"lead_id": 3, "body": "one queued message", "channel": "whatsapp"}
    request_headers = headers(user=1)
    request_headers["Idempotency-Key"] = key

    request_barrier = Barrier(8)

    def send_retry(_):
        concurrent_app = RequestStartBarrier(app.app, "/messages", request_barrier)
        with TestClient(concurrent_app) as concurrent_client:
            return concurrent_client.post("/messages", json=payload, headers=request_headers)

    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(send_retry, range(8)))

    assert all(response.status_code == 200 for response in responses)
    assert len({response.json()["id"] for response in responses}) == 1
    db = app.SessionLocal()
    try:
        assert db.query(app.OutboundMessage).filter(
            app.OutboundMessage.tenant_id == 1,
            app.OutboundMessage.idempotency_key == key,
        ).count() == 1
    finally:
        db.close()


def test_cross_tenant_note_list_is_blocked():
    r = client.get("/leads/50/notes", headers=headers(tenant=1))
    assert r.status_code == 404


def test_atomic_claim():
    created = client.post("/leads", json={"name": "Concurrent claim target"}, headers=headers())
    assert created.status_code == 200
    lead_id = created.json()["id"]

    request_barrier = Barrier(2)

    def claim(user_id):
        path = f"/leads/{lead_id}/claim"
        concurrent_app = RequestStartBarrier(app.app, path, request_barrier)
        with TestClient(concurrent_app) as concurrent_client:
            return concurrent_client.post(path, headers=headers(user=user_id))

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(claim, (1, 2)))

    assert sorted(response.status_code for response in responses) == [200, 409]
    db = app.SessionLocal()
    try:
        lead = db.query(app.Lead).filter(app.Lead.id == lead_id).one()
        assert lead.owner_id in (1, 2)
        assert lead.stage == "contacted"
    finally:
        db.close()
