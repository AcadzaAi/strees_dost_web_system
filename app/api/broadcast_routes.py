"""Broadcasts: a teacher's message that pops up in students' apps until they tap Okay.

A teacher (any staff login: teacher / coaching / admin / faculty / mentor) writes a message from
the drawer's "Broadcast" screen: what it is (a message, a new feature, an important update, a
reminder, an event, an exam alert), a title and text, and any of a photo, a PDF, a voice note, a
video link or a web link. It goes either to

  * batches of the teacher's own coaching (or the whole coaching), or
  * one student of that coaching (a direct popup, e.g. an answer to a student's feedback).

Admins (CHAT_ADMIN_IDS / chat_admins) may send to any coaching and any student.

Students see each broadcast as a popup the next time the app is open, until they tap Okay;
a push ping ("type": "broadcast") wakes the app when it can.

Files go straight from the phone to R2 with a short-lived upload link (the chat's storage,
app/chat/media.py), stored as  b/<coaching>/<yyyy-mm>/<random>.<ext>.

MongoDB (the chat's database):
  broadcasts       _id, senderId, senderName, coaching, kind, title, text, media[], links[],
                   audience {type: coaching|batches|student, batches[], studentIds[]},
                   createdAt, expiresAt, active, seen (count)
  broadcast_seen   _id "<broadcastId>:<userId>", b, u, at  (a student tapped Okay)

Calls (Authorization: Bearer <Acadza token>):
  GET  /api/broadcast/compose-info          staff: coaching, batches (with student counts), kinds
  POST /api/broadcast/media/upload          staff: {type: image|audio|file, mime, size, name} -> {key, uploadUrl}
  GET  /api/broadcast/students?q=           staff: students of the coaching by name / phone / email / id
  POST /api/broadcast                       staff: send (see _clean_body)
  GET  /api/broadcast/sent                  staff: what I sent, with how many tapped Okay
  GET  /api/broadcast/pending               student: broadcasts for me not tapped Okay yet, oldest first
  POST /api/broadcast/<id>/seen             student: tapped Okay
"""
from __future__ import annotations

import logging
import re
import secrets
import time
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, request

from ..extensions import limiter

log = logging.getLogger(__name__)

bp = Blueprint("broadcast", __name__, url_prefix="/api/broadcast")

# What the teacher is telling them: the popup's badge and colour come from this.
KINDS = {
    "message": "A message",
    "feature": "New feature",
    "update": "Important update",
    "reminder": "Reminder",
    "event": "Event",
    "exam": "Exam alert",
}
MAX_TITLE = 120
MAX_TEXT = 4000
MAX_MEDIA = 4
MAX_LINKS = 3
KEEP_DAYS = 30                      # a broadcast nobody opened in a month stops popping up
MEDIA_TYPES = ("image", "audio", "file")
_ID_RE = re.compile(r"^[a-f0-9]{24}$")


# ── helpers ──────────────────────────────────────────────────────────────────────────────────

def _db():
    from ..chat import settings
    if not settings.ENABLED:
        return None
    from ..chat.mongo import db
    return db()


def _now() -> datetime:
    return datetime.utcnow()


def _ms(dt: datetime | None) -> int:
    return int((dt or _now()).timestamp() * 1000)


def _caller(staff: bool = False):
    d = _db()
    if d is None:
        return None, (jsonify({"error": "unavailable", "message": "Broadcasts are off on this server."}), 503)
    from ..chat.auth import AuthError, verify_token
    try:
        user = verify_token(request.headers.get("Authorization", ""))
    except AuthError as exc:
        return None, (jsonify({"error": "unauthorized", "reason": str(exc)}), 401)
    if staff and not user.is_staff:
        return None, (jsonify({"error": "forbidden", "message": "Only teachers can send broadcasts."}), 403)
    return (d, user), None


def _bad(message: str, code: int = 400):
    return jsonify({"error": "bad_request", "message": message}), code


def batch_label(value: str) -> str:
    """titanCourseMathEnrolled -> "Titan · Math"; anything else as it is."""
    m = re.match(r"^(.+?)Course(Math|Maths|Chem|Chemistry|Physics|Bio|Biology)Enrolled$", value or "")
    if m:
        name = re.sub(r"(?<!^)(?=[A-Z])", " ", m.group(1)).strip()
        return f"{name[:1].upper()}{name[1:]} · {m.group(2)}"
    return value


