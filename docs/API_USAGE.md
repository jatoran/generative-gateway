# Generative Gateway API Usage Guide

Complete reference for calling the Generative Gateway API.

**Base URL:** `http://localhost:8190` (or your deployed gateway URL)

**Required Header:** `X-Project-Id: <project_id>`, any name you choose; a request without it gets a `401`

---

## Picking the Right Route

OpenRouter does not serve every model from one endpoint.
A model's **output modality** decides which gateway route answers for it, and calling the wrong route returns `400` naming the right one.

| If the model emits | Use | Notes |
|---|---|---|
| `text` | `POST /v1/chat` | The main route. Tools, streaming, sessions, reasoning. |
| `image` | `POST /v1/chat` or `POST /v1/images` | Chat returns images in `output.images`. Use `/v1/images` for `size` and `n`. |
| `decisions` | `POST /v1/decisions` | Typed choices, not text. For example `typesafe/jev-1.13`. |
| `embeddings` | `POST /v1/embeddings` | |
| `rerank` | `POST /v1/rerank` | |
| `speech` | `POST /v1/audio/speech` | Text to audio. |
| `transcription` | `POST /v1/audio/transcriptions` | Audio to text. |
| `video` | `POST /v1/videos` | Asynchronous: submit, poll, download. |

Every model in `GET /v1/models` carries its `output_modalities` and an `endpoint` field naming its route, so the lookup never has to be guessed:

```bash
curl "http://localhost:8190/v1/models?modality=decisions" -H "X-Project-Id: demo"
```

Design notes, cost accounting per family, and the full modality map: `docs/MODALITIES.md`.

---

## Chat Completion

### `POST /v1/chat`

The primary endpoint for LLM interactions with support for streaming, tools, images, and more.

#### Request Headers

| Header | Required | Description |
|--------|----------|-------------|
| `X-Project-Id` | Yes | Project identifier for usage tracking |
| `Content-Type` | Yes | `application/json` |
| `X-Api-Key` | No | API key (if project requires) |
| `X-Signature` | No | HMAC signature (if project requires) |
| `X-Provider-Api-Key` | No | Your own OpenRouter key, used for this request's upstream call instead of the server key. Never stored; only a masked label is logged. Accepted on every model-calling route. |
| `Idempotency-Key` | No | Prevent duplicate requests |
| `X-AB-Bucket` | No | Tag the request for A/B analytics |

#### Request Body

```json
{
  "model": "openrouter/google/gemini-2.5-flash",
  "messages": [
    {"role": "system", "content": "You are a helpful assistant."},
    {"role": "user", "content": "Hello!"}
  ],
  "system_prompt": "Optional system prompt (prepended to messages)",
  "temperature": 0.2,
  "max_output_tokens": null,
  "stream": false,
  "session_id": null,
  "web_search": false,
  "thinking": null,
  "tools": null,
  "tool_choice": null,
  "response_format": null,
  "modalities": null,
  "dry_run": false
}
```

#### Parameters

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `model` | string | `"auto"` | Model ID (e.g., `openrouter/google/gemini-2.5-flash`). `"auto"` resolves to OpenRouter's own router. |
| `messages` | array | required | Conversation messages |
| `system_prompt` | string | null | System prompt prepended to conversation |
| `temperature` | float | 0.2 | Sampling temperature (0.0-2.0) |
| `max_output_tokens` | int | model max | Maximum response tokens. Omit to use the model's own maximum; reasoning tokens are drawn from this same budget |
| `stream` | bool | false | Enable SSE streaming |
| `session_id` | string | null | Continue existing session |
| `web_search` | bool | false | Enable web search grounding |
| `thinking` | object | null | Extended thinking config |
| `tools` | array | null | Function definitions for tool calling |
| `tool_choice` | string/object | null | Tool selection strategy |
| `response_format` | object | null | Structured output schema |
| `modalities` | array | null | Output modalities `["text", "image"]` |
| `routing` | object | null | `{"allow": [...], "max_hops": 1, "hedge_after_ms": 0}` |
| `tags` | object | null | Arbitrary tags recorded with the usage row |
| `dry_run` | bool | false | Estimate cost without calling model |

