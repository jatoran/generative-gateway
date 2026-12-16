from typing import Any, Dict, List, Optional, Union
from pydantic import BaseModel, Field, ConfigDict


# ─────────────────────────────────────────────────────────────────────────────
# Content Part Types (Phase 2.2 - File Attachments)
# ─────────────────────────────────────────────────────────────────────────────

class TextPart(BaseModel):
    """Text content part."""
    type: str = Field(default="text", description="Content type identifier.")
    text: str = Field(description="Text content.")


class ImageUrl(BaseModel):
    """Image URL specification."""
    url: str = Field(description="Image URL or data URI (data:image/png;base64,...).")


class ImagePart(BaseModel):
    """Image content part for vision models."""
    type: str = Field(default="image_url", description="Content type identifier.")
    image_url: ImageUrl = Field(description="Image URL specification.")


class FileData(BaseModel):
    """File data specification."""
    filename: str = Field(description="Original filename.")
    file_data: str = Field(description="File data URI (data:application/pdf;base64,...).")


class FilePart(BaseModel):
    """File content part for models with native file support."""
    type: str = Field(default="file", description="Content type identifier.")
    file: FileData = Field(description="File data specification.")


class InputAudio(BaseModel):
    """Audio data specification for audio input."""
    data: str = Field(description="Base64-encoded audio data (without data URI prefix).")
    format: str = Field(description="Audio format: wav, mp3, ogg, flac, m4a, aac, pcm16, pcm24.")


class AudioPart(BaseModel):
    """Audio content part for models with audio input support."""
    type: str = Field(default="input_audio", description="Content type identifier.")
    input_audio: InputAudio = Field(description="Audio data specification.")


# Union type for content parts
ContentPart = Union[TextPart, ImagePart, FilePart, AudioPart, Dict[str, Any]]


class ChatMessage(BaseModel):
    """A single chat message in the conversation transcript."""

    role: str = Field(description="Role of the speaker: typically 'user', 'assistant', or 'system'.")
    content: Union[str, List[ContentPart]] = Field(
        description="Message content. Can be a string or array of content parts (text, images, files)."
    )


class JsonSchema(BaseModel):
    """JSON Schema definition for structured output."""

    name: str = Field(description="Name identifier for the schema.")
    strict: Optional[bool] = Field(default=True, description="When true, model is constrained to follow the schema exactly.")
    schema_: Dict[str, Any] = Field(alias="schema", description="JSON Schema definition.")

    model_config = ConfigDict(populate_by_name=True)


class ResponseFormat(BaseModel):
    """Response format specification for structured outputs."""

    type: str = Field(default="json_schema", description="Format type. Currently only 'json_schema' is supported.")
    json_schema: Optional[JsonSchema] = Field(default=None, description="JSON schema definition when type is 'json_schema'.")


