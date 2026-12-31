"""NEET Dost score: each student's Score Check result and later score snapshots, kept on the server
so the score belongs to the account (same on every phone, survives a reinstall).

Stored in MongoDB (the chat's database), like the streak: the SQL tables are recreated on deploy.

Collections:
  neet_scores   one document per snapshot: userId, at, source (check|practice|recheck), mid, low,
                high, target, rankLow, rankHigh, focus[], recommendations[], answers{}, results[]
  neet_users    _id <userId>; latest (the newest snapshot, without results), firstAt, updatedAt

Calls (Authorization: Bearer <Acadza token>, the same token the app already has):
  POST /api/neet/score             one snapshot; a repeat with the same clientId is stored once
  GET  /api/neet/score/latest      the newest snapshot, or {"latest": null}
  GET  /api/neet/score/history     up to 90 snapshots, newest last (for the chart)
  POST /api/neet/events            a batch of app events (Score Check, Today's plan); each has an id
                                   and a resend is stored once. Collection neet_events:
                                   userId, id, name, at (phone time), receivedAt, props{}
  GET  /api/neet/events/mine       the caller's last 200 events (to check tracking from the app side)
  POST /api/neet/rooms/heartbeat   "I'm on duty in this room" every minute during a Study Mode session;
                                   returns the room's live count and everyone on duty (neet_presence,
                                   rows expire 150 s after the last heartbeat)
  POST /api/neet/rooms/leave       the session ended
  GET  /api/neet/rooms             live rooms, busiest first
  GET  /api/neet/leaderboard       this week (Monday, India time): marks gained in the NEET score,
                                   then minutes on duty; top 50 and the caller's own place
  POST /api/neet/practice          one submitted Practice Dost test: practiceId, level (EASY/MEDIUM/HARD),
                                   correct, attempted, total, submittedAt; stored once per test
                                   (neet_practice, _id "<userId>:<practiceId>")
  GET  /api/neet/board             the weekly questions board: ?tab=overall|easy|medium|hard and
                                   optional ?w=1,2,3 (points per Easy/Medium/Hard correct answer for
                                   Overall); top 50, the caller's place and the gap to the one above
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from flask import Blueprint, g, jsonify, request

from ..extensions import limiter

log = logging.getLogger(__name__)

bp = Blueprint("neet", __name__, url_prefix="/api/neet")

MAX_LIST = 60           # answers / results / focus items kept per snapshot
MAX_HISTORY = 90
SOURCES = {"check", "practice", "recheck"}


def _db():
    from ..chat import settings
    if not settings.ENABLED:
        return None
    from ..chat.mongo import db
    return db()


_indexed = False


def _ensure_indexes(d) -> None:
    global _indexed
    if _indexed:
        return
    from pymongo import ASCENDING
    d.neet_scores.create_index([("userId", ASCENDING), ("at", ASCENDING)])
    d.neet_scores.create_index([("userId", ASCENDING), ("clientId", ASCENDING)], unique=True, sparse=True)
    d.neet_events.create_index([("userId", ASCENDING), ("id", ASCENDING)], unique=True)
    d.neet_events.create_index([("name", ASCENDING), ("at", ASCENDING)])
    # Study rooms: a presence row per student, removed by MongoDB itself once it expires.
    d.neet_presence.create_index([("expireAt", ASCENDING)], expireAfterSeconds=0)
    d.neet_presence.create_index([("room", ASCENDING), ("expireAt", ASCENDING)])
    # Weekly questions board: tests by week.
    d.neet_practice.create_index([("at", ASCENDING)])
    _indexed = True


def _caller():
    """(database, user id) or a ready error response."""
    d = _db()
    if d is None:
        return None, (jsonify({"error": "unavailable", "message": "NEET score sync is off on this server."}), 503)
    from ..chat.auth import AuthError, verify_token
    try:
        user = verify_token(request.headers.get("Authorization", ""))
    except AuthError as exc:
        return None, (jsonify({"error": "unauthorized", "reason": str(exc)}), 401)
    g.neet_user = user   # for _caller_user (the board's names) without checking the token twice
    try:
        _ensure_indexes(d)
    except Exception:  # noqa: BLE001  the calls still work without the index
        log.warning("neet: could not create index")
    return (d, user.id), None


def _int(v, lo: int = 0, hi: int = 720) -> int:
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return lo


def _text(v, limit: int = 120) -> str:
    return str(v or "").strip()[:limit]


def _clean_focus(items) -> list[dict]:
    out = []
    for f in (items if isinstance(items, list) else [])[:MAX_LIST]:
        if isinstance(f, dict):
            out.append({"name": _text(f.get("name")), "subject": _text(f.get("subject"), 20),
                        "gain": _int(f.get("gain")), "questions": _int(f.get("questions"), 0, 200),
                        "minutes": _int(f.get("minutes"), 0, 600)})
    return out


def _clean_recs(items) -> list[dict]:
    out = []
    for r in (items if isinstance(items, list) else [])[:MAX_LIST]:
        if isinstance(r, dict):
            out.append({"chapter": _text(r.get("chapter")), "tool": _text(r.get("tool"), 30),
                        "reason": _text(r.get("reason"), 30), "gain": _int(r.get("gain")),
                        "minutes": _int(r.get("minutes"), 0, 600)})
    return out


MAX_RESULTS = 600      # answers behind a score: the check plus tests from the plan (newest kept)


def _clean_results(items) -> list[dict]:
    out = []
    for r in (items if isinstance(items, list) else [])[-MAX_RESULTS:]:
        if isinstance(r, dict):
            out.append({"questionId": _text(r.get("questionId"), 80), "chapter": _text(r.get("chapter")),
                        "subject": _text(r.get("subject"), 20), "difficulty": _text(r.get("difficulty"), 10),
                        "correct": bool(r.get("correct")), "seconds": _int(r.get("seconds"), 0, 3600)})
    return out


def _public(doc: dict | None) -> dict | None:
    if not doc:
        return None
    doc = dict(doc)
    doc.pop("_id", None)
    doc.pop("userId", None)
    if isinstance(doc.get("at"), datetime):
        doc["at"] = doc["at"].isoformat()
    return doc


@bp.post("/score")
@limiter.limit("30 per minute")
def save_score():
    who, err = _caller()
    if err:
        return err
    d, uid = who
    body = request.get_json(force=True, silent=True) or {}
    now = datetime.now(timezone.utc)
    snap = {
        "userId": uid,
        "at": now,
        "source": body.get("source") if body.get("source") in SOURCES else "check",
        "mid": _int(body.get("mid")), "low": _int(body.get("low")), "high": _int(body.get("high")),
        "target": _int(body.get("target")),
        "rankLow": _int(body.get("rankLow"), 0, 5_000_000), "rankHigh": _int(body.get("rankHigh"), 0, 5_000_000),
        "focus": _clean_focus(body.get("focus")),
        "recommendations": _clean_recs(body.get("recommendations")),
        "answers": {(_text(k, 30)): _int(v, 0, 20) for k, v in (body.get("answers") or {}).items()}
        if isinstance(body.get("answers"), dict) else {},
        "results": _clean_results(body.get("results")),
    }
    client_id = _text(body.get("clientId"), 64)
    if client_id:
        snap["clientId"] = client_id
        if d.neet_scores.find_one({"userId": uid, "clientId": client_id}, {"_id": 1}):
            return jsonify({"ok": True, "duplicate": True})
    d.neet_scores.insert_one(snap)
    latest = {k: v for k, v in snap.items() if k not in ("results", "userId", "_id")}
    d.neet_users.update_one(
        {"_id": uid},
        {"$set": {"latest": latest, "updatedAt": now}, "$setOnInsert": {"firstAt": now}},
        upsert=True,
    )
    return jsonify({"ok": True, "latest": _public(latest)})


@bp.get("/score/latest")
@limiter.limit("60 per minute")
def latest_score():
    who, err = _caller()
    if err:
        return err
    d, uid = who
    doc = d.neet_users.find_one({"_id": uid}) or {}
    return jsonify({"ok": True, "latest": _public(doc.get("latest"))})


@bp.get("/score/history")
@limiter.limit("30 per minute")
def history():
    who, err = _caller()
    if err:
        return err
    d, uid = who
    rows = list(d.neet_scores.find(
        {"userId": uid},
        projection={"_id": 0, "at": 1, "mid": 1, "low": 1, "high": 1, "target": 1, "source": 1},
    ).sort("at", -1).limit(MAX_HISTORY))
    rows.reverse()
    return jsonify({"ok": True, "history": [_public(r) for r in rows]})


# ── Tracking ────────────────────────────────────────────────────────────────────────────────────
EVENT_NAMES = {
    "check_start", "check_done", "check_save_tap", "invite_open", "check_again",
    "plan_shown", "plan_open", "plan_step", "plan_back", "score_update", "plan_sheet", "plan_done",
    "reminder_set", "reminder_permission", "reminder_sent", "reminder_open", "streak_day",
    "focus_start", "focus_end", "focus_setup", "shorts_setting", "shorts_blocked", "board_open",
    # Weekly questions board, and the test series offers.
    "board_tab", "board_practice", "board_practice_open",
    "ts_offer_shown", "ts_offer_open", "ts_offer_choose", "ts_owned_open", "locked_card_shown",
}
MAX_EVENTS = 100
MAX_PROPS = 20


def _clean_props(e: dict) -> dict:
    out = {}
    for k, v in list(e.items())[:MAX_PROPS + 3]:
        if k in ("id", "name", "at"):
            continue
        key = _text(k, 30)
        if isinstance(v, bool) or isinstance(v, (int, float)):
            out[key] = v
        elif isinstance(v, list):
            out[key] = [_text(x, 120) for x in v[:20]]
        else:
            out[key] = _text(v, 200)
        if len(out) >= MAX_PROPS:
            break
    return out


@bp.post("/events")
@limiter.limit("60 per minute")
def save_events():
    who, err = _caller()
    if err:
        return err
    d, uid = who
    body = request.get_json(force=True, silent=True) or {}
    items = body.get("events") if isinstance(body.get("events"), list) else []
    now = datetime.now(timezone.utc)
    docs = []
    for e in items[:MAX_EVENTS]:
        if not isinstance(e, dict):
            continue
        name = _text(e.get("name"), 40)
        eid = _text(e.get("id"), 64)
        if name not in EVENT_NAMES or not eid:
            continue
        try:
            at = datetime.fromtimestamp(int(e.get("at")) / 1000, tz=timezone.utc)
        except (TypeError, ValueError, OverflowError, OSError):
            at = now
        docs.append({"userId": uid, "id": eid, "name": name, "at": at, "receivedAt": now, "props": _clean_props(e)})
    stored = 0
    if docs:
        from pymongo.errors import BulkWriteError
        try:
            stored = len(d.neet_events.insert_many(docs, ordered=False).inserted_ids)
        except BulkWriteError as exc:  # repeats (same id) are skipped, the rest are stored
            stored = exc.details.get("nInserted", 0)
    return jsonify({"ok": True, "stored": stored, "received": len(docs)})


@bp.get("/events/mine")
@limiter.limit("30 per minute")
def my_events():
    who, err = _caller()
    if err:
        return err
    d, uid = who
    rows = list(d.neet_events.find({"userId": uid}, projection={"_id": 0, "userId": 0}).sort("at", -1).limit(200))
    for r in rows:
        for k in ("at", "receivedAt"):
            if isinstance(r.get(k), datetime):
                r[k] = r[k].isoformat()
    return jsonify({"ok": True, "events": rows})


# ── Study rooms and this week's board ──────────────────────────────────────────────────────────
IST = timezone(timedelta(hours=5, minutes=30))
PRESENCE_SECONDS = 150          # a missed heartbeat or two is fine; then the student drops out of the room
BOARD_SIZE = 50
BOARD_SCAN = 5000               # students looked at for one board (enough for now; move to a nightly job past this)


def _caller_user():
    """(database, user) or a ready error response; also keeps the student's name for the board."""
    who, err = _caller()
    if err:
        return None, err
    d, uid = who
    user = getattr(g, "neet_user", None)
    if user is not None and getattr(user, "named", False):
        d.neet_users.update_one({"_id": uid}, {"$set": {"name": _text(user.name, 60)}}, upsert=True)
    return (d, uid), None


