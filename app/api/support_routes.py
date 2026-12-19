"""Complaints with replies both ways: the student's app <-> the support inbox (Titan).

A student sends a complaint from the app -> a ticket is saved and an email goes to the support
inbox with "[Complaint #ABC123]" in its subject and a "Reply to student" button. The button opens
a reply page on this server (a secret link per complaint, no login, no mailbox password): what
support types there is added to the ticket and the student's phone is pinged.
(Optional: with SUPPORT_IMAP_PASSWORD set, a plain email reply from Titan works as well — this
server then reads the inbox every minute over IMAP.) The student reads the reply in
the app ("My complaints") and can answer from the reply box there; that answer is emailed to the
support inbox with the same tag, so the conversation carries on in the same email thread.

Stored in MongoDB (the chat's database), like the streak. Off when MONGODB_URI isn't set.

Collections:
  support_tickets  _id "ABC123"; userId, name, contact, accountType, coaching, status,
                   createdAt, updatedAt, unreadForStudent, messages: [{id, from, text, at}]
  support_mail     _id <Message-ID>: replies already added (an email is never added twice)
  settings         {_id: "support_inbox", lastRun, lastError}

Environment (Render -> Environment; the person running the server adds the password):
  SUPPORT_EMAIL            support@acadza.com (complaints go here, replies are read from here)
  SUPPORT_IMAP_USER        the Titan login, normally the same as SUPPORT_EMAIL
  SUPPORT_IMAP_PASSWORD    the Titan password (secret) — OPTIONAL, only for plain email replies
  FEEDBACK_TO_EMAILS       where the complaint emails go when Titan SMTP isn't used (as the old
                           feedback mail); SUPPORT_EMAIL when not set
  SUPPORT_IMAP_HOST        imap.titan.email (default)
  SUPPORT_SMTP_HOST        smtp.titan.email (default): complaints are sent from the support
                           mailbox to itself, so they always arrive (Resend is only the fallback)
  SUPPORT_REPLY_FROM       extra addresses whose replies count (comma separated), optional
  COMPLAINT_TO_EMAILS      more people who get every complaint email (comma separated, any number);
                           sent as a copy through Brevo (BREVO_API_KEY, BREVO_SENDER_EMAIL)
  BREVO_API_KEY            Brevo API key (secret)
  BREVO_SENDER_EMAIL       the email the Brevo account was made with
  RESEND_API_KEY           already used by the old feedback mail

Calls (Authorization: Bearer <Acadza token>):
  POST /api/support/tickets                {message, accountType, contact, password?}  new complaint
  GET  /api/support/tickets                my complaints, newest first, with unread flags
  GET  /api/support/tickets/<id>           one complaint and all its messages (marks replies read;
                                           ?peek=1 leaves them unread, for the reply popup)
  POST /api/support/tickets/<id>/read      {resolved?}: the student tapped Okay on the reply popup
                                           (resolved: true marks the complaint resolved)
  POST /api/support/tickets/<id>/messages  {text}  the student answers from the app
  GET  /api/support/unread                 {count}: complaints with a reply not read yet
Support (the link in the complaint email, no login):
  GET  /api/support/reply/<id>?k=<key>     the complaint and a reply box
  POST /api/support/reply/<id>             form {k, text}: the reply goes to the student's app
"""
from __future__ import annotations

import email
import email.utils
import hashlib
import hmac
import html
import imaplib
import logging
import os
import re
import secrets
import smtplib
import time
from email.mime.text import MIMEText
from datetime import datetime, timedelta
from email.header import decode_header, make_header

from flask import Blueprint, Response, jsonify, redirect, request

from ..extensions import limiter

log = logging.getLogger(__name__)

bp = Blueprint("support", __name__, url_prefix="/api/support")

SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL", "support@acadza.com").strip().lower()
IMAP_HOST = os.getenv("SUPPORT_IMAP_HOST", "imap.titan.email").strip()
IMAP_USER = (os.getenv("SUPPORT_IMAP_USER", "") or SUPPORT_EMAIL).strip()
IMAP_PASSWORD = os.getenv("SUPPORT_IMAP_PASSWORD", "")
SMTP_HOST = os.getenv("SUPPORT_SMTP_HOST", "smtp.titan.email").strip()
# Our own notification mails carry this header, so the inbox reader never takes them for replies.
NOTIFY_HEADER = "X-Acadza-Complaint"
# Everyone else who gets each complaint (comma separated, as many as needed), e.g.
#   COMPLAINT_TO_EMAILS = alok@acadza.com, subham@acadza.com, ops@gmail.com
# Sent through Brevo (below), so no Resend domain verification is involved.
COMPLAINT_TO = [
    a for a in dict.fromkeys(x.strip().lower() for x in os.getenv("COMPLAINT_TO_EMAILS", "").split(","))
    if a and "@" in a and a != SUPPORT_EMAIL
]
# The copy to COMPLAINT_TO_EMAILS goes through Brevo's email API (HTTPS, so it works on Render's
# free plan, which blocks SMTP ports 25/465/587). Free: 300 emails a day. The sender is the email
# the Brevo account was made with (verified by a link, no DNS). The support inbox's own delivery
# (Titan / Resend) stays exactly as it was:
#   BREVO_API_KEY       Brevo -> SMTP & API -> API keys (secret)
#   BREVO_SENDER_EMAIL  the verified sender, e.g. acadza.complaints@gmail.com
BREVO_API_KEY = os.getenv("BREVO_API_KEY", "").strip()
BREVO_SENDER = os.getenv("BREVO_SENDER_EMAIL", "").strip()
REPLY_FROM = {SUPPORT_EMAIL, IMAP_USER.lower()} | {
    a.strip().lower() for a in os.getenv("SUPPORT_REPLY_FROM", "").split(",") if a.strip()
} | set(COMPLAINT_TO)   # their email replies reach the student too, like the support inbox's
POLL_SECONDS = 60
MAX_TEXT = 4000
# TAG_RE = re.compile(r"\[Complaint #([A-Z0-9]{6})\]")
# New mails say "[ACADZA COMPLAINT #…]"; older ones "[Complaint #…]". Replies to either still match.
TAG_RE = re.compile(r"\[(?:ACADZA COMPLAINT|Complaint) #([A-Z0-9]{6})\]", re.IGNORECASE)
_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I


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


def _new_id(d) -> str:
    for _ in range(10):
        tid = "".join(secrets.choice(_ALPHABET) for _ in range(6))
        if not d.support_tickets.find_one({"_id": tid}, projection={"_id": 1}):
            return tid
    raise RuntimeError("no free ticket id")


def _caller():
    d = _db()
    if d is None:
        return None, (jsonify({"error": "unavailable", "message": "Complaints are off on this server."}), 503)
    from ..chat.auth import AuthError, verify_token
    try:
        user = verify_token(request.headers.get("Authorization", ""))
    except AuthError as exc:
        return None, (jsonify({"error": "unauthorized", "reason": str(exc)}), 401)
    return (d, user), None


def _subject(ticket: dict) -> str:
    # return f"[Complaint #{ticket['_id']}] {str(ticket.get('accountType', '')).upper()} - {ticket.get('contact') or ticket.get('name')}"
    return f"[ACADZA COMPLAINT #{ticket['_id']}] {str(ticket.get('accountType', '')).upper()} - {ticket.get('contact') or ticket.get('name')}"


def _mail_to() -> list[str]:
    raw = os.getenv("FEEDBACK_TO_EMAILS", "").strip() or os.getenv("FEEDBACK_TO_EMAIL", "").strip()
    to = list(dict.fromkeys(a.strip() for a in raw.split(",") if a.strip()))
    return to or [SUPPORT_EMAIL]


