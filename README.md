# Generative Gateway

Generative Gateway is an HTTP server that puts one API in front of the models on [OpenRouter](https://openrouter.ai).
Your apps call it for chat, embeddings, reranking, speech, transcription, images, video and structured decisions.
It logs each model call with its tokens, its latency and what it cost, and a web dashboard breaks that cost down by model, project or API key.

The server is Python (FastAPI) with a SQLite database, and the dashboard is a Next.js app.
OpenRouter is the only provider it calls, so real requests need an OpenRouter key.
Without one the server runs in mock mode, where chat answers with an echo of your message and nothing leaves your machine.

## Example

```bash
curl http://localhost:8190/v1/chat \
  -H "X-Project-Id: my-app" \
  -H "Content-Type: application/json" \
  -d '{"model": "openrouter/google/gemini-2.5-flash", "messages": [{"role": "user", "content": "Name three rivers in France."}]}'
```

In mock mode the reply, shortened, is:

```json
{
  "model_used": "openrouter/google/gemini-2.5-flash",
  "output": {"role": "assistant", "content": "(mock) Name three rivers in France."},
  "tokens_in": 7,
  "tokens_out": 9,
  "usd_estimate": 0.000008,
  "session_id": "sess_2c81f7cc5ef8"
}
```

A live reply has the same shape, with the model's answer and the real cost.

`X-Project-Id` is any name you choose, and it is required.
Costs, sessions and budgets are kept per project, and a new name creates its project on first use.

## Install

You need Python 3.10 or newer, and Node.js 20.9 or newer if you want the dashboard.

```bash
git clone https://github.com/jatoran/generative-gateway
cd generative-gateway
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

## Quick start

Start the server from the repository root:

```bash
uvicorn apps.backend.gateway.main:app --port 8190
```

It starts in mock mode, so you can send the example request right away.
Interactive API docs are at <http://localhost:8190/docs>.

To call real models:

1. Create a file named `.env` in the repository root:

   ```ini
   GATEWAY_PROVIDER_MODE=live
   OPENROUTER_API_KEY=your-openrouter-key
   DB_URL=sqlite:///./genai.db
   ```

2. Restart the server, then load OpenRouter's model list and prices:

   ```bash
   curl -X POST "http://localhost:8190/v1/admin/pricing/refresh?provider=openrouter"
   ```

3. Send the example request again, then look at what it cost:

   ```bash
   curl "http://localhost:8190/v1/usage/recent?project_id=my-app&limit=5"
   ```

### Dashboard

```bash
cd apps/frontend
npm ci
npm run dev
```

The dashboard is at <http://localhost:4310>.
It has pages for costs, projects, the model list, recent calls and a chat window.

### Docker

With a `.env` in place, `docker compose up --build` starts the server on port 8190 and the dashboard on port 4310.
The server container runs as user ID 1000 and writes `genai.db` and `logs/` into the repository folder, so that user needs write access to it.

## Configuration

Settings are environment variables, read from `.env` at startup.

| Variable | Default | What it does |
|---|---|---|
| `GATEWAY_PROVIDER_MODE` | `mock` | `live` sends requests to OpenRouter |
| `OPENROUTER_API_KEY` | none | Your OpenRouter key, needed in live mode |
| `OPENROUTER_API_KEY_<NAME>` | none | A second OpenRouter account, shown as `<name>` in the dashboard's credit balances |
| `DB_URL` | `:memory:` | `sqlite:///./genai.db` keeps history in a file; the default forgets everything on restart |
| `MODEL_SYNC_INTERVAL_SEC` | off | Reload the model list and prices this often, in live mode |
| `RETENTION_DAYS` | off | Delete logged calls older than this many days |
| `DEV_AUTO_PROJECT` | `true` | `false` refuses project names you have not created |
| `MAX_TOKENS_OUT` | none | A ceiling on output tokens for every request |
| `UPSTREAM_TIMEOUT_S` | `120` | Read timeout for a call; streams use `UPSTREAM_STREAM_TIMEOUT_S`, default `300` |
| `REDIS_URL` | none | Keep rate-limit counters in Redis (also run `pip install redis`) |
| `GATEWAY_LOG_DIR` | `logs` | Folder for the JSON log, which rolls over at 64 MB and keeps 10 old files |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | none | Send OpenTelemetry traces here |

Each project may send 600 requests a minute, set by `limits.rpm` in `provider-catalog.yaml`.

A project can have a daily budget in US dollars, counted from midnight UTC:

```bash
curl -X POST http://localhost:8190/v1/admin/budgets/set \
  -H "Content-Type: application/json" \
  -d '{"project_id": "my-app", "daily_usd_limit": 5}'
```

Once a project has spent its budget, the gateway answers 429 without calling the model.

A caller can send its own OpenRouter key in an `X-Provider-Api-Key` header, and that key pays for the request.

## Routes

| Route | For |
|---|---|
| `POST /v1/chat` | Text and image output, with streaming, sessions, tool calls, web search, JSON schemas, reasoning, and images, PDFs or audio as input |
| `POST /v1/embeddings` | Embeddings |
| `POST /v1/rerank` | Reranking documents against a query |
| `POST /v1/audio/speech`, `POST /v1/audio/transcriptions` | Text to speech, and speech to text |
| `POST /v1/images` | Images with a size and a count |
| `POST /v1/videos` | Video: submit a job, poll it, download the result |
| `POST /v1/decisions` | Models that return a choice, a score or a probability instead of text |
| `GET /v1/models` | The model list with prices, and the route that serves each model |
| `GET /v1/usage/recent`, `GET /v1/usage/summary` | Logged calls and cost totals |
| `POST /openai/v1/chat/completions` | An OpenAI-compatible route for tools that only take a base URL, a key and a model name |

A model sent to the wrong route gets a 400 that names the right one.

The OpenAI-compatible route identifies the caller by its key, so create one first with `POST /v1/admin/projects/credentials` and a body like `{"project_id": "my-app", "api_key": "a-secret-you-choose"}`.

## Limits

- Keep it on your own machine or a private network.
  The admin, usage and project routes have no authentication, and the server accepts requests from any web page open in a browser that can reach it.
- OpenRouter is the only provider.
- SQLite is the only database.
- The call that crosses a daily budget is still paid for, because its cost is not known until it finishes, and it can come back as a 429.
  The OpenAI-compatible route ignores budgets.
- Mock mode covers `/v1/chat`, `/v1/complete` and `/v1/embeddings`.
  The other model routes answer 503 until the server is in live mode.
- The cost is the one OpenRouter reports for the call.
  Text to speech reports none, so its cost is an estimate from the listed price.
- A continued session sends back its text only, not earlier images or attachments.
- The dashboard shows times in US Central time.
- The realtime route is a stub that returns 501.

## Tests

```bash
pytest
```

The tests ignore your `.env`, use an in-memory database and make no network calls.
The `scripts/live_*.py` scripts do call real models, and cost money when they do.

## Documentation

- [docs/API_USAGE.md](docs/API_USAGE.md): the usage guide, with a request and response for every route
- [docs/API_DOCS.md](docs/API_DOCS.md): the endpoint reference, including the admin routes
- [docs/MODALITIES.md](docs/MODALITIES.md): which route serves which kind of model, and how each is billed
- [docs/TECHNICAL_DOCS.md](docs/TECHNICAL_DOCS.md): how the code is laid out
- [docs/design/features/external-usage.md](docs/design/features/external-usage.md): how the dashboard estimates OpenRouter spending made outside the gateway

## License

[MIT](LICENSE)
