from typing import Any, Dict, Optional

from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException


def error_envelope(
    request_id: str,
    status: int,
    message: str,
    provider_status: Optional[int] = None,
    code: str = "internal",
    *,
    err_type: Optional[str] = None,
    upstream: Optional[Dict[str, Any]] = None,
    retryable: Optional[bool] = None,
    hint: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "request_id": request_id,
        "routing": [],
        "error": {
            "code": code,
            "message": message,
            "type": err_type or code,
            "provider_status": provider_status,
            "retryable": bool(retryable) if retryable is not None else status in (408, 409, 429, 500, 502, 503, 504),
            "retry_after_sec": 30 if status in (429, 503) else 0,
            "upstream": upstream or None,
            "hint": hint,
        },
    }


# Upstream statuses that describe the *request* rather than the provider's
# health. Relaying these as 502 told the caller "the provider is broken, retry"
# when the truth was "your body is wrong, fix it and do not retry" - and a
# retrying client then paid for the same rejection repeatedly.
_CALLER_FAULT_STATUSES = {400, 401, 403, 404, 405, 409, 413, 415, 422}


def upstream_failure(
    request_id: str,
    *,
    provider: str,
    model: str,
    upstream_status: Optional[int],
    upstream_body: Optional[Dict[str, Any]],
    attempts: list,
    message: str,
    circuit_open: bool = False,
    hint: Optional[str] = None,
) -> tuple[int, Dict[str, Any]]:
    """Map an upstream failure onto the status the caller should actually see.

    Returns (http_status, envelope). A caller-fault status is passed through
    unchanged and marked non-retryable; everything else - a real provider fault,
    a transport failure, an exhausted circuit - stays a retryable 502.
    """
    caller_fault = upstream_status in _CALLER_FAULT_STATUSES
    status = upstream_status if caller_fault else 502
    upstream_message = None
    if isinstance(upstream_body, dict):
        err = upstream_body.get("error")
        if isinstance(err, dict):
            upstream_message = err.get("message")
        elif isinstance(err, str):
            upstream_message = err
    envelope = {
        "request_id": request_id,
        "error": {
            "code": _map_code(status) if caller_fault else "provider_error",
            "message": (upstream_message or message) if caller_fault else message,
            "type": "upstream_rejected" if caller_fault else "provider_error",
            "provider_status": upstream_status if caller_fault else 502,
            "retryable": not caller_fault,
            "retry_after_sec": 30 if status in (429, 503) else 0,
            "upstream": {
                "provider": provider,
                "model": model,
                "status": upstream_status,
                "body": upstream_body or None,
            },
            "circuit_open": circuit_open,
            "hint": hint,
        },
        "routing": attempts,
    }
    return status, envelope


async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    rid = getattr(getattr(request, "state", None), "request_id", "")
    body = error_envelope(rid, exc.status_code, str(exc.detail), code=_map_code(exc.status_code))
    return JSONResponse(status_code=exc.status_code, content=body)


async def validation_exception_handler(request: Request, exc: RequestValidationError):
    rid = getattr(getattr(request, "state", None), "request_id", "")
    body = error_envelope(rid, 422, "Validation error", code="bad_request")
    return JSONResponse(status_code=422, content=body)


def _map_code(status: int) -> str:
    if status == 400:
        return "bad_request"
    if status == 401:
        return "unauthorized"
    if status == 403:
        return "forbidden"
    if status == 404:
        return "not_found"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "provider_error"
    return "internal"
