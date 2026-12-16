"""Transparent OpenAI-compatible surface at `/openai/v1`.

This is a second door into the gateway, not a replacement for `/v1`. The native
route models its request in pydantic and translates it - reasoning config,
`:online` suffixes, attachment validation, session persistence, truncation
classification. That translation is the point of `/v1` and the reason its
callers use it.

This route's point is the opposite: it does not model the body at all. It
forwards what the caller sent and returns what OpenRouter answered. That single
property is what preserves `tool_calls`, `tool_call_id`, `content: null`,
`cache_control` markers on content parts, OpenRouter's `provider` routing block,
`session_id` sticky-routing keys, and every future OpenRouter extension, for
free and permanently - none of which survive the native schema today.

What it deliberately does not do, because each of these would break the
passthrough property or duplicate something the caller already owns:

  * no retries - the caller owns backoff, jitter, and idempotency, and nesting
    a retry loop under theirs multiplies attempts
  * no model substitution, no `:free` -> paid fallback
  * no circuit breaker, so one caller's bad requests cannot take a model
    offline for the other applications sharing this gateway
  * no session creation and no message persistence
  * no default injection - notably no `temperature`, so a caller who omits it
    gets the model's own default rather than the native route's 0.2
  * no budget enforcement - the caller owns its own caps, and two independent
    counters that can disagree are worse than one

What it does do is write the usage row, which is the entire reason to route
through here rather than calling OpenRouter directly.

Billing follows the native route: an `X-Provider-Api-Key` header pays for the
call with the caller's own OpenRouter key, and its absence falls back to the
gateway's server-side key. The header is consumed here and never forwarded as
part of the body; the ledger records which key paid as `api_key_label`.

One documented exception to verbatim forwarding: `usage: {"include": true}` is
injected when the caller omits the `usage` key entirely. Without it OpenRouter
does not report `cost`, `cache_discount`, or the cached-token breakdown, and the
ledger would estimate cost from a price table instead of recording what was
actually charged. It changes what OpenRouter *reports*, never what the model
does. An explicit `usage: {"include": false}` is respected.
"""

import json
from typing import Any, Dict, Optional, Tuple

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ..adapters.openrouter import (
    passthrough_headers,
    proxy_chat,
    proxy_chat_stream,
)
from ..core.auth import resolve_project_by_api_key
from ..core.config import GATEWAY_PROVIDER_MODE, MAX_REQUEST_BYTES
from ..core.db import DB, _db_lock
from ..core.observability.logging_utils import get_logger, log_json
from ..core.rate_limit import check_rate_limit
from ..core.usage import mask_provider_api_key, record_call

import uuid


router = APIRouter(prefix="/openai/v1", tags=["openai-compat"])


# Every row this route writes carries this marker, so the two doors stay
# distinguishable in analytics without introducing a second `op` value that
# would fragment every existing chart grouping on `op`.
ROUTE_TAG = {"route": "openai_compat"}


def _openai_error(
    status: int,
    message: str,
    *,
    err_type: str = "invalid_request_error",
    code: Optional[str] = None,
    headers: Optional[Dict[str, str]] = None,
) -> JSONResponse:
    """An error in OpenAI's shape, returned rather than raised.

    Raising HTTPException here would hand the response to the app-wide handler
    in core/errors.py, which rewrites it into the gateway's own envelope
    (`{request_id, routing, error:{...}}`). An OpenAI-compatible client keys its
    exception class off the status so it would not crash, but the message would
    be unparseable. So: return, never raise, anywhere on this route.
    """
    return JSONResponse(
        status_code=status,
        content={"error": {"message": message, "type": err_type, "code": code, "param": None}},
        headers=headers or {},
    )


def _resolve_caller(
    authorization: Optional[str], x_project_id: Optional[str]
) -> Tuple[Optional[str], Optional[JSONResponse]]:
    """Map the request's credentials to a project id.

    A generic "OpenAI-compatible endpoint" client offers three fields - base
    URL, API key, model - and no way to send a custom header, so the bearer
    token has to carry identity. An explicit `X-Project-Id` still wins for
    callers that can set headers, but it is checked against the same key so a
    header alone cannot impersonate a project.
    """
    project_id = resolve_project_by_api_key(authorization)
    if not project_id:
        return None, _openai_error(
            401,
            "Invalid API key. Provide a gateway project key as 'Authorization: Bearer <key>'.",
            err_type="authentication_error",
            code="invalid_api_key",
        )
    if x_project_id and x_project_id != project_id:
        return None, _openai_error(
            403,
            "X-Project-Id does not match the project this API key belongs to.",
            err_type="permission_error",
            code="project_mismatch",
        )
    return project_id, None


