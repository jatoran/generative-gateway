import asyncio
import os
from typing import Optional

from ..adapters.openrouter import fetch_openrouter_models
from ..admin.admin_api import admin_pricing_refresh
from .db import purge_usage_older_than
from .config import GATEWAY_PROVIDER_MODE
from .observability.logging_utils import get_logger, log_json


async def pricing_refresh_loop(interval_sec: int):
    while True:
        try:
            await admin_pricing_refresh("openrouter")  # type: ignore[arg-type]
        except Exception as exc:
            log_json(get_logger(), {"event": "pricing_refresh_failed", "error_type": type(exc).__name__})
        await asyncio.sleep(interval_sec)


async def retention_loop(days: int, interval_sec: int):
    while True:
        try:
            purge_usage_older_than(days)
        except Exception as exc:
            log_json(get_logger(), {"event": "retention_failed", "error_type": type(exc).__name__})
        await asyncio.sleep(interval_sec)


def start_schedulers(loop):
    tasks = []
    try:
        interval = os.getenv("MODEL_SYNC_INTERVAL_SEC")
        if interval and int(interval) > 0 and os.getenv("GATEWAY_PROVIDER_MODE", "mock").lower() == "live":
            tasks.append(loop.create_task(pricing_refresh_loop(int(interval))))
    except Exception:
        pass
    try:
        days = os.getenv("RETENTION_DAYS")
        if days and int(days) > 0:
            tasks.append(loop.create_task(retention_loop(int(days), 3600)))
    except Exception:
        pass
    if GATEWAY_PROVIDER_MODE == "live":
        from .reconciliation import reconciliation_loop
        tasks.append(loop.create_task(reconciliation_loop(), name="billing-reconciliation"))
    return tasks
