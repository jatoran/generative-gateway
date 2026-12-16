from typing import Optional
from fastapi.responses import PlainTextResponse


try:
    from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest

    _REG = CollectorRegistry()
    LLM_REQUESTS = Counter("llm_requests_total", "Total LLM requests", ["provider", "model", "op", "status"], registry=_REG)
    LLM_LATENCY = Histogram("llm_latency_seconds", "LLM latency seconds", ["provider", "model", "op"], registry=_REG)
    LLM_TOKENS = Counter("llm_tokens_total", "Total tokens", ["provider", "model", "project_id", "type"], registry=_REG)
    LLM_COST = Counter("llm_cost_usd_total", "Total cost USD", ["provider", "model", "project_id"], registry=_REG)

    def record_metrics(op: str, provider: str, model: str, status: str, latency_ms: int, *, project_id: str | None = None, tokens_in: int | None = None, tokens_out: int | None = None, usd: float | None = None):
        try:
            LLM_REQUESTS.labels(provider, model, op, status).inc()
            LLM_LATENCY.labels(provider, model, op).observe(latency_ms / 1000.0)
            if project_id and tokens_in is not None:
                LLM_TOKENS.labels(provider, model, project_id, "in").inc(tokens_in)
            if project_id and tokens_out is not None:
                LLM_TOKENS.labels(provider, model, project_id, "out").inc(tokens_out)
            if project_id and usd is not None:
                LLM_COST.labels(provider, model, project_id).inc(usd)
        except Exception:
            pass

    try:
        from prometheus_client import Gauge
        LLM_STREAMS_ACTIVE = Gauge("llm_streams_active", "Active streaming connections", ["provider", "model"], registry=_REG)

        class StreamCounter:
            def __init__(self, provider: str, model: str):
                self.provider = provider
                self.model = model
            def __enter__(self):
                try:
                    LLM_STREAMS_ACTIVE.labels(self.provider, self.model).inc()
                except Exception:
                    pass
                return self
            def __exit__(self, exc_type, exc, tb):
                try:
                    LLM_STREAMS_ACTIVE.labels(self.provider, self.model).dec()
                except Exception:
                    pass
        def streams_active(provider: str, model: str):
            return StreamCounter(provider, model)
    except Exception:
        def streams_active(provider: str, model: str):
            from contextlib import nullcontext
            return nullcontext()

    async def metrics_response():
        return PlainTextResponse(generate_latest(_REG), media_type="text/plain; version=0.0.4; charset=utf-8")
except Exception:
    def record_metrics(op: str, provider: str, model: str, status: str, latency_ms: int, *, project_id: str | None = None, tokens_in: int | None = None, tokens_out: int | None = None, usd: float | None = None):
        pass

    def streams_active(provider: str, model: str):
        from contextlib import nullcontext
        return nullcontext()

    async def metrics_response():
        return PlainTextResponse("", media_type="text/plain; version=0.0.4; charset=utf-8")
