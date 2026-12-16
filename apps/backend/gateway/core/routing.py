import hashlib
import json
import time
from typing import Any, Dict, List

from .db import DB, _db_lock


_CIRCUIT: Dict[str, Dict[str, Any]] = {}


def _norm(s: str) -> str:
    try:
        import re
        s = (s or "").strip().lower()
        s = s.replace(":", "-")
        return re.sub(r"[^a-z0-9/._-]+", "", s)
    except Exception:
        return (s or "").strip().lower()


def _resolve_requested_model(requested: str) -> str:
    """Resolve a requested model string to the canonical model_id stored in DB.
    Accepts forms like:
      - exact model_id (e.g., 'openrouter/moonshotai/kimi-k2-thinking')
      - canonical_slug (e.g., 'moonshotai/kimi-k2-thinking')
      - alias in model_aliases.external_name
    Returns original string if no mapping is found.
    """
    req = requested.strip()
    if not req:
        return requested
    with _db_lock:
        # Exact match on model_id
        cur = DB.execute("SELECT model_id FROM models WHERE model_id = ?", (req,))
        row = cur.fetchone()
        if row:
            return row["model_id"]
        # If canonical slug given (e.g., vendor/name), prefix with openrouter/
        cur = DB.execute("SELECT model_id FROM models WHERE canonical_slug = ? OR model_id = ?", (req, f"openrouter/{req}"))
        row = cur.fetchone()
        if row:
            return row["model_id"]
        # Alias table lookup on normalized key
        try:
            norm = _norm(req)
            cur = DB.execute("SELECT or_model_id FROM model_aliases WHERE external_name_norm = ?", (norm,))
            row = cur.fetchone()
            if row:
                return row["or_model_id"]
        except Exception:
            pass
    return requested


def canonical_model_id(requested: str) -> str:
    """Resolve any spelling of a model to the catalog's prefixed `model_id`.

    The compat route accepts and relays OpenRouter's bare slug
    (`google/gemini-2.5-flash`), while the native route resolves to the catalog
    spelling (`openrouter/google/gemini-2.5-flash`). Ledger rows use the
    catalog spelling from both doors so per-model rollups do not split; falls
    back to the input unchanged for a model the catalog has not synced yet.
    """
    if not requested:
        return requested
    resolved = _resolve_requested_model(requested)
    if resolved != requested:
        return resolved
    # _resolve_requested_model returns its input when nothing matched, which
    # includes the case of a bare slug for a model whose row is keyed on the
    # prefixed form but whose canonical_slug column is empty.
    prefixed = requested if requested.startswith("openrouter/") else f"openrouter/{requested}"
    with _db_lock:
        cur = DB.execute("SELECT model_id FROM models WHERE model_id = ?", (prefixed,))
        if cur.fetchone():
            return prefixed
    return requested


def is_catalog_model(model_id: str) -> bool:
    """Whether the catalog has a row for this model id."""
    if not model_id:
        return False
    try:
        with _db_lock:
            cur = DB.execute("SELECT 1 FROM models WHERE model_id = ? LIMIT 1", (model_id,))
            return cur.fetchone() is not None
    except Exception:
        return False


# Used when a caller asks for "auto" and supplies no allow-list. OpenRouter
# resolves it server-side to a currently-good model.
DEFAULT_MODEL = "openrouter/auto"


def select_model(provider: str, requested: str | None, routing: Dict[str, Any] | None) -> str:
    if requested and requested != "auto":
        return _resolve_requested_model(requested)
    allow = (routing or {}).get("allow") if routing else None
    if isinstance(allow, list) and allow:
        with _db_lock:
            placeholders = ",".join(["?"] * len(allow))
            cur = DB.execute(f"SELECT model_id FROM models WHERE model_id IN ({placeholders})", tuple(allow))
            rows = [r[0] for r in cur.fetchall()]
        if rows:
            return rows[0]
    # OpenRouter's own auto-router, not a guess at a model name. The previous
    # default, "openrouter/gpt-4.1-mini", is not an id OpenRouter serves under
    # any spelling - stripped to "gpt-4.1-mini" it 404s, and unstripped it 404s
    # - so every request that reached this line failed upstream.
    return DEFAULT_MODEL


def _key(provider: str, model: str) -> str:
    return f"{provider}:{model}"


# Statuses that mean "this model is unhealthy". A 4xx that is not in
# retry_with_backoff's retry set means the *request* was bad, not the model: a
# malformed json_schema, an unsupported parameter, a bad tool spec. Counting
# those as model failures let any one consumer take a model offline for every
# other consumer on the box, because _CIRCUIT is process-global and shared by
# every project. Three lifetime 400s from one caller iterating on a schema is
# not evidence that the model is down.
_UNHEALTHY_STATUSES = frozenset({408, 409, 423, 425, 429, 500, 502, 503, 504})

# Synthetic status for a transport-level failure (timeout, connection reset,
# DNS). Those are real evidence of an unhealthy upstream, so they do count.
TRANSPORT_FAILURE_STATUS = 599


def is_unhealthy_status(status: int) -> bool:
    """Whether an upstream status is evidence the model itself is unhealthy."""
    return status >= 500 or status in _UNHEALTHY_STATUSES


def record_failure(provider: str, model: str, status: int | None = None):
    """Count a failure against a model's circuit.

    A status of None keeps the old unconditional behavior for callers that have
    no status to offer. Pass the status where it is known so request-shaped
    failures do not trip the breaker.
    """
    if status is not None and not is_unhealthy_status(status):
        return
    k = _key(provider, model)
    st = _CIRCUIT.setdefault(k, {"fails": 0, "opened_at": 0})
    st["fails"] += 1
    if st["fails"] >= 3:
        st["opened_at"] = int(time.time())


def record_success(provider: str, model: str):
    """Clear a model's failure count after a call succeeds.

    Without this, `fails` only ever ratcheted upward: it was reset solely by the
    cool-off in can_attempt, so three failures spread across a week would open
    the breaker on an otherwise healthy model.
    """
    st = _CIRCUIT.get(_key(provider, model))
    if st:
        st["fails"] = 0
        st["opened_at"] = 0


def can_attempt(provider: str, model: str) -> bool:
    st = _CIRCUIT.get(_key(provider, model))
    if not st:
        return True
    if st.get("opened_at", 0) == 0:
        return True
    # 60s cool-off
    if int(time.time()) - st["opened_at"] > 60:
        st["fails"] = 0
        st["opened_at"] = 0
        return True
    return False


def circuit_state(provider: str, model: str) -> Dict[str, Any]:
    """Current breaker state for a model, for error envelopes and diagnostics."""
    st = _CIRCUIT.get(_key(provider, model)) or {"fails": 0, "opened_at": 0}
    return {"fails": st.get("fails", 0), "open": bool(st.get("opened_at", 0))}
