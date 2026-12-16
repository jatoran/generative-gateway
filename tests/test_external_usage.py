"""Reconciliation invariants using isolated SQLite and mocked provider calls."""

import asyncio
import random
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from apps.backend.gateway.core import billing_identity as identity
from apps.backend.gateway.core import db
from apps.backend.gateway.core import reconciliation as collector
from apps.backend.gateway.core import reconciliation_store as store
from apps.backend.gateway.core import usage
from apps.backend.gateway.main import app

BASE = datetime(2026, 10, 1, tzinfo=timezone.utc)


def at(seconds):
    return (BASE + timedelta(seconds=seconds)).isoformat()


@pytest.fixture()
def ledger(monkeypatch):
    connection = sqlite3.connect(":memory:", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    monkeypatch.setattr(db, "DB", connection)
    db.init_db()
    identity._known.clear()
    identity._pending.clear()
    yield connection
    connection.close()
    identity._known.clear()
    identity._pending.clear()


def charge(connection, amount, *, key="key-a", seconds=30, source="provider"):
    cursor = connection.execute("SELECT COALESCE(MAX(usage_id), 0) + 1 FROM billing_charges").fetchone()[0]
    store.record_charge(connection, cursor, {
        "billing_live": True, "provider": "openrouter", "usd_estimate": amount,
        "ts": at(seconds), "provider_key_fingerprint": key, "cost_source": source,
    })
    connection.commit()


def snapshot(seconds, spent, *, account="a", credits=100):
    return store.save_snapshot(account, account, at(seconds), credits, spent)


def total():
    return store.external_summary()["usd"]


def test_topup_does_not_change_external_spend(ledger):
    store.register_key("key-a", "a")
    snapshot(0, 60)
    charge(ledger, 5)
    snapshot(60, 68, credits=150)
    assert total() == 3
    snapshot(120, 68, credits=250)
    assert total() == 3


def test_baseline_excludes_lifetime_history(ledger):
    charge(ledger, 30, seconds=-60)
    store.register_key("key-a", "a")
    snapshot(0, 900, credits=1000)
    assert total() == 0
    charge(ledger, 2)
    snapshot(60, 904, credits=1000)
    assert total() == 2


def test_provider_lag_keeps_signed_carry(ledger):
    store.register_key("key-a", "a")
    snapshot(0, 0)
    charge(ledger, 3)
    snapshot(60, 0)
    assert total() == 0
    assert store.external_summary()["accounts"][0]["pending_discrepancy_usd"] == -3
    snapshot(120, 3)
    assert total() == 0
    snapshot(180, 5)
    assert total() == 2


def test_late_gateway_charge_revises_earlier_estimate(ledger):
    store.register_key("key-a", "a")
    snapshot(0, 0)
    snapshot(60, 5)
    assert total() == 5
    # Even a row timestamped before the previous sample but committed later
    # must be counted. Snapshot charge cursors prevent the timestamp race.
    charge(ledger, 4, seconds=50)
    snapshot(120, 5)
    assert total() == 1
    assert store.external_summary(at(0), at(60))["usd"] == 1


def test_repeated_and_out_of_order_snapshots_are_idempotent(ledger):
    snapshot(0, 0)
    snapshot(60, 3)
    assert snapshot(60, 3) is False
    assert snapshot(30, 2) is False
    assert snapshot(70, 3) is False
    assert total() == 3
    assert ledger.execute("SELECT COUNT(*) FROM billing_snapshots").fetchone()[0] == 2


def test_accounts_shared_keys_and_rotation(ledger):
    store.register_key("key-a", "a")
    store.register_key("key-b", "b")
    snapshot(0, 0)
    snapshot(0, 0, account="b")
    charge(ledger, 2)
    charge(ledger, 5, key="key-b")
    snapshot(60, 3)
    snapshot(60, 9, account="b")
    store.register_key("rotated-key", "a")
    charge(ledger, 1, key="rotated-key", seconds=90)
    snapshot(120, 5)
    result = store.external_summary()
    assert {a["name"]: a["usd"] for a in result["accounts"]} == {"a": 2, "b": 4}
    assert result["usd"] == 6


def test_unknown_key_reconciles_history_when_discovered(ledger):
    snapshot(0, 0)
    charge(ledger, 4, key="caller-key")
    snapshot(60, 5)
    assert total() == 5
    assert store.external_summary()["unresolved_gateway_usd"] == 4
    store.register_key("caller-key", "a")
    assert total() == 1
    assert store.external_summary()["unresolved_gateway_count"] == 0
    assert store.register_key("caller-key", "a") is False
    assert total() == 1


def test_discovery_respects_counter_adjustment_epochs(ledger):
    snapshot(0, 80)
    charge(ledger, 3, key="caller-key")
    snapshot(60, 85)
    snapshot(120, 0)
    charge(ledger, 1, key="caller-key", seconds=150)
    snapshot(180, 4)
    store.register_key("caller-key", "a")
    assert total() == 5  # 2 before reset + 3 after reset


def test_counter_decrease_records_adjustment_without_negative_external(ledger):
    snapshot(0, 80)
    snapshot(60, 85)
    snapshot(120, 75)
    snapshot(180, 77)
    result = store.external_summary()
    assert result["usd"] == 7
    assert result["adjustments"][0]["usd"] == -10
    assert result["accounts"][0]["pending_discrepancy_usd"] == 0


def test_collection_gap_has_no_invented_hourly_usage(ledger):
    snapshot(0, 0)
    snapshot(7200, 12)
    result = store.external_summary()
    assert result["usd"] == result["unallocated_usd"] == 12
    assert result["hours"] == []
    partial = store.external_summary(at(3600), at(7200))
    assert partial["usd"] == 0
    assert partial["gaps"][0]["included"] is False


def test_hour_split_and_timezone_ranges_preserve_money(ledger):
    snapshot(3570, 0)
    snapshot(3630, "0.000000003")
    result = store.external_summary()
    assert sum(r["usd"] for r in result["hours"]) == pytest.approx(3e-9)
    assert result["usd"] == pytest.approx(3e-9)
    assert store.external_summary("2026-09-30T19:00:00-05:00", "2026-10-01T19:00:00-05:00")["usd"] == pytest.approx(3e-9)
    assert store.external_summary("2026-10-02", "2026-10-02")["usd"] == 0


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, None, "not-money"])
def test_invalid_provider_counters_never_replace_baseline(ledger, bad):
    snapshot(0, 0)
    with pytest.raises((ValueError, TypeError)):
        snapshot(60, bad)
    assert ledger.execute("SELECT COUNT(*) FROM billing_snapshots").fetchone()[0] == 1


