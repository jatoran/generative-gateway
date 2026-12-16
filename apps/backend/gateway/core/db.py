import json
import sqlite3
import threading
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

from .config import DB_URL


_db_lock = threading.Lock()


def _connect() -> sqlite3.Connection:
    if DB_URL == ":memory:":
        conn = sqlite3.connect(DB_URL, check_same_thread=False)
    else:
        path = DB_URL.replace("sqlite:///", "")
        conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


DB = _connect()


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_db():
    with _db_lock:
        cur = DB.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS projects (
                project_id TEXT PRIMARY KEY,
                api_key_hash TEXT,
                hmac_secret_hash TEXT,
                roles TEXT,
                is_active INTEGER,
                created_at TEXT
            )
            """
        )
        # Add columns if missing (SQLite tolerates add column)
        try:
            cur.execute("ALTER TABLE projects ADD COLUMN hmac_secret TEXT")
        except Exception:
            pass
        # The compat route resolves a bearer token to a project by hash, which
        # is a lookup on api_key_hash rather than on the primary key.
        try:
            cur.execute("CREATE INDEX IF NOT EXISTS idx_projects_api_key_hash ON projects(api_key_hash)")
        except Exception:
            pass
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS usage_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT,
                request_id TEXT,
                project_id TEXT,
                provider TEXT,
                model_id TEXT,
                op TEXT,
                status INTEGER,
                tokens_in INTEGER,
                tokens_out INTEGER,
                images INTEGER,
                audio_sec REAL,
                audio_tokens INTEGER,
                usd_estimate REAL,
                latency_ms INTEGER,
                error_code TEXT,
                headers_json TEXT,
                tags_json TEXT
            )
            """
        )
        # Add audio_tokens column if upgrading from older schema
        try:
            cur.execute("ALTER TABLE usage_events ADD COLUMN audio_tokens INTEGER DEFAULT 0")
        except Exception:
            pass
        # Add api_key_label column for per-request provider API key tracking
        try:
            cur.execute("ALTER TABLE usage_events ADD COLUMN api_key_label TEXT DEFAULT 'default'")
        except Exception:
            pass
        # Cache accounting and upstream identity. The adapter has always asked
        # OpenRouter for a detailed usage breakdown, but only audio tokens were
        # ever read out of it; cache reads, cache writes, and the cache discount
        # were arriving and being discarded. Cache writes bill at a premium, so
        # a prefix written and never read back is a net loss that read counts
        # alone cannot show. The two upstream columns are what make a row
        # joinable against OpenRouter's own activity export - the generation id
        # identifies the call, the provider name identifies which host served
        # it, which is what turns "the model was bad for an hour" into "one
        # provider was bad for an hour".
        for ddl in [
            "ALTER TABLE usage_events ADD COLUMN cached_tokens INTEGER DEFAULT 0",
            "ALTER TABLE usage_events ADD COLUMN cache_write_tokens INTEGER DEFAULT 0",
            "ALTER TABLE usage_events ADD COLUMN cache_discount_usd REAL DEFAULT 0.0",
            "ALTER TABLE usage_events ADD COLUMN upstream_generation_id TEXT",
            "ALTER TABLE usage_events ADD COLUMN upstream_provider TEXT",
            # Non-text billing units. Image and video models bill by generated
            # image/video tokens and audio models bill by the second, none of
            # which land in tokens_out - so a row for one of those calls used to
            # carry a cost with no unit count behind it, and reasoning tokens
            # (already normalized, never stored) could not be separated from
            # answer tokens after the fact.
            "ALTER TABLE usage_events ADD COLUMN reasoning_tokens INTEGER DEFAULT 0",
            "ALTER TABLE usage_events ADD COLUMN image_tokens INTEGER DEFAULT 0",
            "ALTER TABLE usage_events ADD COLUMN video_tokens INTEGER DEFAULT 0",
            "ALTER TABLE usage_events ADD COLUMN provider_key_fingerprint TEXT",
            "ALTER TABLE usage_events ADD COLUMN cost_source TEXT",
        ]:
            try:
                cur.execute(ddl)
            except Exception:
                pass
        # Reconciliation against OpenRouter's activity export goes through the
        # generation id, so it needs to be findable.
        try:
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_usage_events_upstream_gen "
                "ON usage_events(upstream_generation_id)"
            )
        except Exception:
            pass
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS models (
                model_id TEXT PRIMARY KEY,
                provider TEXT,
                display_name TEXT,
                context_window INTEGER,
                max_output INTEGER,
                features_json TEXT,
                status TEXT,
                last_seen_at TEXT,
                pricing_current_json TEXT,
                canonical_slug TEXT,
                created INTEGER,
                description TEXT,
                architecture_json TEXT,
                top_provider_json TEXT,
                per_request_limits_json TEXT,
                supported_parameters_json TEXT
            )
            """
        )
        # Backfill new columns if upgrading from older schema
        for col, ddl in [
            ("canonical_slug", "ALTER TABLE models ADD COLUMN canonical_slug TEXT"),
            ("created", "ALTER TABLE models ADD COLUMN created INTEGER"),
            ("description", "ALTER TABLE models ADD COLUMN description TEXT"),
            ("architecture_json", "ALTER TABLE models ADD COLUMN architecture_json TEXT"),
            ("top_provider_json", "ALTER TABLE models ADD COLUMN top_provider_json TEXT"),
            ("per_request_limits_json", "ALTER TABLE models ADD COLUMN per_request_limits_json TEXT"),
            ("supported_parameters_json", "ALTER TABLE models ADD COLUMN supported_parameters_json TEXT"),
            # OpenRouter's per-model reasoning metadata: supported_efforts,
            # default_effort, and whether reasoning is mandatory. A client
            # cannot tell whether it may disable reasoning on a given model
            # without this, and _apply_reasoning currently dispatches on a
            # hardcoded substring list that goes stale every model release.
            ("reasoning_json", "ALTER TABLE models ADD COLUMN reasoning_json TEXT"),
            # Output modality, denormalized out of architecture_json so the
            # route guard and the catalog filters can index and query it without
            # parsing every row's JSON on every request.
            ("output_modalities_json", "ALTER TABLE models ADD COLUMN output_modalities_json TEXT"),
            ("input_modalities_json", "ALTER TABLE models ADD COLUMN input_modalities_json TEXT"),
        ]:
            try:
                cur.execute(ddl)
            except Exception:
                pass
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS model_price_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model_id TEXT,
                component TEXT,
                unit TEXT,
                price_usd REAL,
                valid_from TEXT,
                valid_to TEXT,
                source_url TEXT,
                hash TEXT
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS pricing_refresh_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT,
                provider TEXT,
                status TEXT,
                changes_json TEXT,
                source_urls TEXT,
                error TEXT
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS budgets (
                project_id TEXT,
                provider TEXT,
                daily_usd_limit REAL,
                daily_units_limit REAL,
                PRIMARY KEY (project_id, provider)
            )
            """
        )
        # add missing daily_units_limit
        try:
            cur.execute("ALTER TABLE budgets ADD COLUMN daily_units_limit REAL")
        except Exception:
            pass
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS idempotency (
                endpoint TEXT,
                key TEXT,
                response_json TEXT,
                ts TEXT,
                PRIMARY KEY (endpoint, key)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS refresh_status (
                key TEXT PRIMARY KEY,
                ts TEXT
            )
            """
        )
        # Session tables for conversation history (Phase 1.4)
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                model_id TEXT,
                system_prompt TEXT,
                created_at TEXT,
                updated_at TEXT,
                metadata_json TEXT
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS session_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                reasoning TEXT,
                annotations_json TEXT,
                images_json TEXT,
                created_at TEXT,
                FOREIGN KEY (session_id) REFERENCES sessions(session_id)
            )
            """
        )
        cur.execute("CREATE INDEX IF NOT EXISTS idx_session_messages_session ON session_messages(session_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_sessions_project ON sessions(project_id)")
        # Migration: add images_json column if missing
        try:
            cur.execute("ALTER TABLE session_messages ADD COLUMN images_json TEXT")
        except Exception:
            pass
        from .reconciliation_store import init_schema
        init_schema(DB)
        DB.commit()


