"""Verify the /openai/v1 compat route forwards bodies without modelling them.

The whole value of this route is a negative property: that nothing between the
client and OpenRouter inspects, validates, or rewrites the request. That is hard
to assert by reading the code and easy to break by accident, so these tests
capture the body the adapter was handed and assert on it directly.

Fully isolated: the adapter is mocked, so no live calls and no real database.
"""
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import apps.backend.gateway.api.compat as compat
import apps.backend.gateway.core.usage as core_usage
from apps.backend.gateway.main import app


PROJECT = "demo-app"
KEY = "gw-test-key-abcdef123456"


@pytest.fixture()
def gated(monkeypatch):
    """Resolve auth to a fixed project and capture usage rows in memory."""
    logged: list[dict] = []

    monkeypatch.setattr(compat, "GATEWAY_PROVIDER_MODE", "live")
    monkeypatch.setattr(
        compat,
        "resolve_project_by_api_key",
        lambda bearer: PROJECT if bearer and KEY in bearer else None,
    )
    monkeypatch.setattr(compat, "check_rate_limit", lambda *a, **k: (True, 1000, 60))
    monkeypatch.setattr(core_usage, "record_metrics", lambda *a, **k: None)
    monkeypatch.setattr(core_usage, "log_usage", lambda event: logged.append(event))
    monkeypatch.setattr(core_usage, "canonical_model_id", lambda m: f"openrouter/{m}")
    monkeypatch.setattr(core_usage, "is_catalog_model", lambda m: True)
    return logged


def _mock_upstream(monkeypatch, *, status=200, payload=None, headers=None):
    """Capture the body handed to the adapter and return a canned response."""
    seen: dict = {}

    async def fake_proxy(body, api_key=None):
        seen["body"] = body
        seen["api_key"] = api_key
        blob = json.dumps(
            payload
            if payload is not None
            else {
                "id": "gen-abc123",
                "provider": "DeepInfra",
                "model": "deepseek/deepseek-v4-flash",
                "choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 4, "cost": 0.00012},
            }
        ).encode("utf-8")
        return status, blob, headers or {"content-type": "application/json"}

    monkeypatch.setattr(compat, "proxy_chat", fake_proxy)
    return seen


def _post(client, body, key=KEY):
    return client.post(
        "/openai/v1/chat/completions",
        json=body,
        headers={"Authorization": f"Bearer {key}"},
    )


# ── The passthrough property ────────────────────────────────────────────────


