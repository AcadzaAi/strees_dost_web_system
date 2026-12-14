"""Live classes REST API (all need `Authorization: Bearer <Acadza token>`):

    GET    /api/live/classes               { me, live[], upcoming[], past[], serverTime }
    POST   /api/live/classes               teacher creates (startNow: true, or a startTime)
    PATCH  /api/live/classes/<id>          teacher changes a class that hasn't started
    DELETE /api/live/classes/<id>          teacher cancels
    POST   /api/live/classes/<id>/join     { as: host | student | auto } -> the Zoom join ticket
    POST   /api/live/classes/<id>/end      teacher ends it for everyone
    GET    /api/live/health                what is configured (no login)
    POST   /api/zoom/webhook               Zoom's signed events (meeting.started / meeting.ended)

<id> is the Zoom meeting number. Errors: {"error": {"code", "message"}}.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import threading
import time
from collections import deque
from functools import wraps

from flask import Blueprint, g, jsonify, request

from . import service
from .auth import require_user
from .errors import LiveError
from .settings import settings
from .store import get_store

log = logging.getLogger(__name__)

bp = Blueprint("live", __name__, url_prefix="/api/live")
webhook_bp = Blueprint("live_webhook", __name__, url_prefix="/api/zoom")

MAX_BODY = 32 * 1024


# ── per-user rate limits (in memory, one server process) ─────────────────────────────────────

class _Window:
    def __init__(self, limit: int, seconds: int, message: str) -> None:
        self.limit, self.seconds, self.message = limit, seconds, message
        self.hits: dict[str, deque] = {}
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.time()
        with self.lock:
            q = self.hits.setdefault(key, deque())
            while q and q[0] <= now - self.seconds:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            if len(self.hits) > 50_000:
                self.hits.clear()
            return True


JOIN_LIMIT = _Window(12, 60, "Too many tries. Please wait a minute and try again.")
WRITE_LIMIT = _Window(40, 3600, "Too many changes in an hour. Please try again later.")


def limited(window: _Window):
    def deco(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not window.allow(g.live_user.id):
                return jsonify({"error": {"code": "RATE_LIMITED", "message": window.message}}), 429
            return fn(*args, **kwargs)
        return wrapper
    return deco


def _body() -> dict:
    if (request.content_length or 0) > MAX_BODY:
        raise LiveError(413, "TOO_LARGE", "The request was too large.")
    if not request.get_data():
        return {}
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise LiveError(400, "INVALID_JSON", "The request was not valid.")
    return data


def _no_store(resp, status: int = 200):
    resp = jsonify(resp)
    resp.status_code = status
    resp.headers["Cache-Control"] = "no-store"
    return resp


@bp.errorhandler(LiveError)
@webhook_bp.errorhandler(LiveError)
def _live_error(exc: LiveError):
    if exc.status >= 500:
        log.error("live: %s %s -> %s %s", request.method, request.path, exc.code, exc.message)
    return jsonify(exc.to_dict()), exc.status


@bp.errorhandler(Exception)
def _unexpected(exc: Exception):
    from werkzeug.exceptions import HTTPException
    if isinstance(exc, HTTPException):
        return jsonify({"error": {"code": "HTTP_%d" % exc.code, "message": exc.description}}), exc.code
    log.exception("live: %s %s failed", request.method, request.path)
    return jsonify({"error": {"code": "INTERNAL", "message": "Something went wrong. Please try again."}}), 500


# ── the app's calls ──────────────────────────────────────────────────────────────────────────

@bp.get("/health")
def health():
    try:
        kind = get_store().kind
    except Exception:  # noqa: BLE001
        kind = "unavailable"
    return jsonify({
        "ok": True,
        "zoomApi": settings.zoom_api_ready,
        "sdk": settings.sdk_ready,
        "webhook": bool(settings.WEBHOOK_SECRET),
        "store": kind,
    })


@bp.get("/classes")
@require_user
def list_classes():
    return _no_store(service.list_classes(g.live_user))


@bp.post("/classes")
@require_user
@limited(WRITE_LIMIT)
def create_class():
    return _no_store(service.schedule_class(g.live_user, _body()), 201)


@bp.patch("/classes/<class_id>")
@require_user
@limited(WRITE_LIMIT)
def update_class(class_id: str):
    return jsonify({"class": service.update_class(g.live_user, class_id, _body())})


@bp.delete("/classes/<class_id>")
@require_user
@limited(WRITE_LIMIT)
def cancel_class(class_id: str):
    return jsonify(service.cancel_class(g.live_user, class_id))


@bp.post("/classes/<class_id>/join")
@require_user
@limited(JOIN_LIMIT)
def join_class(class_id: str):
    return _no_store(service.join_ticket(g.live_user, class_id, _body().get("as")))


@bp.post("/classes/<class_id>/end")
@require_user
@limited(WRITE_LIMIT)
def end_class(class_id: str):
    return jsonify(service.end_class(g.live_user, class_id))


# ── Zoom webhook ─────────────────────────────────────────────────────────────────────────────
# Zoom tells us when a class really starts and ends, so the LIVE badge is right even when the
# teacher closes Zoom without pressing End.
# https://developers.zoom.us/docs/api/webhooks/#verify-webhook-events

def _hmac_hex(secret: str, data: str) -> str:
    return hmac.new(secret.encode(), data.encode(), hashlib.sha256).hexdigest()


@webhook_bp.post("/webhook")
def zoom_webhook():
    secret = settings.WEBHOOK_SECRET
    if not secret:
        return jsonify({"error": {"code": "WEBHOOK_OFF", "message": "Webhook secret not set."}}), 503
    raw = request.get_data(as_text=True) or ""
    body = request.get_json(silent=True) or {}

    # Zoom's one-time check of the endpoint URL.
    plain = (body.get("payload") or {}).get("plainToken") if isinstance(body.get("payload"), dict) else None
    if body.get("event") == "endpoint.url_validation" and isinstance(plain, str):
        return jsonify({"plainToken": plain, "encryptedToken": _hmac_hex(secret, plain)})

    ts = request.headers.get("x-zm-request-timestamp", "")
    sig = request.headers.get("x-zm-signature", "")
    try:
        fresh = abs(time.time() - int(ts)) < 300
    except ValueError:
        fresh = False
    expected = "v0=" + _hmac_hex(secret, f"v0:{ts}:{raw}")
    if not fresh or not hmac.compare_digest(sig, expected):
        return jsonify({"error": {"code": "BAD_SIGNATURE", "message": "Not from Zoom."}}), 401

    try:
        payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
        service.on_zoom_event(body.get("event", ""), payload.get("object"))
    except Exception:  # noqa: BLE001
        log.exception("live: webhook %s failed", body.get("event"))
    # Always 200 for a signed event, or Zoom retries it.
    return jsonify({"ok": True})
