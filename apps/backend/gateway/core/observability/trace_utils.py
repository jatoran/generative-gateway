from typing import Optional


def get_tracer():
    try:
        from opentelemetry import trace
        return trace.get_tracer("generative-gateway")
    except Exception:
        class _Noop:
            def start_as_current_span(self, name):
                from contextlib import nullcontext
                return nullcontext()
        return _Noop()
