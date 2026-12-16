import json
from typing import Any, Dict, Iterable, List


def sse_event(event: str, data: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def stream_tokens_mock(output_text: str, base_payload: Dict[str, Any]) -> Iterable[str]:
    # Emit meta, then stream words as tokens (delta), then done
    meta = {k: base_payload[k] for k in ("request_id", "model_used") if k in base_payload}
    if meta:
        yield sse_event("meta", meta)
    words = output_text.split()
    for w in words:
        yield sse_event("token", {"delta": w + " "})
    done_payload = {k: base_payload[k] for k in base_payload if k not in ("request_id", "model_used")}
    yield sse_event("done", done_payload)