#### Message Format

**Text Message:**
```json
{"role": "user", "content": "What is 2+2?"}
```

**With Image (base64):**
```json
{
  "role": "user",
  "content": [
    {"type": "text", "text": "What's in this image?"},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}
  ]
}
```

**With File:**
```json
{
  "role": "user", 
  "content": [
    {"type": "text", "text": "Summarize this document"},
    {"type": "file", "file": {"file_data": "data:application/pdf;base64,..."}}
  ]
}
```

#### Response (Non-Streaming)

```json
{
  "request_id": "abc-123",
  "provider": "openrouter",
  "model_used": "openrouter/google/gemini-2.5-flash",
  "output": {
    "role": "assistant",
    "content": "Hello! How can I help you today?",
    "reasoning": "...",
    "tool_calls": [],
    "images": [],
    "finish_reason": "stop"
  },
  "annotations": [],
  "tokens_in": 10,
  "tokens_out": 15,
  "usd_estimate": 0.00001,
  "latency_ms": 250,
  "routing": [{"provider": "openrouter", "model": "...", "status": "200", "latency_ms": 250}],
  "truncated": false,
  "truncation_reason": null,
  "session_id": "sess_abc123",
  "web_search_cost": 0.005
}
```

`usd_estimate` is OpenRouter's actual charged cost when the provider reports one, not a price-table guess.

#### Response (Streaming)

Server-Sent Events format:

```
event: meta
data: {"request_id":"abc-123","model_used":"...","session_id":"sess_abc123"}

event: token
data: {"delta":"Hello"}

event: token
data: {"delta":" there!"}

event: reasoning
data: {"delta":"Let me think..."}

event: tool_calls
data: {"delta":[{"function":{"name":"get_weather","arguments":"{...}"}}]}

event: images
data: {"images":[{"url":"data:image/png;base64,..."}]}

event: done
data: {"usage":{"tokens_in":10,"tokens_out":15},"latency_ms":250}
```

---

## Feature-Specific Usage

### Web Search

Enable real-time web grounding:

```bash
curl -X POST http://localhost:8190/v1/chat \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{
    "model": "openrouter/google/gemini-2.5-flash",
    "messages": [{"role": "user", "content": "What are today'\''s top AI news?"}],
    "web_search": true
  }'
```

Response includes `annotations` with citations:
```json
{
  "annotations": [
    {"type": "url_citation", "url": "https://...", "title": "..."}
  ]
}
```

### Extended Thinking

Enable reasoning mode for complex tasks:

```bash
curl -X POST http://localhost:8190/v1/chat \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{
    "model": "openrouter/google/gemini-2.5-flash",
    "messages": [{"role": "user", "content": "Solve this step by step: 15 * 17"}],
    "thinking": {"type": "enabled", "budget_tokens": 5000}
  }'
```

Response includes `output.reasoning` with the model's thought process.

Reasoning tokens come out of the same output budget as the answer, so an explicit `budget_tokens` larger than `max_output_tokens` is trimmed rather than forwarded.
`{"effort": "high"}` is accepted instead of a token count and resolves to a fraction of the model's own output window.

### Tool Calling

Define functions for the model to call:

```bash
curl -X POST http://localhost:8190/v1/chat \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{
    "model": "openrouter/google/gemini-2.5-flash",
    "messages": [{"role": "user", "content": "What'\''s the weather in Boston?"}],
    "tools": [{
      "type": "function",
      "function": {
        "name": "get_weather",
        "description": "Get current weather for a location",
        "parameters": {
          "type": "object",
          "properties": {
            "location": {"type": "string", "description": "City name"}
          },
          "required": ["location"]
        }
      }
    }]
  }'
```

Response includes `output.tool_calls`:
```json
{
  "output": {
    "tool_calls": [{
      "id": "call_123",
      "type": "function",
      "function": {
        "name": "get_weather",
        "arguments": "{\"location\": \"Boston\"}"
      }
    }]
  }
}
```

### Image Generation

Two ways, depending on the model.

**Multimodal chat models** (they emit text and images) take `modalities`:

```bash
curl -X POST http://localhost:8190/v1/chat \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{
    "model": "openrouter/google/gemini-2.5-flash-image",
    "messages": [{"role": "user", "content": "Generate an image of a sunset over mountains"}],
    "modalities": ["text", "image"]
  }'
```

**Dedicated image models** (`black-forest-labs/flux.2-*`, `openai/gpt-image-*`, `recraft/*`, `bytedance-seed/seedream-*`) also work through `/v1/chat` and return the image the same way:

```bash
curl -X POST http://localhost:8190/v1/chat \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{
    "model": "black-forest-labs/flux.2-klein-4b",
    "messages": [{"role": "user", "content": "A single red circle on a white background"}]
  }'
```

Either way the response includes `output.images`:
```json
{
  "output": {
    "images": [{"url": "data:image/png;base64,..."}]
  }
}
```

For `size`, `n`, or provider-specific image options, use `POST /v1/images` instead.

### Structured Outputs (JSON Mode)

Constrain output to a JSON schema:

```bash
curl -X POST http://localhost:8190/v1/chat \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{
    "model": "openrouter/google/gemini-2.5-flash",
    "messages": [{"role": "user", "content": "Generate a person with name, age, city"}],
    "response_format": {
      "type": "json_schema",
      "json_schema": {
        "name": "person",
        "schema": {
          "type": "object",
          "properties": {
            "name": {"type": "string"},
            "age": {"type": "integer"},
            "city": {"type": "string"}
          },
          "required": ["name", "age", "city"]
        }
      }
    }
  }'
```

### Session Persistence

Maintain conversation history across requests:

**Start new session (auto-created):**
```bash
curl -X POST http://localhost:8190/v1/chat \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{
    "model": "openrouter/google/gemini-2.5-flash",
    "messages": [{"role": "user", "content": "My name is Alice"}]
  }'
# Response includes: "session_id": "sess_abc123"
```

**Continue session:**
```bash
curl -X POST http://localhost:8190/v1/chat \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{
    "model": "openrouter/google/gemini-2.5-flash",
    "messages": [{"role": "user", "content": "What is my name?"}],
    "session_id": "sess_abc123"
  }'
# Model remembers: "Your name is Alice"
```

---

## Structured Decisions

### `POST /v1/decisions`

Decision models return a typed choice rather than prose: a probability, a selected option, or a position on a scale.
They are served by a different upstream endpoint and are rejected by `/v1/chat`.

```bash
curl -X POST http://localhost:8190/v1/decisions \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{
    "model": "typesafe/jev-1.13",
    "state": "User asked whether 17 is prime. Assistant replied: yes, 17 is prime.",
    "questions": {
      "correct": {"type": "noul", "instructions": "Is the reply factually correct?"},
      "verdict": {
        "type": "choice",
        "instructions": "Classify the reply.",
        "criteria": {"correct": "The reply is right", "wrong": "The reply is wrong"}
      },
      "quality": {
        "type": "score",
        "instructions": "Rate the reply.",
        "criteria": ["poor", "ok", "great"]
      }
    }
  }'
```

#### Parameters

| Parameter | Type | Description |
|---|---|---|
| `model` | string | Decision model, e.g. `typesafe/jev-1.13` or the floating alias `~typesafe/jev-latest` |
| `state` | string / object / array | The context being judged |
| `questions` | object | Answer key -> question. The same keys come back in `answers`. |

#### Question Types

| `type` | Requires | Answer shape |
|---|---|---|
| `noul` | `instructions` | `{"type": "noul", "noul": 0.99}` - the probability the statement is true |
| `choice` | `instructions`, `criteria` as a `{key: description}` object | `{"choice": "correct", "probabilities": {...}, "confidence": 1}` |
| `score` | `instructions`, `criteria` as an ordered list of labels | `{"score": 1.55, "legend": {...}, "probabilities": {...}, "confidence": 0.32}` |

#### Response

