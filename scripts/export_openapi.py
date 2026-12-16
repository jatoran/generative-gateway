#!/usr/bin/env python
"""
Export the FastAPI OpenAPI schema to docs/openapi.json and docs/openapi.yaml.

Usage:
  python -m scripts.export_openapi --server http://127.0.0.1:8190

If --server is omitted, defaults to http://127.0.0.1:8190.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import yaml


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--server",
        default="http://127.0.0.1:8190",
        help="Server URL to embed in the exported OpenAPI 'servers' section.",
    )
    args = parser.parse_args()

    # Import app lazily to avoid side effects at import time
    from apps.backend.gateway.main import app

    spec = app.openapi()
    # Ensure a servers entry exists for shareability
    spec["servers"] = [{"url": args.server, "description": "Default server"}]

    out_dir = Path("docs")
    out_dir.mkdir(parents=True, exist_ok=True)

    json_path = out_dir / "openapi.json"
    yaml_path = out_dir / "openapi.yaml"

    json_path.write_text(
        json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    yaml.safe_dump(
        spec,
        yaml_path.open("w", encoding="utf-8"),
        sort_keys=False,
        allow_unicode=True,
    )

    print(f"Wrote {json_path} and {yaml_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