def _room_key(v) -> str:
    key = "".join(ch for ch in str(v or "").lower() if ch.isalnum() or ch in ":_- ")[:60].strip()
    return key or "all"


def _short_name(name: str) -> str:
    parts = [p for p in str(name or "").split() if p]
    if not parts:
        return "NEET aspirant"
    return parts[0][:20] + (f" {parts[1][0].upper()}." if len(parts) > 1 else "")


def _live_counts(d, room: str, now: datetime) -> tuple[int, int]:
    return (d.neet_presence.count_documents({"room": room, "expireAt": {"$gt": now}}),
            d.neet_presence.count_documents({"expireAt": {"$gt": now}}))


@bp.post("/rooms/heartbeat")
@limiter.limit("30 per minute")
def room_heartbeat():
    who, err = _caller_user()
    if err:
        return err
    d, uid = who
    body = request.get_json(force=True, silent=True) or {}
    now = datetime.now(timezone.utc)
    room = _room_key(body.get("room"))
    d.neet_presence.update_one({"_id": uid}, {"$set": {
        "room": room, "label": _text(body.get("label"), 80), "sessionId": _text(body.get("sessionId"), 64),
        "expireAt": now + timedelta(seconds=PRESENCE_SECONDS), "updatedAt": now,
    }}, upsert=True)
    in_room, total = _live_counts(d, room, now)
    return jsonify({"ok": True, "room": {"key": room, "count": in_room}, "total": total})


