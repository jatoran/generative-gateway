"""One place where a completed upstream call becomes a ledger row.

Both doors into this gateway - the native `/v1/chat` schema and the transparent
`/openai/v1/chat/completions` passthrough - have to produce rows that are
comparable, because the entire reason to route a second application through here
is a single ledger. Forking the logging path would give two shapes of truth, so
they share this module instead.

Two normalizations live here rather than at the call sites:

  * `model_id` is written in the catalog's prefixed spelling
    (`openrouter/google/gemini-2.5-flash`), whichever spelling the caller used.
    The compat route relays the caller's bare id upstream untouched, but a bare
    id in this column would split every per-model rollup in `summary_usage`
    between the two doors and orphan the existing history.
  * Prometheus labels are bounded to models the catalog knows about. The native
    route resolved its model against the catalog before it got here; the compat
    route accepts whatever the caller typed, and an unbounded `model` label
    creates series that never go away.
"""

from typing import Any, Dict, Optional, Tuple
import math

from .db import log_usage
from .metrics import record_metrics
from .routing import canonical_model_id, is_catalog_model
from .billing_identity import current_fingerprint
from .config import GATEWAY_PROVIDER_MODE


def mask_provider_api_key(key: Optional[str]) -> str:
    """The ledger's `api_key_label`: which provider key paid for a call.

    "default" means the gateway's own server-side key; anything else is the
    caller's `X-Provider-Api-Key`, masked to its prefix and last four
    characters so the ledger can tell keys apart without storing one.
    """
    if not key:
        return "default"
    key = key.strip()
    if not key:
        return "default"
    if len(key) <= 8:
        return "***"
    return key[:5] + "..." + key[-4:]


