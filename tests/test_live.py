"""Live classes (Zoom) tests, with fake Acadza logins and a fake Zoom (no keys, no internet).

    pip install -r requirements.txt -r requirements-dev.txt
    python -m pytest tests/test_live.py -q
"""
import base64
import hashlib
import hmac
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

os.environ.update({
    "ZOOM_MEETING_SDK_KEY": "sdk_key",
    "ZOOM_MEETING_SDK_SECRET": "sdk_secret",
    "ZOOM_S2S_ACCOUNT_ID": "acc",
    "ZOOM_S2S_CLIENT_ID": "cid",
    "ZOOM_S2S_CLIENT_SECRET": "csecret",
    "ZOOM_WEBHOOK_SECRET_TOKEN": "whsecret",
    "FIREBASE_SERVICE_ACCOUNT_JSON": "",
    "ZOOM_DEFAULT_HOST_USER": "me",
})

from flask import Flask  # noqa: E402

from app.live import init_live, routes, zoom_api  # noqa: E402
from app.live.auth import clear_cache  # noqa: E402
from app.live.store import use_memory_store  # noqa: E402

# ── fake Acadza logins ───────────────────────────────────────────────────────────────────────

def _b64(d) -> str:
    return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")


def token_for(uid: str) -> str:
    return f'{_b64({"alg": "HS256"})}.{_b64({"id": uid, "exp": time.time() + 3600})}.sig'


USERS = {
    "t1": {"_id": "t1", "name": "Neha Ma'am", "role": "teacher", "reference": "Acadza"},
    "t2": {"_id": "t2", "name": "Other Teacher", "role": "teacher", "reference": "acadza"},
    "s1": {"_id": "s1", "name": "Riya", "role": "student", "reference": "acadza", "coachingBatch": ["Batch A"]},
    "s2": {"_id": "s2", "name": "Kabir", "role": "student", "reference": "acadza", "coachingBatch": ["Batch B"]},
    "x1": {"_id": "x1", "name": "Elsewhere", "role": "student", "reference": "pace"},
}
TOKENS = {k: token_for(k) for k in USERS}


class R:
    def __init__(self, status: int, body=None):
        self.status_code = status
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


def fake_acadza(url, json=None, headers=None, timeout=None):
    tok = headers["Authorization"].split(" ", 1)[1]
    uid = next((k for k, v in TOKENS.items() if v == tok), None)
    return R(200, {"data": USERS[uid]}) if uid else R(401, {"message": "no"})


# ── fake Zoom ────────────────────────────────────────────────────────────────────────────────

class FakeZoom:
    def __init__(self):
        self.meetings: dict[str, dict] = {}
        self.calls: list[str] = []
        self.next_id = 91100000001

    def post(self, url, params=None, headers=None, timeout=None):  # OAuth
        assert url == zoom_api.OAUTH_URL
        self.calls.append("oauth")
        return R(200, {"access_token": "tok", "expires_in": 3600})

    def request(self, method, url, json=None, headers=None, timeout=None):
        path = url[len(zoom_api.API):]
        self.calls.append(f"{method} {path}")
        m = re.match(r"^/users/([^/]+)/meetings$", path)
        if method == "POST" and m:
            mid = self.next_id
            self.next_id += 1
            self.meetings[str(mid)] = {"id": mid, **json, "password": "pc123",
                                       "join_url": f"https://zoom.us/j/{mid}", "status": "waiting"}
            return R(201, self.meetings[str(mid)])
        m = re.match(r"^/users/([^/]+)/token\?type=zak$", path)
        if m:
            return R(200, {"token": f"zak_for_{m.group(1)}"})
        m = re.match(r"^/meetings/(\d+)(.*)$", path)
        if m:
            z = self.meetings.get(m.group(1))
            if not z:
                return R(404, {"code": 3001, "message": "Meeting does not exist"})
            if method == "PATCH":
                z.update(json or {})
                return R(204)
            if method == "DELETE":
                del self.meetings[m.group(1)]
                return R(204)
            if method == "PUT":
                z["status"] = "waiting"
                return R(204)
            return R(200, z)
        raise AssertionError(f"unexpected Zoom call {method} {path}")


ZOOM = FakeZoom()


@pytest.fixture(scope="module")
def client():
    app = Flask(__name__)
    app.testing = True
    init_live(app)
    with mock.patch("app.live.auth.requests.post", side_effect=fake_acadza), \
            mock.patch.object(zoom_api, "_session", ZOOM):
        yield app.test_client()


@pytest.fixture(autouse=True)
def fresh():
    use_memory_store()
    ZOOM.meetings.clear()
    routes.JOIN_LIMIT.hits.clear()
    routes.WRITE_LIMIT.hits.clear()
    yield


def req(c, method, path, who=None, body=None):
    headers = {"Authorization": f"Bearer {TOKENS[who]}"} if who else {}
    res = c.open("/api" + path, method=method, headers=headers, json=body)
    return res.status_code, (res.get_json(silent=True) or {})


