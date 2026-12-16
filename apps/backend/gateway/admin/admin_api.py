import json
from typing import Any, Dict
import os

from fastapi import APIRouter, HTTPException

from ..adapters.openrouter import fetch_openrouter_models
from ..core.config import GATEWAY_PROVIDER_MODE, PROVIDER_CATALOG_PATH, load_provider_catalog
from ..core.db import DB, _db_lock, utcnow_iso
from ..core.auth import set_project_credentials
from ..core.accounts import get_account_credits
from ..core.observability.logging_utils import get_logger, log_json


router = APIRouter(prefix="/v1/admin", tags=["admin"])


@router.post(
    "/catalog/reload",
    summary="Reload provider catalog",
    description="Reload the provider catalog from disk configuration.",
)
async def admin_catalog_reload():
    load_provider_catalog()
    return {"status": "ok", "path": PROVIDER_CATALOG_PATH}


@router.post(
    "/pricing/refresh",
    summary="Refresh model pricing",
    description="Fetch latest model pricing from OpenRouter and update the local database.",
)
async def admin_pricing_refresh(provider: str = "openrouter", full: bool = False):
    if provider != "openrouter":
        return {"status": "skipped", "provider": provider}
    if GATEWAY_PROVIDER_MODE != "live":
        return {"status": "ok", "provider": provider, "refreshed": False, "mode": GATEWAY_PROVIDER_MODE}
    pr = await fetch_openrouter_models()
    status = pr["status_code"]
    if status >= 400:
        raise HTTPException(status_code=502, detail=f"Provider models error: {status}")
    data = pr.get("json") or {}
    items = data.get("data") or data.get("models") or []
    now = utcnow_iso()
    changed = 0
    source_url = "https://openrouter.ai/api/v1/models"
    def _to_price(val):
        try:
            if isinstance(val, dict):
                # common keys: price_usd, usd, per_1k_tokens
                for k in ("price_usd", "usd", "per_1k_tokens", "price"):
                    if k in val and val[k] is not None:
                        return float(val[k])
                # fallback: any first numeric value
                for v in val.values():
                    try:
                        return float(v)
                    except Exception:
                        continue
                return None
            if isinstance(val, (int, float)):
                return float(val)
            if isinstance(val, str):
                return float(val)
        except Exception:
            return None
        return None

    with _db_lock:
        if full:
            DB.execute("DELETE FROM models WHERE provider = ?", (provider,))
            DB.commit()
        for m in items:
            model_id = m.get("id") or m.get("name") or ""
            if not model_id:
                continue
            full_id = model_id if model_id.startswith("openrouter/") else f"openrouter/{model_id}"
            display = m.get("name") or full_id
            pricing = m.get("pricing") or m.get("prices") or {}
            arch = m.get("architecture") or {}
            top_provider = m.get("top_provider") or {}
            per_limits = m.get("per_request_limits") if "per_request_limits" in m else None
            supported = m.get("supported_parameters") or []
            # Per-model reasoning metadata (supported_efforts, default,
            # mandatory). Previously dropped entirely, which left clients
            # unable to tell whether reasoning may be disabled on a model.
            reasoning_meta = m.get("reasoning")
            pricing_json = json.dumps(pricing, sort_keys=True)
            features_json = json.dumps(m.get("capabilities") or {}, sort_keys=True)
            arch_json = json.dumps(arch, sort_keys=True)
            top_provider_json = json.dumps(top_provider, sort_keys=True)
            per_limits_json = json.dumps(per_limits, sort_keys=True)
            supported_json = json.dumps(supported, sort_keys=True)
            reasoning_json = json.dumps(reasoning_meta, sort_keys=True) if reasoning_meta is not None else None
            # Denormalized so the route guard can ask "what does this model
            # emit?" without parsing architecture_json per request. A model with
            # no architecture block stores an empty list, which readers treat as
            # "unknown" and therefore never block on.
            out_modalities = arch.get("output_modalities") if isinstance(arch, dict) else None
            in_modalities = arch.get("input_modalities") if isinstance(arch, dict) else None
            out_modalities_json = json.dumps(out_modalities if isinstance(out_modalities, list) else [])
            in_modalities_json = json.dumps(in_modalities if isinstance(in_modalities, list) else [])
            context_len = m.get("context_length")
            description = m.get("description")
            canonical_slug = m.get("canonical_slug")
            created = m.get("created")
            # Upsert model with extended fields
            DB.execute(
                """
                INSERT INTO models (model_id, provider, display_name, context_window, max_output, features_json, status, last_seen_at, pricing_current_json,
                                    canonical_slug, created, description, architecture_json, top_provider_json, per_request_limits_json, supported_parameters_json, reasoning_json,
                                    output_modalities_json, input_modalities_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(model_id) DO UPDATE SET
                  display_name=excluded.display_name,
                  features_json=excluded.features_json,
                  status='active',
                  last_seen_at=excluded.last_seen_at,
                  pricing_current_json=excluded.pricing_current_json,
                  canonical_slug=excluded.canonical_slug,
                  created=excluded.created,
                  description=excluded.description,
                  architecture_json=excluded.architecture_json,
                  top_provider_json=excluded.top_provider_json,
                  per_request_limits_json=excluded.per_request_limits_json,
                  supported_parameters_json=excluded.supported_parameters_json,
                  reasoning_json=excluded.reasoning_json,
                  output_modalities_json=excluded.output_modalities_json,
                  input_modalities_json=excluded.input_modalities_json
                """,
                (
                    full_id,
                    "openrouter",
                    display,
                    context_len,
                    None,
                    features_json,
                    "active",
                    now,
                    pricing_json,
                    canonical_slug,
                    created,
                    description,
                    arch_json,
                    top_provider_json,
                    per_limits_json,
                    supported_json,
                    reasoning_json,
                    out_modalities_json,
                    in_modalities_json,
                ),
            )
            # Insert price history per component if available
            components = []
            if isinstance(pricing, dict):
                p_raw = pricing.get("prompt") or pricing.get("prompt_token") or pricing.get("input")
                c_raw = pricing.get("completion") or pricing.get("completion_token") or pricing.get("output")
                p_price = _to_price(p_raw)
                c_price = _to_price(c_raw)
                if p_price is not None:
                    components.append(("prompt_token", p_price))
                if c_price is not None:
                    components.append(("completion_token", c_price))
            if not components:
                components = [("raw", 0.0)]
            for comp, price in components:
                # Close previous interval for this component
                cur = DB.execute(
                    "SELECT id FROM model_price_history WHERE model_id = ? AND component = ? AND valid_to IS NULL ORDER BY id DESC LIMIT 1",
                    (full_id, comp),
                )
                last = cur.fetchone()
                if last:
                    DB.execute("UPDATE model_price_history SET valid_to = ? WHERE id = ?", (now, last["id"]))
                DB.execute(
                    "INSERT INTO model_price_history (model_id, component, unit, price_usd, valid_from, valid_to, source_url, hash) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
                    (full_id, comp, "1K", float(price) if price is not None else 0.0, now, source_url, ""),
                )
            DB.execute(
                "INSERT INTO pricing_refresh_log (ts, provider, status, changes_json, source_urls, error) VALUES (?, ?, ?, ?, ?, ?)",
                (now, provider, "ok", pricing_json, json.dumps([source_url]), None),
            )
            changed += 1
        DB.commit()

        # Retire rows OpenRouter no longer serves.
        #
        # Every model in this fetch just had last_seen_at set to `now`, so an
        # older timestamp means the model was absent upstream. Previously
        # nothing ever cleared those: a stale row could only be removed by a
        # full=True sync, which DELETEs the table, so retired snapshots
        # accumulated indefinitely while their aliases kept arriving alongside
        # them. Marking rather than deleting keeps pricing resolvable for the
        # historical usage rows that reference those models, and a model that
        # comes back is set active again by the upsert above.
        #
        # Guarded on a plausible response size: a truncated or empty upstream
        # list must not retire the whole catalog.
        retired = 0
        if len(items) >= 50:
            cur_retire = DB.execute(
                # COALESCE because `NULL != 'retired'` is NULL, not true, so a
                # row with no status would never match a bare inequality.
                "UPDATE models SET status = 'retired' WHERE provider = ? "
                "AND (last_seen_at IS NULL OR last_seen_at < ?) "
                "AND COALESCE(status, '') != 'retired'",
                (provider, now),
            )
            retired = cur_retire.rowcount or 0
            DB.commit()
        else:
            log_json(get_logger(), {
                "event": "model_retirement_skipped",
                "provider": provider,
                "upstream_model_count": len(items),
                "reason": "upstream list too small to trust",
            })
    # update refresh status
    DB.execute("INSERT OR REPLACE INTO refresh_status (key, ts) VALUES (?, ?)", ("pricing_last", now))
    DB.commit()
    # The per-modality breakdown is the cheapest way to notice that the sync
    # silently narrowed - a text-only count here means the modality filter was
    # rejected and the fallback listing was used.
    by_modality: Dict[str, int] = {}
    for m in items:
        for mod in ((m.get("architecture") or {}).get("output_modalities") or ["unknown"]):
            by_modality[str(mod)] = by_modality.get(str(mod), 0) + 1
    log_json(get_logger(), {
        "event": "model_sync_complete",
        "provider": provider,
        "full": full,
        "upstream_model_count": len(items),
        "changed": changed,
        "retired": retired,
        "by_output_modality": by_modality,
    })
    return {
        "status": "ok",
        "provider": provider,
        "changed": changed,
        "retired": retired,
        "by_output_modality": by_modality,
        "last": now,
    }


