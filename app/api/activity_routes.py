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
import re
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
# A student is mailed only once they have gone quiet this long (or paid): never half-way through buying.
DEFAULT_QUIET_MIN = 5
MAX_EVENTS_PER_CALL = 200
MAX_STUDENTS_PER_PDF = 150
MAX_ROWS_PER_STUDENT = 80
# checkout: the app's payment screen opened; pay: "Pay ₹…" tapped; payfail: the payment window was closed
# or failed; leftcheckout: went back from the payment screen without paying.
KINDS = {"screen", "tab", "tap", "page", "checkout", "pay", "payfail", "leftcheckout", "paid"}
IST = timezone(timedelta(hours=5, minutes=30))

TITLE = "Acadza Students Activity"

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
    try:
        quiet = max(0, int(float(v.get("quietMinutes", DEFAULT_QUIET_MIN))))
    except (TypeError, ValueError):
        quiet = DEFAULT_QUIET_MIN
    return {"enabled": v.get("enabled", True) is not False, "batch": batch, "quiet": quiet}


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
    # Only courses they don't have yet go to sales.
    owned = owned_courses(owns, user.batches)
    events = drop_owned(events, owned)
    if not events:
        return jsonify({"ok": True, "stored": 0})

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
                "ownedCourses": sorted(owned),
                "pending": True,
                **({"paidAt": last} if any(e["kind"] == "paid" for e in events) else {}),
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
    # Ready: quiet for cfg["quiet"] minutes, or paid. Someone still moving through the pages waits.
    ready_q = {"pending": True, "$or": [{"lastAt": {"$lte": _now() - timedelta(minutes=cfg["quiet"])}},
                                        {"paidAt": {"$gte": datetime(2000, 1, 1)}}]}
    if force:
        ready_q = {"pending": True}
    waiting = d.sales_people.count_documents(ready_q)
    if waiting == 0 or (waiting < cfg["batch"] and not force):
        return {"sent": False, "reason": f"{waiting} of {cfg['batch']} students ready"}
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
        people = list(d.sales_people.find(ready_q).sort("lastAt", 1).limit(MAX_STUDENTS_PER_PDF))
        ids = [p["_id"] for p in people]
        events = list(d.sales_events.find({"u": {"$in": ids}, "batch": None}).sort("at", 1))
        if events:
            d.sales_events.update_many({"_id": {"$in": [e["_id"] for e in events]}}, {"$set": {"batch": batch_id}})
        by_user: dict[str, list[dict]] = {}
        for e in events:
            by_user.setdefault(e["u"], []).append(e)
        # Bought one of these courses while waiting: that course is left out now too.
        owned_of = {p["_id"]: set(p.get("ownedCourses") or []) for p in people}
        by_user = {u: kept for u, ev in by_user.items() if (kept := drop_owned(ev, owned_of.get(u, set())))}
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
            d.sales_people.update_many({"_id": {"$in": ids}, "lastAt": {"$lte": started}},
                                       {"$set": {"pending": False}, "$unset": {"paidAt": ""}})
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
    "/anshul-sir-course-purchases": "Anshul Sir courses page (batches & plans)",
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
        name = PAGE_NAMES.get(what.split("#")[0].rstrip("/").lower(), what)
        return where or "Web page", f"Went to {name}", what if name != what else ""
    if kind == "tab":
        return where, f"Tab: {GROUP_NAMES.get(what.lower(), what)}", detail
    if kind == "tap":
        return where, f"Tapped \u201c{what}\u201d", ""
    if kind == "checkout":
        return where, "Reached the payment screen", what or detail
    if kind == "pay":
        return "Payment screen", f"Tapped \u201c{what or 'Pay'}\u201d", detail
    if kind == "payfail":
        return "Payment screen", what or "Payment not completed", detail
    if kind == "leftcheckout":
        return "Payment screen", "Went back without paying", detail
    if kind == "paid":
        return where or "Payment screen", "PAYMENT DONE", what or detail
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


# How far a student got, in order. A tap counts by what its button says on the site:
# "Batches", "See all three plans", "Compare", "Explore VIJETA" = looked at batches / plans;
# "Buy VIJETA: ₹4,719", "Join Apex Prime" = tapped Buy.
STEPS = ["browsed", "batches", "buy", "checkout", "pay", "paid"]
STEP_LABEL = {
    "browsed": "Only browsed",
    "batches": "Looked at batches / plans",
    "buy": "Tapped Buy, didn't reach payment",
    "checkout": "Reached payment, didn't tap Pay",
    "pay": "Tapped Pay, payment not completed",
    "paid": "Paid",
}
FUNNEL = [("batches", "Saw batches / plans"), ("checkout", "Reached payment screen"),
          ("pay", "Tapped Pay"), ("paid", "Paid")]