def _prepare_body(raw: bytes) -> Tuple[Optional[Dict[str, Any]], Optional[JSONResponse]]:
    """Parse the caller's body and apply the one permitted injection."""
    try:
        body = json.loads(raw)
    except Exception as exc:
        return None, _openai_error(400, f"Invalid JSON body: {exc}", code="invalid_json")
    if not isinstance(body, dict):
        return None, _openai_error(400, "Request body must be a JSON object.", code="invalid_body")
    if not body.get("model"):
        return None, _openai_error(400, "Missing required parameter: 'model'.", code="missing_model")
    if "usage" not in body:
        body["usage"] = {"include": True}
    return body, None


def _usage_from_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    usage = payload.get("usage")
    return usage if isinstance(usage, dict) else {}


def _bare_model_id(model_id: str, canonical_slug: Optional[str]) -> str:
    """Recover OpenRouter's own model id from a catalog row.

    The sync stores `openrouter/` + OpenRouter's `id`, so stripping that prefix
    off the primary key gives the id back exactly - and the primary key is
    unique, so ids derived this way cannot collide.

    Do NOT derive this from `canonical_slug`. That column is not unique and is
    not the id a client sends: OpenRouter reports the same canonical_slug for
    variants of one model and for an alias and its dated snapshot alike, so
    `anthropic/claude-sonnet-4.5`, `anthropic/claude-sonnet-4.5:batch`, and
    `anthropic/claude-4.5-sonnet-20250929` all share the slug
    `anthropic/claude-4.5-sonnet-20250929`. Keying on it collapsed 117 ids into
    duplicates and dropped every stable alias in favour of a dated snapshot,
    which hid 263 of the 418 ids OpenRouter actually serves.

    The one exception is OpenRouter's own meta-model namespace
    (`openrouter/auto`, `openrouter/free`, the cloaked alphas). Their upstream id
    already begins with `openrouter/`, so the sync's prefixing was a no-op and
    stripping would corrupt them into `auto`/`free`. Those rows are identifiable
    because their canonical_slug equals their model_id.
    """
    if canonical_slug and canonical_slug == model_id:
        return model_id
    if model_id.startswith("openrouter/"):
        return model_id[len("openrouter/"):]
    return model_id


@router.post(
    "/chat/completions",
    summary="OpenAI-compatible chat completions (transparent passthrough)",
    description=(
        "Forwards the request body to OpenRouter without modelling it, and returns the "
        "upstream response verbatim - including error bodies, status codes, and Retry-After. "
        "Authenticate with a gateway project key as 'Authorization: Bearer <key>'. "
        "Send 'X-Provider-Api-Key' to bill your own OpenRouter key instead of the gateway's. "
        "No retries, no model substitution, no session persistence, no default injection."
    ),
)
async def chat_completions(
    request: Request,
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    x_project_id: Optional[str] = Header(default=None, alias="X-Project-Id"),
    x_provider_api_key: Optional[str] = Header(default=None, alias="X-Provider-Api-Key"),
):
    project_id, err = _resolve_caller(authorization, x_project_id)
    if err:
        return err

    raw = await request.body()
    if len(raw) > MAX_REQUEST_BYTES:
        return _openai_error(413, "Request body too large.", code="request_too_large")

    body, err = _prepare_body(raw)
    if err:
        return err

    allowed, remaining, reset_sec = check_rate_limit(project_id)
    if not allowed:
        return _openai_error(
            429,
            "Rate limit exceeded.",
            err_type="rate_limit_error",
            code="rate_limit_exceeded",
            headers={"Retry-After": str(max(1, reset_sec - 1))},
        )

    if GATEWAY_PROVIDER_MODE != "live":
        return _openai_error(
            503,
            "Gateway is running in mock mode; set GATEWAY_PROVIDER_MODE=live to reach a provider.",
            err_type="api_error",
            code="provider_mode_mock",
        )

    req_id = str(uuid.uuid4())
    model = str(body.get("model"))
    provider_key = (x_provider_api_key or "").strip() or None
    if body.get("stream"):
        return await _stream_completion(req_id, project_id, model, body, reset_sec, remaining, provider_key)
    return await _single_completion(req_id, project_id, model, body, reset_sec, remaining, provider_key)


def _rate_headers(reset_sec: int, remaining: int) -> Dict[str, str]:
    return {"X-RateLimit-Reset": str(reset_sec), "X-Remaining-Credits": str(remaining)}


