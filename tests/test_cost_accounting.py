"""Verify the gateway records OpenRouter's *actual* charged cost (usage.cost),
not a static price-table estimate.

These tests are fully isolated: the OpenRouter adapter is mocked, auth/rate-limit
gates are bypassed, and ``log_usage`` is captured in-memory, so nothing touches
the real database or makes live API calls.
"""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import apps.backend.gateway.api.v1 as api_v1
import apps.backend.gateway.core.usage as core_usage
from apps.backend.gateway.main import app


@pytest.fixture()
def logged_usage(monkeypatch):
    """Bypass request gating and capture usage events instead of writing to the DB."""
    logged: list[dict] = []

    async def _noop_async(*args, **kwargs):
        return None

    monkeypatch.setattr(api_v1, "GATEWAY_PROVIDER_MODE", "live")
    monkeypatch.setattr(api_v1, "ensure_project", lambda *a, **k: None)
    monkeypatch.setattr(api_v1, "enforce_auth_headers", _noop_async)
    monkeypatch.setattr(api_v1, "check_rate_limit", lambda *a, **k: (True, 1000, 60))
    monkeypatch.setattr(
        api_v1,
        "_build_messages_with_session",
        lambda payload, pid: ([{"role": "user", "content": "hi"}], "sess_test"),
    )
    monkeypatch.setattr(api_v1, "_store_session_messages", lambda *a, **k: None)
    monkeypatch.setattr(api_v1, "validate_attachments", lambda *a, **k: None)
    # Metrics and the usage INSERT are both reached through core.usage.record_call
    # now, which is the seam both /v1 and /openai/v1 share. Patching the names
    # api_v1 used to call directly would no longer intercept anything.
    monkeypatch.setattr(core_usage, "record_metrics", lambda *a, **k: None)
    monkeypatch.setattr(core_usage, "log_usage", lambda event: logged.append(event))
    # Keep the model-id normalization out of the DB: these tests run with no
    # models table, and canonical_model_id would otherwise query it.
    monkeypatch.setattr(core_usage, "canonical_model_id", lambda m: m)
    monkeypatch.setattr(core_usage, "is_catalog_model", lambda m: True)
    return logged


def _mock_openrouter(monkeypatch, usage: dict):
    async def fake_call(*args, **kwargs):
        return {
            "status_code": 200,
            "json": {
                "choices": [{"message": {"role": "assistant", "content": "Hello there"}}],
                "usage": usage,
                "provider": "GMICloud",
            },
        }

    monkeypatch.setattr(api_v1, "call_openrouter_chat", fake_call)


def _post_chat(client: TestClient, model: str = "openrouter/deepseek/deepseek-v4-pro"):
    return client.post(
        "/v1/chat",
        json={"model": model, "messages": [{"role": "user", "content": "hi"}]},
        headers={"X-Project-Id": "test"},
    )


def test_chat_uses_openrouter_actual_cost(monkeypatch, logged_usage):
    """usage.cost from OpenRouter must be recorded verbatim, overriding any estimate."""
    _mock_openrouter(
        monkeypatch,
        {
            "prompt_tokens": 7515,
            "completion_tokens": 508,
            "cost": 0.00965,
            "prompt_tokens_details": {"audio_tokens": 0},
        },
    )
    # If this were ever consulted, it would produce a (wrong) lower estimate.
    monkeypatch.setattr(
        api_v1,
        "get_model_pricing",
        lambda mid: {"prompt_token": {"price_usd": 0.000000435}, "completion_token": {"price_usd": 0.00000087}},
    )

    resp = _post_chat(TestClient(app))
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["usd_estimate"] == pytest.approx(0.00965)
    assert body["tokens_in"] == 7515
    assert body["tokens_out"] == 508
    assert logged_usage, "a usage event should have been logged"
    assert logged_usage[0]["usd_estimate"] == pytest.approx(0.00965)


def test_explicit_zero_cost_is_not_replaced_by_an_estimate(monkeypatch, logged_usage):
    _mock_openrouter(monkeypatch, {"prompt_tokens": 1000, "completion_tokens": 100, "cost": 0})
    monkeypatch.setattr(api_v1, "get_model_pricing", lambda model: {"prompt": 1, "completion": 1})
    response = _post_chat(TestClient(app))
    assert response.status_code == 200
    assert response.json()["usd_estimate"] == 0
    assert logged_usage[0]["usd_estimate"] == 0
    assert logged_usage[0]["cost_source"] == "provider"


def test_ledger_keeps_provider_precision_when_response_rounds(monkeypatch, logged_usage):
    _mock_openrouter(monkeypatch, {"prompt_tokens": 100, "completion_tokens": 10, "cost": 0.123456789})
    response = _post_chat(TestClient(app))
    assert response.status_code == 200
    assert logged_usage[0]["usd_estimate"] == 0.123456789
    assert logged_usage[0]["cost_source"] == "provider"


def test_chat_falls_back_to_price_table_when_cost_absent(monkeypatch, logged_usage):
    """When OpenRouter omits usage.cost, fall back to the price-table estimate (no crash)."""
    _mock_openrouter(monkeypatch, {"prompt_tokens": 100, "completion_tokens": 50})
    monkeypatch.setattr(
        api_v1,
        "get_model_pricing",
        lambda mid: {"prompt_token": {"price_usd": 0.000001}, "completion_token": {"price_usd": 0.000002}},
    )

    resp = _post_chat(TestClient(app), model="openrouter/some/model")
    assert resp.status_code == 200, resp.text
    body = resp.json()

    # 100 * 1e-6 + 50 * 2e-6 = 0.0002
    assert body["usd_estimate"] == pytest.approx(0.0002)
    assert logged_usage[0]["usd_estimate"] == pytest.approx(0.0002)
