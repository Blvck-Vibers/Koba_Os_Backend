import logging
from flask import Blueprint, jsonify
from sqlalchemy import text
from app.extensions import db

logger = logging.getLogger(__name__)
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
        logger.error("Health check DB query failed: %s", exc)
        db_status = "unreachable"

    ok = db_status == "ok"
    return jsonify({
        "status": "ok" if ok else "degraded",
        "service": "koba-os",
        "database": db_status,
    }), 200 if ok else 503
