# Generative Gateway — Technical Documentation

## Mission

One HTTP API in front of the models on OpenRouter, which records the tokens, latency and cost of every model call and adds sessions, per-project budgets, rate limits and retries.

## Core Capabilities

| Feature | Description |
|---------|-------------|
| **Unified API** | OpenAI-compatible `/v1/chat` endpoint with streaming SSE support |
| **Multi-Modal** | Image generation, file attachments, vision, and PDF support |
| **Extended Thinking** | Native support for reasoning/thinking modes (Claude, DeepSeek, Gemini) |
| **Tool Calling** | OpenAI and Anthropic-style function calling with automatic format conversion |
| **Web Search** | Real-time web grounding via OpenRouter's `:online` feature with citations |
| **Session Persistence** | Automatic conversation history with session management |
| **Structured Outputs** | JSON schema enforcement for constrained model outputs |
| **Observability** | Usage logging (tokens, cost, latency), Prometheus metrics, OpenTelemetry |
| **Resilience** | Retries, backoff, hedging, circuit breakers |
| **Cost Management** | Daily USD cap per project: a project at its cap gets a 429 before anything is sent upstream |

## System Architecture

```mermaid
graph TD
    Client[Client App / Agent] -->|HTTP/REST| Gateway[FastAPI Gateway :8190]
    Gateway -->|Auth & Limits| DB[(SQLite)]
    Gateway -->|Chat/Images| Provider[OpenRouter API]
    
    subgraph "Gateway Features"
        Sessions[Session Manager]
        Tools[Tool Calling]
        Images[Image Generation]
        WebSearch[Web Search]
        Thinking[Extended Thinking]
    end
    
    Gateway --> OTEL[OpenTelemetry]
    Gateway --> Frontend[Next.js UI :4310]
```

## API Endpoints

### Chat Completion (`POST /v1/chat`)

The primary endpoint supporting all features:

```json
{
  "model": "openrouter/google/gemini-2.5-flash",
  "messages": [{"role": "user", "content": "Hello"}],
  "system_prompt": "You are a helpful assistant.",
  "max_output_tokens": 1000,
  "temperature": 0.7,
  "stream": true,
  "web_search": true,
  "thinking": {"type": "enabled", "budget_tokens": 5000},
  "tools": [{"type": "function", "function": {...}}],
  "response_format": {"type": "json_schema", "json_schema": {...}},
  "modalities": ["text", "image"],
  "session_id": "sess_xxx"
}
```

**Response includes:**
- `output.content` - Model response text
- `output.reasoning` - Extended thinking (when enabled)
- `output.tool_calls` - Function calls (when tools provided)
- `output.images` - Generated images (when modalities includes "image")
- `annotations` - Web search citations (when web_search enabled)
- `session_id` - Session ID for conversation continuity

### Streaming (SSE)

When `stream: true`, returns Server-Sent Events:

| Event | Data |
|-------|------|
| `meta` | `{request_id, model_used, session_id, thinking, tools, modalities}` |
| `token` | `{delta: "..."}` |
| `reasoning` | `{delta: "..."}` (thinking mode) |
| `tool_calls` | `{delta: [...]}` |
| `images` | `{images: [...]}` |
| `done` | `{usage: {tokens_in, tokens_out}, latency_ms}` |

