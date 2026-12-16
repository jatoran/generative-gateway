"""Credit balances across multiple upstream accounts.

The interesting cases here all produce a plausible wrong number rather than an
error, which is why they are tested rather than eyeballed: a key limit mistaken
for a balance, two keys on one account summed into headroom that does not exist,
and one bad key blanking the panel for the others.
"""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import apps.backend.gateway.core.accounts as accounts
import apps.backend.gateway.core.config as config
import apps.backend.gateway.admin.admin_api as admin_api
from apps.backend.gateway.main import app


def _credits(total=385.0, usage=376.119544628):
    return {"status_code": 200, "json": {"data": {"total_credits": total, "total_usage": usage}}}


def _keyinfo(**over):
    data = {
        "label": "sk-or-v1-aaa...111",
        "limit": None,
        "limit_remaining": None,
        "usage": 203.775692839,
        "usage_daily": 4.797773715,
        "usage_weekly": 13.551994935,
        "usage_monthly": 29.617093229,
        "byok_usage": 1.85806735,
        "is_free_tier": False,
        "expires_at": None,
        "creator_user_id": "user_AAA",
    }
    data.update(over)
    return {"status_code": 200, "json": {"data": data}}


@pytest.fixture(autouse=True)
def _clear_cache(monkeypatch):
    accounts._CACHE["payload"] = None
    accounts._CACHE["fetched_at"] = 0.0
    monkeypatch.setattr(admin_api, "GATEWAY_PROVIDER_MODE", "live")
    yield
    accounts._CACHE["payload"] = None
    accounts._CACHE["fetched_at"] = 0.0


def _wire(monkeypatch, accts, credits_by_key, key_by_key):
    monkeypatch.setattr(accounts, "provider_accounts", lambda provider="openrouter": accts)

    async def fake_credits(key):
        res = credits_by_key[key]
        if isinstance(res, Exception):
            raise res
        return res

    async def fake_key(key):
        res = key_by_key[key]
        if isinstance(res, Exception):
            raise res
        return res

    monkeypatch.setattr(accounts, "fetch_openrouter_credits", fake_credits)
    monkeypatch.setattr(accounts, "fetch_openrouter_key_info", fake_key)


def _get(refresh=False):
    with TestClient(app) as client:
        return client.get(f"/v1/admin/provider/accounts?refresh={'true' if refresh else 'false'}").json()


# ── Env / catalog resolution ────────────────────────────────────────────────


def _isolate_env(monkeypatch):
    """Drop every ambient OPENROUTER_API_KEY* var.

    config.py calls load_dotenv() at import, so a real key sitting in the
    developer's or the server's .env otherwise leaks into these assertions and
    the account list depends on who is running the tests.
    """
    import os
    for var in [v for v in os.environ if v.startswith("OPENROUTER_API_KEY")]:
        monkeypatch.delenv(var, raising=False)


def test_second_key_is_discovered_from_env_with_no_config_edit(monkeypatch):
    _isolate_env(monkeypatch)
    monkeypatch.setattr(config, "_PROVIDER_CATALOG", {"openrouter": {}})
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-aaa")
    monkeypatch.setenv("OPENROUTER_API_KEY_WORK", "sk-or-v1-bbb")
    got = config.provider_accounts("openrouter")
    assert [(a["name"], a["api_key"]) for a in got] == [
        ("default", "sk-or-v1-aaa"),
        ("work", "sk-or-v1-bbb"),
    ]


def test_catalog_plans_can_name_an_account(monkeypatch):
    _isolate_env(monkeypatch)
    monkeypatch.setattr(config, "_PROVIDER_CATALOG", {
        "openrouter": {"plans": {"personal": {"env_keys": {"api_key": "OPENROUTER_API_KEY_P"}}}}
    })
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-aaa")
    monkeypatch.setenv("OPENROUTER_API_KEY_P", "sk-or-v1-ccc")
    names = [a["name"] for a in config.provider_accounts("openrouter")]
    assert "personal" in names and "default" in names