def test_tool_loop_turns_survive_verbatim(gated, monkeypatch):
    """The blocker-A regression: native /v1 drops these, compat must not.

    An assistant turn with content: null and tool_calls, followed by a tool
    result carrying tool_call_id. On /v1/chat the first is a 422 and the second
    silently loses its tool_call_id.
    """
    seen = _mock_upstream(monkeypatch)
    messages = [
        {"role": "user", "content": "weather in Denver?"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": '{"city":"Denver"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "17C, clear"},
    ]
    with TestClient(app) as client:
        resp = _post(client, {"model": "deepseek/deepseek-v4-flash", "messages": messages})

    assert resp.status_code == 200, resp.text
    sent = seen["body"]["messages"]
    assert sent == messages, "messages must reach the adapter byte-identical"
    assert sent[1]["content"] is None
    assert sent[1]["tool_calls"][0]["id"] == "call_1"
    assert sent[2]["tool_call_id"] == "call_1"


def test_cache_control_and_provider_block_survive(gated, monkeypatch):
    seen = _mock_upstream(monkeypatch)
    body = {
        "model": "anthropic/claude-sonnet-4",
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "long prefix", "cache_control": {"type": "ephemeral"}},
                    {"type": "text", "text": "question"},
                ],
            }
        ],
        "provider": {"require_parameters": True, "allow_fallbacks": True},
        "session_id": "sticky-key-1",
    }
    with TestClient(app) as client:
        assert _post(client, body).status_code == 200

    sent = seen["body"]
    assert sent["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert sent["provider"] == {"require_parameters": True, "allow_fallbacks": True}
    assert sent["session_id"] == "sticky-key-1"


def test_no_temperature_injection(gated, monkeypatch):
    """The native route defaults temperature to 0.2; this one must not."""
    seen = _mock_upstream(monkeypatch)
    with TestClient(app) as client:
        assert _post(client, {"model": "m", "messages": [{"role": "user", "content": "x"}]}).status_code == 200
    assert "temperature" not in seen["body"]


def test_usage_include_injected_only_on_omission(gated, monkeypatch):
    seen = _mock_upstream(monkeypatch)
    base = {"model": "m", "messages": [{"role": "user", "content": "x"}]}

    with TestClient(app) as client:
        _post(client, dict(base))
        assert seen["body"]["usage"] == {"include": True}, "injected when absent"

        _post(client, dict(base, usage={"include": False}))
        assert seen["body"]["usage"] == {"include": False}, "explicit false is respected"

        _post(client, dict(base, usage={"include": True, "extra": 1}))
        assert seen["body"]["usage"] == {"include": True, "extra": 1}, "caller's object untouched"


# ── Errors ─────────────────────────────────────────────────────────────────


def test_upstream_400_passes_through_verbatim(gated, monkeypatch):
    upstream_body = {
        "error": {
            "message": "response_format.json_schema.schema: 'required' is missing key 'city'",
            "code": 400,
            "metadata": {"provider_name": "OpenAI", "raw": "invalid schema"},
        }
    }
    _mock_upstream(monkeypatch, status=400, payload=upstream_body)
    with TestClient(app) as client:
        resp = _post(client, {"model": "m", "messages": [{"role": "user", "content": "x"}]})

    assert resp.status_code == 400, "must not be collapsed to 502"
    assert resp.json() == upstream_body, "body must be relayed unchanged"
    assert "routing" not in resp.json(), "must not be wrapped in the gateway envelope"


def test_retry_after_is_relayed(gated, monkeypatch):
    _mock_upstream(
        monkeypatch,
        status=429,
        payload={"error": {"message": "rate limited"}},
        headers={"content-type": "application/json", "retry-after": "42"},
    )
    with TestClient(app) as client:
        resp = _post(client, {"model": "m", "messages": [{"role": "user", "content": "x"}]})
    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "42"


def test_hop_by_hop_headers_are_not_relayed(gated, monkeypatch):
    """Relaying Content-Encoding beside a decompressed body breaks clients."""
    _mock_upstream(
        monkeypatch,
        headers={"content-type": "application/json", "content-encoding": "gzip", "connection": "keep-alive"},
    )
    with TestClient(app) as client:
        resp = _post(client, {"model": "m", "messages": [{"role": "user", "content": "x"}]})
    assert resp.status_code == 200
    assert "content-encoding" not in {k.lower() for k in resp.headers}


def test_transport_failure_is_504_with_a_usage_row(gated, monkeypatch):
    async def boom(body, api_key=None):
        raise TimeoutError("read timeout")

    monkeypatch.setattr(compat, "proxy_chat", boom)
    with TestClient(app) as client:
        resp = _post(client, {"model": "m", "messages": [{"role": "user", "content": "x"}]})

    assert resp.status_code == 504, "not a bare 500"
    assert resp.json()["error"]["type"] == "api_error"
    assert len(gated) == 1 and gated[0]["status"] == 504


# ── Auth ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-key"}])
def test_missing_or_unknown_key_is_401(gated, monkeypatch, headers):
    _mock_upstream(monkeypatch)
    with TestClient(app) as client:
        resp = client.post(
            "/openai/v1/chat/completions",
            json={"model": "m", "messages": [{"role": "user", "content": "x"}]},
            headers=headers,
        )
    assert resp.status_code == 401
    assert resp.json()["error"]["type"] == "authentication_error", "OpenAI-shaped, not the gateway envelope"


def test_client_bearer_is_never_forwarded_upstream(gated, monkeypatch):
    seen = _mock_upstream(monkeypatch)
    with TestClient(app) as client:
        _post(client, {"model": "m", "messages": [{"role": "user", "content": "x"}]})
    assert seen["api_key"] is None, "adapter must fall back to the server-side key"
    assert KEY not in json.dumps(seen["body"])


# ── Billing key ────────────────────────────────────────────────────────────


PROVIDER_KEY = "sk-or-dummy-key-abcd"


def test_provider_key_header_pays_for_the_call(gated, monkeypatch):
    seen = _mock_upstream(monkeypatch)
    with TestClient(app) as client:
        resp = client.post(
            "/openai/v1/chat/completions",
            json={"model": "m", "messages": [{"role": "user", "content": "x"}]},
            headers={"Authorization": f"Bearer {KEY}", "X-Provider-Api-Key": PROVIDER_KEY},
        )
    assert resp.status_code == 200
    assert seen["api_key"] == PROVIDER_KEY, "the caller's key, not the server-side one"
    assert PROVIDER_KEY not in json.dumps(seen["body"]), "the header is consumed, never put in the body"
    assert gated[0]["api_key_label"] == "sk-or...abcd"


def test_without_provider_key_the_ledger_says_default(gated, monkeypatch):
    _mock_upstream(monkeypatch)
    with TestClient(app) as client:
        _post(client, {"model": "m", "messages": [{"role": "user", "content": "x"}]})
    assert gated[0]["api_key_label"] == "default"


def test_blank_provider_key_falls_back_to_the_server_key(gated, monkeypatch):
    seen = _mock_upstream(monkeypatch)
    with TestClient(app) as client:
        client.post(
            "/openai/v1/chat/completions",
            json={"model": "m", "messages": [{"role": "user", "content": "x"}]},
            headers={"Authorization": f"Bearer {KEY}", "X-Provider-Api-Key": "   "},
        )
    assert seen["api_key"] is None
    assert gated[0]["api_key_label"] == "default"


def test_stream_uses_the_provider_key_and_labels_the_row(gated, monkeypatch):
    seen: dict = {}

    async def fake_stream(body, api_key=None):
        seen["api_key"] = api_key
        yield 200, b"", {"content-type": "text/event-stream"}
        yield 200, b'data: {"id":"gen-k","model":"m","usage":{"prompt_tokens":1,"completion_tokens":1}}\n\n', {}

    monkeypatch.setattr(compat, "proxy_chat_stream", fake_stream)
    with TestClient(app) as client:
        resp = client.post(
            "/openai/v1/chat/completions",
            json={"model": "m", "messages": [{"role": "user", "content": "x"}], "stream": True},
            headers={"Authorization": f"Bearer {KEY}", "X-Provider-Api-Key": PROVIDER_KEY},
        )
        resp.content
    assert seen["api_key"] == PROVIDER_KEY
    assert gated[0]["api_key_label"] == "sk-or...abcd"


def test_transport_failure_row_names_the_paying_key(gated, monkeypatch):
    async def boom(body, api_key=None):
        raise TimeoutError("upstream hung")

    monkeypatch.setattr(compat, "proxy_chat", boom)
    with TestClient(app) as client:
        resp = client.post(
            "/openai/v1/chat/completions",
            json={"model": "m", "messages": [{"role": "user", "content": "x"}]},
            headers={"Authorization": f"Bearer {KEY}", "X-Provider-Api-Key": PROVIDER_KEY},
        )
    assert resp.status_code == 504
    assert gated[0]["api_key_label"] == "sk-or...abcd"


# ── The ledger ─────────────────────────────────────────────────────────────


def test_usage_row_carries_cache_and_upstream_identity(gated, monkeypatch):
    _mock_upstream(
        monkeypatch,
        payload={
            "id": "gen-xyz789",
            "provider": "Novita",
            "model": "deepseek/deepseek-v4-flash",
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {
                "prompt_tokens": 8000,
                "completion_tokens": 120,
                "cost": 0.0042,
                "cache_discount": -0.0011,
                "prompt_tokens_details": {"cached_tokens": 7000, "cache_write_tokens": 900},
            },
        },
    )
    with TestClient(app) as client:
        assert _post(client, {"model": "deepseek/deepseek-v4-flash", "messages": [{"role": "user", "content": "x"}]}).status_code == 200

    assert len(gated) == 1
    row = gated[0]
    assert row["project_id"] == PROJECT
    assert row["op"] == "chat", "same op as native rows, so rollups do not fragment"
    assert row["tags"] == {"route": "openai_compat"}
    assert row["tokens_in"] == 8000 and row["tokens_out"] == 120
    assert row["cached_tokens"] == 7000
    assert row["cache_write_tokens"] == 900
    assert row["cache_discount_usd"] == pytest.approx(-0.0011)
    assert row["usd_estimate"] == pytest.approx(0.0042)
    assert row["upstream_generation_id"] == "gen-xyz789"
    assert row["upstream_provider"] == "Novita"
    # Prefixed catalog spelling, so per-model rollups line up with /v1 rows even
    # though the caller sent (and OpenRouter received) the bare slug.
    assert row["model_id"] == "openrouter/deepseek/deepseek-v4-flash"


# ── Streaming ──────────────────────────────────────────────────────────────


def test_stream_relays_bytes_and_logs_final_usage(gated, monkeypatch):
    chunks = [
        b'data: {"id":"gen-s1","provider":"Together","choices":[{"delta":{"content":"He"}}]}\n\n',
        b'data: {"id":"gen-s1","choices":[{"delta":{"content":"llo"}}]}\n\n',
        # Split across a chunk boundary on purpose: the scanner reassembles
        # lines rather than assuming SSE events arrive whole.
        b'data: {"id":"gen-s1","model":"m","usage":{"prompt_tokens":5,"completion',
        b'_tokens":2,"cost":0.001,"prompt_tokens_details":{"cached_tokens":4}}}\n\n',
        b"data: [DONE]\n\n",
    ]

    async def fake_stream(body, api_key=None):
        yield 200, b"", {"content-type": "text/event-stream"}
        for c in chunks:
            yield 200, c, {}

    monkeypatch.setattr(compat, "proxy_chat_stream", fake_stream)
    with TestClient(app) as client:
        resp = client.post(
            "/openai/v1/chat/completions",
            json={"model": "m", "messages": [{"role": "user", "content": "x"}], "stream": True},
            headers={"Authorization": f"Bearer {KEY}"},
        )
        raw = resp.content

    assert resp.status_code == 200
    assert raw == b"".join(chunks), "SSE bytes must be forwarded unchanged, [DONE] included"
    assert len(gated) == 1
    row = gated[0]
    assert row["tokens_in"] == 5 and row["tokens_out"] == 2
    assert row["cached_tokens"] == 4
    assert row["usd_estimate"] == pytest.approx(0.001)
    assert row["upstream_generation_id"] == "gen-s1"
    assert row["upstream_provider"] == "Together"


def test_stream_error_is_a_real_status_not_an_empty_stream(gated, monkeypatch):
    async def fake_stream(body, api_key=None):
        yield 400, b'{"error":{"message":"bad schema"}}', {"content-type": "application/json"}

    monkeypatch.setattr(compat, "proxy_chat_stream", fake_stream)
    with TestClient(app) as client:
        resp = client.post(
            "/openai/v1/chat/completions",
            json={"model": "m", "messages": [{"role": "user", "content": "x"}], "stream": True},
            headers={"Authorization": f"Bearer {KEY}"},
        )
    assert resp.status_code == 400
    assert resp.json() == {"error": {"message": "bad schema"}}


# ── Catalog id derivation ──────────────────────────────────────────────────


def test_bare_model_id_is_unique_per_catalog_row():
    """Ids must come from the primary key, not from canonical_slug.

    canonical_slug is not unique: OpenRouter reports the same slug for a
    model's variants and for an alias and its dated snapshot. Deriving ids from
    it collapsed 117 ids into duplicates and hid every stable alias behind a
    dated snapshot.
    """
    rows = [
        ("openrouter/anthropic/claude-sonnet-4.5", "anthropic/claude-4.5-sonnet-20250929"),
        ("openrouter/anthropic/claude-sonnet-4.5:batch", "anthropic/claude-4.5-sonnet-20250929"),
        ("openrouter/anthropic/claude-4.5-sonnet-20250929", "anthropic/claude-4.5-sonnet-20250929"),
        ("openrouter/openai/gpt-5-nano", "openai/gpt-5-nano-2025-08-07"),
        ("openrouter/openai/gpt-5-nano-2025-08-07", "openai/gpt-5-nano-2025-08-07"),
    ]
    ids = [compat._bare_model_id(mid, slug) for mid, slug in rows]
    assert ids == [
        "anthropic/claude-sonnet-4.5",
        "anthropic/claude-sonnet-4.5:batch",
        "anthropic/claude-4.5-sonnet-20250929",
        "openai/gpt-5-nano",
        "openai/gpt-5-nano-2025-08-07",
    ]
    assert len(set(ids)) == len(ids), "primary-key-derived ids cannot collide"


def test_openrouter_vendor_namespace_is_not_stripped():
    """openrouter/auto's upstream id already starts with openrouter/, so the
    sync's prefixing was a no-op and stripping would corrupt it to 'auto'."""
    for mid in ["openrouter/auto", "openrouter/free", "openrouter/aurora-alpha"]:
        assert compat._bare_model_id(mid, mid) == mid


def test_models_endpoint_dedupes_by_id(gated, monkeypatch):
    class FakeRow(dict):
        def __getitem__(self, k):
            return self.get(k)

    def row(model_id, slug):
        return FakeRow(model_id=model_id, canonical_slug=slug, display_name=None, created=None,
                       description=None, context_window=1, pricing_current_json="{}",
                       architecture_json="{}", top_provider_json="{}",
                       per_request_limits_json=None, supported_parameters_json="[]",
                       reasoning_json=None)

    fake = [
        row("openrouter/a/one", "a/one-dated"),
        row("openrouter/a/one", "a/one-dated"),   # same PK twice, defensively
        row("openrouter/a/two", "a/one-dated"),   # shares a slug with the above
    ]

    class FakeCur:
        def fetchall(self):
            return fake

    class FakeDB:
        def execute(self, *a, **k):
            return FakeCur()

    # Patch the module-level name; sqlite3.Connection.execute is read-only.
    monkeypatch.setattr(compat, "DB", FakeDB())
    with TestClient(app) as client:
        resp = client.get("/openai/v1/models", headers={"Authorization": f"Bearer {KEY}"})

    data = resp.json()["data"]
    ids = [e["id"] for e in data]
    assert ids == ["a/one", "a/two"], ids
    assert len(set(ids)) == len(ids)