def seed_models_if_empty():
    with _db_lock:
        cur = DB.cursor()
        cur.execute("SELECT COUNT(1) AS c FROM models")
        row = cur.fetchone()
        if row and row[0] == 0:
            now = utcnow_iso()
            # One real model, so a new install has something to list before its
            # first sync replaces it. Prices are USD per token, as OpenRouter
            # sends them (2026-12-16).
            features = {"tool_use": True, "json_mode": True}
            pricing = {"prompt": "0.0000004", "completion": "0.0000016"}
            cur.execute(
                """
                INSERT INTO models (model_id, provider, display_name, context_window, max_output, features_json, status, last_seen_at, pricing_current_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "openrouter/openai/gpt-4.1-mini",
                    "openrouter",
                    "OpenAI: GPT-4.1 Mini",
                    1047576,
                    32768,
                    json.dumps(features),
                    "active",
                    now,
                    json.dumps(pricing),
                ),
            )
            DB.commit()


def log_usage(event: Dict[str, Any]):
    event = {**event, "ts": event.get("ts", utcnow_iso())}
    with _db_lock, DB:
        cursor = DB.execute(
            """
            INSERT INTO usage_events (ts, request_id, project_id, provider, model_id, op, status, tokens_in, tokens_out, images, audio_sec, audio_tokens, usd_estimate, latency_ms, error_code, headers_json, tags_json, api_key_label, cached_tokens, cache_write_tokens, cache_discount_usd, upstream_generation_id, upstream_provider, reasoning_tokens, image_tokens, video_tokens, provider_key_fingerprint, cost_source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event.get("ts", utcnow_iso()),
                event.get("request_id"),
                event.get("project_id"),
                event.get("provider"),
                event.get("model_id"),
                event.get("op"),
                event.get("status", 200),
                event.get("tokens_in", 0),
                event.get("tokens_out", 0),
                event.get("images", 0),
                event.get("audio_sec", 0.0),
                event.get("audio_tokens", 0),
                event.get("usd_estimate", 0.0),
                event.get("latency_ms", 0),
                event.get("error_code"),
                json.dumps(event.get("headers", {})),
                json.dumps(event.get("tags", {})),
                event.get("api_key_label", "default"),
                event.get("cached_tokens", 0),
                event.get("cache_write_tokens", 0),
                event.get("cache_discount_usd", 0.0),
                event.get("upstream_generation_id"),
                event.get("upstream_provider"),
                event.get("reasoning_tokens", 0),
                event.get("image_tokens", 0),
                event.get("video_tokens", 0),
                event.get("provider_key_fingerprint"),
                event.get("cost_source"),
            ),
        )
        from .reconciliation_store import record_charge
        record_charge(DB, cursor.lastrowid, event)
        DB.commit()


