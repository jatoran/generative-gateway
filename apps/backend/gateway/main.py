from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from .core.config import load_provider_catalog
from .core.db import init_db, seed_models_if_empty
from .api.v1 import router as api_router
from .api.modalities import router as modalities_router
from .api.compat import router as compat_router
from .admin.admin_api import router as admin_router
from .core.metrics import metrics_response
from .core.errors import http_exception_handler, validation_exception_handler, error_envelope
from .core.observability.logging_utils import get_logger, redact_headers, log_json
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from .core.scheduler import start_schedulers
from .core.billing_identity import request_key
from fastapi.middleware.cors import CORSMiddleware
from fastapi import Response


app = FastAPI(title="Generative Gateway", version="0.1.0")


@app.middleware("http")
async def add_request_id(request: Request, call_next):
    import uuid
    request_id = str(uuid.uuid4())
    request.state.request_id = request_id
    logger = get_logger()
    import time as _t
    start = int(_t.time() * 1000)
    billing_token = request_key.set(request.headers.get("x-provider-api-key"))
    try:
        response = await call_next(request)
    except Exception as exc:
        # Ensure consistent error envelope and CORS headers even on errors
        from fastapi.responses import JSONResponse
        response = JSONResponse(status_code=500, content=error_envelope(request_id, 500, str(exc), code="internal"))
    finally:
        request_key.reset(billing_token)
    response.headers["X-Request-Id"] = request_id
    # Ensure CORS headers even on errors when enabled
    import os as _os
    if _os.getenv("ENABLE_CORS", "false").lower() in {"1", "true", "yes"}:
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Headers"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "*"
    try:
        latency = int(_t.time() * 1000) - start
        log_json(
            logger,
            {
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "latency_ms": latency,
                "client": request.client.host if request.client else None,
                "headers": redact_headers(dict(request.headers)),
            },
        )
    except Exception:
        pass
    return response


# Initialize DB and catalogs
init_db()
seed_models_if_empty()
load_provider_catalog()
try:
    import os as _os
    endpoint = _os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    if endpoint:
        provider = TracerProvider()
        processor = BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint))
        provider.add_span_processor(processor)
        trace.set_tracer_provider(provider)
        FastAPIInstrumentor.instrument_app(app)
        HTTPXClientInstrumentor().instrument()
except Exception:
    pass

# CORS: always on in dev to avoid browser blocks
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

@app.options("/{path:path}")
async def cors_preflight(path: str):
    resp = Response(status_code=204)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "*"
    return resp

@app.on_event("startup")
async def _start_bg():
    import asyncio
    loop = asyncio.get_event_loop()
    app.state.background_tasks = start_schedulers(loop)


@app.on_event("shutdown")
async def _stop_bg():
    import asyncio
    tasks = getattr(app.state, "background_tasks", [])
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


# Routers. The compat router mounts at /openai/v1 rather than /v1 because
# GET /v1/models already serves the dashboard's {"models": [...]} envelope and
# an OpenAI client asking the same path expects {"data": [...]}; a separate
# prefix keeps both shapes without content negotiation.
app.include_router(api_router)
# Routes for the model families /chat/completions cannot serve: decisions,
# rerank, speech, transcription, image, video. Same /v1 prefix, same ledger.
app.include_router(modalities_router)
app.include_router(compat_router)
app.include_router(admin_router)


# Error handlers
app.add_exception_handler(StarletteHTTPException, http_exception_handler)
app.add_exception_handler(RequestValidationError, validation_exception_handler)


@app.get("/metrics")
async def metrics_ep():
    return await metrics_response()


@app.get("/healthz")
async def healthz():
    import os
    return {"status": "ok", "uptime": os.getenv("HOSTNAME", "local")}
