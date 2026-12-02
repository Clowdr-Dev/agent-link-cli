"""Transactions shared by the embedded SQLite and the PostgreSQL broker."""

from contextlib import contextmanager
import json
import sqlite3


TABLES = (
    """CREATE TABLE IF NOT EXISTS mb_group_lock (
        id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS mb_group_settings (
        id INTEGER PRIMARY KEY CHECK (id = 1), data TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS mb_group_actors (
        id TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE, data TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS mb_group_rooms (
        id TEXT PRIMARY KEY, workflow TEXT NOT NULL, correlation TEXT NOT NULL,
        due BIGINT, data TEXT NOT NULL, UNIQUE (workflow, correlation)
    )""",
    """CREATE INDEX IF NOT EXISTS mb_group_due ON mb_group_rooms (due)""",
    """CREATE TABLE IF NOT EXISTS mb_group_events (
        room TEXT NOT NULL REFERENCES mb_group_rooms(id), seq BIGINT NOT NULL,
        data TEXT NOT NULL, PRIMARY KEY (room, seq)
    )""",
    """CREATE TABLE IF NOT EXISTS mb_group_receipts (
        actor TEXT NOT NULL REFERENCES mb_group_actors(id), request_id TEXT NOT NULL,
        digest TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (actor, request_id)
    )""",
    """CREATE TABLE IF NOT EXISTS mb_group_snapshots (
        room TEXT NOT NULL REFERENCES mb_group_rooms(id), seq BIGINT NOT NULL,
        data TEXT NOT NULL, PRIMARY KEY (room, seq)
    )""",
    """CREATE TABLE IF NOT EXISTS mb_group_wake_budget (
        activation TEXT PRIMARY KEY, workflow TEXT NOT NULL, created BIGINT NOT NULL
    )""",
    """CREATE INDEX IF NOT EXISTS mb_group_wake_rate ON mb_group_wake_budget (workflow, created)""",
)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


class Store:
    def __init__(self, path=None, dsn=None):
        self.path = path
        self.dsn = dsn

    def connect(self):
        if self.dsn:
            import psycopg
            from psycopg.rows import dict_row

            return psycopg.connect(self.dsn, connect_timeout=10, row_factory=dict_row,
                                   options="-c search_path=mb_groups -c lock_timeout=15000")
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def initialize(self):
        with self.transaction(lock=False) as tx:
            if self.dsn:
                # Schema setup and upgrades use the same lock as bootstrap on all brokers.
                tx.sql("SELECT pg_catalog.pg_advisory_xact_lock(571741101, 3)")
                tx.sql("CREATE SCHEMA IF NOT EXISTS mb_groups")
                tx.sql("REVOKE ALL ON SCHEMA mb_groups FROM PUBLIC")
            for statement in TABLES:
                tx.sql(statement)
            tx.sql("INSERT INTO mb_group_lock VALUES (1, 1) ON CONFLICT (id) DO NOTHING")
            tx.sql("INSERT INTO mb_group_settings VALUES (1, '{}') ON CONFLICT (id) DO NOTHING")

    @contextmanager
    def transaction(self, lock=True, write=True):
        connection = self.connect()
        try:
            with connection:
                tx = Transaction(connection, bool(self.dsn))
                if self.dsn:
                    suffix = " FOR UPDATE" if write else " FOR SHARE"
                else:
                    connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    suffix = ""
                if lock:
                    version = tx.sql("SELECT version FROM mb_group_lock WHERE id=1" + suffix).fetchone()
                    if not version or version["version"] != 1:
                        raise RuntimeError("Unsupported group store schema")
                yield tx
        finally:
            connection.close()


