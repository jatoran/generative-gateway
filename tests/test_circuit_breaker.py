"""The circuit breaker must distinguish a bad request from an unhealthy model.

_CIRCUIT is process-global and shared by every project on the box, so counting
non-retryable 4xx as model failures let any one consumer take a model offline for
all the others. A malformed json_schema is evidence about the request, not the
model.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import apps.backend.gateway.core.routing as routing


def _reset(provider="openrouter", model="m"):
    routing._CIRCUIT.pop(routing._key(provider, model), None)


def test_non_retryable_4xx_does_not_open_the_breaker():
    _reset()
    for _ in range(5):
        routing.record_failure("openrouter", "m", 400)
    assert routing.can_attempt("openrouter", "m")
    assert routing.circuit_state("openrouter", "m") == {"fails": 0, "open": False}


def test_server_errors_still_open_the_breaker():
    _reset()
    for _ in range(3):
        routing.record_failure("openrouter", "m", 503)
    assert not routing.can_attempt("openrouter", "m")
    assert routing.circuit_state("openrouter", "m")["open"]


def test_transport_failures_count():
    _reset()
    for _ in range(3):
        routing.record_failure("openrouter", "m", routing.TRANSPORT_FAILURE_STATUS)
    assert not routing.can_attempt("openrouter", "m")


def test_success_clears_accumulated_failures():
    """Without this, `fails` only ratcheted upward: three failures spread over a
    week would open the breaker on an otherwise healthy model."""
    _reset()
    routing.record_failure("openrouter", "m", 500)
    routing.record_failure("openrouter", "m", 500)
    assert routing.circuit_state("openrouter", "m")["fails"] == 2
    routing.record_success("openrouter", "m")
    assert routing.circuit_state("openrouter", "m")["fails"] == 0
    routing.record_failure("openrouter", "m", 500)
    assert routing.can_attempt("openrouter", "m"), "one failure after a success must not open it"


def test_statusless_callers_keep_the_old_unconditional_behavior():
    _reset()
    for _ in range(3):
        routing.record_failure("openrouter", "m")
    assert not routing.can_attempt("openrouter", "m")