def normalize_usage(usage: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Flatten an OpenAI/OpenRouter `usage` object into ledger columns.

    Everything is optional because it varies by provider and by whether the
    request asked for `usage: {"include": true}`. A missing field becomes 0
    rather than None so the columns stay summable in SQL.
    """
    usage = usage or {}
    prompt_details = usage.get("prompt_tokens_details") or {}
    completion_details = usage.get("completion_tokens_details") or {}

    def _int(*candidates: Any) -> int:
        for candidate in candidates:
            if candidate is None:
                continue
            try:
                return int(candidate)
            except (TypeError, ValueError):
                continue
        return 0

    def _float(*candidates: Any) -> float:
        for candidate in candidates:
            if candidate is None:
                continue
            try:
                return float(candidate)
            except (TypeError, ValueError):
                continue
        return 0.0

    return {
        # `input_tokens`/`output_tokens` is the spelling the decisions endpoint
        # uses; every other family says prompt/completion. Reading both here
        # keeps one ledger shape across all of them.
        "tokens_in": _int(usage.get("prompt_tokens"), usage.get("input_tokens")),
        "tokens_out": _int(usage.get("completion_tokens"), usage.get("output_tokens")),
        "audio_tokens": _int(prompt_details.get("audio_tokens")),
        "reasoning_tokens": _int(completion_details.get("reasoning_tokens")),
        # OpenRouter spells the cache-read count `cached_tokens` under
        # prompt_tokens_details; some providers surface it at the top level.
        "cached_tokens": _int(
            prompt_details.get("cached_tokens"),
            usage.get("cached_tokens"),
        ),
        # Cache writes are billed at a premium, so a prefix written and never
        # read back is a net loss that read counts alone cannot show.
        "cache_write_tokens": _int(
            prompt_details.get("cache_write_tokens"),
            prompt_details.get("cache_creation_input_tokens"),
            usage.get("cache_write_tokens"),
        ),
        "cache_discount_usd": _float(usage.get("cache_discount")),
        # Non-text billing units. An image model bills entirely in image tokens
        # and reports completion_tokens equal to them; an audio model bills by
        # the second and reports no tokens at all. Without these a row for one
        # of those calls carries a cost with nothing behind it.
        "image_tokens": _int(completion_details.get("image_tokens")),
        "video_tokens": _int(
            completion_details.get("video_tokens"), prompt_details.get("video_tokens")
        ),
        "audio_seconds": _float(usage.get("seconds"), usage.get("audio_seconds")),
        "cost": _float(usage.get("cost")),
    }


def upstream_identity(payload: Optional[Dict[str, Any]]) -> Tuple[Optional[str], Optional[str]]:
    """Pull (generation_id, upstream_provider) out of a response envelope.

    The generation id is what makes a row auditable against OpenRouter's own
    activity view; the upstream provider name is what makes a bad hour
    attributable to one host rather than to the model. Both are already in every
    response and were previously discarded.
    """
    payload = payload or {}
    gen_id = payload.get("id")
    provider = payload.get("provider")
    return (
        str(gen_id) if isinstance(gen_id, (str, int)) else None,
        str(provider) if isinstance(provider, str) else None,
    )


def metric_model_label(model_id: str) -> str:
    """A model label safe to hand to Prometheus.

    Anything the catalog does not recognize collapses to "unknown". Without this
    a caller on the compat route could mint an unbounded number of permanent
    metric series just by typoing model names.
    """
    return model_id if is_catalog_model(model_id) else "unknown"


def record_call(
    *,
    request_id: str,
    project_id: Optional[str],
    op: str,
    provider: str,
    model_id: str,
    status: int,
    latency_ms: int,
    usage: Optional[Dict[str, Any]] = None,
    usd: Optional[float] = None,
    response_payload: Optional[Dict[str, Any]] = None,
    tags: Optional[Dict[str, Any]] = None,
    api_key_label: str = "default",
    error_code: Optional[str] = None,
    images: int = 0,
    cost_source: Optional[str] = None,
) -> Dict[str, Any]:
    """Write the metrics and the usage row for one upstream call.

    `usd` overrides the cost derived from `usage`, for the native route's
    price-table fallback path. `response_payload` is the full upstream response
    envelope, used only to lift the generation id and provider name out of it.

    Returns the normalized usage dict so callers can reuse the token counts they
    would otherwise re-derive.
    """
    norm = normalize_usage(usage)
    gen_id, upstream_provider = upstream_identity(response_payload)
    canonical = canonical_model_id(model_id)
    cost = norm["cost"] if usd is None else float(usd)
    if cost_source is None:
        reported = (usage or {}).get("cost")
        try:
            # Native responses round to eight decimals. Preserve the actual
            # charge in both ledgers instead of accumulating rounding drift.
            is_reported = reported is not None and math.isfinite(float(reported)) and math.isclose(float(reported), cost, rel_tol=0, abs_tol=5.1e-9)
        except (TypeError, ValueError):
            is_reported = False
        cost_source = "provider" if is_reported else "estimated"
        if is_reported:
            cost = float(reported)
    live = GATEWAY_PROVIDER_MODE == "live"

    record_metrics(
        op,
        provider,
        metric_model_label(canonical),
        str(status),
        latency_ms,
        project_id=project_id,
        tokens_in=norm["tokens_in"],
        tokens_out=norm["tokens_out"],
        usd=cost,
    )
    log_usage(
        {
            "request_id": request_id,
            "project_id": project_id,
            "provider": provider,
            "model_id": canonical,
            "op": op,
            "status": status,
            "tokens_in": norm["tokens_in"],
            "tokens_out": norm["tokens_out"],
            "audio_tokens": norm["audio_tokens"],
            "cached_tokens": norm["cached_tokens"],
            "cache_write_tokens": norm["cache_write_tokens"],
            "cache_discount_usd": norm["cache_discount_usd"],
            "reasoning_tokens": norm["reasoning_tokens"],
            "image_tokens": norm["image_tokens"],
            "video_tokens": norm["video_tokens"],
            "audio_sec": norm["audio_seconds"],
            "images": images,
            "upstream_generation_id": gen_id,
            "upstream_provider": upstream_provider,
            "usd_estimate": cost,
            "latency_ms": latency_ms,
            "tags": tags or {},
            "api_key_label": api_key_label,
            "error_code": error_code,
            "provider_key_fingerprint": current_fingerprint() if live and provider == "openrouter" else None,
            "billing_live": live,
            "cost_source": cost_source,
        }
    )
    return norm
