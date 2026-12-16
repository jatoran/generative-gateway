import os
import time
from typing import Any, Dict, Tuple

from .config import provider_limits

try:
    import redis  # type: ignore
except Exception:  # pragma: no cover
    redis = None


_RATE_STATE: Dict[str, Dict[str, Any]] = {}
_REDIS = None


def _get_redis():
    global _REDIS
    if _REDIS is not None:
        return _REDIS
    url = os.getenv("REDIS_URL")
    if url and redis:
        _REDIS = redis.from_url(url)
    else:
        _REDIS = None
    return _REDIS


def _incr_bucket(key: str, window: int, limit: int) -> int:
    r = _get_redis()
    if not r:
        st = _RATE_STATE.setdefault(key, {"window": window, "count": 0})
        if st["window"] != window:
            st["window"] = window
            st["count"] = 0
        st["count"] += 1
        return st["count"]
    pipe = r.pipeline()
    pipe.incr(key)
    pipe.expireat(key, (window + 1) * 60)
    val, _ = pipe.execute()
    return int(val)


def check_rate_limit(project_id: str, provider: str = "openrouter") -> Tuple[bool, int, int]:
    limits = provider_limits(provider)
    rpm = int(limits.get("rpm", 600))
    now = int(time.time())
    current_window = now // 60
    key = f"rate:{project_id}:{provider}:{current_window}"
    count = _incr_bucket(key, current_window, rpm)
    remaining = max(0, rpm - count)
    reset_sec = ((int(time.time()) // 60) + 1) * 60
    if count > rpm:
        return False, remaining, reset_sec
    return True, remaining, reset_sec
