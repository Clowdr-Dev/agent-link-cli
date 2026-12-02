"""CLI and trusted local entry points for group chat."""

import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import group_rooms  # registers commands
import group_work  # registers commands
import group_delivery  # registers transport operations
from group_store import Store
from groups import GroupError, bootstrap, describe, execute


MAX_COMMAND = 256 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def token_for(prefix="AGENT_MAILBOX_GROUP_TOKEN"):
    path = os.environ.get(prefix + "_FILE")
    if path:
        return Path(path).read_text(encoding="utf-8").strip()
    return os.environ.get(prefix, "")


def submit(db_path, token, operation, command, url=None):
    if operation == "describe":
        return describe()
    url = url if url is not None else os.environ.get("AGENT_MAILBOX_GROUP_URL")
    if not url:
        try:
            return execute(Store(db_path), token, operation, command)
        except sqlite3.OperationalError as error:
            message = str(error)
            if "no such table: mb_group_lock" in message:
                raise GroupError("unavailable", "Initialize group chat with group-init") from None
            raise
    address = urlsplit(url)
    if (address.scheme not in {"https", "http"} or not address.hostname or address.username or
            address.password or address.query or address.fragment or
            (address.scheme == "http" and address.hostname not in {"127.0.0.1", "::1", "localhost"})):
        raise GroupError("invalid_input", "Use an HTTPS group broker URL or a loopback HTTP URL")
    query = Request(url.rstrip("/") + "/command",
                    data=json.dumps({"op": operation, "command": command}, allow_nan=False).encode(),
                    headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
                    method="POST")
    try:
        with build_opener(NoRedirect()).open(query, timeout=25) as response:
            return json.load(response)
    except HTTPError as exc:
        with exc:
            try:
                result = json.loads(exc.read(65536))
                if isinstance(result, dict) and result.get("ok") is False:
                    return result
            except (ValueError, OSError):
                pass
        raise GroupError("unavailable", f"Group broker returned HTTP {exc.code}") from None
    except (OSError, URLError, ValueError):
        raise GroupError("unavailable", "Group broker request failed") from None


def read_command(path):
    if path:
        with Path(path).open("rb") as source:
            raw = source.read(MAX_COMMAND + 1)
    else:
        raw = sys.stdin.buffer.read(MAX_COMMAND + 1) if not sys.stdin.isatty() else b""
    if len(raw) > MAX_COMMAND:
        raise GroupError("invalid_input", "Command exceeds 256 KiB")
    return json.loads(raw.decode("utf-8")) if raw.strip() else {}


def run(db_path, args):
    try:
        if args.command == "group-init":
            if os.environ.get("AGENT_MAILBOX_GROUP_URL"):
                raise GroupError("invalid_input", "Bootstrap group chat on the broker host")
            return bootstrap(Store(db_path), args.actor)
        if args.operation == "describe":
            return describe()
        return submit(db_path, token_for(), args.operation, read_command(args.input_file))
    except GroupError as error:
        return error.response()
    except (ValueError, TypeError, RecursionError):
        return GroupError("invalid_input", "Could not decode command input").response()
    except (sqlite3.Error, OSError):
        return GroupError("unavailable", "Could not access group storage or credential file").response()


def watch(db_path, operation, command, timeout, interval, emit):
    end = time.monotonic() + timeout
    if not isinstance(command, dict) or not isinstance(command.get("input", {}), dict):
        raise GroupError("invalid_input", "Expected a JSON command object")
    command = {**command, "input": dict(command.get("input", {}))}
    token = token_for()
    seen = set()
    while True:
        result = submit(db_path, token, operation, command)
        if not result.get("ok"):
            return result
        if operation == "activation.watch":
            batch = [wake for wake in result["activations"] if wake["id"] not in seen]
            if batch:
                emit({**result, "activations": batch})
                seen.update(wake["id"] for wake in batch)
            caught_up = True
        else:
            if result["events"]:
                emit(result)
            command["input"]["after"] = result["cursor"]
            caught_up = result["cursor"] >= result["through"]
        remaining = end - time.monotonic()
        if remaining <= 0:
            return {"ok": True, "event": "timeout", "cursor": result.get("cursor")}
        if caught_up:
            time.sleep(min(max(interval, 0.1), remaining))