def _brevo_copy(ticket_id: str, subject: str, page: str) -> None:
    """Sends the complaint email to everyone in COMPLAINT_TO_EMAILS through Brevo's API. Never
    blocks the support inbox's own email: a failure is only logged."""
    if not COMPLAINT_TO:
        return
    if not (BREVO_API_KEY and BREVO_SENDER):
        log.warning("support: COMPLAINT_TO_EMAILS set but BREVO_API_KEY / BREVO_SENDER_EMAIL missing; no copy for %s", ticket_id)
        return
    try:
        import requests
        res = requests.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={"api-key": BREVO_API_KEY, "accept": "application/json", "content-type": "application/json"},
            json={
                "sender": {"name": "ACADZA COMPLAINT", "email": BREVO_SENDER},
                "to": [{"email": a} for a in COMPLAINT_TO],
                "replyTo": {"email": SUPPORT_EMAIL},
                "subject": subject,
                "htmlContent": page,
                "headers": {NOTIFY_HEADER: "notify"},
            },
            timeout=30,
        )
        if res.status_code >= 300:
            log.error("support: Brevo answered %s for %s: %s", res.status_code, ticket_id, res.text[:300])
    except Exception:  # noqa: BLE001
        log.exception("support: Brevo copy failed for %s", ticket_id)


def _send_mail(ticket: dict, text: str, first: bool, password: str = "") -> bool:
    """Emails the support inbox. Reply-To is the support inbox itself, so a reply from Titan is
    kept there (and in Sent), where the reader picks it up."""
    api_key = os.getenv("RESEND_API_KEY", "").strip()
    rows = [
        ("Complaint", f"#{ticket['_id']}"),
        ("Student", ticket.get("name")),
        ("Account", ticket.get("contact")),
        ("Account Type", str(ticket.get("accountType", "")).upper()),
        ("Coaching", ticket.get("coaching")),
        ("User ID", ticket.get("userId")),
    ]
    if first and password:
        rows.append(("Account Password", password))
    rows.append(("Message" if first else "Student's reply", text))
    body_rows = "".join(
        "<tr>"
        f'<td style="padding:8px 12px;font-weight:600;color:#475569;vertical-align:top;width:150px;">{html.escape(str(k))}</td>'
        f'<td style="padding:8px 12px;color:#0f172a;white-space:pre-wrap;">{html.escape(str(v if v not in (None, "") else "-"))}</td>'
        "</tr>" for k, v in rows
    )
    link = _reply_link(ticket["_id"])
    button = (
        f'<p style="margin:18px 0;"><a href="{html.escape(link)}" style="background:#3D56F0;color:#fff;'
        'text-decoration:none;padding:12px 22px;border-radius:10px;font-weight:600;display:inline-block;">'
        "Reply to student</a></p>"
        '<p style="color:#64748b;font-size:12px;">The button opens a reply page. What you write there '
        "appears in the student's app, and they can answer back. Don't forward this email: anyone "
        "with the button can reply to this student.</p>"
    )
    page = (
        '<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:640px;margin:0 auto;">'
        + button +
        '<div style="background:#3D56F0;color:#fff;padding:16px 20px;border-radius:12px 12px 0 0;">'
        # f'<h2 style="margin:0;font-size:18px;">{"New complaint" if first else "Student replied"} #{ticket["_id"]}</h2></div>'
        f'<h2 style="margin:0;font-size:18px;">{"ACADZA COMPLAINT" if first else "Student replied"} #{ticket["_id"]}</h2></div>'
        '<table style="width:100%;border-collapse:collapse;background:#fff;border:1px solid #e2e8f0;'
        f'border-top:none;font-size:14px;">{body_rows}</table>' + button + "</div>"
    )
    subject = _subject(ticket) if first else f"Re: {_subject(ticket)}"
    # A copy to COMPLAINT_TO_EMAILS through Brevo; the support inbox's delivery below is unchanged.
    # The student's password stays in the support inbox only.
    if COMPLAINT_TO:
        copy_rows = "".join(
            "<tr>"
            f'<td style="padding:8px 12px;font-weight:600;color:#475569;vertical-align:top;width:150px;">{html.escape(str(k))}</td>'
            f'<td style="padding:8px 12px;color:#0f172a;white-space:pre-wrap;">{html.escape(str(v if v not in (None, "") else "-"))}</td>'
            "</tr>" for k, v in rows if k != "Account Password"
        )
        # In the background: a slow Brevo never holds up the complaint or the support email.
        import threading
        threading.Thread(target=_brevo_copy, args=(ticket["_id"], subject, page.replace(body_rows, copy_rows)),
                         daemon=True).start()
    # 1. From the support mailbox to itself over Titan SMTP: always delivered to that inbox.
    if IMAP_PASSWORD:
        try:
            mail = MIMEText(page, "html", "utf-8")
            mail["Subject"] = subject
            # mail["From"] = email.utils.formataddr(("Complaints", IMAP_USER))
            mail["From"] = email.utils.formataddr(("ACADZA COMPLAINT", IMAP_USER))
            mail["To"] = SUPPORT_EMAIL
            mail["Reply-To"] = SUPPORT_EMAIL
            mail[NOTIFY_HEADER] = "notify"
            mid = email.utils.make_msgid(domain=SUPPORT_EMAIL.split("@")[-1] or None)
            mail["Message-ID"] = mid
            with smtplib.SMTP_SSL(SMTP_HOST, 465, timeout=30) as smtp:
                smtp.login(IMAP_USER, IMAP_PASSWORD)
                smtp.sendmail(IMAP_USER, [SUPPORT_EMAIL], mail.as_string())
            d = _db()
            if d is not None:      # never read back as a reply
                d.support_mail.update_one({"_id": mid}, {"$set": {"at": _now(), "ticket": ticket["_id"], "own": True}}, upsert=True)
            return True
        except Exception:  # noqa: BLE001
            log.exception("support: SMTP mail for %s failed, trying Resend", ticket["_id"])
    # 2. Fallback: Resend, as the old feedback mail.
    if not api_key:
        log.error("support: no SMTP and no RESEND_API_KEY, complaint %s not emailed", ticket["_id"])
        return False
    try:
        import resend
        resend.api_key = api_key
        resend.Emails.send({
            # "from": "Complaints <onboarding@resend.dev>",
            "from": "ACADZA COMPLAINT <onboarding@resend.dev>",
            # Where the old feedback mail goes (known to be deliverable with this Resend account).
            "to": _mail_to(),
            "subject": subject,
            "html": page,
            "reply_to": SUPPORT_EMAIL,
            "headers": {NOTIFY_HEADER: "notify"},
        })
        return True
    except Exception:  # noqa: BLE001
        log.exception("support: email for %s failed", ticket["_id"])
        return False


