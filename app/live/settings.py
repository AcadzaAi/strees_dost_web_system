"""Live classes (Zoom) configuration, all from the environment (Render dashboard -> Environment).

Nothing here is a secret by default: the Zoom keys are only ever read from the environment and
never leave this server (the app gets a short-lived signed token, see sdk_token.py).
"""
from __future__ import annotations

import os


def _list(name: str) -> list[str]:
    return [v.strip() for v in os.getenv(name, "").split(",") if v.strip()]


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "") or default)
    except ValueError:
        return default


# Zoom: a Meeting SDK token must live between 30 minutes and 48 hours.
_MIN_SDK_TTL, _MAX_SDK_TTL = 1800, 172800


class _Settings:
    """Read on every access, so tests (and a changed environment) see new values at once."""

    @property
    def ACADZA_API_BASE(self) -> str:
        return os.getenv("ACADZA_API_BASE", "https://api.acadza.in").rstrip("/")

    @property
    def LIVE_ADMIN_IDS(self) -> set[str]:
        # Acadza user ids that may host and change every class of their coaching.
        return set(_list("LIVE_ADMIN_IDS"))

    # ── Zoom Meeting SDK app (Marketplace > General App > Meeting SDK) ──
    @property
    def SDK_KEY(self) -> str:
        return os.getenv("ZOOM_MEETING_SDK_KEY", "").strip()

    @property
    def SDK_SECRET(self) -> str:
        return os.getenv("ZOOM_MEETING_SDK_SECRET", "").strip()

    @property
    def SDK_TTL_SECONDS(self) -> int:
        ttl = _int("SDK_TOKEN_TTL_SECONDS", _int("SIGNATURE_TTL_SECONDS", 86400))
        return min(_MAX_SDK_TTL, max(_MIN_SDK_TTL, ttl))

    # ── Zoom Server-to-Server OAuth app (same Zoom account) ──
    @property
    def S2S_ACCOUNT_ID(self) -> str:
        return os.getenv("ZOOM_S2S_ACCOUNT_ID", "").strip()

    @property
    def S2S_CLIENT_ID(self) -> str:
        return os.getenv("ZOOM_S2S_CLIENT_ID", "").strip()

    @property
    def S2S_CLIENT_SECRET(self) -> str:
        return os.getenv("ZOOM_S2S_CLIENT_SECRET", "").strip()

    @property
    def DEFAULT_HOST_USER(self) -> str:
        # The licensed Zoom user that owns a class when Firebase names none for the teacher or the
        # coaching ("me" = the account that made the Server-to-Server app).
        return os.getenv("ZOOM_DEFAULT_HOST_USER", "me").strip() or "me"

    @property
    def WEBHOOK_SECRET(self) -> str:
        return os.getenv("ZOOM_WEBHOOK_SECRET_TOKEN", "").strip()

    @property
    def AUTO_RECORDING(self) -> str:
        v = os.getenv("ZOOM_AUTO_RECORDING", "none").strip()
        return v if v in ("none", "local", "cloud") else "none"

    @property
    def TIMEZONE(self) -> str:
        return os.getenv("CLASS_TIMEZONE", "Asia/Kolkata").strip() or "Asia/Kolkata"

    # ── Firebase Realtime Database (where classes are kept) ──
    @property
    def FIREBASE_SERVICE_ACCOUNT_JSON(self) -> str:
        # The same value the chat already uses for notifications.
        return os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()

    @property
    def FIREBASE_DATABASE_URL(self) -> str:
        return os.getenv(
            "FIREBASE_DATABASE_URL",
            "https://acadza-dost-default-rtdb.asia-southeast1.firebasedatabase.app",
        ).rstrip("/")

    @property
    def FIREBASE_ROOT(self) -> str:
        return os.getenv("LIVE_FIREBASE_ROOT", "liveClasses").strip("/") or "liveClasses"

    @property
    def zoom_api_ready(self) -> bool:
        return bool(self.S2S_ACCOUNT_ID and self.S2S_CLIENT_ID and self.S2S_CLIENT_SECRET)

    @property
    def sdk_ready(self) -> bool:
        return bool(self.SDK_KEY and self.SDK_SECRET)


settings = _Settings()

__all__ = ["settings"]
