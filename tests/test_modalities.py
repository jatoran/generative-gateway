"""Model families that `/chat/completions` cannot serve.

Covers the catalog gap that hid them (OpenRouter's default listing is text-only),
the route guard that tells a caller where a model actually lives, and the
request/response mapping for each new route.

Fully isolated: the OpenRouter adapters are mocked, auth and rate-limit gates
are bypassed, and the ledger write is captured in memory.
"""
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import apps.backend.gateway.adapters.openrouter as adapter
import apps.backend.gateway.api.modalities as api_modalities
import apps.backend.gateway.api.v1 as api_v1
import apps.backend.gateway.core.db as core_db
import apps.backend.gateway.core.modalities as core_modalities
import apps.backend.gateway.core.usage as core_usage
from apps.backend.gateway.core.errors import upstream_failure
from apps.backend.gateway.core.usage import normalize_usage
from apps.backend.gateway.main import app


@pytest.fixture()
def ledger(monkeypatch):
    """Bypass gating on both routers and capture usage rows instead of writing."""
    rows: list[dict] = []

    async def _noop_async(*args, **kwargs):
        return None

    for module in (api_v1, api_modalities):
        monkeypatch.setattr(module, "GATEWAY_PROVIDER_MODE", "live")
        monkeypatch.setattr(module, "ensure_project", lambda *a, **k: None)
        monkeypatch.setattr(module, "enforce_auth_headers", _noop_async)
        monkeypatch.setattr(module, "check_rate_limit", lambda *a, **k: (True, 1000, 60))
        monkeypatch.setattr(module, "budget_check", lambda *a, **k: {"allowed": True})
    monkeypatch.setattr(core_usage, "record_metrics", lambda *a, **k: None)
    monkeypatch.setattr(core_usage, "log_usage", lambda event: rows.append(event))
    monkeypatch.setattr(core_usage, "canonical_model_id", lambda m: m)
    monkeypatch.setattr(core_usage, "is_catalog_model", lambda m: True)
    monkeypatch.setattr(api_modalities, "canonical_model_id", lambda m: m)
    monkeypatch.setattr(api_v1, "canonical_model_id", lambda m: m)
    return rows


def _modalities(monkeypatch, mapping: dict[str, list[str]]):
    """Pin the catalog's modality answers without touching the database."""
    monkeypatch.setattr(
        core_modalities, "get_model_output_modalities", lambda mid: mapping.get(mid, [])
    )


HEADERS = {"X-Project-Id": "test"}


# ─────────────────────────────────────────────────────────────────────────────
# Catalog sync
# ─────────────────────────────────────────────────────────────────────────────

class _FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.content = b"{}"
        self.text = json.dumps(payload)
        self.headers = {}

    def json(self):
        return self._payload