def test_the_same_key_configured_twice_renders_once(monkeypatch):
    _isolate_env(monkeypatch)
    monkeypatch.setattr(config, "_PROVIDER_CATALOG", {
        "openrouter": {"plans": {"alias": {"env_keys": {"api_key": "OPENROUTER_API_KEY"}}}}
    })
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-aaa")
    assert len(config.provider_accounts("openrouter")) == 1


# ── The numbers ────────────────────────────────────────────────────────────


def test_single_account_balance(monkeypatch):
    _wire(monkeypatch,
          [{"name": "default", "env_var": "OPENROUTER_API_KEY", "api_key": "k1", "source": "env"}],
          {"k1": _credits()}, {"k1": _keyinfo()})
    body = _get()
    a = body["accounts"][0]
    assert a["balance_usd"] == pytest.approx(8.880455372)
    assert a["effective_remaining_usd"] == pytest.approx(8.880455372)
    assert a["usage_daily_usd"] == pytest.approx(4.797773715)
    assert a["label"] == "sk-or-v1-aaa...111"
    assert body["totals"]["balance_usd"] == pytest.approx(8.880455372)


def test_key_limit_binds_before_the_account_balance(monkeypatch):
    """An uncapped key can spend the whole balance; a capped one cannot.
    Showing only the balance would overstate headroom by $8.88 - $2.50."""
    _wire(monkeypatch,
          [{"name": "default", "env_var": "OPENROUTER_API_KEY", "api_key": "k1", "source": "env"}],
          {"k1": _credits()}, {"k1": _keyinfo(limit=50.0, limit_remaining=2.5)})
    a = _get()["accounts"][0]
    assert a["balance_usd"] == pytest.approx(8.880455372)
    assert a["key_limit_remaining_usd"] == pytest.approx(2.5)
    assert a["effective_remaining_usd"] == pytest.approx(2.5)


def test_two_accounts_sum_and_segment(monkeypatch):
    _wire(monkeypatch,
          [{"name": "default", "env_var": "OPENROUTER_API_KEY", "api_key": "k1", "source": "env"},
           {"name": "work", "env_var": "OPENROUTER_API_KEY_WORK", "api_key": "k2", "source": "env"}],
          {"k1": _credits(385.0, 376.119544628), "k2": _credits(100.0, 20.0)},
          {"k1": _keyinfo(creator_user_id="user_AAA"),
           "k2": _keyinfo(creator_user_id="user_BBB", label="sk-or-v1-bbb...222", usage_daily=1.5)})
    body = _get()
    by = {a["name"]: a for a in body["accounts"]}
    assert by["default"]["effective_remaining_usd"] == pytest.approx(8.880455372)
    assert by["work"]["effective_remaining_usd"] == pytest.approx(80.0)
    assert body["totals"]["balance_usd"] == pytest.approx(88.880455372)
    assert body["totals"]["usage_daily_usd"] == pytest.approx(6.297773715)
    assert by["default"]["account_group"] != by["work"]["account_group"]


def test_two_keys_on_one_account_are_not_double_counted(monkeypatch):
    """Summing a shared pool twice invents headroom that does not exist."""
    _wire(monkeypatch,
          [{"name": "default", "env_var": "OPENROUTER_API_KEY", "api_key": "k1", "source": "env"},
           {"name": "second", "env_var": "OPENROUTER_API_KEY_SECOND", "api_key": "k2", "source": "env"}],
          {"k1": _credits(385.0, 376.119544628), "k2": _credits(385.0, 376.119544628)},
          {"k1": _keyinfo(creator_user_id="user_SAME"),
           "k2": _keyinfo(creator_user_id="user_SAME", usage_daily=2.0)})
    body = _get()
    assert body["totals"]["balance_usd"] == pytest.approx(8.880455372), "counted once, not twice"
    assert body["totals"]["distinct_accounts"] == 1
    assert any("same OpenRouter account" in w for w in body["warnings"])
    # Per-key daily spend still sums: they are different keys on one account.
    assert body["totals"]["usage_daily_usd"] == pytest.approx(6.797773715)


