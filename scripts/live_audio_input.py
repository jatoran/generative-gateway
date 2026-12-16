#!/usr/bin/env python
"""Send one audio file to a running gateway and print the answer.

This makes a REAL, billed call through the gateway at GATEWAY_URL.

Usage:
    python scripts/live_audio_input.py <file.mp3>
"""

import base64
import json
import httpx
import os
import sys
from pathlib import Path

# Configuration
API_BASE = os.getenv("GATEWAY_URL", "http://localhost:8190")
PROJECT_ID = os.getenv("PROJECT_ID", "demo")
HEADERS = {"X-Project-Id": PROJECT_ID, "Content-Type": "application/json"}
MODEL = "google/gemini-3-flash-preview"

def send_audio(audio_file: Path) -> bool:
    """Send an audio file to the API and get a text response."""
    
    if not audio_file.exists():
        print(f"ERROR: Audio file not found: {audio_file}")
        sys.exit(1)
    
    print(f"Loading audio file: {audio_file.name}")
    print(f"File size: {audio_file.stat().st_size / 1024:.1f} KB")
    
    # Read and encode the audio file
    with open(audio_file, "rb") as f:
        audio_data = base64.b64encode(f.read()).decode("utf-8")
    
    print(f"Base64 encoded length: {len(audio_data)} chars")
    
    # Build the request payload
    payload = {
        "provider": "openrouter",
        "model": MODEL,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "What do you hear in this audio? Describe it in detail."},
                    {
                        "type": "input_audio",
                        "input_audio": {
                            "data": audio_data,
                            "format": audio_file.suffix.lstrip(".").lower()
                        }
                    }
                ]
            }
        ],
        "max_output_tokens": 1024
    }
    
    print(f"\nSending request to {API_BASE}/v1/chat")
    print(f"Model: {MODEL}")
    print("-" * 60)
    
    try:
        response = httpx.post(
            f"{API_BASE}/v1/chat",
            json=payload,
            timeout=60.0,
            headers=HEADERS
        )
        
        print(f"Status: {response.status_code}")
        
        if response.status_code == 200:
            result = response.json()
            print(f"\n✅ SUCCESS!")
            print(f"Model used: {result.get('model_used', 'unknown')}")
            print(f"Tokens in: {result.get('tokens_in', 0)}")
            print(f"Tokens out: {result.get('tokens_out', 0)}")
            print(f"Cost: ${result.get('usd_estimate', 0):.6f}")
            print(f"\n--- Response ---")
            content = result.get("output", {}).get("content", "")
            print(content)
            print("-" * 60)
            return True
        else:
            print(f"\n❌ FAILED!")
            print(f"Response: {response.text[:1000]}")
            return False
            
    except httpx.TimeoutException:
        print("❌ Request timed out after 60 seconds")
        return False
    except Exception as e:
        print(f"❌ Error: {e}")
        return False


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    success = send_audio(Path(sys.argv[1]))
    sys.exit(0 if success else 1)