def test_restart_and_usage_retention_keep_accounting(ledger, monkeypatch):
    store.register_key("key-a", "a")
    snapshot(0, 0)
    charge(ledger, 2)
    snapshot(60, 4)
    identity._known.clear()
    identity._pending.clear()
    db.init_db()  # startup migrations must preserve every ledger row
    db.purge_usage_older_than(1)
    snapshot(120, 5)
    assert total() == 3
    assert ledger.execute("SELECT COUNT(*) FROM billing_charges").fetchone()[0] == 1


def test_cost_ledger_is_atomic_and_excludes_mock_requests(ledger, monkeypatch):
    monkeypatch.setattr(usage, "canonical_model_id", lambda value: value)
    monkeypatch.setattr(usage, "is_catalog_model", lambda value: True)
    monkeypatch.setattr(usage, "record_metrics", lambda *args, **kwargs: None)
    monkeypatch.setattr(usage, "GATEWAY_PROVIDER_MODE", "live")
    token = identity.request_key.set("secret-provider-key")
    try:
        usage.record_call(request_id="r1", project_id="p", op="chat", provider="openrouter", model_id="m", status=200, latency_ms=1, usage={"cost": 1})
        monkeypatch.setattr(usage, "GATEWAY_PROVIDER_MODE", "mock")
        usage.record_call(request_id="r2", project_id="p", op="chat", provider="openrouter", model_id="m", status=200, latency_ms=1, usd=50)
    finally:
        identity.request_key.reset(token)
    assert ledger.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == 2
    row = ledger.execute("SELECT * FROM billing_charges").fetchone()
    assert row["amount_nanos"] == store.SCALE
    assert row["cost_source"] == "provider"
    assert row["fingerprint"] == identity.fingerprint("secret-provider-key")
    assert "secret-provider-key" not in "\n".join(ledger.iterdump())


def test_random_reporting_order_does_not_inflate_lifetime_total(ledger):
    store.register_key("key-a", "a")
    snapshot(0, 0)
    rng = random.Random(812)
    provider, gateway = 0, 0
    for index in range(1, 150):
        spent = rng.randrange(0, 5)
        local = rng.randrange(0, 5)
        provider += spent
        gateway += local
        if local:
            charge(ledger, local, seconds=index * 60 - 30)
        snapshot(index * 60, provider, credits=1000)
        assert total() == max(0, provider - gateway)


def test_external_endpoint_validation_and_no_fake_requests(ledger):
    snapshot(0, 0)
    snapshot(60, 4)
    client = TestClient(app)
    response = client.get("/v1/usage/external?from=2026-10-01&to=2026-10-01")
    assert response.status_code == 200
    assert response.json()["usd"] == 4
    assert ledger.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == 0
    assert ledger.execute("SELECT COUNT(*) FROM projects").fetchone()[0] == 0
    assert client.get("/v1/usage/external?from=garbage").status_code == 422
    assert client.get("/v1/usage/external?from=2026-11-01&to=2026-10-01").status_code == 422