def test_raw_creator_user_id_is_never_exposed(monkeypatch):
    """This endpoint is on the unauthenticated admin surface."""
    _wire(monkeypatch,
          [{"name": "default", "env_var": "OPENROUTER_API_KEY", "api_key": "k1", "source": "env"}],
          {"k1": _credits()}, {"k1": _keyinfo(creator_user_id="user_2q02a2LqyNUNtkQdOx7xo9SEkPY")})
    import json
    body = _get()
    blob = json.dumps(body)
    assert "user_2q02a2LqyNUNtkQdOx7xo9SEkPY" not in blob
    assert "k1" not in [a.get("api_key") for a in body["accounts"]]
    assert "api_key" not in body["accounts"][0]
    assert len(body["accounts"][0]["account_group"]) == 12


# ── Status and degradation ─────────────────────────────────────────────────


@pytest.mark.parametrize("balance", [400.0, 20.0, 0.5])
def test_a_small_balance_is_not_an_alert(monkeypatch, balance):
    """Status reflects readability, not size. A nearly empty account reports the
    number and says nothing about it - no threshold tier, no warning banner."""
    _wire(monkeypatch,
          [{"name": "default", "env_var": "OPENROUTER_API_KEY", "api_key": "k1", "source": "env"}],
          {"k1": _credits(1000.0, 1000.0 - balance)}, {"k1": _keyinfo()})
    body = _get()
    assert body["accounts"][0]["status"] == "ok"
    assert body["accounts"][0]["effective_remaining_usd"] == pytest.approx(balance)
    assert not any("low" in w or "critical" in w or "remaining" in w for w in body["warnings"])


def test_one_bad_key_does_not_blank_the_other(monkeypatch):
    _wire(monkeypatch,
          [{"name": "default", "env_var": "OPENROUTER_API_KEY", "api_key": "k1", "source": "env"},
           {"name": "work", "env_var": "OPENROUTER_API_KEY_WORK", "api_key": "k2", "source": "env"}],
          {"k1": _credits(), "k2": {"status_code": 401, "json": {"error": {"message": "No auth credentials found"}}}},
          {"k1": _keyinfo(), "k2": {"status_code": 401, "json": {}}})
    body = _get()
    by = {a["name"]: a for a in body["accounts"]}
    assert by["default"]["balance_usd"] == pytest.approx(8.880455372), "healthy account still renders"
    assert by["work"]["error"] and "401" in by["work"]["error"]
    assert by["work"]["status"] == "unknown"
    assert any("work" in w for w in body["warnings"])


def test_transport_exception_is_reported_per_account(monkeypatch):
    _wire(monkeypatch,
          [{"name": "default", "env_var": "OPENROUTER_API_KEY", "api_key": "k1", "source": "env"}],
          {"k1": TimeoutError("read timeout")}, {"k1": _keyinfo()})
    a = _get()["accounts"][0]
    assert a["error"] and "TimeoutError" in a["error"]
    assert a["balance_usd"] is None


# ── Caching ────────────────────────────────────────────────────────────────


def test_result_is_cached_and_refresh_bypasses(monkeypatch):
    hits = {"n": 0}

    async def counting_credits(key):
        hits["n"] += 1
        return _credits()

    monkeypatch.setattr(accounts, "provider_accounts",
                        lambda provider="openrouter": [
                            {"name": "default", "env_var": "OPENROUTER_API_KEY", "api_key": "k1", "source": "env"}])
    monkeypatch.setattr(accounts, "fetch_openrouter_credits", counting_credits)

    async def fake_key(key):
        return _keyinfo()

    monkeypatch.setattr(accounts, "fetch_openrouter_key_info", fake_key)

    with TestClient(app) as client:
        first = client.get("/v1/admin/provider/accounts").json()
        second = client.get("/v1/admin/provider/accounts").json()
        assert hits["n"] == 1, "second read served from cache"
        assert first["cached"] is False and second["cached"] is True

        client.get("/v1/admin/provider/accounts?refresh=true")
        assert hits["n"] == 2, "refresh bypasses the cache"


def test_mock_mode_reports_cleanly(monkeypatch):
    monkeypatch.setattr(admin_api, "GATEWAY_PROVIDER_MODE", "mock")
    body = _get()
    assert body["accounts"] == []
    assert any("mock" in w for w in body["warnings"])