class _FakeClient:
    """Records every GET so the test can assert on the query params sent."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None, params=None):
        self.calls.append(params)
        return self.responses.pop(0)


@pytest.mark.asyncio
async def test_model_sync_requests_every_output_modality(monkeypatch):
    """The unfiltered listing is text-only, so the sync must name the modalities."""
    client = _FakeClient([_FakeResponse(200, {"data": [{"id": "a/b"}]})])
    monkeypatch.setattr(adapter.httpx, "AsyncClient", lambda **kw: client)

    result = await adapter.fetch_openrouter_models()

    assert result["status_code"] == 200
    assert client.calls == [{"output_modalities": adapter.OPENROUTER_CATALOG_OUTPUT_MODALITIES}]


@pytest.mark.asyncio
async def test_model_sync_falls_back_when_modality_filter_rejected(monkeypatch):
    """A rejected filter must narrow the catalog, never empty it."""
    client = _FakeClient(
        [
            _FakeResponse(400, {"error": {"message": "Invalid output_modalities value"}}),
            _FakeResponse(200, {"data": [{"id": "a/b"}]}),
        ]
    )
    monkeypatch.setattr(adapter.httpx, "AsyncClient", lambda **kw: client)

    result = await adapter.fetch_openrouter_models()

    assert result["status_code"] == 200
    assert result["json"]["data"] == [{"id": "a/b"}]
    assert client.calls[1] is None, "the retry must drop the filter entirely"


# ─────────────────────────────────────────────────────────────────────────────
# Route guard
# ─────────────────────────────────────────────────────────────────────────────

def test_chat_refuses_a_decisions_model_and_names_the_right_route(monkeypatch, ledger):
    _modalities(monkeypatch, {"typesafe/jev-1.13": ["decisions"]})

    resp = TestClient(app).post(
        "/v1/chat",
        json={"model": "typesafe/jev-1.13", "messages": [{"role": "user", "content": "hi"}]},
        headers=HEADERS,
    )

    assert resp.status_code == 400
    assert "/v1/decisions" in resp.json()["error"]["message"]
    assert not ledger, "a request refused before the upstream call must not bill"


def test_chat_allows_an_image_only_model(monkeypatch, ledger):
    """Image models answer on /chat/completions and return message.images."""
    _modalities(monkeypatch, {"black-forest-labs/flux.2-pro": ["image"]})

    async def fake_call(*args, **kwargs):
        return {
            "status_code": 200,
            "json": {
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "images": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}],
                        }
                    }
                ],
                "usage": {
                    "prompt_tokens": 11,
                    "completion_tokens": 3072,
                    "cost": 0.014,
                    "completion_tokens_details": {"image_tokens": 3072},
                },
            },
        }

    monkeypatch.setattr(api_v1, "call_openrouter_chat", fake_call)
    monkeypatch.setattr(api_v1, "validate_attachments", lambda *a, **k: None)
    monkeypatch.setattr(
        api_v1, "_build_messages_with_session", lambda p, pid: ([{"role": "user", "content": "x"}], None)
    )
    monkeypatch.setattr(api_v1, "_store_session_messages", lambda *a, **k: None)

    resp = TestClient(app).post(
        "/v1/chat",
        json={"model": "black-forest-labs/flux.2-pro", "messages": [{"role": "user", "content": "a circle"}]},
        headers=HEADERS,
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["output"]["images"] == [{"url": "data:image/png;base64,AA"}]
    assert ledger[0]["images"] == 1
    assert ledger[0]["image_tokens"] == 3072


def test_unsynced_model_is_not_blocked(monkeypatch):
    """No catalog row means no opinion - never a refusal."""
    _modalities(monkeypatch, {})
    assert core_modalities.check_route("brand/new-model", "/v1/chat") is None


def test_route_for_modalities_prefers_text():
    assert core_modalities.route_for_modalities(["image", "text"]) == "/v1/chat"
    assert core_modalities.route_for_modalities(["decisions"]) == "/v1/decisions"
    assert core_modalities.route_for_modalities(["embeddings"]) == "/v1/embeddings"
    assert core_modalities.route_for_modalities(["unheard-of"]) is None


# ─────────────────────────────────────────────────────────────────────────────
# Decisions
# ─────────────────────────────────────────────────────────────────────────────

DECISIONS_BODY = {
    "model": "typesafe/jev-1.13",
    "state": "User asked whether 17 is prime. Assistant replied: yes.",
    "questions": {
        "correct": {"type": "noul", "instructions": "Is the reply correct?"},
        "quality": {"type": "score", "instructions": "Rate it.", "criteria": ["poor", "ok", "great"]},
    },
}


def test_decisions_maps_answers_usage_and_ledger(monkeypatch, ledger):
    _modalities(monkeypatch, {"typesafe/jev-1.13": ["decisions"]})
    captured = {}

    async def fake_call(model, state, questions, api_key=None):
        captured.update(model=model, state=state, questions=questions)
        return {
            "status_code": 200,
            "json": {
                "model": "typesafe/jev-1.13-20260917",
                "answers": {
                    "correct": {"type": "noul", "noul": 0.99},
                    "quality": {"type": "score", "score": 1.36, "confidence": 0.41},
                },
                # The decisions endpoint spells these input/output, not
                # prompt/completion - the ledger has to read both.
                "usage": {"input_tokens": 300, "output_tokens": 20, "cost": 0.0000126},
                "id": "gen-dec-1",
                "provider": "TypeSafe",
            },
            "headers": {},
        }

    monkeypatch.setattr(api_modalities, "call_openrouter_decisions", fake_call)

    resp = TestClient(app).post("/v1/decisions", json=DECISIONS_BODY, headers=HEADERS)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["answers"]["correct"]["noul"] == 0.99
    assert body["tokens_in"] == 300 and body["tokens_out"] == 20
    assert body["usd_estimate"] == pytest.approx(0.0000126)
    assert body["upstream_provider"] == "TypeSafe"
    # The criteria of a noul question must not be invented.
    assert "criteria" not in captured["questions"]["correct"]
    assert captured["questions"]["quality"]["criteria"] == ["poor", "ok", "great"]
    assert ledger[0]["op"] == "decisions"
    assert ledger[0]["upstream_generation_id"] == "gen-dec-1"


def test_decisions_rejects_an_unknown_question_type(monkeypatch, ledger):
    _modalities(monkeypatch, {"typesafe/jev-1.13": ["decisions"]})
    body = dict(DECISIONS_BODY, questions={"q": {"type": "vibes", "instructions": "hm"}})

    resp = TestClient(app).post("/v1/decisions", json=body, headers=HEADERS)

    assert resp.status_code == 400
    assert "vibes" in resp.json()["error"]["message"]


def test_decisions_requires_criteria_for_choice(monkeypatch, ledger):
    _modalities(monkeypatch, {"typesafe/jev-1.13": ["decisions"]})
    body = dict(DECISIONS_BODY, questions={"q": {"type": "choice", "instructions": "pick"}})

    resp = TestClient(app).post("/v1/decisions", json=body, headers=HEADERS)

    assert resp.status_code == 400
    assert "criteria" in resp.json()["error"]["message"]


def test_decisions_refuses_a_chat_model(monkeypatch, ledger):
    _modalities(monkeypatch, {"openai/gpt-5": ["text"]})
    body = dict(DECISIONS_BODY, model="openai/gpt-5")

    resp = TestClient(app).post("/v1/decisions", json=body, headers=HEADERS)

    assert resp.status_code == 400
    assert "/v1/chat" in resp.json()["error"]["message"]


# ─────────────────────────────────────────────────────────────────────────────
# Rerank
# ─────────────────────────────────────────────────────────────────────────────

def test_rerank_orders_results_and_records_cost(monkeypatch, ledger):
    _modalities(monkeypatch, {"cohere/rerank-4-fast": ["rerank"]})

    async def fake_call(model, query, documents, top_n=None, api_key=None):
        return {
            "status_code": 200,
            "json": {
                "results": [
                    {"index": 0, "relevance_score": 0.9, "document": {"text": "Paris"}},
                    {"index": 2, "relevance_score": 0.002},
                ],
                "usage": {"total_tokens": 56, "cost": 0.0004},
                "id": "gen-rerank-1",
            },
            "headers": {},
        }

    monkeypatch.setattr(api_modalities, "call_openrouter_rerank", fake_call)

    resp = TestClient(app).post(
        "/v1/rerank",
        json={
            "model": "cohere/rerank-4-fast",
            "query": "capital of France",
            "documents": ["Paris", "Bananas", "Berlin"],
        },
        headers=HEADERS,
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [r["index"] for r in body["results"]] == [0, 2]
    assert body["tokens_in"] == 56
    assert body["usd_estimate"] == pytest.approx(0.0004)
    assert ledger[0]["op"] == "rerank"


# ─────────────────────────────────────────────────────────────────────────────
# Audio
# ─────────────────────────────────────────────────────────────────────────────

def test_speech_returns_base64_audio_and_flags_the_estimate(monkeypatch, ledger):
    _modalities(monkeypatch, {"deepgram/flux-tts": ["speech"]})

    async def fake_call(*args, **kwargs):
        return {
            "status_code": 200,
            "content": b"ID3fakeaudio",
            "json": {},
            "headers": {"content-type": "audio/mpeg", "x-generation-id": "gen-tts-1"},
        }

    monkeypatch.setattr(api_modalities, "call_openrouter_speech", fake_call)
    monkeypatch.setattr(api_modalities, "get_model_pricing", lambda mid: {"prompt": "0.000015"})

    resp = TestClient(app).post(
        "/v1/audio/speech",
        json={"model": "deepgram/flux-tts", "input": "hello", "voice": "flux-elise-en"},
        headers=HEADERS,
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["content_type"] == "audio/mpeg"
    assert body["bytes"] == len(b"ID3fakeaudio")
    # No usage block comes back from this endpoint, so the cost is derived and
    # must say so rather than masquerade as an upstream figure.
    assert body["cost_source"] == "estimated"
    assert body["usd_estimate"] == pytest.approx(0.000015 * len("hello"))


def test_transcription_records_billed_seconds(monkeypatch, ledger):
    _modalities(monkeypatch, {"openai/gpt-transcribe": ["transcription"]})

    async def fake_call(*args, **kwargs):
        return {
            "status_code": 200,
            "json": {"text": "The gateway now speaks.", "usage": {"seconds": 2.208, "cost": 0.00000735}},
            "headers": {},
        }

    monkeypatch.setattr(api_modalities, "call_openrouter_transcription", fake_call)

    resp = TestClient(app).post(
        "/v1/audio/transcriptions",
        json={"model": "openai/gpt-transcribe", "audio_base64": "AAAA", "format": "mp3"},
        headers=HEADERS,
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["text"] == "The gateway now speaks."
    assert body["audio_seconds"] == pytest.approx(2.208)
    # Audio bills by the second, so the seconds have to reach the ledger or the
    # cost on that row has no unit behind it.
    assert ledger[0]["audio_sec"] == pytest.approx(2.208)


def test_transcription_strips_a_data_uri_prefix(monkeypatch, ledger):
    _modalities(monkeypatch, {"openai/gpt-transcribe": ["transcription"]})
    seen = {}

    async def fake_call(model, audio_base64, audio_format, **kwargs):
        seen["data"] = audio_base64
        return {"status_code": 200, "json": {"text": "ok", "usage": {}}, "headers": {}}

    monkeypatch.setattr(api_modalities, "call_openrouter_transcription", fake_call)

    TestClient(app).post(
        "/v1/audio/transcriptions",
        json={"model": "openai/gpt-transcribe", "audio_base64": "data:audio/mp3;base64,QUJD", "format": "mp3"},
        headers=HEADERS,
    )

    assert seen["data"] == "QUJD"


# ─────────────────────────────────────────────────────────────────────────────
# Video
# ─────────────────────────────────────────────────────────────────────────────

def test_video_submit_returns_a_job_and_rewrites_content_urls(monkeypatch, ledger):
    _modalities(monkeypatch, {"google/veo-3.1-fast": ["video"]})

    async def fake_create(*args, **kwargs):
        return {
            "status_code": 200,
            "json": {"id": "job123", "status": "pending", "polling_url": "https://openrouter.ai/api/v1/videos/job123"},
            "headers": {},
        }

    monkeypatch.setattr(api_modalities, "create_openrouter_video", fake_create)

    resp = TestClient(app).post(
        "/v1/videos",
        json={"model": "google/veo-3.1-fast", "prompt": "a kite", "duration": 4},
        headers=HEADERS,
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["job_id"] == "job123"
    assert body["status"] == "pending"
    assert body["poll_url"] == "/v1/videos/job123"
    # Submission must not claim a cost it cannot know yet.
    assert body["usd_estimate"] is None


def test_completed_video_bills_once(monkeypatch, ledger):
    """A completed job reports its cost on every poll; only the first may bill."""
    async def fake_get(job_id, api_key=None):
        return {
            "status_code": 200,
            "json": {
                "id": "job123",
                "status": "completed",
                "model": "google/veo-3.1-fast",
                "unsigned_urls": ["https://openrouter.ai/api/v1/videos/job123/content?index=0"],
                "usage": {"cost": 0.25},
            },
            "headers": {},
        }

    monkeypatch.setattr(api_modalities, "get_openrouter_video", fake_get)
    monkeypatch.setattr(api_modalities, "_video_job_model", lambda job_id: None)
    recorded = {"seen": False}

    def fake_recorded(job_id):
        already = recorded["seen"]
        recorded["seen"] = True
        return already

    monkeypatch.setattr(api_modalities, "_video_cost_recorded", fake_recorded)

    client = TestClient(app)
    first = client.get("/v1/videos/job123", headers=HEADERS)
    second = client.get("/v1/videos/job123", headers=HEADERS)

    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["content_urls"] == ["/v1/videos/job123/content?index=0"]
    assert first.json()["usd_estimate"] == pytest.approx(0.25)
    assert len(ledger) == 1, "the second poll must not bill the project again"
    assert ledger[0]["model_id"] == "google/veo-3.1-fast"


def test_completed_video_is_attributed_to_the_submitted_model(monkeypatch, ledger):
    """The poll response omits the model, so the cost would otherwise be billed
    against a placeholder id and per-model video analytics would stay empty."""
    async def fake_get(job_id, api_key=None):
        return {
            "status_code": 200,
            "json": {"id": "job456", "status": "completed", "usage": {"cost": 0.3}},
            "headers": {},
        }

    monkeypatch.setattr(api_modalities, "get_openrouter_video", fake_get)
    monkeypatch.setattr(api_modalities, "_video_cost_recorded", lambda job_id: False)
    monkeypatch.setattr(
        api_modalities, "_video_job_model", lambda job_id: "openrouter/bytedance/seedance-2.0-mini"
    )

    body = TestClient(app).get("/v1/videos/job456", headers=HEADERS).json()

    assert body["model_used"] == "openrouter/bytedance/seedance-2.0-mini"
    assert ledger[0]["model_id"] == "openrouter/bytedance/seedance-2.0-mini"


# ─────────────────────────────────────────────────────────────────────────────
# Error mapping and usage normalization
# ─────────────────────────────────────────────────────────────────────────────

def test_upstream_400_is_passed_through_as_non_retryable():
    status, envelope = upstream_failure(
        "req1",
        provider="openrouter",
        model="typesafe/jev-1.13",
        upstream_status=400,
        upstream_body={"error": {"message": "is a decisions model", "code": 400}},
        attempts=[],
        message="Provider error after retries",
    )

    assert status == 400
    assert envelope["error"]["retryable"] is False
    assert envelope["error"]["message"] == "is a decisions model"
    assert envelope["error"]["type"] == "upstream_rejected"


def test_upstream_500_stays_a_retryable_502():
    status, envelope = upstream_failure(
        "req1",
        provider="openrouter",
        model="a/b",
        upstream_status=500,
        upstream_body={"error": {"message": "boom"}},
        attempts=[],
        message="Provider error after retries",
    )

    assert status == 502
    assert envelope["error"]["retryable"] is True
    assert envelope["error"]["code"] == "provider_error"


def test_normalize_usage_reads_both_token_spellings():
    assert normalize_usage({"input_tokens": 3, "output_tokens": 4})["tokens_in"] == 3
    assert normalize_usage({"input_tokens": 3, "output_tokens": 4})["tokens_out"] == 4
    assert normalize_usage({"prompt_tokens": 1, "completion_tokens": 2})["tokens_in"] == 1


def test_normalize_usage_captures_non_text_units():
    norm = normalize_usage(
        {
            "prompt_tokens": 11,
            "completion_tokens": 3072,
            "completion_tokens_details": {"image_tokens": 3072, "reasoning_tokens": 5},
            "seconds": 2.2,
        }
    )
    assert norm["image_tokens"] == 3072
    assert norm["reasoning_tokens"] == 5
    assert norm["audio_seconds"] == pytest.approx(2.2)


def test_usage_summary_accepts_both_from_spellings(monkeypatch):
    """`from` is a Python keyword, so the handler parameter is `from_` and that
    underscore leaked out as the wire name. FastAPI ignores unknown query
    parameters, so `?from=` silently returned unfiltered history."""
    seen: list = []

    monkeypatch.setattr(
        api_v1, "summary_usage", lambda pid, cols, f, t: seen.append((f, t)) or []
    )

    client = TestClient(app)
    client.get("/v1/usage/summary?group_by=model&from=2026-09-01&to=2026-09-30")
    client.get("/v1/usage/summary?group_by=model&from_=2026-09-02")
    client.get("/v1/usage/summary?group_by=model")

    assert seen == [("2026-09-01", "2026-09-30"), ("2026-09-02", None), (None, None)]


# ─────────────────────────────────────────────────────────────────────────────
# Catalog surface
# ─────────────────────────────────────────────────────────────────────────────

def test_models_list_exposes_modalities_and_endpoint(monkeypatch):
    rows = [
        {
            "model_id": "openrouter/typesafe/jev-1.13",
            "provider": "openrouter",
            "display_name": "TypeSafe: Jev 1.13",
            "canonical_slug": "typesafe/jev-1.13",
            "output_modalities_json": json.dumps(["decisions"]),
            "input_modalities_json": json.dumps(["text"]),
            "architecture_json": json.dumps({"output_modalities": ["decisions"]}),
            "pricing_current_json": "{}",
            "features_json": "{}",
            "status": "active",
        },
        {
            "model_id": "openrouter/openai/gpt-5",
            "provider": "openrouter",
            "display_name": "GPT-5",
            "canonical_slug": "openai/gpt-5",
            "output_modalities_json": json.dumps(["text"]),
            "input_modalities_json": json.dumps(["text"]),
            "architecture_json": json.dumps({"output_modalities": ["text"]}),
            # OpenRouter's real shape: flat keys, per-token, string values.
            "pricing_current_json": json.dumps({"prompt": "0.0000005", "completion": "0.000003"}),
            "features_json": "{}",
            "supported_parameters_json": json.dumps(["tools", "response_format", "reasoning"]),
            "top_provider_json": json.dumps({"max_completion_tokens": 65536}),
            "status": "active",
        },
    ]

    class _Cur:
        def __init__(self, data):
            self.data = data

        def fetchall(self):
            return self.data

    class _FakeDB:
        def execute(self, sql, *args):
            if "model_aliases" in sql:
                return _Cur([])
            return _Cur(rows)

    monkeypatch.setattr(core_db, "DB", _FakeDB())

    client = TestClient(app)
    everything = client.get("/v1/models").json()["models"]
    assert {m["id"] for m in everything} == {
        "openrouter/typesafe/jev-1.13",
        "openrouter/openai/gpt-5",
    }
    jev = next(m for m in everything if "jev" in m["id"])
    assert jev["output_modalities"] == ["decisions"]
    assert jev["endpoint"] == "/v1/decisions"

    filtered = client.get("/v1/models?modality=decisions").json()["models"]
    assert [m["id"] for m in filtered] == ["openrouter/typesafe/jev-1.13"]

    # Capabilities must come from supported_parameters and top_provider.
    # features_json is populated from a `capabilities` key OpenRouter never
    # sends, so keying off it reported false for every model in the catalog.
    gpt5 = next(m for m in everything if "gpt-5" in m["id"])
    assert gpt5["capabilities"]["supports_tools"] is True
    assert gpt5["capabilities"]["supports_json_mode"] is True
    assert gpt5["capabilities"]["max_output_tokens"] == 65536


def test_models_list_reads_openrouter_flat_pricing(monkeypatch):
    """Prices are flat and per-token upstream; reading them as nested records
    made every model in this listing report exactly 0.0."""
    rows = [
        {
            "model_id": "openrouter/openai/gpt-5",
            "provider": "openrouter",
            "display_name": "GPT-5",
            "canonical_slug": "openai/gpt-5",
            "output_modalities_json": json.dumps(["text"]),
            "input_modalities_json": json.dumps(["text"]),
            "architecture_json": "{}",
            "pricing_current_json": json.dumps({"prompt": "0.0000005", "completion": "0.000003"}),
            "features_json": "{}",
            "status": "active",
        }
    ]

    class _Cur:
        def __init__(self, data):
            self.data = data

        def fetchall(self):
            return self.data

    class _FakeDB:
        def execute(self, sql, *args):
            return _Cur([] if "model_aliases" in sql else rows)

    monkeypatch.setattr(core_db, "DB", _FakeDB())

    model = TestClient(app).get("/v1/models").json()["models"][0]
    assert model["pricing"]["input_per_token"] == pytest.approx(0.0000005)
    assert model["pricing"]["input_per_1k_tokens"] == pytest.approx(0.0005)
    assert model["pricing"]["output_per_1k_tokens"] == pytest.approx(0.003)
