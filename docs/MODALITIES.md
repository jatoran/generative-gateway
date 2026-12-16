# Model Modalities and Route Selection

OpenRouter does not serve every model from `/chat/completions`.
A model's **output modality** determines which upstream endpoint answers for it, and therefore which gateway route serves it.
This document defines that mapping, the catalog behaviour it depends on, and the failure modes it removes.

## Why this exists

OpenRouter's `GET /models` returns text-output models only unless the request names the modalities it wants.
The gateway's model sync did not name them, so the catalog held only text models: image, embeddings, rerank, speech, transcription, video, and decisions models were absent entirely.
An absent model has no pricing, no capability metadata, and no catalog row, so a call that used one was logged at a cost of zero and could not be discovered through `GET /v1/models` at all.

As of 2026-09-19 that hid 157 of the 604 models OpenRouter serves.

The sync now requests `output_modalities=all`.
An unrecognized value makes OpenRouter reject the whole request, so the sync falls back to the unfiltered listing rather than syncing nothing.
Set `OPENROUTER_CATALOG_OUTPUT_MODALITIES` to narrow the catalog deliberately.

## Family map

| Output modality | Gateway route | Upstream endpoint | Request shape | Billing unit |
|---|---|---|---|---|
| `text` | `POST /v1/chat` | `/api/v1/chat/completions` | messages | prompt + completion tokens |
| `image` | `POST /v1/chat` or `POST /v1/images` | `/api/v1/chat/completions`, `/api/v1/images/generations` | messages, or prompt + size | image tokens |
| `decisions` | `POST /v1/decisions` | `/api/alpha/decisions` | `state` + typed `questions` | input + output tokens |
| `embeddings` | `POST /v1/embeddings` | `/api/v1/embeddings` | `input` array | prompt tokens |
| `rerank` | `POST /v1/rerank` | `/api/v1/rerank` | `query` + `documents` | total tokens |
| `speech` | `POST /v1/audio/speech` | `/api/v1/audio/speech` | `input` + `voice` | input length (estimated) |
| `transcription` | `POST /v1/audio/transcriptions` | `/api/v1/audio/transcriptions` | base64 audio + format | audio seconds |
| `video` | `POST /v1/videos` | `/api/v1/videos` (asynchronous) | prompt + duration | per job, known at completion |

Image models are the one family that answers on two routes.
They accept `/chat/completions` and return the result in `message.images`, which `/v1/chat` normalizes into `output.images`.
`POST /v1/images` exists for the size, count, and provider-specific options a chat request has no place for.

## Route guard

`core/modalities.py` maps a model's output modalities to the route that serves it.
Every route validates its model against that map before making an upstream call.

- A mismatch is a `400` naming the route that would work, not a relayed upstream error.
  Without it, a decisions model on `/v1/chat` produced an upstream `400` wrapped as a retryable `502`, which told the client to retry a request that could never succeed.
- A model the catalog has not synced has no modality information, and passes through unchecked.
  Refusing it would block every model launched since the last sync.

## Discovery

`GET /v1/models` carries the routing information per model:

- `output_modalities` / `input_modalities`: the modality lists as OpenRouter reports them.
- `endpoint`: the gateway route that serves the model, derived from `output_modalities`.
- `?modality=<csv>`: filter the catalog to models with any of the named output modalities.

```bash
curl "$GATEWAY/v1/models?modality=decisions,rerank" -H "X-Project-Id: $PROJECT"
```

## Cost accounting per family

Every route writes to the same `usage_events` ledger through `core/usage.record_call`, so all families are comparable in analytics.
The unit columns differ because the billing units do:

- `tokens_in` / `tokens_out` for text, decisions, embeddings, and rerank.
  The decisions endpoint spells these `input_tokens` / `output_tokens` upstream; `normalize_usage` reads both spellings into one ledger shape.
- `image_tokens` and `images` for image generation.
- `audio_sec` for transcription.
- `video_tokens` for video.

Two families report no cost of their own:

- **Speech** returns raw audio and no usage block, and the generation is not retrievable from `/generation` either.
  Its cost is derived from the catalog price and the input length, and the response marks this with `cost_source: "estimated"`.
- **Video** knows its cost only once the job completes.
  Submission writes a `video_submit` row with no cost; the first poll that observes `completed` writes the `video` row carrying the cost.
  Later polls of the same job do not bill again.

## Asynchronous video

Video generation is the only family that is not request/response.

1. `POST /v1/videos` returns a `job_id` and `status: "pending"` immediately.
2. `GET /v1/videos/{job_id}` reports `pending`, `in_progress`, `completed`, `failed`, `cancelled`, or `expired`.
3. Once `completed`, the response carries `content_urls` pointing back at the gateway.
4. `GET /v1/videos/{job_id}/content?index=N` streams the video.

The gateway does not poll on the caller's behalf: a generation runs for minutes, and holding an HTTP request open for it exhausts the worker pool.

The upstream content URLs are not presigned and require the OpenRouter key, so the download is proxied rather than redirected.
Handing a caller a URL that needs the upstream key would mean handing out the key.

## Implementation pointers

| Concern | File |
|---|---|
| Modality-to-route map and guard | `apps/backend/gateway/core/modalities.py` |
| Non-chat upstream adapters | `apps/backend/gateway/adapters/openrouter_modalities.py` |
| Non-chat routes | `apps/backend/gateway/api/modalities.py` |
| Catalog sync and modality persistence | `apps/backend/gateway/admin/admin_api.py` |
| Catalog fetch with modality filter | `apps/backend/gateway/adapters/openrouter.py` |
| Upstream status mapping | `apps/backend/gateway/core/errors.py` |
| Usage normalization | `apps/backend/gateway/core/usage.py` |
| Tests | `tests/test_modalities.py` |

## Related documents

- `docs/API_USAGE.md` - request and response examples for every route, and the source of truth for the usage guide.
- `docs/openapi.json` - machine-readable schema, exported from the app by `python -m scripts.export_openapi`.
- `docs/API_DOCS.md` - endpoint-by-endpoint reference including the admin surface.