def in_min(m: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def schedule(c, who, **extra):
    body = {"title": "Rotational Motion", "subject": "Physics", "startTime": in_min(60), "durationMin": 60, **extra}
    return req(c, "POST", "/live/classes", who, body)


# ── tests ────────────────────────────────────────────────────────────────────────────────────

def test_no_login_or_forged_is_refused(client):
    assert req(client, "GET", "/live/classes")[0] == 401
    res = client.get("/api/live/classes", headers={"Authorization": f"Bearer {token_for('t1')}x"})
    assert res.status_code == 401
    assert res.get_json()["error"]["code"] == "UNAUTHENTICATED"


def test_teacher_schedules_right_students_see_it_no_passcode_in_list(client):
    status, made = schedule(client, "t1", batches=["Batch A"])
    assert status == 201
    assert made["class"]["status"] == "scheduled"
    assert made["class"]["canHost"] is True
    assert made["class"]["hostName"] == "Neha Ma'am"

    _, a = req(client, "GET", "/live/classes", "s1")
    assert len(a["upcoming"]) == 1
    assert a["me"]["canSchedule"] is False
    assert a["upcoming"][0]["canHost"] is False
    assert "pc123" not in json.dumps(a), "passcode must not be listed"

    assert len(req(client, "GET", "/live/classes", "s2")[1]["upcoming"]) == 0, "other batch"
    assert len(req(client, "GET", "/live/classes", "x1")[1]["upcoming"]) == 0, "other coaching"
    assert len(req(client, "GET", "/live/classes", "t2")[1]["upcoming"]) == 1, "teachers see all"


def test_students_cannot_schedule_edit_cancel_or_host(client):
    cid = schedule(client, "t1")[1]["class"]["id"]
    assert schedule(client, "s1")[0] == 403
    assert req(client, "PATCH", f"/live/classes/{cid}", "s1", {"title": "Hack"})[0] == 403
    assert req(client, "DELETE", f"/live/classes/{cid}", "s1")[0] == 403
    assert req(client, "POST", f"/live/classes/{cid}/join", "s1", {"as": "host"})[0] == 403
    assert req(client, "POST", f"/live/classes/{cid}/join", "t2", {"as": "host"})[0] == 403, "another teacher"


def test_students_wait_host_gets_zak_and_class_goes_live(client):
    cid = schedule(client, "t1")[1]["class"]["id"]
    status, early = req(client, "POST", f"/live/classes/{cid}/join", "s1", {"as": "student"})
    assert status == 409
    assert early["error"]["code"] == "TOO_EARLY"
    assert early["error"]["opensAt"]

    status, host = req(client, "POST", f"/live/classes/{cid}/join", "t1", {"as": "host"})
    assert status == 200
    assert host["role"] == "host"
    assert host["zak"] == "zak_for_me"
    assert host["passcode"] == "pc123"
    assert host["allowShare"] is True
    head, payload, sig = host["sdkToken"].split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert claims["appKey"] == "sdk_key"
    assert claims["exp"] == claims["tokenExp"]
    assert 1800 <= claims["exp"] - claims["iat"] <= 172800
    good = base64.urlsafe_b64encode(
        hmac.new(b"sdk_secret", f"{head}.{payload}".encode(), hashlib.sha256).digest()).decode().rstrip("=")
    assert sig == good, "signed with the SDK secret"

    assert len(req(client, "GET", "/live/classes", "s1")[1]["live"]) == 1
    status, joined = req(client, "POST", f"/live/classes/{cid}/join", "s1", {"as": "student"})
    assert status == 200, "once live, students can join even early"
    assert joined["role"] == "attendee"
    assert "zak" not in joined
    assert joined["allowShare"] is False
    assert joined["displayName"] == "Riya"


def test_one_zoom_licence_one_class_at_a_time(client):
    assert schedule(client, "t1", startTime=in_min(60), durationMin=60)[0] == 201
    status, clash = schedule(client, "t2", startTime=in_min(90), durationMin=30)
    assert status == 409
    assert clash["error"]["code"] == "HOST_BUSY"
    assert schedule(client, "t2", startTime=in_min(200))[0] == 201


def test_edit_cancel_and_end(client):
    cid = schedule(client, "t1")[1]["class"]["id"]
    status, edited = req(client, "PATCH", f"/live/classes/{cid}", "t1",
                         {"title": "Torque and Angular Momentum", "durationMin": 90})
    assert status == 200
    assert edited["class"]["title"] == "Torque and Angular Momentum"
    assert ZOOM.meetings[cid]["topic"] == "Torque and Angular Momentum"

    assert req(client, "DELETE", f"/live/classes/{cid}", "t1")[1]["status"] == "cancelled"
    assert cid not in ZOOM.meetings
    assert req(client, "POST", f"/live/classes/{cid}/join", "s1", {"as": "student"})[1]["error"]["code"] == "CLASS_CANCELLED"

    cid2 = schedule(client, "t1", startTime=in_min(400))[1]["class"]["id"]
    req(client, "POST", f"/live/classes/{cid2}/join", "t1", {"as": "host"})
    assert req(client, "DELETE", f"/live/classes/{cid2}", "t1")[1]["error"]["code"] == "CLASS_LIVE"
    assert req(client, "POST", f"/live/classes/{cid2}/end", "t1")[1]["status"] == "ended"
    assert req(client, "POST", f"/live/classes/{cid2}/join", "s1", {"as": "student"})[1]["error"]["code"] == "CLASS_ENDED"
    assert len(req(client, "GET", "/live/classes", "s1")[1]["past"]) == 2


def test_start_now_creates_goes_live_and_hands_host_ticket(client):
    status, res = req(client, "POST", "/live/classes", "t1",
                      {"title": "Doubt class", "durationMin": 45, "startNow": True, "startTime": in_min(300)})
    assert status == 201
    assert res["class"]["status"] == "live"
    assert res["ticket"]["role"] == "host"
    assert res["ticket"]["zak"] == "zak_for_me"
    start = datetime.strptime(res["class"]["startTime"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert abs((start - datetime.now(timezone.utc)).total_seconds()) < 60, "starts now, whatever startTime said"
    assert req(client, "GET", "/live/classes", "s1")[1]["live"][0]["id"] == res["class"]["id"]
    assert schedule(client, "s1", startNow=True)[0] == 403


def test_open_by_meeting_id(client):
    cid = schedule(client, "t1", startTime=in_min(5), batches=["Batch A"])[1]["class"]["id"]
    assert req(client, "POST", f"/live/classes/{cid}/join", "t1", {"as": "auto"})[1]["role"] == "host"
    assert req(client, "POST", f"/live/classes/{cid}/join", "s1", {"as": "auto"})[1]["role"] == "attendee"
    assert req(client, "POST", f"/live/classes/{cid}/join", "t2", {"as": "auto"})[1]["role"] == "attendee"
    assert req(client, "POST", f"/live/classes/{cid}/join", "s2", {"as": "auto"})[0] == 404, "not their batch"
    assert req(client, "POST", f"/live/classes/{cid}/join", "x1", {"as": "auto"})[0] == 404, "other coaching"
    assert req(client, "POST", "/live/classes/99999999999/join", "s1", {"as": "auto"})[1]["error"]["code"] == "CLASS_NOT_FOUND"


def test_bad_input_gets_a_clear_message(client):
    assert schedule(client, "t1", title="ab")[1]["error"]["code"] == "INVALID_INPUT"
    assert schedule(client, "t1", durationMin=5)[1]["error"]["code"] == "INVALID_DURATION"
    assert schedule(client, "t1", startTime=in_min(-60))[1]["error"]["code"] == "START_IN_PAST"
    assert schedule(client, "t1", startTime="nope")[1]["error"]["code"] == "INVALID_START"
    assert schedule(client, "t1", batches="A")[1]["error"]["code"] == "INVALID_BATCHES"
    assert req(client, "POST", "/live/classes/123/join", "s1", {})[0] == 404
    res = client.post("/api/live/classes", data="{not json", content_type="application/json",
                      headers={"Authorization": f"Bearer {TOKENS['t1']}"})
    assert res.status_code == 400 and res.get_json()["error"]["code"] == "INVALID_JSON"


def test_zoom_webhook(client):
    res = client.post("/api/zoom/webhook", json={"event": "endpoint.url_validation", "payload": {"plainToken": "abc"}})
    assert res.get_json()["encryptedToken"] == hmac.new(b"whsecret", b"abc", hashlib.sha256).hexdigest()

    cid = schedule(client, "t1")[1]["class"]["id"]

    def send(event, sign=True):
        raw = json.dumps({"event": event, "payload": {"object": {"id": int(cid)}}})
        ts = str(int(time.time()))
        sig = "v0=" + hmac.new(b"whsecret", f"v0:{ts}:{raw}".encode(), hashlib.sha256).hexdigest()
        return client.post("/api/zoom/webhook", data=raw, content_type="application/json",
                           headers={"x-zm-request-timestamp": ts, "x-zm-signature": sig if sign else "v0=bad"}).status_code

    assert send("meeting.started", sign=False) == 401
    assert send("meeting.started") == 200
    assert len(req(client, "GET", "/live/classes", "s1")[1]["live"]) == 1
    assert send("meeting.ended") == 200
    assert req(client, "GET", "/live/classes", "s1")[1]["past"][0]["status"] == "ended"


def test_rate_limit_on_join(client):
    cid = schedule(client, "t1", startTime=in_min(5))[1]["class"]["id"]
    codes = [req(client, "POST", f"/live/classes/{cid}/join", "s1", {"as": "student"})[0] for _ in range(13)]
    assert codes[:12] == [200] * 12 and codes[12] == 429


def test_health_and_not_configured(client, monkeypatch):
    body = client.get("/api/live/health").get_json()
    assert body == {"ok": True, "zoomApi": True, "sdk": True, "webhook": True, "store": "memory"}
    monkeypatch.setenv("ZOOM_S2S_CLIENT_SECRET", "")
    status, res = schedule(client, "t1")
    assert status == 503 and res["error"]["code"] == "ZOOM_NOT_CONFIGURED"


def test_zoom_oauth_token_is_reused():
    assert ZOOM.calls.count("oauth") == 1