async def _single_completion(
    req_id: str,
    project_id: str,
    model: str,
    body: Dict[str, Any],
    reset_sec: int,
    remaining: int,
    provider_key: Optional[str],
) -> Response:
    from ..api.v1 import now_ms

    key_label = mask_provider_api_key(provider_key)
    start = now_ms()
    try:
        status, raw_body, up_headers = await proxy_chat(body, api_key=provider_key)
    except Exception as exc:
        # Same failure the native route used to turn into a bare 500. Here it
        # becomes an OpenAI-shaped 504 plus a ledger row, so a timed-out call is
        # still visible in usage.
        detail = f"{type(exc).__name__}: {exc}"
        log_json(get_logger(), {
            "event": "upstream_transport_error",
            "op": "chat",
            "route": "openai_compat",
            "request_id": req_id,
            "project_id": project_id,
            "model_id": model,
            "api_key_label": key_label,
            "error": detail,
        })
        record_call(
            request_id=req_id, project_id=project_id, op="chat", provider="openrouter",
            model_id=model, status=504, latency_ms=now_ms() - start, usd=0.0,
            tags=dict(ROUTE_TAG), error_code="upstream_transport_error",
            api_key_label=key_label,
        )
        return _openai_error(
            504, f"Upstream transport failure: {detail}", err_type="api_error",
            code="upstream_transport_error", headers=_rate_headers(reset_sec, remaining),
        )

    latency = now_ms() - start
    payload: Dict[str, Any] = {}
    try:
        payload = json.loads(raw_body) if raw_body else {}
    except Exception:
        payload = {}

    record_call(
        request_id=req_id,
        project_id=project_id,
        op="chat",
        provider="openrouter",
        # The model OpenRouter actually served is more accurate than the one
        # asked for: it has resolved :free / :online / dated suffixes.
        model_id=str(payload.get("model") or model),
        status=status,
        latency_ms=latency,
        usage=_usage_from_payload(payload) if status < 400 else None,
        response_payload=payload if isinstance(payload, dict) else None,
        tags=dict(ROUTE_TAG),
        error_code=None if status < 400 else "provider_error",
        api_key_label=key_label,
    )

    headers = passthrough_headers(up_headers)
    headers.update(_rate_headers(reset_sec, remaining))
    # Relay the upstream body byte-for-byte. Re-serializing it here would drop
    # any field this gateway does not know about, which is exactly what the
    # route exists to avoid.
    return Response(
        content=raw_body,
        status_code=status,
        headers=headers,
        media_type=up_headers.get("content-type", "application/json"),
    )


class _UsageScanner:
    """Watches a copy of the SSE byte stream for the final usage chunk.

    The bytes forwarded to the client are never touched: this only ever sees a
    copy. Chunk boundaries on the wire do not align with SSE events, so lines
    are reassembled from a buffer rather than assumed to arrive whole.
    """

    def __init__(self) -> None:
        self._buffer = b""
        self.usage: Dict[str, Any] = {}
        self.identity: Dict[str, Any] = {}
        self.model: Optional[str] = None

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            self._consume_line(line)

    def _consume_line(self, line: bytes) -> None:
        text = line.strip()
        if not text.startswith(b"data:"):
            return
        data = text[5:].strip()
        if not data or data == b"[DONE]":
            return
        try:
            obj = json.loads(data)
        except Exception:
            return
        if not isinstance(obj, dict):
            return
        if isinstance(obj.get("usage"), dict):
            self.usage = obj["usage"]
        if obj.get("id"):
            self.identity["id"] = obj["id"]
        if obj.get("provider"):
            self.identity["provider"] = obj["provider"]
        if obj.get("model"):
            self.model = obj["model"]


