"""
blueprints/health.py
--------------------
Minimal health-check blueprint.
GET /api/health → 200 {"status": "ok", "service": "koba-os"}

Used by deployment infrastructure (load balancers, Docker healthchecks)
and as a smoke test that the app factory + DB connection are working.
"""

from flask import Blueprint, jsonify
from sqlalchemy import text
from app.extensions import db

bp = Blueprint("health", __name__, url_prefix="/api")


@bp.get("/health")
def health():
    """
    Liveness + readiness probe.
    Runs a trivial DB query to confirm the database connection is up.
    """
    try:
        db.session.execute(text("SELECT 1"))
        db_status = "ok"
    except Exception as exc:
        db_status = f"error: {exc}"

    status = "ok" if db_status == "ok" else "degraded"
    http_code = 200 if status == "ok" else 503

    return jsonify({
        "status": status,
        "service": "koba-os",
        "database": db_status,
    }), http_code
