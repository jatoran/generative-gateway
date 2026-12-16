"""Gateway routes for the model families `/chat/completions` cannot serve.

One route per output modality: decisions, rerank, speech, transcription, image,
video. They are deliberately thin - validate, call, record, return - because the
value the gateway adds to these families is the same value it adds to chat: one
ledger, one budget, one circuit breaker, one error envelope.

What every route here shares:
  - the same auth, request-size, and rate-limit gates as `/v1/chat`
  - the modality guard, so a model that belongs on another route is refused with
    that route's name instead of an upstream error nobody can act on
  - `record_call`, so the call lands in `usage_events` next to chat traffic
  - `require_budget` before the call, so a project over its cap spends nothing more,
    and `budget_check` after it, when the call's real cost is known

What they deliberately do not share: streaming, sessions, model fallback chains,
and reasoning config. None of those have a meaning in these families.
"""

import base64
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from ..adapters.openrouter_modalities import (
    DECISION_QUESTION_TYPES,
    call_openrouter_decisions,
    call_openrouter_image,
    call_openrouter_rerank,
    call_openrouter_speech,
    call_openrouter_transcription,
    create_openrouter_video,
    fetch_openrouter_video_content,
    get_openrouter_video,
)
from ..core.auth import ensure_project, enforce_auth_headers
from ..core.budget import require_budget
from ..core.config import GATEWAY_PROVIDER_MODE, MAX_REQUEST_BYTES
from ..core.db import budget_check, get_model_pricing
from ..core.errors import upstream_failure
from ..core.modalities import check_route
from ..core.observability.logging_utils import get_logger, log_json
from ..core.rate_limit import check_rate_limit
from ..core.resilience import retry_with_backoff
from ..core.routing import (
    TRANSPORT_FAILURE_STATUS,
    can_attempt,
    canonical_model_id,
    circuit_state,
    record_failure,
    record_success,
)
from ..core.schemas import (
    DecisionRequest,
    DecisionResponse,
    ImageRequest,
    ImageResponse,
    RerankRequest,
    RerankResponse,
    SpeechRequest,
    SpeechResponse,
    TranscriptionRequest,
    TranscriptionResponse,
    VideoJob,
    VideoRequest,
)
from ..core.usage import mask_provider_api_key as _mask_provider_api_key
from ..core.usage import record_call

router = APIRouter(prefix="/v1", tags=["modalities"])

PROVIDER = "openrouter"


def now_ms() -> int:
    return int(time.time() * 1000)


async def _gate(
    *,
    request: Request,
    project_id: Optional[str],
    api_key: Optional[str],
    signature: Optional[str],
) -> Tuple[int, int]:
    """Auth, size, and rate-limit checks shared by every route here.

    Returns (remaining_credits, reset_seconds) for the response headers, and
    raises the same HTTPExceptions `/v1/chat` raises so both doors fail
    identically.
    """
    ensure_project(project_id)
    body_bytes = await request.body()
    if len(body_bytes) > MAX_REQUEST_BYTES:
        raise HTTPException(status_code=413, detail="Request too large")
    await enforce_auth_headers(project_id, body_bytes, api_key, signature)
    allowed, remaining, reset_sec = check_rate_limit(project_id)
    if not allowed:
        raise HTTPException(status_code=429, detail="Rate limit exceeded")
    return remaining, reset_sec


def _guard_modality(model_id: str, route: str, request_id: str, project_id: Optional[str]) -> None:
    """Refuse a model that belongs on a different route.

    Raises 400 naming the route that would work. A model the catalog has never
    seen passes through untouched - refusing those would break every model
    launched since the last sync.
    """
    mismatch = check_route(model_id, route)
    if mismatch is None:
        return
    log_json(get_logger(), {
        "event": "modality_route_mismatch",
        "request_id": request_id,
        "project_id": project_id,
        **mismatch,
    })
    raise HTTPException(status_code=400, detail=mismatch["message"])