def _media_key(coaching: str, mime: str, name: str) -> str:
    from ..chat import media
    ext = media.EXT.get(mime) or (name.rsplit(".", 1)[-1].lower()[:8] if "." in name else "bin")
    ext = "".join(c for c in ext if c.isalnum()) or "bin"
    safe = re.sub(r"[^a-z0-9+_-]", "_", coaching.lower())[:40] or "all"
    return f"b/{safe}/{time.strftime('%Y-%m')}/{secrets.token_urlsafe(18)}.{ext}"


def _students_of(d, coaching: str, batches: list[str] | None) -> list[str]:
    """Students we know of (roster / app users) in the coaching, or in any of [batches] of it."""
    q: dict = {"coaching": coaching, "role": {"$nin": ["teacher", "coaching", "admin", "faculty", "mentor"]}}
    if batches:
        q["batches"] = {"$in": batches}
    return [u["_id"] for u in d.users.find(q, projection={"_id": 1}).limit(100_000)]


def _out(b: dict, staff_view: bool = False) -> dict:
    from ..chat import media
    files = []
    for m in b.get("media") or []:
        url = ""
        try:
            url = media.download_link(m["key"]) if media.enabled() else ""
        except Exception:  # noqa: BLE001
            log.warning("broadcast: no link for %s", m.get("key"))
        files.append({"type": m.get("type"), "mime": m.get("mime"), "name": m.get("name", ""),
                      "size": m.get("size", 0), "url": url})
    out = {
        "id": b["_id"],
        "kind": b.get("kind", "message"),
        "kindLabel": KINDS.get(b.get("kind", "message"), "A message"),
        "title": b.get("title", ""),
        "text": b.get("text", ""),
        "media": files,
        "links": b.get("links") or [],
        "senderName": b.get("senderName", ""),
        "senderPhoto": b.get("senderPhoto", ""),
        "direct": (b.get("audience") or {}).get("type") == "student",
        "createdAt": _ms(b.get("createdAt")),
    }
    if staff_view:
        aud = b.get("audience") or {}
        out["audience"] = {
            "type": aud.get("type"),
            "batches": [{"value": v, "label": batch_label(v)} for v in aud.get("batches") or []],
            "students": aud.get("studentNames") or [],
            "studentIds": aud.get("studentIds") or [],
        }
        out["seen"] = int(b.get("seen") or 0)
        out["reached"] = int(b.get("reached") or 0)
    return out


def _clean_links(raw) -> list[dict]:
    links = []
    for item in (raw or [])[:MAX_LINKS]:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not re.match(r"^https?://\S+$", url) or len(url) > 1000:
            continue
        kind = "video" if item.get("type") == "video" else "link"
        links.append({"type": kind, "url": url, "label": str(item.get("label") or "").strip()[:60]})
    return links


def _clean_media(raw, coaching_key_prefix: str, admin: bool) -> list[dict] | None:
    out = []
    for item in (raw or [])[:MAX_MEDIA]:
        if not isinstance(item, dict):
            return None
        key = str(item.get("key") or "")
        if ".." in key or len(key) > 300 or not key.startswith("b/"):
            return None
        if not admin and not key.startswith(coaching_key_prefix):
            return None
        mtype = item.get("type")
        if mtype not in MEDIA_TYPES:
            return None
        out.append({"type": mtype, "key": key, "mime": str(item.get("mime") or "")[:80],
                    "name": str(item.get("name") or "")[:120], "size": int(item.get("size") or 0)})
    return out


# ── staff ────────────────────────────────────────────────────────────────────────────────────

@bp.get("/compose-info")
@limiter.limit("60 per minute")
def compose_info():
    ctx, err = _caller(staff=True)
    if err:
        return err
    d, user = ctx
    from ..chat import media
    counts: dict[str, int] = {}
    try:
        for row in d.users.aggregate([
            {"$match": {"coaching": user.coaching, "batches": {"$exists": True, "$ne": []}}},
            {"$unwind": "$batches"},
            {"$group": {"_id": "$batches", "n": {"$sum": 1}}},
            {"$sort": {"n": -1}},
            {"$limit": 300},
        ]):
            counts[str(row["_id"])] = int(row["n"])
    except Exception:  # noqa: BLE001
        log.exception("broadcast: batch counts failed")
    # The teacher's own batches first, then every other batch of the coaching.
    values = list(dict.fromkeys(list(user.batches) + list(counts.keys())))
    batches = [{"value": v, "label": batch_label(v), "students": counts.get(v, 0), "mine": v in user.batches}
               for v in values]
    whole = d.users.count_documents({"coaching": user.coaching,
                                     "role": {"$nin": ["teacher", "coaching", "admin", "faculty", "mentor"]}})
    return jsonify({
        "coaching": user.coaching,
        "senderName": user.name,
        "isAdmin": user.is_admin,
        "kinds": [{"value": k, "label": v} for k, v in KINDS.items()],
        "batches": batches,
        "coachingStudents": whole,
        "media": media.enabled(),
    })


