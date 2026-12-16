from typing import Any, AsyncIterator, Dict, List, Tuple

import httpx
import os

from ..core.config import (
    OPENROUTER_CATALOG_OUTPUT_MODALITIES,
    UPSTREAM_CONNECT_TIMEOUT_S,
    UPSTREAM_STREAM_TIMEOUT_S,
    UPSTREAM_TIMEOUT_S,
)
from ..core.observability.logging_utils import get_logger, log_json

OPENROUTER_BASE = "https://openrouter.ai/api/v1"


def _strip_openrouter_prefix(model: str) -> str:
    """Recover OpenRouter's own model id from the catalog's prefixed spelling.

    The catalog stores `openrouter/` + OpenRouter's id, so one segment comes
    off. OpenRouter's own meta-models (`openrouter/auto`, `openrouter/free`)
    already begin with that segment upstream, so the sync's prefixing was a
    no-op for them and stripping would corrupt `openrouter/auto` into `auto` -
    a model id that does not exist. Those rows are exactly the single-slash
    ones, because every real model id is `vendor/name`.
    """
    if model.startswith("openrouter/") and model.count("/") > 1:
        return model.split("/", 1)[1]
    return model


def _apply_web_search(model: str, web_search: bool) -> str:
    """Append :online suffix if web_search is enabled."""
    if web_search and not model.endswith(":online"):
        return f"{model}:online"
    return model


# Anthropic rejects a thinking budget below 1024 tokens, and requires
# max_tokens > budget_tokens so the model has room left to write the answer.
MIN_THINKING_BUDGET = 1024

# Effort levels are resolved as a fraction of the request's output budget rather
# than as fixed constants, so a model with a 64k output window gets a
# proportionally larger thinking budget than one with 8k instead of every model
# sharing one hardcoded number.
_EFFORT_FRACTION = {
    "xhigh": 0.9,
    "high": 0.75,
    "medium": 0.5,
    "low": 0.25,
    "minimal": 0.1,
    "none": 0.0,
}
_DEFAULT_EFFORT_FRACTION = _EFFORT_FRACTION["high"]

# Used only when the caller pinned no output budget and the model's own maximum
# is unknown, so there is nothing to take a fraction of.
_FALLBACK_OUTPUT_BUDGET = 32000

_REASONING_EFFORT_MODELS = (
    "gemini-3",
    "gemini-2.5",
    "gemini-2.0-flash-thinking",
    "o1",
    "o3",
    "o4",
    "gpt-5",
    "grok",
)


