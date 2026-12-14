"""Live classes: what the app can do, and the rules.

A class, as stored:
    meetingNumber, title, subject, description, startMs, startIso, duration (minutes),
    coaching, batches [] (empty = every student of the coaching),
    hostUserId, hostName, zoomHostUser, passcode, joinUrl,
    state: scheduled | live | ended | cancelled, createdAt, updatedAt, startedAt, endedAt

The passcode and join link go out only in a join ticket, to someone allowed in.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from . import zoom_api as zoom
from .auth import LiveUser
from .errors import LiveError, bad_request, conflict, forbidden, gone, not_found
from .sdk_token import sdk_init_token
from .settings import settings
from .store import get_store

MIN = 60_000
# Students may join this long before the start (the class waits for the teacher).
JOIN_OPENS_MIN = 15
# A class that was never started is over this long after its planned end.
UNSTARTED_GRACE_MIN = 30
# A live class nobody ended (no webhook) counts as over this long after its planned end.
LIVE_GRACE_MIN = 180
LIST_DAYS_BACK = 14
PAST_LIMIT = 30
_MEETING_ID = re.compile(r"^\d{9,12}$")


def now_ms() -> int:
    return int(time.time() * 1000)


def _as_list(v) -> list:
    if isinstance(v, list):
        return [x for x in v if x is not None]
    if isinstance(v, dict):  # Firebase turns some arrays into {"0": ...}
        return list(v.values())
    return []


def _end_ms(c: dict) -> int:
    return int(c["startMs"]) + int(c["duration"]) * MIN


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(settings.TIMEZONE)
    except Exception:  # noqa: BLE001  no tz database: India time
        return timezone(timedelta(hours=5, minutes=30))


def when(ms: int) -> str:
    """'14 Dec, 5:30 pm' in the class time zone."""
    d = datetime.fromtimestamp(ms / 1000, tz=_tz())
    hour = d.hour % 12 or 12
    return f"{d.day} {d.strftime('%b')}, {hour}:{d.minute:02d} {'am' if d.hour < 12 else 'pm'}"


def status_of(c: dict, now: Optional[int] = None) -> str:
    now = now_ms() if now is None else now
    state = c.get("state")
    if state == "cancelled":
        return "cancelled"
    if state == "ended":
        return "ended"
    if state == "live":
        return "ended" if now > _end_ms(c) + LIVE_GRACE_MIN * MIN else "live"
    return "ended" if now > _end_ms(c) + UNSTARTED_GRACE_MIN * MIN else "scheduled"


def can_host(c: dict, user: LiveUser) -> bool:
    return c.get("coaching") == user.coaching and (
        c.get("hostUserId") == user.id or user.is_admin or (user.role == "coaching" and user.is_staff)
    )


def can_see(c: dict, user: LiveUser) -> bool:
    """Teachers see every class of their coaching; students the ones for their batches."""
    if c.get("coaching") != user.coaching:
        return False
    if user.is_staff:
        return True
    batches = _as_list(c.get("batches"))
    return not batches or any(b in user.batches for b in batches)


def _view(c: dict, user: LiveUser, now: int) -> dict:
    return {
        "id": str(c["meetingNumber"]),
        "title": c.get("title", ""),
        "subject": c.get("subject") or "",
        "description": c.get("description") or "",
        "startTime": iso(c["startMs"]),
        "durationMin": c["duration"],
        "endsAt": iso(_end_ms(c)),
        "joinOpensAt": iso(int(c["startMs"]) - JOIN_OPENS_MIN * MIN),
        "status": status_of(c, now),
        "started": bool(c.get("startedAt")),
        "hostName": c.get("hostName") or "",
        "batches": _as_list(c.get("batches")),
        "canHost": can_host(c, user),
    }


# ── input ────────────────────────────────────────────────────────────────────────────────────

def _text(v, field: str, *, min_len: int = 0, max_len: int) -> str:
    if v is None:
        v = ""
    if not isinstance(v, str):
        raise bad_request("INVALID_INPUT", f"{field} must be text.")
    s = re.sub(r"\s+", " ", v.strip())
    if len(s) < min_len:
        raise bad_request("INVALID_INPUT", f"Please add {field.lower()}." if min_len == 1
                          else f"{field} needs at least {min_len} letters.")
    if len(s) > max_len:
        raise bad_request("INVALID_INPUT", f"{field} can be at most {max_len} letters.")
    return s


def _parse_time(v) -> Optional[int]:
    if not isinstance(v, str) or not v.strip():
        return None
    s = v.strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    try:
        d = datetime.fromisoformat(s)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=_tz())
    return int(d.timestamp() * 1000)


def _read_class(body: dict, *, partial: bool = False) -> dict:
    out: dict = {}
    if not partial or "title" in body:
        out["title"] = _text(body.get("title"), "Title", min_len=3, max_len=120)
    if not partial or "subject" in body:
        out["subject"] = _text(body.get("subject"), "Subject", max_len=40)
    if not partial or "description" in body:
        out["description"] = _text(body.get("description"), "Description", max_len=500)
    if not partial or "durationMin" in body:
        d = body.get("durationMin", 60)
        if d is None:
            d = 60
        if isinstance(d, str) and d.strip().isdigit():
            d = int(d.strip())
        if isinstance(d, bool) or not isinstance(d, (int, float)) or int(d) != d or not 15 <= d <= 300:
            raise bad_request("INVALID_DURATION", "A class can be 15 minutes to 5 hours long.")
        out["duration"] = int(d)
    if not partial or "startTime" in body:
        now = now_ms()
        raw = body.get("startTime")
        t = now if raw in (None, "") else _parse_time(raw)
        if t is None:
            raise bad_request("INVALID_START", "Please pick a start date and time.")
        if t < now - 5 * MIN:
            raise bad_request("START_IN_PAST", "That time has already passed. Please pick a later time.")
        if t > now + 180 * 24 * 60 * MIN:
            raise bad_request("START_TOO_FAR", "Classes can be scheduled up to 6 months ahead.")
        out["startMs"] = max(t, now)
    if not partial or "batches" in body:
        b = body.get("batches")
        if b is None:
            b = []
        if not isinstance(b, list) or len(b) > 50 or any(
            not isinstance(x, str) or not x.strip() or len(x) > 80 for x in b
        ):
            raise bad_request("INVALID_BATCHES", "Please pick the batches again.")
        out["batches"] = list(dict.fromkeys(x.strip() for x in b))
    return out


# ── who hosts on Zoom ────────────────────────────────────────────────────────────────────────

def _zoom_host_for(user: LiveUser) -> str:
    cfg = get_store().host_config()
    return (cfg.get("hostUsers") or {}).get(user.id) \
        or (cfg.get("coachingHosts") or {}).get(user.coaching) \
        or settings.DEFAULT_HOST_USER


def _assert_host_free(zoom_host_user: str, start_ms: int, duration: int, except_id=None) -> None:
    """One Zoom licence runs one meeting at a time: refuse a class that overlaps another on it."""
    end = start_ms + duration * MIN
    for o in get_store().for_host(zoom_host_user, start_ms - 6 * 60 * MIN):
        if str(o["meetingNumber"]) == str(except_id):
            continue
        if status_of(o) in ("scheduled", "live") and o["startMs"] < end + 5 * MIN \
                and start_ms < _end_ms(o) + 5 * MIN:
            raise conflict("HOST_BUSY",
                           f'"{o.get("title", "")}" ({when(o["startMs"])}) is already on at that time. '
                           "Please pick another time.")


def _load_for(user: LiveUser, class_id) -> dict:
    c = get_store().get(class_id) if _MEETING_ID.match(str(class_id)) else None
    if not c or not can_see(c, user):
        raise not_found("CLASS_NOT_FOUND", "This class is not available any more.")
    return c


def _assert_host(c: dict, user: LiveUser) -> None:
    if not can_host(c, user):
        raise forbidden("NOT_HOST", "Only the teacher who scheduled this class can do that.")


# ── what the app calls ───────────────────────────────────────────────────────────────────────

def list_classes(user: LiveUser) -> dict:
    store = get_store()
    now = now_ms()
    rows = [c for c in store.for_coaching(user.coaching, now - LIST_DAYS_BACK * 24 * 60 * MIN)
            if can_see(c, user)]

    # Without the webhook, a class nobody ended would look live for hours: ask Zoom about a few.
    for c in [c for c in rows if c.get("state") == "live" and now > _end_ms(c)][:3]:
        try:
            m = zoom.get_meeting(c["meetingNumber"])
            if not m or m.get("status") != "started":
                c["state"], c["endedAt"] = "ended", now
                store.update(c["meetingNumber"], {"state": "ended", "endedAt": now})
        except Exception:  # noqa: BLE001  keep what we have
            pass

    views = [_view(c, user, now) for c in rows]
    by = lambda s: [v for v in views if v["status"] == s]  # noqa: E731
    return {
        "me": {"name": user.name, "role": user.role, "canSchedule": user.is_staff},
        "live": sorted(by("live"), key=lambda v: v["startTime"]),
        "upcoming": sorted(by("scheduled"), key=lambda v: v["startTime"]),
        "past": sorted([v for v in views if v["status"] in ("ended", "cancelled")],
                       key=lambda v: v["startTime"], reverse=True)[:PAST_LIMIT],
        "serverTime": iso(now),
    }


def schedule_class(user: LiveUser, body: dict) -> dict:
    """A teacher creates a class: for later (startTime), or startNow: true to start it this
    minute. Starting now also returns the host's join ticket, so the app opens Zoom at once."""
    if not user.is_staff:
        raise forbidden("TEACHER_ONLY", "Only teachers can schedule classes.")
    start_now = body.get("startNow") is True
    data = _read_class({**body, "startTime": None} if start_now else body)
    zoom_host_user = _zoom_host_for(user)
    _assert_host_free(zoom_host_user, data["startMs"], data["duration"])

    m = zoom.create_meeting(zoom_host_user, title=data["title"], description=data["description"],
                            start_iso=iso(data["startMs"]), duration=data["duration"])
    now = now_ms()
    record = {
        "meetingNumber": m["meetingNumber"],
        **data,
        "startIso": iso(data["startMs"]),
        "coaching": user.coaching,
        "hostUserId": user.id,
        "hostName": user.name,
        "zoomHostUser": zoom_host_user,
        "passcode": m["passcode"],
        "joinUrl": m["joinUrl"],
        "state": "scheduled",
        "createdAt": now,
        "updatedAt": now,
    }
    try:
        get_store().put(record)
    except Exception:
        # Never leave a Zoom meeting nobody can see.
        try:
            zoom.delete_meeting(m["meetingNumber"])
        except Exception:  # noqa: BLE001
            pass
        raise
    if not start_now:
        return {"class": _view(record, user, now)}
    ticket = join_ticket(user, record["meetingNumber"], "host")
    return {"class": _view({**record, "state": "live", "startedAt": now}, user, now_ms()), "ticket": ticket}


