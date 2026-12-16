**Generative Gateway — API Documentation**

This document provides a comprehensive reference for integrating with, administering, and calling the Generative Gateway.

---

## Accessing the API

-   **OpenAPI JSON:** `http://127.0.0.1:8190/openapi.json`
-   **Swagger UI:** `http://127.0.0.1:8190/docs`
    *These URLs assume the gateway is running locally on port 8190. Adjust if your deployment differs.*

## Headers & Authentication

### Request Headers
-   **Required:** `X-Project-Id: <string>` (Your project identifier).
-   **Optional (if configured):** `X-Api-Key: <secret>`, `X-Signature: <hmac>` (Only enforced if project credentials are set by an administrator).
-   **Optional:** `X-Provider-Api-Key: <string>` (Your own OpenRouter API key. If provided, the gateway uses this key for the upstream request instead of the default server key, which allows per-project or per-request billing separation. The key is never stored — only a masked label like `sk-or...016f` is logged for usage tracking. Accepted on every model-calling route.)
-   **Optional:** `Idempotency-Key: <uuid>` (For safely retrying non-idempotent operations).
-   **Optional:** `X-AB-Bucket: <string>` (Tag requests for A/B testing analytics).

### Response Headers
-   `X-RateLimit-Reset`: Seconds until the current rate-limit window resets.
-   `X-Remaining-Credits`: Remaining *requests* in the current window (note: this is a request count, not a monetary value).
-   `X-Budget-Reset-At`: Unix timestamp indicating when the daily budget resets for the associated project.
-   `ETag` / `Last-Modified`: HTTP caching headers present on model and cost-related endpoints.

---

## Part 1: LLM & Client Endpoints

### 1. Chat Completion (`POST /v1/chat`)

Supports standard chat interactions, JSON mode output, flexible routing controls, web search grounding, and Server-Sent Events (SSE) for streaming responses.

**Request Body Example:**
```json
{
  "provider": "openrouter",
  "model": "openai/gpt-4o",
  "messages": [
    {"role": "user", "content": "What's happening in AI news today?"}
  ],
  "temperature": 0.7,
  "max_output_tokens": 1024,
  "json_mode": false,
  "stream": false,
  "web_search": true,
  "system_prompt": "You are a helpful assistant.",
  "routing": { "allow": ["fallback/model"], "max_hops": 2 },
  "tags": {"environment": "production", "user_id": "123"},
  "dry_run": false
}
```

**New Parameters:**
*   `web_search`: If `true`, enables real-time web search grounding via OpenRouter's `:online` feature. Incurs additional cost (~$0.01 per search).
*   `system_prompt`: Optional system prompt to prepend to the conversation. Will be added as the first message with `role: "system"`.
*   `response_format`: Optional structured output specification. When provided, the model output is constrained to match the given JSON schema.
    *   `type`: Must be `"json_schema"`.
    *   `json_schema`: Object containing:
        *   `name`: Identifier for the schema (e.g., `"my_response"`).
        *   `strict`: When `true` (default), model strictly follows the schema.
        *   `schema`: A valid JSON Schema definition.

**Response Fields (additional on web search):**
*   `annotations`: Array of `url_citation` objects containing source URLs, titles, and content snippets when `web_search=true`.
*   `web_search_cost`: Additional cost incurred for web search (if applicable), included in `usd_estimate` total.

*   `dry_run`: If `true`, the gateway will perform token counting and cost estimation without making any calls to upstream LLM providers. The response will include an `estimates` object.
*   `tags`: An arbitrary JSON object that allows you to associate custom metadata with each request for analytics and usage attribution.

**Structured Output Example:**
```json
{
  "model": "openai/gpt-4o",
  "messages": [{"role": "user", "content": "Extract name and age from: John is 30 years old"}],
  "response_format": {
    "type": "json_schema",
    "json_schema": {
      "name": "person",
      "strict": true,
      "schema": {
        "type": "object",
        "properties": {
          "name": {"type": "string"},
          "age": {"type": "integer"}
        },
        "required": ["name", "age"]
      }
    }
  }
}
```

