"""
extensions.py
-------------
Singleton Flask extension instances for Koba-OS.

All extensions are instantiated here WITHOUT an app object (application
factory pattern).  They are bound to a Flask app inside create_app() via
the init_app() method.

Usage in blueprints / services:
    from app.extensions import db, jwt, migrate, cors
"""

from flask_sqlalchemy import SQLAlchemy
from flask_migrate import Migrate
from flask_jwt_extended import JWTManager
from flask_cors import CORS
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

# SQLAlchemy — ORM and session management
db = SQLAlchemy()

# Flask-Migrate — Alembic migration wrapper
migrate = Migrate()

# Flask-JWT-Extended — JWT auth, access + refresh token management
jwt = JWTManager()

# Flask-CORS — Cross-Origin Resource Sharing (for React frontend dev server)
cors = CORS()

# Flask-Limiter — Rate limiting & abuse protection
limiter = Limiter(
    key_func=get_remote_address,
    default_limits=["120 per minute"],
)