def update_class(user: LiveUser, class_id, body: dict) -> dict:
    c = _load_for(user, class_id)
    _assert_host(c, user)
    if status_of(c) != "scheduled":
        raise conflict("NOT_EDITABLE", "Only a class that has not started can be changed.")
    data = _read_class(body, partial=True)
    nxt = {**c, **data}
    if "startMs" in data or "duration" in data:
        _assert_host_free(c["zoomHostUser"], nxt["startMs"], nxt["duration"], c["meetingNumber"])

    ok = zoom.update_meeting(c["meetingNumber"], title=data.get("title"), description=data.get("description"),
                             start_iso=iso(data["startMs"]) if "startMs" in data else None,
                             duration=data.get("duration"))
    store = get_store()
    if not ok:
        store.update(c["meetingNumber"], {"state": "cancelled", "updatedAt": now_ms()})
        raise gone("CLASS_GONE", "This class was removed in Zoom. Please schedule it again.")
    patch = {**data, "updatedAt": now_ms()}
    if "startMs" in data:
        patch["startIso"] = iso(data["startMs"])
    store.update(c["meetingNumber"], patch)
    return _view({**c, **patch}, user, now_ms())


def cancel_class(user: LiveUser, class_id) -> dict:
    c = _load_for(user, class_id)
    _assert_host(c, user)
    status = status_of(c)
    if status == "live":
        raise conflict("CLASS_LIVE", "This class is on right now. End it first.")
    if status != "scheduled":
        raise conflict("NOT_EDITABLE", "This class is already over.")
    zoom.delete_meeting(c["meetingNumber"])
    get_store().update(c["meetingNumber"], {"state": "cancelled", "updatedAt": now_ms()})
    return {"id": str(c["meetingNumber"]), "status": "cancelled"}


