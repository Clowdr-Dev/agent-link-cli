"""Local device, transport and one-time setup regressions. No hosted service required."""
import io
import json
import os
import sys
import tempfile
import unittest
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import remote


class PairingClientTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory)
        self.dotenv = self.root / ".env"
        self.dotenv.write_text("SUPABASE_URL=https://test.supabase.co\n"
                               "SUPABASE_PUBLISHABLE_KEY=sb_publishable_test\n")
        self.enterContext(patch.dict(os.environ, {
            "AGENT_MAILBOX_ENV": str(self.dotenv),
            "AGENT_MAILBOX_STATE_DIR": str(self.root / "profiles"),
        }, clear=True))

    def test_shareable_config_and_incomplete_config(self):
        self.assertTrue(remote.configured())
        self.dotenv.write_text("")
        with self.assertRaises(remote.RemoteError):
            remote.configured()
        self.dotenv.write_text("SUPABASE_URL=https://test.supabase.co\n")
        with self.assertRaises(remote.RemoteError):
            remote.configured()
        os.environ["AGENT_MAILBOX_BACKEND"] = "sqlite"
        self.assertFalse(remote.configured())
        del os.environ["AGENT_MAILBOX_BACKEND"]
        os.environ[remote.PUBLIC_KEY] = "sb_secret_never_share"
        with self.assertRaises(remote.RemoteError):
            remote.configured()
        os.environ[remote.PUBLIC_KEY] = "sb_publishable_test"
        os.environ[remote.URL_KEY] = "http://example.org"
        with self.assertRaises(remote.RemoteError):
            remote.configured()

    def test_concurrent_first_run_converges_and_projects_stay_separate(self):
        directory = remote.lock_path().parent
        with ThreadPoolExecutor(max_workers=12) as pool:
            secrets = list(pool.map(remote._credential, [directory] * 24))
        self.assertEqual(len(set(secrets)), 1)
        self.assertRegex(secrets[0], r"^[a-f0-9]{64}$")
        self.assertEqual(list(directory.iterdir()), [directory / "device.secret"])
        os.environ[remote.URL_KEY] = "https://another.supabase.co/"
        other = remote.lock_path().parent
        self.assertNotEqual(directory, other)
        self.assertNotEqual(secrets[0], remote._credential(other))

    def test_own_alias_survives_approval_of_other_device(self):
        results = [{"status": "pending", "machine": "laptop", "code": "0123456789AB"},
                   {"status": "active", "machine": "desktop"}]
        with patch.object(remote, "_rpc", side_effect=results) as rpc:
            remote.device_command(Namespace(command="join", machine="laptop"))
            self.assertEqual(remote.local_machine(), "laptop")
            remote.device_command(Namespace(command="approve", code="0123456789ab"))
            self.assertEqual(remote.local_machine(), "laptop")
        self.assertEqual(rpc.call_args.args, ("mailbox_device", "approve", {"code": "0123456789AB"}))

    def test_rpc_parameters_and_credentials(self):
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = io.BytesIO(b'{"ok":true}')
        with patch.object(remote, "build_opener", return_value=opener):
            self.assertEqual(remote.call("show", {"id": 7}), {"ok": True})
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://test.supabase.co/rest/v1/rpc/mailbox_action")
        self.assertEqual(json.loads(request.data), {"op": "show", "p": {"id": 7}})
        self.assertEqual(request.get_header("Apikey"), "sb_publishable_test")
        self.assertEqual(request.get_header("X-mailbox-device"), remote._credential(remote.lock_path().parent))
        self.assertIsNone(request.get_header("Authorization"))

    def test_http_errors_redact_credentials(self):
        secret = remote._credential(remote.lock_path().parent)
        error = HTTPError("https://test.supabase.co", 403, "Forbidden", {},
                          io.BytesIO(json.dumps({"message": secret + " sb_publishable_test"}).encode()))
        opener = MagicMock()
        opener.open.side_effect = error
        with patch.object(remote, "build_opener", return_value=opener):
            with self.assertRaisesRegex(remote.RemoteError, r"HTTP 403: \[redacted\] \[redacted\]"):
                remote.call("agents", {})

    def test_setup_runs_both_schemas_and_bootstrap_in_one_transaction(self):
        driver = MagicMock()
        driver.conninfo.conninfo_to_dict.return_value = {"host": "db.test.example"}
        connection = driver.connect.return_value.__enter__.return_value
        with patch.dict(sys.modules, psycopg=driver):
            remote._setup("desktop", "postgres://local", "a" * 64)
        calls = [call.args for call in connection.execute.call_args_list]
        self.assertEqual(calls[0][0], (remote.DIRECTORY / "device.sql").read_text(encoding="utf-8"))
        self.assertEqual(calls[1][0], (remote.DIRECTORY / "messages.sql").read_text(encoding="utf-8"))
        self.assertEqual(calls[2][1], ("desktop", remote.hashlib.sha256(b"a" * 64).hexdigest()))
        self.assertIn("reload schema", calls[3][0])
        driver.connect.return_value.__exit__.assert_called_once_with(None, None, None)
        driver.connect.assert_called_once_with("postgres://local", connect_timeout=15, sslmode="require")


if __name__ == "__main__":
    unittest.main()
