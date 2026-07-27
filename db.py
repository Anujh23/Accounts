"""Postgres-backed persistence for the poller.

Connection-POOLED (psycopg2 ThreadedConnectionPool). The previous version
shared one global connection between the background poller thread and Flask
request threads; the lock only guarded connection setup, not the cursor, so
concurrent use raised "another command is already in progress" and those
errors were swallowed — silently dropping review-queue writes. The pool gives
each thread its own connection, so writes and reads never collide.

Reads DATABASE_URL from env. Tables auto-created on first use.

Schema:
  poller_processed     - cf_payment_id PK, product, processed_at
  poller_review_queue  - id PK, ts, product, reason, cf_payment_id (unique),
                         payload jsonb, resolved_at
"""
import json
import os
import threading
import time
from contextlib import contextmanager

import psycopg2
import psycopg2.extras
from psycopg2 import pool

_pool = None
_pool_lock = threading.Lock()
_schema_ready = False


def _get_pool():
    """Lazily build the connection pool. Render's DATABASE_URL already carries
    sslmode/host/db, so we just hand it to the pool verbatim."""
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                url = os.getenv("DATABASE_URL")
                if not url:
                    raise RuntimeError("DATABASE_URL not set in environment")
                _pool = pool.ThreadedConnectionPool(
                    1, 16, dsn=url, connect_timeout=10)
    return _pool


def _borrow(p, timeout=10.0):
    """getconn() that waits for a free connection instead of raising
    PoolError the instant the pool is momentarily exhausted (a burst of
    concurrent callers > maxconn). Retries until a connection frees or the
    timeout elapses."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return p.getconn()
        except pool.PoolError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


@contextmanager
def _cursor(dict_rows=False):
    """Borrow a pooled connection, yield an autocommit cursor, always return
    the connection. A connection that errored is closed on return so the pool
    replaces it with a fresh one (no stale-connection reuse)."""
    p = _get_pool()
    conn = _borrow(p)
    broken = False
    try:
        conn.autocommit = True
        factory = psycopg2.extras.RealDictCursor if dict_rows else None
        with conn.cursor(cursor_factory=factory) as cur:
            yield cur
    except psycopg2.Error:
        broken = True
        raise
    finally:
        p.putconn(conn, close=broken)


def _ensure_schema():
    global _schema_ready
    if _schema_ready:
        return
    with _cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS poller_processed (
                cf_payment_id TEXT PRIMARY KEY,
                product       TEXT,
                processed_at  TIMESTAMPTZ DEFAULT NOW()
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS poller_review_queue (
                id            SERIAL PRIMARY KEY,
                ts            TIMESTAMPTZ DEFAULT NOW(),
                product       TEXT,
                reason        TEXT,
                cf_payment_id TEXT,
                payload       JSONB,
                resolved_at   TIMESTAMPTZ
            );
        """)
        # Back-fill the column for tables created before it existed.
        cur.execute("ALTER TABLE poller_review_queue "
                    "ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMPTZ;")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_review_queue_ts "
                    "ON poller_review_queue (ts DESC);")
        # Collapse any pre-existing duplicate cf rows (keep newest) so the
        # unique index below can be created, then let log_review UPSERT.
        cur.execute("""
            DELETE FROM poller_review_queue a
            USING poller_review_queue b
            WHERE a.cf_payment_id = b.cf_payment_id
              AND a.cf_payment_id IS NOT NULL
              AND a.id < b.id;
        """)
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS uq_review_cf "
                    "ON poller_review_queue (cf_payment_id) "
                    "WHERE cf_payment_id IS NOT NULL;")
    _schema_ready = True


def load_processed():
    """All cf_payment_ids already handled — warms the in-memory dedup set."""
    _ensure_schema()
    with _cursor() as cur:
        cur.execute("SELECT cf_payment_id FROM poller_processed")
        return {row[0] for row in cur.fetchall()}


def mark_processed(cf_payment_id, product):
    """Insert (or no-op if already present)."""
    _ensure_schema()
    with _cursor() as cur:
        cur.execute(
            "INSERT INTO poller_processed (cf_payment_id, product) "
            "VALUES (%s, %s) ON CONFLICT (cf_payment_id) DO NOTHING",
            (cf_payment_id, product),
        )


def log_review(product, reason, cf_payment_id, payload):
    """UPSERT one review entry keyed by cf_payment_id. Re-logging the same
    payment refreshes reason/payload/ts and clears resolved_at instead of
    creating a duplicate row."""
    _ensure_schema()
    with _cursor() as cur:
        cur.execute(
            "INSERT INTO poller_review_queue "
            "  (product, reason, cf_payment_id, payload) "
            "VALUES (%s, %s, %s, %s::jsonb) "
            "ON CONFLICT (cf_payment_id) WHERE cf_payment_id IS NOT NULL "
            "DO UPDATE SET reason = EXCLUDED.reason, "
            "  payload = EXCLUDED.payload, ts = NOW(), resolved_at = NULL",
            (product, reason, cf_payment_id,
             json.dumps(payload, ensure_ascii=False)),
        )


def fetch_review_queue(limit=100, product=None, include_resolved=False):
    """Recent review entries, newest first. Unresolved-only by default;
    optional product filter. Paginated (default 100) so the response stays
    small and fast."""
    _ensure_schema()
    sql = ("SELECT id, ts, product, reason, cf_payment_id, payload, resolved_at "
           "FROM poller_review_queue")
    conds, args = [], []
    if not include_resolved:
        conds.append("resolved_at IS NULL")
    if product:
        conds.append("product = %s")
        args.append(product)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY ts DESC LIMIT %s"
    args.append(limit)
    with _cursor(dict_rows=True) as cur:
        cur.execute(sql, args)
        rows = cur.fetchall()
    out = []
    for r in rows:
        out.append({
            "id": r["id"],
            "ts": r["ts"].strftime("%Y-%m-%dT%H:%M:%S") if r["ts"] else None,
            "product": r["product"],
            "reason": r["reason"],
            "cf_payment_id": r["cf_payment_id"],
            "resolved_at": (r["resolved_at"].strftime("%Y-%m-%dT%H:%M:%S")
                            if r["resolved_at"] else None),
            **(r["payload"] or {}),
        })
    return out


def mark_resolved(cf_payment_id):
    """Mark a review entry resolved so it drops out of the default queue.
    Returns the number of rows updated."""
    _ensure_schema()
    with _cursor() as cur:
        cur.execute("UPDATE poller_review_queue SET resolved_at = NOW() "
                    "WHERE cf_payment_id = %s", (cf_payment_id,))
        return cur.rowcount
