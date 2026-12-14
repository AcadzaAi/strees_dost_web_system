"""An error the app shows as it is: an HTTP status, a stable code the app branches on, and a
message written for the student or teacher. Sent as {"error": {"code", "message", ...extra}}."""
from __future__ import annotations

from typing import Optional


class LiveError(Exception):
    def __init__(self, status: int, code: str, message: str, extra: Optional[dict] = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra or {}

    def to_dict(self) -> dict:
        return {"error": {"code": self.code, "message": self.message, **self.extra}}


def bad_request(code: str, message: str, extra: Optional[dict] = None) -> LiveError:
    return LiveError(400, code, message, extra)


def unauthorized(message: str = "Please log in again.") -> LiveError:
    return LiveError(401, "UNAUTHENTICATED", message)


def forbidden(code: str, message: str) -> LiveError:
    return LiveError(403, code, message)


def not_found(code: str, message: str) -> LiveError:
    return LiveError(404, code, message)


def conflict(code: str, message: str, extra: Optional[dict] = None) -> LiveError:
    return LiveError(409, code, message, extra)


def gone(code: str, message: str) -> LiveError:
    return LiveError(410, code, message)


def unavailable(code: str, message: str) -> LiveError:
    return LiveError(503, code, message)
