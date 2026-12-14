"""Zoom's REST API through a Server-to-Server OAuth app: create / change / delete a class's
meeting, end it, and the host's ZAK (what the Meeting SDK needs to START a meeting as host)."""
from __future__ import annotations

import base64
import logging
import threading
import time
from typing import Optional
from urllib.parse import quote

import requests

from .errors import LiveError, unavailable
from .settings import settings

log = logging.getLogger(__name__)

OAUTH_URL = "https://zoom.us/oauth/token"
API = "https://api.zoom.us/v2"
TIMEOUT_S = 10

_session = requests.Session()
_token: Optional[tuple[str, float]] = None  # (value, valid until)
_lock = threading.Lock()


def _unreachable() -> LiveError:
    return LiveError(502, "ZOOM_UNREACHABLE", "Zoom could not be reached. Please try again.")


def _access_token() -> str:
    global _token
    if not settings.zoom_api_ready:
        raise unavailable("ZOOM_NOT_CONFIGURED", "Live classes are not set up on the server yet.")
    with _lock:
        if _token and _token[1] - 60 > time.time():
            return _token[0]
    basic = base64.b64encode(f"{settings.S2S_CLIENT_ID}:{settings.S2S_CLIENT_SECRET}".encode()).decode()
    try:
        res = _session.post(
            OAUTH_URL,
            params={"grant_type": "account_credentials", "account_id": settings.S2S_ACCOUNT_ID},
            headers={"Authorization": f"Basic {basic}"},
            timeout=TIMEOUT_S,
        )
    except requests.RequestException as exc:
        raise _unreachable() from exc
    body = _json(res)
    if res.status_code != 200 or not body.get("access_token"):
        log.error("live: Zoom OAuth failed %s %s", res.status_code, body.get("reason") or body.get("error"))
        raise LiveError(502, "ZOOM_AUTH_FAILED", "The server could not sign in to Zoom. Please tell the team.")
    with _lock:
        _token = (body["access_token"], time.time() + int(body.get("expires_in") or 3600))
        return _token[0]


def _json(res) -> dict:
    try:
        data = res.json()
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def _forget_token() -> None:
    global _token
    with _lock:
        _token = None


def _call(method: str, path: str, body: Optional[dict] = None) -> Optional[dict]:
    """The answer's JSON, {} for 204, None when the meeting does not exist."""
    auth = _access_token()
    try:
        res = _session.request(
            method, f"{API}{path}", json=body,
            headers={"Authorization": f"Bearer {auth}"}, timeout=TIMEOUT_S,
        )
    except requests.RequestException as exc:
        raise _unreachable() from exc
    if res.status_code == 401:
        _forget_token()
    if res.status_code == 204:
        return {}
    data = _json(res)
    if 200 <= res.status_code < 300:
        return data
    code = data.get("code")
    # 3001: this meeting does not exist (deleted in Zoom, or expired).
    if res.status_code == 404 or code == 3001:
        return None
    log.error("live: Zoom %s %s -> %s %s %s", method, path, res.status_code, code, data.get("message"))
    if code in (4700, 4711):
        _forget_token()
        raise LiveError(502, "ZOOM_SCOPE_MISSING", "The Zoom app on the server is missing a permission. Please tell the team.")
    if code == 1001:
        raise LiveError(502, "ZOOM_HOST_MISSING", "The Zoom host account for this class does not exist. Please tell the team.")
    if code == 429 or res.status_code == 429:
        raise LiveError(503, "ZOOM_BUSY", "Zoom is busy right now. Please try again in a minute.")
    raise LiveError(502, "ZOOM_ERROR", "Zoom could not do that right now. Please try again.")


def _meeting_settings() -> dict:
    return {
        "host_video": True,
        "participant_video": False,
        "join_before_host": False,
        "waiting_room": False,
        "mute_upon_entry": True,
        "approval_type": 2,               # no registration
        "meeting_authentication": False,  # students join from the app, without a Zoom account
        "auto_recording": settings.AUTO_RECORDING,
    }


def _shape(m: dict) -> dict:
    return {
        "meetingNumber": str(m.get("id")),
        "passcode": m.get("password") or "",
        "joinUrl": m.get("join_url") or "",
        "zoomHostId": m.get("host_id") or "",
        "status": m.get("status"),  # 'waiting' | 'started'
    }


def create_meeting(host_user: str, *, title: str, description: str, start_iso: str, duration: int) -> dict:
    body = {
        "topic": title,
        "type": 2,
        "start_time": start_iso,
        "duration": duration,
        "timezone": settings.TIMEZONE,
        "settings": _meeting_settings(),
    }
    if description:
        body["agenda"] = description
    m = _call("POST", f"/users/{quote(host_user, safe='')}/meetings", body)
    if not m:
        raise LiveError(502, "ZOOM_HOST_MISSING", "The Zoom host account for this class does not exist. Please tell the team.")
    return _shape(m)


def update_meeting(meeting_number: str, *, title=None, description=None, start_iso=None, duration=None) -> bool:
    body: dict = {}
    if title:
        body["topic"] = title
    if description is not None:
        body["agenda"] = description
    if start_iso:
        body["start_time"] = start_iso
        body["timezone"] = settings.TIMEZONE
    if duration:
        body["duration"] = duration
    return _call("PATCH", f"/meetings/{quote(str(meeting_number))}", body) is not None


def delete_meeting(meeting_number: str) -> None:
    _call("DELETE", f"/meetings/{quote(str(meeting_number))}?schedule_for_reminder=false")


def get_meeting(meeting_number: str) -> Optional[dict]:
    m = _call("GET", f"/meetings/{quote(str(meeting_number))}")
    return _shape(m) if m else None


def end_meeting(meeting_number: str) -> None:
    """Ends a running meeting for everyone."""
    _call("PUT", f"/meetings/{quote(str(meeting_number))}/status", {"action": "end"})


def get_zak(host_user: str) -> str:
    """The host's ZAK (about 2 hours)."""
    body = _call("GET", f"/users/{quote(host_user, safe='')}/token?type=zak")
    if not body or not body.get("token"):
        raise LiveError(502, "ZAK_UNAVAILABLE", "Could not get host rights from Zoom. Please try again.")
    return body["token"]
