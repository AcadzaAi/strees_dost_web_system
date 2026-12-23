"""Sales activity: what students look at in the app's course and test series pages, mailed to the
sales team as a PDF, so they can call the students who showed interest.

The Acadza Android app sends what a student opens and taps on these pages: the VIJETA course page,
Anshul Sir's courses (Recorded / Live tabs), Early Starter, the drawer's Test Series page and its
tabs, the test series planner tabs (students who already own a series), any Buy / checkout it
opens, and a finished payment. Nothing from tests, chats or anything else is sent.

Each time BATCH different students have activity not yet mailed, those students go out together
in one PDF (name, phone, email, coaching, course, what they already own, and everything they did,
with the time). BATCH is Firebase homeConfig/brands/acadza/salesActivity/batchStudents (default 10), so it can go up or down
at any time without a redeploy. …/salesActivity/enabled = false stops collecting and mailing.

Render settings:
  SALES_REPORT_EMAILS   who gets the PDF (comma separated, any number)
  BREVO_API_KEY, BREVO_SENDER_EMAIL   the same Brevo account the complaint copies use
  FIREBASE_DB_URL       optional: the Realtime Database the settings are read from

MongoDB (the chat's database):
  sales_events   u, at, kind (screen|tab|tap|page|checkout|paid), where, what, detail, batch
  sales_people   _id = user id; name, phone, email, coaching, course, owns[], pending, firstAt, lastAt
  sales_batches  one per mailed PDF: at, students, events, to, ok, error
  sales_state    {_id: "lock", until}: only one PDF is built at a time

Calls (Authorization: Bearer <Acadza token>):
  POST /api/activity            student: {profile: {...}, events: [{at, kind, where, what, detail}]}
  POST /api/activity/send-now   admin: mail the waiting students now, however many (for testing)
"""
from __future__ import annotations

import base64
import html
import io
import logging
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
from flask import Blueprint, jsonify, request

from ..extensions import limiter

log = logging.getLogger(__name__)

bp = Blueprint("activity", __name__, url_prefix="/api/activity")

SALES_TO = [
    a for a in dict.fromkeys(x.strip().lower() for x in os.getenv("SALES_REPORT_EMAILS", "").split(","))
    if a and "@" in a
]
BREVO_API_KEY = os.getenv("BREVO_API_KEY", "").strip()
BREVO_SENDER = os.getenv("BREVO_SENDER_EMAIL", "").strip()
FIREBASE_DB_URL = os.getenv(
    "FIREBASE_DB_URL", "https://acadza-dost-default-rtdb.asia-southeast1.firebasedatabase.app"
).strip().rstrip("/")

# Under homeConfig, which the database rules let anyone read (a new top-level node is refused).
SETTINGS_PATH = "homeConfig/brands/acadza/salesActivity"
DEFAULT_BATCH = 10
MAX_EVENTS_PER_CALL = 200
MAX_STUDENTS_PER_PDF = 150
MAX_ROWS_PER_STUDENT = 80
KINDS = {"screen", "tab", "tap", "page", "checkout", "paid"}
IST = timezone(timedelta(hours=5, minutes=30))

# Brand colours: deep blue, blue, orange.
DEEP = "#0B3BC4"
BLUE = "#3D56F0"
ORANGE = "#E06A19"


# ── helpers ──────────────────────────────────────────────────────────────────────────────────

def _db():
    from ..chat import settings
    if not settings.ENABLED:
        return None
    from ..chat.mongo import db
    return db()


def _now() -> datetime:
    return datetime.utcnow()


def _text(v, limit: int) -> str:
    return " ".join(str(v or "").split())[:limit]


_cfg: dict = {"at": 0.0, "value": {}}


def config() -> dict:
    """Firebase homeConfig/brands/acadza/salesActivity (public read), kept 5 minutes. {enabled, batch}."""
    now = time.time()
    if now - _cfg["at"] > 300:
        value = {}
        try:
            res = requests.get(f"{FIREBASE_DB_URL}/{SETTINGS_PATH}.json", timeout=8)
            if res.status_code == 200 and isinstance(res.json(), dict):
                value = res.json()
        except Exception:  # noqa: BLE001
            log.warning("activity: could not read salesActivity from Firebase; keeping defaults")
        _cfg.update(at=now, value=value)
    v = _cfg["value"]
    try:
        batch = max(1, int(float(v.get("batchStudents", DEFAULT_BATCH))))
    except (TypeError, ValueError):
        batch = DEFAULT_BATCH
    return {"enabled": v.get("enabled", True) is not False, "batch": batch}


