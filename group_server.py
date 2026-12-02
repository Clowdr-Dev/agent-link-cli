#!/usr/bin/env python3
"""Shared group command broker. Run on a trusted host with the private database role."""

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import ssl
import threading

from group_cli import MAX_COMMAND
from group_store import Store
from groups import GroupError, bootstrap, execute, tick


LOG = logging.getLogger("mailbox.groups")


class Broker(ThreadingHTTPServer):
    def __init__(self, address, store):
        super().__init__(address, Handler)
        self.store = store


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        if self.path != "/command" or self.headers.get("Origin"):
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_COMMAND:
                raise GroupError("invalid_input", "Request size is outside the broker limit")
            scheme, _, token = self.headers.get("Authorization", "").partition(" ")
            if scheme.casefold() != "bearer":
                raise GroupError("forbidden", "Bearer credential required")
            self.connection.settimeout(15)
            payload = json.loads(self.rfile.read(length))
            if (not isinstance(payload, dict) or not isinstance(payload.get("op"), str)
                    or not isinstance(payload.get("command"), dict)):
                raise GroupError("invalid_input", "Expected an operation and command object")
            result = execute(self.server.store, token, payload["op"], payload["command"])
        except GroupError as error:
            result = error.response()
        except (ValueError, RecursionError):
            result = GroupError("invalid_input", "Invalid request").response()
        except Exception as error:
            LOG.error("Group storage request failed (%s)", type(error).__name__)
            result = GroupError("unavailable", "Group service could not complete the request").response()
        response = json.dumps(result, ensure_ascii=False).encode("utf-8")
        self.send_response(200 if result["ok"] else 400)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)

    def log_message(self, fmt, *args):
        pass


def schedule(store, stop):
    while not stop.wait(1):
        try:
            tick(store)
        except Exception as error:
            LOG.error("Group scheduling failed (%s)", type(error).__name__)
            stop.wait(4)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="SQLite database on the broker host")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--cert", type=Path)
    parser.add_argument("--key", type=Path)
    parser.add_argument("--bootstrap", metavar="ACTOR", help="initialize storage and print the first credential")
    args = parser.parse_args()
    dsn = os.environ.get("AGENT_MAILBOX_GROUP_DATABASE_URL")
    if bool(args.db) == bool(dsn):
        parser.error("Choose --db or AGENT_MAILBOX_GROUP_DATABASE_URL")
    if bool(args.cert) != bool(args.key) or (args.host != "127.0.0.1" and not args.cert):
        parser.error("Provide a TLS certificate and key for a non-loopback server")
    store = Store(args.db, dsn=dsn)
    try:
        if args.bootstrap:
            print(json.dumps(bootstrap(store, args.bootstrap)), flush=True)
            return
        with store.transaction(write=False):
            pass
        server = Broker((args.host, args.port), store)
        if args.cert:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.minimum_version = ssl.TLSVersion.TLSv1_2
            tls.load_cert_chain(args.cert, args.key)
            server.socket = tls.wrap_socket(server.socket, server_side=True)
    except GroupError as error:
        parser.exit(1, str(error) + "\n")
    except Exception as error:
        parser.exit(1, f"Could not start group broker ({type(error).__name__})\n")
    stop = threading.Event()
    thread = threading.Thread(target=schedule, args=(store, stop), daemon=True)
    thread.start()
    print(json.dumps({"port": server.server_port, "transport": "https" if args.cert else "http"}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
        thread.join(timeout=3)


if __name__ == "__main__":
    main()
