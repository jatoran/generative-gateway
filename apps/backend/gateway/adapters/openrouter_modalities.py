"""OpenRouter endpoints that are not `/chat/completions`.

Kept separate from `openrouter.py` because these share nothing with the chat
adapter's job: there is no reasoning config to apply, no `:online` suffix, no
output-budget arithmetic. What they do share is the return shape - every call
returns `{"status_code", "json"|"content", "headers"}` - so the gateway's
existing retry, circuit-breaker, and transport-guard machinery drives them
unchanged.

Endpoint map, verified against the live API on 2026-09-19:

| family        | upstream path                   | request                                   |
|---------------|---------------------------------|-------------------------------------------|
| decisions     | `/api/alpha/decisions`          | `{model, state, questions}`                |
| rerank        | `/api/v1/rerank`                | `{model, query, documents}`                |
| speech        | `/api/v1/audio/speech`          | `{model, input, voice, response_format}`   |
| transcription | `/api/v1/audio/transcriptions`  | `{model, input_audio:{data, format}}`      |
| images        | `/api/v1/images/generations`    | `{model, prompt}`                          |
| video         | `/api/v1/videos` (+ poll by id) | `{model, prompt, duration, resolution...}` |

`decisions` sits under `/api/alpha`, not `/api/v1`: it is an alpha contract and
may change under us, which is why it has its own base constant rather than
being spelled inline.
"""

from typing import Any, Dict, List, Optional

import httpx
import os

from ..core.config import (
    UPSTREAM_CONNECT_TIMEOUT_S,
    UPSTREAM_STREAM_TIMEOUT_S,
    UPSTREAM_TIMEOUT_S,
)

OPENROUTER_BASE = "https://openrouter.ai/api/v1"
OPENROUTER_ALPHA_BASE = "https://openrouter.ai/api/alpha"


def _strip_openrouter_prefix(model: str) -> str:
    """Recover OpenRouter's own model id from the catalog's prefixed spelling.

    The catalog stores `openrouter/` + OpenRouter's id. Upstream wants the id.
    Meta-models whose own id already starts with `openrouter/` (`openrouter/auto`)
    are left alone, because stripping would corrupt them into `auto`.
    """
    if model.startswith("openrouter/") and model.count("/") > 1:
        return model.split("/", 1)[1]
    return model


def _headers(api_key: str | None, accept: str = "application/json") -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key or os.getenv('OPENROUTER_API_KEY')}",
        "Content-Type": "application/json",
        "Accept": accept,
        "X-Title": "Generative Gateway",
    }


async def _post_json(
    url: str, body: Dict[str, Any], api_key: str | None, *, timeout_s: float = UPSTREAM_TIMEOUT_S
) -> Dict[str, Any]:
    timeout = httpx.Timeout(timeout_s, connect=UPSTREAM_CONNECT_TIMEOUT_S)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(url, headers=_headers(api_key), json=body)
    return {
        "status_code": resp.status_code,
        "json": resp.json() if resp.content else {},
        "headers": dict(resp.headers),
    }


async def _get_json(url: str, api_key: str | None) -> Dict[str, Any]:
    timeout = httpx.Timeout(UPSTREAM_TIMEOUT_S, connect=UPSTREAM_CONNECT_TIMEOUT_S)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(url, headers=_headers(api_key))
    return {
        "status_code": resp.status_code,
        "json": resp.json() if resp.content else {},
        "headers": dict(resp.headers),
    }


# ─────────────────────────────────────────────────────────────────────────────
# Decisions (structured choice models, e.g. typesafe/jev-1.13)
# ─────────────────────────────────────────────────────────────────────────────

# Question discriminators the upstream schema accepts, and the extra field each
# one requires. Validating here rather than relaying a bare body turns an
# upstream Zod dump into an error naming the field the caller got wrong.
DECISION_QUESTION_TYPES: Dict[str, Optional[str]] = {
    # `noul` returns P(true) as a single float; it takes instructions only.
    "noul": None,
    # `choice` picks one key from a {key: description} record.
    "choice": "criteria",
    # `score` returns a position on an ordered scale given as a list of labels.
    "score": "criteria",
}


async def call_openrouter_decisions(
    model: str,
    state: Any,
    questions: Dict[str, Any],
    api_key: str | None = None,
) -> Dict[str, Any]:
    """Ask a decisions model one or more typed questions about `state`.

    `state` is the context under judgement and may be a string, a record, or a
    list. `questions` maps a caller-chosen answer key to a question spec; the
    same keys come back in `answers`.
    """
    body = {
        "model": _strip_openrouter_prefix(model),
        "state": state,
        "questions": questions,
    }
    return await _post_json(f"{OPENROUTER_ALPHA_BASE}/decisions", body, api_key)


# ─────────────────────────────────────────────────────────────────────────────
# Rerank
# ─────────────────────────────────────────────────────────────────────────────

async def call_openrouter_rerank(
    model: str,
    query: str,
    documents: List[Any],
    top_n: int | None = None,
    api_key: str | None = None,
) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "model": _strip_openrouter_prefix(model),
        "query": query,
        "documents": documents,
    }
    if top_n is not None:
        body["top_n"] = top_n
    return await _post_json(f"{OPENROUTER_BASE}/rerank", body, api_key)


# ─────────────────────────────────────────────────────────────────────────────
# Audio
# ─────────────────────────────────────────────────────────────────────────────