def test_collector_deduplicates_accounts_and_runs_without_dashboard(ledger, monkeypatch):
    configured = [{"name": name, "api_key": key} for name, key in [("default", "k1"), ("shared", "k2"), ("work", "k3")]]
    monkeypatch.setattr(collector, "provider_accounts", lambda provider: configured)
    snapshots = [{"name": a["name"], "account_group": "a" if i < 2 else "b", "observed_at": at(0), "total_credits_usd": 100, "total_usage_usd": 0} for i, a in enumerate(configured)]

    async def credits():
        return {"accounts": snapshots}

    async def activity(key):
        return {"status_code": 403, "json": {}}

    monkeypatch.setattr(collector, "get_account_credits", credits)
    monkeypatch.setattr(collector, "fetch_openrouter_activity", activity)
    asyncio.run(collector.collect_once())
    for a in snapshots:
        a.update(observed_at=at(60), total_usage_usd=3)
    asyncio.run(collector.collect_once())
    assert total() == 6
    assert ledger.execute("SELECT COUNT(*) FROM billing_accounts").fetchone()[0] == 2
    assert ledger.execute("SELECT COUNT(*) FROM billing_keys").fetchone()[0] == 3
    assert store.external_summary()["activity_checks"][0]["error"] == "HTTP 403"


def test_request_context_isolated_for_concurrent_stream_tasks(ledger, monkeypatch):
    async def request(key):
        token = identity.request_key.set(key)
        try:
            async def stream():
                await asyncio.sleep(0)
                return identity.current_fingerprint()
            task = asyncio.create_task(stream())
        finally:
            identity.request_key.reset(token)
        return await task

    async def run():
        return await asyncio.gather(request("a-key"), request("b-key"))

    assert asyncio.run(run()) == [identity.fingerprint("a-key"), identity.fingerprint("b-key")]


def test_ledger_failure_rolls_back_the_request_row(ledger, monkeypatch):
    def fail(*args):
        raise sqlite3.OperationalError("simulated full disk")
    monkeypatch.setattr(store, "record_charge", fail)
    with pytest.raises(sqlite3.OperationalError):
        db.log_usage({"request_id": "atomic-test", "usd_estimate": 3})
    assert ledger.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0] == 0


def test_pending_key_discovery_uses_owner_not_key_label(ledger, monkeypatch):
    snapshot(0, 0)
    token = identity.request_key.set("caller-secret")
    digest = identity.current_fingerprint()
    identity.request_key.reset(token)
    charge(ledger, 4, key=digest)
    account = identity.account_identity({"creator_user_id": "owner-a"})
    snapshot(0, 0, account=account)
    # Charge after the new account baseline so it is inside its measurement.
    charge(ledger, 2, key=digest, seconds=30)
    snapshot(60, 3, account=account)

    async def key_info(key):
        assert key == "caller-secret"
        return {"status_code": 200, "json": {"data": {"creator_user_id": "owner-a", "label": "shared-label"}}}

    monkeypatch.setattr(collector, "fetch_openrouter_key_info", key_info)
    asyncio.run(collector.resolve_pending_keys())
    account_result = next(a for a in store.external_summary()["accounts"] if a["account_id"] == account)
    assert account_result["usd"] == 1
    assert identity.pending_keys() == []


def test_activity_check_excludes_external_byok_and_is_cached_daily(ledger, monkeypatch):
    hits = []
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")

    async def activity(key):
        hits.append(key)
        return {"status_code": 200, "json": {"data": [{"date": yesterday, "usage": 2, "byok_usage_inference": 99}]}}

    monkeypatch.setattr(collector, "fetch_openrouter_activity", activity)
    asyncio.run(collector.check_activity("a", "test-key"))
    asyncio.run(collector.check_activity("a", "test-key"))
    result = ledger.execute("SELECT * FROM billing_activity_checks WHERE day = ?", (yesterday,)).fetchone()
    assert result["provider_nanos"] == 2 * store.SCALE
    assert result["snapshot_nanos"] is None
    assert hits == ["test-key"]


def test_management_credentials_are_scoped_to_their_account(monkeypatch):
    monkeypatch.setenv("OPENROUTER_MANAGEMENT_KEY", "default-management")
    monkeypatch.delenv("OPENROUTER_MANAGEMENT_KEY_DEFAULT", raising=False)
    monkeypatch.delenv("OPENROUTER_MANAGEMENT_KEY_WORK", raising=False)
    assert collector.activity_key({"name": "default", "api_key": "inference"}) == "default-management"
    assert collector.activity_key({"name": "work", "api_key": "work-inference"}) == "work-inference"
    monkeypatch.setenv("OPENROUTER_MANAGEMENT_KEY_WORK", "work-management")
    assert collector.activity_key({"name": "work", "api_key": "work-inference"}) == "work-management"
