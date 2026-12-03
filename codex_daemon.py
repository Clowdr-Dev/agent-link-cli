"""JSON-RPC client for the shared Codex app-server control socket."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import time


CONNECT_TIMEOUT = 5
REQUEST_TIMEOUT = 10


class TransportError(Exception):
    """The operation has no usable response from the daemon."""


class RpcError(Exception):
    """The daemon explicitly rejected the request."""


def default_socket():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return home / "app-server-control" / "app-server-control.sock"


def is_loaded(daemon, thread_id):
    # A newly started thread can be loaded before its rollout is readable.
    cursor = None
    deadline = time.monotonic() + REQUEST_TIMEOUT
    while time.monotonic() < deadline:
        page = daemon.request("thread/loaded/list", {"limit": 100, "cursor": cursor},
                              timeout=max(0, deadline - time.monotonic()))
        if thread_id in page["data"]:
            return True
        cursor = page.get("nextCursor")
        if cursor is None:
            return False
    raise TransportError("thread/loaded/list: timed out checking thread state")


def _connect_windows(sock, path):
    # CPython Windows exposes Winsock sockets but omits sockaddr_un marshalling.
    import ctypes
    import select

    encoded = os.fsencode(path)
    if len(encoded) >= 108 or b"\x00" in encoded:
        raise OSError("invalid Winsock Unix socket path")
    address = ctypes.create_string_buffer(b"\x01\x00" + encoded, 110)
    winsock = ctypes.WinDLL("ws2_32")
    winsock.connect.argtypes = (ctypes.c_size_t, ctypes.c_void_p, ctypes.c_int)
    if winsock.connect(sock.fileno(), address, len(address)) != 0:
        error = winsock.WSAGetLastError()
        if error != 10035:  # WSAEWOULDBLOCK
            raise ctypes.WinError(error)
        _, writable, failed = select.select([], [sock], [sock], CONNECT_TIMEOUT)
        if not (writable or failed):
            raise TimeoutError("timed out connecting to the Codex daemon")
        error = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
        if error:
            raise ctypes.WinError(error)


class DaemonClient:
    def __init__(self, websocket):
        self.websocket = websocket
        self.request_id = 0

    def notify(self, method):
        self.websocket.send(json.dumps({"method": method}))

    def request(self, method, params, timeout=REQUEST_TIMEOUT):
        from websockets.exceptions import WebSocketException

        self.request_id += 1
        deadline = time.monotonic() + timeout
        try:
            self.websocket.send(json.dumps({"id": self.request_id, "method": method, "params": params}))
            while time.monotonic() < deadline:
                reply = json.loads(self.websocket.recv(timeout=max(0, deadline - time.monotonic())))
                if not isinstance(reply, dict):
                    raise TransportError(f"{method}: invalid daemon response")
                if reply.get("id") != self.request_id or "method" in reply:
                    continue
                if "error" in reply:
                    error = reply["error"]
                    raise RpcError(f"{method}: {error['message']} (code {error['code']})")
                if isinstance(reply.get("result"), dict):
                    return reply["result"]
                raise TransportError(f"{method}: missing result")
        except TimeoutError as exc:
            raise TransportError(f"{method}: timed out awaiting the daemon") from exc
        except (OSError, ValueError, WebSocketException, KeyError, TypeError) as exc:
            raise TransportError(f"{method}: {exc}") from exc
        raise TransportError(f"{method}: timed out awaiting the daemon")


@contextmanager
def connect(path):
    try:
        from websockets.exceptions import WebSocketException
        from websockets.sync.client import unix_connect
    except ImportError as exc:
        raise TransportError('install the Codex delivery dependency: python -m pip install -r requirements.txt') from exc

    with socket.socket(getattr(socket, "AF_UNIX", 1), socket.SOCK_STREAM) as sock:
        try:
            sock.settimeout(CONNECT_TIMEOUT)
            if os.name == "nt" and not hasattr(socket, "AF_UNIX"):
                _connect_windows(sock, path)
            else:
                sock.connect(os.fspath(path))
            sock.settimeout(None)
            websocket = unix_connect(sock=sock, open_timeout=CONNECT_TIMEOUT, close_timeout=1,
                                     ping_interval=None, compression=None)
        except (OSError, WebSocketException) as exc:
            raise TransportError(f"could not connect to Codex daemon at {path}: {exc}") from exc
        with websocket:
            client = DaemonClient(websocket)
            client.request("initialize", {
                "clientInfo": {"name": "agent-mailbox", "version": "1"},
                "capabilities": {"experimentalApi": True},
            })
            try:
                client.notify("initialized")
            except (OSError, WebSocketException) as exc:
                raise TransportError(f"could not initialize Codex daemon: {exc}") from exc
            yield client
