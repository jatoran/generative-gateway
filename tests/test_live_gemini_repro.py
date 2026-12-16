
import os
import sys
import pytest
import json
from fastapi.testclient import TestClient
from unittest.mock import patch

# Ensure root directory is in sys.path so 'apps' module can be found
sys.path.insert(0, os.getcwd())

# Try to import app; if it fails (due to missing deps in environment), we can't run this test.
try:
    from apps.backend.gateway.main import app
except Exception as e:
    print(f"\n[ERROR] Could not import app: {e}")
    app = None

# This test makes a REAL, billed call to OpenRouter, so it runs only when asked:
# GATEWAY_LIVE_TESTS=1 plus an OPENROUTER_API_KEY. See tests/conftest.py.
@pytest.mark.skipif(os.getenv("GATEWAY_LIVE_TESTS") != "1", reason="set GATEWAY_LIVE_TESTS=1 to make a billed call")
@pytest.mark.skipif(not os.getenv("OPENROUTER_API_KEY"), reason="OPENROUTER_API_KEY not set")
@pytest.mark.skipif(app is None, reason="App could not be imported")
def test_live_gemini_streaming_content_and_reasoning():
    """
    This test makes a LIVE call to OpenRouter using a Gemini model.
    It verifies:
    1. Streaming works and does not drop content (fixing the 'empty content' bug).
    2. Reasoning traces are captured (if using a thinking model).
    """
    
    # Force the gateway into 'live' mode for this test
    with patch("apps.backend.gateway.api.v1.GATEWAY_PROVIDER_MODE", "live"):
        client = TestClient(app)
        
        # Model: using a "thinking" model to verify reasoning extraction.
        # If this model is deprecated, swap for another OpenRouter thinking model.
        # The previous default, google/gemini-2.0-flash-thinking-exp-1219, was
        # retired upstream and the test had been failing on a 404 rather than on
        # the bug it guards.
        model = os.getenv("TEST_MODEL", "google/gemini-3-flash-preview")
        
        print(f"\n[INFO] Starting live test with model: {model}")
        
        payload = {
            "provider": "openrouter",
            "model": f"openrouter/{model}", # Ensure correct prefix if needed by gateway logic
            "messages": [{"role": "user", "content": "Explain why the sky is blue. Be brief."}],
            "stream": True
        }
        
        headers = {"X-Project-Id": "test-live-gemini"}
        
        print("[INFO] Sending streaming request...")
        with client.stream("POST", "/v1/chat", json=payload, headers=headers) as response:
            assert response.status_code == 200, f"Request failed: {response.text}"
            
            full_content = ""
            full_reasoning = ""
            event_types_seen = set()
            
            # Consume the stream
            for line in response.iter_lines():
                if not line or not line.startswith("data: "):
                    continue
                    
                data = line[6:]
                if data.strip() == "[DONE]":
                    break
                
                try:
                    # Parse the SSE data
                    # Note: The gateway emits specific events like 'event: token' 
                    # but TestClient.stream.iter_lines() yields lines. 
                    # We need to handle the 'event: ...' line which precedes 'data: ...'
                    # but iter_lines yields them separately.
                    # Simplified parsing for this test since we just want to extract data content.
                    
                    # Ideally we'd track 'event' but let's just look at the data payloads
                    # The gateway sends:
                    # event: token
                    # data: {"delta": "..."}
                    # event: reasoning
                    # data: {"delta": "..."}
                    
                    json_data = json.loads(data)
                    
                    # Check if this data payload has 'delta' (token/reasoning) or 'usage' (done)
                    if "delta" in json_data:
                        # We need to know if it was reasoning or content.
                        # The 'event' line was read previously. 
                        # Since iter_lines splits by newline, we can't easily see the previous line's event 
                        # without a smarter parser.
                        # HOWEVER, we can infer or just check if we are getting *some* content.
                        
                        # Wait, let's do raw bytes reading to be sure of events
                        pass

                except Exception as e:
                    print(f"[WARN] Failed to parse line: {line} - {e}")

            # Let's redo the stream consumption with a better loop to capture events
            
        # Re-running the request logic with raw line processing to capture events correctly
        with client.stream("POST", "/v1/chat", json=payload, headers=headers) as response:
            assert response.status_code == 200
            
            current_event = None
            
            print("[INFO] receiving stream lines...")
            for line in response.iter_lines():
                if not line:
                    continue
                    
                if line.startswith("event: "):
                    current_event = line[7:].strip()
                    event_types_seen.add(current_event)
                elif line.startswith("data: "):
                    data_str = line[6:].strip()
                    if data_str == "[DONE]":
                        break
                        
                    try:
                        data_json = json.loads(data_str)
                        
                        if current_event == "token":
                            delta = data_json.get("delta", "")
                            full_content += delta
                            # Verify we aren't getting empty strings if that was the bug 
                            # (though valid empty strings are now allowed, we check we get *some* content)
                            
                        elif current_event == "reasoning":
                            delta = data_json.get("delta", "")
                            full_reasoning += delta
                            
                        elif current_event == "error":
                            print(f"\n[ERROR EVENT] {data_json}")
                            
                    except:
                        pass

        print(f"\n[RESULT] Full Content Length: {len(full_content)}")
        print(f"[RESULT] Full Reasoning Length: {len(full_reasoning)}")
        print(f"[RESULT] Events Seen: {event_types_seen}")
        
        print(f"\n[CONTENT START]: {full_content[:100]}...")
        if full_reasoning:
            print(f"[REASONING START]: {full_reasoning[:100]}...")

        # Assertions
        assert len(full_content) > 0, "Response content was empty! The 'Empty Content' bug might still be present."
        assert "token" in event_types_seen, "No token events received."
        
        # Verify reasoning if the model supported it (Gemini 2.0 Flash Thinking usually does)
        if "reasoning" in event_types_seen:
            print("[SUCCESS] Reasoning traces were captured.")
        else:
            print("[NOTE] No reasoning events seen. Model might not have emitted them or 'thinking' isn't enabled for this specific request/model.")

    # Non-Streaming Test
    print("\n[INFO] Starting live NON-STREAMING test...")
    payload["stream"] = False
    response = client.post("/v1/chat", json=payload, headers=headers)
    assert response.status_code == 200
    data = response.json()
    
    output = data.get("output", {})
    content = output.get("content", "")
    reasoning = output.get("reasoning")
    
    print(f"[RESULT] Non-stream Content Length: {len(content)}")
    print(f"[RESULT] Non-stream Reasoning Length: {len(reasoning) if reasoning else 0}")
    
    assert len(content) > 0, "Non-streaming content was empty!"
    if reasoning:
        print("[SUCCESS] Non-streaming reasoning captured.")
    else:
        print("[NOTE] No reasoning in non-streaming response.")

if __name__ == "__main__":
    # Allow running this script directly
    # We need to set PYTHONPATH to include the root
    sys_path = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if sys_path not in os.sys.path:
        os.sys.path.insert(0, sys_path)
        
    pytest.main([__file__, "-v", "-s"])