@bp.post("/media/upload")
@limiter.limit("30 per hour; 10 per minute")
def media_upload():
    ctx, err = _caller(staff=True)
    if err:
        return err
    _, user = ctx
    from ..chat import media
    if not media.enabled():
        return _bad("File storage isn't set up on the server.", 503)
    body = request.get_json(silent=True) or {}
    mtype = body.get("type")
    mime = str(body.get("mime") or "").strip().lower()
    name = str(body.get("name") or "")
    size = int(body.get("size") or 0)
    if mtype not in media.KINDS:
        return _bad("Unknown file type.")
    rule = media.KINDS[mtype]
    if size <= 0 or size > rule["max"]:
        return _bad(f"That file is too big (up to {rule['max'] // (1024 * 1024)} MB).")
    if rule["mimes"] and mime not in rule["mimes"]:
        return _bad("That kind of file can't be sent here.")
    key = _media_key(user.coaching, mime, name)
    return jsonify({"key": key, "uploadUrl": media.upload_link(key, mime, size)})


@bp.get("/students")
@limiter.limit("60 per minute")
def students():
    ctx, err = _caller(staff=True)
    if err:
        return err
    d, user = ctx
    q = str(request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"students": []})
    rx = {"$regex": re.escape(q), "$options": "i"}
    ors = [{"name": rx}, {"phone": rx}, {"email": rx}]
    digits = "".join(ch for ch in q if ch.isdigit())
    if len(digits) >= 4:
        ors.append({"phoneDigits": {"$regex": re.escape(digits[-10:])}})
    if _ID_RE.match(q.lower()):
        ors.append({"_id": q.lower()})
    query: dict = {"$or": ors, "role": {"$nin": ["teacher", "coaching", "admin", "faculty", "mentor"]}}
    if not user.is_admin:
        query["coaching"] = user.coaching
    found = [
        {"id": u["_id"], "name": u.get("name") or "Student", "phone": u.get("phone", ""),
         "email": u.get("email", ""), "coaching": u.get("coaching", ""),
         "batches": [batch_label(b) for b in (u.get("batches") or [])][:4]}
        for u in d.users.find(query, projection={"name": 1, "phone": 1, "email": 1, "coaching": 1, "batches": 1}).limit(20)
    ]
    return jsonify({"students": found})