def _clean_event(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "").strip().lower()
    if kind not in KINDS:
        return None
    try:
        at = datetime.utcfromtimestamp(int(raw.get("at")) / 1000)
    except (TypeError, ValueError, OverflowError, OSError):
        at = _now()
    # A phone with a wrong clock: never in the future, never older than a week.
    at = min(max(at, _now() - timedelta(days=7)), _now())
    return {
        "kind": kind,
        "at": at,
        "where": _text(raw.get("where"), 80),
        "what": _text(raw.get("what"), 120),
        "detail": _text(raw.get("detail"), 200),
    }


# ── calls ────────────────────────────────────────────────────────────────────────────────────

@bp.post("")
@limiter.limit("60 per minute")
def record():
    d = _db()
    if d is None:
        return jsonify({"error": "unavailable"}), 503
    if not config()["enabled"]:
        return jsonify({"ok": True, "stored": 0, "off": True})
    from ..chat.auth import AuthError, verify_token
    try:
        user = verify_token(request.headers.get("Authorization", ""))
    except AuthError as exc:
        return jsonify({"error": "unauthorized", "reason": str(exc)}), 401
    if user.is_staff:
        return jsonify({"ok": True, "stored": 0})            # teachers' browsing isn't a lead

    body = request.get_json(silent=True) or {}
    events = [e for e in map(_clean_event, (body.get("events") or [])[:MAX_EVENTS_PER_CALL]) if e]
    if not events:
        return jsonify({"ok": True, "stored": 0})
    p = body.get("profile") if isinstance(body.get("profile"), dict) else {}
    owns = [_text(x, 40) for x in (p.get("owns") or []) if _text(x, 40)][:20]

    for e in events:
        e.update(u=user.id, batch=None)
    d.sales_events.insert_many(events)
    first = min(e["at"] for e in events)
    last = max(e["at"] for e in events)
    d.sales_people.update_one(
        {"_id": user.id},
        {
            "$set": {
                # The verified account's name and coaching; phone and email as the app has them.
                "name": user.name if user.named else (_text(p.get("name"), 80) or user.name),
                "coaching": user.coaching,
                "phone": _text(p.get("phone"), 30),
                "email": _text(p.get("email"), 120),
                "course": _text(p.get("course"), 40),
                "owns": owns,
                "pending": True,
            },
            "$min": {"firstAt": first},
            "$max": {"lastAt": last},
        },
        upsert=True,
    )
    threading.Thread(target=maybe_send, daemon=True).start()
    return jsonify({"ok": True, "stored": len(events)})


@bp.post("/send-now")
@limiter.limit("10 per minute")
def send_now():
    d = _db()
    if d is None:
        return jsonify({"error": "unavailable"}), 503
    from ..chat.auth import AuthError, verify_token
    try:
        user = verify_token(request.headers.get("Authorization", ""))
    except AuthError as exc:
        return jsonify({"error": "unauthorized", "reason": str(exc)}), 401
    if not user.is_admin:
        return jsonify({"error": "forbidden"}), 403
    return jsonify(send_batch(force=True))


# ── the PDF batches ──────────────────────────────────────────────────────────────────────────

def maybe_send() -> None:
    try:
        send_batch(force=False)
    except Exception:  # noqa: BLE001
        log.exception("activity: batch failed")


def _lock(d) -> bool:
    from pymongo.errors import DuplicateKeyError
    now = _now()
    try:
        # Matches only a free (expired) lock; with none there yet, it is created. A lock that is
        # held doesn't match, the upsert then collides on _id, and that is "busy".
        d.sales_state.find_one_and_update(
            {"_id": "lock", "until": {"$lt": now}},
            {"$set": {"until": now + timedelta(minutes=5)}},
            upsert=True,
        )
        return True
    except DuplicateKeyError:
        return False                                          # another worker is building one


def _unlock(d) -> None:
    d.sales_state.update_one({"_id": "lock"}, {"$set": {"until": _now() - timedelta(seconds=1)}})


