#!/usr/bin/env python3
"""Read-only web viewer for the agent mailbox.

Shows the registered sessions and the messages between them, grouped into
threads, and refreshes every few seconds. It opens SQLite read-only or uses the
paired machine's read-only viewer operation. It listens on 127.0.0.1 only.

    python viewer.py [--port 8765] [--no-browser]

Database location: $AGENT_MAILBOX_DB, or mailbox.db next to this script.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import secrets
import sqlite3
import threading
import time
import webbrowser
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
_remote_spec = importlib.util.spec_from_file_location("agent_mailbox_remote", HERE / "remote.py")
remote = importlib.util.module_from_spec(_remote_spec)
_remote_spec.loader.exec_module(remote)
PAGE = HERE / "viewer.html"
MESSAGE_LIMIT = 2000


def db_path() -> Path:
    return Path(os.environ.get("AGENT_MAILBOX_DB") or HERE / "mailbox.db")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(f"{db_path().resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def state() -> dict:
    if remote.configured():
        return remote.call("viewer", {})
    if not db_path().exists():
        return {"agents": [], "messages": [], "total": 0, "error": f"no database at {db_path()}"}
    conn = connect()
    try:
        agents = [dict(row) for row in conn.execute("SELECT * FROM agents ORDER BY last_seen DESC")]
        wanted = ["id", "thread_id", "reply_to", "sender", "recipient", "body", "created_at", "read_at",
                  "delivered_at", "delivery_attempts", "delivery_error"]
        present = columns(conn, "messages")
        select = ", ".join(c if c in present else f"NULL AS {c}" for c in wanted)
        rows = conn.execute(f"SELECT {select} FROM messages ORDER BY id DESC LIMIT ?", (MESSAGE_LIMIT,))
        messages = [dict(row) for row in rows][::-1]
        total = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        counts = {}
        for row in conn.execute(
            "SELECT address, "
            " (SELECT COUNT(*) FROM messages WHERE sender = address) AS sent,"
            " (SELECT COUNT(*) FROM messages WHERE recipient = address) AS received,"
            " (SELECT COUNT(*) FROM messages WHERE recipient = address AND read_at IS NULL) AS unread "
            "FROM agents"
        ):
            counts[row["address"]] = {"sent": row["sent"], "received": row["received"], "unread": row["unread"]}
        for agent in agents:
            agent.update(counts.get(agent["address"], {}))
        return {"agents": agents, "messages": messages, "total": total, "db": str(db_path())}
    finally:
        conn.close()


class Handler(BaseHTTPRequestHandler):
    allowed_hosts: set[str] = set()
    group_sessions = {}
    group_session_lock = threading.Lock()

    def group_ready(self):
        return any(os.environ.get(key) for key in ("AGENT_MAILBOX_GROUP_VIEWER_TOKEN",
                                                  "AGENT_MAILBOX_GROUP_VIEWER_TOKEN_FILE"))

    def do_GET(self) -> None:  # noqa: N802 (http.server naming)
        # Only answer requests addressed to this machine by name, so a web page
        # on another site can't read the mailbox through DNS rebinding.
        if self.headers.get("Host", "") not in self.allowed_hosts:
            self.send_error(403, "unexpected Host header")
            return
        path = urlsplit(self.path).path
        if path in ("/", "/index.html"):
            self.reply(200, "text/html; charset=utf-8", PAGE.read_bytes())
        elif path == "/groups":
            self.reply(200, "text/html; charset=utf-8", (HERE / "viewer-groups.html").read_bytes())
        elif path == "/viewer-groups.js":
            self.reply(200, "text/javascript; charset=utf-8", (HERE / "viewer-groups.js").read_bytes())
        elif path == "/api/groups/session":
            if not self.group_ready():
                self.group_reply({"ok": False, "code": "unavailable",
                                  "message": "Start the viewer with a scoped group viewer credential."}, 503)
                return
            sid, csrf = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
            now = time.monotonic()
            with self.group_session_lock:
                for expired in [key for key, entry in self.group_sessions.items() if entry[1] < now]:
                    del self.group_sessions[expired]
                if len(self.group_sessions) >= 128:
                    del self.group_sessions[next(iter(self.group_sessions))]
                self.group_sessions[sid] = (csrf, now + 28800)
            self.group_reply({"ok": True, "csrf": csrf}, cookie=f"mailbox_group_session={sid}; "
                             "HttpOnly; SameSite=Strict; Path=/api/groups")
        elif path == "/api/state":
            try:
                body, code = json.dumps(state(), ensure_ascii=False), 200
            except remote.RemoteError as exc:
                body, code = json.dumps({"error": str(exc)}), 502
            except sqlite3.Error as exc:
                body, code = json.dumps({"error": f"database error: {exc}"}), 500
            self.reply(code, "application/json; charset=utf-8", body.encode("utf-8"))
        else:
            self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802
        host = self.headers.get("Host", "")
        if (host not in self.allowed_hosts or self.headers.get("Origin") != f"http://{host}"
                or self.path != "/api/groups" or not self.group_ready()):
            self.send_error(403)
            return
        session = SimpleCookie()
        try:
            session.load(self.headers.get("Cookie", ""))
        except CookieError:
            self.send_error(403)
            return
        sid = session.get("mailbox_group_session")
        with self.group_session_lock:
            entry = self.group_sessions.get(sid.value) if sid else None
        if (not entry or entry[1] < time.monotonic() or
                not secrets.compare_digest(entry[0], self.headers.get("X-Mailbox-CSRF", ""))):
            self.send_error(403)
            return
        from group_cli import MAX_COMMAND, submit, token_for
        from groups import GroupError

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_COMMAND:
                raise ValueError("Invalid group request length")
            self.connection.settimeout(15)
            request = json.loads(self.rfile.read(length))
            if not isinstance(request, dict) or not isinstance(request.get("op"), str):
                raise ValueError("Invalid group request")
            result = submit(db_path(), token_for("AGENT_MAILBOX_GROUP_VIEWER_TOKEN"),
                            request["op"], request.get("command", {}))
        except GroupError as error:
            result = error.response()
        except (ValueError, RecursionError, TypeError):
            result = GroupError("invalid_input", "Invalid group command").response()
        except (OSError, sqlite3.Error):
            result = GroupError("unavailable", "Could not read group storage or credentials").response()
        self.group_reply(result, 200 if result["ok"] else 400)

    def group_reply(self, value, code=200, cookie=None):
        self.reply(code, "application/json; charset=utf-8",
                   json.dumps(value, ensure_ascii=False).encode("utf-8"), cookie=cookie)

    def reply(self, code: int, kind: str, data: bytes, cookie=None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self' 'unsafe-inline'; "
                         "style-src 'unsafe-inline'; connect-src 'self'")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args) -> None:  # keep the console quiet
        pass


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only web viewer for the agent mailbox.")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true", help="don't open a browser window")
    args = parser.parse_args()

    Handler.allowed_hosts = {f"127.0.0.1:{args.port}", f"localhost:{args.port}"}
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://127.0.0.1:{args.port}/"
    print(f"Agent mailbox viewer on {url}. Ctrl+C stops it.", flush=True)
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
