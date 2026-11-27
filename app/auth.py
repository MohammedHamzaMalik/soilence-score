import hmac
import json
import os
from fastapi import Header, HTTPException, status


def _load_key_map() -> dict[str, str]:
    raw = os.environ.get("API_KEYS_JSON", "{}")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError("API_KEYS_JSON must be a JSON object mapping api_key -> client_id")
    return {str(k): str(v) for k, v in parsed.items()}


def require_client_id(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> str:
    if not x_api_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "UNAUTHORIZED", "message": "Missing X-API-Key header."},
        )
    incoming_bytes = x_api_key.encode("utf-8")
    for configured_key, client_id in _load_key_map().items():
        if hmac.compare_digest(incoming_bytes, configured_key.encode("utf-8")):
            return client_id
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"code": "UNAUTHORIZED", "message": "Invalid X-API-Key."},
    )