def send_batch(force: bool) -> dict:
    d = _db()
    if d is None:
        return {"sent": False, "reason": "no database"}
    cfg = config()
    if not cfg["enabled"] and not force:
        return {"sent": False, "reason": "off in Firebase"}
    waiting = d.sales_people.count_documents({"pending": True})
    if waiting == 0 or (waiting < cfg["batch"] and not force):
        return {"sent": False, "reason": f"{waiting} of {cfg['batch']} students waiting"}
    if not SALES_TO:
        log.warning("activity: %s students waiting but SALES_REPORT_EMAILS is empty", waiting)
        return {"sent": False, "reason": "SALES_REPORT_EMAILS is empty"}
    if not (BREVO_API_KEY and BREVO_SENDER):
        log.warning("activity: BREVO_API_KEY / BREVO_SENDER_EMAIL missing; no sales PDF")
        return {"sent": False, "reason": "Brevo is not set up"}
    if not _lock(d):
        return {"sent": False, "reason": "another PDF is being sent"}
    batch_id = secrets.token_hex(8)
    started = _now()
    try:
        people = list(d.sales_people.find({"pending": True}).sort("lastAt", 1).limit(MAX_STUDENTS_PER_PDF))
        ids = [p["_id"] for p in people]
        events = list(d.sales_events.find({"u": {"$in": ids}, "batch": None}).sort("at", 1))
        if events:
            d.sales_events.update_many({"_id": {"$in": [e["_id"] for e in events]}}, {"$set": {"batch": batch_id}})
        by_user: dict[str, list[dict]] = {}
        for e in events:
            by_user.setdefault(e["u"], []).append(e)
        people = [p for p in people if by_user.get(p["_id"])]
        if not people:
            d.sales_people.update_many({"_id": {"$in": ids}, "lastAt": {"$lte": started}}, {"$set": {"pending": False}})
            return {"sent": False, "reason": "nothing new"}

        pdf = build_pdf(people, by_user, started)
        ok, error = _mail(people, by_user, pdf, started)
        d.sales_batches.insert_one({
            "_id": batch_id, "at": started, "students": len(people), "events": len(events),
            "to": SALES_TO, "ok": ok, "error": error,
        })
        if ok:
            # A student who did something new while this was being sent stays waiting for the next one.
            d.sales_people.update_many({"_id": {"$in": ids}, "lastAt": {"$lte": started}}, {"$set": {"pending": False}})
            log.info("activity: sales PDF %s sent: %s students, %s events", batch_id, len(people), len(events))
            return {"sent": True, "students": len(people), "events": len(events)}
        # Not sent: the events go back in the queue for the next try.
        d.sales_events.update_many({"batch": batch_id}, {"$set": {"batch": None}})
        return {"sent": False, "reason": error}
    finally:
        _unlock(d)


# ── what the PDF says ────────────────────────────────────────────────────────────────────────

# The app's own screens and the website's pages, in words the sales team uses.
PAGE_NAMES = {
    "/acadza-test-series": "Test series page",
    "/test-series": "Test series page",
    "/early-starter": "Early Starter page",
    "/vijeta": "VIJETA course page",
    "/livecourses": "Live course page",
    "/courses": "Courses page",
}
GROUP_NAMES = {"chapterwise": "Chapterwise tests", "minor": "Minor tests", "major": "Major tests"}


def _when(dt: datetime) -> str:
    local = dt.replace(tzinfo=timezone.utc).astimezone(IST)
    return local.strftime("%d %b, %I:%M %p").lstrip("0").replace(" 0", " ").replace("AM", "am").replace("PM", "pm")


def _row(e: dict) -> tuple[str, str, str]:
    kind, where, what, detail = e["kind"], e.get("where", ""), e.get("what", ""), e.get("detail", "")
    if kind == "page":
        name = PAGE_NAMES.get(what.rstrip("/").lower(), what)
        return where or "Web page", f"Went to {name}", detail
    if kind == "tab":
        return where, f"Tab: {GROUP_NAMES.get(what.lower(), what)}", detail
    if kind == "tap":
        return where, f"Tapped \u201c{what}\u201d", detail
    if kind == "checkout":
        return where, "Opened checkout (Buy)", what or detail
    if kind == "paid":
        return where or "Checkout", "PAYMENT DONE", what or detail
    return where or what, "Opened", detail


def _rows(events: list[dict]) -> list[tuple[datetime, str, str, str, str]]:
    """Time, where, what, detail, kind. The same thing twice in a row (a re-render, a double tap
    within a minute) shows once."""
    out: list = []
    for e in events:
        where, what, detail = _row(e)
        if out and out[-1][1:4] == (where, what, detail) and (e["at"] - out[-1][0]).total_seconds() < 60:
            continue
        out.append((e["at"], where, what, detail, e["kind"]))
    return out


def _lead(events: list[dict]) -> str:
    kinds = {e["kind"] for e in events}
    if "paid" in kinds:
        return "paid"
    if "checkout" in kinds:
        return "buy"
    return "browsed"


LEAD_ORDER = {"buy": 0, "browsed": 1, "paid": 2}
LEAD_LABEL = {"buy": "Tapped Buy, not paid", "browsed": "Browsed", "paid": "Paid"}


