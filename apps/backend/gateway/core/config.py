import os
from typing import Any, Dict

from dotenv import load_dotenv
import yaml


load_dotenv(os.getenv("ENV_FILE", ".env"))


GATEWAY_PROVIDER_MODE = os.getenv("GATEWAY_PROVIDER_MODE", "mock").lower()
DB_URL = os.getenv("DB_URL", ":memory:")
PROVIDER_CATALOG_PATH = os.getenv("PROVIDER_CATALOG_PATH", "provider-catalog.yaml")
DEV_AUTO_PROJECT = os.getenv("DEV_AUTO_PROJECT", "true").lower() in {"1", "true", "yes"}
MAX_REQUEST_BYTES = int(os.getenv("MAX_REQUEST_BYTES", "104857600"))  # 100MB (for file attachments)
MAX_RESPONSE_BYTES = int(os.getenv("MAX_RESPONSE_BYTES", "10485760"))  # 10MB


def _optional_positive_int(name: str) -> int | None:
    """Read an env var whose absence means "no limit".

    Returns None when the variable is unset, empty, non-numeric, or non-positive
    so callers can treat None as "impose no ceiling" rather than "clamp to 0".
    """
    raw = (os.getenv(name) or "").strip().lower()
    if not raw or raw in {"none", "null", "off", "no", "false", "unlimited", "uncapped", "inf"}:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value > 0 else None


# Server-side ceiling on generated tokens. Unset by default: the gateway does
# not cap output, so a model's own maximum is the only limit. Set MAX_TOKENS_OUT
# to reinstate a hard ceiling across every project.
MAX_TOKENS_OUT: int | None = _optional_positive_int("MAX_TOKENS_OUT")


def _positive_float(name: str, default: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


# Upstream HTTP timeouts. The old hardcoded 30s read timeout silently failed any
# call that legitimately runs longer than that - a long tool-calling turn, or a
# reasoning model working through a large thinking budget - and because nothing
# caught the resulting httpx exception it surfaced as a bare 500. These are read
# timeouts; the connect timeout is separate and stays short because a slow
# connect is a genuinely unreachable upstream.
UPSTREAM_TIMEOUT_S: float = _positive_float("UPSTREAM_TIMEOUT_S", 120.0)
UPSTREAM_STREAM_TIMEOUT_S: float = _positive_float("UPSTREAM_STREAM_TIMEOUT_S", 300.0)
UPSTREAM_CONNECT_TIMEOUT_S: float = _positive_float("UPSTREAM_CONNECT_TIMEOUT_S", 10.0)

# Which output modalities the model sync asks OpenRouter for.
#
# OpenRouter's /models listing defaults to text-output models only. Everything
# else - image, embeddings, rerank, speech, transcription, video, decisions -
# is omitted unless the request names the modalities, so those models never
# reached the catalog at all: no pricing, no capability lookup, no listing, and
# a cost of 0 on every call that used one. As of 2026-09-19 that hid 157 of the
# 604 models OpenRouter serves.
#
# "all" is OpenRouter's own wildcard and the only value that stays correct when
# they add a modality. Override only to deliberately narrow the catalog; an
# unrecognized value makes OpenRouter reject the whole request with a 400, so
# the sync falls back to the default listing rather than syncing nothing.
OPENROUTER_CATALOG_OUTPUT_MODALITIES = (
    os.getenv("OPENROUTER_CATALOG_OUTPUT_MODALITIES", "all").strip() or "all"
)


_PROVIDER_CATALOG: Dict[str, Any] = {}


def load_provider_catalog() -> Dict[str, Any]:
    global _PROVIDER_CATALOG
    try:
        if PROVIDER_CATALOG_PATH and os.path.exists(PROVIDER_CATALOG_PATH):
            with open(PROVIDER_CATALOG_PATH, "r", encoding="utf-8") as f:
                _PROVIDER_CATALOG = yaml.safe_load(f) or {}
        else:
            _PROVIDER_CATALOG = {}
    except Exception:
        _PROVIDER_CATALOG = {}
    return _PROVIDER_CATALOG


def provider_limits(provider: str) -> Dict[str, Any]:
    cat = _PROVIDER_CATALOG or load_provider_catalog()
    cfg = cat.get(provider, {}) if isinstance(cat, dict) else {}
    return dict(cfg.get("limits", {})) or {"rpm": 600, "tps": 10, "burst": 20}


# How long an account's credit snapshot stays fresh. Balances move in cents per
# minute and the dashboard polls, so refetching per render would just earn a
# rate-limit for no new information.
CREDIT_CACHE_TTL_S: float = _positive_float("CREDIT_CACHE_TTL_S", 60.0)


def _account_name_from_env(var: str) -> str:
    """Turn OPENROUTER_API_KEY_WORK into 'work', and the bare var into 'default'."""
    suffix = var[len("OPENROUTER_API_KEY"):].lstrip("_")
    return suffix.lower().replace("__", "-").replace("_", "-") if suffix else "default"


def provider_accounts(provider: str = "openrouter") -> list[Dict[str, Any]]:
    """Every upstream account this gateway holds a key for.

    Two sources, in order:

    1. `plans:` in provider-catalog.yaml, where each entry names an account and
       points at the env var holding its key. This is the structure the catalog
       was already written for - it has carried `active_plan`, `env_keys`, and an
       empty `plans: {}` since the beginning - so declaring accounts there beats
       inventing a parallel mechanism.
    2. Env auto-discovery, so a second account needs no config file edit at all:
       any `OPENROUTER_API_KEY_<NAME>` var becomes an account named `<name>`,
       alongside the bare `OPENROUTER_API_KEY` as "default".

    Keys are only ever read from the environment, never from the database. The
    database is bind-mounted and backed up; credentials staying in .env is a
    property worth keeping.

    Returns dicts of {name, env_var, api_key, source}. Never logged or returned
    over HTTP with `api_key` intact - see accounts.py.
    """
    accounts: list[Dict[str, Any]] = []
    seen_keys: set[str] = set()
    seen_names: set[str] = set()

    def add(name: str, env_var: str, source: str) -> None:
        key = (os.getenv(env_var) or "").strip()
        if not key or key in seen_keys:
            return
        # Two config paths naming the same account would otherwise render twice.
        unique = name
        n = 2
        while unique in seen_names:
            unique = f"{name}-{n}"
            n += 1
        seen_keys.add(key)
        seen_names.add(unique)
        accounts.append({"name": unique, "env_var": env_var, "api_key": key, "source": source})

    cat = _PROVIDER_CATALOG or load_provider_catalog()
    cfg = cat.get(provider, {}) if isinstance(cat, dict) else {}

    plans = cfg.get("plans") or {}
    if isinstance(plans, dict):
        for plan_name, plan_cfg in plans.items():
            env_var = ((plan_cfg or {}).get("env_keys") or {}).get("api_key")
            if env_var:
                add(str(plan_name), str(env_var), "catalog")

    default_var = ((cfg.get("env_keys") or {}).get("api_key")) or "OPENROUTER_API_KEY"
    add(_account_name_from_env(str(default_var)), str(default_var), "env")

    for var in sorted(os.environ):
        if var.startswith("OPENROUTER_API_KEY") and var != default_var:
            add(_account_name_from_env(var), var, "env")

    return accounts