def _ticket_out(t: dict, full: bool) -> dict:
    msgs = t.get("messages") or []
    last = msgs[-1] if msgs else {}
    out = {
        "id": t["_id"],
        "status": t.get("status", "open"),
        "createdAt": _ms(t.get("createdAt")),
        "updatedAt": _ms(t.get("updatedAt")),
        "unread": bool(t.get("unreadForStudent")),
        "preview": str(last.get("text", ""))[:140],
        "lastFrom": last.get("from", "student"),
        "replies": sum(1 for m in msgs if m.get("from") == "support"),
    }
    if full:
        out["messages"] = [
            {"id": m.get("id"), "from": m.get("from"), "text": m.get("text", ""), "at": _ms(m.get("at"))}
            for m in msgs
        ]
    return out


def _message(sender: str, text: str) -> dict:
    return {"id": secrets.token_hex(6), "from": sender, "text": text, "at": _now()}


_link_secret: bytes | None = None


def _secret() -> bytes:
    """The key that signs the reply links: made once and kept in MongoDB (nothing to configure)."""
    global _link_secret
    if _link_secret is None:
        env = os.getenv("SUPPORT_LINK_SECRET", "").strip()
        if env:
            _link_secret = env.encode()
        else:
            d = _db()
            doc = d.settings.find_one_and_update(
                {"_id": "support_link_secret"},
                {"$setOnInsert": {"value": secrets.token_hex(32)}},
                upsert=True, return_document=True,
            )
            _link_secret = str(doc["value"]).encode()
    return _link_secret


def _link_key(tid: str) -> str:
    return hmac.new(_secret(), tid.encode(), hashlib.sha256).hexdigest()[:32]


def _key_ok(tid: str, key: str) -> bool:
    return bool(key) and hmac.compare_digest(_link_key(tid), key)


