"""Non-secret billing identity, plus a bounded in-memory discovery queue.

The request context survives streaming task creation. Credentials are never
written to the ledger; unknown caller keys are held briefly for /key discovery.
"""

import hashlib
import os
import time
from contextvars import ContextVar
from typing import Optional

request_key: ContextVar[Optional[str]] = ContextVar("billing_request_key", default=None)
_pending: dict[str, tuple[str, float]] = {}
_known: set[str] = set()
MAX_PENDING = 256
KEY_TTL_S = 900


def fingerprint(key: str) -> str:
    return hashlib.sha256(key.strip().encode()).hexdigest()


def account_identity(key_info: dict) -> Optional[str]:
    owner = key_info.get("creator_user_id")
    return hashlib.sha256(str(owner).encode()).hexdigest()[:12] if owner else None


def current_fingerprint() -> Optional[str]:
    key = (request_key.get() or os.getenv("OPENROUTER_API_KEY") or "").strip()
    if not key:
        return None
    digest = fingerprint(key)
    now = time.monotonic()
    for old, (_, added) in list(_pending.items()):
        if now - added > KEY_TTL_S:
            _pending.pop(old, None)
    if digest not in _known and len(_pending) < MAX_PENDING:
        _pending.setdefault(digest, (key, now))
    return digest


def pending_keys() -> list[tuple[str, str]]:
    now = time.monotonic()
    for digest, (_, added) in list(_pending.items()):
        if now - added > KEY_TTL_S:
            _pending.pop(digest, None)
    return [(digest, key) for digest, (key, _) in _pending.items()]


def mark_known(digest: str) -> None:
    _pending.pop(digest, None)
    # The persistent registry remains authoritative if this process cache fills.
    if len(_known) < 4096:
        _known.add(digest)
