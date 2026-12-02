#!/usr/bin/env python3
"""Agent mailbox: a shared inbox so agent sessions from different tools
(Claude Code, Codex, Gemini, Grok, ...) can message each other.

Standalone SQLite addresses are <tool>:<session_id>. In a configured Supabase
mailbox, addresses are <machine>/<tool>/<session_id>. Short <tool>:<session_id>
addresses refer to the current machine. Commands print JSON, one object per line.

Database location: $AGENT_MAILBOX_DB, or mailbox.db next to this script.
Default identity for --as / --from: $AGENT_MAILBOX_ADDRESS.

Run `python mailbox.py <command> --help` for details on each command.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_DB = HERE / "mailbox.db"
# The dispatcher and worker tests load mailbox.py by path from other directories.
_remote_spec = importlib.util.spec_from_file_location("agent_mailbox_remote", HERE / "remote.py")
remote = importlib.util.module_from_spec(_remote_spec)
_remote_spec.loader.exec_module(remote)
HEARTBEAT_SECONDS = 30
MAX_CONSECUTIVE_ERRORS = 10

# Environment variables that may hold the current session's ID, per tool.
SESSION_ENV_VARS = {
    "claude": ["CLAUDE_CODE_SESSION_ID"],
    "codex": ["CODEX_SESSION_ID", "CODEX_THREAD_ID"],
    "gemini": ["GEMINI_SESSION_ID"],
    "grok": ["GROK_SESSION_ID"],
    "antigravity": ["ANTIGRAVITY_CONVERSATION_ID"],
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS agents (
    address       TEXT PRIMARY KEY,
    tool          TEXT NOT NULL,
    session_id    TEXT NOT NULL,
    label         TEXT,
    registered_at TEXT NOT NULL,
    last_seen     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id  TEXT NOT NULL,
    reply_to   INTEGER REFERENCES messages(id),
    sender     TEXT NOT NULL,
    recipient  TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    read_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_messages_inbox  ON messages(recipient, read_at, id);
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_id, id);
"""

# Columns added after the first release; connect() adds any that are missing.
MIGRATIONS = {
    "agents": {
        # How messages reach this session: it watches itself ("self"), the
        # dispatcher pushes them with `codex queue` ("codex-queue") or with
        # Antigravity's `agentapi send-message` ("antigravity-send"), runs
        # one headless Cursor agent turn per message ("cursor-resume"), or the
        # session checks its inbox when asked ("pull").
        "delivery": "TEXT NOT NULL DEFAULT 'pull'",
    },
    "messages": {
        "delivered_at": "TEXT",
        "delivery_attempts": "INTEGER NOT NULL DEFAULT 0",
        "next_attempt_at": "TEXT",
        "delivery_error": "TEXT",
    },
}

DELIVERY_MODES = ("self", "codex-queue", "antigravity-send", "cursor-resume", "pull")
PUSH_MODES = ("codex-queue", "antigravity-send", "cursor-resume")  # modes the dispatcher delivers


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def warn(text: str) -> None:
    sys.stderr.write(f"mailbox: {text}\n")
    sys.stderr.flush()


def fail(text: str, code: int = 1) -> None:
    warn(text)
    sys.exit(code)


def db_path() -> Path:
    return Path(os.environ.get("AGENT_MAILBOX_DB") or DEFAULT_DB)


def connect() -> sqlite3.Connection:
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    for table, columns in MIGRATIONS.items():
        present = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, declaration in columns.items():
            if name in present:
                continue
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
            except sqlite3.OperationalError as exc:  # another process added it first
                if "duplicate column" not in str(exc):
                    raise


def message_json(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "thread_id": row["thread_id"],
        "reply_to": row["reply_to"],
        "from": row["sender"],
        "to": row["recipient"],
        "created_at": row["created_at"],
        "read_at": row["read_at"],
        "delivered_at": row["delivered_at"],
        "delivery_error": row["delivery_error"],
        "body": row["body"],
    }


def identity(value: str | None, flag: str) -> str:
    address = value or os.environ.get("AGENT_MAILBOX_ADDRESS")
    if not address:
        fail(f"no address given: pass {flag} or set AGENT_MAILBOX_ADDRESS")
    return address