class ChatRequest(BaseModel):
    """Request payload for chat-style completions with optional routing and tools."""

    provider: Optional[str] = Field(
        default="openrouter",
        description="Upstream provider to route to. Default: 'openrouter'.",
    )
    model: Optional[str] = Field(
        default="auto",
        description="Model identifier or 'auto' for dynamic selection.",
    )
    messages: List[ChatMessage] = Field(
        description="Ordered list of chat messages forming the conversation context.",
    )
    tools: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Optional tool/function definitions (OpenAI-style) available to the model.",
    )
    tool_choice: Optional[Union[str, Dict[str, Any]]] = Field(
        default=None,
        description="Optional tool selection strategy: 'auto', 'none', or {type: 'function', function: {name: 'tool_name'}} to force a specific tool.",
    )
    temperature: Optional[float] = Field(
        default=0.2,
        ge=0.0,
        le=2.0,
        description="Sampling temperature. Higher values produce more diverse output.",
    )
    max_output_tokens: Optional[int] = Field(
        default=None,
        ge=1,
        description=(
            "Upper bound on tokens generated in the response. Omit to use the "
            "model's own maximum; reasoning tokens are drawn from this same "
            "budget, so pin it only when a smaller answer is wanted."
        ),
    )
    json_mode: Optional[bool] = Field(
        default=False,
        description="When true, enforces valid JSON output from the model.",
    )
    routing: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Routing policy hints: e.g. {'allow': [...], 'max_hops': 1, 'hedge_after_ms': 0}.",
    )
    stream: Optional[bool] = Field(
        default=False,
        description="When true, streams Server-Sent Events (SSE) tokens instead of a single response.",
    )
    tags: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Optional arbitrary tags for analytics/usage attribution.",
    )
    dry_run: Optional[bool] = Field(
        default=False,
        description="When true, estimates tokens and cost without calling upstream.",
    )
    web_search: Optional[bool] = Field(
        default=False,
        description="When true, enables web search grounding via OpenRouter's :online feature.",
    )
    system_prompt: Optional[str] = Field(
        default=None,
        description="Optional system prompt to prepend to the conversation.",
    )
    session_id: Optional[str] = Field(
        default=None,
        description="Optional session ID for conversation continuity. If provided, loads existing messages. If not, creates new session.",
    )
    response_format: Optional[ResponseFormat] = Field(
        default=None,
        description="Optional response format for structured outputs. When provided, model output is constrained to match the JSON schema.",
    )
    thinking: Optional[Dict[str, Any]] = Field(
        default=None,
        description="""Extended reasoning configuration. Unified interface for all thinking/reasoning models:
        
        Options (pick one):
        - {"enabled": true} - Enable reasoning with defaults
        - {"effort": "high"} - Control reasoning depth: xhigh/high/medium/low/minimal/none
        - {"budget_tokens": 10000} - Max tokens for reasoning
        
        Model-specific handling (automatic):
        - DeepSeek: Uses :thinking model suffix
        - Claude: Uses budget_tokens (effort mapped to token budget)
        - Gemini 3, OpenAI o-series, Grok: Uses effort levels via reasoning param
        
        Query /v1/models/{id}/capabilities to check reasoning support for a model.""",
    )
    modalities: Optional[List[str]] = Field(
        default=None,
        description="Output modalities to request. Use ['text', 'image'] for image generation models.",
    )

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "provider": "openrouter",
                    "model": "openai/gpt-4o",
                    "messages": [
                        {"role": "user", "content": "What's the latest news in AI?"},
                    ],
                    "temperature": 0.2,
                    "max_output_tokens": 256,
                    "stream": False,
                    "web_search": True,
                    "system_prompt": "You are a helpful assistant.",
                }
            ]
        }
    )


class ChatResponse(BaseModel):
    """Response for chat completion requests."""

    request_id: str = Field(description="Server-generated request correlation ID.")
    provider: str = Field(description="Resolved upstream provider used for the call.")
    model_used: str = Field(description="Resolved model identifier used for the call.")
    output: Dict[str, Any] = Field(
        description=(
            "Assistant message payload (role, content, reasoning, finish_reason, "
            "optional tool calls and images). 'content' is always a string and may "
            "be empty when the model produced no visible text - check 'truncated'."
        )
    )
    annotations: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description="Web search citations when web_search=true. Array of url_citation objects.",
    )
    web_search_cost: Optional[float] = Field(
        default=None,
        description="Additional cost incurred for web search, if applicable.",
    )
    tokens_in: int = Field(description="Estimated input tokens for the request context.")
    tokens_out: int = Field(description="Estimated output tokens generated.")
    usd_estimate: float = Field(description="Estimated USD cost for the call.")
    latency_ms: int = Field(description="End-to-end latency in milliseconds.")
    routing: List[Dict[str, Any]] = Field(description="Routing attempts and outcomes, if applicable.")
    truncated: bool | None = Field(default=None, description="True if the response was cut short rather than completed.")
    truncation_reason: str | None = Field(
        default=None,
        description=(
            "Why the response was cut short: 'reasoning_budget_exhausted' (the "
            "reasoning phase consumed the whole output budget, so content is empty "
            "- retry with a larger max_output_tokens), 'max_output_tokens' (hit the "
            "requested cap mid-answer), 'content_filter', 'max_tokens_out' (gateway "
            "ceiling), or 'max_response_bytes'."
        ),
    )
    estimates: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Present when dry_run=true: token and cost estimates.",
    )
    dry_run: Optional[bool] = Field(default=None, description="True if this response was generated in dry-run mode.")
    session_id: Optional[str] = Field(
        default=None,
        description="Session ID for this conversation. Use in subsequent requests to continue.",
    )


