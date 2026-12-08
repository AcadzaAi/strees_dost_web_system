"""Daily streak, kept on the server so it survives a reinstall and is the same on every phone.

The app still counts on the phone first (it works offline); this is the copy that lasts.
Stored in MongoDB (the chat's database): the SQL tables are recreated on every deploy
(init_db.py), Mongo is not.

Collections:
  streak_days   _id "<userId>|<yyyy-mm-dd>"; userId, date, attempted, correct,
                events (the last ids counted, so a retried send is never counted twice)
  streak_users  _id <userId>; since (the first day kept by correct answers, the earliest seen)

Calls (Authorization: Bearer <Acadza token>, the same token the app already has):
  POST /api/streak/record  {eventId, date, attempted, correct}      one finished test
  POST /api/streak/sync    {events: [...], days: [...], since}      anything not sent yet +
                                                                     what this phone already has
  GET  /api/streak?from=yyyy-mm-dd                                   the days (web / other apps)
Every call answers {ok, since, days: [{date, attempted, correct}]}.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from flask import Blueprint, jsonify, request

from ..extensions import limiter

log = logging.getLogger(__name__)

bp = Blueprint("streak", __name__, url_prefix="/api/streak")

IST = ZoneInfo("Asia/Kolkata")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
KEEP_EVENTS = 50          # ids remembered per day for "already counted"
MAX_PER_EVENT = 1000      # questions in one test, more than any real test
MAX_DAYS_BACK = 400       # history a phone may upload / ask for
MAX_EVENTS = 200          # unsent tests in one sync


def _today() -> datetime:
    return datetime.now(IST)


def _valid_date(value, days_back: int = MAX_DAYS_BACK) -> str | None:
    """yyyy-mm-dd between days_back ago and tomorrow (a phone's clock can be a little ahead of IST)."""
    s = str(value or "").strip()
    if not DATE_RE.match(s):
        return None
    try:
        d = datetime.strptime(s, "%Y-%m-%d").date()
    except ValueError:
        return None
    today = _today().date()
    if d > today + timedelta(days=1) or d < today - timedelta(days=days_back):
        return None
    return s


def _count(value) -> int:
    try:
        return max(0, min(MAX_PER_EVENT, int(value)))
    except (TypeError, ValueError):
        return 0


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
    d.streak_days.create_index([("userId", ASCENDING), ("date", ASCENDING)])
    _indexed = True


def _caller():
    """(database, user id) or a ready error response."""
    d = _db()
    if d is None:
        return None, (jsonify({"error": "unavailable", "message": "Streak sync is off on this server."}), 503)
    from ..chat.auth import AuthError, verify_token
    try:
        user = verify_token(request.headers.get("Authorization", ""))
    except AuthError as exc:
        return None, (jsonify({"error": "unauthorized", "reason": str(exc)}), 401)
    try:
        _ensure_indexes(d)
    except Exception:  # noqa: BLE001  the calls still work without the index
        log.warning("streak: could not create index")
    return (d, user.id), None


def _add_event(d, uid: str, ev: dict) -> None:
    """One finished test, added to its day once, however many times it is sent."""
    from pymongo.errors import DuplicateKeyError
    date = _valid_date(ev.get("date"), days_back=MAX_DAYS_BACK)
    eid = str(ev.get("eventId") or ev.get("id") or "").strip()[:64]
    attempted = _count(ev.get("attempted"))
    correct = min(_count(ev.get("correct")), attempted)
    if not date or not eid or attempted <= 0:
        return
    try:
        d.streak_days.update_one(
            {"_id": f"{uid}|{date}", "events": {"$ne": eid}},
            {
                "$inc": {"attempted": attempted, "correct": correct},
                "$push": {"events": {"$each": [eid], "$slice": -KEEP_EVENTS}},
                "$set": {"updatedAt": datetime.utcnow()},
                "$setOnInsert": {"userId": uid, "date": date},
            },
            upsert=True,
        )
    except DuplicateKeyError:
        pass  # the day already has this test: counted before


def _merge_day(d, uid: str, day: dict) -> None:
    """What a phone counted before it could send it: a day is never lowered, only raised."""
    date = _valid_date(day.get("date"))
    attempted = _count(day.get("attempted"))
    correct = min(_count(day.get("correct")), attempted)
    if not date or attempted <= 0:
        return
    d.streak_days.update_one(
        {"_id": f"{uid}|{date}"},
        {
            "$max": {"attempted": attempted, "correct": correct},
            "$set": {"updatedAt": datetime.utcnow()},
            "$setOnInsert": {"userId": uid, "date": date, "events": []},
        },
        upsert=True,
    )


def _merge_since(d, uid: str, since) -> str | None:
    s = _valid_date(since, days_back=3650)
    doc = d.streak_users.find_one({"_id": uid}) or {}
    current = doc.get("since")
    if s and (not current or s < current):
        d.streak_users.update_one({"_id": uid}, {"$set": {"since": s}}, upsert=True)
        return s
    return current


def _answer(d, uid: str, since: str | None, from_date: str | None = None):
    start = from_date or (_today().date() - timedelta(days=MAX_DAYS_BACK)).isoformat()
    rows = d.streak_days.find(
        {"userId": uid, "date": {"$gte": start}},
        projection={"_id": 0, "date": 1, "attempted": 1, "correct": 1},
    ).sort("date", 1)
    days = [{"date": r["date"], "attempted": int(r.get("attempted") or 0), "correct": int(r.get("correct") or 0)}
            for r in rows]
    return jsonify({"ok": True, "since": since, "days": days})


@bp.post("/record")
@limiter.limit("60 per minute")
def record():
    who, err = _caller()
    if err:
        return err
    d, uid = who
    body = request.get_json(force=True, silent=True) or {}
    _add_event(d, uid, body)
    return _answer(d, uid, _merge_since(d, uid, body.get("since")))


@bp.post("/sync")
@limiter.limit("30 per minute")
def sync():
    who, err = _caller()
    if err:
        return err
    d, uid = who
    body = request.get_json(force=True, silent=True) or {}
    events = body.get("events") if isinstance(body.get("events"), list) else []
    days = body.get("days") if isinstance(body.get("days"), list) else []
    # Unsent tests first (added once each), then what the phone already showed (never lowers a day).
    for ev in events[:MAX_EVENTS]:
        if isinstance(ev, dict):
            _add_event(d, uid, ev)
    for day in days[:MAX_DAYS_BACK + 2]:
        if isinstance(day, dict):
            _merge_day(d, uid, day)
    return _answer(d, uid, _merge_since(d, uid, body.get("since")))


@bp.get("")
@limiter.limit("60 per minute")
def days():
    who, err = _caller()
    if err:
        return err
    d, uid = who
    from_date = _valid_date(request.args.get("from"))
    doc = d.streak_users.find_one({"_id": uid}) or {}
    return _answer(d, uid, doc.get("since"), from_date)
