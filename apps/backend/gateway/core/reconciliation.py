"""Background OpenRouter billing collection and daily cross-checks."""

import asyncio
import os
from datetime import datetime, timedelta, timezone

from ..adapters.openrouter import fetch_openrouter_activity, fetch_openrouter_key_info
from . import db
from .accounts import get_account_credits
from .billing_identity import account_identity, fingerprint, mark_known, pending_keys
from .config import provider_accounts
from .observability.logging_utils import get_logger, log_json
from .reconciliation_store import nanos, register_key, save_error, save_snapshot, stamp


def activity_key(account: dict) -> str:
    """A management credential is scoped explicitly to one configured account."""
    name = account["name"].upper().replace("-", "_")
    key = os.getenv(f"OPENROUTER_MANAGEMENT_KEY_{name}")
    if not key and name == "DEFAULT":
        key = os.getenv("OPENROUTER_MANAGEMENT_KEY")
    return (key or "").strip() or account["api_key"]


async def resolve_pending_keys() -> None:
    semaphore = asyncio.Semaphore(4)

    async def resolve(digest: str, key: str) -> None:
        with db._db_lock:
            known = db.DB.execute("SELECT account_id FROM billing_keys WHERE fingerprint = ?", (digest,)).fetchone()
        if known:
            mark_known(digest)
            return
        try:
            async with semaphore:
                response = await asyncio.wait_for(fetch_openrouter_key_info(key), timeout=10)
            identity = account_identity((response.get("json") or {}).get("data") or {})
            if response["status_code"] == 200 and identity:
                register_key(digest, identity)
                mark_known(digest)
            else:
                log_json(get_logger(), {"event": "billing_key_discovery_failed", "component": "reconciliation", "status": response["status_code"]})
        except Exception as exc:
            log_json(get_logger(), {"event": "billing_key_discovery_failed", "component": "reconciliation", "error_type": type(exc).__name__})

    await asyncio.gather(*(resolve(digest, key) for digest, key in pending_keys()[:16]))


async def check_activity(account_id: str, key: str) -> None:
    """Daily validation, never fabricate hourly history from UTC daily totals.

    Existing inference keys may not have activity access. A 403 is recorded once
    a day and does not interfere with counter-based reconciliation.
    """
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%d")
    with db._db_lock:
        recent = db.DB.execute("SELECT MAX(checked_at) FROM billing_activity_checks WHERE account_id = ?", (account_id,)).fetchone()[0]
    if recent and recent[:10] == today:
        return
    error, daily = None, {}
    try:
        response = await fetch_openrouter_activity(key)
        if response["status_code"] != 200:
            error = f"HTTP {response['status_code']}"
        else:
            data = (response.get("json") or {}).get("data")
            if not isinstance(data, list):
                raise ValueError("Invalid activity response")
            for row in data:
                day = str(row["date"])[:10]
                # Never add byok_usage_inference: that is billed outside the
                # OpenRouter credit pool being reconciled here.
                daily[day] = daily.get(day, 0) + nanos(row["usage"])
    except Exception as exc:
        error = type(exc).__name__
    checked_at = stamp()
    with db._db_lock, db.DB:
        for offset in range(1, 8):
            day = (now - timedelta(days=offset)).strftime("%Y-%m-%d")
            a = stamp(day)
            b = stamp((now - timedelta(days=offset - 1)).strftime("%Y-%m-%d"))
            intervals = db.DB.execute("SELECT * FROM billing_intervals WHERE account_id = ? AND end_at > ? AND start_at < ? ORDER BY snapshot_id", (account_id, a, b)).fetchall()
            covered = bool(intervals and intervals[0]["start_at"] <= a and intervals[-1]["end_at"] >= b)
            covered = covered and not any(r["gap"] for r in intervals)
            covered = covered and all(left["end_at"] == right["start_at"] for left, right in zip(intervals, intervals[1:]))
            snapshot_nanos = 0 if covered else None
            if covered:
                for row in intervals:
                    start, end = datetime.fromisoformat(row["start_at"]), datetime.fromisoformat(row["end_at"])
                    overlap = (min(end, datetime.fromisoformat(b)) - max(start, datetime.fromisoformat(a))).total_seconds()
                    snapshot_nanos += round(row["provider_nanos"] * overlap / (end - start).total_seconds())
            db.DB.execute("""
                INSERT INTO billing_activity_checks VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(account_id, day) DO UPDATE SET checked_at = excluded.checked_at,
                provider_nanos = excluded.provider_nanos, snapshot_nanos = excluded.snapshot_nanos, error = excluded.error
            """, (account_id, day, checked_at, None if error else daily.get(day, 0), snapshot_nanos, error))
    log_json(get_logger(), {"event": "billing_activity_checked", "component": "reconciliation", "account_id": account_id, "through": yesterday, "error": error})


async def collect_once() -> None:
    configured = {a["name"]: a for a in provider_accounts("openrouter")}
    payload = await get_account_credits()
    distinct = {}
    for account in payload.get("accounts", []):
        identity = account.get("account_group")
        config = configured.get(account["name"])
        if not config:
            continue
        if not identity or account.get("error") or account.get("total_usage_usd") is None:
            with db._db_lock:
                known = db.DB.execute("SELECT account_id FROM billing_keys WHERE fingerprint = ?", (fingerprint(config["api_key"]),)).fetchone()
            if known:
                save_error(known[0], "Provider account unavailable")
            log_json(get_logger(), {"event": "billing_account_unavailable", "component": "reconciliation", "account": account["name"]})
            continue
        digest = fingerprint(config["api_key"])
        try:
            register_key(digest, identity)
            mark_known(digest)
            distinct.setdefault(identity, (account, config))
        except Exception as exc:
            save_error(identity, type(exc).__name__)
            log_json(get_logger(), {"event": "billing_identity_failed", "component": "reconciliation", "account_id": identity, "error_type": type(exc).__name__})
    # Resolve caller-supplied keys before subtracting gateway charges. Discovery
    # later in the process can also repair older intervals via register_key.
    await resolve_pending_keys()
    for identity, (account, config) in distinct.items():
        try:
            save_snapshot(identity, account["name"], account["observed_at"], account["total_credits_usd"], account["total_usage_usd"])
        except Exception as exc:
            save_error(identity, type(exc).__name__)
            log_json(get_logger(), {"event": "billing_reconciliation_failed", "component": "reconciliation", "account_id": identity, "error_type": type(exc).__name__})
    # Optional daily analytics must not delay another account's credit snapshot.
    for identity, (_, config) in distinct.items():
        try:
            await check_activity(identity, activity_key(config))
        except Exception as exc:
            log_json(get_logger(), {"event": "billing_activity_check_failed", "component": "reconciliation", "account_id": identity, "error_type": type(exc).__name__})


async def reconciliation_loop(interval_sec: float = 60) -> None:
    log_json(get_logger(), {"event": "billing_collector_started", "component": "reconciliation", "interval_s": interval_sec})
    try:
        while True:
            try:
                await collect_once()
            except Exception as exc:
                log_json(get_logger(), {"event": "billing_collection_failed", "component": "reconciliation", "error_type": type(exc).__name__})
            await asyncio.sleep(interval_sec)
    finally:
        log_json(get_logger(), {"event": "billing_collector_stopped", "component": "reconciliation"})