```json
{
  "request_id": "86ff13dd-...",
  "provider": "openrouter",
  "model_used": "openrouter/typesafe/jev-1.13",
  "answers": {
    "correct": {"type": "noul", "noul": 0.99},
    "verdict": {"type": "choice", "choice": "correct", "probabilities": {"correct": 1, "wrong": 0}, "confidence": 1},
    "quality": {"type": "score", "score": 1.55, "legend": {"0": "poor", "1": "ok", "2": "great"},
                "probabilities": {"0": 0.01, "1": 0.43, "2": 0.56}, "confidence": 0.32}
  },
  "tokens_in": 383,
  "tokens_out": 62,
  "usd_estimate": 1.6086e-05,
  "latency_ms": 313,
  "upstream_provider": "TypeSafe"
}
```

These models are fast and cheap enough to sit in a hot path: the call above is a third of a second and about $0.000016.
Typical uses are routing decisions, guardrail checks, and LLM-as-judge scoring where a free-text answer would have to be parsed anyway.

Note that the upstream decisions API is an alpha contract and may change.

---

## Embeddings

### `POST /v1/embeddings`

```bash
curl -X POST http://localhost:8190/v1/embeddings \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{
    "model": "voyageai/voyage-4-lite",
    "input": ["The quick brown fox", "Hello world"]
  }'
```

`model` is required and must name an embedding model.
There is no `auto` embedding router upstream, so `"auto"` returns `400`.
Find one with `GET /v1/models?modality=embeddings` - `liquid/lfm-2.5-embedding-350m:free` costs nothing if you just want to test the wiring.

```json
{
  "vectors": [[-0.0067, -0.0079, ...], [-0.019, 0.043, ...]],
  "model_used": "openrouter/voyageai/voyage-4-lite",
  "usd_estimate": 0.0000012
}
```

---

## Rerank

### `POST /v1/rerank`

Scores documents against a query and returns them ordered most relevant first.

```bash
curl -X POST http://localhost:8190/v1/rerank \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{
    "model": "cohere/rerank-4-fast",
    "query": "What is the capital of France?",
    "documents": [
      "Paris is the capital of France.",
      "Bananas are yellow.",
      "Berlin is in Germany."
    ],
    "top_n": 2
  }'
```

```json
{
  "request_id": "...",
  "model_used": "openrouter/cohere/rerank-4-fast",
  "results": [
    {"index": 0, "relevance_score": 0.9017, "document": {"text": "Paris is the capital of France."}},
    {"index": 2, "relevance_score": 0.0021, "document": {"text": "Berlin is in Germany."}}
  ],
  "tokens_in": 56,
  "usd_estimate": 0.0
}
```

`index` refers to the position in the request's `documents` array, so the original list can be reordered without re-sending it.
Relevance scores are comparable only within a single response.

---

## Audio

### `POST /v1/audio/speech`

Text to speech.
Returns base64 audio alongside the gateway's cost and correlation fields.

```bash
curl -X POST http://localhost:8190/v1/audio/speech \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{
    "model": "deepgram/flux-tts",
    "input": "The gateway now speaks.",
    "voice": "flux-elise-en",
    "response_format": "mp3"
  }'
```

```json
{
  "request_id": "...",
  "model_used": "openrouter/deepgram/flux-tts",
  "audio_base64": "SUQzBAAAA...",
  "content_type": "audio/mpeg",
  "bytes": 12384,
  "usd_estimate": 0.0,
  "cost_source": "estimated"
}
```

| Parameter | Type | Description |
|---|---|---|
| `input` | string | Text to synthesize |
| `voice` | string | Provider-specific, usually required. A provider that does not recognize the value lists the voices it accepts in the error. |
| `response_format` | string | `mp3` or `pcm`. Defaults to `mp3` here. |
| `speed` | float | Playback speed multiplier |

`cost_source` is `"estimated"` because this upstream endpoint returns audio bytes and no usage block at all.
The figure is derived from the catalog price and the input length rather than reported by the provider.

### `POST /v1/audio/transcriptions`

Speech to text.
These models bill by audio second, not by token, and the billed duration comes back in the response.

```bash
curl -X POST http://localhost:8190/v1/audio/transcriptions \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{
    "model": "openai/gpt-transcribe",
    "audio_base64": "<base64 audio, no data: prefix needed>",
    "format": "mp3",
    "language": "en"
  }'
```

