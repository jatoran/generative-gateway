"""What a new install shows before its first catalog sync."""

import json

from fastapi.testclient import TestClient

from apps.backend.gateway.core.db import DB
from apps.backend.gateway.main import app

client = TestClient(app)


def test_the_model_list_works_before_any_sync():
    response = client.get("/v1/models")
    assert response.status_code == 200, response.text
    seed = {m["id"]: m for m in response.json()["models"]}["openrouter/openai/gpt-4.1-mini"]
    assert seed["capabilities"]["supports_tools"] is True
    assert seed["pricing"]["input_per_token"] == 4e-07
    assert seed["pricing"]["output_per_token"] == 1.6e-06


def test_a_seed_row_from_an_older_database_still_lists():
    DB.execute(
        "INSERT INTO models (model_id, provider, features_json) VALUES (?, 'openrouter', ?)",
        ("openrouter/old-seed", json.dumps(["tool_use", "json_mode"])),
    )
    DB.commit()
    try:
        response = client.get("/v1/models?contains=old-seed")
        assert response.status_code == 200, response.text
        assert response.json()["models"][0]["capabilities"]["supports_json_mode"] is True
    finally:
        DB.execute("DELETE FROM models WHERE model_id = 'openrouter/old-seed'")
        DB.commit()