def _resolve_thinking_budget(
    effort: str | None,
    budget_tokens: int | None,
    max_tokens: int | None,
) -> int:
    """Pick a thinking budget that fits inside the request's output budget.

    Returns 0 when thinking cannot be afforded at all, which callers treat as
    "do not send a thinking config". An explicit budget that would consume the
    whole output budget is trimmed rather than forwarded, because the model then
    spends everything reasoning and returns empty content - the
    reasoning_budget_exhausted case the gateway otherwise has to report back.
    """
    ceiling = max_tokens if max_tokens and max_tokens > 0 else _FALLBACK_OUTPUT_BUDGET

    if budget_tokens is None:
        fraction = _EFFORT_FRACTION.get(effort, _DEFAULT_EFFORT_FRACTION) if effort else _DEFAULT_EFFORT_FRACTION
        budget_tokens = int(ceiling * fraction)
    if budget_tokens <= 0:
        return 0

    # Reserve room for the visible answer: a tenth of the budget, never less
    # than the provider's own minimum unit of useful output. Keep this small
    # enough that it does not bind before the top effort levels do, or "xhigh"
    # and "high" collapse to the same budget.
    headroom = max(MIN_THINKING_BUDGET, ceiling // 10)
    budget_tokens = min(budget_tokens, ceiling - headroom)
    if budget_tokens < MIN_THINKING_BUDGET:
        return 0
    return budget_tokens


def _apply_reasoning(
    model: str,
    config: Dict[str, Any] | None,
    max_tokens: int | None = None,
) -> tuple[str, Dict[str, Any] | None, Dict[str, Any] | None]:
    """Apply reasoning/thinking mode to model. Returns (modified_model, thinking_config, reasoning_config).

    Unified handling for all reasoning-capable models:
    - DeepSeek: Uses :thinking suffix
    - Claude: Uses 'thinking' body param with {"type": "enabled", "budget_tokens": N}
    - Gemini 3, OpenAI o-series: Use 'reasoning' body param with {"effort": "high"} or {"max_tokens": N}

    User input can be:
    - {"enabled": true} - Enable with defaults
    - {"effort": "high"} - Effort level: xhigh/high/medium/low/minimal/none
    - {"budget_tokens": 5000} - Max tokens for reasoning
    - {"type": "enabled", "budget_tokens": N} - Claude-style (backwards compatible)

    max_tokens is the request's resolved output budget. Reasoning tokens are
    drawn from that same budget upstream, so every token-denominated reasoning
    setting is scaled to fit inside it.
    """
    if not config:
        return model, None, None

    model_lower = model.lower()

    # Extract user intent
    is_enabled = config.get("enabled", False) or config.get("type") == "enabled"
    effort = config.get("effort")  # xhigh, high, medium, low, minimal, none
    budget_tokens = config.get("budget_tokens") or config.get("max_tokens")

    # If nothing enabled, bail out
    if not is_enabled and not effort and not budget_tokens:
        return model, None, None

    # An explicit "none" effort disables reasoning regardless of model family.
    if effort == "none" and not budget_tokens:
        return model, None, None

    # --- DeepSeek: Uses :thinking suffix ---
    if "deepseek" in model_lower:
        if not model.endswith(":thinking"):
            return f"{model}:thinking", None, None
        return model, None, None

    # --- Claude: Uses 'thinking' body param ---
    if "claude" in model_lower or "anthropic" in model_lower:
        resolved = _resolve_thinking_budget(effort, budget_tokens, max_tokens)
        if not resolved:
            return model, None, None
        return model, {"type": "enabled", "budget_tokens": resolved}, None

    # --- Gemini 3, OpenAI o-series, Grok: Use 'reasoning' body param ---
    # These models prefer effort levels
    if any(x in model_lower for x in _REASONING_EFFORT_MODELS):
        reasoning_config: Dict[str, Any] = {}
        if effort:
            reasoning_config["effort"] = effort
        elif budget_tokens:
            resolved = _resolve_thinking_budget(None, budget_tokens, max_tokens)
            if resolved:
                reasoning_config["max_tokens"] = resolved
            else:
                reasoning_config["enabled"] = True
        else:
            # Default to enabled with high effort
            reasoning_config["enabled"] = True
        return model, None, reasoning_config

    # --- Fallback: Try 'thinking' if it looks like a thinking model ---
    if "thinking" in model_lower or "reason" in model_lower:
        resolved = _resolve_thinking_budget(effort, budget_tokens, max_tokens)
        if not resolved:
            return model, None, None
        return model, {"type": "enabled", "budget_tokens": resolved}, None

    # Not a recognized thinking model, but user requested reasoning - try reasoning param
    if effort:
        return model, None, {"effort": effort}
    if budget_tokens:
        resolved = _resolve_thinking_budget(None, budget_tokens, max_tokens)
        return model, None, {"max_tokens": resolved} if resolved else {"enabled": True}
    if is_enabled:
        return model, None, {"enabled": True}

    return model, None, None


def _output_budget_for(max_tokens: int | None, thinking_config: Dict[str, Any] | None) -> int | None:
    """Ensure the request carries an output budget large enough to think in.

    Anthropic rejects max_tokens <= thinking.budget_tokens. When the caller
    pinned no budget the gateway normally omits max_tokens entirely and lets the
    provider use the model maximum, but with thinking enabled an omitted
    max_tokens lets the upstream substitute a default smaller than the budget,
    which is a 400. Derive one that leaves room for the answer instead.
    """
    if not thinking_config:
        return max_tokens
    budget = int(thinking_config.get("budget_tokens") or 0)
    if budget <= 0:
        return max_tokens
    required = budget + max(MIN_THINKING_BUDGET, budget // 3)
    if max_tokens is None:
        return required
    return max(max_tokens, required)


# Backwards compatibility alias
def _apply_thinking(model: str, thinking: Dict[str, Any] | None) -> tuple[str, Dict[str, Any] | None]:
    """Legacy wrapper. Returns (model, thinking_config) - ignores reasoning_config."""
    model, thinking_cfg, _ = _apply_reasoning(model, thinking)
    return model, thinking_cfg


async def call_openrouter_chat(
    model: str,
    messages: List[Dict[str, Any]],
    temperature: float | None,
    max_tokens: int | None,
    web_search: bool = False,
    response_format: Dict[str, Any] | None = None,
    thinking: Dict[str, Any] | None = None,
    tools: List[Dict[str, Any]] | None = None,
    tool_choice: str | Dict[str, Any] | None = None,
    modalities: List[str] | None = None,
    api_key: str | None = None,
) -> Dict[str, Any]:
    api_key = api_key or os.getenv("OPENROUTER_API_KEY")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "X-Title": "Generative Gateway",
    }
    # Apply web search suffix and strip prefix
    effective_model = _apply_web_search(_strip_openrouter_prefix(model), web_search)
    # Apply reasoning mode (unified handler for all thinking-capable models)
    effective_model, thinking_config, reasoning_config = _apply_reasoning(effective_model, thinking, max_tokens)
    # Reasoning draws from the same output budget, so settle the budget after
    # the thinking config is known.
    max_tokens = _output_budget_for(max_tokens, thinking_config)
    body: Dict[str, Any] = {
        "model": effective_model,
        "messages": messages,
        "usage": {"include": True},  # Get detailed token breakdown (audio_tokens, cached_tokens, etc.)
    }
    if temperature is not None:
        body["temperature"] = temperature
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    if response_format is not None:
        body["response_format"] = response_format
    if thinking_config is not None:
        body["thinking"] = thinking_config
    if reasoning_config is not None:
        body["reasoning"] = reasoning_config
    if tools is not None:
        body["tools"] = tools
    if tool_choice is not None:
        body["tool_choice"] = tool_choice
    if modalities is not None:
        body["modalities"] = modalities
    timeout = httpx.Timeout(UPSTREAM_TIMEOUT_S, connect=UPSTREAM_CONNECT_TIMEOUT_S)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(f"{OPENROUTER_BASE}/chat/completions", headers=headers, json=body)
    return {"status_code": resp.status_code, "json": resp.json() if resp.content else {}, "headers": dict(resp.headers)}


async def call_openrouter_embeddings(model: str, inputs: List[str], api_key: str | None = None) -> Dict[str, Any]:
    api_key = api_key or os.getenv("OPENROUTER_API_KEY")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "X-Title": "Generative Gateway",
    }
    body: Dict[str, Any] = {
        "model": _strip_openrouter_prefix(model),
        "input": inputs,
    }
    timeout = httpx.Timeout(UPSTREAM_TIMEOUT_S, connect=UPSTREAM_CONNECT_TIMEOUT_S)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(f"{OPENROUTER_BASE}/embeddings", headers=headers, json=body)
    return {"status_code": resp.status_code, "json": resp.json() if resp.content else {}, "headers": dict(resp.headers)}


