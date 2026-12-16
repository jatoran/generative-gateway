
import pytest
from unittest.mock import patch, AsyncMock, MagicMock
from fastapi.testclient import TestClient
from apps.backend.gateway.main import app
import json

client = TestClient(app)

# Mock response for the stream
async def mock_chat_stream_sse(*args, **kwargs):
    # Yield an empty string content (simulating the issue)
    yield '{"choices": [{"delta": {"content": ""}}]}'
    # Yield a normal string
    yield '{"choices": [{"delta": {"content": "Hello"}}]}'
    # Yield another empty string
    yield '{"choices": [{"delta": {"content": ""}}]}'
    # Yield final
    yield '{"choices": [{"delta": {"content": " World"}}]}'
    yield '[DONE]'

@pytest.mark.asyncio
async def test_stream_empty_content_bug():
    # We need to patch the config to 'live' so it enters the _chat_stream logic with the generator
    with patch("apps.backend.gateway.api.v1.GATEWAY_PROVIDER_MODE", "live"):
        # Patch the select_model to just return our model
        with patch("apps.backend.gateway.api.v1.select_model", return_value="mock/model"):
            # Patch the upstream generator
            with patch("apps.backend.gateway.api.v1.chat_stream_sse", side_effect=mock_chat_stream_sse):
                # Patch auth/limits so we don't need headers/db
                with patch("apps.backend.gateway.api.v1.ensure_project"), \
                     patch("apps.backend.gateway.api.v1.enforce_auth_headers", new_callable=AsyncMock), \
                     patch("apps.backend.gateway.api.v1.check_rate_limit", return_value=(True, 100, 60)), \
                     patch("apps.backend.gateway.api.v1.streams_active", return_value=MagicMock(__enter__=MagicMock(), __exit__=MagicMock())):
                    
                    # Use client.stream to consume the streaming response properly
                    tokens = []
                    with client.stream("POST", "/v1/chat", json={
                            "messages": [{"role": "user", "content": "test"}],
                            "stream": True,
                            "provider": "openrouter",
                            "model": "mock/model"
                        }, headers={"X-Project-Id": "test"}) as response:
                        
                        assert response.status_code == 200
                        content = b"".join(response.iter_bytes()).decode("utf-8")
                        print(f"DEBUG: Raw response content: {content!r}")
                        
                        lines = content.split("\n")
                        for line in lines:
                            if line.startswith("data: "):
                                data = line[6:]
                                if data.strip() == "[DONE]": continue
                                try:
                                    j = json.loads(data)
                                    if "delta" in j:
                                        tokens.append(j["delta"])
                                except:
                                    pass                    
                    print(f"Tokens received: {tokens}")
                    # We expect Hello and World.
                    assert 'Hello' in tokens
                    assert ' World' in tokens
                    
                    # After fix, empty strings should be present
                    assert "" in tokens