class CompleteRequest(BaseModel):
    """Request payload for legacy text completion over a single prompt."""

    provider: Optional[str] = Field(default="openrouter", description="Upstream provider.")
    model: Optional[str] = Field(default="auto", description="Model identifier or 'auto'.")
    prompt: str = Field(description="Text prompt to complete.")
    temperature: Optional[float] = Field(default=0.2, ge=0.0, le=2.0, description="Sampling temperature.")
    max_output_tokens: Optional[int] = Field(
        default=None,
        ge=1,
        description="Max generated tokens. Omit to use the model's own maximum.",
    )
    tags: Optional[Dict[str, Any]] = Field(default=None, description="Optional analytics tags.")

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "provider": "openrouter",
                    "model": "auto",
                    "prompt": "Write a haiku about the moon.",
                    "temperature": 0.3,
                    "max_output_tokens": 100,
                }
            ]
        }
    )


class CompleteResponse(BaseModel):
    """Response for text completion requests."""

    request_id: str = Field(description="Server-generated request correlation ID.")
    provider: str = Field(description="Resolved upstream provider used for the call.")
    model_used: str = Field(description="Resolved model identifier used for the call.")
    output_text: str = Field(description="Generated text response.")
    tokens_in: int = Field(description="Estimated input tokens.")
    tokens_out: int = Field(description="Estimated output tokens.")
    usd_estimate: float = Field(description="Estimated USD cost.")
    latency_ms: int = Field(description="End-to-end latency (ms).")
    routing: List[Dict[str, Any]] = Field(description="Routing attempts/outcomes, if any.")
    truncated: bool | None = Field(default=None, description="True if the response was cut short rather than completed.")
    truncation_reason: str | None = Field(
        default=None,
        description=(
            "Why the response was cut short: 'reasoning_budget_exhausted', "
            "'max_output_tokens', 'content_filter', 'max_tokens_out', or "
            "'max_response_bytes'."
        ),
    )


class EmbeddingsRequest(BaseModel):
    """Request payload for generating vector embeddings for texts."""

    provider: Optional[str] = Field(default="openrouter", description="Upstream provider.")
    model: Optional[str] = Field(default="auto", description="Embedding model identifier or 'auto'.")
    input: List[str] = Field(description="List of input strings to embed.")
    tags: Optional[Dict[str, Any]] = Field(default=None, description="Optional analytics tags.")

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {"provider": "openrouter", "model": "auto", "input": ["alpha", "beta"]}
            ]
        }
    )


class EmbeddingsResponse(BaseModel):
    """Embedding vectors and metadata."""

    vectors: List[List[float]] = Field(description="List of embedding vectors, one per input text.")
    model_used: str = Field(description="Resolved embedding model identifier.")
    usd_estimate: float = Field(description="Estimated USD cost for the embedding call.")


class EstimateRequest(BaseModel):
    """Estimate cost for a hypothetical request without executing it."""

    provider: Optional[str] = Field(default="openrouter", description="Upstream provider.")
    model: Optional[str] = Field(default="auto", description="Model identifier.")
    input_tokens: int = Field(default=0, ge=0, description="Projected input tokens.")
    output_tokens: int = Field(default=0, ge=0, description="Projected output tokens.")

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "provider": "openrouter",
                    "model": "openrouter/openai/gpt-4.1-mini",
                    "input_tokens": 1000,
                    "output_tokens": 1000,
                }
            ]
        }
    )


class EstimateResponse(BaseModel):
    """Estimated token usage and cost for a proposed call."""

    provider: str = Field(description="Provider used for pricing lookup.")
    model: str = Field(description="Model used for pricing lookup.")
    tokens_in: int = Field(description="Input tokens used in estimation.")
    tokens_out: int = Field(description="Output tokens used in estimation.")
    usd_estimate: float = Field(description="Estimated USD cost given tokens and pricing table.")


# ─────────────────────────────────────────────────────────────────────────────
# Non-chat modality families
#
# Each of these mirrors one upstream endpoint that `/chat/completions` cannot
# serve. The gateway keeps its own envelope (request_id, usd_estimate, routing)
# around the upstream payload so every family lands in the same ledger and the
# same analytics as a chat call.
# ─────────────────────────────────────────────────────────────────────────────

class DecisionQuestion(BaseModel):
    """One typed question for a decisions model.

    `type` selects the answer shape:
      - `noul`   -> `{"noul": <P(true) as a float 0..1>}`. Takes instructions only.
      - `choice` -> `{"choice": <key>, "probabilities": {...}, "confidence": n}`.
                    `criteria` is a `{key: description}` record of the options.
      - `score`  -> `{"score": n, "legend": {...}, "probabilities": {...}}`.
                    `criteria` is an ordered list of scale labels, low to high.
    """

    type: str = Field(description="Question type: 'noul', 'choice', or 'score'.")
    instructions: Union[str, Dict[str, Any], List[Any]] = Field(
        description="What to decide. A string for a single instruction, or a structured form."
    )
    criteria: Optional[Union[Dict[str, Any], List[Any]]] = Field(
        default=None,
        description=(
            "Required for 'choice' (a {key: description} record of options) and for "
            "'score' (an ordered list of scale labels). Omitted for 'noul'."
        ),
    )