@router.get(
    "/provider/accounts",
    summary="Upstream account credit balances",
    description=(
        "Credit balance, spend limit, and rollups for every OpenRouter account this "
        "gateway holds a key for. One entry per configured key. Cached briefly; pass "
        "refresh=true to bypass. Never returns an API key - only OpenRouter's own "
        "masked label."
    ),
)
async def admin_provider_accounts(refresh: bool = False):
    if GATEWAY_PROVIDER_MODE != "live":
        return {
            "accounts": [],
            "totals": {"balance_usd": None, "usage_daily_usd": None, "accounts": 0},
            "warnings": [f"Gateway is in {GATEWAY_PROVIDER_MODE} mode; no upstream account to query."],
            "cached": False,
        }
    return await get_account_credits(force=refresh)


@router.post(
    "/ab/assign",
    summary="A/B experiment assignment",
    description="Assign a project to an A/B experiment bucket based on consistent hashing.",
)
async def admin_ab_assign(body: Dict[str, Any]):
    import hashlib
    project_id = body.get("project_id") or ""
    experiment = body.get("experiment") or "default"
    ratio = body.get("ratio") or {"A": 0.5, "B": 0.5}
    a_weight = float(ratio.get("A", 0.5))
    key = f"{project_id}:{experiment}".encode("utf-8")
    h = hashlib.sha256(key).hexdigest()
    val = int(h[:8], 16) / 0xFFFFFFFF
    bucket = "A" if val < a_weight else "B"
    return {"project_id": project_id, "experiment": experiment, "bucket": bucket}


