"""Supabase mailbox transport, per-project device credentials and enrollment."""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


DIRECTORY = Path(__file__).resolve().parent
URL_KEY = "SUPABASE_URL"
PUBLIC_KEY = "SUPABASE_PUBLISHABLE_KEY"
MACHINE = re.compile(r"[a-z][a-z0-9_-]{0,31}")


class RemoteError(RuntimeError):
    """A configuration, local device or remote mailbox error suitable for the CLI."""


def _settings() -> tuple[str, str]:
    path = Path(os.environ.get("AGENT_MAILBOX_ENV") or DIRECTORY / ".env")
    values = {}
    try:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            key, _, value = line.strip().removeprefix("export ").partition("=")
            if key.strip() in (URL_KEY, PUBLIC_KEY):
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                values[key.strip()] = value
    except FileNotFoundError:
        if os.environ.get("AGENT_MAILBOX_ENV"):
            raise RemoteError(f"Shared mailbox settings file is missing: {path}") from None
    except (OSError, UnicodeError) as exc:
        raise RemoteError(f"Cannot read {path}: {exc}") from None
    url, key = (os.environ.get(k, values.get(k, "")).strip() for k in (URL_KEY, PUBLIC_KEY))
    if (not url and not key and not path.exists()
            and URL_KEY not in os.environ and PUBLIC_KEY not in os.environ):
        return "", ""
    if not url or not key:
        raise RemoteError(f"Shared mailbox settings require both {URL_KEY} and {PUBLIC_KEY}")
    try:
        parsed = urlsplit(url)
        # HTTP on loopback supports the local Supabase development stack.
        secure = parsed.scheme == "https" or (
            parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")
        )
        if not secure or not parsed.hostname or parsed.username is not None or parsed.password is not None:
            raise ValueError
        if parsed.path.strip("/") or parsed.query or parsed.fragment or parsed.port == 0:
            raise ValueError
    except ValueError:
        raise RemoteError(f"{URL_KEY} must be a project HTTPS origin (HTTP is supported on loopback)") from None
    if not re.fullmatch(r"sb_publishable_[A-Za-z0-9_-]+", key):
        raise RemoteError(f"{PUBLIC_KEY} must contain a Supabase sb_publishable_ key")
    return url.rstrip("/").lower(), key


def configured() -> bool:
    backend = os.environ.get("AGENT_MAILBOX_BACKEND", "").lower()
    if backend == "sqlite":
        return False
    if backend == "supabase":
        _project()
        return True
    if backend:
        raise RemoteError("AGENT_MAILBOX_BACKEND must be sqlite or supabase")
    return bool(_settings()[0])


def _project() -> tuple[str, str]:
    url, key = _settings()
    if not url:
        raise RemoteError(f"Set {URL_KEY} and {PUBLIC_KEY} in the shared .env")
    return url, key


def _profile(url: str) -> Path:
    override = os.environ.get("AGENT_MAILBOX_STATE_DIR")
    if override:
        root = Path(override)
    else:
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "state") / "agent-mailbox"
    directory = root / hashlib.sha256(url.encode()).hexdigest()[:32]
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError as exc:
        raise RemoteError(f"Cannot open device profile: {exc}") from None
    return directory


def lock_path() -> Path:
    return _profile(_project()[0]) / "dispatcher.lock"


def service_config() -> tuple[Path, Path]:
    """Return the device profile and a stable project settings path for launchd."""
    url, key = _project()
    profile = _profile(url).resolve()
    # A checkout's .env may later point at a different project. Each login job
    # needs its own public settings even when they came from the shell.
    settings = profile / "dispatcher.env"
    public = f"{URL_KEY}={url}\n{PUBLIC_KEY}={key}\n"
    if not settings.exists() or settings.read_text(encoding="utf-8") != public:
        _private_write(settings, public)
    return profile, settings


def _private_write(path: Path, value: str, *, create_only: bool = False) -> None:
    # Publish a fully-written file atomically. Concurrent first-time processes
    # must converge on one credential, even if a process crashes during creation.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
        pending = Path(temp.name)
        try:
            temp.write(value)
            temp.flush()
            os.fsync(temp.fileno())
        except BaseException:
            temp.close()
            pending.unlink(missing_ok=True)
            raise
    try:
        if create_only:
            try:
                if os.name == "nt":
                    # Windows rename fails if the destination already exists.
                    os.rename(pending, path)
                else:
                    os.link(pending, path)
            except FileExistsError:
                pass
        else:
            os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def _credential(directory: Path) -> str:
    path = directory / "device.secret"
    try:
        try:
            secret = path.read_text(encoding="ascii")
        except FileNotFoundError:
            _private_write(path, secrets.token_hex(32), create_only=True)
            secret = path.read_text(encoding="ascii")
    except (OSError, UnicodeError) as exc:
        raise RemoteError(f"Cannot read device credential at {path}: {exc}") from None
    if not re.fullmatch(r"[0-9a-f]{64}", secret):
        raise RemoteError(f"Invalid local credential file: {path}")
    return secret


def _machine(value: str) -> str:
    if not isinstance(value, str) or not MACHINE.fullmatch(value):
        raise RemoteError("Machine alias must start with a lowercase letter and contain "
                          "1-32 lowercase letters, digits, hyphens or underscores")
    return value