class DecisionRequest(BaseModel):
    """Request payload for a structured-decision model."""

    provider: Optional[str] = Field(default="openrouter", description="Upstream provider.")
    model: str = Field(description="Decisions model identifier, e.g. 'typesafe/jev-1.13'.")
    state: Union[str, Dict[str, Any], List[Any]] = Field(
        description="The context being judged: free text, a record, or a list of items."
    )
    questions: Dict[str, DecisionQuestion] = Field(
        description="Answer key -> question. The same keys come back in 'answers'."
    )
    tags: Optional[Dict[str, Any]] = Field(default=None, description="Optional analytics tags.")

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "model": "typesafe/jev-1.13",
                    "state": "User asked whether 17 is prime. Assistant replied: yes.",
                    "questions": {
                        "correct": {
                            "type": "noul",
                            "instructions": "Is the assistant's reply factually correct?",
                        },
                        "quality": {
                            "type": "score",
                            "instructions": "Rate the reply.",
                            "criteria": ["poor", "ok", "great"],
                        },
                    },
                }
            ]
        }
    )


class DecisionResponse(BaseModel):
    """Typed answers from a decisions model."""

    request_id: str = Field(description="Server-generated request correlation ID.")
    provider: str = Field(description="Resolved upstream provider used for the call.")
    model_used: str = Field(description="Resolved model identifier used for the call.")
    answers: Dict[str, Any] = Field(
        description="One entry per requested question key, shaped by that question's type."
    )
    tokens_in: int = Field(description="Input tokens reported upstream.")
    tokens_out: int = Field(description="Output tokens reported upstream.")
    usd_estimate: float = Field(description="Cost in USD as reported upstream.")
    latency_ms: int = Field(description="End-to-end latency (ms).")
    routing: List[Dict[str, Any]] = Field(description="Routing attempts and outcomes.")
    upstream_provider: Optional[str] = Field(
        default=None, description="Upstream vendor that served the call."
    )


class RerankRequest(BaseModel):
    """Request payload for reranking documents against a query."""

    provider: Optional[str] = Field(default="openrouter", description="Upstream provider.")
    model: str = Field(description="Rerank model identifier, e.g. 'cohere/rerank-4-fast'.")
    query: str = Field(description="The query documents are scored against.")
    documents: List[Union[str, Dict[str, Any]]] = Field(
        description="Documents to score. Plain strings, or provider-specific records."
    )
    top_n: Optional[int] = Field(
        default=None, ge=1, description="Return only the top N results. Omit for all."
    )
    tags: Optional[Dict[str, Any]] = Field(default=None, description="Optional analytics tags.")


class RerankResult(BaseModel):
    """One scored document, in descending relevance order."""

    index: int = Field(description="Position of this document in the request's 'documents' list.")
    relevance_score: float = Field(description="Relevance score; comparable only within one response.")
    document: Optional[Dict[str, Any]] = Field(default=None, description="Echoed document, when returned.")


class RerankResponse(BaseModel):
    """Reranked documents and cost."""

    request_id: str = Field(description="Server-generated request correlation ID.")
    provider: str = Field(description="Resolved upstream provider used for the call.")
    model_used: str = Field(description="Resolved model identifier used for the call.")
    results: List[RerankResult] = Field(description="Documents ordered most relevant first.")
    tokens_in: int = Field(description="Tokens billed for the call.")
    usd_estimate: float = Field(description="Cost in USD as reported upstream.")
    latency_ms: int = Field(description="End-to-end latency (ms).")
    routing: List[Dict[str, Any]] = Field(description="Routing attempts and outcomes.")


