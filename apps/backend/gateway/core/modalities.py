"""Which gateway route can serve a model, derived from its output modality.

OpenRouter does not serve every model from `/chat/completions`. A model whose
output modality is `decisions`, `embeddings`, `rerank`, `speech`,
`transcription`, or `video` lives behind its own upstream endpoint and rejects a
chat request outright. The gateway mirrors that split with one route per family,
and this module is the single place that maps between the two so a modality
never has to be special-cased twice.

Invariants:
  - Every modality OpenRouter can report appears in `MODALITY_ROUTES`. An
    unknown modality resolves to no route rather than to chat, so a modality
    added upstream surfaces as an explicit "unsupported" rather than as a
    confusing upstream 400 relayed through the chat path.
  - `text` and `image` both resolve to `/v1/chat`: image-output models accept
    `/chat/completions` and return their result in `message.images`, which is
    the path the gateway already normalizes.
"""

from typing import Dict, List, Optional

from .db import get_model_output_modalities


# modality -> (gateway route, human label). Order of preference matters for
# multi-modality models: the first match in MODALITY_PREFERENCE wins.
MODALITY_ROUTES: Dict[str, str] = {
    "text": "/v1/chat",
    "image": "/v1/chat",
    "decisions": "/v1/decisions",
    "embeddings": "/v1/embeddings",
    "rerank": "/v1/rerank",
    "speech": "/v1/audio/speech",
    "transcription": "/v1/audio/transcriptions",
    "video": "/v1/videos",
}

# A model that can emit text is usable from chat even when it can also emit
# something else, so text wins; image second for the same reason.
MODALITY_PREFERENCE: List[str] = [
    "text",
    "image",
    "decisions",
    "embeddings",
    "rerank",
    "speech",
    "transcription",
    "video",
]

# Which modalities each route can actually serve.
ROUTE_MODALITIES: Dict[str, set] = {}
for _modality, _route in MODALITY_ROUTES.items():
    ROUTE_MODALITIES.setdefault(_route, set()).add(_modality)


def route_for_modalities(modalities: List[str]) -> Optional[str]:
    """The gateway route that serves a model with these output modalities."""
    for candidate in MODALITY_PREFERENCE:
        if candidate in modalities:
            return MODALITY_ROUTES[candidate]
    return None


def route_for_model(model_id: str) -> Optional[str]:
    """The gateway route that serves this model, or None if unknown.

    None means the catalog has no modality information for the model - either it
    has never been synced or OpenRouter reported a modality this gateway does
    not know. Callers must treat None as "no opinion" and proceed, because
    refusing a call the catalog simply has not seen yet would break every
    just-launched model until the next sync.
    """
    modalities = get_model_output_modalities(model_id)
    if not modalities:
        return None
    return route_for_modalities(modalities)


def check_route(model_id: str, route: str) -> Optional[Dict[str, object]]:
    """Validate that `model_id` belongs on `route`.

    Returns None when the call may proceed, or a detail dict describing the
    mismatch. The dict is shaped for an error envelope: it names the modality
    that caused the mismatch and the route that would work, so the caller is
    told where to go rather than being handed a relayed upstream 400.
    """
    modalities = get_model_output_modalities(model_id)
    if not modalities:
        return None
    served = ROUTE_MODALITIES.get(route, set())
    if served & set(modalities):
        return None
    correct = route_for_modalities(modalities)
    return {
        "model": model_id,
        "output_modalities": modalities,
        "requested_route": route,
        "correct_route": correct,
        "message": (
            f"Model {model_id} emits {'/'.join(modalities)}, which {route} cannot serve. "
            + (f"Use {correct} instead." if correct else "No gateway route serves that modality.")
        ),
    }
