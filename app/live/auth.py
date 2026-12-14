"""Who is calling, checked with the caller's own Acadza token (the same way app/chat/auth.py does).

The token is Acadza's JWT ({id, role, exp}). The id is read from the token itself, never from the
request, and Acadza's `user/details` is asked with that same token: Acadza answers 401 for a forged
or expired token, so a 200 whose _id matches proves the caller. Kept for 15 minutes.

This file has no link to the chat (MongoDB) on purpose: live classes work with the chat off, and
can move to the Acadza backend as one folder.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import threading
import time
from dataclasses import dataclass, field
from functools import wraps
from typing import Callable

import requests
from flask import g, jsonify, request

from .errors import LiveError, unauthorized
from .settings import settings

CACHE_TTL_S = 15 * 60
CACHE_MAX = 20_000
# Acadza roles that teach. "coaching" is the institute login, a teacher too.
STAFF_ROLES = {"teacher", "admin", "faculty", "mentor", "coaching"}

_cache: dict[str, tuple[float, "LiveUser"]] = {}
_lock = threading.Lock()


@dataclass(frozen=True)
class LiveUser:
    id: str
    name: str
    role: str
    coaching: str
    batches: tuple[str, ...] = field(default_factory=tuple)
    is_staff: bool = False
    is_admin: bool = False


def coaching_key(raw) -> str:
    """Firebase keys can't hold . $ # [ ] / (the app's HomeKeys.sanitize)."""
    return re.sub(r"[.$#\[\]/]", "_", str(raw or "").strip().lower()) or "acadza"


def _payload(token: str) -> dict:
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        data = json.loads(base64.urlsafe_b64decode(part))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _meta_batches(data: dict) -> list[str]:
    out: list[str] = []
    for key in ("meta", "userMeta"):
        meta = data.get(key)
        if isinstance(meta, dict):
            out += [str(k) for k, v in meta.items() if v is True or str(v).strip().lower() == "true"]
    return out


def _to_user(user_id: str, data: dict, payload: dict) -> LiveUser:
    role = str(data.get("role") or payload.get("role") or "student").lower()
    batches = data.get("coachingBatch") or []
    if isinstance(batches, str):
        batches = [batches]
    batches = [str(b).strip() for b in list(batches) + _meta_batches(data) if str(b).strip()]
    name = str(data.get("name") or data.get("username") or "").strip()
    admins = settings.LIVE_ADMIN_IDS
    return LiveUser(
        id=user_id,
        name=name or ("Teacher" if role in STAFF_ROLES else "Student"),
        role=role,
        coaching=coaching_key(data.get("reference")),
        batches=tuple(dict.fromkeys(batches)),
        is_staff=role in STAFF_ROLES or user_id in admins,
        is_admin=user_id in admins,
    )


def verify_token(raw_header: str) -> LiveUser:
    token = re.sub(r"^bearer\s+", "", str(raw_header or "").strip(), flags=re.I).strip()
    if not token:
        raise unauthorized()
    payload = _payload(token)
    user_id = str(payload.get("id") or "")
    if not user_id:
        raise unauthorized("This login is not an Acadza login. Please log in again.")
    exp = payload.get("exp")
    if isinstance(exp, (int, float)) and exp < time.time():
        raise unauthorized("Your session has ended. Please log in again.")

    key = hashlib.sha256(token.encode()).hexdigest()
    now = time.time()
    with _lock:
        hit = _cache.get(key)
        if hit and hit[0] > now:
            return hit[1]

    try:
        resp = requests.post(
            f"{settings.ACADZA_API_BASE}/user/details",
            json={"userid": user_id},
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            timeout=8,
        )
    except requests.RequestException as exc:
        raise LiveError(502, "ACADZA_UNREACHABLE", "Could not check your login right now. Please try again.") from exc
    if resp.status_code in (401, 403):
        raise unauthorized("Your session has ended. Please log in again.")
    if resp.status_code != 200:
        raise LiveError(502, "ACADZA_ERROR", "Could not check your login right now. Please try again.")
    try:
        body = resp.json() or {}
    except ValueError:
        body = {}
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    if str((data or {}).get("_id") or "") != user_id:
        raise unauthorized("This login could not be checked. Please log in again.")

    user = _to_user(user_id, data, payload)
    with _lock:
        if len(_cache) > CACHE_MAX:
            _cache.clear()
        _cache[key] = (now + CACHE_TTL_S, user)
    return user


def require_user(fn: Callable) -> Callable:
    """Needs `Authorization: Bearer <Acadza token>`; sets g.live_user."""
    @wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            g.live_user = verify_token(request.headers.get("Authorization", ""))
        except LiveError as exc:
            return jsonify(exc.to_dict()), exc.status
        return fn(*args, **kwargs)
    return wrapper


def clear_cache() -> None:
    with _lock:
        _cache.clear()
