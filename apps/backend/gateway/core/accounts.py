"""Credit balances for every upstream account this gateway holds a key for.

OpenRouter has no cross-account view and no "list my accounts" endpoint: a
balance belongs to an account, and the key is the only handle to it. So
segmenting two accounts is simply a matter of asking each key about itself. This
module does that once per account, concurrently, behind a short TTL.

Three things this is careful about, because each produces a wrong number rather
than an error:

  * A key's spend limit is not the account balance. An unlimited key can spend
    the whole balance; a limited key is bounded by the smaller of the two.
    Reporting only the balance overstates headroom for a limited key.
  * A key's lifetime usage is not the account's. Other keys on the same account
    spent the difference, so the two never reconcile and must not share a column.
  * Two keys can belong to the same account. Rendering both balances would then
    double-count one pool, so accounts are grouped by their owning user and the
    duplication is reported rather than displayed as extra headroom.

The API key itself never leaves this module. Callers get OpenRouter's own masked
label, which is more informative than the gateway's mask anyway: the gateway
masks to `key[:5] + "..." + key[-4:]`, and since every OpenRouter key starts
`sk-or`, that prefix carries no information at all.
"""

import asyncio
import hashlib
import time
from datetime import datetime, timezone
import math
from typing import Any, Dict, List, Optional

from ..adapters.openrouter import fetch_openrouter_credits, fetch_openrouter_key_info
from .config import CREDIT_CACHE_TTL_S, provider_accounts
from .observability.logging_utils import get_logger, log_json

_CACHE: Dict[str, Any] = {"fetched_at": 0.0, "payload": None}
_LOCK = asyncio.Lock()


def _num(value: Any) -> Optional[float]:
    if value is None:
        return None
    try:
        result = float(value)
        return result if math.isfinite(result) else None
    except (TypeError, ValueError):
        return None


def _status_for(effective_remaining: Optional[float]) -> str:
    """Whether the balance could be read at all.

    Deliberately not a threshold judgement. There is no "low balance" tier: the
    number is on the tile and speaks for itself, and a banner restating it every
    render is noise rather than a safeguard.
    """
    return "unknown" if effective_remaining is None else "ok"


async def _load_one(account: Dict[str, Any]) -> Dict[str, Any]:
    """Fetch one account's credit and key state.

    A failure here is reported on the account rather than raised: one revoked or
    rotated key must not blank the whole panel, because then a stale credential
    looks like a gateway outage.
    """
    name = account["name"]
    out: Dict[str, Any] = {
        "name": name,
        "env_var": account["env_var"],
        "source": account["source"],
        "label": None,
        "balance_usd": None,
        "total_credits_usd": None,
        "total_usage_usd": None,
        "key_limit_usd": None,
        "key_limit_remaining_usd": None,
        "effective_remaining_usd": None,
        "key_usage_usd": None,
        "usage_daily_usd": None,
        "usage_weekly_usd": None,
        "usage_monthly_usd": None,
        "byok_usage_usd": None,
        "is_free_tier": None,
        "expires_at": None,
        "account_group": None,
        "status": "unknown",
        "error": None,
        "observed_at": None,
    }

    key = account["api_key"]
    try:
        credits_res, key_res = await asyncio.gather(
            fetch_openrouter_credits(key),
            fetch_openrouter_key_info(key),
            return_exceptions=True,
        )
    except Exception as exc:  # pragma: no cover - gather with return_exceptions
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out

    for res, what in ((credits_res, "credits"), (key_res, "key")):
        if isinstance(res, BaseException):
            out["error"] = f"{what}: {type(res).__name__}: {res}"
            log_json(get_logger(), {
                "event": "provider_account_fetch_failed",
                "account": name, "endpoint": what,
                "error": f"{type(res).__name__}: {res}",
            })
            return out
        if res.get("status_code", 0) >= 400:
            body = res.get("json") or {}
            msg = (body.get("error") or {}).get("message") if isinstance(body.get("error"), dict) else None
            out["error"] = f"{what}: HTTP {res['status_code']}{': ' + msg if msg else ''}"
            log_json(get_logger(), {
                "event": "provider_account_fetch_failed",
                "account": name, "endpoint": what, "status": res["status_code"],
            })
            return out

    credits = (credits_res.get("json") or {}).get("data") or {}
    keyinfo = (key_res.get("json") or {}).get("data") or {}

    total_credits = _num(credits.get("total_credits"))
    total_usage = _num(credits.get("total_usage"))
    balance = None
    if total_credits is not None and total_usage is not None:
        balance = round(total_credits - total_usage, 6)

    limit = _num(keyinfo.get("limit"))
    limit_remaining = _num(keyinfo.get("limit_remaining"))

    # Whichever constraint binds first is the number worth showing.
    candidates = [v for v in (balance, limit_remaining) if v is not None]
    effective = min(candidates) if candidates else None

    out.update({
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "label": keyinfo.get("label"),
        "balance_usd": balance,
        "total_credits_usd": total_credits,
        "total_usage_usd": total_usage,
        "key_limit_usd": limit,
        "key_limit_remaining_usd": limit_remaining,
        "effective_remaining_usd": effective,
        "key_usage_usd": _num(keyinfo.get("usage")),
        "usage_daily_usd": _num(keyinfo.get("usage_daily")),
        "usage_weekly_usd": _num(keyinfo.get("usage_weekly")),
        "usage_monthly_usd": _num(keyinfo.get("usage_monthly")),
        "byok_usage_usd": _num(keyinfo.get("byok_usage")),
        "is_free_tier": keyinfo.get("is_free_tier"),
        "expires_at": keyinfo.get("expires_at"),
        # The raw creator_user_id identifies a real person's OpenRouter account,
        # and this is served on an unauthenticated admin surface, so only a short
        # opaque digest goes out. It is enough to tell two keys on one account
        # apart from two keys on two accounts, which is all it is needed for.
        "account_group": (
            hashlib.sha256(str(keyinfo["creator_user_id"]).encode()).hexdigest()[:12]
            if keyinfo.get("creator_user_id") else None
        ),
    })
    out["status"] = _status_for(effective)
    return out