```json
{
  "request_id": "...",
  "model_used": "openrouter/openai/gpt-transcribe",
  "text": "The gateway now speaks.",
  "audio_seconds": 2.064,
  "usd_estimate": 6.87e-06
}
```

A `data:audio/mp3;base64,...` prefix is stripped automatically if you send one.

---

## Images

### `POST /v1/images`

Dedicated image generation, for the parameters a chat request has no place for.
Image models also work through `POST /v1/chat` - see **Image Generation**.

```bash
curl -X POST http://localhost:8190/v1/images \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{
    "model": "black-forest-labs/flux.2-klein-4b",
    "prompt": "A single red circle on a white background",
    "size": "1024x1024",
    "n": 1
  }'
```

```json
{
  "request_id": "...",
  "model_used": "openrouter/black-forest-labs/flux.2-klein-4b",
  "images": [{"b64_json": "/9j/4AAQSkZJRg...", "media_type": "image/jpeg"}],
  "usd_estimate": 0.014
}
```

`extra` passes provider-specific options through unmodified.

---

## Video

Video generation is asynchronous.
Submitting returns a job immediately; the result is available only once polling reports `completed`.
The gateway does not poll on your behalf, because a generation runs for minutes.

### 1. Submit — `POST /v1/videos`

```bash
curl -X POST http://localhost:8190/v1/videos \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{
    "model": "bytedance/seedance-2.0-mini",
    "prompt": "A red kite flying over a green field, static camera",
    "duration": 4,
    "resolution": "720p",
    "aspect_ratio": "16:9"
  }'
```

```json
{
  "job_id": "gen-vid-1789861923-Zbi0AVKyCSYWtewSz2se",
  "status": "pending",
  "poll_url": "/v1/videos/gen-vid-1789861923-Zbi0AVKyCSYWtewSz2se",
  "content_urls": null,
  "usd_estimate": null
}
```

Optional parameters: `duration`, `resolution`, `aspect_ratio`, `size`, `seed`, `generate_audio`, `frame_images` (image-to-video), `input_references`, and `extra`.
An invalid value is rejected by the provider with the list of values it accepts.

### 2. Poll — `GET /v1/videos/{job_id}`

```bash
curl http://localhost:8190/v1/videos/gen-vid-... -H "X-Project-Id: demo"
```

Statuses are `pending`, `in_progress`, `completed`, `failed`, `cancelled`, and `expired`.
Poll about every 15-30 seconds; a short clip typically takes one to two minutes.

```json
{
  "job_id": "gen-vid-...",
  "status": "completed",
  "model_used": "openrouter/bytedance/seedance-2.0-mini",
  "content_urls": ["/v1/videos/gen-vid-.../content?index=0"],
  "usd_estimate": 0.30555
}
```

The job's cost is written to the project ledger exactly once, on the first poll that observes completion.
Polling a finished job again is free.

### 3. Download — `GET /v1/videos/{job_id}/content?index=0`

```bash
curl -o clip.mp4 "http://localhost:8190/v1/videos/gen-vid-.../content?index=0" \
  -H "X-Project-Id: demo"
```

Streams `video/mp4`.
The download is proxied rather than redirected because OpenRouter's content URLs are not presigned and require the upstream key.

---

## Session Management

### List Sessions

```bash
curl "http://localhost:8190/v1/sessions?limit=50&offset=0" \
  -H "X-Project-Id: demo"
```

Response:
```json
{
  "sessions": [
    {
      "session_id": "sess_abc123",
      "project_id": "demo",
      "model_id": "openrouter/google/gemini-2.5-flash",
      "system_prompt": null,
      "message_count": 4,
      "created_at": "2026-09-19T10:00:00Z",
      "updated_at": "2026-09-19T10:05:00Z"
    }
  ],
  "count": 1
}
```

### Get Session Detail

```bash
curl http://localhost:8190/v1/sessions/sess_abc123 \
  -H "X-Project-Id: demo"
```

Response:
```json
{
  "session_id": "sess_abc123",
  "model_id": "openrouter/google/gemini-2.5-flash",
  "system_prompt": "You are helpful",
  "messages": [
    {"id": 1, "role": "user", "content": "Hello", "images": null},
    {"id": 2, "role": "assistant", "content": "Hi!", "images": null, "reasoning": null}
  ]
}
```

