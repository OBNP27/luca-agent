"""
db.py — database access.

Supabase is plain Postgres underneath, so we talk to it with psycopg. Thin
helpers only — the product logic lives in family.py / tools.py, not here.

CONNECTION POOL: we keep a small pool of WARM connections and reuse them. Opening a
fresh psycopg.connect() per query was costing ~1.3s each (TLS + Supabase pooler session
setup, Frankfurt) — so the web app's /api/update, which runs four queries, took ~5.5s.
A warm pool makes each query just its own round-trip. autocommit=True is correct here:
every helper runs a SINGLE statement (there are no multi-statement transactions anywhere
in the codebase), so autocommit avoids leaving connections 'idle in transaction'. The
pool is thread-safe, which the webhook's background worker threads rely on.
"""

import atexit

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import DATABASE_URL

# open=False + explicit open() is the recommended psycopg_pool lifecycle (no deprecation
# warning). It fills to min_size in the background, so import never blocks on the network.
_pool = ConnectionPool(
    DATABASE_URL,
    min_size=2,
    max_size=10,
    timeout=30,
    kwargs={"row_factory": dict_row, "autocommit": True},
    open=False,
)
_pool.open()
atexit.register(_pool.close)


def get_connection():
    """A POOLED connection as a context manager (reused, not freshly established).
    Kept for any caller that wants a raw connection; the helpers below use the pool."""
    return _pool.connection()


def fetch_one(query: str, params: tuple = ()):
    """Run a SELECT, return the first row as a dict (or None)."""
    with _pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchone()


def fetch_all(query: str, params: tuple = ()):
    """Run a SELECT, return all rows as a list of dicts."""
    with _pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchall()


def execute(query: str, params: tuple = ()):
    """Run an INSERT/UPDATE/DELETE (autocommit). Returns the first row if the query has
    a RETURNING clause, else None."""
    with _pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(query, params)
            return cur.fetchone() if cur.description else None


def claim_inbound(msg_id: str) -> bool:
    """Atomically claim a provider message id. True = first delivery (process it),
    False = a redelivery of the same message (ack and ignore). Providers resend a
    webhook whenever we don't 2xx fast enough — without this claim, one WhatsApp
    message can produce a whole ladder of replies."""
    if not msg_id:
        return True   # no id from the provider — better to process than to drop
    row = execute(
        "insert into processed_inbound (msg_id) values (%s) "
        "on conflict (msg_id) do nothing returning msg_id",
        (msg_id,),
    )
    return row is not None


def prune_processed_inbound(days: int = 7):
    """Drop old dedupe claims — redeliveries stop within hours, so a few days is
    plenty. Called from the cron tick, never from the hot path."""
    execute(
        "delete from processed_inbound where created_at < now() - make_interval(days => %s)",
        (days,),
    )
    # Same rhythm for delivery statuses — 30d keeps a month of delivery health
    # visible for debugging, then rows expire (content-free, but no need to hoard).
    execute("delete from outbound_status where created_at < now() - interval '30 days'")


def log_usage(family_id, kind: str, model: str, usage):
    """Record one API call's token usage (numbers only, never content — GDPR).
    `usage` is the SDK's response.usage object. Powers the unit-economics check
    (scripts/costs.py); a failure here must never break the conversation."""
    try:
        execute(
            "insert into model_usage (family_id, kind, model, input_tokens, output_tokens, "
            "cache_read_tokens, cache_write_tokens) values (%s,%s,%s,%s,%s,%s,%s)",
            (family_id, kind, model,
             getattr(usage, "input_tokens", 0) or 0,
             getattr(usage, "output_tokens", 0) or 0,
             getattr(usage, "cache_read_input_tokens", 0) or 0,
             getattr(usage, "cache_creation_input_tokens", 0) or 0),
        )
    except Exception:
        pass


def log_event(family_id: str, event_type: str):
    """Write an analytics event. These power the North Star metric (Weekly
    Briefed Families) as a plain SQL query later. Note: no content, just the fact."""
    execute(
        "insert into events (family_id, type) values (%s, %s)",
        (family_id, event_type),
    )