def recent_usage(project_id: Optional[str], limit: int = 50) -> Dict[str, Any]:
    query = "SELECT id, ts, request_id, project_id, provider, model_id, op, status, tokens_in, tokens_out, usd_estimate, latency_ms, api_key_label FROM usage_events"
    params: Tuple[Any, ...] = ()
    if project_id:
        query += " WHERE project_id = ?"
        params = (project_id,)
    query += " ORDER BY id DESC LIMIT ?"
    params = params + (limit,)
    with _db_lock:
        cur = DB.execute(query, params)
        events = [dict(row) for row in cur.fetchall()]
    # Return next cursor (last id) if we got a full page of results
    next_cursor = events[-1]["id"] if len(events) == limit else None
    return {"events": events, "next": next_cursor}


def project_usage_rollup(sort: str = "recent", limit: int = 100) -> List[Dict[str, Any]]:
    sort_sql = {
        "recent": "last_seen DESC",
        "cost": "usd DESC",
        "tokens": "total_tokens DESC",
        "requests": "request_count DESC",
    }.get(sort, "last_seen DESC")
    query = f"""
        SELECT
            project_id,
            MIN(ts) AS first_seen,
            MAX(ts) AS last_seen,
            COUNT(*) AS request_count,
            COALESCE(SUM(tokens_in), 0) AS tokens_in,
            COALESCE(SUM(tokens_out), 0) AS tokens_out,
            COALESCE(SUM(tokens_in + tokens_out), 0) AS total_tokens,
            COALESCE(SUM(usd_estimate), 0) AS usd,
            COALESCE(AVG(latency_ms), 0) AS avg_latency_ms
        FROM usage_events
        WHERE project_id IS NOT NULL AND project_id != ''
        GROUP BY project_id
        ORDER BY {sort_sql}, project_id ASC
        LIMIT ?
    """
    with _db_lock:
        cur = DB.execute(query, (limit,))
        rows = [dict(row) for row in cur.fetchall()]
    return rows


