"""
config.py
---------
Configuration classes for Koba-OS Flask application.

Three environments:
    DevelopmentConfig  — local development with SQLite fallback
    TestingConfig      — in-memory SQLite for unit tests
    ProductionConfig   — PostgreSQL with strict security settings

The active configuration is selected in create_app() based on the
FLASK_ENV environment variable (or defaults to 'development').

All secrets MUST be set via environment variables / .env file.
Never hardcode secrets in this file.
"""

import os
import sys
from datetime import timedelta


class BaseConfig:
    """Shared configuration inherited by all environments."""

    # ------------------------------------------------------------------
    # Security
    # ------------------------------------------------------------------
    SECRET_KEY: str = os.environ.get("SECRET_KEY", "change-me-in-production")

    # JWT settings
    JWT_SECRET_KEY: str = os.environ.get("JWT_SECRET_KEY", "jwt-change-me-in-production")
    JWT_ACCESS_TOKEN_EXPIRES: timedelta = timedelta(hours=1)
    JWT_REFRESH_TOKEN_EXPIRES: timedelta = timedelta(days=30)
    JWT_ALGORITHM: str = "HS256"

    # ------------------------------------------------------------------
    # SQLAlchemy
    # ------------------------------------------------------------------
    SQLALCHEMY_TRACK_MODIFICATIONS: bool = False
    SQLALCHEMY_ECHO: bool = False  # set True to log SQL in dev

    # ------------------------------------------------------------------
    # CORS
    # ------------------------------------------------------------------
    CORS_ORIGINS: list[str] = [
        origin.strip()
        for origin in os.environ.get("CORS_ORIGINS", "http://localhost:5173").split(",")
        if origin.strip()
    ]

    # ------------------------------------------------------------------
    # Rate Limiting (Flask-Limiter)
    # ------------------------------------------------------------------
    RATELIMIT_ENABLED: bool = os.environ.get("RATELIMIT_ENABLED", "true").lower() in ("true", "1", "yes")
    RATELIMIT_STORAGE_URI: str = os.environ.get("RATELIMIT_STORAGE_URI", "memory://")
    RATELIMIT_STRATEGY: str = "moving-window"
    RATELIMIT_HEADERS_ENABLED: bool = True

    # ------------------------------------------------------------------
    # Application
    # ------------------------------------------------------------------
    API_PREFIX: str = "/api"
    PROPAGATE_EXCEPTIONS: bool = True


class DevelopmentConfig(BaseConfig):
    """
    Local development configuration.
    Connects to a local PostgreSQL database by default.
    Override DATABASE_URL in .env to use a different DB.
    """

    DEBUG: bool = True
    TESTING: bool = False

    SQLALCHEMY_DATABASE_URI: str = os.environ.get(
        "DATABASE_URL",
        "postgresql://postgres:postgres@localhost:5432/koba_os_dev",
    )
    SQLALCHEMY_ECHO: bool = False  # flip to True to debug raw SQL


class TestingConfig(BaseConfig):
    """
    Testing configuration.
    Uses an in-memory SQLite database so tests run without Postgres.
    """

    DEBUG: bool = False
    TESTING: bool = True

    SQLALCHEMY_DATABASE_URI: str = "sqlite:///:memory:"
    JWT_ACCESS_TOKEN_EXPIRES: timedelta = timedelta(minutes=5)

    # Disable rate limits during bulk unit test execution (enabled explicitly in security tests)
    RATELIMIT_ENABLED: bool = False

    # Disable CSRF and simplify auth in test context
    WTF_CSRF_ENABLED: bool = False


class ProductionConfig(BaseConfig):
    """
    Production configuration.
    DATABASE_URL and all secrets MUST be set as environment variables.
    """

    DEBUG: bool = False
    TESTING: bool = False

    SQLALCHEMY_DATABASE_URI: str = os.environ["DATABASE_URL"]  # raises if missing

    # Strict JWT expiry in production
    JWT_ACCESS_TOKEN_EXPIRES: timedelta = timedelta(minutes=30)
    JWT_REFRESH_TOKEN_EXPIRES: timedelta = timedelta(days=7)

    # Force HTTPS cookies in production (when behind a proxy)
    SESSION_COOKIE_SECURE: bool = True
    SESSION_COOKIE_HTTPONLY: bool = True
    SESSION_COOKIE_SAMESITE: str = "Lax"


# Config map for create_app() selection
config_map = {
    "development": DevelopmentConfig,
    "testing":     TestingConfig,
    "production":  ProductionConfig,
}