async def _build() -> Dict[str, Any]:
    accounts = provider_accounts("openrouter")
    if not accounts:
        return {
            "accounts": [],
            "totals": {"balance_usd": None, "usage_daily_usd": None, "accounts": 0},
            "warnings": ["No OPENROUTER_API_KEY is configured."],
        }

    results = await asyncio.gather(*(_load_one(a) for a in accounts))
    results = list(results)

    warnings: List[str] = []

    # Same-account detection. Summing two keys that share an account would
    # invent headroom that does not exist.
    groups: Dict[str, List[str]] = {}
    for r in results:
        if r.get("account_group"):
            groups.setdefault(r["account_group"], []).append(r["name"])
    shared = {g: names for g, names in groups.items() if len(names) > 1}
    for names in shared.values():
        warnings.append(
            f"Keys {', '.join(sorted(names))} belong to the same OpenRouter account; "
            "their balance is one shared pool and is counted once."
        )

    # One balance per distinct account, so the total is real.
    counted: set = set()
    total_balance = 0.0
    have_balance = False
    for r in results:
        if r.get("balance_usd") is None:
            continue
        group = r.get("account_group") or f"__{r['name']}"
        if group in counted:
            continue
        counted.add(group)
        total_balance += r["balance_usd"]
        have_balance = True

    # Daily spend is per key, so it sums across keys even on a shared account.
    daily = [r["usage_daily_usd"] for r in results if r.get("usage_daily_usd") is not None]

    # Only genuinely actionable things go in warnings: a key that cannot be read,
    # and two keys silently sharing one balance. A balance being small is not a
    # problem the panel needs to announce.
    for r in results:
        if r["error"]:
            warnings.append(f"Account '{r['name']}' ({r['env_var']}): {r['error']}")

    if len(accounts) == 1:
        warnings.append(
            "Only one OpenRouter account is configured. To add a second, put its key in "
            "the server .env as OPENROUTER_API_KEY_<NAME> (e.g. OPENROUTER_API_KEY_WORK) "
            "and restart the gateway - it is picked up automatically, no config file edit."
        )

    return {
        "accounts": results,
        "totals": {
            "balance_usd": round(total_balance, 6) if have_balance else None,
            "usage_daily_usd": round(sum(daily), 6) if daily else None,
            "accounts": len(results),
            "distinct_accounts": len(counted) or None,
        },
        "warnings": warnings,
    }


async def get_account_credits(force: bool = False) -> Dict[str, Any]:
    """Cached credit snapshot for every configured account.

    The dashboard polls, and a balance moves in cents per minute, so a refetch
    per render would only earn a rate-limit. `force=true` bypasses the cache for
    an explicit refresh.
    """
    now = time.monotonic()
    cached = _CACHE.get("payload")
    if not force and cached and (now - _CACHE["fetched_at"]) < CREDIT_CACHE_TTL_S:
        return {**cached, "cached": True, "age_s": round(now - _CACHE["fetched_at"], 1)}

    async with _LOCK:
        # A second waiter that arrived during the fetch should use its result
        # rather than immediately issuing another round of upstream calls.
        now = time.monotonic()
        cached = _CACHE.get("payload")
        if not force and cached and (now - _CACHE["fetched_at"]) < CREDIT_CACHE_TTL_S:
            return {**cached, "cached": True, "age_s": round(now - _CACHE["fetched_at"], 1)}
        payload = await _build()
        _CACHE["payload"] = payload
        _CACHE["fetched_at"] = time.monotonic()
    return {**payload, "cached": False, "age_s": 0.0}
