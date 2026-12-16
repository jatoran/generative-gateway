"""A project over its daily cap must be refused before anything is sent upstream.

The check after a call cannot do that: the call is already paid for by then, so
on its own it let a capped project keep spending while it received 429s.
"""

import pytest
from fastapi.testclient import TestClient

import apps.backend.gateway.api.modalities as modalities
import apps.backend.gateway.api.v1 as api_v1
from apps.backend.gateway.core.db import DB, budget_spent_today, log_usage
from apps.backend.gateway.main import app

PROJECT = "budget-test"


@pytest.fixture()
def client(monkeypatch):
    for table in ("budgets", "usage_events"):
        DB.execute(f"DELETE FROM {table} WHERE project_id = ?", (PROJECT,))
    DB.commit()
    monkeypatch.setattr(api_v1, "GATEWAY_PROVIDER_MODE", "live")
    monkeypatch.setattr(modalities, "GATEWAY_PROVIDER_MODE", "live")
    return TestClient(app)


@pytest.fixture()
def upstream(monkeypatch):
    """Count upstream calls, and answer each with a $0.40 charge."""
    calls: list[str] = []

    async def chat(model, *args, **kwargs):
        calls.append(model)
        return {"status_code": 200, "json": {
            "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost": 0.40},
        }}

    async def stream(model, *args, **kwargs):
        calls.append(model)
        yield '{"choices": [{"delta": {"content": "ok"}}]}'
        yield '{"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost": 0.40}}'

    async def other(model, *args, **kwargs):
        calls.append(model)
        return {"status_code": 200, "json": {"usage": {"cost": 0.40}}}

    monkeypatch.setattr(api_v1, "call_openrouter_chat", chat)
    monkeypatch.setattr(api_v1, "chat_stream_sse", stream)
    monkeypatch.setattr(api_v1, "call_openrouter_embeddings", other)
    monkeypatch.setattr(modalities, "call_openrouter_rerank", other)
    return calls


def set_cap(client, usd):
    body = {"project_id": PROJECT, "daily_usd_limit": usd}
    assert client.post("/v1/admin/budgets/set", json=body).status_code == 200


def spend(usd):
    log_usage({"project_id": PROJECT, "provider": "openrouter", "model_id": "m", "op": "chat",
               "status": 200, "usd_estimate": usd})


def post(client, path, body):
    return client.post(path, json=body, headers={"X-Project-Id": PROJECT})


CHAT = {"model": "vendor/model", "messages": [{"role": "user", "content": "hi"}]}


@pytest.mark.parametrize("path, body", [
    ("/v1/chat", CHAT),
    ("/v1/chat", {**CHAT, "stream": True}),
    ("/v1/complete", {"model": "vendor/model", "prompt": "hi"}),
    ("/v1/embeddings", {"model": "vendor/embed", "input": ["hi"]}),
    ("/v1/rerank", {"model": "vendor/rerank", "query": "q", "documents": ["a"]}),
])
def test_over_the_cap_nothing_is_sent_upstream(client, upstream, path, body):
    set_cap(client, 1.0)
    spend(1.0)
    response = post(client, path, body)
    assert response.status_code == 429
    assert "Budget exceeded" in response.text
    assert upstream == []


def test_streamed_calls_count_toward_the_cap(client, upstream):
    set_cap(client, 0.50)
    streamed = {**CHAT, "stream": True}
    assert post(client, "/v1/chat", streamed).status_code == 200
    assert post(client, "/v1/chat", streamed).status_code == 200
    assert post(client, "/v1/chat", streamed).status_code == 429
    assert len(upstream) == 2, "the call that crosses the cap goes out, the next one does not"


def test_a_project_without_a_cap_is_never_refused(client, upstream):
    spend(1000.0)
    assert budget_spent_today(PROJECT, "openrouter") == (None, 0.0)
    assert post(client, "/v1/chat", CHAT).status_code == 200


def test_a_cap_of_zero_means_no_cap(client, upstream):
    set_cap(client, 0)
    spend(5.0)
    assert post(client, "/v1/chat", CHAT).status_code == 200