async def fetch_openrouter_models() -> Dict[str, Any]:
    """The full model catalog, across every output modality.

    Asks for `output_modalities` explicitly because the unfiltered listing is
    text-only. If OpenRouter rejects the configured modality set - which it does
    with a 400 for any value outside its own enum - fall back to the unfiltered
    listing rather than returning an error: a narrower catalog is recoverable,
    a failed sync that also trips the retirement guard is not.
    """
    api_key = os.getenv("OPENROUTER_API_KEY")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "X-Title": "Generative Gateway",
    }
    timeout = httpx.Timeout(UPSTREAM_TIMEOUT_S, connect=UPSTREAM_CONNECT_TIMEOUT_S)
    params = {"output_modalities": OPENROUTER_CATALOG_OUTPUT_MODALITIES}
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(f"{OPENROUTER_BASE}/models", headers=headers, params=params)
        if resp.status_code == 400:
            log_json(get_logger(), {
                "event": "model_sync_modality_filter_rejected",
                "output_modalities": OPENROUTER_CATALOG_OUTPUT_MODALITIES,
                "upstream_body": resp.text[:500],
                "action": "retrying without the filter; catalog will be text-only",
            })
            resp = await client.get(f"{OPENROUTER_BASE}/models", headers=headers)
    return {"status_code": resp.status_code, "json": resp.json() if resp.content else {}, "headers": dict(resp.headers)}


