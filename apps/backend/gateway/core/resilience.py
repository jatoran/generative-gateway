import asyncio
import random
from typing import Any, Awaitable, Callable, Dict, Tuple


async def retry_with_backoff(
    call: Callable[[], Awaitable[Tuple[int, Dict[str, Any]]]],
    *,
    max_attempts: int = 3,
    base_delay: float = 0.2,
    jitter: float = 0.1,
    # 599 is the gateway's synthetic status for a transport-level failure
    # (timeout, connection reset). Those are exactly the failures worth
    # retrying, and before they were mapped to a status they escaped as
    # exceptions that bypassed this loop entirely.
    retry_statuses: tuple = (408, 409, 423, 425, 429, 500, 502, 503, 504, 599),
) -> Tuple[int, Dict[str, Any]]:
    attempt = 0
    last_status = 0
    last_data: Dict[str, Any] = {}
    while attempt < max_attempts:
        attempt += 1
        status, data = await call()
        last_status, last_data = status, data
        if status < 400 or status not in retry_statuses:
            return status, data
        await asyncio.sleep(base_delay * (2 ** (attempt - 1)) + random.uniform(0, jitter))
    return last_status, last_data


async def hedged_call(
    call_factory: Callable[[], Awaitable[Tuple[int, Dict[str, Any]]]],
    hedge_after_ms: int = 200,
) -> Tuple[int, Dict[str, Any]]:
    task1 = asyncio.create_task(call_factory())
    try:
        await asyncio.wait_for(asyncio.shield(task1), timeout=hedge_after_ms / 1000.0)
        return await task1
    except asyncio.TimeoutError:
        task2 = asyncio.create_task(call_factory())
        done, pending = await asyncio.wait({task1, task2}, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        done_task = done.pop()
        return await done_task