### Delete Session

```bash
curl -X DELETE http://localhost:8190/v1/sessions/sess_abc123 \
  -H "X-Project-Id: demo"
```

---

## Models

### List Models

```bash
curl http://localhost:8190/v1/models -H "X-Project-Id: demo"
```

| Query parameter | Description |
|---|---|
| `modality` | Comma-separated output modalities: `text`, `image`, `decisions`, `embeddings`, `rerank`, `speech`, `transcription`, `video` |
| `vendor` | Filter by vendor slug, e.g. `google` |
| `contains` | Substring match on id or display name |
| `order` | `cost_asc` or `cost_desc` |
| `limit` / `offset` | Pagination. `limit` defaults to 2000, which returns the whole catalog. |

Response:
```json
{
  "models": [
    {
      "id": "openrouter/google/gemini-2.5-flash",
      "model_id": "openrouter/google/gemini-2.5-flash",
      "display_name": "Google: Gemini 2.5 Flash",
      "provider": "openrouter",
      "vendor": "google",
      "output_modalities": ["text"],
      "input_modalities": ["file", "image", "text", "audio", "video"],
      "endpoint": "/v1/chat",
      "capabilities": {
        "supports_stream": true,
        "supports_json_mode": true,
        "supports_tools": true,
        "modalities": ["file", "image", "text", "audio", "video"],
        "max_context": 1048576,
        "max_output_tokens": 65535
      },
      "pricing": {
        "input_per_token": 3e-07,
        "output_per_token": 2.5e-06,
        "input_per_1k_tokens": 0.0003,
        "output_per_1k_tokens": 0.0025,
        "currency": "USD"
      },
      "supported_parameters": ["include_reasoning", "max_tokens", "reasoning", "response_format", "seed", "stop", "tools"],
      "pricing_current": {"prompt": "0.0000003", "completion": "0.0000025"}
    }
  ]
}
```

`endpoint` is the gateway route that serves the model.
`pricing_current` is OpenRouter's raw per-token price map, which carries the non-token prices too (`image_output`, `web_search`, `input_cache_read`).

The catalog covers every output modality OpenRouter serves - 604 models as of 2026-09-19, of which 447 are text.

### Get Model Capabilities

```bash
curl http://localhost:8190/v1/models/openrouter/google/gemini-2.5-flash/capabilities \
  -H "X-Project-Id: demo"
```

### Resolve a Name

```bash
curl -X POST http://localhost:8190/v1/models/resolve \
  -H "Content-Type: application/json" \
  -d '{"query": "gemini flash"}'
```

---

## Usage Tracking

### Recent Usage

```bash
curl "http://localhost:8190/v1/usage/recent?limit=50" \
  -H "X-Project-Id: demo"
```

```json
{
  "events": [
    {
      "id": 12345,
      "ts": "2026-09-19T23:49:07Z",
      "request_id": "...",
      "project_id": "demo",
      "provider": "openrouter",
      "model_id": "openrouter/black-forest-labs/flux.2-klein-4b",
      "op": "image",
      "status": 200,
      "tokens_in": 11,
      "tokens_out": 4096,
      "usd_estimate": 0.014,
      "latency_ms": 3053,
      "api_key_label": "default"
    }
  ],
  "next": null
}
```

Every route writes to this one ledger, so families are directly comparable.
`op` is one of `chat`, `complete`, `embeddings`, `decisions`, `rerank`, `speech`, `transcription`, `image`, `video_submit`, or `video`.
Failed calls are recorded too, with their upstream status, so an incident is visible here rather than only in the logs.

Rows also carry the non-token billing units behind their cost: `reasoning_tokens`, `image_tokens`, `video_tokens`, `images`, `audio_sec`, plus the cache breakdown and OpenRouter's `upstream_generation_id` for reconciliation against its activity export.

### Usage Summary

```bash
curl "http://localhost:8190/v1/usage/summary?group_by=model,day&from=2026-09-01&to=2026-09-30" \
  -H "X-Project-Id: demo"
```

