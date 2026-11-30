"""Flask application factory and shared extensions."""
import logging
import os
import sys
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS

from backend.core.config import get_config
from backend.auth import init_auth
from backend.server.routes import server_bp
from backend.modrinth.routes import modrinth_bp
from backend.system.routes import system_bp
from backend.backups.routes import backups_bp
from backend.server.players.routes import players_bp
from backend.playit.routes import playit_bp
from backend.integrations.routes import integrations_bp
from backend.schedules.routes import schedules_bp
from backend.statuspage.routes import statuspage_bp
from backend.backups.scheduler import init_scheduler

def get_base_path() -> str:
    """Return base path that works in dev and when frozen with PyInstaller."""
    if getattr(sys, 'frozen', False):
        return sys._MEIPASS  # type: ignore[attr-defined]
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load_dotenv() -> None:
    """Load ``.env`` from project root (and optionally cwd)."""
    from dotenv import load_dotenv
    base = Path(get_base_path())
    load_dotenv(base / ".env")
    load_dotenv()


def create_app() -> Flask:
    """Create and configure the Flask application."""
    _load_dotenv()
    base_path = get_base_path()
    static_dir = Path(base_path) / "frontend" / "dist"
    static_folder_path = str(static_dir)

    app = Flask(__name__, static_folder=None)

    config = get_config()
    app.config.from_object(config)

    # Built-in authentication: fail-closed validation + the request gate. Runs
    # before any startup side effects so a misconfigured (enabled-but-unconfigured)
    # install refuses to start cleanly instead of half-initialising.
    init_auth(app)

    CORS(app, origins=config.CORS_ORIGINS)

    # Local import: backend.bedrock.service reaches the server installer, which
    # imports backend.core. A module-level import here would close that cycle
    # while backend.core is still initialising.
    from backend.bedrock.routes import bedrock_bp

    app.register_blueprint(server_bp)
    app.register_blueprint(modrinth_bp)
    app.register_blueprint(system_bp)
    app.register_blueprint(backups_bp)
    app.register_blueprint(players_bp)
    app.register_blueprint(playit_bp)
    app.register_blueprint(bedrock_bp)
    app.register_blueprint(integrations_bp)
    app.register_blueprint(schedules_bp)
    app.register_blueprint(statuspage_bp)

    # Bedrock crossplay depends on the local playit agent, and its own boot
    # auto-start skips after a graceful shutdown (which persists "stopped on
    # purpose"). Re-arm it when a server still has crossplay enabled. Best
    # effort and non-blocking: agent.start() only spawns its worker thread.
    try:
        from backend.bedrock import service as bedrock_service
        bedrock_service.resume_enabled_agents()
    except Exception:  # pragma: no cover - startup must never fail for this
        logging.getLogger(__name__).exception("bedrock agent re-arm failed")

    # playit's NetherNet signaling occasionally rejects registration (429) and
    # Geyser never retries on its own. The watchdog tails the server log and
    # restarts it a bounded number of times so NetherNet recovers without a
    # manual restart. Best effort: it only starts a daemon thread.
    try:
        from backend.bedrock import watchdog as bedrock_watchdog
        bedrock_watchdog.start()
    except Exception:  # pragma: no cover - startup must never fail for this
        logging.getLogger(__name__).exception("bedrock watchdog failed to start")

    # One-time startup cleanup: flip stale 'installing'/'starting' statuses
    # left over from a previous run. Tolerates a missing/malformed index.
    from backend.server.routes import cleanup_stale_statuses
    cleanup_stale_statuses()

    # Same idea for abandoned world uploads (up to 10 GiB each). They are
    # stranded by exactly the unclean shutdown this boot follows, so sweeping
    # here catches the case the on-next-upload sweep cannot: an interrupted
    # import on an install that never imports another world. Best-effort —
    # housekeeping must never stop the app from starting.
    try:
        from backend.backups.world_import import sweep_stale_uploads
        sweep_stale_uploads()
    except Exception:  # pragma: no cover - defensive
        app.logger.warning("Could not sweep abandoned world uploads", exc_info=True)

    # Boot the backup scheduler AFTER stale-status cleanup so any
    # config we re-register doesn't try to fire against a server that
    # was just transitioned out of 'installing'. Idempotent across
    # double-init (Werkzeug debug-reload, repeated create_app() in
    # tests) and gated by FABRICATOR_DISABLE_SCHEDULER=1.
    init_scheduler(app)
    from backend.schedules.service import register_all_jobs as register_schedule_jobs
    register_schedule_jobs()
    from backend.server.players.service import register_temp_ban_job
    register_temp_ban_job()

    @app.route(
        "/api/<path:_>",
        methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    )
    def api_not_found(_):
        """Return JSON (not the SPA's HTML) for unknown /api/... paths."""
        return jsonify({"error": "endpoint not found", "path": request.path}), 404

    @app.route("/", defaults={"path": ""})
    @app.route("/<path:path>")
    def serve_frontend(path: str):
        """Serve Vue build files when available, otherwise warn the user."""

        index_file = Path(static_folder_path) / "index.html"
        requested = Path(static_folder_path) / path

        if path and requested.exists() and requested.is_file():
            return send_from_directory(static_folder_path, path)

        if index_file.exists():
            return send_from_directory(static_folder_path, "index.html")

        return (
            jsonify(
                {
                    "error": "Frontend not built",
                    "detail": "Run `npm run build` in the frontend folder.",
                }
            ),
            503,
        )

    return app

