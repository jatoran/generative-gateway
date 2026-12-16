import json
from datetime import datetime, timezone, timedelta
import time
import uuid
from typing import Any, Dict, List, Optional
import math

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse, JSONResponse

from ..core.auth import ensure_project, enforce_auth_headers
from ..core.budget import require_budget
from ..core.config import GATEWAY_PROVIDER_MODE, load_provider_catalog, provider_limits, MAX_REQUEST_BYTES, MAX_TOKENS_OUT
from ..core.db import DB, _db_lock, get_model_max_output, get_model_pricing, idem_get, idem_put, list_models, log_usage, prices_table, recent_usage, summary_usage, query_usage, project_usage_rollup, budget_check
from ..core.db import create_session, get_session, list_sessions, delete_session, add_session_message, get_session_messages
from ..core.metrics import record_metrics, streams_active
from ..core.rate_limit import check_rate_limit
from ..core.routing import (
    select_model,
    canonical_model_id,
    can_attempt,
    record_failure,
    record_success,
    circuit_state,
    TRANSPORT_FAILURE_STATUS,
)
from ..core.usage import mask_provider_api_key as _mask_provider_api_key
from ..core.usage import record_call
from ..core.modalities import check_route, route_for_modalities
from ..core.errors import upstream_failure
from ..core.sse import stream_tokens_mock, sse_event
from ..core.schemas import (
    ChatRequest,
    ChatResponse,
    CompleteRequest,
    CompleteResponse,
    EmbeddingsRequest,
    EmbeddingsResponse,
    EstimateRequest,
    EstimateResponse,
    SessionInfo,
    SessionDetail,
    SessionMessage,
)
from ..adapters.openrouter import call_openrouter_chat, call_openrouter_embeddings, chat_stream_sse
from ..core.resilience import retry_with_backoff, hedged_call
from ..core.validation import validate_tools, validate_json_mode, validate_attachments
from ..core.observability.trace_utils import get_tracer
from ..core.observability.logging_utils import get_logger, log_json


router = APIRouter(prefix="/v1")


def now_ms() -> int:
    return int(time.time() * 1000)


def _extract_price_usd(pricing: dict, keys: list[str]) -> float:
    """Extract a per-token price as float from pricing JSON.
    OpenRouter returns prices per-token (e.g., "0.00003"). Accepts either nested
    dicts with price_usd/usd/per_1k_tokens or direct numeric values (strings or floats).
    """
    try:
        for k in keys:
            if k not in pricing:
                continue
            v = pricing.get(k)
            if v is None:
                continue
            if isinstance(v, dict):
                for kk in ("price_usd", "usd", "per_1k_tokens", "price"):
                    if kk in v and v[kk] is not None:
                        return float(v[kk])
            else:
                # OpenRouter sends -1 for a router whose price varies per call.
                return max(0.0, float(v))
    except Exception:
        return 0.0
    return 0.0


async def _guard_transport(call, *, op: str, model: str, request_id: str, project_id: str | None):
    """Run an upstream call, turning a transport failure into a status.

    httpx raises on timeout, connection reset, and DNS failure.
    `retry_with_backoff` only ever inspected status codes, and nothing in the
    request handler caught exceptions, so any of those escaped the whole
    pipeline and FastAPI turned it into a bare 500 - no error envelope, no
    routing record, and no usage row for a call that may well have been billed
    upstream. Mapping it to a synthetic retryable status puts it back inside the
    machinery that already knows how to retry, fall back, and report.
    """
    try:
        return await call()
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        log_json(get_logger(), {
            "event": "upstream_transport_error",
            "op": op,
            "request_id": request_id,
            "project_id": project_id,
            "model_id": model,
            "error": detail,
        })
        return TRANSPORT_FAILURE_STATUS, {
            "error": {
                "code": "upstream_transport_error",
                "message": detail,
                "type": "upstream_transport_error",
            }
        }


def _lookup_stable_variant(model_id: str) -> str | None:
    """Return a stable variant (provider/canonical_slug) for a model_id if present in DB."""
    try:
        with _db_lock:
            cur = DB.execute("SELECT provider, canonical_slug FROM models WHERE model_id = ?", (model_id,))
            row = cur.fetchone()
            if row and row["canonical_slug"]:
                provider = row["provider"] or "openrouter"
                canonical_slug = row["canonical_slug"]
                return f"{provider}/{canonical_slug}"
    except Exception:
        return None
    return None


def _serialize_content(content):
    """Serialize message content, handling both strings and ContentPart lists."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if hasattr(part, 'model_dump'):
                parts.append(part.model_dump())
            elif isinstance(part, dict):
                parts.append(part)
            else:
                parts.append(str(part))
        return parts
    return str(content)


def _coerce_provider_text(value: Any) -> str:
    """Normalize a provider message 'content' field to a string.

    Providers legitimately send a null content: a reasoning model whose
    reasoning phase exhausts the output budget returns
    ``{"content": null, "reasoning": "..."}`` with finish_reason "length".
    Some providers also send content as an array of parts. Neither is an
    error, but both must become a string before the value reaches the
    response schema (output_text is typed str) or the session_messages
    INSERT (content is NOT NULL).
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for part in value:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, dict) and part.get("text") is not None:
                parts.append(str(part.get("text")))
        return "".join(parts)
    return str(value)


def _resolve_max_output_tokens(requested: int | None, model_id: str) -> int | None:
    """Resolve the output budget to send upstream for one attempt.

    The gateway imposes no ceiling of its own by default: MAX_TOKENS_OUT is
    unset, so a caller asking for a large budget gets it, and a caller asking
    for nothing gets the model's advertised maximum. Setting MAX_TOKENS_OUT
    reinstates a hard clamp over both paths.

    Returns None only when the caller pinned nothing, no ceiling is configured,
    and the model's maximum is unknown - in that case the adapter omits
    max_tokens entirely and the provider applies the model default.

    Resolving per attempt matters because routing may fall back to a different
    model whose maximum differs from the one originally selected.
    """
    ceiling = MAX_TOKENS_OUT
    if requested is not None:
        if ceiling and requested > ceiling:
            # The caller asked for more than the operator allows. Returning a
            # smaller budget than requested changes the answer they get, so it
            # has to be reconstructable from the logs.
            log_json(get_logger(), {
                "event": "output_budget_clamped",
                "model_id": model_id,
                "requested_max_output_tokens": requested,
                "gateway_ceiling": ceiling,
                "effective_max_output_tokens": ceiling,
            })
            return ceiling
        return requested
    advertised = get_model_max_output(model_id)
    if advertised and ceiling:
        return min(advertised, ceiling)
    return advertised or ceiling


def _classify_truncation(
    finish_reason: str | None,
    content: str,
    reasoning: str | None,
    tokens_out: int,
    reasoning_tokens: int = 0,
) -> tuple[bool, str | None]:
    """Decide whether a completed upstream call was cut short, and why.

    Returns (truncated, truncation_reason). Callers use this to distinguish a
    genuinely empty answer from one the model never got to write, so they can
    retry with a larger budget instead of parsing an empty string.

    Reasons:
      reasoning_budget_exhausted - the reasoning phase consumed the whole
          output budget; no visible content was produced.
      max_output_tokens - the model hit the requested output cap mid-answer.
      content_filter - upstream withheld the content.
      max_tokens_out - the gateway's own MAX_TOKENS_OUT ceiling was exceeded.
    """
    fr = (finish_reason or "").strip().lower()
    has_content = bool((content or "").strip())
    reasoning_only = not has_content and (bool((reasoning or "").strip()) or reasoning_tokens > 0)

    if reasoning_only:
        # Whether or not the provider labels it "length", a reply with reasoning
        # and no content means the budget ran out during the reasoning phase.
        return True, "reasoning_budget_exhausted"
    if fr == "length":
        return True, "max_output_tokens"
    if fr == "content_filter":
        return True, "content_filter"
    if MAX_TOKENS_OUT is not None and tokens_out > MAX_TOKENS_OUT:
        return True, "max_tokens_out"
    return False, None


def _log_truncation(op: str, *, request_id: str, project_id: str | None, model: str,
                    reason: str | None, finish_reason: str | None, content_len: int,
                    reasoning_len: int, tokens_out: int, reasoning_tokens: int, usd: float,
                    max_output_tokens: int | None = None) -> None:
    """Emit a structured record for any upstream reply we had to flag as cut short.

    These calls are billed by the provider but return little or nothing to the
    caller, so they need to be reconstructable after the fact.
    """
    try:
        log_json(get_logger(), {
            "event": "response_truncated",
            "op": op,
            "request_id": request_id,
            "project_id": project_id,
            "model_id": model,
            "truncation_reason": reason,
            "provider_finish_reason": finish_reason,
            "content_chars": content_len,
            "reasoning_chars": reasoning_len,
            "tokens_out": tokens_out,
            "reasoning_tokens": reasoning_tokens,
            "max_output_tokens": max_output_tokens,
            "usd_estimate": usd,
        })
    except Exception:
        pass


def _build_messages(payload) -> List[Dict[str, Any]]:
    """Build message list, prepending system_prompt if provided."""
    msgs = []
    for m in payload.messages:
        msgs.append({"role": m.role, "content": _serialize_content(m.content)})
    if payload.system_prompt:
        msgs.insert(0, {"role": "system", "content": payload.system_prompt})
    return msgs


def _build_messages_with_session(payload, project_id: str) -> tuple[List[Dict[str, Any]], str]:
    """Build message list with session history. Returns (messages, session_id).
    
    If session_id is provided:
      - Validates session belongs to project
      - Loads existing messages from DB
      - Appends new messages from payload
    
    If no session_id:
      - Creates a new session
      - Returns new session_id
    """
    session_id = payload.session_id
    
    if session_id:
        # Load existing session
        session = get_session(session_id)
        if not session:
            raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
        if session["project_id"] != project_id:
            raise HTTPException(status_code=403, detail="Session belongs to different project")
        
        # Build messages from session history
        history_msgs = get_session_messages(session_id)
        msgs = []
        
        # Include system prompt from session or payload
        system_prompt = payload.system_prompt or session.get("system_prompt")
        if system_prompt:
            msgs.append({"role": "system", "content": system_prompt})
        
        # Add historical messages (skip system messages, they're added above).
        # Skip empty assistant turns: a reasoning-only reply is persisted with
        # content "" for an accurate record, but replaying it as history adds
        # nothing and providers reject empty assistant content.
        for m in history_msgs:
            if m["role"] == "system":
                continue
            content = m["content"] or ""
            if m["role"] == "assistant" and not content.strip():
                continue
            msgs.append({"role": m["role"], "content": content})
        
        # Append new messages from payload
        for m in payload.messages:
            msgs.append({"role": m.role, "content": _serialize_content(m.content)})
    else:
        # Create new session
        session_id = f"sess_{uuid.uuid4().hex[:12]}"
        create_session(
            session_id=session_id,
            project_id=project_id,
            model_id=payload.model,
            system_prompt=payload.system_prompt,
        )
        
        # Build messages normally
        msgs = []
        if payload.system_prompt:
            msgs.append({"role": "system", "content": payload.system_prompt})
        for m in payload.messages:
            msgs.append({"role": m.role, "content": _serialize_content(m.content)})
    
    return msgs, session_id