class Transaction:
    def __init__(self, connection, postgres):
        self.connection = connection
        self.postgres = postgres

    def sql(self, query, *params):
        return self.connection.execute(query.replace("?", "%s") if self.postgres else query, params)

    def settings(self):
        return json.loads(self.sql("SELECT data FROM mb_group_settings WHERE id=1").fetchone()["data"])

    def save_settings(self, data):
        self.sql("UPDATE mb_group_settings SET data=? WHERE id=1", encode(data))

    def wake_count(self, workflow, since):
        return self.sql("SELECT count(*) AS total FROM mb_group_wake_budget WHERE workflow=? AND created>?",
                        workflow, since).fetchone()["total"]

    def reserve_wake(self, activation, workflow, created):
        self.sql("INSERT INTO mb_group_wake_budget VALUES (?, ?, ?)", activation, workflow, created)

    def actor(self, actor_id):
        row = self.sql("SELECT data FROM mb_group_actors WHERE id=?", actor_id).fetchone()
        return json.loads(row["data"]) if row else None

    def authenticate(self, digest):
        row = self.sql("SELECT data FROM mb_group_actors WHERE digest=?", digest).fetchone()
        return json.loads(row["data"]) if row else None

    def actor_list(self):
        return [json.loads(row["data"]) for row in self.sql("SELECT data FROM mb_group_actors ORDER BY id")]

    def bind(self, actor, digest):
        self.sql("INSERT INTO mb_group_actors VALUES (?, ?, ?)", actor["id"], digest, encode(actor))

    def save_actor(self, actor):
        self.sql("UPDATE mb_group_actors SET data=? WHERE id=?", encode(actor), actor["id"])

    def room(self, room_id):
        row = self.sql("SELECT data FROM mb_group_rooms WHERE id=?", room_id).fetchone()
        return json.loads(row["data"]) if row else None

    def find_room(self, workflow, correlation):
        row = self.sql("SELECT data FROM mb_group_rooms WHERE workflow=? AND correlation=?",
                       workflow, correlation).fetchone()
        return json.loads(row["data"]) if row else None

    def rooms(self, due=None):
        query = "SELECT data FROM mb_group_rooms"
        rows = (self.sql(query + " ORDER BY id") if due is None else
                self.sql(query + " WHERE due<=? ORDER BY due, id LIMIT 100", due))
        return (json.loads(row["data"]) for row in rows)

    def insert_room(self, room):
        self.sql("INSERT INTO mb_group_rooms VALUES (?, ?, ?, NULL, ?)",
                 room["id"], room["workflow"], room["correlation_key"], encode(room))

    def save_room(self, room):
        state = encode(room)
        self.sql("UPDATE mb_group_rooms SET data=?, due=? WHERE id=?",
                 state, room.get("due"), room["id"])
        self.sql("INSERT INTO mb_group_snapshots VALUES (?, ?, ?) ON CONFLICT (room, seq) DO NOTHING",
                 room["id"], room["revision"], state)

    def snapshot(self, room, seq):
        row = self.sql("SELECT data FROM mb_group_snapshots WHERE room=? AND seq<=? ORDER BY seq DESC LIMIT 1",
                       room, seq).fetchone()
        return json.loads(row["data"]) if row else None

    def append(self, room, event):
        self.sql("INSERT INTO mb_group_events VALUES (?, ?, ?)", room, event["seq"], encode(event))

    def events(self, room, after, through, limit):
        return [json.loads(row["data"]) for row in self.sql(
            "SELECT data FROM mb_group_events WHERE room=? AND seq>? AND seq<=? ORDER BY seq LIMIT ?",
            room, after, through, limit)]

    def update_event(self, room, event):
        self.sql("UPDATE mb_group_events SET data=? WHERE room=? AND seq=?",
                 encode(event), room, event["seq"])

    def receipt(self, actor, request_id):
        return self.sql("SELECT digest, data FROM mb_group_receipts WHERE actor=? AND request_id=?",
                        actor, request_id).fetchone()

    def save_receipt(self, actor, request_id, digest, data):
        self.sql("INSERT INTO mb_group_receipts VALUES (?, ?, ?, ?)", actor, request_id, digest, encode(data))
