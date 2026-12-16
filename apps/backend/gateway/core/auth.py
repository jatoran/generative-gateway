import hmac
import hashlib
from typing import Optional, Tuple

from fastapi import HTTPException

from .config import DEV_AUTO_PROJECT
from .db import DB, _db_lock, utcnow_iso


def ensure_project(project_id: Optional[str]):
    if not project_id:
        raise HTTPException(status_code=401, detail="Missing X-Project-Id")
    with _db_lock:
        cur = DB.execute("SELECT project_id, is_active FROM projects WHERE project_id = ?", (project_id,))
        row = cur.fetchone()
        if row:
            if not row["is_active"]:
                raise HTTPException(status_code=403, detail="Project inactive")
            return
        if DEV_AUTO_PROJECT:
            DB.execute(
                "INSERT INTO projects (project_id, api_key_hash, hmac_secret_hash, roles, is_active, created_at) VALUES (?, NULL, NULL, ?, ?, ?)",
                (project_id, "[]", 1, utcnow_iso()),
            )
            DB.commit()
            return
        raise HTTPException(status_code=401, detail="Unknown project")


def resolve_project_by_api_key(bearer: Optional[str]) -> Optional[str]:
    """Resolve a bearer token to an active project id, or None.

    This exists because a generic "OpenAI-compatible endpoint" client offers the
    user exactly three fields - base URL, API key, model - and no way to send a
    custom `X-Project-Id` header. So on the compat route the API key has to
    carry the caller's identity, the way it does at OpenAI and OpenRouter.

    Deliberately stricter than `enforce_auth_headers`, which skips enforcement
    when a project has no credentials stored and auto-creates unknown projects
    under DEV_AUTO_PROJECT. Both of those are reasonable defaults for a
    header-authenticated internal route and both are wrong for a door that
    arbitrary clients can be pointed at, so neither applies here: an
    unresolvable key is a 401, full stop, and no project is ever created.
    """
    if not bearer:
        return None
    token = bearer.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    if not token:
        return None
    digest = _sha256(token)
    with _db_lock:
        cur = DB.execute(
            "SELECT project_id, is_active FROM projects WHERE api_key_hash = ?",
            (digest,),
        )
        rows = cur.fetchall()
    # A hash collision across two projects would make the caller's identity
    # ambiguous, so refuse rather than pick one.
    if len(rows) != 1:
        return None
    if not rows[0]["is_active"]:
        return None
    return rows[0]["project_id"]


def verify_hmac_signature(secret: Optional[str], body: bytes, signature: Optional[str]) -> bool:
    if not secret or not signature:
        return True
    mac = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(mac, signature)


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def set_project_credentials(project_id: str, api_key: Optional[str], hmac_secret: Optional[str]):
    with _db_lock:
        DB.execute(
            "UPDATE projects SET api_key_hash = COALESCE(?, api_key_hash), hmac_secret_hash = COALESCE(?, hmac_secret_hash), hmac_secret = COALESCE(?, hmac_secret) WHERE project_id = ?",
            (_sha256(api_key) if api_key else None, _sha256(hmac_secret) if hmac_secret else None, hmac_secret, project_id),
        )
        DB.commit()


def get_project_credentials(project_id: str) -> Tuple[Optional[str], Optional[str]]:
    with _db_lock:
        cur = DB.execute("SELECT api_key_hash, hmac_secret FROM projects WHERE project_id = ?", (project_id,))
        row = cur.fetchone()
        if not row:
            return None, None
        return row[0], row[1]


async def enforce_auth_headers(project_id: str, request_body: bytes, api_key_header: Optional[str], signature_header: Optional[str]):
    api_key_hash, hmac_secret_plain = get_project_credentials(project_id)
    # If no credentials stored, skip enforcement (dev-friendly)
    if api_key_hash:
        if not api_key_header or _sha256(api_key_header) != api_key_hash:
            raise HTTPException(status_code=401, detail="Invalid API key")
    if hmac_secret_plain:
        mac = hmac.new(hmac_secret_plain.encode("utf-8"), request_body, hashlib.sha256).hexdigest()
        if not signature_header or not hmac.compare_digest(mac, signature_header):
            raise HTTPException(status_code=401, detail="Invalid HMAC signature")