class SpeechRequest(BaseModel):
    """Request payload for text-to-speech synthesis."""

    provider: Optional[str] = Field(default="openrouter", description="Upstream provider.")
    model: str = Field(description="TTS model identifier, e.g. 'deepgram/flux-tts'.")
    input: str = Field(description="Text to synthesize.")
    voice: Optional[str] = Field(
        default=None,
        description=(
            "Voice identifier. Provider-specific and usually required: a provider that "
            "has no default voice rejects the call without it, and names the voices it "
            "accepts in the error."
        ),
    )
    response_format: Optional[str] = Field(
        default="mp3", description="Audio container: 'mp3' or 'pcm'. Upstream defaults to 'pcm'."
    )
    speed: Optional[float] = Field(default=None, gt=0, description="Playback speed multiplier.")
    tags: Optional[Dict[str, Any]] = Field(default=None, description="Optional analytics tags.")


class SpeechResponse(BaseModel):
    """Synthesized audio, returned base64-encoded.

    Base64 rather than raw bytes so the response carries the gateway's cost and
    correlation fields alongside the audio; a caller that wants the bytes
    decodes `audio_base64`.
    """

    request_id: str = Field(description="Server-generated request correlation ID.")
    provider: str = Field(description="Resolved upstream provider used for the call.")
    model_used: str = Field(description="Resolved model identifier used for the call.")
    audio_base64: str = Field(description="Base64-encoded audio payload.")
    content_type: str = Field(description="MIME type of the decoded audio, e.g. 'audio/mpeg'.")
    bytes: int = Field(description="Decoded audio size in bytes.")
    usd_estimate: float = Field(
        description=(
            "Estimated cost. Speech responses carry no usage block upstream, so this is "
            "derived from the catalog price and the input length - see cost_source."
        )
    )
    cost_source: str = Field(
        description="'upstream' when the provider reported a cost, 'estimated' when derived locally."
    )
    latency_ms: int = Field(description="End-to-end latency (ms).")
    routing: List[Dict[str, Any]] = Field(description="Routing attempts and outcomes.")


class TranscriptionRequest(BaseModel):
    """Request payload for speech-to-text transcription."""

    provider: Optional[str] = Field(default="openrouter", description="Upstream provider.")
    model: str = Field(description="ASR model identifier, e.g. 'openai/whisper-1'.")
    audio_base64: str = Field(description="Base64-encoded audio, without a data URI prefix.")
    format: str = Field(description="Audio container: 'mp3', 'wav', 'ogg', 'flac', 'm4a'.")
    language: Optional[str] = Field(default=None, description="ISO language hint, e.g. 'en'.")
    prompt: Optional[str] = Field(default=None, description="Optional decoding hint.")
    tags: Optional[Dict[str, Any]] = Field(default=None, description="Optional analytics tags.")


class TranscriptionResponse(BaseModel):
    """Transcribed text and cost."""

    request_id: str = Field(description="Server-generated request correlation ID.")
    provider: str = Field(description="Resolved upstream provider used for the call.")
    model_used: str = Field(description="Resolved model identifier used for the call.")
    text: str = Field(description="Transcribed text.")
    audio_seconds: float = Field(description="Audio duration billed, in seconds.")
    usd_estimate: float = Field(description="Cost in USD as reported upstream.")
    latency_ms: int = Field(description="End-to-end latency (ms).")
    routing: List[Dict[str, Any]] = Field(description="Routing attempts and outcomes.")


class ImageRequest(BaseModel):
    """Request payload for a dedicated image-generation model."""

    provider: Optional[str] = Field(default="openrouter", description="Upstream provider.")
    model: str = Field(description="Image model identifier, e.g. 'black-forest-labs/flux.2-pro'.")
    prompt: str = Field(description="Image description.")
    n: Optional[int] = Field(default=None, ge=1, description="Number of images to generate.")
    size: Optional[str] = Field(default=None, description="Image size, e.g. '1024x1024'.")
    quality: Optional[str] = Field(default=None, description="Provider-specific quality tier.")
    response_format: Optional[str] = Field(
        default=None, description="'url' or 'b64_json', where the provider supports both."
    )
    extra: Optional[Dict[str, Any]] = Field(
        default=None, description="Provider-specific options passed through unmodified."
    )
    tags: Optional[Dict[str, Any]] = Field(default=None, description="Optional analytics tags.")


class ImageResponse(BaseModel):
    """Generated images and cost."""

    request_id: str = Field(description="Server-generated request correlation ID.")
    provider: str = Field(description="Resolved upstream provider used for the call.")
    model_used: str = Field(description="Resolved model identifier used for the call.")
    images: List[Dict[str, Any]] = Field(
        description="Generated images as {'url': ...} or {'b64_json': ...} entries."
    )
    usd_estimate: float = Field(description="Cost in USD as reported upstream.")
    latency_ms: int = Field(description="End-to-end latency (ms).")
    routing: List[Dict[str, Any]] = Field(description="Routing attempts and outcomes.")