_BATCH_WORDS = re.compile(r"\b(batch(es)?|plans?|compare|explore|syllabus|see all|view all|details|know more)\b", re.I)
_BUY_WORDS = re.compile(r"\b(buy|join|enrol+|subscribe|purchase|get started|add to cart|checkout|book)\b", re.I)
_BATCH_PAGES = ("batch", "plan", "purchase", "test-series", "vijeta", "early-starter", "livecourse")


def _step_of(e: dict) -> str | None:
    kind, what = e["kind"], e.get("what", "")
    if kind in ("paid",):
        return "paid"
    if kind in ("pay", "payfail"):
        return "pay"
    if kind in ("checkout", "leftcheckout"):
        return "checkout"
    if kind == "tap":
        if _BUY_WORDS.search(what):
            return "buy"
        if _BATCH_WORDS.search(what):
            return "batches"
    if kind == "page" and any(w in what.lower() for w in _BATCH_PAGES):
        return "batches"
    if kind == "tab":
        return "batches"
    return None


def _furthest(events: list[dict]) -> str:
    best = 0
    for e in events:
        st = _step_of(e)
        if st:
            best = max(best, STEPS.index(st))
    return STEPS[best]


def _reached(events: list[dict], step: str) -> bool:
    return STEPS.index(_furthest(events)) >= STEPS.index(step)


def _lead(events: list[dict]) -> str:
    return _furthest(events)


def _interest(events: list[dict]) -> str:
    """What they were about to buy: the payment screen's product, else the last Buy button."""
    for e in reversed(events):
        if e["kind"] in ("pay", "paid") and e.get("detail"):
            return e["detail"]
    for e in reversed(events):
        if e["kind"] == "tap" and _BUY_WORDS.search(e.get("what", "")):
            return e["what"]
    for e in reversed(events):
        if e["kind"] == "checkout" and e.get("what"):
            return e["what"]
    return ""


def _stopped(events: list[dict]) -> str:
    """The last thing they did, in words."""
    where, what, _ = _row(events[-1])
    return f"{what} ({where})" if where and where not in what else what


# ── course by course ────────────────────────────────────────────────────────────────────────
# Which course an action was about, from the button's words, the page, the checkout's coupon or the
# payment screen's product. Checked longest first ("Apex Prime" before "Apex", "Main + Advanced"
# before "Main"). Letters and digits only, so "JEE Main + Advanced", "jee-main-advanced-2027" and
# "ACADZAJEEMAINSADVANCE27" all match.
COURSES = [
    ("apexprime", "Apex Prime"),
    ("apex", "Apex"),
    ("vijeta", "VIJETA"),
    ("earlystarter", "Early Starter"),
    ("mainsadvance", "JEE Main + Advanced test series"),
    ("mainadvance", "JEE Main + Advanced test series"),
    ("jeeadvance", "JEE Advanced test series"),
    ("jeemain", "JEE Main test series"),
    ("bitsat", "BITSAT test series"),
    ("neet", "NEET test series"),
    ("phoenix", "VIJETA"),
    ("titan", "VIJETA"),
]
GENERAL = "Other pages"
_ALNUM = re.compile(r"[^a-z0-9]")


def _course_in(text: str) -> str | None:
    t = _ALNUM.sub("", (text or "").lower())
    for key, label in COURSES:
        if key in t:
            return label
    return None


def _course_of(e: dict) -> str | None:
    """The button / product first, then the page it happened on."""
    return _course_in(f"{e.get('what', '')} {e.get('detail', '')}") or _course_in(e.get("where", ""))


# Screens only a buyer can open (their own VIJETA lectures, their test series planner, their live
# course): never a lead, always left out.
OWNED_SCREENS = ("VIJETA course (owned)", "Test series:", "Live course")
_BATCH_RE = re.compile(r"^(.+?)Course(Math|Maths|Chem|Chemistry|Physics|Bio|Biology)Enrolled$", re.I)


def owned_courses(owns: list[str], batches) -> set[str]:
    """The courses a student already has: what the app says they own (VIJETA, test series plans)
    plus their live batch (apexCourseMathEnrolled → Apex, apexPrime… → Apex Prime)."""
    out = {c for c in (_course_in(o) for o in owns or []) if c}
    for b in batches or ():
        m = _BATCH_RE.match(str(b))
        if m:
            c = _course_in(m.group(1))
            if c in ("Apex", "Apex Prime"):
                out.add(c)
    return out


def drop_owned(events: list[dict], owned: set[str]) -> list[dict]:
    """Only what they don't have yet: actions about an owned course, or on a buyer-only screen, go.
    The payment screen's Pay / closed window / went back follow their checkout's course."""
    out, last_checkout = [], None
    for e in events:
        if any(str(e.get("where", "")).startswith(x) for x in OWNED_SCREENS):
            continue
        c = _course_of(e)
        if c is None and e["kind"] in ("pay", "payfail", "leftcheckout"):
            c = last_checkout
        if e["kind"] == "checkout":
            last_checkout = c
        if c and c in owned and e["kind"] != "paid":
            continue
        out.append(e)
    return out