`group_by` accepts a comma-separated list of `provider`, `model`, `project`, `api_key`, `day`, `hour`, `op`, and `status`.
`from` / `to` are ISO dates; `from_` is accepted as a synonym of `from`.

---

### External OpenRouter Usage

```bash
curl "http://localhost:8190/v1/usage/external?from=2026-10-01&to=2026-10-31"
```

Returns estimated account spending not accounted for by gateway requests.
The response includes `usd`, UTC `hours`, per-account baseline/freshness, collection gaps, counter adjustments, and unresolved gateway charges.
The main dashboard includes this estimate in Total Cost and the cost chart, with an External usage filter.
Request counts, tokens, and real project summaries remain based on gateway requests.

Collection runs in the background in live mode, starting from the first valid account snapshot.
Adding credits does not change external usage; delayed charges revise earlier estimates or carry a signed discrepancy forward.
No external history is inferred before tracking begins.
Spending across long collection gaps is disclosed separately because its hourly timing is unknown.
See [External OpenRouter Usage](design/features/external-usage.md) for the complete contract.

## Other Endpoints

### Health Check

```bash
curl http://localhost:8190/healthz
# {"status":"ok","uptime":"local"}
```

### Prometheus Metrics

```bash
curl http://localhost:8190/metrics
```

### Test Streaming

```bash
curl http://localhost:8190/v1/chat/test-stream
```

### Refresh the Model Catalog

```bash
curl -X POST "http://localhost:8190/v1/admin/pricing/refresh?provider=openrouter"
```

Returns the sync result including a per-modality breakdown:
```json
{"status": "ok", "changed": 604, "retired": 0,
 "by_output_modality": {"text": 447, "image": 54, "embeddings": 37, "video": 29,
                        "transcription": 21, "speech": 18, "rerank": 7, "decisions": 2, "audio": 4}}
```

A breakdown with only `text` in it means the modality filter was rejected upstream and the sync fell back to the narrow listing.

---

## Error Responses

All errors return a consistent envelope:

```json
{
  "request_id": "abc-123",
  "routing": [],
  "error": {
    "code": "bad_request",
    "message": "Model openrouter/typesafe/jev-1.13 emits decisions, which /v1/chat cannot serve. Use /v1/decisions instead.",
    "type": "bad_request",
    "provider_status": null,
    "retryable": false,
    "retry_after_sec": 0,
    "upstream": null,
    "hint": null
  }
}
```

| Code | HTTP Status | Description |
|------|-------------|-------------|
| `bad_request` | 400 | Invalid request parameters, or a model on the wrong route |
| `unauthorized` | 401 | Missing or invalid credentials |
| `forbidden` | 403 | Access denied |
| `not_found` | 404 | Resource not found |
| `rate_limited` | 429 | Rate limit or daily budget exceeded |
| `provider_error` | 502 | Upstream provider fault or transport failure |
| `internal` | 500 | Internal server error |

### Retry Semantics

`error.retryable` is authoritative; trust it rather than the status code alone.

- **`retryable: false`** means the request itself was rejected.
  An upstream `4xx` is passed through with its own status and `type: "upstream_rejected"`, with the provider's message in `error.message` and the full body in `error.upstream.body`.
  Re-sending the same request will fail the same way and still cost a round trip.
- **`retryable: true`** means the provider or the transport failed, not the request.
  These surface as `502`, and the gateway has already retried internally with backoff before returning.

`error.circuit_open` is `true` when the gateway's per-model circuit breaker is open.
In that case no upstream call was attempted at all.

---

## Python Example