class VideoRequest(BaseModel):
    """Request payload to submit a video-generation job."""

    provider: Optional[str] = Field(default="openrouter", description="Upstream provider.")
    model: str = Field(description="Video model identifier, e.g. 'google/veo-3.1-fast'.")
    prompt: str = Field(description="Video description.")
    duration: Optional[int] = Field(default=None, ge=1, description="Duration in seconds.")
    resolution: Optional[str] = Field(default=None, description="e.g. '720p', '1080p'.")
    aspect_ratio: Optional[str] = Field(default=None, description="e.g. '16:9', '9:16', '1:1'.")
    size: Optional[str] = Field(default=None, description="Explicit WIDTHxHEIGHT.")
    seed: Optional[int] = Field(default=None, description="Deterministic seed, where supported.")
    generate_audio: Optional[bool] = Field(default=None, description="Generate an audio track.")
    frame_images: Optional[List[Any]] = Field(default=None, description="Frames for image-to-video.")
    input_references: Optional[List[Any]] = Field(
        default=None, description="Reference content for reference-guided generation."
    )
    extra: Optional[Dict[str, Any]] = Field(
        default=None, description="Provider-specific options passed through unmodified."
    )
    tags: Optional[Dict[str, Any]] = Field(default=None, description="Optional analytics tags.")


class VideoJob(BaseModel):
    """A video-generation job.

    Video generation is asynchronous: submitting returns a job in 'pending', and
    the result is only available once polling reports 'completed'. The gateway
    does not poll on the caller's behalf - a generation runs for minutes.
    """

    request_id: str = Field(description="Server-generated request correlation ID.")
    provider: str = Field(description="Resolved upstream provider used for the call.")
    model_used: Optional[str] = Field(default=None, description="Resolved model identifier.")
    job_id: str = Field(description="Upstream job identifier; poll with it.")
    status: str = Field(
        description="'pending', 'in_progress', 'completed', 'failed', 'cancelled', or 'expired'."
    )
    poll_url: str = Field(description="Gateway URL to poll for this job.")
    content_urls: Optional[List[str]] = Field(
        default=None, description="Gateway download URLs, present once status is 'completed'."
    )
    usd_estimate: Optional[float] = Field(
        default=None, description="Cost in USD, reported upstream once the job finishes."
    )
    error: Optional[Dict[str, Any]] = Field(default=None, description="Failure detail, when failed.")
    latency_ms: int = Field(description="Latency of this gateway call (ms), not of the generation.")


# ─────────────────────────────────────────────────────────────────────────────
# Session Models (Phase 1.4)
# ─────────────────────────────────────────────────────────────────────────────

class SessionMessage(BaseModel):
    """A message within a conversation session."""

    id: int = Field(description="Unique message ID.")
    role: str = Field(description="Role of the speaker: 'user', 'assistant', or 'system'.")
    content: str = Field(description="Message content.")
    reasoning: Optional[str] = Field(default=None, description="Model reasoning (if available).")
    annotations: Optional[List[Dict[str, Any]]] = Field(default=None, description="Web search citations.")
    images: Optional[List[Dict[str, Any]]] = Field(default=None, description="Generated images (for image generation models).")
    created_at: str = Field(description="ISO timestamp when the message was created.")


class SessionInfo(BaseModel):
    """Summary of a conversation session."""

    session_id: str = Field(description="Unique session identifier.")
    project_id: str = Field(description="Project that owns this session.")
    model_id: Optional[str] = Field(default=None, description="Model used in this session.")
    system_prompt: Optional[str] = Field(default=None, description="System prompt for this session.")
    created_at: str = Field(description="ISO timestamp when the session was created.")
    updated_at: str = Field(description="ISO timestamp when the session was last updated.")
    message_count: int = Field(description="Number of messages in this session.")


class SessionDetail(BaseModel):
    """Full details of a conversation session including messages."""

    session_id: str = Field(description="Unique session identifier.")
    project_id: str = Field(description="Project that owns this session.")
    model_id: Optional[str] = Field(default=None, description="Model used in this session.")
    system_prompt: Optional[str] = Field(default=None, description="System prompt for this session.")
    created_at: str = Field(description="ISO timestamp when the session was created.")
    updated_at: str = Field(description="ISO timestamp when the session was last updated.")
    messages: List[SessionMessage] = Field(description="All messages in this session.")