def summary_usage(project_id: Optional[str], group_by_cols: List[str], from_: Optional[str], to: Optional[str]) -> List[Dict[str, Any]]:
    """Summarize usage with robust date/time filtering.

    - If from_/to are YYYY-MM-DD strings, compare on substr(ts,1,10) (date only).
    - If from_/to include time (length >= 19), compare on substr(ts,1,19) (ignore timezone tail).
    - Otherwise, no time filter is applied.
    """
    # Build SELECT columns with aliases preserved (for response keys like 'day', 'model'),
    # but use alias-free expressions in GROUP BY to avoid SQL errors.
    select_cols = ", ".join(group_by_cols) if group_by_cols else "provider, model"
    def _strip_alias(expr: str) -> str:
        s = expr.strip()
        low = s.lower()
        idx = low.find(" as ")
        if idx != -1:
            return s[:idx].strip()
        return s
    group_cols = ", ".join([_strip_alias(c) for c in (group_by_cols or ["provider", "model"])])
    where_clauses: List[str] = []
    params: List[Any] = []
    if project_id:
        where_clauses.append("project_id = ?")
        params.append(project_id)
    if from_ and to and len(from_) == 10 and len(to) == 10:
        # Compare by day regardless of timezone suffix stored in ts
        where_clauses.append("substr(ts,1,10) >= ?")
        params.append(from_)
        where_clauses.append("substr(ts,1,10) <= ?")
        params.append(to)
    elif from_ and to and len(from_) >= 19 and len(to) >= 19:
        # Compare by timestamp up to seconds, drop tz tail in ts
        where_clauses.append("substr(ts,1,19) >= ?")
        params.append(from_[:19])
        where_clauses.append("substr(ts,1,19) <= ?")
        params.append(to[:19])
    elif from_:
        where_clauses.append("substr(ts,1,19) >= ?")
        params.append(from_[:19])
    elif to:
        where_clauses.append("substr(ts,1,19) <= ?")
        params.append(to[:19])
    where = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
    query = f"""
        SELECT {select_cols}, COUNT(*) AS count, SUM(usd_estimate) AS usd, SUM(tokens_in) AS tokens_in, SUM(tokens_out) AS tokens_out, COALESCE(AVG(latency_ms), 0) AS avg_latency_ms
        FROM usage_events
        {where}
        GROUP BY {group_cols}
        ORDER BY usd DESC
    """
    with _db_lock:
        cur = DB.execute(query, tuple(params))
        rows = [dict(row) for row in cur.fetchall()]
    return rows