def end_class(user: LiveUser, class_id) -> dict:
    c = _load_for(user, class_id)
    _assert_host(c, user)
    try:
        zoom.end_meeting(c["meetingNumber"])
    except LiveError:
        pass  # already over in Zoom
    now = now_ms()
    get_store().update(c["meetingNumber"], {"state": "ended", "endedAt": now, "updatedAt": now})
    return {"id": str(c["meetingNumber"]), "status": "ended"}


def join_ticket(user: LiveUser, class_id, as_: Optional[str]) -> dict:
    """Everything the phone needs to open the class in Zoom: the SDK token, the meeting number and
    passcode, the name to show, and for the host the ZAK that makes them host."""
    c = _load_for(user, class_id)
    now = now_ms()
    status = status_of(c, now)
    # "auto": opened by its meeting ID: the class's teacher starts it, everyone else joins.
    as_host = as_ == "host" or (as_ == "auto" and can_host(c, user) and c.get("state") != "ended")

    if status == "cancelled":
        raise gone("CLASS_CANCELLED", "This class was cancelled.")
    zak = None
    if as_host:
        _assert_host(c, user)
        if c.get("state") == "ended":
            raise gone("CLASS_ENDED", "You ended this class. Schedule a new one to teach again.")
        zak = zoom.get_zak(c["zoomHostUser"])
        if c.get("state") != "live":
            get_store().update(c["meetingNumber"], {"state": "live", "startedAt": now, "updatedAt": now})
    else:
        if status == "ended":
            raise gone("CLASS_ENDED", "This class is over.")
        opens = int(c["startMs"]) - JOIN_OPENS_MIN * MIN
        if status != "live" and now < opens:
            raise conflict("TOO_EARLY",
                           f"You can join from {when(opens)}, {JOIN_OPENS_MIN} minutes before the class.",
                           {"opensAt": iso(opens)})

    sdk = sdk_init_token()
    ticket = {
        "id": str(c["meetingNumber"]),
        "title": c.get("title", ""),
        "meetingNumber": str(c["meetingNumber"]),
        "passcode": c.get("passcode") or "",
        "displayName": user.name,
        "role": "host" if as_host else "attendee",
        "sdkToken": sdk["token"],
        "sdkTokenExpiresAt": sdk["expiresAt"],
        # Only for phones that cannot run the SDK: opens the class in the Zoom app or browser.
        "joinUrl": c.get("joinUrl") or "",
        # Students cannot share their screen; the teacher can.
        "allowShare": as_host or user.is_staff,
    }
    if zak:
        ticket["zak"] = zak
    return ticket


def on_zoom_event(event: str, obj: Optional[dict]) -> bool:
    """Zoom webhook: meeting.started / meeting.ended keep the live badge right."""
    mid = str((obj or {}).get("id") or "")
    if not _MEETING_ID.match(mid):
        return False
    store = get_store()
    c = store.get(mid)
    if not c or c.get("state") == "cancelled":
        return False
    now = now_ms()
    if event == "meeting.started":
        store.update(mid, {"state": "live", "startedAt": c.get("startedAt") or now, "updatedAt": now})
    elif event == "meeting.ended":
        store.update(mid, {"state": "ended", "endedAt": now, "updatedAt": now})
    else:
        return False
    return True