def _by_course(events: list[dict]) -> list[tuple[str, list[dict]]]:
    """Each course the student touched, with its events. The payment screen's actions (Pay,
    closed window, went back) belong to the course whose checkout was opened last."""
    groups: dict[str, list[dict]] = {}
    last_checkout: str | None = None
    for e in events:
        c = _course_of(e)
        if c is None and e["kind"] in ("pay", "payfail", "leftcheckout", "paid"):
            c = last_checkout
        if e["kind"] == "checkout" and c:
            last_checkout = c
        groups.setdefault(c or GENERAL, []).append(e)
    named = [(c, ev) for c, ev in groups.items() if c != GENERAL]
    # Furthest step first, so the course they were closest to buying leads.
    named.sort(key=lambda x: -STEPS.index(_furthest(x[1])))
    if GENERAL in groups and (not named or any(_step_of(e) for e in groups[GENERAL])):
        named.append((GENERAL, groups[GENERAL]))
    return named


COURSE_FUNNEL = [("batches", "Looked at it"), ("buy", "Tapped Buy"), ("checkout", "Payment screen"),
                 ("pay", "Tapped Pay"), ("paid", "Paid")]


def _course_line(ev: list[dict]) -> str:
    """Looked at it, Tapped Buy, … for one course. Anything about a course counts as looking at it."""
    best = STEPS.index(_furthest(ev))
    best = max(best, STEPS.index("batches"))
    return " \u00b7 ".join(f"{label}: {'YES' if best >= STEPS.index(step) else 'NO'}" for step, label in COURSE_FUNNEL)


def _interest_all(events: list[dict]) -> str:
    """Every course they touched, closest to buying first: "Apex (tapped Pay), VIJETA (looked)"."""
    short = {"batches": "looked", "browsed": "looked", "buy": "tapped Buy", "checkout": "payment screen",
             "pay": "tapped Pay", "paid": "paid"}
    parts = [f"{c} ({short[_furthest(ev)]})" for c, ev in _by_course(events) if c != GENERAL]
    return ", ".join(parts)