def query_usage(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    filt = body.get("filter", {})
    where = []
    params: List[Any] = []
    if "project_id" in filt:
        where.append("project_id = ?")
        params.append(filt["project_id"])
    provider = filt.get("provider")
    if isinstance(provider, dict) and "in" in provider:
        values = provider["in"]
        where.append("provider IN (" + ",".join(["?"] * len(values)) + ")")
        params.extend(values)
    where_clause = (" WHERE " + " AND ".join(where)) if where else ""
    query = (
        "SELECT provider, model_id, COUNT(*) AS count, SUM(usd_estimate) AS usd FROM usage_events"
        + where_clause
        + " GROUP BY provider, model_id ORDER BY usd DESC"
    )
    with _db_lock:
        cur = DB.execute(query, tuple(params))
        rows = [dict(row) for row in cur.fetchall()]
    return rows


def list_models() -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    with _db_lock:
        cur = DB.execute(
            "SELECT model_id, provider, display_name, context_window, max_output, features_json, status, pricing_current_json FROM models"
        )
        for row in cur.fetchall():
            items.append(
                {
                    "model_id": row["model_id"],
                    "provider": row["provider"],
                    "display_name": row["display_name"],
                    "context_window": row["context_window"],
                    "max_output": row["max_output"],
                    "features": json.loads(row["features_json"] or "[]"),
                    "status": row["status"],
                    "pricing_current": json.loads(row["pricing_current_json"] or "{}"),
                }
            )
    return items


def get_model_pricing(model_id: str) -> Optional[Dict[str, Any]]:
    with _db_lock:
        cur = DB.execute("SELECT pricing_current_json FROM models WHERE model_id = ?", (model_id,))
        row = cur.fetchone()
        if row:
            try:
                return json.loads(row[0] or "{}")
            except Exception:
                return None
    return None


def _model_modalities(model_id: str, column: str, arch_key: str) -> List[str]:
    """Read one modality list for a model, tolerating an un-backfilled row.

    Prefers the denormalized column and falls back to `architecture_json`, so a
    catalog synced before the column existed still answers correctly instead of
    reporting "no modality", which the route guard would read as "unknown model"
    and wave through.
    """
    for mid in _model_id_variants(model_id):
        with _db_lock:
            try:
                cur = DB.execute(
                    f"SELECT {column}, architecture_json FROM models WHERE model_id = ?",
                    (mid,),
                )
            except Exception:
                return []
            row = cur.fetchone()
        if not row:
            continue
        for raw, extract in ((row[column], False), (row["architecture_json"], True)):
            try:
                parsed = json.loads(raw or "null")
            except Exception:
                continue
            if extract and isinstance(parsed, dict):
                parsed = parsed.get(arch_key)
            if isinstance(parsed, list) and parsed:
                return [str(m) for m in parsed]
    return []


def get_model_output_modalities(model_id: str) -> List[str]:
    """What this model emits (`text`, `image`, `decisions`, `video`, ...).

    An empty list means the catalog has no answer - an unsynced model, not a
    model that emits nothing.
    """
    return _model_modalities(model_id, "output_modalities_json", "output_modalities")


def get_model_input_modalities(model_id: str) -> List[str]:
    """What this model accepts (`text`, `image`, `audio`, `file`, ...)."""
    return _model_modalities(model_id, "input_modalities_json", "input_modalities")


# ─────────────────────────────────────────────────────────────────────────────
# Model Capabilities (Phase 2.2 - File Attachments)
# ─────────────────────────────────────────────────────────────────────────────

VISION_MIME_TYPES = ["image/jpeg", "image/png", "image/gif", "image/webp"]
PDF_MIME_TYPES = ["application/pdf"]
FILE_MIME_TYPES = ["text/plain", "text/markdown", "application/json", "text/csv"]
AUDIO_MIME_TYPES = ["audio/wav", "audio/mpeg", "audio/ogg", "audio/flac", "audio/mp4", "audio/aac"]


def _model_id_variants(model_id: str) -> List[str]:
    """Both spellings of a model id, since callers pass it with or without the
    ``openrouter/`` prefix while the catalog stores exactly one of them."""
    if model_id.startswith("openrouter/"):
        return [model_id, model_id.replace("openrouter/", "", 1)]
    return [model_id, f"openrouter/{model_id}"]


def _detect_reasoning_support(model_id: str, supported_params: List[str]) -> Dict[str, Any]:
    """Detect reasoning/thinking capability for a model.
    
    Returns dict with:
      - supported: bool - whether model supports reasoning
      - preferred_config: str - "effort" | "budget_tokens" | "auto"
      - effort_levels: List[str] - available effort levels if applicable
      - default_effort: str - recommended default effort level
      - notes: str - model-specific usage notes
    """
    model_lower = model_id.lower()
    supported_str = str(supported_params).lower()
    
    # Check if reasoning is explicitly in supported parameters
    has_reasoning_param = "reasoning" in supported_str
    
    # DeepSeek models
    if "deepseek" in model_lower:
        return {
            "supported": True,
            "preferred_config": "auto",
            "effort_levels": [],
            "default_effort": None,
            "notes": "Uses :thinking model suffix. Pass {\"enabled\": true}.",
        }
    
    # Claude models
    if "claude" in model_lower or "anthropic" in model_lower:
        # Extended thinking arrived with Claude 3.7 Sonnet. Everything from that
        # generation on supports it, including the 4.x and 5 families; only the
        # earlier claude-3 and claude-3.5 generations do not. The previous rule
        # keyed on the literal strings "3.5" and "opus", which inverted both
        # halves of that: it advertised thinking on claude-3.5 and claude-3-opus,
        # which lack it, and denied it on every claude-4/4.5/5 model, which have it.
        legacy = any(
            marker in model_lower
            for marker in ("claude-3-", "claude-3.5", "claude-3-5", "claude-3.0", "claude-2")
        ) and not any(marker in model_lower for marker in ("claude-3.7", "claude-3-7"))
        if legacy:
            return {"supported": False, "preferred_config": None, "effort_levels": [], "default_effort": None, "notes": None}
        return {
            "supported": True,
            "preferred_config": "budget_tokens",
            "effort_levels": ["xhigh", "high", "medium", "low", "minimal", "none"],
            "default_effort": "high",
            "notes": (
                "Uses budget_tokens for thinking control. Effort levels are resolved "
                "as a fraction of the request's output budget, so an omitted "
                "max_output_tokens yields the largest budget the model allows."
            ),
        }
    
    # Gemini 3 models (native reasoning support)
    if "gemini-3" in model_lower or "gemini-2.5" in model_lower:
        return {
            "supported": True,
            "preferred_config": "effort",
            "effort_levels": ["xhigh", "high", "medium", "low", "minimal", "none"],
            "default_effort": "high",
            "notes": "Uses effort levels via reasoning parameter. 'high' is recommended default.",
        }
    
    # Gemini 2.0 Flash Thinking
    if "gemini-2.0-flash-thinking" in model_lower or "gemini-2.0-flash-exp" in model_lower:
        return {
            "supported": True,
            "preferred_config": "effort",
            "effort_levels": ["high", "medium", "low"],
            "default_effort": "high",
            "notes": "Experimental thinking model. Uses reasoning parameter.",
        }
    
    # OpenAI o-series (o1, o3)
    if any(x in model_lower for x in ["/o1", "/o3", "o1-", "o3-"]):
        return {
            "supported": True,
            "preferred_config": "effort",
            "effort_levels": ["xhigh", "high", "medium", "low", "minimal"],
            "default_effort": "medium",
            "notes": "Uses reasoning.effort parameter. Reasoning always enabled.",
        }
    
    # GPT-5 series
    if "gpt-5" in model_lower:
        return {
            "supported": True,
            "preferred_config": "effort",
            "effort_levels": ["xhigh", "high", "medium", "low", "minimal", "none"],
            "default_effort": "high",
            "notes": "Uses reasoning.effort parameter.",
        }
    
    # Grok models
    if "grok" in model_lower:
        return {
            "supported": True,
            "preferred_config": "effort",
            "effort_levels": ["high", "medium", "low"],
            "default_effort": "medium",
            "notes": "Uses reasoning.effort parameter.",
        }
    
    # Check for explicit reasoning/thinking support in model name or params
    if "thinking" in model_lower or "reason" in model_lower or has_reasoning_param:
        return {
            "supported": True,
            "preferred_config": "auto",
            "effort_levels": [],
            "default_effort": None,
            "notes": "Reasoning-capable model. Try {\"enabled\": true}.",
        }
    
    return {"supported": False, "preferred_config": None, "effort_levels": [], "default_effort": None, "notes": None}


def get_model_max_output(model_id: str) -> Optional[int]:
    """Advertised maximum completion tokens for a model, or None if unknown.

    Prefers top_provider.max_completion_tokens because that is what the provider
    actually serving the request will accept, and falls back to the models table
    column populated from the OpenRouter catalog. Callers use this to fill in an
    explicit output budget when the caller did not pin one: several upstreams
    (Anthropic in particular) require max_tokens and substitute a small default
    when it is omitted, which silently truncates long answers.
    """
    for mid in _model_id_variants(model_id):
        with _db_lock:
            cur = DB.execute(
                "SELECT max_output, top_provider_json FROM models WHERE model_id = ?",
                (mid,),
            )
            row = cur.fetchone()
        if not row:
            continue
        try:
            top = json.loads(row["top_provider_json"] or "{}") or {}
        except Exception:
            top = {}
        for candidate in (top.get("max_completion_tokens"), row["max_output"]):
            try:
                value = int(candidate)
            except (TypeError, ValueError):
                continue
            if value > 0:
                return value
    return None


def get_model_capabilities(model_id: str) -> Dict[str, Any]:
    """Get model capabilities including file support.
    
    Returns dict with:
      - vision: bool - supports image inputs
      - native_pdf: bool - supports PDF inputs  
      - native_files: bool - supports text file inputs
      - audio_input: bool - supports audio inputs
      - supported_mime_types: List[str] - all supported MIME types
    """
    with _db_lock:
        for mid in _model_id_variants(model_id):
            cur = DB.execute(
                "SELECT supported_parameters_json, architecture_json FROM models WHERE model_id = ?",
                (mid,)
            )
            row = cur.fetchone()
            if row:
                break
        else:
            # No match found
            return {"vision": False, "native_pdf": False, "native_files": False, "audio_input": False, "supported_mime_types": []}
        
        supported = json.loads(row["supported_parameters_json"] or "[]")
        arch = json.loads(row["architecture_json"] or "{}")
        
        # Check modality from architecture (e.g., "text+image->text")
        modality = arch.get("modality", "") or ""
        input_modalities = arch.get("input_modalities", []) or []
        
        # Determine capabilities
        has_vision = (
            "image" in modality.lower() or 
            "vision" in str(supported).lower() or
            "image" in input_modalities
        )
        
        # Check for PDF/file support in supported_parameters
        supported_str = str(supported).lower()
        has_pdf = "pdf" in supported_str or "file" in input_modalities
        has_files = "file" in supported_str
        
        # Check for audio input support
        has_audio = "audio" in input_modalities or "audio" in modality.lower()
        
        # Build supported MIME types list
        mime_types: List[str] = []
        if has_vision:
            mime_types.extend(VISION_MIME_TYPES)
        if has_pdf:
            mime_types.extend(PDF_MIME_TYPES)
        if has_files:
            mime_types.extend(FILE_MIME_TYPES)
        if has_audio:
            mime_types.extend(AUDIO_MIME_TYPES)
        
        # Detect reasoning/thinking capability
        reasoning_support = _detect_reasoning_support(mid, supported)
        
        return {
            "vision": has_vision,
            "native_pdf": has_pdf,
            "native_files": has_files,
            "audio_input": has_audio,
            "supported_mime_types": mime_types,
            "reasoning": reasoning_support,
        }


def prices_table() -> List[Dict[str, Any]]:
    with _db_lock:
        cur = DB.execute("SELECT model_id, pricing_current_json FROM models ORDER BY model_id")
        rows = [{"model_id": r["model_id"], "pricing": json.loads(r["pricing_current_json"] or "{}")} for r in cur.fetchall()]
    return rows


def idem_get(endpoint: str, key: str) -> Optional[Dict[str, Any]]:
    with _db_lock:
        cur = DB.execute("SELECT response_json FROM idempotency WHERE endpoint = ? AND key = ?", (endpoint, key))
        row = cur.fetchone()
        if row:
            try:
                return json.loads(row[0] or "{}")
            except Exception:
                return None
    return None


def idem_put(endpoint: str, key: str, response: Dict[str, Any]):
    with _db_lock:
        DB.execute(
            "INSERT OR REPLACE INTO idempotency (endpoint, key, response_json, ts) VALUES (?, ?, ?, ?)",
            (endpoint, key, json.dumps(response), utcnow_iso()),
        )
        DB.commit()


def budget_spent_today(project_id: Optional[str], provider: str) -> Tuple[Optional[float], float]:
    """The project's daily USD cap and what it has spent since 00:00 UTC.

    The cap is None when the project has none, which a stored limit of 0 means too.
    """
    with _db_lock:
        row = DB.execute(
            "SELECT daily_usd_limit FROM budgets WHERE project_id = ? AND provider = ?",
            (project_id, provider),
        ).fetchone()
        limit = float(row[0] or 0.0) if row else 0.0
        if limit <= 0:
            return None, 0.0
        start = datetime.now(timezone.utc).date().isoformat()
        spent = DB.execute(
            "SELECT COALESCE(SUM(usd_estimate),0) FROM usage_events WHERE project_id = ? AND provider = ? AND ts >= ?",
            (project_id, provider, start),
        ).fetchone()[0]
    return limit, float(spent or 0.0)


def budget_check(project_id: str, provider: str, estimated_usd: float, *, units: float | None = None) -> Dict[str, Any]:
    # If a budget is set in budgets table, enforce it; else allow
    with _db_lock:
        cur = DB.execute(
            "SELECT daily_usd_limit, daily_units_limit FROM budgets WHERE project_id = ? AND provider = ?",
            (project_id, provider),
        )
        row = cur.fetchone()
        if not row:
            return {"allowed": True, "remaining": float("inf")}
        usd_limit = float(row[0] or 0.0)
        units_limit = float(row[1] or 0.0)
        # Sum usage since 00:00 UTC
        start = datetime.now(timezone.utc).date().isoformat()
        cur2 = DB.execute(
            "SELECT COALESCE(SUM(usd_estimate),0) FROM usage_events WHERE project_id = ? AND provider = ? AND ts >= ?",
            (project_id, provider, start),
        )
        usd_used = float(cur2.fetchone()[0] or 0.0)
        units_used = 0.0
        if units_limit and units is not None:
            cur3 = DB.execute(
                "SELECT COALESCE(SUM(tokens_in + tokens_out),0) FROM usage_events WHERE project_id = ? AND provider = ? AND ts >= ?",
                (project_id, provider, start),
            )
            units_used = float(cur3.fetchone()[0] or 0.0)
    usd_remaining = max(0.0, usd_limit - usd_used) if usd_limit else float("inf")
    units_remaining = max(0.0, units_limit - units_used) if units_limit else float("inf")
    if estimated_usd > usd_remaining:
        return {"allowed": False, "remaining": usd_remaining}
    if units_limit and units is not None and units > units_remaining:
        return {"allowed": False, "remaining": units_remaining}
    return {"allowed": True, "remaining": min(
        usd_remaining - (estimated_usd or 0.0) if usd_remaining != float("inf") else float("inf"),
        units_remaining - (units or 0.0) if units_remaining != float("inf") else float("inf"),
    )}

def purge_usage_older_than(days: int) -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    cut = cutoff.isoformat()
    with _db_lock:
        cur = DB.execute("DELETE FROM usage_events WHERE ts < ?", (cut,))
        DB.commit()
        return cur.rowcount


# ─────────────────────────────────────────────────────────────────────────────
# Session Management (Phase 1.4)
# ─────────────────────────────────────────────────────────────────────────────

def create_session(
    session_id: str,
    project_id: str,
    model_id: Optional[str] = None,
    system_prompt: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Create a new conversation session."""
    now = utcnow_iso()
    with _db_lock:
        DB.execute(
            """
            INSERT INTO sessions (session_id, project_id, model_id, system_prompt, created_at, updated_at, metadata_json)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (session_id, project_id, model_id, system_prompt, now, now, json.dumps(metadata or {})),
        )
        DB.commit()
    return {
        "session_id": session_id,
        "project_id": project_id,
        "model_id": model_id,
        "system_prompt": system_prompt,
        "created_at": now,
        "updated_at": now,
    }


def get_session(session_id: str) -> Optional[Dict[str, Any]]:
    """Get session metadata by ID."""
    with _db_lock:
        cur = DB.execute(
            "SELECT session_id, project_id, model_id, system_prompt, created_at, updated_at, metadata_json FROM sessions WHERE session_id = ?",
            (session_id,),
        )
        row = cur.fetchone()
        if not row:
            return None
        return {
            "session_id": row["session_id"],
            "project_id": row["project_id"],
            "model_id": row["model_id"],
            "system_prompt": row["system_prompt"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "metadata": json.loads(row["metadata_json"] or "{}"),
        }


def list_sessions(project_id: str, limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
    """List sessions for a project, ordered by most recent first."""
    with _db_lock:
        cur = DB.execute(
            """
            SELECT s.session_id, s.project_id, s.model_id, s.system_prompt, s.created_at, s.updated_at,
                   (SELECT COUNT(*) FROM session_messages WHERE session_id = s.session_id) AS message_count
            FROM sessions s
            WHERE s.project_id = ?
            ORDER BY s.updated_at DESC
            LIMIT ? OFFSET ?
            """,
            (project_id, limit, offset),
        )
        rows = cur.fetchall()
        return [
            {
                "session_id": r["session_id"],
                "project_id": r["project_id"],
                "model_id": r["model_id"],
                "system_prompt": r["system_prompt"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "message_count": r["message_count"],
            }
            for r in rows
        ]


def delete_session(session_id: str) -> bool:
    """Delete a session and all its messages."""
    with _db_lock:
        DB.execute("DELETE FROM session_messages WHERE session_id = ?", (session_id,))
        cur = DB.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
        DB.commit()
        return cur.rowcount > 0


def update_session_timestamp(session_id: str) -> None:
    """Update the updated_at timestamp for a session."""
    with _db_lock:
        DB.execute(
            "UPDATE sessions SET updated_at = ? WHERE session_id = ?",
            (utcnow_iso(), session_id),
        )
        DB.commit()


def add_session_message(
    session_id: str,
    role: str,
    content: Optional[str],
    reasoning: Optional[str] = None,
    annotations: Optional[List[Dict[str, Any]]] = None,
    images: Optional[List[Dict[str, Any]]] = None,
) -> int:
    """Add a message to a session. Returns the new message ID.

    ``content`` may legitimately arrive as None: a reasoning model whose
    reasoning phase consumes the whole output budget returns
    ``{"content": null, "reasoning": "..."}``. session_messages.content is
    NOT NULL, so normalize to an empty string rather than letting the INSERT
    raise IntegrityError and surface as an opaque 500. Empty string (not NULL)
    is also what the read path needs: get_session_messages feeds these rows
    straight back to the provider as conversation history, and a null content
    there would be rejected upstream.
    """
    if content is None:
        content = ""
    now = utcnow_iso()
    with _db_lock:
        cur = DB.execute(
            """
            INSERT INTO session_messages (session_id, role, content, reasoning, annotations_json, images_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (session_id, role, content, reasoning, json.dumps(annotations) if annotations else None, json.dumps(images) if images else None, now),
        )
        DB.commit()
        # Update session timestamp
        DB.execute("UPDATE sessions SET updated_at = ? WHERE session_id = ?", (now, session_id))
        DB.commit()
        return cur.lastrowid


def get_session_messages(session_id: str) -> List[Dict[str, Any]]:
    """Get all messages for a session, ordered by creation time."""
    with _db_lock:
        cur = DB.execute(
            """
            SELECT id, session_id, role, content, reasoning, annotations_json, images_json, created_at
            FROM session_messages
            WHERE session_id = ?
            ORDER BY id ASC
            """,
            (session_id,),
        )
        rows = cur.fetchall()
        return [
            {
                "id": r["id"],
                "session_id": r["session_id"],
                "role": r["role"],
                "content": r["content"],
                "reasoning": r["reasoning"],
                "annotations": json.loads(r["annotations_json"]) if r["annotations_json"] else None,
                "images": json.loads(r["images_json"]) if r["images_json"] else None,
                "created_at": r["created_at"],
            }
            for r in rows
        ]