async def chat_stream_sse(
    model: str,
    messages: List[Dict[str, Any]],
    temperature: float | None,
    max_tokens: int | None,
    web_search: bool = False,
    response_format: Dict[str, Any] | None = None,
    thinking: Dict[str, Any] | None = None,
    tools: List[Dict[str, Any]] | None = None,
    tool_choice: str | Dict[str, Any] | None = None,
    modalities: List[str] | None = None,
    api_key: str | None = None,
):
    api_key = api_key or os.getenv("OPENROUTER_API_KEY")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "X-Title": "Generative Gateway",
    }
    # Apply web search suffix and strip prefix
    effective_model = _apply_web_search(_strip_openrouter_prefix(model), web_search)
    # Apply reasoning mode (unified handler for all thinking-capable models)
    effective_model, thinking_config, reasoning_config = _apply_reasoning(effective_model, thinking, max_tokens)
    # Reasoning draws from the same output budget, so settle the budget after
    # the thinking config is known.
    max_tokens = _output_budget_for(max_tokens, thinking_config)
    body: Dict[str, Any] = {
        "model": effective_model,
        "messages": messages,
        "stream": True,
        "usage": {"include": True},  # Get detailed token breakdown
    }
    if temperature is not None:
        body["temperature"] = temperature
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    if response_format is not None:
        body["response_format"] = response_format
    if thinking_config is not None:
        body["thinking"] = thinking_config
    if reasoning_config is not None:
        body["reasoning"] = reasoning_config
    if tools is not None:
        body["tools"] = tools
    if tool_choice is not None:
        body["tool_choice"] = tool_choice
    if modalities is not None:
        body["modalities"] = modalities
    timeout = httpx.Timeout(UPSTREAM_STREAM_TIMEOUT_S, connect=UPSTREAM_CONNECT_TIMEOUT_S)
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream("POST", f"{OPENROUTER_BASE}/chat/completions", headers=headers, json=body) as r:
            # If upstream rejects, raise so caller can emit an error SSE
            if r.status_code >= 400:
                try:
                    # try to grab a small snippet of the error body
                    content = await r.aread()
                    snippet = content.decode("utf-8", errors="ignore")[:500]
                except Exception:
                    snippet = ""
                raise RuntimeError(f"upstream_status={r.status_code} {snippet}")
            async for line in r.aiter_lines():
                if not line:
                    continue
                # openai-like: lines start with 'data: {json}'
                if line.startswith("data:"):
                    yield line[5:].strip()



# ─────────────────────────────────────────────────────────────────────────────
# Transparent OpenAI-compatible passthrough
#
# Deliberately shares nothing with call_openrouter_chat above. That function's
# whole job is to translate the gateway's unified schema into an OpenRouter body
# - reasoning config, :online suffixes, output-budget arithmetic. This one's job
# is to not do any of that. Merging them is how the native ergonomics end up
# silently applied to a passthrough request.
# ─────────────────────────────────────────────────────────────────────────────

def _proxy_headers(api_key: str | None) -> Dict[str, str]:
    """Headers for a passthrough call.

    Use the caller's provider key when supplied, otherwise server-side config.
    The caller's gateway bearer token authenticates them against this gateway
    and must never be forwarded to OpenRouter.
    """
    return {
        "Authorization": f"Bearer {api_key or os.getenv('OPENROUTER_API_KEY')}",
        "Content-Type": "application/json",
        "X-Title": "Generative Gateway",
    }


# Response headers that describe the transport hop we are terminating rather
# than the payload we are relaying. httpx has already decompressed the body, so
# relaying Content-Encoding alongside decompressed bytes breaks every client;
# Content-Length and the framing headers are equally ours to re-derive.
_HOP_BY_HOP = {
    "content-encoding",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "upgrade",
}