# Hottest first: closest to paying without paying. Paid last.
LEAD_ORDER = {"pay": 0, "checkout": 1, "buy": 2, "batches": 3, "browsed": 4, "paid": 5}
LEAD_LABEL = STEP_LABEL
HOT = {"pay", "checkout", "buy"}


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
        # The PDF's built-in fonts have no rupee sign: "Rs" instead of a box.
        return html.escape(str(v or "").replace("\u20b9", "Rs "))

    people = sorted(people, key=lambda p: (LEAD_ORDER[_lead(by_user[p["_id"]])], -by_user[p["_id"]][-1]["at"].timestamp()))
    counts = {k: sum(1 for p in people if _lead(by_user[p["_id"]]) == k) for k in LEAD_ORDER}

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm,
                            topMargin=12 * mm, bottomMargin=12 * mm,
                            title=TITLE, author=TITLE)
    width = A4[0] - 28 * mm
    story: list = []

    hot = counts["pay"] + counts["checkout"] + counts["buy"]
    header = Table([[Paragraph(TITLE, s_title)],
                    [Paragraph(f"{len(people)} students \u00b7 sent {esc(_when(at))} (IST) \u00b7 "
                               f"{hot} close to buying \u00b7 {counts['batches']} looked at batches \u00b7 "
                               f"{counts['browsed']} only browsed \u00b7 {counts['paid']} paid", s_sub)]], colWidths=[width])
    header.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), deep),
        ("LEFTPADDING", (0, 0), (-1, -1), 12), ("RIGHTPADDING", (0, 0), (-1, -1), 12),
        ("TOPPADDING", (0, 0), (0, 0), 10), ("BOTTOMPADDING", (0, -1), (-1, -1), 10),
    ]))
    story += [header, Spacer(1, 4 * mm)]

    # One line per student first: who to call, at a glance.
    summary = [[Paragraph(h, s_head) for h in ("#", "Student", "Phone", "How far they got", "Interested in", "Last seen")]]
    for i, p in enumerate(people, 1):
        ev = by_user[p["_id"]]
        lead = _lead(ev)
        summary.append([
            Paragraph(str(i), s_cell), Paragraph(esc(p.get("name")), s_cell),
            Paragraph(esc(p.get("phone") or "-"), s_cell),
            Paragraph(esc(LEAD_LABEL[lead]), s_hot if lead in HOT else s_cell),
            Paragraph(esc(_interest_all(ev) or "-"), s_cell),
            Paragraph(esc(_when(ev[-1]["at"])), s_cell),
        ])
    t = Table(summary, colWidths=[7 * mm, width * 0.2, width * 0.15, width * 0.23, width * 0.22, None], repeatRows=1)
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
        owns = ", ".join(p.get("ownedCourses") or p.get("owns") or []) or "nothing yet"
        badge_color = ORANGE if lead in HOT else (DEEP if lead == "paid" else BLUE)
        funnel = " &nbsp;\u00b7&nbsp; ".join(
            # Words, not tick marks: the PDF's built-in fonts have none that every viewer shows.
            (f"{esc(label)}: <font color='{DEEP}'><b>YES</b></font>" if _reached(ev, step)
             else f"{esc(label)}: <font color='{ORANGE}'><b>NO</b></font>")
            for step, label in FUNNEL
        )
        head = [
            Paragraph(f"{i}. {esc(p.get('name'))} &nbsp;<font color='{badge_color}' size='9'>"
                      f"\u2022 {esc(LEAD_LABEL[lead])}</font>", s_name),
            Paragraph(" &nbsp;\u00b7&nbsp; ".join(info), s_info),
            Paragraph(f"Already owns: {esc(owns)} &nbsp;\u00b7&nbsp; Student ID: {esc(p['_id'])}", s_info),
            # Paragraph(funnel, s_info),
            Paragraph(f"<b>Stopped at:</b> {esc(_stopped(ev))}", s_info),
            *[Paragraph(f"<b>{esc(course)}</b>: " + (
                "looked around, no course picked" if course == GENERAL else
                esc(_course_line(cev)).replace("YES", f"<font color='{DEEP}'><b>YES</b></font>")
                .replace("NO", f"<font color='{ORANGE}'><b>NO</b></font>")), s_info)
              for course, cev in _by_course(ev)],
            Spacer(1, 2 * mm),
        ]
        rows = _rows(ev)
        hidden = max(0, len(rows) - MAX_ROWS_PER_STUDENT)
        rows = rows[-MAX_ROWS_PER_STUDENT:]
        data = [[Paragraph(h, s_head) for h in ("Time (IST)", "Where", "What they did", "Details")]]
        for at_, where, what, detail, kind in rows:
            st = s_hot if kind in ("checkout", "pay", "payfail", "leftcheckout", "paid") else s_cell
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
        n_head = len(head)
        story.append(KeepTogether(block[:n_head + 1]))
        story += block[n_head + 1:] + [Spacer(1, 7 * mm)]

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
        f"<td style='padding:6px 10px;color:{ORANGE if _lead(by_user[p['_id']]) in HOT else '#0f172a'};'>"
        f"{LEAD_LABEL[_lead(by_user[p['_id']])]}</td>"
        "</tr>"
        for p in sorted(people, key=lambda p: LEAD_ORDER[_lead(by_user[p["_id"]])])
    )
    page = (
        f"<div style='font-family:Arial,sans-serif;color:#0f172a;'>"
        f"<div style='background:{DEEP};color:#fff;padding:14px 16px;font-size:18px;font-weight:bold;'>"
        f"{TITLE}</div>"
        f"<p>{len(people)} students looked at courses or test series in the app. Everything each one "
        f"opened and tapped, with phone and email, is in the attached PDF.</p>"
        f"<table style='border-collapse:collapse;font-size:14px;'>"
        f"<tr style='background:{BLUE};color:#fff;'><th style='padding:6px 10px;text-align:left;'>Student</th>"
        f"<th style='padding:6px 10px;text-align:left;'>Phone</th><th style='padding:6px 10px;text-align:left;'>How far they got</th></tr>"
        f"{rows}</table></div>"
    )
    stamp = at.replace(tzinfo=timezone.utc).astimezone(IST)
    try:
        res = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={"api-key": BREVO_API_KEY, "accept": "application/json", "content-type": "application/json"},
            json={
                "sender": {"name": TITLE, "email": BREVO_SENDER},
                "to": [{"email": a} for a in SALES_TO],
                "subject": f"{TITLE}: {len(people)} students ({stamp.strftime('%d %b, %I:%M %p')})",
                "htmlContent": page,
                "attachment": [{
                    "name": f"acadza-students-activity-{stamp.strftime('%Y%m%d-%H%M')}.pdf",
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
    start_loop()


_loop_started = False


def start_loop() -> None:
    """Every 2 minutes (while the server is awake): mails the students who have gone quiet, so a
    batch doesn't wait for someone else's next tap. On the free plan the server sleeps when idle;
    the check then runs again as soon as anything wakes it."""
    global _loop_started
    if _loop_started:
        return
    _loop_started = True

    def loop() -> None:
        while True:
            time.sleep(120)
            maybe_send()

    threading.Thread(target=loop, daemon=True).start()