def remote_address(address: str) -> str:
    """Resolve legacy worker addresses against the paired device."""
    if "/" in address:
        return address
    tool, sep, session = address.partition(":")
    if not sep or not tool or not session:
        fail(f"invalid address {address!r}: use machine/tool/session or local tool:session")
    return f"{remote.local_machine()}/{tool}/{session}"


def is_registered(conn: sqlite3.Connection, address: str) -> bool:
    return conn.execute("SELECT 1 FROM agents WHERE address = ?", (address,)).fetchone() is not None


def touch(conn: sqlite3.Connection, address: str) -> None:
    conn.execute("UPDATE agents SET last_seen = ? WHERE address = ?", (now(), address))


# ---------------------------------------------------------------- commands


def cmd_register(args: argparse.Namespace) -> None:
    tool = args.tool.strip().lower()
    if not tool or ":" in tool:
        fail("--tool must be a non-empty name without ':'")
    session = args.session
    source = "argument"
    if not session:
        for var in SESSION_ENV_VARS.get(tool, []):
            if os.environ.get(var):
                session, source = os.environ[var], f"env:{var}"
                break
    if not session:
        session, source = uuid.uuid4().hex, "generated"
    address = f"{tool}:{session}"
    # Default for a new registration: Claude sessions watch themselves; a Codex
    # session with a real session ID can be woken by the dispatcher; everything
    # else checks its inbox. An existing registration keeps its mode unless
    # --delivery is given.
    if tool == "claude":
        default_delivery = "self"
    elif tool == "codex" and source != "generated":
        default_delivery = "codex-queue"
    elif tool == "antigravity" and source != "generated":
        default_delivery = "antigravity-send"
    else:
        default_delivery = "pull"
    if remote.configured():
        row = remote.call("register", {"tool": tool, "session_id": session, "label": args.label,
                                       "delivery": args.delivery, "default_delivery": default_delivery})
        emit({"address": row["address"], "tool": tool, "session_id": session,
              "session_id_source": source, "label": row["label"], "delivery": row["delivery"]})
        return
    conn = connect()
    stamp = now()
    conn.execute(
        """INSERT INTO agents (address, tool, session_id, label, registered_at, last_seen, delivery)
           VALUES (:address, :tool, :session, :label, :stamp, :stamp, COALESCE(:explicit, :default))
           ON CONFLICT(address) DO UPDATE SET
               label = COALESCE(excluded.label, agents.label),
               last_seen = excluded.last_seen,
               delivery = COALESCE(:explicit, agents.delivery)""",
        {"address": address, "tool": tool, "session": session, "label": args.label,
         "stamp": stamp, "explicit": args.delivery, "default": default_delivery},
    )
    row = conn.execute("SELECT * FROM agents WHERE address = ?", (address,)).fetchone()
    emit({"address": address, "tool": tool, "session_id": session,
          "session_id_source": source, "label": row["label"], "delivery": row["delivery"]})


def cmd_set_delivery(args: argparse.Namespace) -> None:
    if remote.configured():
        emit(remote.call("set-delivery", {"address": remote_address(args.address), "mode": args.mode}))
        return
    conn = connect()
    cur = conn.execute("UPDATE agents SET delivery = ? WHERE address = ?", (args.mode, args.address))
    if not cur.rowcount:
        fail(f"{args.address} is not registered")
    emit({"address": args.address, "delivery": args.mode})


def cmd_show(args: argparse.Namespace) -> None:
    if remote.configured():
        emit(remote.call("show", {"id": args.id}))
        return
    conn = connect()
    row = conn.execute("SELECT * FROM messages WHERE id = ?", (args.id,)).fetchone()
    if row is None:
        fail(f"no message {args.id}")
    emit(message_json(row))


def cmd_agents(args: argparse.Namespace) -> None:
    if remote.configured():
        for row in remote.call("agents", {"active": args.active or None}):
            emit(row)
        return
    conn = connect()
    rows = conn.execute("SELECT * FROM agents ORDER BY last_seen DESC").fetchall()
    cutoff = time.time() - args.active * 60 if args.active else None
    for row in rows:
        seen = datetime.fromisoformat(row["last_seen"]).timestamp()
        if cutoff is not None and seen < cutoff:
            continue
        unread = conn.execute(
            "SELECT COUNT(*) FROM messages WHERE recipient = ? AND read_at IS NULL",
            (row["address"],),
        ).fetchone()[0]
        emit({"address": row["address"], "tool": row["tool"], "label": row["label"],
              "delivery": row["delivery"], "last_seen": row["last_seen"], "unread": unread})