```python
import httpx

GATEWAY = "http://localhost:8190"
HEADERS = {"X-Project-Id": "demo", "Content-Type": "application/json"}

# Basic chat
response = httpx.post(f"{GATEWAY}/v1/chat", headers=HEADERS, json={
    "model": "openrouter/google/gemini-2.5-flash",
    "messages": [{"role": "user", "content": "Hello!"}]
})
print(response.json()["output"]["content"])

# Streaming
with httpx.stream("POST", f"{GATEWAY}/v1/chat", headers=HEADERS, json={
    "model": "openrouter/google/gemini-2.5-flash",
    "messages": [{"role": "user", "content": "Tell me a story"}],
    "stream": True
}) as resp:
    for line in resp.iter_lines():
        if line.startswith("data:"):
            print(line[5:])

# A structured decision instead of a parsed text answer
verdict = httpx.post(f"{GATEWAY}/v1/decisions", headers=HEADERS, json={
    "model": "typesafe/jev-1.13",
    "state": draft_reply,
    "questions": {
        "safe": {"type": "noul", "instructions": "Is this reply free of PII?"}
    },
}, timeout=60).json()
if verdict["answers"]["safe"]["noul"] < 0.9:
    ...

# Pick a model by modality
models = httpx.get(f"{GATEWAY}/v1/models", headers=HEADERS,
                   params={"modality": "rerank", "order": "cost_asc"}).json()["models"]
print(models[0]["id"], models[0]["endpoint"])

# Video: submit, poll, download
job = httpx.post(f"{GATEWAY}/v1/videos", headers=HEADERS, json={
    "model": "bytedance/seedance-2.0-mini",
    "prompt": "A red kite over a green field",
    "duration": 4,
}, timeout=120).json()

import time
while True:
    time.sleep(20)
    state = httpx.get(f"{GATEWAY}/v1/videos/{job['job_id']}", headers=HEADERS).json()
    if state["status"] in {"completed", "failed", "cancelled", "expired"}:
        break
if state["status"] == "completed":
    clip = httpx.get(f"{GATEWAY}{state['content_urls'][0]}", headers=HEADERS, timeout=300)
    open("clip.mp4", "wb").write(clip.content)
```

---

## JavaScript/TypeScript Example

```typescript
const GATEWAY = "http://localhost:8190";
const HEADERS = { "X-Project-Id": "demo", "Content-Type": "application/json" };

// Basic chat
const response = await fetch(`${GATEWAY}/v1/chat`, {
  method: "POST",
  headers: HEADERS,
  body: JSON.stringify({
    model: "openrouter/google/gemini-2.5-flash",
    messages: [{ role: "user", content: "Hello!" }]
  })
});
const data = await response.json();
console.log(data.output.content);

// Streaming with EventSource pattern
const streamResponse = await fetch(`${GATEWAY}/v1/chat`, {
  method: "POST",
  headers: HEADERS,
  body: JSON.stringify({
    model: "openrouter/google/gemini-2.5-flash",
    messages: [{ role: "user", content: "Tell me a story" }],
    stream: true
  })
});

const reader = streamResponse.body.getReader();
const decoder = new TextDecoder();
while (true) {
  const { done, value } = await reader.read();
  if (done) break;
  console.log(decoder.decode(value));
}

// Rerank retrieved chunks before they go into a prompt
const ranked = await fetch(`${GATEWAY}/v1/rerank`, {
  method: "POST",
  headers: HEADERS,
  body: JSON.stringify({
    model: "cohere/rerank-4-fast",
    query: userQuestion,
    documents: chunks,
    top_n: 5
  })
}).then((r) => r.json());
const best = ranked.results.map((r) => chunks[r.index]);
```

---

## cURL Quick Reference

```bash
# Basic chat
curl -X POST http://localhost:8190/v1/chat \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{"model":"openrouter/google/gemini-2.5-flash","messages":[{"role":"user","content":"Hi"}]}'

# With streaming
curl -X POST http://localhost:8190/v1/chat \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{"model":"openrouter/google/gemini-2.5-flash","messages":[{"role":"user","content":"Hi"}],"stream":true}'

# Structured decision
curl -X POST http://localhost:8190/v1/decisions \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{"model":"typesafe/jev-1.13","state":"The sky is green.","questions":{"true":{"type":"noul","instructions":"Is this true?"}}}'

# Rerank
curl -X POST http://localhost:8190/v1/rerank \
  -H "Content-Type: application/json" \
  -H "X-Project-Id: demo" \
  -d '{"model":"cohere/rerank-4-fast","query":"capital of France","documents":["Paris...","Berlin..."]}'

# List models by modality
curl "http://localhost:8190/v1/models?modality=decisions" -H "X-Project-Id: demo"

# Health check
curl http://localhost:8190/healthz
```