@router.get(
    "/config",
    summary="Get gateway configuration",
    description="Get current gateway configuration including providers and environment status.",
)
async def admin_config():
    cat = load_provider_catalog()
    cfg = {
        "provider_catalog_path": PROVIDER_CATALOG_PATH,
        "providers": list(cat.keys()) if isinstance(cat, dict) else [],
        "env": {
            "OPENROUTER_API_KEY_set": bool(os.getenv("OPENROUTER_API_KEY"))
        },
    }
    return cfg


@router.post(
    "/budgets/set",
    summary="Set project budget",
    description="Set daily spending limits for a project.",
)
async def admin_budgets_set(body: Dict[str, Any]):
    project_id = body.get("project_id")
    provider = body.get("provider", "openrouter")
    daily_usd_limit = float(body.get("daily_usd_limit", 0.0))
    if not project_id:
        raise HTTPException(status_code=400, detail="project_id required")
    with _db_lock:
        DB.execute(
            "INSERT INTO budgets (project_id, provider, daily_usd_limit) VALUES (?, ?, ?) ON CONFLICT(project_id, provider) DO UPDATE SET daily_usd_limit=excluded.daily_usd_limit",
            (project_id, provider, daily_usd_limit),
        )
        DB.commit()
    return {"status": "ok", "project_id": project_id, "provider": provider, "daily_usd_limit": daily_usd_limit}


@router.post(
    "/projects/credentials",
    summary="Set project credentials",
    description="Set API key and/or HMAC secret for project authentication.",
)
async def admin_projects_credentials(body: Dict[str, Any]):
    project_id = body.get("project_id")
    if not project_id:
        raise HTTPException(status_code=400, detail="project_id required")
    api_key = body.get("api_key")
    hmac_secret = body.get("hmac_secret")
    set_project_credentials(project_id, api_key, hmac_secret)
    return {"status": "ok", "project_id": project_id, "api_key_set": bool(api_key), "hmac_secret_set": bool(hmac_secret)}


@router.get(
    "/refresh/status",
    summary="Get refresh status",
    description="Get the last pricing refresh timestamp.",
)
async def refresh_status():
    with _db_lock:
        cur = DB.execute("SELECT key, ts FROM refresh_status WHERE key = 'pricing_last'")
        d = {row["key"]: row["ts"] for row in cur.fetchall()}
    return d


@router.post(
    "/projects/create",
    summary="Create project",
    description="Create a new project with optional roles.",
)
async def admin_projects_create(body: Dict[str, Any]):
    project_id = body.get("project_id")
    if not project_id:
        raise HTTPException(status_code=400, detail="project_id required")
    roles = body.get("roles", [])
    with _db_lock:
        DB.execute(
            "INSERT INTO projects (project_id, roles, is_active, created_at) VALUES (?, ?, ?, ?)",
            (project_id, json.dumps(roles), 1, utcnow_iso()),
        )
        DB.commit()
    return {"status": "ok", "project_id": project_id}


@router.post(
    "/projects/disable",
    summary="Disable project",
    description="Disable a project, preventing further API usage.",
)
async def admin_projects_disable(body: Dict[str, Any]):
    project_id = body.get("project_id")
    if not project_id:
        raise HTTPException(status_code=400, detail="project_id required")
    with _db_lock:
        DB.execute("UPDATE projects SET is_active = 0 WHERE project_id = ?", (project_id,))
        DB.commit()
    return {"status": "ok", "project_id": project_id, "disabled": True}