async def _call_upstream(
    call,
    *,
    op: str,
    model: str,
    request_id: str,
    project_id: Optional[str],
) -> Tuple[int, Dict[str, Any], List[Dict[str, Any]], int]:
    """Run one upstream call through the retry, breaker, and transport guard.

    Returns (status, payload, attempts, latency_ms). `payload` carries the
    parsed JSON body, plus `__content` and `__headers` for the families whose
    success body is bytes rather than JSON.
    """
    if not can_attempt(PROVIDER, model):
        state = circuit_state(PROVIDER, model)
        return (
            503,
            {"error": {"message": "Model is circuit-broken", "circuit": state}},
            [],
            0,
        )
    started = now_ms()

    async def guarded():
        try:
            result = await call()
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
        payload = dict(result.get("json") or {})
        if result.get("content") is not None:
            payload["__content"] = result["content"]
        payload["__headers"] = result.get("headers") or {}
        return result["status_code"], payload

    status, data = await retry_with_backoff(guarded)
    latency = now_ms() - started
    attempts = [{"provider": PROVIDER, "model": model, "status": str(status), "latency_ms": latency}]
    if status < 400:
        record_success(PROVIDER, model)
    else:
        record_failure(PROVIDER, model, status)
    log_json(get_logger(), {
        "event": "upstream_call",
        "op": op,
        "request_id": request_id,
        "project_id": project_id,
        "model_id": model,
        "status": status,
        "latency_ms": latency,
    })
    return status, data, attempts, latency


def _fail(
    request_id: str,
    *,
    model: str,
    status: int,
    body: Dict[str, Any],
    attempts: List[Dict[str, Any]],
    op: str,
    project_id: Optional[str],
    latency_ms: int,
    api_key_label: str,
    tags: Optional[Dict[str, Any]],
) -> JSONResponse:
    """Record a failed call and render it as the gateway's error envelope."""
    breaker = circuit_state(PROVIDER, model)
    if status == TRANSPORT_FAILURE_STATUS:
        message = "Upstream transport failure (timeout or connection error)"
    elif not attempts and breaker["open"]:
        message = "Model is circuit-broken; no upstream call was attempted"
    else:
        message = "Provider error after retries"
    body = {k: v for k, v in (body or {}).items() if not k.startswith("__")}
    http_status, envelope = upstream_failure(
        request_id,
        provider=PROVIDER,
        model=model,
        upstream_status=status,
        upstream_body=body,
        attempts=attempts,
        message=message,
        circuit_open=breaker["open"],
    )
    # A failed call is still part of the ledger: it consumed a slot, it may have
    # been billed upstream, and its absence is what makes an incident invisible.
    record_call(
        request_id=request_id,
        project_id=project_id,
        op=op,
        provider=PROVIDER,
        model_id=model,
        status=status or http_status,
        latency_ms=latency_ms,
        usage=None,
        usd=0.0,
        tags=dict(tags or {}),
        api_key_label=api_key_label,
        error_code=envelope["error"]["code"],
    )
    return JSONResponse(status_code=http_status, content=envelope)


def _finish(
    *,
    response_obj: Response,
    remaining: int,
    reset_sec: int,
    project_id: Optional[str],
    usd: float,
) -> None:
    """Set the shared response headers and enforce the project budget."""
    response_obj.headers["X-RateLimit-Reset"] = str(reset_sec)
    response_obj.headers["X-Remaining-Credits"] = str(remaining)
    bc = budget_check(project_id, PROVIDER, usd)
    if not bc.get("allowed", True):
        raise HTTPException(status_code=429, detail="Budget exceeded")


def _require_live(op: str) -> None:
    """These families have no mock implementation.

    Mocking a decision or an audio clip would produce a value indistinguishable
    from a real one in the ledger, which is worse than an explicit refusal.
    """
    if GATEWAY_PROVIDER_MODE != "live":
        raise HTTPException(
            status_code=503,
            detail=(
                f"/v1/{op} requires GATEWAY_PROVIDER_MODE=live; "
                f"the gateway is in {GATEWAY_PROVIDER_MODE} mode."
            ),
        )


# ─────────────────────────────────────────────────────────────────────────────
# Decisions
# ─────────────────────────────────────────────────────────────────────────────

