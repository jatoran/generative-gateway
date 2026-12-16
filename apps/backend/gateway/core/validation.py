from typing import Any, Dict, List
from fastapi import HTTPException


def validate_tools(tools: List[Dict[str, Any]] | None, tool_choice: str | None):
    if not tools:
        if tool_choice and tool_choice not in ("auto", "none"):
            raise HTTPException(status_code=400, detail="Invalid tool_choice without tools")
        return
    names = set()
    for t in tools:
        if not isinstance(t, dict):
            raise HTTPException(status_code=400, detail="Invalid tool spec; must be a dict")
        
        # Support both formats:
        # 1. OpenAI format: {"type": "function", "function": {"name": "...", "parameters": {...}}}
        # 2. Anthropic/flat format: {"name": "...", "input_schema": {...}}
        if t.get("type") == "function" and isinstance(t.get("function"), dict):
            # OpenAI format
            fn = t["function"]
            name = fn.get("name")
            schema = fn.get("parameters")
            if not name or not isinstance(schema, dict):
                raise HTTPException(status_code=400, detail="Invalid tool spec; function requires name and parameters")
            names.add(name)
        elif t.get("name") and isinstance(t.get("input_schema"), dict):
            # Anthropic/flat format
            names.add(t["name"])
        else:
            raise HTTPException(status_code=400, detail="Invalid tool spec; require (type='function' with function.name/parameters) or (name and input_schema)")
    
    # Handle tool_choice as string or dict
    if tool_choice:
        if isinstance(tool_choice, str):
            if tool_choice not in ("auto", "none") and tool_choice not in names:
                raise HTTPException(status_code=400, detail="tool_choice must be auto|none|<tool name>")
        elif isinstance(tool_choice, dict):
            # OpenAI dict format: {"type": "function", "function": {"name": "..."}}
            tc_fn = tool_choice.get("function", {})
            tc_name = tc_fn.get("name") if isinstance(tc_fn, dict) else None
            if tc_name and tc_name not in names:
                raise HTTPException(status_code=400, detail=f"tool_choice function '{tc_name}' not in provided tools")


def validate_json_mode(json_mode: bool | None, messages: List[Dict[str, Any]]):
    if not json_mode:
        return
    # Minimal check: ensure last message from user requests JSON output; real enforcement occurs at provider
    # Here we just ensure content length reasonable and contains braces as a hint.
    content = messages[-1].get("content") if messages else ""
    if not isinstance(content, str) or not content:
        raise HTTPException(status_code=400, detail="json_mode requires textual content")
    # Hint check only; do not block if lacks braces to avoid over-restriction
    return


# ─────────────────────────────────────────────────────────────────────────────
# Attachment Validation (Phase 2.2 - File Attachments)
# ─────────────────────────────────────────────────────────────────────────────

def validate_attachments(model_id: str, messages: List[Dict[str, Any]]) -> None:
    """Validate that all attachments in messages are supported by the model.
    
    Raises HTTPException with clear error if unsupported file types are found.
    """
    from .db import get_model_capabilities
    
    capabilities = get_model_capabilities(model_id)
    supported = set(capabilities.get("supported_mime_types", []))
    
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        
        for part in content:
            if not isinstance(part, dict):
                continue
            
            part_type = part.get("type")
            
            if part_type == "image_url":
                # Check if model supports vision
                url = part.get("image_url", {}).get("url", "")
                if url.startswith("data:"):
                    # Extract MIME type from data URI: data:image/png;base64,...
                    mime = url.split(";")[0].replace("data:", "")
                    if mime and mime not in supported:
                        raise HTTPException(
                            status_code=400,
                            detail={
                                "code": "unsupported_file_type",
                                "message": f"Model '{model_id}' does not support {mime} images.",
                                "supported_types": list(supported) if supported else [],
                            }
                        )
            
            elif part_type == "file":
                file_data = part.get("file", {}).get("file_data", "")
                if file_data.startswith("data:"):
                    # Extract MIME type from data URI
                    mime = file_data.split(";")[0].replace("data:", "")
                    if mime and mime not in supported:
                        raise HTTPException(
                            status_code=400,
                            detail={
                                "code": "unsupported_file_type",
                                "message": f"Model '{model_id}' does not support {mime} files.",
                                "supported_types": list(supported) if supported else [],
                            }
                        )
            
            elif part_type == "input_audio":
                # Validate audio format against model capabilities
                audio_data = part.get("input_audio", {})
                audio_format = audio_data.get("format", "")
                # Map format to MIME type for validation
                format_to_mime = {
                    "wav": "audio/wav", "mp3": "audio/mpeg", "mpeg": "audio/mpeg",
                    "ogg": "audio/ogg", "flac": "audio/flac", "m4a": "audio/mp4",
                    "aac": "audio/aac", "mp4": "audio/mp4"
                }
                mime = format_to_mime.get(audio_format.lower(), f"audio/{audio_format}")
                if mime not in supported:
                    raise HTTPException(
                        status_code=400,
                        detail={
                            "code": "unsupported_audio_format",
                            "message": f"Model '{model_id}' does not support audio input.",
                            "supported_types": list(supported) if supported else [],
                        }
                    )
