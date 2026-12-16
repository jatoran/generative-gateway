"""The daily budget gate that runs before an upstream call.

`db.budget_check` runs after a call, when its real cost is known, so on its own
it cannot stop spending: a project over its cap would keep paying for calls that
come back as 429s. `require_budget` closes that gap by refusing the request
while nothing has been sent upstream yet.

The call that crosses the cap is still paid for, because its cost is not known
until the provider answers.
"""

from typing import Optional

from fastapi import HTTPException

from .db import budget_spent_today
from .observability.logging_utils import get_logger, log_json


def require_budget(project_id: Optional[str], provider: str, op: str) -> None:
    """Raise 429 when the project's recorded spend today has reached its cap."""
    limit, spent = budget_spent_today(project_id, provider)
    if limit is None or spent < limit:
        return
    log_json(get_logger(), {
        "event": "budget_refused",
        "op": op,
        "project_id": project_id,
        "provider": provider,
        "daily_usd_limit": limit,
        "spent_usd": round(spent, 8),
    })
    raise HTTPException(status_code=429, detail="Budget exceeded")
