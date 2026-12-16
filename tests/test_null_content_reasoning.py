"""Regression tests for reasoning replies that carry no visible content.

A reasoning-capable model whose reasoning phase consumes the entire output
budget returns ``{"content": null, "reasoning": "..."}`` with
finish_reason "length". That is a legitimate provider response, but the
gateway used to:

  1. read it with ``message.get("content", "")`` - which does not catch an
     explicit null - and then INSERT None into session_messages.content
     (NOT NULL), producing a 500 "internal" after the caller had already
     been billed for the round trip; and
  2. report no truncation at all, so a caller that survived had no way to
     tell "budget ran out mid-thought" from "the model had nothing to say".

These tests pin both behaviours. The OpenRouter adapter is mocked and the
session store is redirected to an in-memory SQLite database, so nothing
touches the real genai.db or makes live API calls.
"""
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import apps.backend.gateway.api.v1 as api_v1
import apps.backend.gateway.core.db as db_module
import apps.backend.gateway.core.usage as core_usage
from apps.backend.gateway.main import app


# --- The exact upstream payload that used to crash the gateway ----------------

REASONING_ONLY_RESPONSE = {
    "choices": [
        {
            "finish_reason": "length",
            "message": {
                "role": "assistant",
                "content": None,  # explicit null, not a missing key
                "reasoning": "Let me think about rooks on a chessboard. Each row must",
            },
        }
    ],
    "usage": {
        "prompt_tokens": 31,
        "completion_tokens": 64,
        "completion_tokens_details": {"reasoning_tokens": 64},
        "cost": 0.00012,
    },
}


@pytest.fixture()
def gated(monkeypatch):
    """Bypass auth/rate-limit gating and capture usage events."""
    logged: list[dict] = []

    async def _noop_async(*args, **kwargs):
        return None

    monkeypatch.setattr(api_v1, "GATEWAY_PROVIDER_MODE", "live")
    monkeypatch.setattr(api_v1, "ensure_project", lambda *a, **k: None)
    monkeypatch.setattr(api_v1, "enforce_auth_headers", _noop_async)
    monkeypatch.setattr(api_v1, "check_rate_limit", lambda *a, **k: (True, 1000, 60))
    monkeypatch.setattr(api_v1, "validate_attachments", lambda *a, **k: None)
    monkeypatch.setattr(api_v1, "get_model_pricing", lambda mid: {})
    # Metrics and the usage INSERT now both go through core.usage.record_call,
    # the seam shared by /v1 and /openai/v1.
    monkeypatch.setattr(core_usage, "record_metrics", lambda *a, **k: None)
    monkeypatch.setattr(core_usage, "log_usage", lambda event: logged.append(event))
    monkeypatch.setattr(core_usage, "canonical_model_id", lambda m: m)
    monkeypatch.setattr(core_usage, "is_catalog_model", lambda m: True)
    return logged


@pytest.fixture()
def session_db(monkeypatch):
    """Point the whole DB layer at a fresh in-memory database.

    init_db() builds the real production schema, so session_messages keeps its
    NOT NULL content column - the exact constraint the original bug tripped
    over. Nothing here touches genai.db.
    """
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    monkeypatch.setattr(db_module, "DB", conn)
    db_module.init_db()

    # Sanity: the constraint under test must actually be present.
    ddl = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'session_messages'"
    ).fetchone()["sql"]
    assert "content TEXT NOT NULL" in ddl

    return conn


def _mock_openrouter(monkeypatch, response: dict, status: int = 200):
    async def fake_call(*args, **kwargs):
        return {"status_code": status, "json": response}

    monkeypatch.setattr(api_v1, "call_openrouter_chat", fake_call)


def _post_chat(client: TestClient, **overrides):
    body = {
        "model": "deepseek/deepseek-v4-pro",
        "messages": [{"role": "user", "content": "Reason step by step, then answer."}],
        "temperature": 0.1,
        "max_output_tokens": 64,
    }
    body.update(overrides)
    return client.post("/v1/chat", json=body, headers={"X-Project-Id": "repro"})


# --- Unit level ---------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, ""),
        ("hello", "hello"),
        ([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}], "ab"),
        (["a", "b"], "ab"),
    ],
)
def test_coerce_provider_text(value, expected):
    assert api_v1._coerce_provider_text(value) == expected


def test_classify_reasoning_only_reply():
    truncated, reason = api_v1._classify_truncation(
        "length", "", "thinking...", tokens_out=64, reasoning_tokens=64
    )
    assert truncated is True
    assert reason == "reasoning_budget_exhausted"


def test_classify_reasoning_only_without_finish_reason():
    """Some providers omit finish_reason; reasoning + no content still means truncated."""
    truncated, reason = api_v1._classify_truncation(
        None, "", "thinking...", tokens_out=64, reasoning_tokens=64
    )
    assert (truncated, reason) == (True, "reasoning_budget_exhausted")


def test_classify_length_with_content_is_plain_truncation():
    truncated, reason = api_v1._classify_truncation(
        "length", "partial answer", "some reasoning", tokens_out=64, reasoning_tokens=32
    )
    assert (truncated, reason) == (True, "max_output_tokens")


def test_classify_complete_reply_is_not_truncated():
    truncated, reason = api_v1._classify_truncation(
        "stop", "full answer", "some reasoning", tokens_out=200, reasoning_tokens=120
    )
    assert (truncated, reason) == (False, None)