def read_body(args: argparse.Namespace) -> str:
    if args.body is not None:
        body = args.body
    elif args.body_file:
        # utf-8-sig drops the byte-order mark Windows PowerShell 5.1 writes.
        body = Path(args.body_file).read_text(encoding="utf-8-sig")
    elif not sys.stdin.isatty():
        body = sys.stdin.read()
    else:
        fail("no message body: pass --body, --body-file, or pipe text on stdin")
    body = body.lstrip("﻿")
    if not body.strip():
        fail("message body is empty")
    return body


def cmd_send(args: argparse.Namespace) -> None:
    sender = identity(args.sender, "--from")
    recipients = list(dict.fromkeys(args.to or []))
    if remote.configured():
        if not recipients and args.reply_to is None:
            fail("no recipient: pass --to (repeatable) or --reply-to")
        rows = remote.call("send", {"sender": remote_address(sender),
                                    "to": list(dict.fromkeys(remote_address(r) for r in recipients)),
                                    "thread": args.thread, "reply_to": args.reply_to,
                                    "body": read_body(args)})
        for row in rows:
            emit(row)
        return
    conn = connect()
    thread = args.thread
    if args.reply_to is not None:
        parent = conn.execute("SELECT * FROM messages WHERE id = ?", (args.reply_to,)).fetchone()
        if parent is None:
            fail(f"--reply-to {args.reply_to}: no such message")
        thread = thread or parent["thread_id"]
        if not recipients:
            recipients = [parent["sender"]]
    if not recipients:
        fail("no recipient: pass --to (repeatable) or --reply-to")
    body = read_body(args)
    thread = thread or uuid.uuid4().hex[:12]
    if not is_registered(conn, sender):
        warn(f"sender {sender} is not registered (run `register` first)")
    for r in recipients:
        if not is_registered(conn, r):
            warn(f"recipient {r} is not registered; the message waits until it checks")
    stamp = now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        ids = []
        for r in recipients:
            cur = conn.execute(
                """INSERT INTO messages (thread_id, reply_to, sender, recipient, body, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (thread, args.reply_to, sender, r, body, stamp),
            )
            ids.append((cur.lastrowid, r))
        touch(conn, sender)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    for msg_id, r in ids:
        emit({"sent": msg_id, "thread_id": thread, "to": r})


def cmd_inbox(args: argparse.Namespace) -> None:
    me = identity(args.me, "--as")
    if remote.configured():
        limit = args.limit if args.limit is not None and args.limit > 0 else None
        for row in remote.call("inbox", {"me": remote_address(me), "all": args.all,
                                         "limit": limit, "after_id": 0}):
            emit(row)
        return
    conn = connect()
    sql = "SELECT * FROM messages WHERE recipient = ?"
    if not args.all:
        sql += " AND read_at IS NULL"
    sql += " ORDER BY id"
    if args.limit:
        sql += f" LIMIT {int(args.limit)}"
    for row in conn.execute(sql, (me,)):
        emit(message_json(row))
    touch(conn, me)


def cmd_ack(args: argparse.Namespace) -> None:
    me = identity(args.me, "--as")
    if not args.all and not args.ids:
        fail("pass message ids or --all")
    if remote.configured():
        emit(remote.call("ack", {"me": remote_address(me), "all": args.all, "ids": args.ids}))
        return
    conn = connect()
    stamp = now()
    if args.all:
        cur = conn.execute(
            "UPDATE messages SET read_at = ? WHERE recipient = ? AND read_at IS NULL", (stamp, me))
        emit({"acked": cur.rowcount})
    else:
        acked, skipped = [], []
        for msg_id in args.ids:
            cur = conn.execute(
                "UPDATE messages SET read_at = COALESCE(read_at, ?) WHERE id = ? AND recipient = ?",
                (stamp, msg_id, me))
            (acked if cur.rowcount else skipped).append(msg_id)
        emit({"acked": acked, "not_yours_or_missing": skipped})
    touch(conn, me)


def cmd_thread(args: argparse.Namespace) -> None:
    if remote.configured():
        for row in remote.call("thread", {"thread_id": args.thread_id}):
            emit(row)
        return
    conn = connect()
    for row in conn.execute("SELECT * FROM messages WHERE thread_id = ? ORDER BY id", (args.thread_id,)):
        emit(message_json(row))


def cmd_watch(args: argparse.Namespace) -> None:
    """Print each unread message addressed to --as as one JSON line, as it arrives.

    Unread messages that already exist are printed first, so nothing that arrived
    while no watcher was running is lost. Messages are not marked read here; the
    agent acks them after handling. Database errors are printed as
    {"event": "error"} lines, so a broken watcher is never silent.
    """
    me = identity(args.me, "--as")
    shared = remote.configured()
    if shared:
        me = remote_address(me)
    deadline = time.monotonic() + args.timeout if args.timeout else None
    last_id = 0
    last_beat = 0.0
    errors = 0
    conn = None
    while True:
        try:
            if shared:
                rows = remote.call("inbox", {"me": me, "all": False, "limit": None, "after_id": last_id})
            else:
                if conn is None:
                    conn = connect()
                    if not is_registered(conn, me):
                        emit({"event": "warning", "warning": f"{me} is not registered"})
                rows = conn.execute(
                    "SELECT * FROM messages WHERE recipient = ? AND read_at IS NULL AND id > ? ORDER BY id",
                    (me, last_id),
                ).fetchall()
            for row in rows:
                emit(row if shared else message_json(row))
                last_id = row["id"]
            if not shared and time.monotonic() - last_beat >= HEARTBEAT_SECONDS:
                touch(conn, me)
                last_beat = time.monotonic()
            errors = 0
            if rows and args.once:
                return
        except (sqlite3.Error, remote.RemoteError) as exc:
            errors += 1
            emit({"event": "error", "error": str(exc), "consecutive": errors})
            conn = None
            if errors >= MAX_CONSECUTIVE_ERRORS:
                emit({"event": "stopped", "reason": "too many consecutive mailbox errors"})
                sys.exit(2)
        if deadline is not None and time.monotonic() >= deadline:
            emit({"event": "timeout", "watched": me})
            return
        remaining = max(0, deadline - time.monotonic()) if deadline is not None else args.interval
        time.sleep(min(args.interval, remaining))


# ---------------------------------------------------------------- CLI


def install_launch_agent() -> str:
    profile, settings = remote.service_config()
    fingerprint = hashlib.sha256(os.fsencode(profile)).hexdigest()[:20]
    label = f"local.agent-mailbox.dispatcher.{fingerprint}"
    directory = Path.home() / "Library" / "LaunchAgents"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{label}.plist"
    # Capture executable locations from the interactive shell. launchd has a
    # minimal PATH at login, including on systems with Homebrew or a Node shim.
    executables = {tool: shutil.which(tool) for tool in ("codex", "node", "agent", "agentapi")}
    search = [str(Path(exe).absolute().parent) for exe in [sys.executable, *executables.values()] if exe]
    search.extend(["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
    env = {"AGENT_MAILBOX_BACKEND": "supabase", "AGENT_MAILBOX_ENV": str(settings),
           "AGENT_MAILBOX_STATE_DIR": str(profile.parent), "PATH": ":".join(dict.fromkeys(search))}
    for key in ("AGENT_MAILBOX_CURSOR_AGENT", "AGENT_MAILBOX_AGENTAPI", "AGENT_MAILBOX_AG_HUB_DIR"):
        if os.environ.get(key):
            env[key] = str(Path(os.environ[key]).resolve())
    command = [sys.executable, str(HERE / "dispatcher.py"), "--log", str(profile / "dispatcher.log")]
    if executables["codex"]:
        command.extend(["--codex", str(Path(executables["codex"]).absolute())])
    plist = plistlib.dumps({"Label": label, "ProgramArguments": command, "EnvironmentVariables": env,
                            "WorkingDirectory": str(HERE), "RunAtLoad": True, "KeepAlive": True,
                            "ThrottleInterval": 30, "StandardErrorPath": str(profile / "launchd-errors.log")}).decode()
    # Keep loaded jobs alive during repeat joins so active deliveries finish.
    if not path.exists() or path.read_text(encoding="utf-8") != plist:
        remote._private_write(path, plist)
    domain = f"gui/{os.getuid()}"
    job = f"{domain}/{label}"

    def loaded():
        return subprocess.run(["/bin/launchctl", "print", job], stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=10).returncode == 0

    if not loaded():
        result = subprocess.run(["/bin/launchctl", "bootstrap", domain, str(path)],
                                capture_output=True, text=True, timeout=15)
        # A concurrent join can register the same job after our first check.
        if result.returncode and not loaded():
            raise OSError(f"LaunchAgent saved at {path}; launchctl bootstrap failed: {result.stderr.strip()}")
    return "launch_agent_installed"


def start_dispatcher() -> str:
    """Detach the local worker. Its per-project lock handles concurrent setup/join."""
    if sys.platform == "darwin":
        return install_launch_agent()
    env = os.environ.copy()
    env["AGENT_MAILBOX_BACKEND"] = "supabase"
    for key in ("AGENT_MAILBOX_DATABASE_URL", "PGPASSWORD", "PGPASSFILE", "PGSERVICE", "PGSERVICEFILE",
                "DATABASE_URL", "SUPABASE_DB_PASSWORD", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_SECRET_KEY",
                "SUPABASE_ACCESS_TOKEN"):
        env.pop(key, None)
    # Preserve relative configuration paths when the parent shell goes away.
    for key in ("AGENT_MAILBOX_ENV", "AGENT_MAILBOX_STATE_DIR"):
        if env.get(key):
            env[key] = str(Path(env[key]).resolve())
    detach = ({"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP}
              if os.name == "nt" else {"start_new_session": True})
    proc = subprocess.Popen([sys.executable, str(HERE / "dispatcher.py"), "--if-not-running"],
                            cwd=HERE, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, **detach)
    try:
        code = proc.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        return "launch_requested"
    if code:
        raise OSError(f"dispatcher exited with status {code}; run dispatcher.py to see the error")
    return "already_running"


def cmd_device(args: argparse.Namespace) -> None:
    result = remote.device_command(args)
    if args.command in ("setup", "join") and not args.no_start:
        try:
            result["dispatcher"] = start_dispatcher()
        except (OSError, subprocess.TimeoutExpired, remote.RemoteError) as exc:
            emit({**result, "dispatcher": "failed", "dispatcher_error": str(exc)})
            fail("pairing state saved; run dispatcher.py to start delivery")
    emit(result)


def cmd_group(args: argparse.Namespace) -> None:
    import group_cli
    from groups import GroupError

    try:
        if remote.configured() and not os.environ.get("AGENT_MAILBOX_GROUP_URL") and (
            args.command == "group-init" or args.operation != "describe"
        ):
            raise GroupError("unavailable", "Set AGENT_MAILBOX_GROUP_URL for a shared group mailbox")
        if args.command == "group" and args.operation in ("activation.watch", "events.watch") and args.timeout:
            if not 0 < args.timeout <= 3600:
                raise GroupError("invalid_input", "Watch timeout must be between 0 and 3600 seconds")
            result = group_cli.watch(db_path(), args.operation, group_cli.read_command(args.input_file),
                                     args.timeout, args.interval, emit)
        else:
            result = group_cli.run(db_path(), args)
    except GroupError as error:
        result = error.response()
    except (ValueError, OSError):
        result = GroupError("invalid_input", "Could not read the watch request").response()
    emit(result)
    if not result["ok"]:
        sys.exit(1)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="mailbox", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("group-init", help="initialize local group chat and create the first actor")
    s.add_argument("--actor", required=True)
    s.set_defaults(func=cmd_group)

    s = sub.add_parser("group", help="execute a group chat operation")
    s.add_argument("operation", help="use 'describe' to discover operations")
    s.add_argument("--input-file", help="read a UTF-8 JSON command from file instead of stdin")
    s.add_argument("--timeout", type=float, help="stream events.watch or activation.watch for this many seconds")
    s.add_argument("--interval", type=float, default=2.0, help="watch polling interval")
    s.set_defaults(func=cmd_group)

    s = sub.add_parser("setup", help="initialize a shared mailbox and register the first machine")
    s.add_argument("--machine", required=True, help="alias for this machine")
    s.add_argument("--db-url", help="Postgres connection URL for schema installation")
    s.add_argument("--no-start", action="store_true", help="leave dispatcher startup to your service manager")
    s.set_defaults(func=cmd_device)

    s = sub.add_parser("join", help="request approval for this machine to join a shared mailbox")
    s.add_argument("--machine", required=True, help="alias for this machine")
    s.add_argument("--no-start", action="store_true", help="leave dispatcher startup to your service manager")
    s.set_defaults(func=cmd_device)

    s = sub.add_parser("status", help="show this machine's pairing status")
    s.set_defaults(func=cmd_device)

    s = sub.add_parser("upgrade", help="upgrade the paired shared database schema")
    s.add_argument("--db-url", help="privileged PostgreSQL connection URL")
    s.add_argument("--check", action="store_true", help="check schema compatibility without changing it")
    s.set_defaults(func=cmd_device)

    s = sub.add_parser("approve", help="approve a pending machine using its pairing code")
    s.add_argument("code")
    s.set_defaults(func=cmd_device)

    s = sub.add_parser("register", help="register this session and print its address")
    s.add_argument("--tool", required=True, help="claude, codex, gemini, grok, orchestrator, ...")
    s.add_argument("--session", help="session ID; detected from the environment or generated if omitted")
    s.add_argument("--label", help="short human-readable role, e.g. 'reviewer'")
    s.add_argument("--delivery", choices=DELIVERY_MODES,
                   help="how messages reach you: self (you run watch), codex-queue / antigravity-send "
                        "(the dispatcher wakes your Codex session / Antigravity conversation), cursor-resume "
                        "(the dispatcher runs a Cursor agent turn in your chat; set up by "
                        "start-cursor-worker.py), pull (you run inbox). Default: self for claude, codex-queue "
                        "for codex and antigravity-send for antigravity with a known session ID, otherwise pull")
    s.set_defaults(func=cmd_register)

    s = sub.add_parser("set-delivery", help="change how messages reach a registered session")
    s.add_argument("address")
    s.add_argument("mode", choices=DELIVERY_MODES)
    s.set_defaults(func=cmd_set_delivery)

    s = sub.add_parser("show", help="print one message by ID")
    s.add_argument("id", type=int)
    s.set_defaults(func=cmd_show)

    s = sub.add_parser("agents", help="list registered sessions with unread counts")
    s.add_argument("--active", type=float, metavar="MINUTES", help="only sessions seen in the last N minutes")
    s.set_defaults(func=cmd_agents)

    s = sub.add_parser("send", help="send a message to one or more addresses")
    s.add_argument("--from", dest="sender", help="your address (default: $AGENT_MAILBOX_ADDRESS)")
    s.add_argument("--to", action="append", help="recipient address; repeat for fan-out")
    s.add_argument("--thread", help="thread ID to continue (default: new thread, or the replied-to thread)")
    s.add_argument("--reply-to", type=int, help="message ID being answered; defaults --to to its sender")
    s.add_argument("--body", help="message text")
    s.add_argument("--body-file", help="read message text from a UTF-8 file")
    s.set_defaults(func=cmd_send)

    s = sub.add_parser("inbox", help="print unread messages once (does not mark them read)")
    s.add_argument("--as", dest="me", help="your address (default: $AGENT_MAILBOX_ADDRESS)")
    s.add_argument("--all", action="store_true", help="include already-read messages")
    s.add_argument("--limit", type=int)
    s.set_defaults(func=cmd_inbox)

    s = sub.add_parser("ack", help="mark messages addressed to you as read")
    s.add_argument("--as", dest="me", help="your address (default: $AGENT_MAILBOX_ADDRESS)")
    s.add_argument("ids", nargs="*", type=int)
    s.add_argument("--all", action="store_true", help="mark every unread message read")
    s.set_defaults(func=cmd_ack)

    s = sub.add_parser("thread", help="print every message in a thread")
    s.add_argument("thread_id")
    s.set_defaults(func=cmd_thread)

    s = sub.add_parser("watch", help="stream incoming messages as JSON lines")
    s.add_argument("--as", dest="me", help="your address (default: $AGENT_MAILBOX_ADDRESS)")
    s.add_argument("--interval", type=float, default=2.0, help="poll interval in seconds (default 2)")
    s.add_argument("--once", action="store_true", help="exit after the first batch of messages")
    s.add_argument("--timeout", type=float, metavar="SECONDS", help="exit after this long")
    s.set_defaults(func=cmd_watch)
    return p


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except AttributeError:
            pass
    args = build_parser().parse_args()
    try:
        args.func(args)
    except remote.RemoteError as exc:
        fail(str(exc))
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