def _base_url() -> str:
    base = os.getenv("SUPPORT_PUBLIC_URL", "").strip() or os.getenv("RENDER_EXTERNAL_URL", "").strip()
    if not base:
        try:
            base = request.host_url
        except RuntimeError:
            base = ""
    return base.rstrip("/")


def _reply_link(tid: str) -> str:
    return f"{_base_url()}/api/support/reply/{tid}?k={_link_key(tid)}"


def _add_support_reply(d, tid: str, text: str) -> dict | None:
    """The support team's answer: into the ticket, then a ping to the student's phone."""
    t = d.support_tickets.find_one_and_update(
        {"_id": tid},
        {"$push": {"messages": _message("support", text)},
         "$set": {"updatedAt": _now(), "unreadForStudent": True, "status": "answered"}},
        return_document=True,
    )
    if not t:
        return None
    try:
        from ..chat import push
        push.send_to_users([t["userId"]], {
            "type": "support_reply",
            "ticketId": t["_id"],
            "title": "Reply to your complaint",
            "body": text[:180],
        })
    except Exception:  # noqa: BLE001
        log.warning("support: push for %s failed", t["_id"])
    log.info("support: reply added to %s", t["_id"])
    return t


# ── routes ───────────────────────────────────────────────────────────────────────────────────

@bp.post("/tickets")
@limiter.limit("5 per hour; 2 per minute")
def create_ticket():
    who, err = _caller()
    if err:
        return err
    d, user = who
    body = request.get_json(force=True, silent=True) or {}
    text = str(body.get("message") or "").strip()[:MAX_TEXT]
    if not text:
        return jsonify({"error": "message is required"}), 400
    account_type = str(body.get("accountType") or "").strip().lower()
    if account_type not in ("jee", "neet"):
        account_type = "jee"
    contact = str(body.get("contact") or "").strip()[:200]
    password = str(body.get("password") or "")[:200]
    ticket = {
        "_id": _new_id(d),
        "userId": user.id,
        "name": user.name,
        "contact": contact,
        "accountType": account_type,
        "coaching": user.coaching,
        "status": "open",
        "createdAt": _now(),
        "updatedAt": _now(),
        "unreadForStudent": False,
        "messages": [_message("student", text)],
    }
    d.support_tickets.insert_one(ticket)
    mailed = _send_mail(ticket, text, first=True, password=password)
    log.info("support: complaint %s from %s (mailed=%s)", ticket["_id"], user.id, mailed)
    return jsonify({"ok": True, "ticket": _ticket_out(ticket, True), "mailed": mailed})


@bp.get("/tickets")
@limiter.limit("60 per minute")
def my_tickets():
    who, err = _caller()
    if err:
        return err
    d, user = who
    rows = d.support_tickets.find({"userId": user.id}).sort("updatedAt", -1).limit(50)
    return jsonify({"ok": True, "tickets": [_ticket_out(t, False) for t in rows]})


@bp.get("/tickets/<tid>")
@limiter.limit("120 per minute")
def one_ticket(tid: str):
    who, err = _caller()
    if err:
        return err
    d, user = who
    t = d.support_tickets.find_one({"_id": tid.upper(), "userId": user.id})
    if not t:
        return jsonify({"error": "not_found"}), 404
    if t.get("unreadForStudent") and request.args.get("peek") != "1":
        d.support_tickets.update_one({"_id": t["_id"]}, {"$set": {"unreadForStudent": False}})
        t["unreadForStudent"] = False
    return jsonify({"ok": True, "ticket": _ticket_out(t, True)})


@bp.post("/tickets/<tid>/read")
@limiter.limit("120 per minute")
def mark_read(tid: str):
    who, err = _caller()
    if err:
        return err
    d, user = who
    body = request.get_json(force=True, silent=True) or {}
    change = {"unreadForStudent": False}
    if body.get("resolved") is True:
        change["status"] = "resolved"            # the student tapped Okay: satisfied with the answer
    r = d.support_tickets.update_one({"_id": tid.upper(), "userId": user.id}, {"$set": change})
    return jsonify({"ok": r.matched_count > 0})