def test_add_session_message_accepts_null_content(session_db):
    """The INSERT that used to raise IntegrityError must now succeed."""
    db_module.create_session("sess_x", "repro", "deepseek/deepseek-v4-pro", None)
    msg_id = db_module.add_session_message("sess_x", "assistant", None, reasoning="thought")
    assert msg_id > 0

    stored = db_module.get_session_messages("sess_x")
    assert len(stored) == 1
    assert stored[0]["content"] == ""
    assert stored[0]["reasoning"] == "thought"


# --- Endpoint level -----------------------------------------------------------


def test_null_content_returns_200_not_500(monkeypatch, gated, session_db):
    """The reported repro: reasoning ate the budget, content is null."""
    _mock_openrouter(monkeypatch, REASONING_ONLY_RESPONSE)

    resp = _post_chat(TestClient(app))
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["output"]["content"] == ""
    assert body["output"]["reasoning"].startswith("Let me think")
    assert body["output"]["finish_reason"] == "length"
    assert body["truncated"] is True
    assert body["truncation_reason"] == "reasoning_budget_exhausted"


def test_null_content_is_still_billed_and_logged(monkeypatch, gated, session_db):
    """The round trip was paid for, so it must appear in usage - not vanish in a 500."""
    _mock_openrouter(monkeypatch, REASONING_ONLY_RESPONSE)

    resp = _post_chat(TestClient(app))
    assert resp.status_code == 200

    assert resp.json()["usd_estimate"] == pytest.approx(0.00012)
    assert gated, "a usage event must be logged for a billed call"
    assert gated[0]["usd_estimate"] == pytest.approx(0.00012)
    assert gated[0]["tokens_out"] == 64


def test_null_content_assistant_turn_is_persisted(monkeypatch, gated, session_db):
    """The turn must land in session_messages, not be silently dropped."""
    _mock_openrouter(monkeypatch, REASONING_ONLY_RESPONSE)

    resp = _post_chat(TestClient(app))
    session_id = resp.json()["session_id"]

    stored = db_module.get_session_messages(session_id)
    roles = [m["role"] for m in stored]
    assert roles == ["user", "assistant"]
    assert stored[1]["content"] == ""
    assert stored[1]["reasoning"].startswith("Let me think")


def test_empty_assistant_turn_is_not_replayed_as_history(monkeypatch, gated, session_db):
    """Providers reject empty assistant content, so skip those turns on the next call."""
    db_module.create_session("sess_hist", "repro", "deepseek/deepseek-v4-pro", None)
    db_module.add_session_message("sess_hist", "user", "first question")
    db_module.add_session_message("sess_hist", "assistant", "", reasoning="thought only")

    class _Payload:
        session_id = "sess_hist"
        system_prompt = None
        messages = []

    msgs, session_id = api_v1._build_messages_with_session(_Payload(), "repro")
    assert session_id == "sess_hist"
    assert msgs == [{"role": "user", "content": "first question"}]


def test_json_schema_request_with_null_content_returns_200(monkeypatch, gated, session_db):
    """Structured-output callers get an empty string plus a truncation flag, not a 500.

    This is the same root cause behind 'Failed to parse structured output as
    JSON' on the caller side: the reasoning phase consumed the budget, so no
    JSON was ever emitted.
    """
    _mock_openrouter(monkeypatch, REASONING_ONLY_RESPONSE)

    resp = _post_chat(
        TestClient(app),
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "answer",
                "schema": {"type": "object", "properties": {"count": {"type": "integer"}}},
            },
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["output"]["content"] == ""
    assert body["truncation_reason"] == "reasoning_budget_exhausted"


# --- Control cases: normal replies must be unaffected --------------------------


def test_normal_reply_is_not_flagged_truncated(monkeypatch, gated, session_db):
    """Reasoning plus content within budget - the max_output_tokens=4096 control."""
    _mock_openrouter(
        monkeypatch,
        {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": "There are 8! = 40320 ways.",
                        "reasoning": "Each rook occupies a distinct row and column...",
                    },
                }
            ],
            "usage": {
                "prompt_tokens": 31,
                "completion_tokens": 712,
                "completion_tokens_details": {"reasoning_tokens": 500},
                "cost": 0.0009,
            },
        },
    )

    resp = _post_chat(TestClient(app), max_output_tokens=4096)
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["output"]["content"] == "There are 8! = 40320 ways."
    assert body["truncated"] is False
    assert body["truncation_reason"] is None


def test_non_reasoning_model_small_budget_is_unaffected(monkeypatch, gated, session_db):
    """The openai/gpt-4o-mini control: content always present, no reasoning."""
    _mock_openrouter(
        monkeypatch,
        {
            "choices": [
                {"finish_reason": "stop", "message": {"role": "assistant", "content": "40320"}}
            ],
            "usage": {"prompt_tokens": 31, "completion_tokens": 4, "cost": 0.0000012},
        },
    )

    resp = _post_chat(TestClient(app), model="openai/gpt-4o-mini")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["output"]["content"] == "40320"
    assert body["truncated"] is False


def test_complete_endpoint_survives_null_content(monkeypatch, gated, session_db):
    """/v1/complete had the same .get('content', '') bug; output_text is typed str."""
    _mock_openrouter(monkeypatch, REASONING_ONLY_RESPONSE)

    resp = TestClient(app).post(
        "/v1/complete",
        json={"model": "deepseek/deepseek-v4-pro", "prompt": "Reason then answer.", "max_output_tokens": 64},
        headers={"X-Project-Id": "repro"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["output_text"] == ""
    assert body["truncated"] is True
    assert body["truncation_reason"] == "reasoning_budget_exhausted"