def _store_session_messages(session_id: str, user_messages: List, assistant_content: str, reasoning: str = None, annotations: List = None, images: List = None):
    """Store user message(s) and assistant response in session.

    The assistant turn is persisted even when its content is empty (a
    reasoning-only reply), so the session history reflects what actually
    happened rather than silently dropping the turn. The reasoning text is
    kept alongside it in the reasoning column.
    """
    # Store user messages
    for m in user_messages:
        if hasattr(m, 'role'):  # Pydantic model
            content = m.content
        else:  # dict
            content = m["content"]

        # Extract text content if content is an array
        if isinstance(content, list):
            # Find text part(s) and concatenate
            text_parts = []
            attachment_count = 0
            for part in content:
                if isinstance(part, dict):
                    if part.get("type") == "text":
                        text_parts.append(part.get("text", ""))
                    elif part.get("type") in ("image_url", "file"):
                        attachment_count += 1
                elif hasattr(part, 'text'):  # TextPart model
                    text_parts.append(part.text)
                else:
                    attachment_count += 1
            content = " ".join(text_parts)
            if attachment_count > 0:
                content += f" [+{attachment_count} attachment{'s' if attachment_count > 1 else ''}]"
        
        role = m.role if hasattr(m, 'role') else m["role"]
        add_session_message(session_id, role, _coerce_provider_text(content))

    # Store assistant response with images. assistant_content may be "" for a
    # reasoning-only reply; persist the turn anyway so history stays complete.
    add_session_message(
        session_id,
        "assistant",
        _coerce_provider_text(assistant_content),
        reasoning=reasoning,
        annotations=annotations,
        images=images,
    )


def _guard_chat_modality(model_id: str, project_id: str | None) -> None:
    """Refuse a model that `/chat/completions` cannot serve.

    A decisions, embeddings, rerank, speech, transcription, or video model is
    rejected by OpenRouter's chat endpoint with a 400 the caller cannot act on
    ("... is a decisions model and cannot be used with the chat/completions
    endpoint"). Catching it here costs no upstream round trip and names the
    gateway route that does serve the model. A model the catalog has not synced
    passes through, so a just-launched model is never blocked by a stale sync.
    """
    mismatch = check_route(model_id, "/v1/chat")
    if mismatch is None:
        return
    log_json(get_logger(), {
        "event": "modality_route_mismatch",
        "op": "chat",
        "project_id": project_id,
        **mismatch,
    })
    raise HTTPException(status_code=400, detail=mismatch["message"])


def _guard_embedding_modality(model_id: str, project_id: str | None) -> None:
    """Refuse a non-embedding model on the embeddings route."""
    mismatch = check_route(model_id, "/v1/embeddings")
    if mismatch is None:
        return
    log_json(get_logger(), {
        "event": "modality_route_mismatch",
        "op": "embeddings",
        "project_id": project_id,
        **mismatch,
    })
    raise HTTPException(status_code=400, detail=mismatch["message"])


def _calculate_web_search_cost(model_id: str, web_search: bool) -> float:
    """Calculate the additional cost for web search if enabled."""
    if not web_search:
        return 0.0
    pricing = get_model_pricing(model_id) or {}
    # OpenRouter web_search pricing is per-search (not per-token)
    web_price = pricing.get("web_search")
    if web_price is not None:
        try:
            return float(web_price)
        except (ValueError, TypeError):
            pass
    # Default Exa search cost is $0.01 per search
    return 0.01


