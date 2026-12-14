"""The token the Android Meeting SDK is started with (ZoomSDKInitParams.jwtToken):
appKey, iat, exp, tokenExp, signed HS256 with the SDK secret.
https://developers.zoom.us/docs/meeting-sdk/auth/

No meeting number or role in it: on Android the SDK is started once and then joins or starts any
class, so one token serves every class until it runs out. The SDK secret never leaves the server.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import datetime, timezone

from .settings import settings


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def sign_hs256(payload: dict, secret: str) -> str:
    if not secret:
        raise ValueError("JWT secret is missing")
    head = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    sig = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64(sig)}"


def sdk_init_token() -> dict:
    iat = int(time.time()) - 30  # a little early, for clock drift on the phone
    exp = iat + settings.SDK_TTL_SECONDS
    token = sign_hs256({"appKey": settings.SDK_KEY, "iat": iat, "exp": exp, "tokenExp": exp}, settings.SDK_SECRET)
    expires = datetime.fromtimestamp(exp, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"token": token, "expiresAt": expires}