> **Note:** Not all models support structured outputs. See [OpenRouter Models with Structured Output](https://openrouter.ai/models?supported_parameters=structured_outputs) for compatibility.

#### Truncated and Empty Responses

`output.content` is always a string and may be empty.
An empty string is not an error and does not produce a non-2xx status.

Every successful response carries `truncated` and `truncation_reason`.
Callers that parse `output.content` - structured-output callers in particular - must check `truncated` before treating empty or partial content as a model failure.

| `truncation_reason` | Meaning | Caller action |
|---|---|---|
| `reasoning_budget_exhausted` | The model's reasoning phase consumed the entire output budget, so no visible content was produced. `output.reasoning` is populated, `output.content` is `""`. | Retry with a larger `max_output_tokens`. |
| `max_output_tokens` | The model hit the requested output cap partway through its answer. `output.content` holds the partial text. | Retry with a larger `max_output_tokens`. |
| `content_filter` | Upstream withheld the content. | Do not retry unchanged. |
| `max_tokens_out` | The gateway's own `MAX_TOKENS_OUT` ceiling was exceeded. Unset by default, so this reason only appears on deployments that opted into a server-side ceiling. | Reduce scope, or raise `MAX_TOKENS_OUT` on the server. |
| `max_response_bytes` | The serialized response exceeded the size cap and `output.content` was shrunk to fit. | Request less output. |

`output.finish_reason` passes through the upstream provider's raw signal (`stop`, `length`, `content_filter`, …) for callers that need it.

Reasoning models are the common source of an empty `content`: a small `max_output_tokens` can be spent entirely on reasoning tokens before any answer is emitted.
The call is still billed, so the gateway returns it as a normal `200` with `truncated: true` rather than discarding a paid result.
Omitting `max_output_tokens` avoids this: the gateway then resolves the model's advertised maximum, and scales any effort-based thinking budget to a fraction of it that leaves room for the answer.

Streaming responses carry the same signal on the terminal `done` event, which includes `finish_reason`, `truncated`, and `truncation_reason`.

#### File Attachments (Phase 2.2)

Messages can include file attachments (images, PDFs) by using a content array instead of a string:

```json
{
  "model": "google/gemini-2.0-flash",
  "messages": [{
    "role": "user",
    "content": [
      {"type": "text", "text": "What's in this image?"},
      {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}
    ]
  }]
}
```

**Content Part Types:**

| Type | Format | Description |
|------|--------|-------------|
| `text` | `{"type": "text", "text": "..."}` | Text content |
| `image_url` | `{"type": "image_url", "image_url": {"url": "data:image/...;base64,..."}}` | Image (vision models) |
| `file` | `{"type": "file", "file": {"filename": "...", "file_data": "data:...;base64,..."}}` | PDF or document |
| `input_audio` | `{"type": "input_audio", "input_audio": {"data": "...", "format": "mp3"}}` | Audio file (see Audio Input) |

**Supported File Types by Model:**

| Capability | MIME Types | Example Models |
|------------|------------|----------------|
| Vision | image/jpeg, image/png, image/gif, image/webp | GPT-4o, Claude 3.5, Gemini 2.0 |
| PDF | application/pdf | Gemini 1.5/2.0, Claude 3.5 |
| Audio | audio/wav, audio/mpeg, audio/ogg, audio/flac | Gemini 2.0/3.0 Flash |

**Size Limits:** Images: 10MB, PDFs: 50MB

**Error Response (unsupported file type):**
```json
{
  "code": "unsupported_file_type",
  "message": "Model 'openai/gpt-4o' does not support application/pdf files.",
  "supported_types": ["image/jpeg", "image/png", "image/gif", "image/webp"]
}
```

**Check Model Capabilities:** `GET /v1/models/{model_id}/capabilities`

#### Audio Input

Send audio files to audio-capable models (e.g., Gemini 2.0/3.0 Flash) for analysis, transcription, or understanding.

**Request with Audio:**
```json
{
  "model": "google/gemini-3-flash-preview",
  "messages": [{
    "role": "user",
    "content": [
      {"type": "text", "text": "What do you hear in this audio?"},
      {
        "type": "input_audio",
        "input_audio": {
          "data": "<base64-encoded-audio-without-prefix>",
          "format": "mp3"
        }
      }
    ]
  }]
}
```

**Audio Part Schema:**

| Field | Type | Description |
|-------|------|-------------|
| `type` | string | Must be `"input_audio"` |
| `input_audio.data` | string | Base64-encoded audio data (without `data:` prefix) |
| `input_audio.format` | string | Audio format: `wav`, `mp3`, `ogg`, `flac`, `m4a`, `aac` |

**Supported Audio Formats:**

| Format | MIME Type | Notes |
|--------|-----------|-------|
| wav | audio/wav | Uncompressed, highest quality |
| mp3 | audio/mpeg | Most common, good compression |
| ogg | audio/ogg | Open format, good quality |
| flac | audio/flac | Lossless compression |
| m4a | audio/mp4 | AAC in MP4 container |
| aac | audio/aac | Advanced Audio Coding |

**Error Response (unsupported):**
```json
{
  "code": "unsupported_audio_format",
  "message": "Model 'openai/gpt-4o' does not support audio input.",
  "supported_types": ["image/jpeg", "image/png", ...]
}
```

**Check Audio Capability:**
```
GET /v1/models/{model_id}/capabilities

Response:
{
  "vision": true,
  "native_pdf": true,
  "native_files": false,
  "audio_input": true,  // ← Audio support
  "supported_mime_types": ["image/jpeg", ..., "audio/wav", "audio/mpeg", ...]
}
```

> **Note:** Audio input is different from `POST /v1/audio/transcriptions`. Audio input sends audio as part of a chat message to a multimodal model, which reasons about it; the transcription route calls a dedicated ASR model that returns text and bills by audio second.

> **Pricing:** Audio input is billed separately per audio token. For example, Gemini 3 Flash charges $1/M audio tokens. Check model pricing for current rates. The `usd_estimate` in responses includes audio token costs.

#### Extended Reasoning (Unified)

Enable reasoning/thinking for models that support step-by-step reasoning. The gateway automatically translates to the correct provider format.

**Request with Reasoning:**
```json
{
  "model": "google/gemini-3-flash-preview",
  "messages": [{"role": "user", "content": "Solve 15 * 17 step by step"}],
  "thinking": {"effort": "high"}
}
```

**Reasoning Configuration Options (pick one):**

| Option | Example | Description |
|--------|---------|-------------|
| `enabled` | `{"enabled": true}` | Enable with model defaults |
| `effort` | `{"effort": "high"}` | Control depth: `xhigh`/`high`/`medium`/`low`/`minimal`/`none` |
| `budget_tokens` | `{"budget_tokens": 10000}` | Max tokens for reasoning (Claude/Gemini) |

**Model-Specific Behavior (automatic):**

| Model Family | Parameter Sent | Notes |
|--------------|---------------|-------|
| **DeepSeek** | `:thinking` suffix | Model variant, not body param |
| **Claude 3.7+** | `thinking.budget_tokens` | effort → fraction of the output budget |
| **Gemini 3, 2.5** | `reasoning.effort` | Preferred: `high` |
| **OpenAI o1/o3/o4, GPT-5** | `reasoning.effort` | Reasoning always enabled |
| **Grok** | `reasoning.effort` | Effort levels supported |

**Budget Invariants**

Reasoning tokens are drawn from the same output budget as the visible answer, so the gateway resolves the two together.

- `effort` becomes a fraction of the request's output budget rather than a fixed constant: `xhigh` 0.9, `high` 0.75, `medium` 0.5, `low` 0.25, `minimal` 0.1, `none` disables reasoning.
  A model with a 64k output window therefore gets a proportionally larger budget than one with 8k.
- A tenth of the output budget, and never less than 1024 tokens, is reserved for the visible answer.
  An explicit `budget_tokens` larger than that allowance is trimmed to fit rather than forwarded, because a budget that consumes the whole allowance returns empty `content` with `truncation_reason: "reasoning_budget_exhausted"`.
- When there is not enough room to both think and answer, reasoning is dropped rather than sent as a config the provider rejects.
- Anthropic requires `max_tokens > thinking.budget_tokens`.
  When the caller pinned a `max_output_tokens` too small for the resolved budget, the gateway raises it to fit instead of forwarding a request the provider would reject with a `400`.
- Extended thinking exists on Claude 3.7 and later, including the 4.x and 5 families.
  Claude 3 and 3.5 report `reasoning.supported: false`.

**Query Model Capabilities:**
```bash
GET /v1/models/{model_id}/capabilities
```

Response includes reasoning support info:
```json
{
  "reasoning": {
    "supported": true,
    "preferred_config": "effort",
    "effort_levels": ["xhigh", "high", "medium", "low", "minimal", "none"],
    "default_effort": "high",
    "notes": "Uses effort levels via reasoning parameter."
  }
}
```

Reasoning tokens are streamed as `event: reasoning` before the main response.

#### Tool Calling

Enable function/tool calling for supported models. Tools allow the model to request external function executions.

**Request with Tools:**
```json
{
  "model": "openai/gpt-4o",
  "messages": [{"role": "user", "content": "What's the weather in Tokyo?"}],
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
  }],
  "tool_choice": "auto"
}
```

**Tool Choice Options:**
| Value | Description |
|-------|-------------|
| `"auto"` | Model decides whether to call tools |
| `"none"` | Disable tool calling for this request |
| `{"type": "function", "function": {"name": "tool_name"}}` | Force a specific tool |

**Response with Tool Calls:**
```json
{
  "output": {
    "role": "assistant",
    "content": null,
    "tool_calls": [{
      "id": "call_abc123",
      "type": "function",
      "function": {
        "name": "get_weather",
        "arguments": "{\"location\": \"Tokyo\"}"
      }
    }]
  }
}
```

**Tool Call Object:**
| Field | Type | Description |
|-------|------|-------------|
| `id` | string | Unique identifier for the tool call |
| `type` | string | Always `"function"` |
| `function.name` | string | Name of the function to call |
| `function.arguments` | string | JSON string of function arguments |

> **Note:** See [OpenRouter Models with Tool Support](https://openrouter.ai/models?supported_parameters=tools) for compatible models.

#### Image Generation

Generate images using models with image output capability (e.g., Gemini Flash Image, FLUX).

**Request with Image Generation:**
```json
{
  "model": "google/gemini-2.5-flash-preview-image-generation",
  "messages": [{"role": "user", "content": "Generate an image of a sunset over mountains"}],
  "modalities": ["text", "image"]
}
```

**Modalities Options:**
| Value | Description |
|-------|-------------|
| `["text"]` | Text output only (default) |
| `["text", "image"]` | Enable text and image output |

**Response with Images:**
```json
{
  "output": {
    "role": "assistant",
    "content": "Here's your sunset image:",
    "images": [{
      "url": "data:image/png;base64,..."
    }]
  }
}
```

**Image Object:**
| Field | Type | Description |
|-------|------|-------------|
| `url` | string | Base64 data URL of generated image |

> **Note:** See [OpenRouter Models with Image Output](https://openrouter.ai/models?output_modalities=image) for compatible models.

**Streaming Contract (`stream=true`):**
When `stream` is `true`, the endpoint returns a stream of Server-Sent Events (SSE) with the following event types:

-   `event: meta` → `data: {request_id: "...", model_used: "...", web_search: true|false, thinking: true|false, tools: true|false, modalities: [...]}` (Initial metadata about the request).
-   `event: reasoning` → `data: {delta: "..."}` (Partial chunks of the model's internal thought process or reasoning, emitted by "thinking" models like Gemini 3/DeepSeek R1).
-   `event: token` → `data: {delta: "..."}` (Partial chunks of the main conversational output/answer).
-   `event: tool_calls` → `data: {delta: [{index, id, type, function: {name, arguments}}]}` (Streaming tool call chunks when model requests tool execution).
-   `event: images` → `data: {images: [{url: "data:image/png;base64,..."}]}` (Generated images from image generation models).
-   `event: error` → `data: {code: "...", message: "...", retryable: true}` (Error details, followed by a `done` event).
-   `event: done` → `data: {usage: {tokens_in: N, tokens_out: M}, latency_ms: 1234, web_search_cost: 0.01}` (Final usage statistics and latency).


### 2. Text Completion (`POST /v1/complete`)

A legacy endpoint for single-prompt text generation. It wraps the chat completion logic internally.

**Request Body Example:**
```json
{
  "model": "auto",
  "prompt": "Write a short story about a brave knight:",
  "max_output_tokens": 100,
  "tags": {"category": "creative-writing"}
}
```

### 3. Embeddings (`POST /v1/embeddings`)

Generates vector embeddings for a batch of input texts.

`model` is required and must name an embedding model: there is no `auto` embedding router upstream.
Find one with `GET /v1/models?modality=embeddings`.

**Request Body Example:**
```json
{
  "input": ["The quick brown fox jumps over the lazy dog.", "Hello world!"],
  "model": "voyageai/voyage-4-lite",
  "tags": {"context": "search-index"}
}
```

### 4. Cost Estimation (`POST /v1/estimate`)

Provides an estimate of token usage and cost for a hypothetical request without executing an LLM call. No `X-Project-Id` header is required for this endpoint.

**Request Body Example:**
```json
{
  "provider": "openrouter",
  "model": "openrouter/gpt-4",
  "input_tokens": 500,
  "output_tokens": 200
}
```

### 5. Model Discovery & Pricing

Endpoints for discovering available models, their capabilities, and associated pricing.

-   **`GET /v1/providers`**: Lists all configured and enabled LLM providers and their general capabilities.
-   **`GET /v1/models`**: Returns a comprehensive catalog of all available models, including details like `provider`, `vendor`, `aliases`, `capabilities` (e.g., `supports_stream`, `max_context`, `modalities`), and `pricing` (input/output per 1k tokens).
    *   **Routing fields:** `output_modalities`, `input_modalities`, and `endpoint` - the gateway route that serves the model. See `docs/MODALITIES.md`.
    *   **Query Parameters for Filtering/Sorting:**
        *   `vendor=<string>`: Filter by model vendor.
        *   `modality=<csv>`: Filter by output modality, e.g. `decisions`, `embeddings`, `rerank`, `speech`, `transcription`, `video`, `image`, `text`.
        *   `contains=<string>`: Search model IDs or display names.
        *   `order=<string>`: Sort by `cost_asc` or `cost_desc`.
        *   `limit=<integer>`: Max number of models to return. Defaults to 2000, which returns the whole catalog.
        *   `offset=<integer>`: Offset for pagination.
-   **`GET /v1/models/aliases`**: Provides a mapping of canonical model IDs to their known aliases.
-   **`POST /v1/models/resolve`**: Resolves a human-entered model name to its canonical ID using fuzzy matching.
    *   **Request Body Example:** `{"query": "gpt4 mini"}`
-   **`GET /v1/cost/model`**: Returns a simplified map of current model pricing, suitable for quick lookups. This endpoint supports HTTP caching (`ETag`).

### 6. Usage & Analytics

Endpoints to retrieve and analyze historical API usage.

-   **`GET /v1/usage/recent`**: Fetches recent usage events for a project.
    *   **Query Parameters:** `project_id=<string>`, `limit=<integer>`, `cursor=<integer>` (for pagination).
-   **`GET /v1/usage/summary`**: Provides aggregated usage data.
    *   **Query Parameters:** `project_id=<string>`, `group_by=<string>` — comma-separated dimensions from `provider`, `model`, `day`, `hour` (UTC hourly bucket, e.g. `2026-05-28T14`), `project`, `api_key` (e.g., `"provider,model"`, `"day,model"`, `"hour,project"`, `"api_key"`); `from_=<ISO_DATETIME>`, `to=<ISO_DATETIME>`.
    *   **Response Fields:** grouped dimensions plus `count`, `usd`, `tokens_in`, `tokens_out`, and `avg_latency_ms`.
-   **`GET /v1/projects/usage`**: Lists projects with aggregate usage rollups.
    *   **Query Parameters:** `sort=recent|cost|tokens|requests`, `limit=<integer>` (capped server-side).
    *   **Response:** `{"projects": [{"project_id": "...", "first_seen": "...", "last_seen": "...", "request_count": 12, "tokens_in": 1000, "tokens_out": 2000, "total_tokens": 3000, "usd": 0.42, "avg_latency_ms": 1234}]}`
-   **`POST /v1/usage/query`**: Allows for flexible and complex querying of usage analytics data using a JSON body.
-   **`GET /v1/usage/external`**: Cost-only estimate of OpenRouter account spending outside recorded gateway calls.
    Accepts `from` (or `from_`) and `to` as ISO dates/timestamps.
    Returns `usd`, UTC `hours`, per-account coverage and freshness, collection gaps, counter adjustments, and unresolved attribution.
    Ordinary usage summaries and project rollups continue to represent gateway requests only.
    The main dashboard combines the two sources without adding requests or tokens.
    See [External OpenRouter Usage](design/features/external-usage.md) for reconciliation rules and limitations.

### 7. Conversation Sessions

Endpoints for managing server-side conversation history. Sessions persist chat messages so clients can maintain conversations via `session_id` without sending full message history.

**Using Sessions in Chat:**

The `POST /v1/chat` endpoint now supports an optional `session_id` parameter:
- If `session_id` is provided, the gateway loads existing messages and appends new ones.
- If `session_id` is not provided, a new session is created automatically.
- The response includes `session_id` which should be used in subsequent requests.

**Empty assistant turns:**
A reasoning-only reply is stored with `content: ""` and its `reasoning` text intact, so the history records that the turn happened and what it cost.
Such turns are skipped when the session is replayed as context on a later request: they carry no information forward, and providers reject an assistant message with empty content.

**Session Management Endpoints:**

-   **`GET /v1/sessions`**: Lists all sessions for a project, ordered by most recent.
    *   **Headers:** `X-Project-Id` (required)
    *   **Query Parameters:** `limit=<integer>`, `offset=<integer>`
    *   **Response:** `{"sessions": [...], "count": N}`

-   **`GET /v1/sessions/{session_id}`**: Fetches full conversation history for a session.
    *   **Headers:** `X-Project-Id` (required)
    *   **Response:** Session details including all messages with content, reasoning, and annotations.

-   **`DELETE /v1/sessions/{session_id}`**: Deletes a session and all its messages.
    *   **Headers:** `X-Project-Id` (required)
    *   **Response:** `{"status": "deleted", "session_id": "..."}`

**API Example:**
```json
// Start or continue a conversation
POST /v1/chat
{
  "session_id": "sess_abc123",  // optional - omit for new session
  "model": "openai/gpt-4o",
  "messages": [{"role": "user", "content": "Hello!"}]
}

// Response includes session_id
{
  "session_id": "sess_abc123",
  "output": {"content": "Hello! How can I help?"},
  ...
}
```

### 8. Non-chat Model Families

OpenRouter serves some model families from their own endpoints, and those models reject a chat request.
Each has a gateway route with the same auth, rate limiting, budget, circuit breaking, and ledger as `/v1/chat`.
Full reference: `docs/MODALITIES.md`.

Find the route for any model with `GET /v1/models` - each entry carries an `endpoint` field.
Calling the wrong route returns `400` naming the right one.

#### Decisions (`POST /v1/decisions`)

Structured-decision models (for example `typesafe/jev-1.13`) return a typed choice rather than text.

```json
{
  "model": "typesafe/jev-1.13",
  "state": "User asked whether 17 is prime. Assistant replied: yes.",
  "questions": {
    "correct": {"type": "noul", "instructions": "Is the reply factually correct?"},
    "verdict": {
      "type": "choice",
      "instructions": "Classify the reply.",
      "criteria": {"correct": "The reply is right", "wrong": "The reply is wrong"}
    },
    "quality": {"type": "score", "instructions": "Rate the reply.", "criteria": ["poor", "ok", "great"]}
  }
}
```

Answer shapes, keyed by the same names used in the request:

-   `noul` -> `{"type": "noul", "noul": 0.99}`, the probability the statement is true.
-   `choice` -> `{"type": "choice", "choice": "correct", "probabilities": {...}, "confidence": 1}`.
-   `score` -> `{"type": "score", "score": 1.36, "legend": {...}, "probabilities": {...}, "confidence": 0.41}`.

#### Rerank (`POST /v1/rerank`)

```json
{"model": "cohere/rerank-4-fast", "query": "capital of France", "documents": ["Paris...", "Berlin..."], "top_n": 5}
```

Returns `results` ordered most relevant first, each with `index` and `relevance_score`.

#### Text to Speech (`POST /v1/audio/speech`)

```json
{"model": "deepgram/flux-tts", "input": "The gateway now speaks.", "voice": "flux-elise-en", "response_format": "mp3"}
```

Returns `audio_base64` plus `content_type` and `bytes`.
`voice` is provider-specific and usually required; a provider that does not recognize it lists the voices it accepts in the error.
`usd_estimate` is derived locally and marked `cost_source: "estimated"`, because this upstream endpoint reports no usage.

#### Transcription (`POST /v1/audio/transcriptions`)

```json
{"model": "openai/gpt-transcribe", "audio_base64": "<base64>", "format": "mp3", "language": "en"}
```

Returns `text` and the billed `audio_seconds`.
These models bill by audio second rather than by token.

#### Images (`POST /v1/images`)

```json
{"model": "black-forest-labs/flux.2-pro", "prompt": "A single red circle", "size": "1024x1024"}
```

Image models also answer on `POST /v1/chat`, which returns them in `output.images`.
This route exists for `size`, `n`, and provider-specific options.

#### Video (`POST /v1/videos`)

Asynchronous. Submitting returns a job; the result arrives only after polling.

1.  `POST /v1/videos` with `{"model": "google/veo-3.1-fast", "prompt": "...", "duration": 4}` returns `{"job_id", "status": "pending", "poll_url"}`.
2.  `GET /v1/videos/{job_id}` until `status` is `completed`.
3.  `GET /v1/videos/{job_id}/content?index=0` streams the video.

The job's cost is recorded to the project ledger exactly once, on the first poll that observes completion.

#### Planned

-   `GET /v1/realtime/connect` is defined and returns `501 Not Implemented`.

---

## Part 2: Admin & Operations Endpoints

These endpoints are located under `/v1/admin/*` and are used for managing the gateway's state, configuration, and data sources.
They have no authentication, so keep the gateway on a private network.

### 1. Configuration & Refresh

-   **`GET /v1/admin/config`**: Returns the current gateway configuration, including loaded providers and environment variable status.
-   **`POST /v1/admin/catalog/reload`**: Reloads the provider catalog from disk (YAML).
-   **`GET /v1/admin/refresh/status`**: Returns the timestamps of the last successful data refreshes (pricing).

### 2. Data Sync

-   **`POST /v1/admin/pricing/refresh`**: Fetches and updates model pricing and metadata from OpenRouter.
    *   **Query Parameters:** `provider=openrouter` (required), `full=true` (optional, clears old data before refresh).

### 3. Project & Budget Management

-   **`POST /v1/admin/budgets/set`**: Sets a daily spending limit for a project, counted from 00:00 UTC.
    Once the project's recorded spend reaches the limit, every `/v1` model route answers `429` without calling the provider.
    The call that crosses the limit is still billed, because its cost is known only afterwards.
    `0` means no limit, and `/openai/v1` ignores budgets.
    *   **Request Body:** `{"project_id": "...", "provider": "openrouter", "daily_usd_limit": 10.0}`
-   **`POST /v1/admin/projects/credentials`**: Configures API key or HMAC enforcement for a project.
    *   **Request Body:** `{"project_id": "...", "api_key": "...", "hmac_secret": "..."}`
-   **`POST /v1/admin/projects/create`**: Manually creates a new project.
    *   **Request Body:** `{"project_id": "...", "roles": ["..."]}`
-   **`POST /v1/admin/projects/disable`**: Disables a project, preventing it from making requests.
    *   **Request Body:** `{"project_id": "..."}`

### 4. A/B Testing

-   **`POST /v1/admin/ab/assign`**: Deterministically assigns a project to an A/B bucket based on a hash of its ID.
    *   **Request Body:** `{"project_id": "...", "experiment": "exp1", "ratio": {"A": 0.5, "B": 0.5}}`

---

## Part 3: System Health & Metrics

These endpoints are typically used by monitoring systems (Prometheus, K8s probes) rather than API clients.

-   **`GET /healthz`**: Health check endpoint. Returns `{"status": "ok", "uptime": "..."}`.
-   **`GET /metrics`**: Returns Prometheus-formatted metrics for request counts, latency, and token usage.

---

## Error Handling

Errors return a unified JSON envelope.
Note the `retry_after_sec` and `upstream` fields which help with automated recovery.

```json
{
  "request_id": "...",
  "error": {
    "code": "provider_error",
    "message": "Upstream timeout",
    "type": "provider_error",
    "retryable": true,
    "retry_after_sec": 5,
    "upstream": {"provider": "openrouter", "model": "gpt-4"}
  }
}
```

## Limits

Check effective limits for a project/model via:
`GET /v1/limits/effective?project_id=...&model_id=<id>`
