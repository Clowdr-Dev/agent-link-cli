"""Regression checks for direct Codex mailbox delivery."""
from contextlib import contextmanager
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dispatcher


class Daemon:
    def __init__(self, status, failure=None):
        self.status = status
        self.failure = failure
        self.calls = []

    @contextmanager
    def connect(self, path):
        if self.failure == "connect":
            raise dispatcher.codex_daemon.TransportError("socket unavailable")
        yield self

    def request(self, method, params, timeout=None):
        self.calls.append((method, params))
        if self.failure == method:
            raise dispatcher.codex_daemon.TransportError("response timed out")
        if method == "thread/queue/add":
            return {"queuedSubmission": {"id": "queued-id"}}
        if method == "thread/loaded/list":
            return {"data": [] if self.status == "notLoaded" else [CodexDeliveryTests.row["session_id"]],
                    "nextCursor": None}
        return {}


class CodexDeliveryTests(unittest.TestCase):
    row = {
        "id": 9, "sender": "claude:sender", "recipient": "codex:worker",
        "session_id": "00000000-0000-4000-8000-000000000001",
        "thread_id": "mailbox-thread", "reply_to": None, "created_at": "2026-12-03",
        "body": 'Hello "worker"\nGruß!',
    }

    def deliver(self, daemon):
        worker = dispatcher.Dispatcher(None, Path("unused.log"), 0)
        worker.codex_socket = Path("daemon.sock")
        with patch.object(dispatcher.codex_daemon, "connect", daemon.connect):
            return worker.via_codex(self.row)

    def test_enqueues_before_resuming_unloaded_worker(self):
        daemon = Daemon("notLoaded")
        self.assertIn("queued-id", self.deliver(daemon))
        self.assertEqual([method for method, _ in daemon.calls],
                         ["thread/queue/add", "thread/loaded/list", "thread/resume"])
        add = daemon.calls[0][1]
        self.assertEqual(add["threadId"], self.row["session_id"])
        self.assertIn(self.row["body"], add["input"][0]["text"])
        self.assertTrue(add["clientUserMessageId"])
        self.assertEqual(daemon.calls[-1][1],
                         {"threadId": self.row["session_id"], "excludeTurns": True})

    def test_leaves_loaded_worker_to_daemon_queue(self):
        daemon = Daemon("active")
        self.deliver(daemon)
        self.assertEqual([method for method, _ in daemon.calls],
                         ["thread/queue/add", "thread/loaded/list"])

    def test_connection_failure_is_retryable(self):
        with self.assertRaises(dispatcher.DeliveryFailed) as caught:
            self.deliver(Daemon("idle", "connect"))
        self.assertTrue(caught.exception.retry)
        self.assertTrue(caught.exception.pre_submission)

    def test_lost_enqueue_response_is_not_retried(self):
        with self.assertRaises(dispatcher.DeliveryFailed) as caught:
            self.deliver(Daemon("idle", "thread/queue/add"))
        self.assertFalse(caught.exception.retry)
        self.assertFalse(caught.exception.pre_submission)

    def test_accepted_message_survives_wake_error(self):
        daemon = Daemon("notLoaded", "thread/resume")
        self.assertIn("could not resume", self.deliver(daemon))
        self.assertEqual(sum(method == "thread/queue/add" for method, _ in daemon.calls), 1)


if __name__ == "__main__":
    unittest.main()
