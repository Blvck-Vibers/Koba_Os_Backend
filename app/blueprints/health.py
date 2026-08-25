"""
blueprints/health.py — Koba-OS liveness + readiness probe.
"""

from flask import Blueprint, jsonify
from sqlalchemy import text
from app.extensions import db

bp = Blueprint("health", __name__, url_prefix="/api")


@bp.get("/health")
def health():
    """
    GET /api/health
    Liveness probe — also confirms DB connectivity (readiness).
    Returns 200 when healthy, 503 when the database is unreachable.
    """
    try:
        db.session.execute(text("SELECT 1"))
        db_status = "ok"
    except Exception as exc:
        db_status = f"error: {exc}"

    ok = db_status == "ok"
    return jsonify({
        "status": "ok" if ok else "degraded",
        "service": "koba-os",
        "database": db_status,
    }), 200 if ok else 503