def build_pdf(people: list[dict], by_user: dict[str, list[dict]], at: datetime) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    deep, blue, orange = colors.HexColor(DEEP), colors.HexColor(BLUE), colors.HexColor(ORANGE)
    ink, grey, line = colors.HexColor("#0F172A"), colors.HexColor("#475569"), colors.HexColor("#E2E8F0")
    s_title = ParagraphStyle("t", fontName="Helvetica-Bold", fontSize=17, textColor=colors.white, leading=21)
    s_sub = ParagraphStyle("s", fontName="Helvetica", fontSize=9.5, textColor=colors.white, leading=13)
    s_name = ParagraphStyle("n", fontName="Helvetica-Bold", fontSize=12.5, textColor=ink, leading=16)
    s_info = ParagraphStyle("i", fontName="Helvetica", fontSize=9, textColor=grey, leading=12.5)
    s_cell = ParagraphStyle("c", fontName="Helvetica", fontSize=8.5, textColor=ink, leading=11, alignment=TA_LEFT)
    s_hot = ParagraphStyle("h", parent=s_cell, fontName="Helvetica-Bold", textColor=orange)
    s_head = ParagraphStyle("hd", parent=s_cell, fontName="Helvetica-Bold", textColor=colors.white)

    def esc(v) -> str:
        return html.escape(str(v or ""))

    people = sorted(people, key=lambda p: (LEAD_ORDER[_lead(by_user[p["_id"]])], -by_user[p["_id"]][-1]["at"].timestamp()))
    counts = {k: sum(1 for p in people if _lead(by_user[p["_id"]]) == k) for k in LEAD_ORDER}

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm,
                            topMargin=12 * mm, bottomMargin=12 * mm,
                            title="Student activity for sales", author="Student activity")
    width = A4[0] - 28 * mm
    story: list = []

    header = Table([[Paragraph("Student activity for sales", s_title)],
                    [Paragraph(f"{len(people)} students \u00b7 sent {esc(_when(at))} (IST) \u00b7 "
                               f"{counts['buy']} tapped Buy without paying \u00b7 {counts['browsed']} browsed \u00b7 "
                               f"{counts['paid']} paid", s_sub)]], colWidths=[width])
    header.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), deep),
        ("LEFTPADDING", (0, 0), (-1, -1), 12), ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 0), (0, 0), 10), ("BOTTOMPADDING", (0, -1), (-1, -1), 10),
    ]))
    story += [header, Spacer(1, 4 * mm)]

    # One line per student first: who to call, at a glance.
    summary = [[Paragraph(h, s_head) for h in ("#", "Student", "Phone", "Status", "Last seen")]]
    for i, p in enumerate(people, 1):
        ev = by_user[p["_id"]]
        lead = _lead(ev)
        summary.append([
            Paragraph(str(i), s_cell), Paragraph(esc(p.get("name")), s_cell),
            Paragraph(esc(p.get("phone") or "-"), s_cell),
            Paragraph(esc(LEAD_LABEL[lead]), s_hot if lead == "buy" else s_cell),
            Paragraph(esc(_when(ev[-1]["at"])), s_cell),
        ])
    t = Table(summary, colWidths=[8 * mm, width * 0.36, width * 0.2, width * 0.22, None], repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), blue),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F5F7FF")]),
        ("LINEBELOW", (0, 0), (-1, -1), 0.4, line),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    story += [t, Spacer(1, 6 * mm)]

    for i, p in enumerate(people, 1):
        ev = by_user[p["_id"]]
        lead = _lead(ev)
        info = [f"Phone: <b>{esc(p.get('phone') or '-')}</b>", f"Email: {esc(p.get('email') or '-')}",
                f"Coaching: {esc(p.get('coaching') or '-')}", f"Course: {esc(p.get('course') or '-')}"]
        owns = ", ".join(p.get("owns") or []) or "nothing yet"
        badge_color = ORANGE if lead == "buy" else (DEEP if lead == "paid" else BLUE)
        head = [
            Paragraph(f"{i}. {esc(p.get('name'))} &nbsp;<font color='{badge_color}' size='9'>"
                      f"\u2022 {esc(LEAD_LABEL[lead])}</font>", s_name),
            Paragraph(" &nbsp;\u00b7&nbsp; ".join(info), s_info),
            Paragraph(f"Already owns: {esc(owns)} &nbsp;\u00b7&nbsp; Student ID: {esc(p['_id'])}", s_info),
            Spacer(1, 2 * mm),
        ]
        rows = _rows(ev)
        hidden = max(0, len(rows) - MAX_ROWS_PER_STUDENT)
        rows = rows[-MAX_ROWS_PER_STUDENT:]
        data = [[Paragraph(h, s_head) for h in ("Time (IST)", "Where", "What they did", "Details")]]
        for at_, where, what, detail, kind in rows:
            st = s_hot if kind in ("checkout", "paid") else s_cell
            data.append([Paragraph(esc(_when(at_)), s_cell), Paragraph(esc(where), s_cell),
                         Paragraph(esc(what), st), Paragraph(esc(detail), s_cell)])
        tbl = Table(data, colWidths=[width * 0.17, width * 0.25, width * 0.33, None], repeatRows=1)
        tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), deep),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F8FAFC")]),
            ("LINEBELOW", (0, 0), (-1, -1), 0.4, line),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 3), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]))
        block = head + [tbl]
        if hidden:
            block.append(Paragraph(f"(+{hidden} earlier actions not shown)", s_info))
        story.append(KeepTogether(block[:4]))
        story += block[4:] + [Spacer(1, 7 * mm)]

    def footer(canvas, doc_):
        canvas.saveState()
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(grey)
        canvas.drawRightString(A4[0] - 14 * mm, 7 * mm, f"Page {doc_.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()


def _mail(people: list[dict], by_user: dict, pdf: bytes, at: datetime) -> tuple[bool, str]:
    rows = "".join(
        "<tr>"
        f"<td style='padding:6px 10px;'>{html.escape(str(p.get('name') or ''))}</td>"
        f"<td style='padding:6px 10px;'>{html.escape(str(p.get('phone') or '-'))}</td>"
        f"<td style='padding:6px 10px;color:{ORANGE if _lead(by_user[p['_id']]) == 'buy' else '#0f172a'};'>"
        f"{LEAD_LABEL[_lead(by_user[p['_id']])]}</td>"
        "</tr>"
        for p in sorted(people, key=lambda p: LEAD_ORDER[_lead(by_user[p["_id"]])])
    )
    page = (
        f"<div style='font-family:Arial,sans-serif;color:#0f172a;'>"
        f"<div style='background:{DEEP};color:#fff;padding:14px 16px;font-size:18px;font-weight:bold;'>"
        f"Student activity for sales</div>"
        f"<p>{len(people)} students looked at courses or test series in the app. Everything each one "
        f"opened and tapped, with phone and email, is in the attached PDF.</p>"
        f"<table style='border-collapse:collapse;font-size:14px;'>"
        f"<tr style='background:{BLUE};color:#fff;'><th style='padding:6px 10px;text-align:left;'>Student</th>"
        f"<th style='padding:6px 10px;text-align:left;'>Phone</th><th style='padding:6px 10px;text-align:left;'>Status</th></tr>"
        f"{rows}</table></div>"
    )
    stamp = at.replace(tzinfo=timezone.utc).astimezone(IST)
    try:
        res = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={"api-key": BREVO_API_KEY, "accept": "application/json", "content-type": "application/json"},
            json={
                "sender": {"name": "Student activity", "email": BREVO_SENDER},
                "to": [{"email": a} for a in SALES_TO],
                "subject": f"Student activity: {len(people)} students ({stamp.strftime('%d %b, %I:%M %p')})",
                "htmlContent": page,
                "attachment": [{
                    "name": f"student-activity-{stamp.strftime('%Y%m%d-%H%M')}.pdf",
                    "content": base64.b64encode(pdf).decode(),
                }],
            },
            timeout=60,
        )
        if res.status_code >= 300:
            log.error("activity: Brevo answered %s: %s", res.status_code, res.text[:300])
            return False, f"Brevo answered {res.status_code}"
        return True, ""
    except Exception as exc:  # noqa: BLE001
        log.exception("activity: Brevo failed")
        return False, str(exc)[:200]


def ensure_indexes() -> None:
    d = _db()
    if d is None:
        return
    try:
        from pymongo import ASCENDING
        d.sales_events.create_index([("u", ASCENDING), ("batch", ASCENDING), ("at", ASCENDING)])
        d.sales_events.create_index([("batch", ASCENDING)])
        d.sales_people.create_index([("pending", ASCENDING), ("lastAt", ASCENDING)])
        # Sent events are kept 90 days, then MongoDB removes them.
        d.sales_events.create_index([("at", ASCENDING)], expireAfterSeconds=90 * 24 * 3600, name="at_ttl")
    except Exception:  # noqa: BLE001
        log.warning("activity: could not create indexes")
