"""Durable cost-only ledger. All amounts are integer billionths of a dollar.

Snapshot differences are signed. Negative differences cancel earlier positive
allocations, then carry forward, rather than being discarded at every poll.
The ledger intentionally outlives retention of the detailed request log.
"""

from bisect import bisect_left
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from typing import Any

from . import db
from .observability.logging_utils import get_logger, log_json

SCALE = 1_000_000_000
EXTERNAL_PROJECT = "__external_openrouter__"
EXTERNAL_LABEL = "External usage (estimated)"
MAX_PRECISE_GAP_S = 300


def nanos(value: Any) -> int:
    try:
        amount = Decimal(str(value))
        if not amount.is_finite():
            raise ValueError("Non-finite billing amount")
        return int((amount * SCALE).quantize(Decimal(1), rounding=ROUND_HALF_EVEN))
    except (InvalidOperation, TypeError) as exc:
        raise ValueError("Invalid billing amount") from exc


def stamp(value: str | None = None) -> str:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00")) if value else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds")


def init_schema(conn) -> None:
    # Called while the gateway's DB lock is held; no second connection or DB.
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS billing_keys (
            fingerprint TEXT PRIMARY KEY, account_id TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_billing_keys_account ON billing_keys(account_id);
        CREATE TABLE IF NOT EXISTS billing_charges (
            usage_id INTEGER PRIMARY KEY, ts TEXT NOT NULL, fingerprint TEXT,
            amount_nanos INTEGER NOT NULL, cost_source TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_billing_charges_key_time ON billing_charges(fingerprint, ts);
        CREATE INDEX IF NOT EXISTS idx_billing_charges_key_id ON billing_charges(fingerprint, usage_id);
        CREATE INDEX IF NOT EXISTS idx_billing_charges_time ON billing_charges(ts);
        CREATE TABLE IF NOT EXISTS billing_accounts (
            account_id TEXT PRIMARY KEY, name TEXT NOT NULL,
            baseline_at TEXT NOT NULL, last_attempt_at TEXT NOT NULL,
            last_error TEXT, carry_nanos INTEGER NOT NULL DEFAULT 0,
            epoch INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS billing_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL,
            ts TEXT NOT NULL, epoch INTEGER NOT NULL,
            credits_nanos INTEGER NOT NULL, usage_nanos INTEGER NOT NULL,
            charge_cursor INTEGER NOT NULL,
            adjustment_nanos INTEGER NOT NULL DEFAULT 0,
            UNIQUE(account_id, ts)
        );
        CREATE INDEX IF NOT EXISTS idx_billing_snapshots_account ON billing_snapshots(account_id, id);
        CREATE TABLE IF NOT EXISTS billing_intervals (
            snapshot_id INTEGER PRIMARY KEY, account_id TEXT NOT NULL, epoch INTEGER NOT NULL,
            start_at TEXT NOT NULL, end_at TEXT NOT NULL,
            provider_nanos INTEGER NOT NULL, gateway_nanos INTEGER NOT NULL,
            estimated_gateway_nanos INTEGER NOT NULL,
            external_nanos INTEGER NOT NULL DEFAULT 0, gap INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_billing_intervals_account ON billing_intervals(account_id, epoch, snapshot_id);
        CREATE INDEX IF NOT EXISTS idx_billing_intervals_time ON billing_intervals(end_at);
        CREATE INDEX IF NOT EXISTS idx_billing_intervals_positive ON billing_intervals(account_id, epoch, snapshot_id) WHERE external_nanos > 0;
        CREATE TABLE IF NOT EXISTS billing_activity_checks (
            account_id TEXT NOT NULL, day TEXT NOT NULL, checked_at TEXT NOT NULL,
            provider_nanos INTEGER, snapshot_nanos INTEGER, error TEXT,
            PRIMARY KEY(account_id, day)
        );
    """)


def record_charge(conn, usage_id: int, event: dict) -> None:
    if event.get("billing_live") and event.get("provider") == "openrouter":
        amount = nanos(event.get("usd_estimate", 0))
        if amount:
            conn.execute(
                "INSERT INTO billing_charges VALUES (?, ?, ?, ?, ?)",
                (usage_id, stamp(event.get("ts")), event.get("provider_key_fingerprint"),
                 amount, event.get("cost_source", "estimated")),
            )


def register_key(digest: str, account_id: str) -> bool:
    with db._db_lock, db.DB:
        previous = db.DB.execute("SELECT account_id FROM billing_keys WHERE fingerprint = ?", (digest,)).fetchone()
        if previous and previous[0] != account_id:
            # A key cannot move between owners. Do not silently rewrite history.
            raise ValueError("Billing key account identity changed")
        if previous:
            return False
        db.DB.execute("INSERT INTO billing_keys VALUES (?, ?, ?)", (digest, account_id, stamp()))
        _rebuild(db.DB, account_id)
    log_json(get_logger(), {"event": "billing_key_registered", "component": "reconciliation", "account_id": account_id})
    return True


def _charges(conn, account_id: str, start: int, end: int) -> tuple[int, int]:
    row = conn.execute("""
        SELECT COALESCE(SUM(c.amount_nanos), 0),
               COALESCE(SUM(CASE WHEN c.cost_source = 'estimated' THEN c.amount_nanos ELSE 0 END), 0)
        FROM billing_keys k JOIN billing_charges c ON c.fingerprint = k.fingerprint
        WHERE k.account_id = ? AND c.usage_id > ? AND c.usage_id <= ?
    """, (account_id, start, end)).fetchone()
    return row[0], row[1]


def _allocate(conn, account_id: str, epoch: int, snapshot_id: int, delta: int, carry: int) -> int:
    remaining = delta + carry
    if remaining >= 0:
        conn.execute("UPDATE billing_intervals SET external_nanos = ? WHERE snapshot_id = ?", (remaining, snapshot_id))
        return 0
    # A correction revises the newest allocations first. Previously settled
    # history can be revised too, so a late video bill cannot inflate lifetime cost.
    while remaining < 0:
        row = conn.execute("""
            SELECT snapshot_id, external_nanos FROM billing_intervals
            WHERE account_id = ? AND epoch = ? AND external_nanos > 0
            ORDER BY snapshot_id DESC LIMIT 1
        """, (account_id, epoch)).fetchone()
        if row is None:
            break
        consumed = min(row[1], -remaining)
        conn.execute("UPDATE billing_intervals SET external_nanos = external_nanos - ? WHERE snapshot_id = ?", (consumed, row[0]))
        remaining += consumed
    return remaining


def _rebuild(conn, account_id: str) -> None:
    """Resolve a newly identified key against existing intervals, in O(N log N).

    This runs only when a key is registered, not on each poll. Durable charge
    cursors let attribution recover even after the request log was purged.
    """
    rows = conn.execute("SELECT * FROM billing_intervals WHERE account_id = ? ORDER BY snapshot_id", (account_id,)).fetchall()
    if not rows:
        return
    snapshots = conn.execute("SELECT id, charge_cursor FROM billing_snapshots WHERE account_id = ? ORDER BY id", (account_id,)).fetchall()
    cursors = {r["id"]: (snapshots[i - 1]["charge_cursor"] if i else r["charge_cursor"], r["charge_cursor"]) for i, r in enumerate(snapshots)}
    ends = [cursors[r["snapshot_id"]][1] for r in rows]
    totals = [[0, 0] for _ in rows]
    charges = conn.execute("""
        SELECT c.usage_id, c.amount_nanos, c.cost_source FROM billing_charges c
        JOIN billing_keys k ON c.fingerprint = k.fingerprint
        WHERE k.account_id = ? AND c.usage_id > ? AND c.usage_id <= ?
    """, (account_id, cursors[rows[0]["snapshot_id"]][0], ends[-1])).fetchall()
    for charge in charges:
        index = bisect_left(ends, charge["usage_id"])
        if index < len(rows) and charge["usage_id"] > cursors[rows[index]["snapshot_id"]][0]:
            totals[index][0] += charge["amount_nanos"]
            if charge["cost_source"] == "estimated":
                totals[index][1] += charge["amount_nanos"]
    conn.execute("UPDATE billing_intervals SET external_nanos = 0 WHERE account_id = ?", (account_id,))
    carry, epoch = 0, rows[0]["epoch"]
    for row, (gateway, estimated) in zip(rows, totals):
        if row["epoch"] != epoch:
            carry, epoch = 0, row["epoch"]
        conn.execute("UPDATE billing_intervals SET gateway_nanos = ?, estimated_gateway_nanos = ? WHERE snapshot_id = ?", (gateway, estimated, row["snapshot_id"]))
        carry = _allocate(conn, account_id, epoch, row["snapshot_id"], row["provider_nanos"] - gateway, carry)
    conn.execute("UPDATE billing_accounts SET carry_nanos = ? WHERE account_id = ? AND epoch = ?", (carry, account_id, epoch))


def save_snapshot(account_id: str, name: str, observed_at: str, credits: Any, usage: Any) -> bool:
    observed_at = stamp(observed_at)
    credits_n, usage_n = nanos(credits), nanos(usage)
    if credits_n < 0 or usage_n < 0:
        raise ValueError("Negative provider billing counter")
    event = "billing_snapshot_saved"
    details = {}
    with db._db_lock, db.DB:
        previous = db.DB.execute("SELECT * FROM billing_snapshots WHERE account_id = ? ORDER BY id DESC LIMIT 1", (account_id,)).fetchone()
        # Identical/cached responses and overlapping workers cannot book twice.
        if previous and observed_at <= previous["ts"]:
            return False
        if previous and (datetime.fromisoformat(observed_at) - datetime.fromisoformat(previous["ts"])).total_seconds() < 30:
            return False
        state = db.DB.execute("SELECT * FROM billing_accounts WHERE account_id = ?", (account_id,)).fetchone()
        charge_cursor = db.DB.execute("SELECT COALESCE(MAX(usage_id), 0) FROM billing_charges").fetchone()[0]
        epoch = state["epoch"] if state else 0
        adjustment = 0
        if previous and usage_n < previous["usage_nanos"]:
            # Refund/reset cannot be distinguished from a counter alone. Record
            # the adjustment, leave its interval unallocated, and start an epoch.
            adjustment = usage_n - previous["usage_nanos"]
            epoch += 1
            event = "billing_counter_adjustment"
        db.DB.execute("""
            INSERT INTO billing_accounts(account_id, name, baseline_at, last_attempt_at, epoch)
            VALUES (?, ?, ?, ?, ?) ON CONFLICT(account_id) DO UPDATE SET
            name = excluded.name, last_attempt_at = excluded.last_attempt_at, last_error = NULL, epoch = excluded.epoch
        """, (account_id, name, observed_at, observed_at, epoch))
        cursor = db.DB.execute("""
            INSERT INTO billing_snapshots(account_id, ts, epoch, credits_nanos, usage_nanos, charge_cursor, adjustment_nanos)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (account_id, observed_at, epoch, credits_n, usage_n, charge_cursor, adjustment))
        if previous and not adjustment:
            gateway, estimated = _charges(db.DB, account_id, previous["charge_cursor"], charge_cursor)
            delta = usage_n - previous["usage_nanos"]
            gap = int((datetime.fromisoformat(observed_at) - datetime.fromisoformat(previous["ts"])).total_seconds() > MAX_PRECISE_GAP_S)
            db.DB.execute("INSERT INTO billing_intervals VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                          (cursor.lastrowid, account_id, epoch, previous["ts"], observed_at, delta, gateway, estimated, gap))
            carry = _allocate(db.DB, account_id, epoch, cursor.lastrowid, delta - gateway, state["carry_nanos"])
            db.DB.execute("UPDATE billing_accounts SET carry_nanos = ? WHERE account_id = ?", (carry, account_id))
            details = {"provider_delta_usd": delta / SCALE, "gateway_usd": gateway / SCALE,
                       "discrepancy_usd": (delta - gateway) / SCALE, "carry_usd": carry / SCALE, "gap": bool(gap)}
        elif adjustment:
            db.DB.execute("UPDATE billing_accounts SET carry_nanos = 0 WHERE account_id = ?", (account_id,))
        else:
            event = "billing_baseline_created"
    log_json(get_logger(), {"event": event, "component": "reconciliation", "account_id": account_id,
                           "snapshot_id": cursor.lastrowid, "observed_at": observed_at, "usage_usd": usage_n / SCALE,
                           "adjustment_usd": adjustment / SCALE, **details})
    return True


def save_error(account_id: str, error: str) -> None:
    with db._db_lock, db.DB:
        db.DB.execute("UPDATE billing_accounts SET last_attempt_at = ?, last_error = ? WHERE account_id = ?", (stamp(), error, account_id))


def _bounds(from_: str | None, to: str | None) -> tuple[str, str]:
    start = stamp(from_) if from_ else "0001-01-01T00:00:00.000000+00:00"
    end = stamp(to) if to else "9999-12-31T00:00:00.000000+00:00"
    if to and len(to) == 10:
        end = (datetime.fromisoformat(end) + timedelta(days=1)).isoformat(timespec="microseconds")
    if start >= end:
        raise ValueError("from must precede to")
    return start, end


def external_summary(from_: str | None = None, to: str | None = None) -> dict:
    start, end = _bounds(from_, to)
    now = datetime.now(timezone.utc)
    with db._db_lock:
        states = db.DB.execute("""
            SELECT a.*, s.ts AS last_observed_at FROM billing_accounts a
            JOIN billing_snapshots s ON s.id = (SELECT MAX(id) FROM billing_snapshots WHERE account_id = a.account_id)
            ORDER BY a.name
        """).fetchall()
        intervals = db.DB.execute("SELECT * FROM billing_intervals WHERE end_at > ? AND start_at < ? ORDER BY snapshot_id", (start, end)).fetchall()
        adjustments = db.DB.execute("SELECT account_id, ts, adjustment_nanos FROM billing_snapshots WHERE adjustment_nanos != 0 AND ts >= ? AND ts < ?", (start, end)).fetchall()
        unresolved = db.DB.execute("""
            SELECT COUNT(*) AS count, COALESCE(SUM(c.amount_nanos), 0) AS amount
            FROM billing_charges c LEFT JOIN billing_keys k ON k.fingerprint = c.fingerprint
            WHERE k.account_id IS NULL AND c.ts >= ? AND c.ts < ?
        """, (start, end)).fetchone()
        checks = [dict(r) for r in db.DB.execute("SELECT * FROM billing_activity_checks ORDER BY day DESC LIMIT 30").fetchall()]
    by_account = {r["account_id"]: {**dict(r), "usd": 0.0, "unallocated_usd": 0.0, "estimated_gateway_usd": 0.0} for r in states}
    hourly: dict[str, int] = {}
    gaps = []
    for row in intervals:
        account = by_account[row["account_id"]]
        a, b = datetime.fromisoformat(row["start_at"]), datetime.fromisoformat(row["end_at"])
        if row["gap"]:
            # A gap is known only as a whole interval; do not spread it into
            # invented hourly activity or silently count a partially selected gap.
            fully_in_range = row["start_at"] >= start and row["end_at"] <= end
            gaps.append({"account_id": row["account_id"], "from": row["start_at"], "to": row["end_at"],
                         "usd": row["external_nanos"] / SCALE, "included": fully_in_range})
            if fully_in_range:
                account["usd"] += row["external_nanos"] / SCALE
                account["unallocated_usd"] += row["external_nanos"] / SCALE
            continue
        lo, hi = max(a, datetime.fromisoformat(start)), min(b, datetime.fromisoformat(end))
        duration = (b - a).total_seconds()
        fraction = (hi - lo).total_seconds() / duration
        account["estimated_gateway_usd"] += row["estimated_gateway_nanos"] / SCALE * fraction
        # Split normal polling intervals at UTC hour/range boundaries. Integer
        # cumulative allocation ensures summing pieces never creates extra money.
        cursor = lo
        while cursor < hi:
            boundary = min(hi, cursor.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))
            left = round(row["external_nanos"] * (cursor - a).total_seconds() / duration)
            right = round(row["external_nanos"] * (boundary - a).total_seconds() / duration)
            amount = right - left
            hour = cursor.strftime("%Y-%m-%dT%H")
            hourly[hour] = hourly.get(hour, 0) + amount
            account["usd"] += amount / SCALE
            cursor = boundary
    for account in by_account.values():
        account["stale"] = (now - datetime.fromisoformat(account["last_observed_at"])).total_seconds() > MAX_PRECISE_GAP_S
        account["pending_discrepancy_usd"] = account.pop("carry_nanos") / SCALE
    return {
        "project_id": EXTERNAL_PROJECT, "label": EXTERNAL_LABEL,
        "usd": sum(a["usd"] for a in by_account.values()),
        "unallocated_usd": sum(a["unallocated_usd"] for a in by_account.values()),
        "hours": [{"hour": h, "usd": n / SCALE} for h, n in sorted(hourly.items()) if n],
        "accounts": list(by_account.values()), "gaps": gaps,
        "adjustments": [{"account_id": r["account_id"], "at": r["ts"], "usd": r["adjustment_nanos"] / SCALE} for r in adjustments],
        "unresolved_gateway_usd": unresolved["amount"] / SCALE,
        "unresolved_gateway_count": unresolved["count"],
        "provisional_since": (now - timedelta(seconds=MAX_PRECISE_GAP_S)).isoformat(),
        "activity_checks": checks,
    }