### Session Management

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/v1/sessions` | GET | List sessions for project |
| `/v1/sessions/{id}` | GET | Get session with full message history (including images) |
| `/v1/sessions/{id}` | DELETE | Delete session and its messages |

### Other Endpoints

| Endpoint | Description |
|----------|-------------|
| `/v1/models` | Model catalog with pricing and capabilities |
| `/v1/projects/usage` | Project usage rollups sorted by recency, cost, tokens, or request count |
| `/v1/usage/recent` | Recent usage events |
| `/v1/usage/summary` | Aggregated usage summaries; `group_by` supports `provider`, `model`, `day`, `hour` (UTC), `project`, `api_key` |
| `/healthz` | Health check |
| `/metrics` | Prometheus metrics |

## Backend Modules

### Entry Point (`main.py`)
- FastAPI app initialization
- CORS middleware (always enabled)
- OpenTelemetry instrumentation
- Request ID middleware with structured logging

### Public API (`api/v1.py`)
- Chat endpoint with streaming/non-streaming paths
- Session building and message storage
- Attachment validation
- Tool calling passthrough
- Image generation handling

### Adapters (`adapters/openrouter.py`)
- `call_openrouter_chat()` - Non-streaming requests
- `chat_stream_sse()` - Streaming with async generator
- Automatic model suffix handling (`:online`, `:thinking`)
- Multi-modal request construction
- Sends `usage: {include: true}` so OpenRouter returns detailed token breakdowns and the actual charged cost

### Cost Accounting

The main dashboard includes a separate cost-only external usage estimate, reconciled against durable account credit snapshots.
See [External OpenRouter Usage](design/features/external-usage.md) for its ledger, account attribution, correction rules, collection gaps, and API contract.

`usd_estimate` is sourced from OpenRouter's **`usage.cost`** (the real amount charged, in credits == USD), not a local calculation. OpenRouter routes a single model slug across multiple upstream providers at different prices, so a static per-model estimate is unreliable; `usage.cost` reflects the provider that actually served each request.

- Authoritative cost is read in `api/v1.py` for non-streaming `/v1/chat`, `/v1/complete`, `/v1/embeddings`, and streaming `/v1/chat` (from the final usage chunk).
- The price-table estimate (`get_model_pricing` × tokens) is a **fallback only**, used when the provider omits a cost (e.g. mock mode).
- Web-search surcharge (`_calculate_web_search_cost`) is added only on the fallback path; a provider-returned cost already includes it.

### Budgets

`POST /v1/admin/budgets/set` stores a daily USD cap per project, counted from 00:00 UTC.

- `core/budget.py::require_budget` runs before each upstream call on every `/v1` model route, streamed chat included, and answers `429` when the recorded spend has reached the cap.
  It logs a `budget_refused` event with the cap and the spend.
- `core/db.py::budget_check` runs after a call, when its cost is known, so the call that crosses the cap is paid for and recorded, and a non-streamed one answers `429`.
- A cap of `0` means no cap.
- `/openai/v1` has no budget check, because it forwards requests as they are.

### Core Modules

| Module | Purpose |
|--------|---------|
| `db.py` | SQLite schema, session CRUD, usage logging |
| `budget.py` | Daily budget gate, applied before an upstream call |
| `config.py` | Environment-based configuration |
| `validation.py` | Tool spec validation (OpenAI + Anthropic formats) |
| `routing.py` | Model selection and fallback logic |
| `resilience.py` | Retries, hedging, circuit breaking |
| `sse.py` | SSE event formatting |

## Data Model

### Key Tables

| Table | Purpose |
|-------|---------|
| `projects` | Project credentials and API keys |
| `usage_events` | Request log (tokens, cost, latency, API key label) |
| `billing_*` | Durable account snapshots, key attribution, cost-only charges, and external usage reconciliation |
| `models` | Model catalog with pricing |
| `sessions` | Conversation sessions per project |
| `session_messages` | Messages with reasoning, annotations, images |
| `budgets` | Spending limits per project/provider |

### Session Messages Schema

```sql
CREATE TABLE session_messages (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    reasoning TEXT,
    annotations_json TEXT,
    images_json TEXT,
    created_at TEXT
);
```

## Frontend (Next.js)

Located in `apps/frontend`:

| Page | Features |
|------|----------|
| `/chat` | Full chat interface with streaming, file uploads, toggles for web search/thinking/tools/images |
| `/models` | Searchable model catalog with pricing |
| `/dashboard` | Usage charts and recent activity; "Cost by Model/Project/API Key" chart with Daily/Hourly granularity toggle, bucketed in Central time (DST-aware, client-side from UTC hourly data); range/granularity/group-by persist to `localStorage` |
| `/projects` | Project list with usage rollups and direct links to project detail pages |
| `/projects/[projectId]` | Project detail view with filtered usage summaries, model/API key breakdowns, and recent events |
| `/usage` | Detailed usage table with pagination |
| `/admin` | Pricing refresh and project management |

### Projects Analytics
- Backend rollup: `apps/backend/gateway/core/db.py::project_usage_rollup`.
- API route: `apps/backend/gateway/api/v1.py` exposes `GET /v1/projects/usage`.
- Frontend routes:
  - `apps/frontend/src/app/projects/page.tsx` lists projects by rollup sort.
  - `apps/frontend/src/app/projects/[...projectId]/page.tsx` renders URL-addressable detail pages.
  - `apps/frontend/src/components/UsageTable.tsx` shares recent-event table rendering.
- Deep linking: dashboard project names link to `/projects/{encodeURIComponent(project_id)}`; catch-all route preserves project IDs containing slashes.

### Chat UI Features
- Model selection with search
- System prompt input
- File/image attachments (drag & drop, paste)
- Toggle controls: Streaming, Web Search, Thinking, Tools, Structured Outputs, Image Gen
- Session history sidebar with load/delete
- Image display with download button
- Citation display for web search results
- Reasoning display for thinking mode

## Configuration

Key environment variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `OPENROUTER_API_KEY` | - | OpenRouter API key (required for live mode) |
| `GATEWAY_PROVIDER_MODE` | `mock` | `live` or `mock` |
| `DB_URL` | `:memory:` | SQLite path, such as `sqlite:///./genai.db`; the default keeps nothing after a restart |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | - | OpenTelemetry endpoint |

## Running the Gateway

### Development

```bash
# Backend, from the repository root
uvicorn apps.backend.gateway.main:app --port 8190 --reload

# Frontend
cd apps/frontend
npm run dev
```

### Docker

```bash
docker compose up
```

### Testing

```bash
# Offline: ignores .env, uses an in-memory database, calls no provider
pytest

# One test file
pytest tests/test_budget_gate.py

# Billed calls against a running gateway in live mode
uv run scripts/live_api_check.py
```

## Tool Calling

Supports both OpenAI and Anthropic formats:

**OpenAI Format:**
```json
{
  "type": "function",
  "function": {
    "name": "get_weather",
    "description": "Get weather for a location",
    "parameters": {
      "type": "object",
      "properties": {"location": {"type": "string"}},
      "required": ["location"]
    }
  }
}
```

**Anthropic Format:**
```json
{
  "name": "get_weather",
  "description": "Get weather for a location",
  "input_schema": {
    "type": "object",
    "properties": {"location": {"type": "string"}},
    "required": ["location"]
  }
}
```

## Image Generation

Enable with `modalities: ["text", "image"]` and use an image-capable model:

```json
{
  "model": "openrouter/google/gemini-2.5-flash-image",
  "messages": [{"role": "user", "content": "Generate an image of a sunset"}],
  "modalities": ["text", "image"]
}
```

Response includes `output.images` array with base64 or URL images. Images persist in session history.

## Extended Thinking

Enable reasoning mode for supported models:

```json
{
  "model": "openrouter/google/gemini-2.5-flash",
  "thinking": {"type": "enabled", "budget_tokens": 10000}
}
```

DeepSeek models automatically use `:thinking` suffix. Response includes `output.reasoning`.
