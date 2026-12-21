"""Test setup: dummy credentials so the modules import without a real database or API.

Only pure functions are tested here; nothing talks to Postgres, Claude or WhatsApp.
"""
import logging
import os

os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:1/test")
logging.getLogger("psycopg.pool").setLevel(logging.CRITICAL)