@bp.post("/rooms/leave")
@limiter.limit("30 per minute")
def room_leave():
    who, err = _caller()
    if err:
        return err
    d, uid = who
    d.neet_presence.delete_one({"_id": uid})
    return jsonify({"ok": True})


@bp.get("/rooms")
@limiter.limit("30 per minute")
def rooms():
    who, err = _caller()
    if err:
        return err
    d, _uid = who
    now = datetime.now(timezone.utc)
    rows = list(d.neet_presence.aggregate([
        {"$match": {"expireAt": {"$gt": now}}},
        {"$group": {"_id": "$room", "label": {"$first": "$label"}, "count": {"$sum": 1}}},
        {"$sort": {"count": -1}}, {"$limit": 30},
    ]))
    return jsonify({"ok": True, "rooms": [{"key": r["_id"], "label": r.get("label") or "", "count": r["count"]} for r in rows],
                    "total": sum(r["count"] for r in rows)})


@bp.get("/leaderboard")
@limiter.limit("20 per minute")
def leaderboard():
    who, err = _caller_user()
    if err:
        return err
    d, uid = who
    now_ist = datetime.now(IST)
    week_start = (now_ist - timedelta(days=now_ist.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    start = week_start.astimezone(timezone.utc)

    # Marks gained: latest score this week minus the score just before the week (or the first one in it).
    latest = {r["_id"]: r for r in d.neet_scores.aggregate([
        {"$match": {"at": {"$gte": start}}}, {"$sort": {"at": 1}},
        {"$group": {"_id": "$userId", "first": {"$first": "$mid"}, "last": {"$last": "$mid"}}},
        {"$limit": BOARD_SCAN},
    ])}
    gains = {}
    for u, r in latest.items():
        before = d.neet_scores.find_one({"userId": u, "at": {"$lt": start}}, {"mid": 1}, sort=[("at", -1)])
        base = before["mid"] if before else r["first"]
        gains[u] = max(0, int(r["last"]) - int(base))

    # Minutes on duty: Study Mode sessions finished this week.
    minutes = {r["_id"]: int(r["m"]) for r in d.neet_events.aggregate([
        {"$match": {"name": "focus_end", "at": {"$gte": start}}},
        {"$group": {"_id": "$userId", "m": {"$sum": "$props.minutes"}}},
        {"$limit": BOARD_SCAN},
    ])}

    users = set(gains) | set(minutes)
    names = {doc["_id"]: doc.get("name", "") for doc in d.neet_users.find({"_id": {"$in": list(users)}}, {"name": 1})}
    ranked = sorted(users, key=lambda u: (-gains.get(u, 0), -minutes.get(u, 0)))
    ranked = [u for u in ranked if gains.get(u, 0) > 0 or minutes.get(u, 0) > 0]

    def row(i, u):
        return {"rank": i + 1, "name": _short_name(names.get(u, "")), "gain": gains.get(u, 0),
                "minutes": minutes.get(u, 0), "me": u == uid}

    rows = [row(i, u) for i, u in enumerate(ranked[:BOARD_SIZE])]
    me = next((row(i, u) for i, u in enumerate(ranked) if u == uid), None)
    return jsonify({"ok": True, "weekStart": week_start.date().isoformat(), "rows": rows, "me": me})


# ── Weekly questions board ───────────────────────────────────────────────────────────────────────
# Counts correct answers in submitted Practice Dost tests, by the level the student chose for the
# test. A test counts in the week it was submitted (its own submit time, India week from Monday).

LEVELS = ("EASY", "MEDIUM", "HARD")
DEFAULT_WEIGHTS = (1, 2, 3)
MAX_QUESTIONS = 200


def _level(v) -> str:
    t = str(v or "").upper()
    if "EASY" in t:
        return "EASY"
    if "HARD" in t or "TOUGH" in t:
        return "HARD"
    return "MEDIUM"


def _when(v, now: datetime) -> datetime:
    """The test's submit time (ISO, UTC) or now; never in the future."""
    try:
        t = datetime.fromisoformat(str(v).strip()[:19]).replace(tzinfo=timezone.utc)
        return min(t, now)
    except (TypeError, ValueError):
        return now


def _week(now_ist: datetime) -> tuple[datetime, datetime]:
    start = (now_ist - timedelta(days=now_ist.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + timedelta(days=7)


def _weights(raw) -> tuple[int, int, int]:
    try:
        w = tuple(max(0, min(10, int(x))) for x in str(raw).split(","))
        return w if len(w) == 3 else DEFAULT_WEIGHTS
    except (TypeError, ValueError):
        return DEFAULT_WEIGHTS


@bp.post("/practice")
@limiter.limit("30 per minute")
def save_practice():
    who, err = _caller_user()
    if err:
        return err
    d, uid = who
    body = request.get_json(force=True, silent=True) or {}
    practice_id = _text(body.get("practiceId"), 64)
    if not practice_id:
        return jsonify({"error": "bad_request", "message": "practiceId is required"}), 400
    total = _int(body.get("total"), 0, MAX_QUESTIONS)
    attempted = min(_int(body.get("attempted"), 0, MAX_QUESTIONS), total or MAX_QUESTIONS)
    correct = min(_int(body.get("correct"), 0, MAX_QUESTIONS), attempted)
    now = datetime.now(timezone.utc)
    res = d.neet_practice.update_one({"_id": f"{uid}:{practice_id}"}, {"$setOnInsert": {
        "userId": uid, "practiceId": practice_id, "level": _level(body.get("level")),
        "correct": correct, "attempted": attempted, "total": total,
        "at": _when(body.get("submittedAt"), now), "receivedAt": now,
    }}, upsert=True)
    return jsonify({"ok": True, "counted": res.upserted_id is not None})


@bp.get("/board")
@limiter.limit("20 per minute")
def questions_board():
    who, err = _caller_user()
    if err:
        return err
    d, uid = who
    tab = str(request.args.get("tab") or "overall").lower()
    if tab not in ("overall", "easy", "medium", "hard"):
        tab = "overall"
    weights = _weights(request.args.get("w", ""))
    start_ist, end_ist = _week(datetime.now(IST))
    start, end = start_ist.astimezone(timezone.utc), end_ist.astimezone(timezone.utc)

    sums = {}
    for r in d.neet_practice.aggregate([
        {"$match": {"at": {"$gte": start, "$lt": end}}},
        {"$group": {"_id": {"u": "$userId", "l": "$level"}, "c": {"$sum": "$correct"}, "last": {"$max": "$at"}}},
        {"$limit": BOARD_SCAN * 3},
    ]):
        u, lvl = r["_id"]["u"], r["_id"]["l"]
        e = sums.setdefault(u, {"EASY": 0, "MEDIUM": 0, "HARD": 0, "last": r["last"]})
        e[lvl if lvl in LEVELS else "MEDIUM"] += int(r["c"])
        e["last"] = max(e["last"], r["last"])

    def score(e: dict) -> int:
        if tab == "overall":
            return sum(e[l] * w for l, w in zip(LEVELS, weights))
        return e[tab.upper()]

    # Most points first; on a tie, whoever got there first.
    ranked = sorted((u for u, e in sums.items() if score(e) > 0), key=lambda u: (-score(sums[u]), sums[u]["last"]))
    names = {doc["_id"]: doc.get("name", "") for doc in d.neet_users.find({"_id": {"$in": ranked[:BOARD_SIZE] + [uid]}}, {"name": 1})}

    def row(i, u):
        e = sums[u]
        return {"rank": i + 1, "name": _short_name(names.get(u, "")), "score": score(e),
                "easy": e["EASY"], "medium": e["MEDIUM"], "hard": e["HARD"], "me": u == uid}

    rows = [row(i, u) for i, u in enumerate(ranked[:BOARD_SIZE])]
    me = None
    if uid in sums and uid in ranked:
        i = ranked.index(uid)
        me = row(i, uid)
        me["toPass"] = (score(sums[ranked[i - 1]]) - me["score"] + 1) if i > 0 else 0
    return jsonify({"ok": True, "tab": tab, "weights": list(weights), "weekStart": start_ist.date().isoformat(),
                    "endsAt": end.isoformat(), "players": len(ranked), "rows": rows, "me": me})
