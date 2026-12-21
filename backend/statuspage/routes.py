"""Public status page routes (#129): one public read, three owner routes."""
from __future__ import annotations

from flask import Blueprint, jsonify, request, session

from backend.managed import is_managed
from backend.statuspage import service
from backend.utils.routes import require_server

statuspage_bp = Blueprint("statuspage", __name__, url_prefix="/api")

_MANAGED_ERROR = "The status page is disabled in managed mode"


@statuspage_bp.route("/public/status", methods=["GET"])
def get_public_status():
    """The one data route anyone can read; see ``service.public_view``."""
    view = service.public_status()
    if view is None:
        # Same body as the catch-all for unknown /api paths in core/app.py.
        return jsonify({"error": "endpoint not found", "path": request.path}), 404
    response = jsonify(view)
    # Flask renews a logged-in owner's session cookie on every response, and
    # that cookie must never land in a shared cache.
    scope = "private" if session else "public"
    response.headers["Cache-Control"] = f"{scope}, max-age={service.CACHE_SECONDS}"
    return response


@statuspage_bp.route("/status-page", methods=["GET"])
def get_status_page_settings():
    if is_managed():
        return jsonify({"error": _MANAGED_ERROR}), 403
    return jsonify(service.load_settings())


@statuspage_bp.route("/status-page", methods=["PUT"])
def update_status_page_settings():
    if is_managed():
        return jsonify({"error": _MANAGED_ERROR}), 403
    try:
        return jsonify(service.update_settings(request.get_json(silent=True)))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except OSError as exc:
        return jsonify({"error": f"Could not save the status page settings: {exc}"}), 500


@statuspage_bp.route("/servers/<server_id>/status-page", methods=["PUT"])
@require_server
def update_server_status_page(server_id, server):
    """Separate from PUT /settings, which refuses a running server and rewrites
    server.properties; like auto-start, this needs neither."""
    if is_managed():
        return jsonify({"error": _MANAGED_ERROR}), 403
    try:
        options = service.update_server_options(server_id, request.get_json(silent=True))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if options is None:
        return jsonify({"error": "Server not found"}), 404
    return jsonify(options)
