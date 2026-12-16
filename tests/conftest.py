"""Keep the test suite offline and off any real data.

The app reads its settings when it is imported, so they are fixed here, before
pytest imports a test module. Without this, a `.env` holding a real key and
database would be picked up by the tests.

Set GATEWAY_LIVE_TESTS=1 to keep your `.env` and key and to run the one test
that makes a real, billed call to OpenRouter.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_scratch = tempfile.mkdtemp(prefix="gateway-tests-")
os.environ["DB_URL"] = ":memory:"
os.environ["GATEWAY_LOG_DIR"] = _scratch
os.environ.pop("REDIS_URL", None)
os.environ.pop("OTEL_EXPORTER_OTLP_ENDPOINT", None)

if os.environ.get("GATEWAY_LIVE_TESTS") != "1":
    os.environ["ENV_FILE"] = os.path.join(_scratch, "no-env-file")
    os.environ["GATEWAY_PROVIDER_MODE"] = "mock"
    for name in [n for n in os.environ if n.startswith("OPENROUTER_")]:
        del os.environ[name]
