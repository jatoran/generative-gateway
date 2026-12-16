import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import apps.backend.gateway.api.v1 as api_v1
import apps.backend.gateway.core.db as db_module
from apps.backend.gateway.main import app


@pytest.fixture()
def usage_db(monkeypatch):
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE usage_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT,
            request_id TEXT,
            project_id TEXT,
            provider TEXT,
            model_id TEXT,
            op TEXT,
            status INTEGER,
            tokens_in INTEGER,
            tokens_out INTEGER,
            usd_estimate REAL,
            latency_ms INTEGER,
            api_key_label TEXT DEFAULT 'default'
        )
        """
    )
    monkeypatch.setattr(db_module, "DB", conn)
    monkeypatch.setattr(api_v1, "DB", conn)
    yield conn
    conn.close()


def insert_usage(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    ts: str,
    request_id: str,
    tokens_in: int = 10,
    tokens_out: int = 20,
    usd_estimate: float = 0.01,
    latency_ms: int = 100,
    api_key_label: str = "default",
):
    conn.execute(
        """
        INSERT INTO usage_events (
            ts, request_id, project_id, provider, model_id, op, status,
            tokens_in, tokens_out, usd_estimate, latency_ms, api_key_label
        )
        VALUES (?, ?, ?, 'openrouter', 'model-a', 'chat', 200, ?, ?, ?, ?, ?)
        """,
        (ts, request_id, project_id, tokens_in, tokens_out, usd_estimate, latency_ms, api_key_label),
    )
    conn.commit()


def test_projects_usage_rollup_sorts_and_aggregates(usage_db):
    client = TestClient(app)
    insert_usage(usage_db, "older", ts="2026-01-01T00:00:00Z", request_id="older-1", usd_estimate=1)
    insert_usage(usage_db, "recent", ts="2026-02-01T00:00:00Z", request_id="recent-1", usd_estimate=2)
    insert_usage(usage_db, "expensive", ts="2026-01-02T00:00:00Z", request_id="expensive-1", usd_estimate=50)
    insert_usage(usage_db, "token-heavy", ts="2026-01-03T00:00:00Z", request_id="token-heavy-1", tokens_in=10_000, tokens_out=5_000)
    insert_usage(usage_db, "busy", ts="2026-01-04T00:00:00Z", request_id="busy-1")
    insert_usage(usage_db, "busy", ts="2026-01-05T00:00:00Z", request_id="busy-2")

    recent = client.get("/v1/projects/usage").json()["projects"]
    assert recent[0]["project_id"] == "recent"

    by_cost = client.get("/v1/projects/usage?sort=cost").json()["projects"]
    assert by_cost[0]["project_id"] == "expensive"

    by_tokens = client.get("/v1/projects/usage?sort=tokens").json()["projects"]
    assert by_tokens[0]["project_id"] == "token-heavy"
    assert by_tokens[0]["total_tokens"] == 15_000

    by_requests = client.get("/v1/projects/usage?sort=requests").json()["projects"]
    assert by_requests[0]["project_id"] == "busy"
    assert by_requests[0]["request_count"] == 2
    assert by_requests[0]["tokens_in"] == 20
    assert by_requests[0]["tokens_out"] == 40


def test_projects_usage_rejects_unknown_sort(usage_db):
    client = TestClient(app)

    response = client.get("/v1/projects/usage?sort=unknown")

    assert response.status_code == 400


def test_usage_recent_cursor_includes_api_key_label(usage_db):
    client = TestClient(app)
    insert_usage(usage_db, "cursor-project", ts="2026-01-01T00:00:00Z", request_id="cursor-1", api_key_label="key-a")
    insert_usage(usage_db, "cursor-project", ts="2026-01-02T00:00:00Z", request_id="cursor-2", api_key_label="key-b")
    insert_usage(usage_db, "cursor-project", ts="2026-01-03T00:00:00Z", request_id="cursor-3", api_key_label="key-c")

    response = client.get("/v1/usage/recent?project_id=cursor-project&cursor=3&limit=2")

    assert response.status_code == 200
    events = response.json()["events"]
    assert [event["request_id"] for event in events] == ["cursor-2", "cursor-1"]
    assert [event["api_key_label"] for event in events] == ["key-b", "key-a"]
