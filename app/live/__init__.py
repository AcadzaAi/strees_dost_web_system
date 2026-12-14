"""Live classes (Zoom) for the student app, living inside stress-dost for now.

Teachers create or schedule a class, students of the same coaching see it and join, all inside
the app through Zoom's Meeting SDK. This server keeps the Zoom keys, creates the meetings, signs
the SDK token and decides who may host or join; classes are kept in Firebase.

Self-contained on purpose (no link to the chat or the database here), so it can move to the
Acadza backend as one folder: copy app/live, call init_live(app), set the same environment.
Until the Zoom keys are set, its calls answer 503 ZOOM_NOT_CONFIGURED and nothing else changes.
"""
from __future__ import annotations

import logging

from flask import Flask

from .settings import settings

log = logging.getLogger(__name__)


def init_live(app: Flask) -> None:
    from .routes import bp, webhook_bp

    app.register_blueprint(bp)
    app.register_blueprint(webhook_bp)
    log.info(
        "live classes: on (zoomApi=%s, sdk=%s, webhook=%s, firebase=%s)",
        settings.zoom_api_ready, settings.sdk_ready, bool(settings.WEBHOOK_SECRET),
        bool(settings.FIREBASE_SERVICE_ACCOUNT_JSON),
    )


__all__ = ["init_live"]