async def _stream_completion(
    req_id: str,
    project_id: str,
    model: str,
    body: Dict[str, Any],
    reset_sec: int,
    remaining: int,
    provider_key: Optional[str],
) -> Response:
    from ..api.v1 import now_ms

    key_label = mask_provider_api_key(provider_key)
    start = now_ms()
    scanner = _UsageScanner()
    agen = proxy_chat_stream(body, api_key=provider_key)

    # Pull the first tuple before committing to a StreamingResponse, so an
    # upstream 4xx comes back as a real status with its real body rather than a
    # 200 containing an error event.
    try:
        first_status, first_chunk, first_headers = await agen.__anext__()
    except StopAsyncIteration:
        record_call(
            request_id=req_id, project_id=project_id, op="chat", provider="openrouter",
            model_id=model, status=502, latency_ms=now_ms() - start, usd=0.0,
            tags=dict(ROUTE_TAG), error_code="empty_upstream_stream",
            api_key_label=key_label,
        )
        return _openai_error(
            502, "Upstream closed the stream before sending anything.",
            err_type="api_error", code="empty_upstream_stream",
            headers=_rate_headers(reset_sec, remaining),
        )
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        log_json(get_logger(), {
            "event": "upstream_transport_error", "op": "chat_stream",
            "route": "openai_compat", "request_id": req_id,
            "project_id": project_id, "model_id": model,
            "api_key_label": key_label, "error": detail,
        })
        record_call(
            request_id=req_id, project_id=project_id, op="chat", provider="openrouter",
            model_id=model, status=504, latency_ms=now_ms() - start, usd=0.0,
            tags=dict(ROUTE_TAG), error_code="upstream_transport_error",
            api_key_label=key_label,
        )
        return _openai_error(
            504, f"Upstream transport failure: {detail}", err_type="api_error",
            code="upstream_transport_error", headers=_rate_headers(reset_sec, remaining),
        )

    if first_status >= 400:
        await agen.aclose()
        payload: Dict[str, Any] = {}
        try:
            payload = json.loads(first_chunk) if first_chunk else {}
        except Exception:
            payload = {}
        record_call(
            request_id=req_id, project_id=project_id, op="chat", provider="openrouter",
            model_id=model, status=first_status, latency_ms=now_ms() - start, usd=0.0,
            response_payload=payload if isinstance(payload, dict) else None,
            tags=dict(ROUTE_TAG), error_code="provider_error",
            api_key_label=key_label,
        )
        headers = passthrough_headers(first_headers)
        headers.update(_rate_headers(reset_sec, remaining))
        return Response(
            content=first_chunk,
            status_code=first_status,
            headers=headers,
            media_type=first_headers.get("content-type", "application/json"),
        )

    async def relay():
        try:
            async for _status, chunk, _hdrs in agen:
                scanner.feed(chunk)
                yield chunk
        finally:
            # Runs on normal completion and on client disconnect alike.
            # OpenRouter bills the generation either way, so a caller hanging up
            # mid-stream must not lose the row.
            try:
                record_call(
                    request_id=req_id,
                    project_id=project_id,
                    op="chat",
                    provider="openrouter",
                    model_id=scanner.model or model,
                    status=200,
                    latency_ms=now_ms() - start,
                    usage=scanner.usage,
                    response_payload=scanner.identity or None,
                    tags=dict(ROUTE_TAG),
                    api_key_label=key_label,
                )
            except Exception as exc:
                log_json(get_logger(), {
                    "event": "usage_log_failed", "op": "chat_stream",
                    "route": "openai_compat", "request_id": req_id,
                    "api_key_label": key_label,
                    "project_id": project_id, "error": f"{type(exc).__name__}: {exc}",
                })

    headers = passthrough_headers(first_headers)
    headers.update(_rate_headers(reset_sec, remaining))
    headers.pop("content-type", None)
    return StreamingResponse(
        relay(),
        status_code=first_status,
        headers=headers,
        media_type=first_headers.get("content-type", "text/event-stream"),
    )


@router.get(
    "/models",
    summary="OpenAI-compatible model list",
    description=(
        "The model catalog in OpenRouter's own envelope: {\"data\": [...]} with bare model "
        "ids, pricing, supported_parameters, and architecture. Distinct from GET /v1/models, "
        "which serves the gateway's own {\"models\": [...]} shape to the dashboard."
    ),
)
async def models(
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    x_project_id: Optional[str] = Header(default=None, alias="X-Project-Id"),
):
    _project_id, err = _resolve_caller(authorization, x_project_id)
    if err:
        return err

    with _db_lock:
        cur = DB.execute(
            "SELECT model_id, display_name, canonical_slug, created, description, "
            "context_window, pricing_current_json, architecture_json, top_provider_json, "
            "per_request_limits_json, supported_parameters_json, reasoning_json "
            "FROM models WHERE status = 'active' OR status IS NULL"
        )
        rows = cur.fetchall()

    def _loads(value, fallback):
        try:
            parsed = json.loads(value) if value else fallback
        except Exception:
            return fallback
        return parsed if parsed is not None else fallback

    items = []
    seen_ids: Dict[str, int] = {}
    for row in rows:
        model_id = row["model_id"] or ""
        bare = _bare_model_id(model_id, row["canonical_slug"])
        # Duplicate ids in a /models response are malformed, and a client
        # rendering a picker shows the model twice. Nothing should collapse onto
        # one id now that ids come from the primary key, but assert it here
        # rather than trust that.
        if bare in seen_ids:
            continue
        seen_ids[bare] = 1
        entry: Dict[str, Any] = {
            "id": bare,
            "object": "model",
            "owned_by": bare.split("/")[0] if "/" in bare else "openrouter",
            "name": row["display_name"] or bare,
            "created": row["created"],
            "description": row["description"],
            "context_length": row["context_window"],
            "architecture": _loads(row["architecture_json"], {}),
            "pricing": _loads(row["pricing_current_json"], {}),
            "top_provider": _loads(row["top_provider_json"], {}),
            "per_request_limits": _loads(row["per_request_limits_json"], None),
            "supported_parameters": _loads(row["supported_parameters_json"], []),
        }
        reasoning = _loads(row["reasoning_json"], None)
        if reasoning:
            entry["reasoning"] = reasoning
        items.append(entry)

    items.sort(key=lambda e: e["id"])
    return JSONResponse(content={"object": "list", "data": items})