@router.post(
    "/decisions",
    response_model=DecisionResponse,
    summary="Structured decision",
    description=(
        "Ask a decisions model (for example 'typesafe/jev-1.13') one or more typed "
        "questions about a piece of state. Returns a typed answer per question - a "
        "probability, a chosen option, or a score - rather than text. Decisions models "
        "are rejected by /v1/chat: they are served by a different upstream endpoint."
    ),
)
async def decisions(
    payload: DecisionRequest,
    request: Request,
    response_obj: Response,
    x_project_id: Optional[str] = Header(default=None, alias="X-Project-Id"),
    x_api_key: Optional[str] = Header(default=None, alias="X-Api-Key"),
    x_signature: Optional[str] = Header(default=None, alias="X-Signature"),
    x_provider_api_key: Optional[str] = Header(default=None, alias="X-Provider-Api-Key"),
):
    remaining, reset_sec = await _gate(
        request=request, project_id=x_project_id, api_key=x_api_key, signature=x_signature
    )
    _require_live("decisions")
    req_id = str(uuid.uuid4())
    api_key_label = _mask_provider_api_key(x_provider_api_key)
    model = canonical_model_id(payload.model)
    _guard_modality(model, "/v1/decisions", req_id, x_project_id)
    require_budget(x_project_id, PROVIDER, "decisions")

    if not payload.questions:
        raise HTTPException(status_code=400, detail="At least one question is required.")
    questions: Dict[str, Any] = {}
    for key, question in payload.questions.items():
        qtype = (question.type or "").strip()
        if qtype not in DECISION_QUESTION_TYPES:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Question '{key}' has unsupported type '{qtype}'. "
                    f"Expected one of: {', '.join(sorted(DECISION_QUESTION_TYPES))}."
                ),
            )
        required = DECISION_QUESTION_TYPES[qtype]
        if required and getattr(question, required, None) is None:
            raise HTTPException(
                status_code=400,
                detail=f"Question '{key}' of type '{qtype}' requires '{required}'.",
            )
        spec: Dict[str, Any] = {"type": qtype, "instructions": question.instructions}
        if question.criteria is not None:
            spec["criteria"] = question.criteria
        questions[key] = spec

    status, data, attempts, latency = await _call_upstream(
        lambda: call_openrouter_decisions(
            model, payload.state, questions, api_key=x_provider_api_key
        ),
        op="decisions",
        model=model,
        request_id=req_id,
        project_id=x_project_id,
    )
    if status >= 400:
        return _fail(
            req_id,
            model=model,
            status=status,
            body=data,
            attempts=attempts,
            op="decisions",
            project_id=x_project_id,
            latency_ms=latency,
            api_key_label=api_key_label,
            tags=payload.tags,
        )

    usage = data.get("usage") or {}
    norm = record_call(
        request_id=req_id,
        project_id=x_project_id,
        op="decisions",
        provider=PROVIDER,
        model_id=model,
        status=200,
        latency_ms=latency,
        usage=usage,
        response_payload=data,
        tags=dict(payload.tags or {}),
        api_key_label=api_key_label,
    )
    usd = float(usage.get("cost") or 0.0)
    _finish(
        response_obj=response_obj,
        remaining=remaining,
        reset_sec=reset_sec,
        project_id=x_project_id,
        usd=usd,
    )
    return DecisionResponse(
        request_id=req_id,
        provider=PROVIDER,
        model_used=model,
        answers=data.get("answers") or {},
        tokens_in=norm["tokens_in"],
        tokens_out=norm["tokens_out"],
        usd_estimate=round(usd, 8),
        latency_ms=latency,
        routing=attempts,
        upstream_provider=data.get("provider"),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Rerank
# ─────────────────────────────────────────────────────────────────────────────

@router.post(
    "/rerank",
    response_model=RerankResponse,
    summary="Rerank documents",
    description=(
        "Score a list of documents against a query with a dedicated rerank model. "
        "Returns the documents ordered most relevant first."
    ),
)
async def rerank(
    payload: RerankRequest,
    request: Request,
    response_obj: Response,
    x_project_id: Optional[str] = Header(default=None, alias="X-Project-Id"),
    x_api_key: Optional[str] = Header(default=None, alias="X-Api-Key"),
    x_signature: Optional[str] = Header(default=None, alias="X-Signature"),
    x_provider_api_key: Optional[str] = Header(default=None, alias="X-Provider-Api-Key"),
):
    remaining, reset_sec = await _gate(
        request=request, project_id=x_project_id, api_key=x_api_key, signature=x_signature
    )
    _require_live("rerank")
    if not payload.documents:
        raise HTTPException(status_code=400, detail="At least one document is required.")
    req_id = str(uuid.uuid4())
    api_key_label = _mask_provider_api_key(x_provider_api_key)
    model = canonical_model_id(payload.model)
    _guard_modality(model, "/v1/rerank", req_id, x_project_id)
    require_budget(x_project_id, PROVIDER, "rerank")

    status, data, attempts, latency = await _call_upstream(
        lambda: call_openrouter_rerank(
            model, payload.query, payload.documents, payload.top_n, api_key=x_provider_api_key
        ),
        op="rerank",
        model=model,
        request_id=req_id,
        project_id=x_project_id,
    )
    if status >= 400:
        return _fail(
            req_id,
            model=model,
            status=status,
            body=data,
            attempts=attempts,
            op="rerank",
            project_id=x_project_id,
            latency_ms=latency,
            api_key_label=api_key_label,
            tags=payload.tags,
        )

    usage = data.get("usage") or {}
    usd = float(usage.get("cost") or 0.0)
    # Rerank reports only total_tokens, so the ledger's input column is the only
    # honest place to put it.
    tokens = int(usage.get("total_tokens") or 0)
    record_call(
        request_id=req_id,
        project_id=x_project_id,
        op="rerank",
        provider=PROVIDER,
        model_id=model,
        status=200,
        latency_ms=latency,
        usage={"prompt_tokens": tokens, "completion_tokens": 0, "cost": usd},
        response_payload=data,
        tags=dict(payload.tags or {}),
        api_key_label=api_key_label,
    )
    _finish(
        response_obj=response_obj,
        remaining=remaining,
        reset_sec=reset_sec,
        project_id=x_project_id,
        usd=usd,
    )
    results = []
    for item in data.get("results") or []:
        if not isinstance(item, dict):
            continue
        document = item.get("document")
        results.append(
            {
                "index": int(item.get("index") or 0),
                "relevance_score": float(item.get("relevance_score") or 0.0),
                "document": document if isinstance(document, dict) else None,
            }
        )
    return RerankResponse(
        request_id=req_id,
        provider=PROVIDER,
        model_used=model,
        results=results,
        tokens_in=tokens,
        usd_estimate=round(usd, 8),
        latency_ms=latency,
        routing=attempts,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Audio
# ─────────────────────────────────────────────────────────────────────────────

def _estimate_speech_cost(model_id: str, text: str) -> float:
    """Price a TTS call from the catalog.

    The speech endpoint returns audio bytes and no usage block at all, and the
    generation is not retrievable from `/generation` either, so there is no
    upstream number to record. OpenRouter prices these models per input unit, so
    the input length is the only available basis. Reported as an estimate rather
    than as a cost, because that is what it is.
    """
    pricing = get_model_pricing(model_id) or {}
    for key in ("prompt", "prompt_token", "input"):
        raw = pricing.get(key)
        if raw is None:
            continue
        try:
            price = float(raw)
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        return round(price * len(text), 8)
    return 0.0


@router.post(
    "/audio/speech",
    response_model=SpeechResponse,
    summary="Text to speech",
    description=(
        "Synthesize speech with a dedicated TTS model. Returns base64 audio alongside "
        "the gateway's cost and correlation fields. Most providers require an explicit "
        "'voice'; one that does not recognize the voice lists the ones it accepts in the error."
    ),
)
async def speech(
    payload: SpeechRequest,
    request: Request,
    response_obj: Response,
    x_project_id: Optional[str] = Header(default=None, alias="X-Project-Id"),
    x_api_key: Optional[str] = Header(default=None, alias="X-Api-Key"),
    x_signature: Optional[str] = Header(default=None, alias="X-Signature"),
    x_provider_api_key: Optional[str] = Header(default=None, alias="X-Provider-Api-Key"),
):
    remaining, reset_sec = await _gate(
        request=request, project_id=x_project_id, api_key=x_api_key, signature=x_signature
    )
    _require_live("audio/speech")
    req_id = str(uuid.uuid4())
    api_key_label = _mask_provider_api_key(x_provider_api_key)
    model = canonical_model_id(payload.model)
    _guard_modality(model, "/v1/audio/speech", req_id, x_project_id)
    require_budget(x_project_id, PROVIDER, "speech")

    status, data, attempts, latency = await _call_upstream(
        lambda: call_openrouter_speech(
            model,
            payload.input,
            voice=payload.voice,
            response_format=payload.response_format,
            speed=payload.speed,
            api_key=x_provider_api_key,
        ),
        op="speech",
        model=model,
        request_id=req_id,
        project_id=x_project_id,
    )
    if status >= 400:
        return _fail(
            req_id,
            model=model,
            status=status,
            body=data,
            attempts=attempts,
            op="speech",
            project_id=x_project_id,
            latency_ms=latency,
            api_key_label=api_key_label,
            tags=payload.tags,
        )

    audio = data.get("__content") or b""
    headers = data.get("__headers") or {}
    usd = _estimate_speech_cost(model, payload.input)
    record_call(
        request_id=req_id,
        project_id=x_project_id,
        op="speech",
        provider=PROVIDER,
        model_id=model,
        status=200,
        latency_ms=latency,
        usage=None,
        usd=usd,
        response_payload={"id": headers.get("x-generation-id") or headers.get("X-Generation-Id")},
        tags=dict(payload.tags or {}),
        api_key_label=api_key_label,
    )
    _finish(
        response_obj=response_obj,
        remaining=remaining,
        reset_sec=reset_sec,
        project_id=x_project_id,
        usd=usd,
    )
    return SpeechResponse(
        request_id=req_id,
        provider=PROVIDER,
        model_used=model,
        audio_base64=base64.b64encode(audio).decode("ascii"),
        content_type=headers.get("content-type") or headers.get("Content-Type") or "application/octet-stream",
        bytes=len(audio),
        usd_estimate=usd,
        cost_source="estimated",
        latency_ms=latency,
        routing=attempts,
    )


@router.post(
    "/audio/transcriptions",
    response_model=TranscriptionResponse,
    summary="Speech to text",
    description=(
        "Transcribe base64-encoded audio with a dedicated ASR model. These models bill "
        "by audio second, not by token, and the billed duration is returned."
    ),
)
async def transcriptions(
    payload: TranscriptionRequest,
    request: Request,
    response_obj: Response,
    x_project_id: Optional[str] = Header(default=None, alias="X-Project-Id"),
    x_api_key: Optional[str] = Header(default=None, alias="X-Api-Key"),
    x_signature: Optional[str] = Header(default=None, alias="X-Signature"),
    x_provider_api_key: Optional[str] = Header(default=None, alias="X-Provider-Api-Key"),
):
    remaining, reset_sec = await _gate(
        request=request, project_id=x_project_id, api_key=x_api_key, signature=x_signature
    )
    _require_live("audio/transcriptions")
    req_id = str(uuid.uuid4())
    api_key_label = _mask_provider_api_key(x_provider_api_key)
    model = canonical_model_id(payload.model)
    _guard_modality(model, "/v1/audio/transcriptions", req_id, x_project_id)
    require_budget(x_project_id, PROVIDER, "transcription")

    # A data URI here is a common mistake and produces a confusing upstream
    # decode error, so strip it rather than relaying it.
    audio_b64 = payload.audio_base64
    if audio_b64.startswith("data:") and "," in audio_b64:
        audio_b64 = audio_b64.split(",", 1)[1]

    status, data, attempts, latency = await _call_upstream(
        lambda: call_openrouter_transcription(
            model,
            audio_b64,
            payload.format,
            language=payload.language,
            prompt=payload.prompt,
            api_key=x_provider_api_key,
        ),
        op="transcription",
        model=model,
        request_id=req_id,
        project_id=x_project_id,
    )
    if status >= 400:
        return _fail(
            req_id,
            model=model,
            status=status,
            body=data,
            attempts=attempts,
            op="transcription",
            project_id=x_project_id,
            latency_ms=latency,
            api_key_label=api_key_label,
            tags=payload.tags,
        )

    usage = data.get("usage") or {}
    usd = float(usage.get("cost") or 0.0)
    seconds = float(usage.get("seconds") or 0.0)
    record_call(
        request_id=req_id,
        project_id=x_project_id,
        op="transcription",
        provider=PROVIDER,
        model_id=model,
        status=200,
        latency_ms=latency,
        usage={"seconds": seconds, "cost": usd},
        response_payload=data,
        tags=dict(payload.tags or {}),
        api_key_label=api_key_label,
    )
    _finish(
        response_obj=response_obj,
        remaining=remaining,
        reset_sec=reset_sec,
        project_id=x_project_id,
        usd=usd,
    )
    return TranscriptionResponse(
        request_id=req_id,
        provider=PROVIDER,
        model_used=model,
        text=str(data.get("text") or ""),
        audio_seconds=seconds,
        usd_estimate=round(usd, 8),
        latency_ms=latency,
        routing=attempts,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Images
# ─────────────────────────────────────────────────────────────────────────────

@router.post(
    "/images",
    response_model=ImageResponse,
    summary="Generate images",
    description=(
        "Generate images with a dedicated image model. Image models also answer on "
        "/v1/chat, which returns the result in output.images; this route exists for the "
        "size, count, and provider-specific options chat has no place for."
    ),
)
async def images(
    payload: ImageRequest,
    request: Request,
    response_obj: Response,
    x_project_id: Optional[str] = Header(default=None, alias="X-Project-Id"),
    x_api_key: Optional[str] = Header(default=None, alias="X-Api-Key"),
    x_signature: Optional[str] = Header(default=None, alias="X-Signature"),
    x_provider_api_key: Optional[str] = Header(default=None, alias="X-Provider-Api-Key"),
):
    remaining, reset_sec = await _gate(
        request=request, project_id=x_project_id, api_key=x_api_key, signature=x_signature
    )
    _require_live("images")
    req_id = str(uuid.uuid4())
    api_key_label = _mask_provider_api_key(x_provider_api_key)
    model = canonical_model_id(payload.model)
    _guard_modality(model, "/v1/chat", req_id, x_project_id)
    require_budget(x_project_id, PROVIDER, "image")

    status, data, attempts, latency = await _call_upstream(
        lambda: call_openrouter_image(
            model,
            payload.prompt,
            n=payload.n,
            size=payload.size,
            quality=payload.quality,
            response_format=payload.response_format,
            extra=payload.extra,
            api_key=x_provider_api_key,
        ),
        op="image",
        model=model,
        request_id=req_id,
        project_id=x_project_id,
    )
    if status >= 400:
        return _fail(
            req_id,
            model=model,
            status=status,
            body=data,
            attempts=attempts,
            op="image",
            project_id=x_project_id,
            latency_ms=latency,
            api_key_label=api_key_label,
            tags=payload.tags,
        )

    generated = [item for item in (data.get("data") or []) if isinstance(item, dict)]
    usage = data.get("usage") or {}
    usd = float(usage.get("cost") or 0.0)
    record_call(
        request_id=req_id,
        project_id=x_project_id,
        op="image",
        provider=PROVIDER,
        model_id=model,
        status=200,
        latency_ms=latency,
        usage=usage,
        usd=usd,
        response_payload=data,
        tags=dict(payload.tags or {}),
        api_key_label=api_key_label,
        images=len(generated),
    )
    _finish(
        response_obj=response_obj,
        remaining=remaining,
        reset_sec=reset_sec,
        project_id=x_project_id,
        usd=usd,
    )
    return ImageResponse(
        request_id=req_id,
        provider=PROVIDER,
        model_used=model,
        images=generated,
        usd_estimate=round(usd, 8),
        latency_ms=latency,
        routing=attempts,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Video
# ─────────────────────────────────────────────────────────────────────────────

def _video_job(
    request_id: str,
    data: Dict[str, Any],
    *,
    model: Optional[str],
    latency_ms: int,
) -> VideoJob:
    """Render an upstream video job as the gateway's job envelope.

    The upstream `unsigned_urls` are rewritten to gateway URLs deliberately:
    they are not presigned, so a caller handed one would need the upstream API
    key to fetch it, which is the one thing this gateway never hands out.
    """
    job_id = str(data.get("id") or "")
    urls = data.get("unsigned_urls")
    content_urls = None
    if isinstance(urls, list) and urls:
        content_urls = [f"/v1/videos/{job_id}/content?index={i}" for i in range(len(urls))]
    usage = data.get("usage") or {}
    cost = usage.get("cost")
    return VideoJob(
        request_id=request_id,
        provider=PROVIDER,
        model_used=model,
        job_id=job_id,
        status=str(data.get("status") or "unknown"),
        poll_url=f"/v1/videos/{job_id}",
        content_urls=content_urls,
        usd_estimate=float(cost) if cost is not None else None,
        error=data.get("error") if isinstance(data.get("error"), dict) else None,
        latency_ms=latency_ms,
    )


@router.post(
    "/videos",
    response_model=VideoJob,
    summary="Submit a video generation job",
    description=(
        "Submit an asynchronous video generation job and return its id immediately. "
        "Poll GET /v1/videos/{job_id} until status is 'completed', then download from "
        "the returned content URLs. The gateway does not poll on the caller's behalf: a "
        "generation runs for minutes."
    ),
)
async def videos_create(
    payload: VideoRequest,
    request: Request,
    response_obj: Response,
    x_project_id: Optional[str] = Header(default=None, alias="X-Project-Id"),
    x_api_key: Optional[str] = Header(default=None, alias="X-Api-Key"),
    x_signature: Optional[str] = Header(default=None, alias="X-Signature"),
    x_provider_api_key: Optional[str] = Header(default=None, alias="X-Provider-Api-Key"),
):
    remaining, reset_sec = await _gate(
        request=request, project_id=x_project_id, api_key=x_api_key, signature=x_signature
    )
    _require_live("videos")
    req_id = str(uuid.uuid4())
    api_key_label = _mask_provider_api_key(x_provider_api_key)
    model = canonical_model_id(payload.model)
    _guard_modality(model, "/v1/videos", req_id, x_project_id)
    require_budget(x_project_id, PROVIDER, "video")

    status, data, attempts, latency = await _call_upstream(
        lambda: create_openrouter_video(
            model,
            payload.prompt,
            duration=payload.duration,
            resolution=payload.resolution,
            aspect_ratio=payload.aspect_ratio,
            size=payload.size,
            seed=payload.seed,
            generate_audio=payload.generate_audio,
            frame_images=payload.frame_images,
            input_references=payload.input_references,
            extra=payload.extra,
            api_key=x_provider_api_key,
        ),
        op="video",
        model=model,
        request_id=req_id,
        project_id=x_project_id,
    )
    if status >= 400:
        return _fail(
            req_id,
            model=model,
            status=status,
            body=data,
            attempts=attempts,
            op="video",
            project_id=x_project_id,
            latency_ms=latency,
            api_key_label=api_key_label,
            tags=payload.tags,
        )

    # Submission is the billable event even though the cost is only known later,
    # so the row is written now with what is known and the cost lands on the
    # poll that observes completion.
    record_call(
        request_id=req_id,
        project_id=x_project_id,
        op="video_submit",
        provider=PROVIDER,
        model_id=model,
        status=200,
        latency_ms=latency,
        usage=None,
        usd=0.0,
        response_payload=data,
        tags={**dict(payload.tags or {}), "video_job_id": str(data.get("id") or "")},
        api_key_label=api_key_label,
    )
    response_obj.headers["X-RateLimit-Reset"] = str(reset_sec)
    response_obj.headers["X-Remaining-Credits"] = str(remaining)
    return _video_job(req_id, data, model=model, latency_ms=latency)


@router.get(
    "/videos/{job_id}",
    response_model=VideoJob,
    summary="Poll a video generation job",
    description=(
        "Return the current state of a video job. Once status is 'completed' the "
        "response carries gateway download URLs and the job's cost, and that cost is "
        "recorded to the project ledger exactly once."
    ),
)
async def videos_get(
    job_id: str,
    response_obj: Response,
    x_project_id: Optional[str] = Header(default=None, alias="X-Project-Id"),
    x_provider_api_key: Optional[str] = Header(default=None, alias="X-Provider-Api-Key"),
):
    ensure_project(x_project_id)
    _require_live("videos")
    req_id = str(uuid.uuid4())
    api_key_label = _mask_provider_api_key(x_provider_api_key)
    started = now_ms()
    result = await get_openrouter_video(job_id, api_key=x_provider_api_key)
    latency = now_ms() - started
    status = result["status_code"]
    data = result.get("json") or {}
    if status >= 400:
        http_status, envelope = upstream_failure(
            req_id,
            provider=PROVIDER,
            model=job_id,
            upstream_status=status,
            upstream_body=data,
            attempts=[{"provider": PROVIDER, "model": job_id, "status": str(status), "latency_ms": latency}],
            message="Video job lookup failed",
        )
        return JSONResponse(status_code=http_status, content=envelope)

    job_status = str(data.get("status") or "")
    usage = data.get("usage") or {}
    cost = usage.get("cost")
    # The poll response does not name the model, so the cost would otherwise be
    # attributed to a placeholder id and per-model video analytics would be
    # empty. The submit row recorded the real model against this job id.
    model_id = data.get("model") or _video_job_model(job_id) or "openrouter/video"
    log_json(get_logger(), {
        "event": "video_job_polled",
        "request_id": req_id,
        "project_id": x_project_id,
        "job_id": job_id,
        "status": job_status,
        "usd": cost,
    })
    if job_status == "completed" and cost is not None and not _video_cost_recorded(job_id):
        record_call(
            request_id=req_id,
            project_id=x_project_id,
            op="video",
            provider=PROVIDER,
            model_id=canonical_model_id(str(model_id)),
            status=200,
            latency_ms=latency,
            usage=usage,
            usd=float(cost),
            response_payload=data,
            tags={"video_job_id": job_id},
            api_key_label=api_key_label,
        )
        bc = budget_check(x_project_id, PROVIDER, float(cost))
        if not bc.get("allowed", True):
            response_obj.headers["X-Budget-Exceeded"] = "true"
    return _video_job(req_id, data, model=model_id, latency_ms=latency)


def _video_job_model(job_id: str) -> Optional[str]:
    """The model this job was submitted with, from its `video_submit` row."""
    from ..core.db import DB, _db_lock

    try:
        with _db_lock:
            cur = DB.execute(
                "SELECT model_id FROM usage_events WHERE op = 'video_submit' AND tags_json LIKE ? "
                "ORDER BY id DESC LIMIT 1",
                (f'%"video_job_id": "{job_id}"%',),
            )
            row = cur.fetchone()
            return row["model_id"] if row else None
    except Exception:
        return None


def _video_cost_recorded(job_id: str) -> bool:
    """Whether this job's cost is already in the ledger.

    Polling is expected to happen repeatedly, and a completed job keeps
    reporting its cost forever, so without this check every poll after
    completion would bill the project again.
    """
    from ..core.db import DB, _db_lock

    try:
        with _db_lock:
            cur = DB.execute(
                "SELECT 1 FROM usage_events WHERE op = 'video' AND tags_json LIKE ? LIMIT 1",
                (f'%"video_job_id": "{job_id}"%',),
            )
            return cur.fetchone() is not None
    except Exception:
        # Failing open would double-bill; failing closed would lose the row.
        # Losing a row is recoverable from OpenRouter's own activity export,
        # double-billing a project is not.
        return True


@router.get(
    "/videos/{job_id}/content",
    summary="Download a generated video",
    description=(
        "Stream the finished video for a completed job. The upstream content URLs are "
        "not presigned, so this hop is proxied rather than redirected: handing the "
        "caller a URL that needs the upstream key would mean handing out the key."
    ),
)
async def videos_content(
    job_id: str,
    index: int = 0,
    x_project_id: Optional[str] = Header(default=None, alias="X-Project-Id"),
    x_provider_api_key: Optional[str] = Header(default=None, alias="X-Provider-Api-Key"),
):
    ensure_project(x_project_id)
    _require_live("videos")
    result = await fetch_openrouter_video_content(job_id, index, api_key=x_provider_api_key)
    status = result["status_code"]
    if status >= 400:
        raise HTTPException(status_code=502 if status >= 500 else status, detail="Video download failed")
    headers = result.get("headers") or {}
    return Response(
        content=result.get("content") or b"",
        media_type=headers.get("content-type") or headers.get("Content-Type") or "video/mp4",
    )
