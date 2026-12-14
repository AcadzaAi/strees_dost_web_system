"""Where classes live: Firebase Realtime Database (the app's own project), so nothing is lost when
Render redeploys or restarts the server.

    liveClasses/
      classes/<meetingNumber>                 one class (see service.py for its fields)
      byCoaching/<coaching>/<meetingNumber> = start time (ms)   what a coaching's students list
      byHost/<zoomHost>/<meetingNumber>     = start time (ms)   one Zoom licence, one class at a time
      config/hostUsers/<acadzaUserId>       = "teacher@yourdomain.com"   Zoom user for this teacher
      config/coachingHosts/<coaching>       = "classes@yourdomain.com"   Zoom user for a coaching

Firebase is reached over its REST API with the service account the chat already uses
(FIREBASE_SERVICE_ACCOUNT_JSON). Without it (a run on your PC, tests) classes are kept in memory
until the server restarts.

To move this to the Acadza backend later, write one more class with the same methods
(get / put / update / for_coaching / for_host / host_config) and return it from get_store().
"""
from __future__ import annotations

import copy
import json
import logging
import threading
import time
from typing import Optional

import requests

from .auth import coaching_key
from .settings import settings

log = logging.getLogger(__name__)

CONFIG_CACHE_S = 60
_SCOPES = [
    "https://www.googleapis.com/auth/firebase.database",
    "https://www.googleapis.com/auth/userinfo.email",
]


def host_key(zoom_user: str) -> str:
    return coaching_key(zoom_user)


class MemoryStore:
    kind = "memory"

    def __init__(self) -> None:
        self.classes: dict[str, dict] = {}
        self.config = {"hostUsers": {}, "coachingHosts": {}}
        self._lock = threading.Lock()

    def get(self, mn) -> Optional[dict]:
        with self._lock:
            c = self.classes.get(str(mn))
            return copy.deepcopy(c) if c else None

    def put(self, record: dict) -> None:
        with self._lock:
            self.classes[str(record["meetingNumber"])] = copy.deepcopy(record)

    def update(self, mn, patch: dict) -> None:
        with self._lock:
            c = self.classes.get(str(mn))
            if c is not None:
                for k, v in patch.items():
                    if v is None:
                        c.pop(k, None)
                    else:
                        c[k] = copy.deepcopy(v)

    def for_coaching(self, coaching: str, since_ms: int) -> list[dict]:
        with self._lock:
            return [copy.deepcopy(c) for c in self.classes.values()
                    if c["coaching"] == coaching and c["startMs"] >= since_ms]

    def for_host(self, zoom_user: str, since_ms: int) -> list[dict]:
        key = host_key(zoom_user)
        with self._lock:
            return [copy.deepcopy(c) for c in self.classes.values()
                    if host_key(c["zoomHostUser"]) == key and c["startMs"] >= since_ms]

    def host_config(self) -> dict:
        return self.config


class FirebaseStore:
    kind = "firebase"

    def __init__(self, service_account_json: str, database_url: str, root: str) -> None:
        from google.oauth2 import service_account

        self._creds = service_account.Credentials.from_service_account_info(
            json.loads(service_account_json), scopes=_SCOPES
        )
        self._base = database_url.rstrip("/")
        self._root = root.strip("/")
        self._session = requests.Session()
        self._lock = threading.Lock()
        self._config_cache: Optional[tuple[float, dict]] = None

    # ── REST plumbing ──
    def _auth(self) -> dict:
        from google.auth.transport.requests import Request

        with self._lock:
            if not self._creds.valid or self._creds.expiry is None \
                    or self._creds.expiry.timestamp() - time.time() < 300:
                self._creds.refresh(Request())
            return {"Authorization": f"Bearer {self._creds.token}"}

    def _url(self, path: str = "") -> str:
        path = f"{self._root}/{path}".strip("/")
        return f"{self._base}/{path}.json"

    def _get(self, path: str):
        res = self._session.get(self._url(path), headers=self._auth(), timeout=10)
        res.raise_for_status()
        return res.json()

    def _patch_root(self, updates: dict) -> None:
        # One multi-path update: the class and its two index entries change together.
        res = self._session.patch(self._url(), headers=self._auth(), json=updates, timeout=10)
        res.raise_for_status()

    # ── the store ──
    def get(self, mn) -> Optional[dict]:
        v = self._get(f"classes/{mn}")
        return v if isinstance(v, dict) else None

    def put(self, record: dict) -> None:
        mn = str(record["meetingNumber"])
        self._patch_root({
            f"classes/{mn}": record,
            f"byCoaching/{record['coaching']}/{mn}": record["startMs"],
            f"byHost/{host_key(record['zoomHostUser'])}/{mn}": record["startMs"],
        })

    def update(self, mn, patch: dict) -> None:
        updates = {f"classes/{mn}/{k}": v for k, v in patch.items()}
        if patch.get("startMs") is not None:
            current = self.get(mn)
            if current:
                updates[f"byCoaching/{current['coaching']}/{mn}"] = patch["startMs"]
                updates[f"byHost/{host_key(current['zoomHostUser'])}/{mn}"] = patch["startMs"]
        self._patch_root(updates)

    def _ids_since(self, path: str, since_ms: int) -> list[str]:
        # The whole small index (meeting number -> start ms), filtered here: a REST query with
        # orderBy would need an index rule added to the database first.
        index = self._get(path)
        if not isinstance(index, dict):
            return []
        return [k for k, v in index.items() if isinstance(v, (int, float)) and v >= since_ms]

    def _many(self, ids: list[str]) -> list[dict]:
        out = []
        for i in ids:
            try:
                c = self.get(i)
            except requests.RequestException:
                c = None
            if c:
                out.append(c)
        return out

    def for_coaching(self, coaching: str, since_ms: int) -> list[dict]:
        return self._many(self._ids_since(f"byCoaching/{coaching}", since_ms))

    def for_host(self, zoom_user: str, since_ms: int) -> list[dict]:
        return self._many(self._ids_since(f"byHost/{host_key(zoom_user)}", since_ms))

    def host_config(self) -> dict:
        now = time.time()
        if self._config_cache and self._config_cache[0] > now:
            return self._config_cache[1]
        v = self._get("config") or {}
        value = {"hostUsers": v.get("hostUsers") or {}, "coachingHosts": v.get("coachingHosts") or {}}
        self._config_cache = (now + CONFIG_CACHE_S, value)
        return value


_store = None
_store_lock = threading.Lock()


def get_store():
    global _store
    with _store_lock:
        if _store is None:
            if settings.FIREBASE_SERVICE_ACCOUNT_JSON:
                _store = FirebaseStore(settings.FIREBASE_SERVICE_ACCOUNT_JSON,
                                       settings.FIREBASE_DATABASE_URL, settings.FIREBASE_ROOT)
            else:
                log.warning("live: FIREBASE_SERVICE_ACCOUNT_JSON not set, classes kept in memory only")
                _store = MemoryStore()
        return _store


def use_memory_store() -> MemoryStore:
    """Tests: start from an empty in-memory store."""
    global _store
    with _store_lock:
        _store = MemoryStore()
        return _store