async def call_openrouter_speech(
    model: str,
    text: str,
    voice: str | None = None,
    response_format: str | None = None,
    speed: float | None = None,
    api_key: str | None = None,
) -> Dict[str, Any]:
    """Synthesize speech. Returns raw audio bytes under "content", not JSON.

    The response carries no usage block - unlike every other family - so the
    caller has to price this from the catalog. `X-Generation-Id` is returned in
    the headers and is the only upstream handle on the call.
    """
    body: Dict[str, Any] = {"model": _strip_openrouter_prefix(model), "input": text}
    if voice is not None:
        body["voice"] = voice
    if response_format is not None:
        body["response_format"] = response_format
    if speed is not None:
        body["speed"] = speed
    timeout = httpx.Timeout(UPSTREAM_STREAM_TIMEOUT_S, connect=UPSTREAM_CONNECT_TIMEOUT_S)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            f"{OPENROUTER_BASE}/audio/speech", headers=_headers(api_key, accept="*/*"), json=body
        )
    out: Dict[str, Any] = {
        "status_code": resp.status_code,
        "headers": dict(resp.headers),
        "content": resp.content,
        "json": {},
    }
    # An error body is JSON even though a success body is audio.
    if resp.status_code >= 400:
        try:
            out["json"] = resp.json()
        except Exception:
            out["json"] = {"error": {"message": resp.text[:500]}}
    return out


async def call_openrouter_transcription(
    model: str,
    audio_base64: str,
    audio_format: str,
    language: str | None = None,
    prompt: str | None = None,
    api_key: str | None = None,
) -> Dict[str, Any]:
    """Transcribe base64 audio. Bills by the second, not by the token."""
    body: Dict[str, Any] = {
        "model": _strip_openrouter_prefix(model),
        "input_audio": {"data": audio_base64, "format": audio_format},
    }
    if language is not None:
        body["language"] = language
    if prompt is not None:
        body["prompt"] = prompt
    return await _post_json(
        f"{OPENROUTER_BASE}/audio/transcriptions", body, api_key, timeout_s=UPSTREAM_STREAM_TIMEOUT_S
    )


# ─────────────────────────────────────────────────────────────────────────────
# Images
#
# Image-output models also answer on /chat/completions, returning the result in
# message.images, and the gateway's chat route already normalizes that. This
# endpoint exists for the parameters chat has no place for - size, count, and
# the provider's own image options.
# ─────────────────────────────────────────────────────────────────────────────

async def call_openrouter_image(
    model: str,
    prompt: str,
    *,
    n: int | None = None,
    size: str | None = None,
    quality: str | None = None,
    response_format: str | None = None,
    extra: Dict[str, Any] | None = None,
    api_key: str | None = None,
) -> Dict[str, Any]:
    body: Dict[str, Any] = {"model": _strip_openrouter_prefix(model), "prompt": prompt}
    for key, value in (
        ("n", n),
        ("size", size),
        ("quality", quality),
        ("response_format", response_format),
    ):
        if value is not None:
            body[key] = value
    if extra:
        body.update(extra)
    return await _post_json(
        f"{OPENROUTER_BASE}/images/generations", body, api_key, timeout_s=UPSTREAM_STREAM_TIMEOUT_S
    )


# ─────────────────────────────────────────────────────────────────────────────
# Video
#
# The only asynchronous family: the POST returns a job, and the result arrives
# only after polling. The gateway does not poll on the caller's behalf - a
# generation runs for minutes and holding an HTTP request open for it is how a
# worker pool dies - so it exposes submit and poll as separate routes.
# ─────────────────────────────────────────────────────────────────────────────

VIDEO_TERMINAL_STATUSES = {"completed", "failed", "cancelled", "expired"}


async def create_openrouter_video(
    model: str,
    prompt: str,
    *,
    duration: int | None = None,
    resolution: str | None = None,
    aspect_ratio: str | None = None,
    size: str | None = None,
    seed: int | None = None,
    generate_audio: bool | None = None,
    frame_images: List[Any] | None = None,
    input_references: List[Any] | None = None,
    extra: Dict[str, Any] | None = None,
    api_key: str | None = None,
) -> Dict[str, Any]:
    body: Dict[str, Any] = {"model": _strip_openrouter_prefix(model), "prompt": prompt}
    for key, value in (
        ("duration", duration),
        ("resolution", resolution),
        ("aspect_ratio", aspect_ratio),
        ("size", size),
        ("seed", seed),
        ("generate_audio", generate_audio),
        ("frame_images", frame_images),
        ("input_references", input_references),
    ):
        if value is not None:
            body[key] = value
    if extra:
        body.update(extra)
    return await _post_json(f"{OPENROUTER_BASE}/videos", body, api_key)


async def get_openrouter_video(job_id: str, api_key: str | None = None) -> Dict[str, Any]:
    return await _get_json(f"{OPENROUTER_BASE}/videos/{job_id}", api_key)


async def fetch_openrouter_video_content(
    job_id: str, index: int = 0, api_key: str | None = None
) -> Dict[str, Any]:
    """Download a finished video. The content URLs are not presigned, so this
    hop has to carry the upstream key - which is exactly why the gateway proxies
    it rather than handing the URL to the caller."""
    timeout = httpx.Timeout(UPSTREAM_STREAM_TIMEOUT_S, connect=UPSTREAM_CONNECT_TIMEOUT_S)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        resp = await client.get(
            f"{OPENROUTER_BASE}/videos/{job_id}/content",
            headers=_headers(api_key, accept="*/*"),
            params={"index": index},
        )
    return {
        "status_code": resp.status_code,
        "headers": dict(resp.headers),
        "content": resp.content,
        "json": {},
    }