@bp.post("")
@limiter.limit("30 per hour; 5 per minute")
def send():
    ctx, err = _caller(staff=True)
    if err:
        return err
    d, user = ctx
    body = request.get_json(silent=True) or {}
    kind = body.get("kind") if body.get("kind") in KINDS else "message"
    title = str(body.get("title") or "").strip()[:MAX_TITLE]
    text = str(body.get("text") or "").strip()[:MAX_TEXT]
    links = _clean_links(body.get("links"))
    prefix = f"b/{re.sub(r'[^a-z0-9+_-]', '_', user.coaching.lower())[:40] or 'all'}/"
    files = _clean_media(body.get("media"), prefix, user.is_admin)
    if files is None:
        return _bad("One of the files isn't valid. Attach it again.")
    if not (title or text or files or links):
        return _bad("Write a message or attach something first.")

    aud = body.get("audience") or {}
    a_type = aud.get("type")
    coaching = user.coaching
    if user.is_admin and str(aud.get("coaching") or "").strip():
        coaching = str(aud.get("coaching")).strip().lower()
    audience: dict
    targets: list[str]
    if a_type == "student":
        ids = [str(x).strip().lower() for x in (aud.get("studentIds") or []) if _ID_RE.match(str(x).strip().lower())][:20]
        if not ids:
            return _bad("Pick the student first.")
        found = list(d.users.find({"_id": {"$in": ids}}, projection={"name": 1, "coaching": 1}))
        if not user.is_admin:
            # A teacher reaches only students of their own coaching.
            found = [u for u in found if u.get("coaching") == user.coaching]
            if len(found) != len(ids):
                return _bad("That student isn't in your coaching.", 403)
        known = {u["_id"]: u for u in found}
        audience = {"type": "student", "studentIds": ids,
                    "studentNames": [known.get(i, {}).get("name") or i for i in ids]}
        targets = ids
    elif a_type == "batches":
        batches = [str(b).strip() for b in (aud.get("batches") or []) if str(b).strip()][:50]
        if not batches:
            return _bad("Pick at least one batch.")
        audience = {"type": "batches", "batches": batches}
        targets = _students_of(d, coaching, batches)
    elif a_type == "coaching":
        audience = {"type": "coaching"}
        targets = _students_of(d, coaching, None)
    else:
        return _bad("Choose who gets it.")

    now = _now()
    doc = {
        "_id": secrets.token_hex(12),
        "senderId": user.id,
        "senderName": user.name,
        "senderPhoto": str(body.get("senderPhoto") or "")[:500] if str(body.get("senderPhoto") or "").startswith("http") else "",
        "coaching": coaching,
        "kind": kind,
        "title": title,
        "text": text,
        "media": files,
        "links": links,
        "audience": audience,
        "createdAt": now,
        "expiresAt": now + timedelta(days=KEEP_DAYS),
        "active": True,
        "seen": 0,
        "reached": len(targets),
    }
    d.broadcasts.insert_one(doc)
    try:
        from ..chat import push
        push.send_to_users(targets, {"type": "broadcast", "id": doc["_id"], "title": title or KINDS[kind]})
    except Exception:  # noqa: BLE001
        log.exception("broadcast: push failed")
    log.info("broadcast %s by %s to %s (%d students)", doc["_id"], user.id, audience.get("type"), len(targets))
    return jsonify({"broadcast": _out(doc, staff_view=True)})


@bp.get("/sent")
@limiter.limit("60 per minute")
def sent():
    ctx, err = _caller(staff=True)
    if err:
        return err
    d, user = ctx
    rows = d.broadcasts.find({"senderId": user.id}).sort("createdAt", -1).limit(50)
    return jsonify({"broadcasts": [_out(b, staff_view=True) for b in rows]})


# ── students ─────────────────────────────────────────────────────────────────────────────────

@bp.get("/pending")
@limiter.limit("120 per minute")
def pending():
    ctx, err = _caller()
    if err:
        return err
    d, user = ctx
    now = _now()
    ors = [{"audience.type": "student", "audience.studentIds": user.id}]
    if not user.is_staff:
        ors.append({"coaching": user.coaching, "audience.type": "coaching"})
        if user.batches:
            ors.append({"coaching": user.coaching, "audience.type": "batches",
                        "audience.batches": {"$in": list(user.batches)}})
    rows = list(d.broadcasts.find({"active": True, "expiresAt": {"$gt": now}, "$or": ors})
                .sort("createdAt", 1).limit(30))
    if not rows:
        return jsonify({"broadcasts": []})
    seen = {s["b"] for s in d.broadcast_seen.find(
        {"u": user.id, "b": {"$in": [b["_id"] for b in rows]}}, projection={"b": 1})}
    return jsonify({"broadcasts": [_out(b) for b in rows if b["_id"] not in seen][:10]})


@bp.post("/<bid>/seen")
@limiter.limit("120 per minute")
def mark_seen(bid):
    ctx, err = _caller()
    if err:
        return err
    d, user = ctx
    if not re.match(r"^[a-f0-9]{24}$", bid or ""):
        return _bad("Unknown broadcast.", 404)
    res = d.broadcast_seen.update_one({"_id": f"{bid}:{user.id}"},
                                      {"$setOnInsert": {"b": bid, "u": user.id, "at": _now()}}, upsert=True)
    if res.upserted_id is not None:
        d.broadcasts.update_one({"_id": bid}, {"$inc": {"seen": 1}})
    return jsonify({"ok": True})


def ensure_indexes() -> None:
    d = _db()
    if d is None:
        return
    try:
        d.broadcasts.create_index([("coaching", 1), ("active", 1), ("createdAt", 1)])
        d.broadcasts.create_index([("audience.studentIds", 1)])
        d.broadcasts.create_index([("senderId", 1), ("createdAt", -1)])
        d.broadcast_seen.create_index([("u", 1), ("b", 1)])
    except Exception:  # noqa: BLE001
        log.warning("broadcast: could not create indexes")