def local_machine() -> str:
    path = _profile(_project()[0]) / "machine"
    try:
        return _machine(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise RemoteError("No local machine alias yet; use setup or join") from None
    except (OSError, UnicodeError) as exc:
        raise RemoteError(f"Cannot read local machine alias: {exc}") from None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward a device credential to a redirect target.
        return None


def _rpc(endpoint: str, op: str, payload: dict):
    url, key = _project()
    secret = _credential(_profile(url))
    request = Request(f"{url}/rest/v1/rpc/{endpoint}",
                      data=json.dumps({"op": op, "p": payload}).encode("utf-8"),
                      headers={"Content-Type": "application/json", "apikey": key,
                               "x-mailbox-device": secret}, method="POST")
    try:
        with build_opener(_NoRedirect()).open(request, timeout=20) as response:
            return json.load(response)
    except HTTPError as exc:
        try:
            with exc:
                info = json.loads(exc.read(8192))
            message = info.get("message") if isinstance(info, dict) else None
        except (OSError, ValueError):
            message = None
        detail = (str(message or exc.reason)).replace(secret, "[redacted]").replace(key, "[redacted]")
        raise RemoteError(f"Mailbox HTTP {exc.code}: {detail}") from None
    except (OSError, URLError, ValueError) as exc:
        raise RemoteError(f"Mailbox request failed: {exc}") from None


def call(operation: str, payload: dict):
    return _rpc("mailbox_action", operation, payload)


def _setup(name: str, database_url: str | None, secret: str, upgrade=False) -> None:
    try:
        import psycopg
    except ImportError:
        raise RemoteError('One-time setup requires psycopg: python -m pip install "psycopg[binary]"') from None
    dsn = database_url or os.environ.get("AGENT_MAILBOX_DATABASE_URL")
    if not dsn and sys.stdin.isatty():
        dsn = getpass.getpass("Privileged PostgreSQL connection URI (input hidden): ")
    if not dsn:
        raise RemoteError("Setup requires a privileged PostgreSQL URI via AGENT_MAILBOX_DATABASE_URL or the interactive prompt")
    fingerprint = hashlib.sha256(secret.encode("ascii")).hexdigest()
    try:
        # All schema changes and first-device activation commit together.
        settings = psycopg.conninfo.conninfo_to_dict(dsn)
        hosts = ",".join((settings.get("host", os.environ.get("PGHOST", "")),
                          settings.get("hostaddr", os.environ.get("PGHOSTADDR", ""))))
        local = (not (settings.get("service") or os.environ.get("PGSERVICE")) and
                 all(host in ("", "localhost", "127.0.0.1", "::1") or host.startswith("/")
                     for host in hosts.split(",")))
        options = {"connect_timeout": 15}
        if not local:
            mode = settings.get("sslmode") or os.environ.get("PGSSLMODE") or "require"
            if mode not in ("require", "verify-ca", "verify-full"):
                raise RemoteError("Remote database setup requires sslmode=require, verify-ca or verify-full")
            options["sslmode"] = mode
        with psycopg.connect(dsn, **options) as connection:
            if upgrade and not connection.execute(
                "select exists (select from mb_private.machines where machine=%s and credential_hash=%s)",
                (name, fingerprint),
            ).fetchone()[0]:
                raise RemoteError("The database does not contain this enrolled machine")
            for filename in ("device.sql", "messages.sql"):
                connection.execute((DIRECTORY / filename).read_text(encoding="utf-8"))
            if not upgrade:
                connection.execute("select mb_private.bootstrap(%s, %s)", (name, fingerprint))
            connection.execute("notify pgrst, 'reload schema'")
    except psycopg.Error as exc:
        # Connection errors may include components of the administrator URI.
        detail = getattr(exc.diag, "message_primary", None) or "check the database URI and network access"
        raise RemoteError(f"Database setup failed: {detail}") from None
    except OSError as exc:
        raise RemoteError(f"Cannot read mailbox schema: {exc}") from None


def device_command(args) -> dict:
    directory = _profile(_project()[0])
    if args.command == "setup":
        name = _machine(args.machine)
        _setup(name, getattr(args, "db_url", None), _credential(directory))
        # PostgREST rebuilds its RPC schema cache asynchronously after commit.
        for attempt in range(8):
            try:
                result = _rpc("mailbox_device", "status", {})
                break
            except RemoteError as exc:
                if "HTTP 404" in str(exc) and attempt < 7:
                    time.sleep(0.5)
                    continue
                raise RemoteError(f"Database setup committed, but the Data API check failed: {exc}") from None
        if result.get("status") != "active" or result.get("machine") != name:
            raise RemoteError("Database setup committed, but this project URL did not confirm the first machine; check the database and project URLs")
    elif args.command == "upgrade":
        result = _rpc("mailbox_device", "status", {})
        if result.get("status") != "active":
            raise RemoteError("An enrolled machine is required to upgrade the shared mailbox")
        name = _machine(result["machine"])
        if not args.check:
            _setup(name, getattr(args, "db_url", None), _credential(directory), upgrade=True)
        try:
            call("dispatch-busy", {})
            result["group_dispatch_compatible"] = True
        except RemoteError as error:
            if "unknown mailbox operation" not in str(error):
                raise
            result["group_dispatch_compatible"] = False
        result["checked_only"] = args.check
    elif args.command == "join":
        result = _rpc("mailbox_device", "join", {"machine": _machine(args.machine)})
    elif args.command == "approve":
        code = args.code.strip().upper()
        if not re.fullmatch(r"[A-F0-9]{12}", code):
            raise RemoteError("Pairing codes contain 12 hexadecimal characters")
        return _rpc("mailbox_device", "approve", {"code": code})
    elif args.command == "status":
        result = _rpc("mailbox_device", "status", {})
    else:
        raise RemoteError("Unknown device command")
    if result.get("machine"):
        name = _machine(result["machine"])
        try:
            if not (directory / "machine").exists() or local_machine() != name:
                _private_write(directory / "machine", name)
        except OSError as exc:
            raise RemoteError(f"Cannot save local machine alias: {exc}") from None
    return result
