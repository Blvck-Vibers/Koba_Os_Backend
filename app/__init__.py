"""
__init__.py — Flask Application Factory
----------------------------------------
Creates and configures the Koba-OS Flask application.

Pattern: Application Factory
    - Extensions are initialized with init_app() pattern
    - Blueprints registered after extensions
    - Write-guard listeners attached after db.init_app()
    - All imports inside create_app() to prevent circular imports

Usage:
    from app import create_app
    app = create_app()          # defaults to FLASK_ENV or 'development'
    app = create_app('testing') # explicit environment
"""

import os
import logging
from dotenv import load_dotenv

# Load .env BEFORE anything reads os.environ (config classes, extensions, etc.)
# This is safe to call multiple times — dotenv is idempotent.
load_dotenv(override=True)


from flask import Flask

from app.config import config_map
from app.extensions import db, migrate, jwt, cors


logger = logging.getLogger(__name__)


def create_app(env: str | None = None) -> Flask:
    """
    Flask application factory.

    Args:
        env: Configuration environment name: 'development', 'testing',
             or 'production'. Falls back to the FLASK_ENV environment
             variable, then defaults to 'development'.

    Returns:
        A fully configured Flask application instance.
    """

    # ------------------------------------------------------------------
    # Resolve environment
    # ------------------------------------------------------------------
    if env is None:
        env = os.environ.get("FLASK_ENV", "development")

    config_class = config_map.get(env)
    if config_class is None:
        raise ValueError(
            f"Unknown environment '{env}'. "
            f"Choose from: {list(config_map.keys())}"
        )

    # ------------------------------------------------------------------
    # Create Flask app
    # ------------------------------------------------------------------
    flask_app = Flask(__name__)
    flask_app.config.from_object(config_class)

    # ------------------------------------------------------------------
    # Configure logging
    # ------------------------------------------------------------------
    logging.basicConfig(
        level=logging.DEBUG if flask_app.config.get("DEBUG") else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    logger.info("Starting Koba-OS backend in '%s' mode.", env)

    from app.extensions import db, migrate, jwt, cors, limiter

    # ------------------------------------------------------------------
    # Initialize extensions
    # ------------------------------------------------------------------
    db.init_app(flask_app)
    migrate.init_app(flask_app, db)
    jwt.init_app(flask_app)
    limiter.init_app(flask_app)

    @limiter.request_filter
    def _bypass_ratelimit_in_test():
        from flask import current_app
        return current_app.config.get("TESTING", False) and not current_app.config.get("RATELIMIT_ENABLED_IN_TESTS", False)

    allowed_origins = flask_app.config.get("CORS_ORIGINS") or ["http://localhost:5173"]
    cors.init_app(
        flask_app,
        resources={"/api/*": {"origins": allowed_origins}},
        supports_credentials=True,
    )

    # ------------------------------------------------------------------
    # Import all models so Alembic / Flask-Migrate discovers every table
    # ------------------------------------------------------------------
    with flask_app.app_context():
        import app.models  # noqa: F401 — side-effect: registers all ORM models

    # ------------------------------------------------------------------
    # Register write-guard event listeners
    # ------------------------------------------------------------------
    from app.utils.write_guard import register as register_write_guard
    register_write_guard(flask_app)

    # ------------------------------------------------------------------
    # Register blueprints
    # (None yet — will be added as auth, groups, members, etc. are built)
    # ------------------------------------------------------------------
    _register_blueprints(flask_app)

    # ------------------------------------------------------------------
    # Register global error handlers
    # ------------------------------------------------------------------
    _register_error_handlers(flask_app)

    # ------------------------------------------------------------------
    # Register CLI commands
    # ------------------------------------------------------------------
    from cli.seed_db import register_cli
    register_cli(flask_app)

    return flask_app


def _register_blueprints(app: Flask) -> None:
    """
    Register all API blueprints.
    Each blueprint is imported lazily here to avoid circular imports.
    Add new blueprints in dependency order.
    """
    # Health-check endpoint (no auth required)
    from app.blueprints.health import bp as health_bp
    app.register_blueprint(health_bp)

    # Auth — JWT login, OTP, refresh, /me
    from app.blueprints.auth import bp as auth_bp
    app.register_blueprint(auth_bp)

    # Groups — create, settings, lookup, summary
    from app.blueprints.groups import bp as groups_bp
    app.register_blueprint(groups_bp)

    # Members — roster, KYC onboard, roles
    from app.blueprints.members import bp as members_bp
    app.register_blueprint(members_bp)

    # Transactions — share purchases, social fund levy, ledger, savings
    from app.blueprints.transactions import bp as transactions_bp
    app.register_blueprint(transactions_bp)

    # Meetings — governance sessions, attendance, minutes
    from app.blueprints.meetings import bp as meetings_bp
    app.register_blueprint(meetings_bp)

    # Loans — application, approval, disbursement, repayments, portfolio
    from app.blueprints.loans import bp as loans_bp
    app.register_blueprint(loans_bp)

    # Fines — penalty assessment, payment, waiver
    from app.blueprints.fines import bp as fines_bp
    app.register_blueprint(fines_bp)

    # Social Fund — welfare levy contributions, claims, disbursements, reserves
    from app.blueprints.social_fund import bp as social_fund_bp
    app.register_blueprint(social_fund_bp)

    # Share-Out — end-of-cycle dividend preview, execution, and liability netting
    from app.blueprints.share_out import bp as share_out_bp
    app.register_blueprint(share_out_bp)

    # Analytics — dashboard chart data, time-series, portfolio breakdowns, KPI summary
    from app.blueprints.analytics import bp as analytics_bp
    app.register_blueprint(analytics_bp)

    # Future blueprints (uncomment as they are built):
    # from app.blueprints.reports      import bp as reports_bp
    # from app.blueprints.notifications import bp as notifications_bp
    # from app.blueprints.webhooks     import bp as webhooks_bp
    # from app.blueprints.public       import bp as public_bp




def _register_error_handlers(app: Flask) -> None:
    """Register JSON error responses for common HTTP error codes and JWT events."""
    from flask import jsonify
    from app.extensions import jwt
    from app.utils.write_guard import OperationNotPermittedError

    @jwt.unauthorized_loader
    def handle_unauthorized(msg):
        return jsonify({"error": "unauthorized", "message": msg or "Missing or invalid authorization header."}), 401

    @jwt.invalid_token_loader
    def handle_invalid_token(msg):
        return jsonify({"error": "invalid_token", "message": msg or "Invalid authorization token."}), 401

    @jwt.expired_token_loader
    def handle_expired_token(jwt_header, jwt_payload):
        return jsonify({"error": "token_expired", "message": "The authorization token has expired."}), 401

    @app.errorhandler(OperationNotPermittedError)
    def handle_write_guard(err):
        return jsonify({"error": "operation_not_permitted", "message": str(err)}), 403

    @app.errorhandler(404)
    def not_found(err):
        return jsonify({"error": "not_found", "message": "Resource not found."}), 404

    @app.errorhandler(405)
    def method_not_allowed(err):
        return jsonify({"error": "method_not_allowed", "message": str(err)}), 405

    @app.errorhandler(422)
    def unprocessable(err):
        return jsonify({"error": "unprocessable_entity", "message": str(err)}), 422

    @app.errorhandler(429)
    def ratelimit_handler(err):
        return jsonify({
            "error": "rate_limit_exceeded",
            "message": "Too many requests. Please wait a minute and try again."
        }), 429

    @app.errorhandler(500)
    def internal_error(err):
        logger.exception("Internal server error: %s", err)
        return jsonify({"error": "internal_server_error", "message": "An unexpected error occurred."}), 500
