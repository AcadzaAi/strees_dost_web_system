"""Application factory."""
from __future__ import annotations

from flask import Flask
from dotenv import load_dotenv

load_dotenv()

from .api.health_routes import bp as health_bp
from .api.session_routes import bp as session_bp
from .api.session_routes_academic import bp as session_academic_bp
from .api.academic_routes import bp as academic_bp
from .api.trigger_routes import bp as trigger_bp
from .api.ui_routes import bp as ui_bp
from .api.extract_routes import bp as extract_bp
from .api.user_routes import bp as user_bp
from .api.feedback_routes import bp as feedback_bp
from .api.focus_prompts_routes import bp as focus_prompts_bp
from .api.leaderboard_routes import bp as leaderboard_bp
from .api.streak_routes import bp as streak_bp
from .api.neet_routes import bp as neet_bp
from .api.support_routes import bp as support_bp, start_support_inbox
from .api.broadcast_routes import bp as broadcast_bp, ensure_indexes as broadcast_indexes
from .api.activity_routes import bp as activity_bp, ensure_indexes as activity_indexes
from .api.question_routes import init_question_service
from .config import Config
from .extensions import db, migrate, socketio, limiter
from .db.sqlite_schema_fix import ensure_sessions_academic_columns
from .realtime import socket_events  # noqa: F401
from .chat import init_chat
from .live import init_live


def create_app():
    app = Flask(__name__, static_folder="../static", static_url_path="/")
    app.config.from_object(Config)

    db.init_app(app)
    migrate.init_app(app, db)
    # Pings every 10 s (default 25 s, timeout 20 s): a phone whose connection died (network
    # switch, lift, tunnel) is noticed in about 20 s instead of 45, and reconnects sooner.
    socketio.init_app(app, cors_allowed_origins=app.config["SOCKETIO_CORS_ALLOWED_ORIGINS"],
                      ping_interval=10, ping_timeout=10)
    limiter.init_app(app)

    # Dev-time safety: if a persistent SQLite file exists, ensure optional columns
    # added in later iterations exist so the app doesn't 500 during session writes.
    with app.app_context():
        # Ensure tables exist (for local dev)
        db.create_all()
        ensure_sessions_academic_columns()

    app.register_blueprint(ui_bp)
    app.register_blueprint(session_bp)
    app.register_blueprint(session_academic_bp)
    app.register_blueprint(academic_bp)
    app.register_blueprint(health_bp)
    app.register_blueprint(trigger_bp)
    app.register_blueprint(extract_bp)
    app.register_blueprint(user_bp)
    app.register_blueprint(feedback_bp)
    app.register_blueprint(focus_prompts_bp)
    app.register_blueprint(leaderboard_bp)
    # Daily streak kept on the server (MongoDB, the chat's database): same on every phone.
    app.register_blueprint(streak_bp)
    # NEET Dost: each student's Score Check result and score history (MongoDB, like the streak).
    app.register_blueprint(neet_bp)
    # Complaints with replies both ways (app <-> support inbox), MongoDB like the chat.
    app.register_blueprint(support_bp)
    # Broadcasts: a teacher's message that pops up in students' apps until they tap Okay.
    app.register_blueprint(broadcast_bp)
    broadcast_indexes()
    # Sales activity: what students open and tap on the course / test series pages, mailed to
    # SALES_REPORT_EMAILS as a PDF every N students (Firebase homeConfig/brands/acadza/salesActivity).
    app.register_blueprint(activity_bp)
    activity_indexes()
    init_question_service(app)
    # Group chat for the student app: on only when MONGODB_URI is set.
    init_chat(app)
    # Zoom live classes for the student app (/api/live/*). Its calls answer 503 until the Zoom keys
    # are set; self-contained in app/live so it can move to the Acadza backend later.
    init_live(app)
    # Reads support replies from the Titan inbox every minute (needs SUPPORT_IMAP_PASSWORD).
    start_support_inbox(app)

    return app


__all__ = ["create_app"]