@bp.post("/tickets/<tid>/messages")
@limiter.limit("20 per hour; 4 per minute")
def student_reply(tid: str):
    who, err = _caller()
    if err:
        return err
    d, user = who
    text = str((request.get_json(force=True, silent=True) or {}).get("text") or "").strip()[:MAX_TEXT]
    if not text:
        return jsonify({"error": "text is required"}), 400
    msg = _message("student", text)
    t = d.support_tickets.find_one_and_update(
        {"_id": tid.upper(), "userId": user.id},
        # Answering back (not satisfied): the reply counts as read, the complaint is open again.
        {"$push": {"messages": msg}, "$set": {"updatedAt": _now(), "status": "open", "unreadForStudent": False}},
        return_document=True,
    )
    if not t:
        return jsonify({"error": "not_found"}), 404
    _send_mail(t, text, first=False)
    return jsonify({"ok": True, "ticket": _ticket_out(t, True)})


@bp.get("/unread")
@limiter.limit("120 per minute")
def unread():
    who, err = _caller()
    if err:
        return err
    d, user = who
    return jsonify({"ok": True, "count": d.support_tickets.count_documents({"userId": user.id, "unreadForStudent": True})})


# ── the reply page (the "Reply to student" button in the email) ───────────────────────────────

_PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Complaint #{tid}</title><style>
body{{margin:0;background:#F1F4F9;font-family:-apple-system,Segoe UI,Roboto,sans-serif;color:#14203A}}
.wrap{{max-width:680px;margin:0 auto;padding:16px}}
.head{{background:linear-gradient(90deg,#0B3BC4,#3D56F0);color:#fff;border-radius:14px;padding:16px 18px}}
.head h1{{margin:0;font-size:18px}} .head p{{margin:4px 0 0;font-size:13px;opacity:.9}}
.msg{{max-width:80%;padding:10px 12px;border-radius:14px;margin:10px 0;white-space:pre-wrap;font-size:14px;line-height:1.4}}
.st{{background:#fff;border:1px solid #E3E8F0}} .sp{{background:#3D56F0;color:#fff;margin-left:auto}}
.who{{font-size:11px;font-weight:600;opacity:.75;margin-bottom:3px}} .t{{font-size:10px;opacity:.7;margin-top:4px}}
textarea{{width:100%;box-sizing:border-box;min-height:120px;border:1px solid #E3E8F0;border-radius:12px;padding:12px;font:inherit;font-size:14px}}
button{{background:#3D56F0;color:#fff;border:0;border-radius:10px;padding:12px 22px;font-weight:600;font-size:14px;margin-top:10px;cursor:pointer}}
.ok{{background:#E8F7EE;color:#12A150;border-radius:10px;padding:10px 12px;margin-top:12px;font-size:13px}}
.note{{font-size:12px;color:#6B7690;margin-top:8px}} .thread{{display:flex;flex-direction:column}}
</style></head><body><div class="wrap">
<div class="head"><h1>Complaint #{tid}</h1><p>{who}</p></div>
{sent}<div class="thread">{msgs}</div>
<form method="post" action="/api/support/reply/{tid}">
<input type="hidden" name="k" value="{key}">
<textarea name="text" placeholder="Write your reply to the student…" required maxlength="4000"></textarea>
<button type="submit">Send reply</button>
<div class="note">The student sees this in the app (My complaints) and gets a notification. They can answer back; their answer comes to the support inbox with a new button.</div>
</form></div></body></html>"""


def _fmt(dt) -> str:
    try:
        return (dt + timedelta(hours=5, minutes=30)).strftime("%d %b %Y, %I:%M %p IST")
    except Exception:  # noqa: BLE001
        return ""


def _reply_page(t: dict, key: str, sent: bool) -> Response:
    msgs = "".join(
        f'<div class="msg {"sp" if m.get("from") == "support" else "st"}">'
        f'<div class="who">{"Support" if m.get("from") == "support" else html.escape(str(t.get("name") or "Student"))}</div>'
        f'{html.escape(str(m.get("text", "")))}<div class="t">{_fmt(m.get("at"))}</div></div>'
        for m in t.get("messages") or []
    )
    who = " · ".join(html.escape(str(x)) for x in (t.get("name"), t.get("contact"), str(t.get("accountType", "")).upper(), t.get("coaching")) if x)
    status = {"resolved": "Student marked this resolved", "answered": "Waiting for the student",
              "open": "Waiting for your reply"}.get(str(t.get("status", "open")), "")
    if status:
        who += f" · <b>{status}</b>"
    page = _PAGE.format(
        tid=html.escape(t["_id"]), who=who, msgs=msgs, key=html.escape(key),
        sent='<div class="ok">Reply sent. The student will see it in the app.</div>' if sent else "",
    )
    resp = Response(page, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Referrer-Policy"] = "no-referrer"           # the key stays out of other sites' logs
    resp.headers["X-Robots-Tag"] = "noindex"
    return resp


def _not_found() -> Response:
    return Response("<h3 style='font-family:sans-serif'>This reply link isn't valid.</h3>", status=404, mimetype="text/html")


@bp.get("/reply/<tid>")
@limiter.limit("60 per minute")
def reply_page(tid: str):
    d = _db()
    tid = tid.upper()
    key = request.args.get("k", "")
    if d is None or not _key_ok(tid, key):
        return _not_found()
    t = d.support_tickets.find_one({"_id": tid})
    if not t:
        return _not_found()
    return _reply_page(t, key, sent=request.args.get("sent") == "1")


@bp.post("/reply/<tid>")
@limiter.limit("30 per minute")
def reply_post(tid: str):
    d = _db()
    tid = tid.upper()
    key = request.form.get("k", "")
    if d is None or not _key_ok(tid, key):
        return _not_found()
    text = str(request.form.get("text") or "").strip()[:MAX_TEXT]
    if not text:
        return redirect(f"/api/support/reply/{tid}?k={key}")
    if not _add_support_reply(d, tid, text):
        return _not_found()
    return redirect(f"/api/support/reply/{tid}?k={key}&sent=1")    # no double send on refresh


# ── the support inbox reader (optional: only with SUPPORT_IMAP_PASSWORD) ─────────────────────────────────────────────────────────────────

_QUOTE_STARTS = (
    re.compile(r"^\s*On .+wrote:\s*$", re.I),
    re.compile(r"^\s*-{2,}\s*On .+wrote\s*-{2,}\s*$", re.I),          # Titan / Zoho style
    re.compile(r"^\s*-+\s*Original Message\s*-+\s*$", re.I),
    re.compile(r"^\s*From:\s.+", re.I),
    re.compile(r"^\s*Sent from my ", re.I),
    re.compile(r"^\s*_{5,}\s*$"),
)


def reply_text(raw: str) -> str:
    """The new part of a reply: everything above the quoted email."""
    out = []
    for line in raw.replace("\r\n", "\n").split("\n"):
        if line.lstrip().startswith(">") or any(p.match(line) for p in _QUOTE_STARTS):
            break
        out.append(line)
    text = "\n".join(out).strip()
    return re.sub(r"\n{3,}", "\n\n", text)[:MAX_TEXT]


def _html_to_text(markup: str) -> str:
    markup = re.sub(r"(?is)<(script|style).*?</\1>", "", markup)
    markup = re.sub(r"(?is)<blockquote.*", "", markup)                 # the quoted email
    markup = re.sub(r"(?i)<br\s*/?>|</p>|</div>", "\n", markup)
    return html.unescape(re.sub(r"<[^>]+>", "", markup))


def _body_of(msg: email.message.Message) -> str:
    plain, rich = None, None
    for part in msg.walk() if msg.is_multipart() else [msg]:
        if part.get_content_maintype() == "multipart" or part.get("Content-Disposition", "").startswith("attachment"):
            continue
        try:
            payload = part.get_payload(decode=True) or b""
            text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            continue
        if part.get_content_type() == "text/plain" and plain is None:
            plain = text
        elif part.get_content_type() == "text/html" and rich is None:
            rich = text
    return plain if plain is not None else _html_to_text(rich or "")


def _decoded(value: str | None) -> str:
    try:
        return str(make_header(decode_header(value or "")))
    except Exception:  # noqa: BLE001
        return value or ""


def handle_mail(d, raw: bytes) -> str | None:
    """Adds one support reply to its ticket; returns the ticket id, or None when it isn't one."""
    msg = email.message_from_bytes(raw)
    if msg.get(NOTIFY_HEADER):
        return None                                 # one of our own notification mails
    subject = _decoded(msg.get("Subject"))
    m = TAG_RE.search(subject)
    if not m:
        return None
    sender = email.utils.parseaddr(_decoded(msg.get("From")))[1].lower()
    if sender not in REPLY_FROM:
        return None                                 # our own notification mails, or strangers
    message_id = (msg.get("Message-ID") or "").strip() or f"{sender}:{subject}:{msg.get('Date')}"
    try:
        d.support_mail.insert_one({"_id": message_id, "at": _now(), "ticket": m.group(1)})
    except Exception:  # noqa: BLE001  duplicate key: already added (the INBOX and Sent copies)
        return None
    text = reply_text(_body_of(msg))
    if not text:
        return None
    t = _add_support_reply(d, m.group(1), text)
    return t["_id"] if t else None


def _sent_folder(conn: imaplib.IMAP4_SSL) -> str | None:
    typ, boxes = conn.list()
    if typ != "OK":
        return None
    for raw in boxes or []:
        line = raw.decode(errors="replace")
        name = line.split(' "/" ')[-1].split(' "." ')[-1].strip().strip('"')
        if "\\Sent" in line or name.lower() in ("sent", "sent items", "sent messages"):
            return name
    return None


def poll_once() -> int:
    d = _db()
    if d is None or not IMAP_PASSWORD:
        return 0
    added = 0
    since = (_now() - timedelta(days=3)).strftime("%d-%b-%Y")
    conn = imaplib.IMAP4_SSL(IMAP_HOST, 993, timeout=30)
    try:
        conn.login(IMAP_USER, IMAP_PASSWORD)
        for folder in ["INBOX", _sent_folder(conn)]:
            if not folder:
                continue
            if conn.select(f'"{folder}"', readonly=True)[0] != "OK":
                continue
            # typ, data = conn.search(None, f'(SINCE {since} SUBJECT "[Complaint #")')
            # "COMPLAINT #" matches both the new "[ACADZA COMPLAINT #…]" and the old "[Complaint #…]".
            typ, data = conn.search(None, f'(SINCE {since} SUBJECT "COMPLAINT #")')
            if typ != "OK":
                continue
            for num in (data[0] or b"").split()[-200:]:
                typ, parts = conn.fetch(num, "(BODY.PEEK[])")   # PEEK: the mail stays unread in Titan
                if typ != "OK" or not parts or not isinstance(parts[0], tuple):
                    continue
                if handle_mail(d, parts[0][1]):
                    added += 1
        d.settings.update_one({"_id": "support_inbox"}, {"$set": {"lastRun": _now(), "lastError": None}}, upsert=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("support: inbox read failed: %s", exc)
        d.settings.update_one({"_id": "support_inbox"}, {"$set": {"lastRun": _now(), "lastError": str(exc)[:300]}}, upsert=True)
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass
    return added


_started = False


def start_support_inbox(app) -> None:
    """Every minute, in the background: replies in the support inbox -> the students' apps."""
    global _started
    if _started or app.testing or _db() is None:
        return
    if not IMAP_PASSWORD:
        log.info("support: SUPPORT_IMAP_PASSWORD not set, replies from the inbox are not read")
        return
    _started = True
    try:
        _db().support_tickets.create_index([("userId", 1), ("updatedAt", -1)])
        _db().support_mail.create_index([("at", 1)], expireAfterSeconds=60 * 60 * 24 * 30)
    except Exception:  # noqa: BLE001
        log.warning("support: could not create indexes")

    def loop() -> None:
        while True:
            try:
                n = poll_once()
                if n:
                    log.info("support: %d replies from the inbox", n)
            except Exception:  # noqa: BLE001
                log.exception("support: poll failed")
            time.sleep(POLL_SECONDS)

    from ..extensions import socketio
    socketio.start_background_task(loop)
    log.info("support: reading %s on %s every %ds", IMAP_USER, IMAP_HOST, POLL_SECONDS)