@router.post(
    "/chat",
    response_model=ChatResponse,
    summary="Chat completion",
    description=(
        "Chat-style completion over a list of messages. Supports optional tools, routing, "
        "JSON-mode, and SSE streaming when 'stream=true'. Requires 'X-Project-Id' header for most calls."
    ),
    tags=["chat"],
)
async def chat(
    payload: ChatRequest,
    request: Request,
    response_obj: Response,
    x_project_id: Optional[str] = Header(default=None, alias="X-Project-Id"),
    x_api_key: Optional[str] = Header(default=None, alias="X-Api-Key"),
    x_signature: Optional[str] = Header(default=None, alias="X-Signature"),
    x_ab_bucket: Optional[str] = Header(default=None, alias="X-AB-Bucket"),
    x_provider_api_key: Optional[str] = Header(default=None, alias="X-Provider-Api-Key"),
):
    ensure_project(x_project_id)
    # Enforce request size cap
    body_bytes = await request.body()
    if len(body_bytes) > MAX_REQUEST_BYTES:
        raise HTTPException(status_code=413, detail="Request too large")
    # Optional API key/HMAC enforcement based on stored credentials
    await enforce_auth_headers(x_project_id, body_bytes, x_api_key, x_signature)
    # Validate tools/json_mode
    validate_tools(payload.tools or [], payload.tool_choice)
    validate_json_mode(payload.json_mode, [m.model_dump() for m in payload.messages])
    api_key_label = _mask_provider_api_key(x_provider_api_key)
    allowed, remaining, reset_sec = check_rate_limit(x_project_id)
    if not allowed:
        raise HTTPException(status_code=429, detail="Rate limit exceeded")
    if payload.stream:
        require_budget(x_project_id, payload.provider or "openrouter", "chat")
        return await _chat_stream(payload, request, response_obj, x_project_id, remaining, reset_sec, provider_api_key=x_provider_api_key, api_key_label=api_key_label)

    start = now_ms()
    model_used = select_model(payload.provider or "openrouter", payload.model, payload.routing)
    _guard_chat_modality(model_used, x_project_id)

    idem = request.headers.get("Idempotency-Key")
    cached = idem_get("/v1/chat", idem) if idem else None
    if cached:
        response_obj.headers["X-RateLimit-Reset"] = str(reset_sec)
        response_obj.headers["X-Remaining-Credits"] = str(remaining)
        return cached

    # Dry-run: estimate tokens/cost without calling upstream
    if getattr(payload, "dry_run", False):
        msgs = [m.model_dump() for m in payload.messages]
        tokens_in = math.ceil(sum(len(m["content"]) for m in msgs if isinstance(m, dict) and isinstance(m.get("content"), str)) / 4)
        max_tokens = _resolve_max_output_tokens(payload.max_output_tokens, model_used)
        pricing = get_model_pricing(model_used) or {}
        in_price = _extract_price_usd(pricing, ["prompt_token", "prompt", "input"])  # per token
        out_price = _extract_price_usd(pricing, ["completion_token", "completion", "output"])  # per token
        # A None budget means neither the caller nor the catalog pinned one, so
        # the worst-case output cost is unknown; estimate input cost only rather
        # than inventing a number.
        usd = round(tokens_in * in_price + (max_tokens or 0) * out_price, 8)
        elapsed = now_ms() - start
        resp = ChatResponse(
            request_id=str(uuid.uuid4()),
            provider=payload.provider or "openrouter",
            model_used=model_used,
            output={"role": "assistant", "content": ""},
            tokens_in=tokens_in,
            tokens_out=0,
            usd_estimate=usd,
            latency_ms=elapsed,
            routing=[{"provider": payload.provider or "openrouter", "model": model_used, "status": "dry_run"}],
            truncated=False,
            truncation_reason=None,
        )
        response_obj.headers["X-RateLimit-Reset"] = str(reset_sec)
        response_obj.headers["X-Remaining-Credits"] = str(remaining)
        return resp.model_dump() | {
            "estimates": {
                "tokens_in_estimate": tokens_in,
                "max_output_tokens_enforced": max_tokens,
                "cost_estimate_usd": usd,
            },
            "dry_run": True,
        }

    require_budget(x_project_id, payload.provider or "openrouter", "chat")
    audio_tokens = 0  # Track audio tokens for cost calculation
    # Raw upstream usage object and response envelope, kept so the ledger can
    # record the cache breakdown and the upstream generation id. Stay None in
    # mock mode, where there is no upstream call to attribute.
    live_usage: Dict[str, Any] | None = None
    live_response: Dict[str, Any] | None = None
    if GATEWAY_PROVIDER_MODE == "live":
        tracer = get_tracer()
        # Build messages with session support
        msgs, session_id = _build_messages_with_session(payload, x_project_id)
        # Validate attachments before sending to provider
        validate_attachments(model_used, msgs)
        web_search = payload.web_search or False
        response_format = payload.response_format.model_dump(by_alias=True) if payload.response_format else None
        thinking = payload.thinking  # Extended thinking config
        attempts: List[Dict[str, Any]] = []
        selected = model_used
        allow = (payload.routing or {}).get("allow") if payload.routing else None
        max_hops = int((payload.routing or {}).get("max_hops", 0)) if payload.routing else 0
        hedge_after_ms = int((payload.routing or {}).get("hedge_after_ms", 0)) if payload.routing else 0
        models_to_try = [selected] + ([m for m in (allow or []) if m != selected] if allow else [])
        success_data = None
        # One id for the whole request, so the transport-error log line, the
        # failure envelope, the usage row, and the response all agree. It used
        # to be minted separately in each of those places.
        req_id = str(uuid.uuid4())
        last_error: tuple[int, Dict[str, Any]] | None = None
        for hop, model_try in enumerate(models_to_try[: max_hops + 1]):
            if not can_attempt(payload.provider or "openrouter", model_try):
                continue
            start_try = now_ms()
            max_tokens = _resolve_max_output_tokens(payload.max_output_tokens, model_try)
            async def do_call():
                with tracer.start_as_current_span("openrouter.chat"):
                    pr = await call_openrouter_chat(model_try, msgs, payload.temperature, max_tokens, web_search=web_search, response_format=response_format, thinking=thinking, tools=payload.tools, tool_choice=payload.tool_choice, modalities=payload.modalities, api_key=x_provider_api_key)
                    return pr["status_code"], pr.get("json") or {}
            guarded = lambda: _guard_transport(
                do_call, op="chat", model=model_try, request_id=req_id, project_id=x_project_id
            )
            if hedge_after_ms > 0:
                status, data = await hedged_call(guarded, hedge_after_ms=hedge_after_ms)
            else:
                status, data = await retry_with_backoff(guarded)
            elapsed_try = now_ms() - start_try
            attempts.append({"provider": payload.provider or "openrouter", "model": model_try, "status": str(status), "latency_ms": elapsed_try})
            if status < 400:
                record_success(payload.provider or "openrouter", model_try)
                success_data = (model_try, data, elapsed_try)
                break
            else:
                record_failure(payload.provider or "openrouter", model_try, status)
                last_error = (status, data)
                # Try a stable variant once if available
                try:
                    stable = _lookup_stable_variant(model_try)
                except Exception:
                    stable = None
                if stable and stable != model_try:
                    start_stable = now_ms()
                    max_tokens_stable = _resolve_max_output_tokens(payload.max_output_tokens, stable)
                    async def do_call_stable():
                        with tracer.start_as_current_span("openrouter.chat"):
                            pr2 = await call_openrouter_chat(stable, msgs, payload.temperature, max_tokens_stable, web_search=web_search, response_format=response_format, thinking=thinking, tools=payload.tools, tool_choice=payload.tool_choice, modalities=payload.modalities, api_key=x_provider_api_key)
                            return pr2["status_code"], pr2.get("json") or {}
                    guarded_stable = lambda: _guard_transport(
                        do_call_stable, op="chat", model=stable, request_id=req_id, project_id=x_project_id
                    )
                    if hedge_after_ms > 0:
                        status2, data2 = await hedged_call(guarded_stable, hedge_after_ms=hedge_after_ms)
                    else:
                        status2, data2 = await retry_with_backoff(guarded_stable)
                    elapsed_stable = now_ms() - start_stable
                    attempts.append({"provider": payload.provider or "openrouter", "model": stable, "status": str(status2), "latency_ms": elapsed_stable})
                    if status2 < 400:
                        record_success(payload.provider or "openrouter", stable)
                        success_data = (stable, data2, elapsed_stable)
                        break
                    record_failure(payload.provider or "openrouter", stable, status2)
                    last_error = (status2, data2)
                continue
        if not success_data:
            up_status, up_body = last_error if last_error else (None, {})
            breaker = circuit_state(payload.provider or "openrouter", selected)
            # An empty `attempts` list means every candidate was skipped by the
            # breaker, which is a completely different situation from a provider
            # that answered badly. It used to be indistinguishable.
            if not attempts and breaker["open"]:
                message = "All candidate models are circuit-broken; no upstream call was attempted"
            elif up_status == TRANSPORT_FAILURE_STATUS:
                message = "Upstream transport failure (timeout or connection error)"
            else:
                message = "Provider error after retries"
            # A rejected body and a broken provider are different outcomes and
            # used to be reported identically, as a retryable 502. A client
            # obeying that envelope re-sent a request that could never succeed.
            http_status, env = upstream_failure(
                req_id,
                provider=payload.provider or "openrouter",
                model=selected,
                upstream_status=up_status,
                upstream_body=up_body,
                attempts=attempts,
                message=message,
                circuit_open=breaker["open"],
            )
            # A failed call is still part of the ledger. Previously the 502 path
            # wrote nothing, so upstream failures were invisible in usage and in
            # the metrics counters alike.
            record_call(
                request_id=req_id,
                project_id=x_project_id,
                op="chat",
                provider=payload.provider or "openrouter",
                model_id=selected,
                status=up_status or http_status,
                latency_ms=now_ms() - start,
                usage=None,
                usd=0.0,
                tags=dict(payload.tags or {}),
                api_key_label=api_key_label,
                error_code=env["error"]["code"],
            )
            return JSONResponse(status_code=http_status, content=env)
        model_used2, data, elapsed2 = success_data
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message", {})
        # NB: message["content"] is explicitly null (not absent) when a reasoning
        # model spends its whole output budget thinking, so a .get() default
        # would not catch it. Normalize before it reaches the response schema
        # or the session_messages INSERT.
        content = _coerce_provider_text(message.get("content"))
        finish_reason = choice.get("finish_reason") or choice.get("native_finish_reason")
        reasoning = message.get("reasoning") or message.get("reasoning_content")
        annotations = message.get("annotations")  # Web search citations
        # Debug log for image response structure
        if message.get("images"):
            import logging
            logging.getLogger("gateway").info(f"Raw images from OpenRouter: {message.get('images')}")
        usage = data.get("usage") or {}
        live_usage = usage
        live_response = data
        tokens_in = int(usage.get("prompt_tokens") or 0)
        tokens_out = int(usage.get("completion_tokens") or 0)
        # Extract audio tokens from detailed breakdown (OpenRouter returns this when usage.include=true)
        prompt_details = usage.get("prompt_tokens_details") or {}
        audio_tokens = int(prompt_details.get("audio_tokens") or 0)
        completion_details = usage.get("completion_tokens_details") or {}
        reasoning_tokens = int(completion_details.get("reasoning_tokens") or 0)
        # Authoritative cost: OpenRouter returns the actual amount charged in
        # usage.cost (credits == USD) because the adapter sends usage.include=true.
        # This reflects the specific upstream provider that served the request,
        # which varies per call for multi-provider model slugs (e.g. DeepSeek V4
        # Pro served by Novita vs Alibaba vs GMICloud at different prices).
        usd = float(usage.get("cost") or 0.0)
        provider_returned_cost = usage.get("cost") is not None
        # A reply the model never got to write is still a billed round trip.
        # Surface it as a normal 200 carrying truncated/truncation_reason so the
        # caller can retry with a bigger budget instead of guessing.
        truncated, trunc_reason = _classify_truncation(
            finish_reason, content, reasoning, tokens_out, reasoning_tokens
        )
        # If provider gave zero tokens, derive a minimal estimate from lengths.
        # (A duplicate of this block referencing payload.prompt used to sit here;
        # ChatRequest has no prompt field, so it raised AttributeError on exactly
        # the zero-token responses it was meant to handle.)
        if (tokens_in + tokens_out) == 0:
            approx_in = math.ceil(sum(len(m.get("content", "")) for m in msgs if isinstance(m, dict) and isinstance(m.get("content"), str)) / 4) if msgs else 0
            approx_out = math.ceil(len(content) / 4) if content else 0
            tokens_in = max(tokens_in, approx_in)
            tokens_out = max(tokens_out, approx_out)
        # Fallback USD estimate if provider didn't return cost
        if not provider_returned_cost and (tokens_in > 0 or tokens_out > 0 or audio_tokens > 0):
            pricing = get_model_pricing(model_used2) or {}
            in_price = _extract_price_usd(pricing, ["prompt_token", "prompt", "input"])  # per token
            out_price = _extract_price_usd(pricing, ["completion_token", "completion", "output"])  # per token
            audio_price = _extract_price_usd(pricing, ["audio"])  # per audio token
            if in_price or out_price or audio_price:
                usd = round(tokens_in * in_price + tokens_out * out_price + audio_tokens * audio_price, 8)
        # Web search cost: a provider-returned cost already includes any web-search
        # surcharge, so only add an estimate when we fell back to the price table.
        web_search_cost = _calculate_web_search_cost(model_used2, web_search) if web_search else None
        if web_search_cost and not provider_returned_cost:
            usd = round(usd + web_search_cost, 8)
        # Extract real tool_calls from response message
        tool_calls = message.get("tool_calls") or []
        # Extract images from response message (for image generation models)
        # OpenRouter may return images as { imageUrl: { url: "..." } } or { url: "..." } or { b64_json: "..." }
        raw_images = message.get("images") or []
        images = []
        for img in raw_images:
            if isinstance(img, dict):
                # Try different possible image URL locations
                url = (
                    img.get("url") or 
                    (img.get("imageUrl") or {}).get("url") or
                    (img.get("image_url") or {}).get("url")
                )
                # Handle base64 inline images
                b64 = img.get("b64_json")
                if b64 and not url:
                    url = f"data:image/png;base64,{b64}"
                if url:
                    images.append({"url": url})
        resp = ChatResponse(
            request_id=req_id,
            provider=payload.provider or "openrouter",
            model_used=model_used2,
            output={"role": "assistant", "content": content, "reasoning": reasoning, "tool_calls": tool_calls, "images": images, "finish_reason": finish_reason},
            annotations=annotations,
            web_search_cost=web_search_cost,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            usd_estimate=round(usd, 8),
            latency_ms=elapsed2,
            routing=attempts,
            truncated=truncated,
            truncation_reason=trunc_reason,
            session_id=session_id,
        )
        if truncated:
            _log_truncation(
                "chat",
                request_id=resp.request_id,
                project_id=x_project_id,
                model=model_used2,
                reason=trunc_reason,
                finish_reason=finish_reason,
                content_len=len(content),
                reasoning_len=len(reasoning or ""),
                tokens_out=tokens_out,
                reasoning_tokens=reasoning_tokens,
                usd=round(usd, 8),
                max_output_tokens=max_tokens,
            )
        # Store messages in session. The upstream call is already paid for at
        # this point, so a session-bookkeeping failure must not turn a billed
        # result into a 500 the caller gets nothing back from - log it and
        # still return the response.
        try:
            _store_session_messages(
                session_id,
                payload.messages,
                content,
                reasoning=reasoning,
                annotations=annotations,
                images=images if images else None,
            )
        except Exception as exc:
            log_json(get_logger(), {
                "event": "session_persist_failed",
                "op": "chat",
                "request_id": resp.request_id,
                "project_id": x_project_id,
                "session_id": session_id,
                "model_id": model_used2,
                "error": f"{type(exc).__name__}: {exc}",
            })
    else:
        # Mock mode - also support sessions
        msgs, session_id = _build_messages_with_session(payload, x_project_id)
        tokens_in = math.ceil(sum(len(m.content) for m in payload.messages) / 4)
        output_text = "(mock) " + (payload.messages[-1].content if payload.messages else "")
        tokens_out = max(1, math.ceil(len(output_text) / 4))
        # Estimate USD using pricing table if available; fallback to tiny mock
        pricing = get_model_pricing(model_used) or {}
        in_price = _extract_price_usd(pricing, ["prompt_token", "prompt", "input"])  # per token
        out_price = _extract_price_usd(pricing, ["completion_token", "completion", "output"])  # per token
        if in_price or out_price:
            usd = round(tokens_in * in_price + tokens_out * out_price, 8)
        else:
            usd = round((tokens_in + tokens_out) * 0.0000005, 8)
        elapsed = now_ms() - start
        routing = [{
            "provider": payload.provider or "openrouter",
            "model": model_used,
            "status": "200",
            "latency_ms": elapsed,
        }]
        truncated = False
        trunc_reason = None
        if MAX_TOKENS_OUT is not None and tokens_out > MAX_TOKENS_OUT:
            tokens_out = MAX_TOKENS_OUT
            output_text = output_text[: MAX_TOKENS_OUT * 4]
            if in_price or out_price:
                usd = round(tokens_in * in_price + tokens_out * out_price, 8)
            else:
                usd = round((tokens_in + tokens_out) * 0.0000005, 8)
            truncated = True
            trunc_reason = "max_tokens_out"
        tool_calls = []
        if payload.tools and payload.tool_choice and payload.tool_choice not in ("auto", "none"):
            tool_calls.append({"name": payload.tool_choice, "result": {"ok": True}})
        resp = ChatResponse(
            request_id=str(uuid.uuid4()),
            provider=payload.provider or "openrouter",
            model_used=model_used,
            output={"role": "assistant", "content": output_text, "tool_calls": tool_calls},
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            usd_estimate=usd,
            latency_ms=elapsed,
            routing=routing,
            truncated=truncated,
            truncation_reason=trunc_reason,
            session_id=session_id,
        )
        # Store messages in session
        _store_session_messages(session_id, payload.messages, output_text)

    # Headers + logging + metrics
    response_obj.headers["X-RateLimit-Reset"] = str(reset_sec)
    response_obj.headers["X-Remaining-Credits"] = str(remaining)
    reset_at = int((datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp())
    response_obj.headers["X-Budget-Reset-At"] = str(reset_at)
    tags = dict(payload.tags or {})
    if x_ab_bucket:
        tags["ab_bucket"] = x_ab_bucket
    # Record before enforcing the budget. The upstream call is already complete
    # and billed by this point, so the old order - check, raise 429, never reach
    # the logging below - lost the row for a call that had really been paid for,
    # which also meant the next request's budget arithmetic did not know it had
    # happened. The 429 still fires; it just no longer erases the evidence.
    record_call(
        request_id=resp.request_id,
        project_id=x_project_id,
        op="chat",
        provider=resp.provider,
        model_id=resp.model_used,
        status=200,
        latency_ms=resp.latency_ms,
        # resp.tokens_in/out are authoritative: they carry the char-based
        # estimate the live path substitutes when a provider reports zero
        # tokens. Everything else (the cache breakdown, audio tokens) comes
        # from the raw upstream usage object.
        usage={
            **(live_usage or {}),
            "prompt_tokens": resp.tokens_in,
            "completion_tokens": resp.tokens_out,
        },
        usd=resp.usd_estimate,
        response_payload=live_response,
        tags=tags,
        api_key_label=api_key_label,
        # Image-output models bill per generated image, so the count is the only
        # unit behind the cost on those rows.
        images=len((resp.output or {}).get("images") or []),
    )
    bc = budget_check(x_project_id, resp.provider, resp.usd_estimate)
    if not bc.get("allowed", True):
        raise HTTPException(status_code=429, detail="Budget exceeded")
    data_out = resp.model_dump()
    # Enforce MAX_RESPONSE_BYTES by truncating output content if needed
    try:
        payload_bytes = len(json.dumps(data_out).encode("utf-8"))
        if payload_bytes > MAX_REQUEST_BYTES:  # reuse cap as response cap if MAX_RESPONSE_BYTES not used
            if isinstance(data_out.get("output", {}).get("content"), str):
                # shrink content until under cap
                content = data_out["output"]["content"]
                while len(json.dumps(data_out).encode("utf-8")) > MAX_REQUEST_BYTES and len(content) > 10:
                    content = content[: int(len(content) * 0.9)]
                    data_out["output"]["content"] = content
                data_out["truncated"] = True
                data_out["truncation_reason"] = "max_response_bytes"
    except Exception:
        pass
    if idem:
        idem_put("/v1/chat", idem, data_out)
    return data_out


async def _chat_stream(payload: ChatRequest, request: Request, response_obj: Response, project_id: str, remaining: int, reset_sec: int, *, provider_api_key: str | None = None, api_key_label: str = "default"):
    model_used = select_model(payload.provider or "openrouter", payload.model, payload.routing)
    if GATEWAY_PROVIDER_MODE == "live":
        # Build messages with session support
        msgs, session_id = _build_messages_with_session(payload, project_id)
        # Validate attachments before sending to provider
        validate_attachments(model_used, msgs)
        web_search = payload.web_search or False
        response_format = payload.response_format.model_dump(by_alias=True) if payload.response_format else None
        thinking = payload.thinking  # Extended thinking config
        max_tokens = _resolve_max_output_tokens(payload.max_output_tokens, model_used)
        # Track usage during stream
        req_id = str(uuid.uuid4())
        start_ts = now_ms()
        tokens_in = math.ceil(sum(len(m["content"]) for m in msgs if isinstance(m, dict) and isinstance(m.get("content"), str)) / 4)
        tokens_out_chars = 0
        streamed_content = []  # Track content for session storage
        streamed_reasoning = []  # Track reasoning for session storage
        streamed_images = []  # Track images for session storage
        provider_name = payload.provider or "openrouter"
        async def gen():
            nonlocal tokens_out_chars, streamed_content, streamed_reasoning, streamed_images
            final_usage = None  # OpenRouter's final chunk carries real tokens + cost
            final_finish_reason = None  # Last non-null finish_reason seen in the stream
            # Generation id and serving host ride on the chunk envelope rather
            # than inside usage, so they have to be picked up separately for the
            # ledger row to be joinable against OpenRouter's activity export.
            envelope_identity: Dict[str, Any] = {}
            try:
                with streams_active(provider_name, model_used):
                    # Emit meta first with session_id
                    yield sse_event("meta", {"request_id": req_id, "model_used": model_used, "web_search": web_search, "session_id": session_id, "thinking": bool(thinking), "tools": bool(payload.tools), "modalities": payload.modalities})
                    async for data_line in chat_stream_sse(model_used, msgs, payload.temperature, max_tokens, web_search=web_search, response_format=response_format, thinking=thinking, tools=payload.tools, tool_choice=payload.tool_choice, modalities=payload.modalities, api_key=provider_api_key):
                        # Parse OpenAI-style streaming delta
                        try:
                            obj = json.loads(data_line)
                        except Exception:
                            continue
                        # Final chunk carries real token counts and cost (usage.include=true)
                        if isinstance(obj, dict) and obj.get("usage"):
                            final_usage = obj.get("usage")
                        if isinstance(obj, dict):
                            if obj.get("id"):
                                envelope_identity["id"] = obj["id"]
                            if obj.get("provider"):
                                envelope_identity["provider"] = obj["provider"]
                        choices = obj.get("choices") or []
                        for ch in choices:
                            delta = ch.get("delta") or {}
                            # Providers send finish_reason only on the final chunk
                            # for a choice; keep the last one we see.
                            fr = ch.get("finish_reason") or ch.get("native_finish_reason")
                            if fr:
                                final_finish_reason = fr

                            # Check for reasoning (OpenAI/DeepSeek/Gemini extensions)
                            reasoning_chunk = delta.get("reasoning") or delta.get("reasoning_content")
                            if reasoning_chunk:
                                streamed_reasoning.append(reasoning_chunk)
                                yield sse_event("reasoning", {"delta": reasoning_chunk})
                            
                            # Check for tool_calls in delta
                            tool_calls_delta = delta.get("tool_calls")
                            if tool_calls_delta:
                                yield sse_event("tool_calls", {"delta": tool_calls_delta})
                            
                            # Check for images in delta (for image generation models)
                            images_delta = delta.get("images")
                            if images_delta:
                                # Normalize and store images
                                for img in images_delta:
                                    if isinstance(img, dict):
                                        url = img.get("url") or (img.get("imageUrl") or {}).get("url") or (img.get("image_url") or {}).get("url")
                                        b64 = img.get("b64_json")
                                        if b64 and not url:
                                            url = f"data:image/png;base64,{b64}"
                                        if url:
                                            streamed_images.append({"url": url})
                                yield sse_event("images", {"images": images_delta})
                                
                            if "content" in delta and delta["content"] is not None:
                                text = delta["content"]
                                tokens_out_chars += len(text)
                                streamed_content.append(text)
                                yield sse_event("token", {"delta": text})
                            # finish_reason handled at the end via 'done'
            except Exception as e:
                yield sse_event("error", {"code": "provider_error", "message": str(e), "retryable": True})
            finally:
                # Log usage after stream completes and emit final done
                try:
                    elapsed = now_ms() - start_ts
                    # Prefer real token counts and cost from OpenRouter's final usage
                    # chunk (sent because the adapter passes usage.include=true). Fall
                    # back to char-based token estimate + price table only if absent.
                    audio_tokens = 0
                    final_tokens_in = tokens_in  # char-based estimate; overridden below if real counts arrive
                    if final_usage:
                        final_tokens_in = int(final_usage.get("prompt_tokens") or tokens_in)
                        tokens_out = int(final_usage.get("completion_tokens") or math.ceil(tokens_out_chars / 4))
                        audio_tokens = int((final_usage.get("prompt_tokens_details") or {}).get("audio_tokens") or 0)
                    else:
                        tokens_out = max(0, math.ceil(tokens_out_chars / 4))
                    usd = float(final_usage.get("cost") or 0.0) if final_usage else 0.0
                    provider_returned_cost = (final_usage or {}).get("cost") is not None
                    # Fallback USD estimate if provider didn't return cost
                    if not provider_returned_cost and (final_tokens_in > 0 or tokens_out > 0):
                        pricing = get_model_pricing(model_used) or {}
                        in_price = _extract_price_usd(pricing, ["prompt_token", "prompt", "input"])  # per token
                        out_price = _extract_price_usd(pricing, ["completion_token", "completion", "output"])  # per token
                        usd = round(final_tokens_in * in_price + tokens_out * out_price, 8)
                    # Web search surcharge is already included in a provider-returned
                    # cost; only add an estimate when we used the price table.
                    if web_search and not provider_returned_cost:
                        web_search_cost = _calculate_web_search_cost(model_used, web_search)
                        usd = round(usd + web_search_cost, 8)
                    # Metrics + usage, through the same helper the
                    # non-streaming path and the compat route use, so all three
                    # write comparable rows.
                    record_call(
                        request_id=req_id,
                        project_id=project_id,
                        op="chat",
                        provider=provider_name,
                        model_id=model_used,
                        status=200,
                        latency_ms=elapsed,
                        usage={
                            **(final_usage or {}),
                            "prompt_tokens": final_tokens_in,
                            "completion_tokens": tokens_out,
                        },
                        usd=usd,
                        response_payload=envelope_identity or None,
                        tags=payload.tags or {},
                        api_key_label=api_key_label,
                    )
                except Exception as exc:
                    log_json(get_logger(), {"event": "usage_persist_failed", "request_id": req_id,
                                           "op": "chat_stream", "error_type": type(exc).__name__})
                # Store messages in session after stream completes. Reasoning is
                # persisted too, so a reasoning-only stream leaves a complete
                # record instead of an empty assistant turn with no explanation.
                full_content = "".join(streamed_content)
                full_reasoning = "".join(streamed_reasoning) or None
                try:
                    _store_session_messages(
                        session_id,
                        payload.messages,
                        full_content,
                        reasoning=full_reasoning,
                        images=streamed_images if streamed_images else None,
                    )
                except Exception as exc:
                    log_json(get_logger(), {
                        "event": "session_persist_failed",
                        "op": "chat_stream",
                        "request_id": req_id,
                        "project_id": project_id,
                        "session_id": session_id,
                        "model_id": model_used,
                        "error": f"{type(exc).__name__}: {exc}",
                    })
                try:
                    web_search_cost_val = _calculate_web_search_cost(model_used, web_search) if web_search else None
                    done_tokens_in = int(final_usage.get("prompt_tokens")) if (final_usage and final_usage.get("prompt_tokens") is not None) else tokens_in
                    done_tokens_out = int(final_usage.get("completion_tokens")) if (final_usage and final_usage.get("completion_tokens") is not None) else max(0, math.ceil(tokens_out_chars / 4))
                    done_reasoning_tokens = int((final_usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0) if final_usage else 0
                    # Same classification as the non-streaming path, so streaming
                    # callers can also tell "budget ran out mid-thought" apart
                    # from "the model genuinely had nothing to say".
                    stream_truncated, stream_trunc_reason = _classify_truncation(
                        final_finish_reason, full_content, full_reasoning, done_tokens_out, done_reasoning_tokens
                    )
                    if stream_truncated:
                        _log_truncation(
                            "chat_stream",
                            request_id=req_id,
                            project_id=project_id,
                            model=model_used,
                            reason=stream_trunc_reason,
                            finish_reason=final_finish_reason,
                            content_len=len(full_content),
                            reasoning_len=len(full_reasoning or ""),
                            tokens_out=done_tokens_out,
                            reasoning_tokens=done_reasoning_tokens,
                            usd=float(final_usage.get("cost") or 0.0) if final_usage else 0.0,
                            max_output_tokens=max_tokens,
                        )
                    yield sse_event("done", {
                        "usage": {"tokens_in": done_tokens_in, "tokens_out": done_tokens_out},
                        "latency_ms": now_ms() - start_ts,
                        "web_search_cost": web_search_cost_val,
                        "finish_reason": final_finish_reason,
                        "truncated": stream_truncated,
                        "truncation_reason": stream_trunc_reason,
                    })
                except Exception:
                    pass
        response_obj.headers["X-RateLimit-Reset"] = str(reset_sec)
        response_obj.headers["X-Remaining-Credits"] = str(remaining)
        reset_at = int((datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp())
        response_obj.headers["X-Budget-Reset-At"] = str(reset_at)
        return StreamingResponse(gen(), media_type="text/event-stream")
    # Mock stream - also support sessions
    msgs, session_id = _build_messages_with_session(payload, project_id)
    output_text = "(mock) " + (payload.messages[-1].content if payload.messages else "")
    base_payload = {
        "request_id": str(uuid.uuid4()),
        "provider": payload.provider or "openrouter",
        "model_used": model_used,
        "tokens_in": sum(len(m.content) for m in payload.messages) // 4,
        "tokens_out": max(1, len(output_text) // 4),
        "usd_estimate": 0.000001,
        "latency_ms": 0,
        "routing": [{"provider": payload.provider or "openrouter", "model": model_used, "status": "200", "latency_ms": 0}],
        "output": {"role": "assistant", "content": output_text, "tool_calls": []},
        "session_id": session_id,
    }
    response_obj.headers["X-RateLimit-Reset"] = str(reset_sec)
    response_obj.headers["X-Remaining-Credits"] = str(remaining)
    reset_at = int((datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)).timestamp())
    response_obj.headers["X-Budget-Reset-At"] = str(reset_at)
    # Store messages in session
    _store_session_messages(session_id, payload.messages, output_text)
    gen = stream_tokens_mock(output_text, base_payload)
    return StreamingResponse(gen, media_type="text/event-stream")


@router.get(
    "/chat/test-stream",
    summary="Test streaming endpoint",
    description="Returns a mock SSE stream for testing streaming clients. No authentication required.",
    tags=["testing"],
)
async def chat_test_stream():
    async def gen():
        rid = str(uuid.uuid4())
        model = "mock/test-model"
        yield sse_event("meta", {"request_id": rid, "model_used": model})
        for w in ["hello", " ", "world", "!"]:
            yield sse_event("token", {"delta": w})
        yield sse_event("done", {"usage": {"tokens_in": 1, "tokens_out": 3}, "latency_ms": 1})
    return StreamingResponse(gen(), media_type="text/event-stream")


@router.post(
    "/complete",
    response_model=CompleteResponse,
    summary="Text completion",
    description=(
        "Legacy single-prompt text completion. Prefer '/v1/chat' for multi-turn interactions. "
        "Requires 'X-Project-Id' header for most calls."
    ),
    tags=["completion"],
)
async def complete(
    payload: CompleteRequest,
    request: Request,
    response_obj: Response,
    x_project_id: Optional[str] = Header(default=None, alias="X-Project-Id"),
    x_api_key: Optional[str] = Header(default=None, alias="X-Api-Key"),
    x_signature: Optional[str] = Header(default=None, alias="X-Signature"),
    x_provider_api_key: Optional[str] = Header(default=None, alias="X-Provider-Api-Key"),
):
    ensure_project(x_project_id)
    # Request size cap
    body_bytes = await request.body()
    if len(body_bytes) > MAX_REQUEST_BYTES:
        raise HTTPException(status_code=413, detail="Request too large")
    await enforce_auth_headers(x_project_id, body_bytes, x_api_key, x_signature)
    api_key_label = _mask_provider_api_key(x_provider_api_key)
    allowed, remaining, reset_sec = check_rate_limit(x_project_id)
    if not allowed:
        raise HTTPException(status_code=429, detail="Rate limit exceeded")
    start = now_ms()
    model_used = select_model(payload.provider or "openrouter", payload.model, None)
    idem = request.headers.get("Idempotency-Key")
    cached = idem_get("/v1/complete", idem) if idem else None
    if cached:
        response_obj.headers["X-RateLimit-Reset"] = str(reset_sec)
        response_obj.headers["X-Remaining-Credits"] = str(remaining)
        return cached

    req_id = str(uuid.uuid4())
    require_budget(x_project_id, payload.provider or "openrouter", "complete")
    live_usage: Dict[str, Any] | None = None
    live_response: Dict[str, Any] | None = None
    if GATEWAY_PROVIDER_MODE == "live":
        tracer = get_tracer()
        messages = [{"role": "user", "content": payload.prompt}]
        max_tokens = _resolve_max_output_tokens(payload.max_output_tokens, model_used)
        attempts: List[Dict[str, Any]] = []
        async def do_call():
            with tracer.start_as_current_span("openrouter.complete"):
                pr = await call_openrouter_chat(model_used, messages, payload.temperature, max_tokens, api_key=x_provider_api_key)
                return pr["status_code"], pr.get("json") or {}
        status, data = await retry_with_backoff(lambda: _guard_transport(
            do_call, op="complete", model=model_used, request_id=req_id, project_id=x_project_id
        ))
        elapsed = now_ms() - start
        attempts.append({"provider": payload.provider or "openrouter", "model": model_used, "status": str(status), "latency_ms": elapsed})
        if status < 400:
            record_success(payload.provider or "openrouter", model_used)
        if status >= 400:
            record_failure(payload.provider or "openrouter", model_used, status)
            # Try a stable variant if available
            stable = _lookup_stable_variant(model_used)
            if stable and stable != model_used:
                start2 = now_ms()
                async def do_call2():
                    with tracer.start_as_current_span("openrouter.complete"):
                        pr2 = await call_openrouter_chat(stable, messages, payload.temperature, max_tokens, api_key=x_provider_api_key)
                        return pr2["status_code"], pr2.get("json") or {}
                status2, data2 = await retry_with_backoff(lambda: _guard_transport(
                    do_call2, op="complete", model=stable, request_id=req_id, project_id=x_project_id
                ))
                elapsed2 = now_ms() - start2
                attempts.append({"provider": payload.provider or "openrouter", "model": stable, "status": str(status2), "latency_ms": elapsed2})
                if status2 < 400:
                    status, data, elapsed = status2, data2, elapsed2
                    model_used = stable
                else:
                    record_failure(payload.provider or "openrouter", stable, status2)
                    env = {
                        "request_id": req_id,
                        "error": {
                            "code": "provider_error",
                            "message": f"Provider error: {status2}",
                            "type": "provider_error",
                            "provider_status": status2,
                            "retryable": True,
                            "upstream": {"provider": payload.provider or "openrouter", "model": stable, "status": status2, "body": data2 or None},
                        },
                        "routing": attempts,
                    }
                    record_call(request_id=req_id, project_id=x_project_id, op="complete",
                                provider=payload.provider or "openrouter", model_id=stable,
                                status=status2, latency_ms=now_ms() - start, usd=0.0,
                                tags=dict(payload.tags or {}), api_key_label=api_key_label,
                                error_code="provider_error")
                    return JSONResponse(status_code=502, content=env)
            else:
                env = {
                    "request_id": req_id,
                    "error": {
                        "code": "provider_error",
                        "message": f"Provider error: {status}",
                        "type": "provider_error",
                        "provider_status": status,
                        "retryable": True,
                        "upstream": {"provider": payload.provider or "openrouter", "model": model_used, "status": status, "body": data or None},
                    },
                    "routing": attempts,
                }
                record_call(request_id=req_id, project_id=x_project_id, op="complete",
                            provider=payload.provider or "openrouter", model_id=model_used,
                            status=status, latency_ms=now_ms() - start, usd=0.0,
                            tags=dict(payload.tags or {}), api_key_label=api_key_label,
                            error_code="provider_error")
                return JSONResponse(status_code=502, content=env)
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message", {})
        # Same null-content case as /v1/chat: a reasoning model can return
        # content: null, which would fail CompleteResponse.output_text (str).
        content = _coerce_provider_text(message.get("content"))
        reasoning = message.get("reasoning") or message.get("reasoning_content")
        finish_reason = choice.get("finish_reason") or choice.get("native_finish_reason")
        usage = data.get("usage") or {}
        live_usage = usage
        live_response = data
        tokens_in = int(usage.get("prompt_tokens") or 0)
        tokens_out = int(usage.get("completion_tokens") or 0)
        reasoning_tokens = int((usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0)
        # Authoritative cost from OpenRouter (usage.cost); fall back to estimate below.
        usd = float(usage.get("cost") or 0.0)
        truncated, trunc_reason = _classify_truncation(
            finish_reason, content, reasoning, tokens_out, reasoning_tokens
        )
        # Fallback USD estimate if provider didn't return cost
        if usage.get("cost") is None and (tokens_in > 0 or tokens_out > 0):
            pricing = get_model_pricing(model_used) or {}
            in_price = _extract_price_usd(pricing, ["prompt_token", "prompt", "input"])  # per token
            out_price = _extract_price_usd(pricing, ["completion_token", "completion", "output"])  # per token
            if in_price or out_price:
                usd = round(tokens_in * in_price + tokens_out * out_price, 8)
        resp = CompleteResponse(
            request_id=req_id,
            provider=payload.provider or "openrouter",
            model_used=model_used,
            output_text=content,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            usd_estimate=round(usd, 8),
            latency_ms=elapsed,
            routing=attempts,
            truncated=truncated,
            truncation_reason=trunc_reason,
        )
        if truncated:
            _log_truncation(
                "complete",
                request_id=resp.request_id,
                project_id=x_project_id,
                model=model_used,
                reason=trunc_reason,
                finish_reason=finish_reason,
                content_len=len(content),
                reasoning_len=len(reasoning or ""),
                tokens_out=tokens_out,
                reasoning_tokens=reasoning_tokens,
                usd=round(usd, 8),
                max_output_tokens=max_tokens,
            )
    else:
        tokens_in = len(payload.prompt) // 4
        output_text = "(mock) completion for: " + payload.prompt[:64]
        tokens_out = max(1, len(output_text) // 4)
        usd = round((tokens_in + tokens_out) * 0.0000005, 6)
        elapsed = now_ms() - start
        routing = [{"provider": payload.provider or "openrouter", "model": model_used, "status": "200", "latency_ms": elapsed}]
        truncated = False
        trunc_reason = None
        if MAX_TOKENS_OUT is not None and tokens_out > MAX_TOKENS_OUT:
            tokens_out = MAX_TOKENS_OUT
            output_text = output_text[: MAX_TOKENS_OUT * 4]
            usd = round((tokens_in + tokens_out) * 0.0000005, 6)
            truncated = True
            trunc_reason = "max_tokens_out"
        resp = CompleteResponse(
            request_id=str(uuid.uuid4()),
            provider=payload.provider or "openrouter",
            model_used=model_used,
            output_text=output_text,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            usd_estimate=usd,
            latency_ms=elapsed,
            routing=routing,
            truncated=truncated,
            truncation_reason=trunc_reason,
        )

    response_obj.headers["X-RateLimit-Reset"] = str(reset_sec)
    response_obj.headers["X-Remaining-Credits"] = str(remaining)
    record_call(
        request_id=resp.request_id,
        project_id=x_project_id,
        op="complete",
        provider=resp.provider,
        model_id=resp.model_used,
        status=200,
        latency_ms=resp.latency_ms,
        usage={
            **(live_usage or {}),
            "prompt_tokens": resp.tokens_in,
            "completion_tokens": resp.tokens_out,
        },
        usd=resp.usd_estimate,
        response_payload=live_response,
        tags=payload.tags or {},
        api_key_label=api_key_label,
    )
    data_out = resp.model_dump()
    try:
        payload_bytes = len(json.dumps(data_out).encode("utf-8"))
        if payload_bytes > MAX_REQUEST_BYTES:
            if isinstance(data_out.get("output_text"), str):
                content = data_out["output_text"]
                while len(json.dumps(data_out).encode("utf-8")) > MAX_REQUEST_BYTES and len(content) > 10:
                    content = content[: int(len(content) * 0.9)]
                    data_out["output_text"] = content
                data_out["truncated"] = True
                data_out["truncation_reason"] = "max_response_bytes"
    except Exception:
        pass
    if idem:
        idem_put("/v1/complete", idem, data_out)
    return data_out


@router.post(
    "/embeddings",
    response_model=EmbeddingsResponse,
    summary="Text embeddings",
    description=(
        "Generate vector embeddings for input texts. Requires 'X-Project-Id' header for most calls."
    ),
    tags=["embeddings"],
)
async def embeddings(
    payload: EmbeddingsRequest,
    response_obj: Response,
    x_project_id: Optional[str] = Header(default=None, alias="X-Project-Id"),
    x_provider_api_key: Optional[str] = Header(default=None, alias="X-Provider-Api-Key"),
):
    ensure_project(x_project_id)
    api_key_label = _mask_provider_api_key(x_provider_api_key)
    allowed, remaining, reset_sec = check_rate_limit(x_project_id)
    if not allowed:
        raise HTTPException(status_code=429, detail="Rate limit exceeded")
    if not payload.input:
        raise HTTPException(status_code=400, detail="At least one input string is required.")
    # `text-embedding-3-small` is an OpenAI model id, not an OpenRouter one, and
    # the old default resolved to a model OpenRouter does not serve under any
    # spelling - so every "auto" embedding request 502'd. There is no generic
    # embedding auto-router upstream, so an unspecified model is a 400 naming
    # how to find one rather than a guess that fails at the provider.
    model_used = payload.model or "auto"
    if model_used == "auto":
        raise HTTPException(
            status_code=400,
            detail=(
                "An embedding model must be named; there is no 'auto' embedding router. "
                "List available models with GET /v1/models?modality=embeddings."
            ),
        )
    model_used = canonical_model_id(model_used)
    req_id = str(uuid.uuid4())
    require_budget(x_project_id, payload.provider or "openrouter", "embeddings")
    _guard_embedding_modality(model_used, x_project_id)
    elapsed = 0
    live_usage = {}
    live_response = None
    if GATEWAY_PROVIDER_MODE == "live":
        started = now_ms()

        async def do_embed():
            pr = await call_openrouter_embeddings(model_used, payload.input, api_key=x_provider_api_key)
            return pr["status_code"], pr.get("json") or {}

        guarded = lambda: _guard_transport(
            do_embed, op="embeddings", model=model_used, request_id=req_id, project_id=x_project_id
        )
        status, data = await retry_with_backoff(guarded)
        elapsed = now_ms() - started
        attempts = [{"provider": payload.provider or "openrouter", "model": model_used, "status": str(status), "latency_ms": elapsed}]
        if status >= 400:
            record_failure(payload.provider or "openrouter", model_used, status)
            http_status, env = upstream_failure(
                req_id,
                provider=payload.provider or "openrouter",
                model=model_used,
                upstream_status=status,
                upstream_body=data,
                attempts=attempts,
                message="Provider error after retries",
            )
            record_call(
                request_id=req_id,
                project_id=x_project_id,
                op="embeddings",
                provider=payload.provider or "openrouter",
                model_id=model_used,
                status=status,
                latency_ms=elapsed,
                usage=None,
                usd=0.0,
                tags=dict(payload.tags or {}),
                api_key_label=api_key_label,
                error_code=env["error"]["code"],
            )
            return JSONResponse(status_code=http_status, content=env)
        record_success(payload.provider or "openrouter", model_used)
        embs = data.get("data") or []
        vectors = [e.get("embedding", []) for e in embs]
        usage = data.get("usage") or {}
        live_usage = usage
        live_response = data
        usd = float(usage.get("cost") or 0.0)
        # Upstream reports the real prompt_tokens; the char/4 heuristic is only
        # a fallback for a provider that omits usage.
        tokens_in = int(usage.get("prompt_tokens") or 0) or sum(
            max(1, len(text) // 4) for text in payload.input
        )
        tokens_out = 0
    else:
        vectors = []
        for item in payload.input:
            base = float(len(item) % 10) / 10.0
            vectors.append([base + i * 0.01 for i in range(0, 8)])
        usd = round(len(payload.input) * 0.0001, 6)
        tokens_in = sum(max(1, len(text) // 4) for text in payload.input)
        tokens_out = 0
        elapsed = 0
    response_obj.headers["X-RateLimit-Reset"] = str(reset_sec)
    response_obj.headers["X-Remaining-Credits"] = str(remaining)
    # One ledger for every op: this used to write its own log_usage call, which
    # skipped the model-id canonicalization and the bounded metric label that
    # record_call applies to chat rows.
    record_call(
        request_id=req_id,
        project_id=x_project_id,
        op="embeddings",
        provider=payload.provider or "openrouter",
        model_id=model_used,
        status=200,
        latency_ms=elapsed,
        usage={**live_usage, "prompt_tokens": tokens_in, "completion_tokens": tokens_out},
        response_payload=live_response,
        usd=usd,
        tags=dict(payload.tags or {}),
        api_key_label=api_key_label,
    )
    bc = budget_check(x_project_id, payload.provider or "openrouter", usd)
    if not bc.get("allowed", True):
        raise HTTPException(status_code=429, detail="Budget exceeded")
    return EmbeddingsResponse(vectors=vectors, model_used=model_used, usd_estimate=usd)


# ─────────────────────────────────────────────────────────────────────────────
# Model Capabilities (Phase 2.2 - File Attachments)
# ─────────────────────────────────────────────────────────────────────────────

@router.get(
    "/models/{model_id:path}/capabilities",
    summary="Get model file capabilities",
    description="Get supported file attachment types for a model (vision, PDF, etc.)",
    tags=["models"],
)
async def model_capabilities_endpoint(model_id: str):
    """Get file attachment capabilities for a model."""
    from ..core.db import get_model_capabilities
    caps = get_model_capabilities(model_id)
    return caps


@router.get(
    "/providers",
    summary="List providers",
    description="List all configured LLM providers with their capabilities, limits, and enabled status.",
    tags=["providers"],
)
async def providers():
    cat = load_provider_catalog() or {}
    items: List[Dict[str, Any]] = []
    for name, cfg in (cat or {}).items():
        items.append(
            {
                "name": name,
                "display_name": cfg.get("display_name", name.title()),
                "enabled": bool(cfg.get("enabled", True)),
                "ops": list(cfg.get("ops", [])),
                "limits": dict(cfg.get("limits", {})),
                "features": dict(cfg.get("features", {})),
            }
        )
    if not items:
        items.append(
            {
                "name": "openrouter",
                "display_name": "OpenRouter",
                "enabled": True,
                "ops": ["chat", "complete", "embed", "models"],
                "limits": {"tps": 10, "rpm": 600, "burst": 20, "monthly_cap": 100.0},
                "features": {"tool_use": True, "json_mode": True, "vision": False},
            }
        )
    return {"providers": items}


@router.get(
    "/models/aliases",
    summary="List model aliases",
    description="Returns a mapping of model IDs to their registered aliases/nicknames.",
    tags=["models"],
)
async def model_aliases():
    # Returns { id: [aliases...] }
    from ..core.db import DB, _db_lock
    mapping: dict[str, list[str]] = {}
    with _db_lock:
        try:
            cur = DB.execute("SELECT or_model_id, external_name FROM model_aliases")
            for row in cur.fetchall():
                mapping.setdefault(row["or_model_id"], []).append(row["external_name"])
        except Exception:
            mapping = {}
    return {"aliases": mapping}


@router.post(
    "/models/resolve",
    summary="Resolve model name",
    description="Resolve a human-entered name to a canonical model ID using alias tables and fuzzy matching.",
    tags=["models"],
)
async def model_resolve(body: Dict[str, Any]):
    """Resolve a human-entered name to a canonical model id using alias tables and fuzzy match."""
    from ..core.db import DB, _db_lock
    from rapidfuzz import process, fuzz
    query = (body or {}).get("query") or ""
    q_norm = query.strip().lower()
    candidates: list[tuple[str, str]] = []  # (display, id)
    with _db_lock:
        cur = DB.execute("SELECT model_id, display_name FROM models")
        for row in cur.fetchall():
            candidates.append(((row["display_name"] or row["model_id"]) or "", row["model_id"]))
        try:
            cur2 = DB.execute("SELECT external_name, or_model_id FROM model_aliases")
            for row in cur2.fetchall():
                candidates.append((row["external_name"], row["or_model_id"]))
        except Exception:
            pass
    display_to_id: dict[str, str] = {name: mid for name, mid in candidates}
    names = list(display_to_id.keys())
    best = process.extractOne(q_norm, names, scorer=fuzz.token_sort_ratio) if names else None
    if best is None:
        return {"id": None, "confidence": 0.0, "matched_alias": None}
    match_name, score, _ = best
    return {"id": display_to_id.get(match_name), "confidence": float(score) / 100.0, "matched_alias": match_name}

@router.get(
    "/models",
    summary="List models",
    description=(
        "List all available models with pricing, capabilities, and metadata. Each entry "
        "carries its output modalities and the gateway route that serves it ('endpoint'). "
        "Supports filtering by vendor, output modality, name search, ordering, and pagination."
    ),
    tags=["models"],
)
async def models(
    vendor: Optional[str] = None,
    contains: Optional[str] = None,
    order: Optional[str] = None,
    modality: Optional[str] = None,
    limit: int = 2000,
    offset: int = 0,
    response: Response = None
):
    # `limit` defaults high enough to return the whole catalog. It was 500
    # against 447 rows, which was about to start silently truncating: syncing
    # every output modality takes the catalog past 600.
    # Enhanced: include capabilities, normalized pricing, vendor, aliases; add filters/order/limit
    items: list[dict] = []
    alias_map: dict[str, list[str]] = {}
    from ..core.db import DB, _db_lock
    with _db_lock:
        # Build alias map id -> [aliases]
        try:
            cur_a = DB.execute("SELECT or_model_id, external_name FROM model_aliases")
            for row in cur_a.fetchall():
                alias_map.setdefault(row["or_model_id"], []).append(row["external_name"])
        except Exception:
            alias_map = {}
        cur = DB.execute("SELECT * FROM models ORDER BY COALESCE(created, 0) DESC")
        rows = [dict(row) for row in cur.fetchall()]
    def jload(r: dict, key: str, default_json: str):
        try:
            val = r.get(key)
            if val is None or val == "":
                return json.loads(default_json)
            return json.loads(val)
        except Exception:
            return json.loads(default_json)
    for r in rows:
        model_id = r.get("model_id")
        provider = r.get("provider")
        display_name = r.get("display_name")
        canonical_slug = r.get("canonical_slug") or ""
        vendor_slug = canonical_slug.split("/", 1)[0] if "/" in canonical_slug else None
        pricing_raw = jload(r, "pricing_current_json", "{}")
        # OpenRouter stores prices flat and per-token ("prompt": "0.0000005").
        # Reading them as a nested {"prompt_token": {"price_usd": ...}} record
        # made every model in this listing report a price of exactly 0.0 -
        # including in the dashboard's model picker - while the cost path,
        # which uses _extract_price_usd, charged correctly.
        in_price = _extract_price_usd(pricing_raw, ["prompt_token", "prompt", "input"])
        out_price = _extract_price_usd(pricing_raw, ["completion_token", "completion", "output"])
        features = jload(r, "features_json", "{}")
        if isinstance(features, list):
            # Databases created before 2026-12-16 hold a seed row with a list here.
            features = {str(name): True for name in features}
        architecture = jload(r, "architecture_json", "{}")
        out_modalities = jload(r, "output_modalities_json", "[]") or architecture.get("output_modalities") or []
        in_modalities = jload(r, "input_modalities_json", "[]") or architecture.get("input_modalities") or []
        # Capabilities come from `supported_parameters`, which OpenRouter really
        # sends, not from `features_json`. That column is populated from a
        # `capabilities` key OpenRouter has never returned, so it is always `{}`
        # - which made supports_tools and supports_json_mode report false for
        # every model in the catalog, including models that plainly support both.
        supported_params = {str(p) for p in (jload(r, "supported_parameters_json", "[]") or [])}
        supports_tools = bool(
            supported_params & {"tools", "tool_choice"} or features.get("tool_use") or features.get("tools")
        )
        supports_json = bool(
            supported_params & {"response_format", "structured_outputs"} or features.get("json_mode")
        )
        supports_stream = True
        # Which gateway route serves this model. Without it a client has to
        # guess from the modality strings, and guessing wrong costs a 400.
        endpoint = route_for_modalities([str(m) for m in out_modalities]) if out_modalities else None
        # Input modalities are the honest answer to "can it see an image?".
        # The old list was hardcoded to ["text"] plus a vision flag that was
        # never set, so every vision model reported text-only.
        modalities = [str(m) for m in in_modalities] or ["text"]
        max_context = r.get("context_window")
        # Advertised output ceiling. The models table's own column is never
        # populated by the sync; top_provider is where OpenRouter puts it, and
        # it is what get_model_max_output already uses to fill in a budget.
        top_provider = jload(r, "top_provider_json", "{}")
        max_output = r.get("max_output") or top_provider.get("max_completion_tokens")
        stable_slug = f"{provider}/{canonical_slug}" if canonical_slug else model_id
        item = {
            "id": model_id,
            "model_id": model_id,
            "stable_slug": stable_slug,
            "display_name": display_name,
            "provider": provider,
            "vendor": vendor_slug,
            "aliases": alias_map.get(model_id, []),
            "output_modalities": out_modalities,
            "input_modalities": in_modalities,
            "endpoint": endpoint,
            "features": features,
            "capabilities": {
                "supports_stream": supports_stream,
                "supports_json_mode": supports_json,
                "supports_tools": supports_tools,
                "modalities": modalities,
                "max_context": max_context,
                "max_output_tokens": max_output,
            },
            "pricing": {
                # Both units, because the per-1k fields were named per-1k while
                # carrying per-token numbers, and a consumer had no way to tell.
                "input_per_token": in_price,
                "output_per_token": out_price,
                "input_per_1k_tokens": round(in_price * 1000, 10),
                "output_per_1k_tokens": round(out_price * 1000, 10),
                "currency": "USD",
            },
            # keep raw fields for completeness
            "status": r.get("status"),
            "created": r.get("created"),
            "description": r.get("description"),
            "architecture": architecture,
            "top_provider": top_provider,
            "per_request_limits": jload(r, "per_request_limits_json", "null"),
            "supported_parameters": jload(r, "supported_parameters_json", "[]"),
            "pricing_current": pricing_raw,
        }
        items.append(item)
    # Filters
    if modality:
        wanted = {m.strip().lower() for m in modality.split(",") if m.strip()}
        items = [
            i for i in items
            if wanted & {str(m).lower() for m in (i.get("output_modalities") or [])}
        ]
    if vendor:
        items = [i for i in items if (i.get("vendor") or "").lower() == vendor.lower()]
    if contains:
        q = contains.lower()
        items = [i for i in items if q in (i.get("display_name") or "").lower() or q in (i.get("id") or "").lower() or q in (i.get("stable_slug") or "").lower()]
    # Ordering
    if order in {"cost_desc", "cost_asc"}:
        def total_cost(it):
            p = it.get("pricing") or {}
            return float(p.get("input_per_1k_tokens") or 0.0) + float(p.get("output_per_1k_tokens") or 0.0)
        items.sort(key=total_cost, reverse=(order == "cost_desc"))
    # Limit/offset
    items = items[offset: offset + limit]
    # ETag/Last-Modified headers (best-effort)
    try:
        import hashlib
        body = json.dumps({"models": items}, separators=(",", ":"), ensure_ascii=False)
        etag = hashlib.sha1(body.encode("utf-8")).hexdigest()
        if response is not None:
            response.headers["ETag"] = etag
            # last modified: pick latest created or now
            lm = max([i.get("created") or 0 for i in items] + [0])
            if lm:
                response.headers["Last-Modified"] = str(lm)
    except Exception:
        pass
    return {"models": items}


@router.post(
    "/estimate",
    response_model=EstimateResponse,
    summary="Cost estimate",
    description=(
        "Estimate cost for a hypothetical request based on tokens and pricing without executing it."
    ),
    tags=["billing"],
)
async def estimate(payload: EstimateRequest):
    model = payload.model or "openrouter/openai/gpt-4.1-mini"
    pricing = get_model_pricing(model)
    if pricing and isinstance(pricing, dict):
        in_price = _extract_price_usd(pricing, ["prompt_token", "prompt", "input"])
        out_price = _extract_price_usd(pricing, ["completion_token", "completion", "output"])
    else:
        in_price = 0.00000015  # Fallback for a model the catalog lacks: USD per token
        out_price = 0.0000006
    usd = payload.input_tokens * in_price + payload.output_tokens * out_price
    return EstimateResponse(
        provider=payload.provider or "openrouter",
        model=model,
        tokens_in=payload.input_tokens,
        tokens_out=payload.output_tokens,
        usd_estimate=round(usd, 6),
    )


@router.get(
    "/projects/usage",
    summary="Project usage rollups",
    description="List projects with aggregate usage, cost, and recency metrics.",
    tags=["projects", "usage"],
)
async def projects_usage_endpoint(
    sort: str = "recent",
    limit: int = 100,
):
    allowed_sorts = {"recent", "cost", "tokens", "requests"}
    if sort not in allowed_sorts:
        raise HTTPException(status_code=400, detail="sort must be one of recent, cost, tokens, requests")
    safe_limit = max(1, min(limit, 500))
    return {"projects": project_usage_rollup(sort, safe_limit)}


@router.get(
    "/usage/recent",
    summary="Recent usage events",
    description="Get recent usage events for a project with cursor-based pagination.",
    tags=["usage"],
)
async def usage_recent_endpoint(
    project_id: Optional[str] = None,
    limit: int = 50,
    cursor: Optional[int] = None
):
    # Extend with basic cursor (last id); keep compatibility with existing helper if cursor is None
    if cursor is None:
        return recent_usage(project_id, limit)
    # Simple cursor-based paging
    query = "SELECT id, ts, request_id, project_id, provider, model_id, op, status, tokens_in, tokens_out, usd_estimate, latency_ms, api_key_label FROM usage_events"
    params: list = []
    where = []
    if project_id:
        where.append("project_id = ?")
        params.append(project_id)
    where.append("id < ?")
    params.append(cursor)
    if where:
        query += " WHERE " + " AND ".join(where)
    query += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    with _db_lock:
        cur = DB.execute(query, tuple(params))
        rows = [dict(row) for row in cur.fetchall()]
    next_cursor = rows[-1]["id"] if rows else None
    return {"events": rows, "next": next_cursor}


@router.get(
    "/usage/summary",
    summary="Usage summary",
    description="Get aggregated usage summary grouped by specified dimensions (provider, model, day, hour, project, api_key).",
    tags=["usage"],
)
async def usage_summary_endpoint(
    project_id: Optional[str] = None,
    group_by: str = "provider,model",
    # `from` is a Python keyword, so the handler parameter has to be `from_`,
    # and that underscore leaked out as the wire name. FastAPI ignores unknown
    # query parameters, so `?from=2026-09-01` silently returned the whole
    # unfiltered history rather than erroring - the worst kind of wrong answer.
    # Both spellings are accepted now; `from` wins when both are sent.
    from_: Optional[str] = Query(default=None, alias="from"),
    from_underscore: Optional[str] = Query(default=None, alias="from_"),
    to: Optional[str] = None
):
    from_ = from_ or from_underscore
    cols = [c.strip() for c in group_by.split(",") if c.strip()]
    # Friendly aliases → actual column selections with stable output names
    mapped_cols: list[str] = []
    for c in cols:
        if c == "day":
            mapped_cols.append("substr(ts,1,10) as day")
        elif c == "hour":
            # UTC hourly bucket: "YYYY-MM-DDTHH" (matches ISO ts prefix)
            mapped_cols.append("substr(ts,1,13) as hour")
        elif c == "model":
            mapped_cols.append("model_id as model")
        elif c == "project":
            mapped_cols.append("project_id as project")
        elif c == "api_key":
            mapped_cols.append("api_key_label as api_key")
        else:
            mapped_cols.append(c)
    return {"summary": summary_usage(project_id, mapped_cols, from_, to)}


@router.post(
    "/usage/query",
    summary="Query usage",
    description="Execute a custom usage query with filters and aggregations.",
    tags=["usage"],
)
async def usage_query_endpoint(body: Dict[str, Any]):
    return {"results": query_usage(body)}


@router.get(
    "/usage/external",
    summary="Estimated external OpenRouter spending",
    description="Account spending not accounted for by gateway calls. Includes hourly estimates, account coverage, collection gaps, and billing adjustments. Costs only; never creates requests or tokens.",
    tags=["usage"],
)
async def external_usage_endpoint(
    from_: Optional[str] = Query(default=None, alias="from"),
    from_underscore: Optional[str] = Query(default=None, alias="from_"),
    to: Optional[str] = None,
):
    from ..core.reconciliation_store import external_summary
    try:
        return external_summary(from_ or from_underscore, to)
    except (ValueError, OverflowError):
        raise HTTPException(status_code=422, detail="Invalid time range; use ISO dates or timestamps with from before to")


@router.get(
    "/limits/effective",
    summary="Get effective limits",
    description="Get the effective rate limits and budget constraints for a project/model combination.",
    tags=["limits"],
)
async def limits_effective(
    project_id: str,
    model_id: Optional[str] = None
):
    limits = provider_limits("openrouter")
    model_limits = None
    if model_id:
        pr = get_model_pricing(model_id) or {}
        with _db_lock:
            cur = DB.execute("SELECT context_window, max_output, per_request_limits_json FROM models WHERE model_id = ?", (model_id,))
            row = cur.fetchone()
            if row:
                try:
                    extra = json.loads(row["per_request_limits_json"] or "{}") if row["per_request_limits_json"] else {}
                except Exception:
                    extra = {}
                model_limits = {
                    "max_context": row["context_window"],
                    "max_output_tokens": row["max_output"],
                    "pricing": {
                        "input_per_1k_tokens": float((pr.get("prompt_token") or {}).get("price_usd") or 0.0),
                        "output_per_1k_tokens": float((pr.get("completion_token") or {}).get("price_usd") or 0.0),
                        "currency": "USD",
                    },
                    "extra": extra,
                }
    out = {"project_id": project_id, "provider": "openrouter", "limits": limits}
    if model_limits:
        out["model_limits"] = model_limits
    return out


@router.get(
    "/cost/model",
    summary="Model pricing table",
    description="Get pricing information for all models with normalized cost per 1K tokens.",
    tags=["cost"],
)
async def cost_model(response: Response = None):
    # Normalized mapping plus legacy 'prices' for backward compat
    tbl = prices_table()
    models_map: dict[str, dict] = {}
    for row in tbl:
        model_id = row.get("model_id")
        pr = row.get("pricing") or {}
        models_map[model_id] = {
            "input_per_1k_tokens": float((pr.get("prompt_token") or {}).get("price_usd") or 0.0),
            "output_per_1k_tokens": float((pr.get("completion_token") or {}).get("price_usd") or 0.0),
            "currency": "USD",
        }
    try:
        import hashlib, json as _json
        body = _json.dumps({"models": models_map}, separators=(",", ":"), ensure_ascii=False)
        etag = hashlib.sha1(body.encode("utf-8")).hexdigest()
        if response is not None:
            response.headers["ETag"] = etag
    except Exception:
        pass
    return {"models": models_map, "prices": tbl}


# ─────────────────────────────────────────────────────────────────────────────
# Session Endpoints (Phase 1.4)
# ─────────────────────────────────────────────────────────────────────────────

@router.get(
    "/sessions",
    response_model=Dict[str, Any],
    summary="List sessions",
    description="List all conversation sessions for a project, ordered by most recent.",
    tags=["sessions"],
)
async def list_sessions_endpoint(
    x_project_id: str = Header(alias="X-Project-Id"),
    limit: int = 50,
    offset: int = 0,
):
    """List all sessions for a project."""
    ensure_project(x_project_id)
    sessions = list_sessions(x_project_id, limit=limit, offset=offset)
    return {"sessions": sessions, "count": len(sessions)}


@router.get(
    "/sessions/{session_id}",
    response_model=SessionDetail,
    summary="Get session history",
    description="Get full conversation history for a session.",
    tags=["sessions"],
)
async def get_session_endpoint(
    session_id: str,
    x_project_id: str = Header(alias="X-Project-Id"),
):
    """Get full session history."""
    ensure_project(x_project_id)
    session = get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    if session["project_id"] != x_project_id:
        raise HTTPException(status_code=403, detail="Session belongs to different project")
    
    messages = get_session_messages(session_id)
    return SessionDetail(
        session_id=session["session_id"],
        project_id=session["project_id"],
        model_id=session.get("model_id"),
        system_prompt=session.get("system_prompt"),
        created_at=session["created_at"],
        updated_at=session["updated_at"],
        messages=[
            SessionMessage(
                id=m["id"],
                role=m["role"],
                content=m["content"],
                reasoning=m.get("reasoning"),
                annotations=m.get("annotations"),
                images=m.get("images"),
                created_at=m["created_at"],
            )
            for m in messages
        ],
    )


@router.delete(
    "/sessions/{session_id}",
    summary="Delete session",
    description="Delete a conversation session and all its messages.",
    tags=["sessions"],
)
async def delete_session_endpoint(
    session_id: str,
    x_project_id: str = Header(alias="X-Project-Id"),
):
    """Delete a session and all its messages."""
    ensure_project(x_project_id)
    session = get_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Session {session_id} not found")
    if session["project_id"] != x_project_id:
        raise HTTPException(status_code=403, detail="Session belongs to different project")
    
    delete_session(session_id)
    return {"status": "deleted", "session_id": session_id}


# The image and audio placeholders that used to sit here are gone: those
# families are implemented in api/modalities.py as /v1/images, /v1/audio/speech,
# and /v1/audio/transcriptions. Keeping a 501 under a near-identical path would
# leave two spellings of each endpoint, one of which never works.


@router.get(
    "/realtime/connect",
    summary="Realtime connection (not implemented)",
    description="Placeholder for future WebSocket realtime endpoint. Currently returns 501.",
    tags=["realtime"],
)
async def realtime_connect():
    raise HTTPException(status_code=501, detail="Not implemented")
