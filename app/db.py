"""Portable SQL. SQLite is for local development; PostgreSQL for deployment."""
import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE IF NOT EXISTS actors (
 id TEXT PRIMARY KEY, role TEXT NOT NULL, capacity INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS restaurants (
 id TEXT PRIMARY KEY REFERENCES actors(id), lat DOUBLE PRECISION NOT NULL, lng DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
 id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES actors(id),
 restaurant_id TEXT NOT NULL REFERENCES actors(id), rider_id TEXT REFERENCES actors(id),
 status TEXT NOT NULL, total_cents BIGINT NOT NULL, paid INTEGER NOT NULL DEFAULT 0,
 pickup_lat DOUBLE PRECISION NOT NULL, pickup_lng DOUBLE PRECISION NOT NULL,
 drop_lat DOUBLE PRECISION NOT NULL, drop_lng DOUBLE PRECISION NOT NULL,
 created_at DOUBLE PRECISION NOT NULL, updated_at DOUBLE PRECISION NOT NULL,
 ready_at DOUBLE PRECISION, picked_up_at DOUBLE PRECISION, delivered_at DOUBLE PRECISION,
 idem_key TEXT NOT NULL, request_hash TEXT NOT NULL,
 UNIQUE(customer_id, idem_key)
);
CREATE TABLE IF NOT EXISTS offers (
 id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
 rider_id TEXT NOT NULL REFERENCES actors(id), state TEXT NOT NULL,
 created_at DOUBLE PRECISION NOT NULL, expires_at DOUBLE PRECISION NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_offer ON offers(order_id) WHERE state = 'PENDING';
CREATE UNIQUE INDEX IF NOT EXISTS one_accepted_offer ON offers(order_id) WHERE state = 'ACCEPTED';
CREATE INDEX IF NOT EXISTS rider_offer_idx ON offers(rider_id, state, expires_at);
CREATE INDEX IF NOT EXISTS order_offer_idx ON offers(order_id, created_at);
CREATE INDEX IF NOT EXISTS rider_order_idx ON orders(rider_id, status);
CREATE TABLE IF NOT EXISTS dispatch_jobs (
 order_id TEXT PRIMARY KEY REFERENCES orders(id), run_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS due_jobs ON dispatch_jobs(run_at);
CREATE TABLE IF NOT EXISTS payments (
 event_id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
 amount_cents BIGINT NOT NULL, received_at DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS local_locations (
 rider_id TEXT PRIMARY KEY REFERENCES actors(id), lat DOUBLE PRECISION NOT NULL,
 lng DOUBLE PRECISION NOT NULL, seen_at DOUBLE PRECISION NOT NULL
);
"""


class Connection:
    def __init__(self, conn, pg):
        self.conn = conn
        self.pg = pg

    def execute(self, sql, params=()):
        return self.conn.execute(sql.replace("?", "%s") if self.pg else sql, params)

    def one(self, sql, params=()):
        return self.execute(sql, params).fetchone()

    def all(self, sql, params=()):
        return self.execute(sql, params).fetchall()


class Database:
    def __init__(self, url):
        self.url = url
        self.pg = url.startswith(("postgresql://", "postgres://"))
        self.pool = None
        if not self.pg and not url.startswith("sqlite:///"):
            raise ValueError("Use PostgreSQL or sqlite:///path.")
        if not self.pg:
            self.path = url.removeprefix("sqlite:///")

    def connect(self):
        if self.pg:
            return self.pool.getconn()
        conn = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=15000")
        return conn

    @contextmanager
    def tx(self, write=False):
        conn = self.connect()
        db = Connection(conn, self.pg)
        try:
            if self.pg:
                # A transaction-scoped city lock protects all assignment/state mutations
                # across workers/processes. Location ingests never take this lock.
                if write:
                    db.execute("SELECT pg_advisory_xact_lock(640027)")
            else:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            if self.pg:
                self.pool.putconn(conn)
            else:
                conn.close()

    def initialize(self):
        if self.pg and self.pool is None:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
            self.pool = ConnectionPool(self.url, min_size=2, max_size=12,
                                      kwargs={"row_factory": dict_row}, open=False)
            self.pool.open(wait=True, timeout=30)
        if not self.pg:
            conn = self.connect()
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            finally:
                conn.close()
        with self.tx(write=True) as tx:
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    tx.execute(statement)

    def close(self):
        if self.pool is not None:
            self.pool.close()
            self.pool = None
