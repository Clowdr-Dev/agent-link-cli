"""Check shared command arguments and JSON-line output without a live mailbox."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def load_script(name):
    spec = importlib.util.spec_from_file_location("test_" + name, ROOT / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


mb = load_script("mailbox")
viewer = load_script("viewer")


class SharedCommandTests(unittest.TestCase):
    def setUp(self):
        self.enter_patch(patch.object(mb.remote, "configured", return_value=True))
        self.enter_patch(patch.object(mb.remote, "local_machine", return_value="desk"))
        self.enter_patch(patch.object(mb, "connect", side_effect=AssertionError("unexpected SQLite access")))
        self.enter_patch(patch.dict(os.environ, {"AGENT_MAILBOX_ADDRESS": "codex:abc"}))
        self.rpc = self.enter_patch(patch.object(mb.remote, "call"))

    def enter_patch(self, item):
        self.addCleanup(item.stop)
        return item.start()

    def command(self, *argv):
        args = mb.build_parser().parse_args(argv)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            args.func(args)
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def test_register_uses_environment_and_keeps_existing_mode(self):
        self.rpc.return_value = {"address": "desk/codex/abc", "label": "review", "delivery": "pull"}
        with patch.dict(os.environ, {"CODEX_SESSION_ID": "abc"}):
            row, = self.command("register", "--tool", "Codex")
        self.rpc.assert_called_once_with("register", {"tool": "codex", "session_id": "abc", "label": None,
                                                     "delivery": None, "default_delivery": "codex-queue"})
        self.assertEqual(row["address"], "desk/codex/abc")
        self.assertEqual(row["session_id_source"], "env:CODEX_SESSION_ID")
        self.assertEqual(row["delivery"], "pull")

    def test_send_fanout_file_and_reply(self):
        self.rpc.return_value = [{"sent": 13, "thread_id": "t", "to": "desk/cursor/x"},
                                 {"sent": 14, "thread_id": "t", "to": "laptop/cursor/x"}]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "message.txt"
            path.write_text("héllo\nagent", encoding="utf-8-sig")
            rows = self.command("send", "--to", "cursor:x", "--to", "desk/cursor/x",
                                "--to", "laptop/cursor/x", "--body-file", str(path))
        self.assertEqual(rows, self.rpc.return_value)
        self.rpc.assert_called_once_with("send", {"sender": "desk/codex/abc",
            "to": ["desk/cursor/x", "laptop/cursor/x"], "thread": None, "reply_to": None, "body": "héllo\nagent"})
        self.command("send", "--reply-to", "13", "--body", "done")
        self.rpc.assert_called_with("send", {"sender": "desk/codex/abc", "to": [], "thread": None,
                                            "reply_to": 13, "body": "done"})

    def test_existing_commands(self):
        cases = [
            (["agents", "--active", "1.5"], {"active": 1.5}, [{"address": "desk/codex/abc"}]),
            (["agents", "--active", "0"], {"active": None}, []),
            (["set-delivery", "codex:abc", "pull"], {"address": "desk/codex/abc", "mode": "pull"},
             {"address": "desk/codex/abc", "delivery": "pull"}),
            (["inbox", "--all", "--limit", "2"], {"me": "desk/codex/abc", "all": True, "limit": 2, "after_id": 0},
             [{"id": 13}, {"id": 14}]),
            (["inbox", "--limit", "-1"], {"me": "desk/codex/abc", "all": False, "limit": None, "after_id": 0}, []),
            (["show", "14"], {"id": 14}, {"id": 14}),
            (["thread", "t"], {"thread_id": "t"}, [{"id": 13}, {"id": 14}]),
            (["ack", "13"], {"me": "desk/codex/abc", "all": False, "ids": [13]}, {"acked": [13]}),
            (["ack", "--all"], {"me": "desk/codex/abc", "all": True, "ids": []}, {"acked": 1}),
        ]
        for argv, payload, result in cases:
            with self.subTest(command=argv):
                self.rpc.return_value = result
                rows = self.command(*argv)
                self.assertEqual(rows, result if isinstance(result, list) else [result])
                self.rpc.assert_called_with(argv[0], payload)

    def test_watch_resumes_after_error_at_last_emitted_id(self):
        self.rpc.side_effect = [[{"id": 8}], mb.remote.RemoteError("unavailable"), [{"id": 11}]]
        # A controlled clock allows the third poll immediately before the deadline.
        with patch.object(mb.time, "monotonic", side_effect=[0, 1, 1, 2, 2, 3]), patch.object(mb.time, "sleep"):
            rows = self.command("watch", "--timeout", "3")
        self.assertEqual([r.get("id", r.get("event")) for r in rows], [8, "error", 11, "timeout"])
        self.assertEqual([c.args[1]["after_id"] for c in self.rpc.call_args_list], [0, 8, 8])
        self.assertTrue(all(c.args[1]["me"] == "desk/codex/abc" for c in self.rpc.call_args_list))

    def test_watch_once_returns_after_first_nonempty_poll(self):
        self.rpc.side_effect = [[], [{"id": 9}]]
        with patch.object(mb.time, "sleep"):
            self.assertEqual(self.command("watch", "--once"), [{"id": 9}])

    def test_viewer_uses_only_the_read_only_operation(self):
        snapshot = {"agents": [], "messages": [], "total": 0}
        with patch.object(viewer.remote, "configured", return_value=True), \
             patch.object(viewer.remote, "call", return_value=snapshot) as rpc:
            self.assertEqual(viewer.state(), snapshot)
            rpc.assert_called_once_with("viewer", {})

    def test_pairing_flags_reach_device_command(self):
        cases = [(["setup", "--machine", "desk", "--no-start"], {"machine": "desk", "db_url": None}),
                 (["join", "--machine", "laptop", "--no-start"], {"machine": "laptop"}),
                 (["status"], {}), (["approve", "ABC123"], {"code": "ABC123"})]
        with patch.object(mb.remote, "device_command", return_value={"status": "active"}) as device, \
             patch.object(mb, "start_dispatcher") as start:
            for argv, expected in cases:
                self.assertEqual(self.command(*argv), [{"status": "active"}])
                args = device.call_args.args[0]
                self.assertEqual(args.command, argv[0])
                for key, value in expected.items():
                    self.assertEqual(getattr(args, key), value)
            start.assert_not_called()

    def test_pairing_launches_even_before_approval(self):
        for command, status in (("setup", "active"), ("join", "pending")):
            with self.subTest(command=command), \
                 patch.object(mb.remote, "device_command", return_value={"status": status}), \
                 patch.object(mb, "start_dispatcher", return_value="launch_requested") as start:
                self.assertEqual(self.command(command, "--machine", "desk"),
                                 [{"status": status, "dispatcher": "launch_requested"}])
                start.assert_called_once_with()

    def test_startup_strips_setup_credentials_and_preserves_relative_settings(self):
        settings = {"AGENT_MAILBOX_DATABASE_URL": "setup-secret", "PGPASSWORD": "pg-secret",
                    "SUPABASE_SERVICE_ROLE_KEY": "admin-secret", "AGENT_MAILBOX_ENV": "test.env"}
        with patch.dict(os.environ, settings), patch.object(subprocess, "Popen") as launch, \
             patch.object(mb.sys, "platform", "win32" if os.name == "nt" else "linux"):
            launch.return_value.wait.side_effect = subprocess.TimeoutExpired("dispatcher", 0.5)
            self.assertEqual(mb.start_dispatcher(), "launch_requested")
            args, options = launch.call_args
            self.assertEqual(args[0], [sys.executable, str(ROOT / "dispatcher.py"), "--if-not-running"])
            self.assertEqual(options["env"]["AGENT_MAILBOX_ENV"], str(Path("test.env").resolve()))
            for key in ("AGENT_MAILBOX_DATABASE_URL", "PGPASSWORD", "SUPABASE_SERVICE_ROLE_KEY"):
                self.assertNotIn(key, options["env"])
            self.assertEqual(options["stdin"], subprocess.DEVNULL)
            if os.name == "nt":
                self.assertTrue(options["creationflags"] & subprocess.CREATE_NO_WINDOW)
            else:
                self.assertTrue(options["start_new_session"])

    def test_mac_launch_agent_persists_project_and_keeps_credentials_out_of_plist(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            codex = home / "custom tools" / "codex"
            config = {"AGENT_MAILBOX_STATE_DIR": str(home / "profiles"),
                      "SUPABASE_URL": "https://first.example", "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_demo",
                      "AGENT_MAILBOX_DATABASE_URL": "sensitive-database-uri", "SUPABASE_ACCESS_TOKEN": "sensitive-token"}
            loaded = set()
            calls = []

            def launchctl(args, **kwargs):
                executable, action, *rest = args
                self.assertEqual(executable, "/bin/launchctl")
                calls.append(action)
                if action == "print":
                    return subprocess.CompletedProcess(args, 0 if rest[0] in loaded else 1)
                self.assertEqual(action, "bootstrap")
                domain, name = rest
                self.assertEqual(domain, "gui/501")
                plist = plistlib.loads(Path(name).read_bytes())
                job = f"{domain}/{plist['Label']}"
                self.assertNotIn(job, loaded)
                loaded.add(job)
                return subprocess.CompletedProcess(args, 0)

            with patch.dict(os.environ, config, clear=True), patch.object(mb.sys, "platform", "darwin"), \
                 patch.object(Path, "home", return_value=home), patch.object(mb.os, "getuid", return_value=501, create=True), \
                 patch.object(shutil, "which", side_effect=lambda name: str(codex) if name == "codex" else None), \
                 patch.object(subprocess, "run", side_effect=launchctl):
                self.assertEqual(mb.start_dispatcher(), "launch_agent_installed")
                self.assertEqual(mb.start_dispatcher(), "launch_agent_installed")
                directory = home / "Library" / "LaunchAgents"
                path, = directory.glob("*.plist")
                content = path.read_bytes()
                plist = plistlib.loads(content)
                self.assertTrue(plist["RunAtLoad"] and plist["KeepAlive"])
                self.assertEqual(plist["ProgramArguments"][:2], [sys.executable, str(ROOT / "dispatcher.py")])
                expected_log = Path(plist["StandardErrorPath"]).with_name("dispatcher.log")
                self.assertEqual(plist["ProgramArguments"][2:], ["--log", str(expected_log)])
                env = plist["EnvironmentVariables"]
                self.assertIn(str(codex.parent), env["PATH"])
                self.assertEqual(Path(env["AGENT_MAILBOX_STATE_DIR"]), home / "profiles")
                self.assertEqual(Path(env["AGENT_MAILBOX_ENV"]).read_text().splitlines(), [
                    "SUPABASE_URL=https://first.example", "SUPABASE_PUBLISHABLE_KEY=sb_publishable_demo"])
                for value in ("sb_publishable_demo", "sensitive-database-uri", "sensitive-token"):
                    self.assertNotIn(value.encode(), content)
                with patch.dict(os.environ, {"SUPABASE_URL": "https://second.example"}):
                    mb.start_dispatcher()
                self.assertEqual(len(set(directory.glob("*.plist"))), 2)
                self.assertEqual(calls, ["print", "bootstrap", "print", "print", "bootstrap"])

    def test_dispatcher_duplicate_exits_successfully(self):
        dispatcher = load_script("dispatcher")
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {
            "AGENT_MAILBOX_STATE_DIR": temp, "AGENT_MAILBOX_ENV": str(Path(temp) / ".env"),
            "SUPABASE_URL": "http://127.0.0.1:1", "SUPABASE_PUBLISHABLE_KEY": "sb_publishable_test",
        }):
            Path(os.environ["AGENT_MAILBOX_ENV"]).touch()
            with dispatcher.acquire_lock(dispatcher.mb.remote.lock_path()):
                run = subprocess.run([sys.executable, str(ROOT / "dispatcher.py"), "--if-not-running", "--once"],
                                     capture_output=True, timeout=10)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertFalse(run.stderr)

    def test_worker_start_scripts_accept_qualified_orchestrators(self):
        address = "notebook/claude/session-01"
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            cur = load_script("cursor")
            cur.ensure_worker_folder(workspace)
            commands = [[sys.executable, str(ROOT / "start-cursor-worker.py"),
                         "--workspace", tmp, "--dry-run", "--orchestrator", address],
                        [sys.executable, str(ROOT / "start-antigravity-worker.py"),
                         "--dry-run", "--orchestrator", address]]
            powershell = shutil.which("pwsh") or shutil.which("powershell")
            if powershell:
                commands.append([powershell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                                 str(ROOT / "start-codex-worker.ps1"), "-Project", tmp, "-DryRun",
                                 "-Orchestrator", address])
            for command in commands:
                run = subprocess.run(command, text=True, capture_output=True, timeout=10)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(json.loads(run.stdout)["orchestrator"], address)


if __name__ == "__main__":
    unittest.main()
