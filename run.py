"""
run.py — Koba-OS development entry point.

Usage:
    python run.py                    # starts development server
    flask run --host=0.0.0.0        # alternative

For production, use Gunicorn:
    gunicorn "app:create_app('production')" -b 0.0.0.0:8000 -w 4
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import create_app

app = create_app()

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=5000,
        debug=app.config.get("DEBUG", False),
    )