def passthrough_headers(upstream: Dict[str, str]) -> Dict[str, str]:
    """Filter upstream response headers down to the ones safe to relay."""
    return {k: v for k, v in upstream.items() if k.lower() not in _HOP_BY_HOP}


async def proxy_chat(body: Dict[str, Any], api_key: str | None = None) -> Tuple[int, bytes, Dict[str, str]]:
    """POST a caller-supplied body to OpenRouter verbatim.

    Returns (status_code, raw_body_bytes, response_headers). The body is
    returned as bytes rather than parsed JSON so an upstream error payload
    reaches the caller exactly as OpenRouter wrote it, including fields this
    gateway has never heard of.
    """
    timeout = httpx.Timeout(UPSTREAM_TIMEOUT_S, connect=UPSTREAM_CONNECT_TIMEOUT_S)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            f"{OPENROUTER_BASE}/chat/completions",
            headers=_proxy_headers(api_key),
            json=body,
        )
    return resp.status_code, resp.content, dict(resp.headers)


async def proxy_chat_stream(
    body: Dict[str, Any], api_key: str | None = None
) -> AsyncIterator[Tuple[int, bytes, Dict[str, str]]]:
    """Stream a caller-supplied body to OpenRouter and yield raw SSE bytes.

    Yields (status, chunk, headers). The first yielded tuple carries the status
    and headers with an empty chunk so the caller can decide whether it is
    relaying a stream or an error before any body bytes are committed; every
    subsequent tuple carries raw bytes to forward untouched. Chunk boundaries
    are whatever the wire gave us - no reframing, no re-encoding.
    """
    timeout = httpx.Timeout(UPSTREAM_STREAM_TIMEOUT_S, connect=UPSTREAM_CONNECT_TIMEOUT_S)
    headers = _proxy_headers(api_key)
    headers["Accept"] = "text/event-stream"
    async with httpx.AsyncClient(timeout=timeout) as client:
        async with client.stream(
            "POST", f"{OPENROUTER_BASE}/chat/completions", headers=headers, json=body
        ) as r:
            if r.status_code >= 400:
                # Error bodies are not streams; read it whole so the caller can
                # relay the real status and payload instead of an empty stream.
                content = await r.aread()
                yield r.status_code, content, dict(r.headers)
                return
            yield r.status_code, b"", dict(r.headers)
            async for chunk in r.aiter_raw():
                if chunk:
                    yield r.status_code, chunk, {}


# ─────────────────────────────────────────────────────────────────────────────
# Account credit / key introspection
#
# Two endpoints answering two different questions, and conflating them
# misreports headroom:
#   /credits  - account-scoped purchased vs spent. The balance.
#   /key      - key-scoped: its own spend limit, its own lifetime usage, and the
#               daily/weekly/monthly rollups OpenRouter already computes.
# A key with no limit can spend the whole account balance; a key with a limit is
# bounded by the smaller of the two.
# ─────────────────────────────────────────────────────────────────────────────

async def fetch_openrouter_credits(api_key: str) -> Dict[str, Any]:
    """Account-level credits for whichever account this key belongs to."""
    timeout = httpx.Timeout(UPSTREAM_TIMEOUT_S, connect=UPSTREAM_CONNECT_TIMEOUT_S)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(
            f"{OPENROUTER_BASE}/credits",
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        )
    return {"status_code": resp.status_code, "json": resp.json() if resp.content else {}}


async def fetch_openrouter_key_info(api_key: str) -> Dict[str, Any]:
    """Key-level limit, usage, and rollups for the presented key."""
    timeout = httpx.Timeout(UPSTREAM_TIMEOUT_S, connect=UPSTREAM_CONNECT_TIMEOUT_S)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(
            f"{OPENROUTER_BASE}/key",
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        )
    return {"status_code": resp.status_code, "json": resp.json() if resp.content else {}}


async def fetch_openrouter_activity(api_key: str) -> Dict[str, Any]:
    """Completed UTC daily spending; may require a management credential."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(20, connect=UPSTREAM_CONNECT_TIMEOUT_S)) as client:
        resp = await client.get(f"{OPENROUTER_BASE}/activity", headers={"Authorization": f"Bearer {api_key}"})
    return {"status_code": resp.status_code, "json": resp.json() if resp.content else {}}
