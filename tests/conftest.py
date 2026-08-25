"""
tests/conftest.py
-----------------
Pytest configuration and SQLite dialect shims for PostgreSQL-specific types
(JSONB, UUID) to allow fast in-memory unit tests.
"""

from sqlalchemy.ext.compiler import compiles
from sqlalchemy.dialects.postgresql import JSONB, UUID


@compiles(JSONB, "sqlite")
def compile_jsonb_sqlite(type_, compiler, **kw):
    return "TEXT"


@compiles(UUID, "sqlite")
def compile_uuid_sqlite(type_, compiler, **kw):
    return "CHAR(36)"
