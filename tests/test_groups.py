"""Contract tests against an isolated mailbox, through the agent command interface."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import uuid


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class GroupTests(unittest.TestCase):
    def setUp(self):
        from group_store import Store

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = {**os.environ, "AGENT_MAILBOX_BACKEND": "sqlite",
                    "AGENT_MAILBOX_DB": str(Path(self.tmp.name) / "mailbox.db")}
        for key in ("AGENT_MAILBOX_GROUP_URL", "AGENT_MAILBOX_GROUP_DATABASE_URL",
                    "AGENT_MAILBOX_GROUP_TOKEN", "AGENT_MAILBOX_GROUP_TOKEN_FILE"):
            self.env.pop(key, None)
        dsn = os.environ.get("MAILBOX_GROUP_TEST_DSN")
        if dsn:
            data = self.postgres_broker(dsn)
        else:
            rc, data = self.cli("group-init", "--actor", "admin")
            self.assertEqual(rc, 0, data)
            self.store = Store(self.env["AGENT_MAILBOX_DB"])
        self.keys = {"admin": data["token"]}
        for actor, role in (("lead", "owner"), ("dev", "participant"), ("qa", "moderator"),
                            ("auditor", "observer"), ("outsider", "participant")):
            token = self.keys[actor] = secrets.token_urlsafe(32)
            self.ok("admin", "actor.bind", actor=actor, role=role,
                    workflow="project" if actor != "outsider" else "other",
                    credential_hash=hashlib.sha256(token.encode()).hexdigest())

    def postgres_broker(self, dsn):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo
        from group_server import Broker, schedule
        from group_store import Store
        from groups import bootstrap

        database = "mailbox_group_test_" + uuid.uuid4().hex

        def db_command(statement):
            with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as conn:
                conn.execute(sql.SQL(statement).format(sql.Identifier(database)))

        db_command("CREATE DATABASE {}")
        self.addCleanup(db_command, "DROP DATABASE {} WITH (FORCE)")
        store = Store(dsn=make_conninfo(dsn, dbname=database))
        self.store = store
        data = bootstrap(store, "admin")
        broker = Broker(("127.0.0.1", 0), store)
        background = threading.Thread(target=broker.serve_forever, daemon=True)
        background.start()
        self.addCleanup(broker.server_close)
        self.addCleanup(background.join, 5)
        self.addCleanup(broker.shutdown)
        stop = threading.Event()
        scheduler = threading.Thread(target=schedule, args=(store, stop), daemon=True)
        scheduler.start()
        self.addCleanup(scheduler.join, 5)
        self.addCleanup(stop.set)
        self.env["AGENT_MAILBOX_GROUP_URL"] = f"http://127.0.0.1:{broker.server_port}"
        return data

    def cli(self, *args, token="", body=None):
        proc = subprocess.run([sys.executable, str(ROOT / "mailbox.py"), *args],
                              env={**self.env, "AGENT_MAILBOX_GROUP_TOKEN": token},
                              input=json.dumps(body) if body is not None else "", text=True,
                              capture_output=True, encoding="utf-8", timeout=10)
        return proc.returncode, json.loads(proc.stdout) if proc.stdout else proc.stderr

    def invoke(self, principal, op, room=None, key=None, revision=None, **fields):
        return self.cli("group", op, token=self.keys[principal],
                        body={"room": room, "request_id": key or str(uuid.uuid4()),
                              "expected_revision": revision, "input": fields})

    def ok(self, principal, op, room=None, **fields):
        rc, result = self.invoke(principal, op, room, **fields)
        self.assertEqual(rc, 0, result)
        return result

    def fast(self, principal, op, room=None, **fields):
        from group_cli import execute

        return execute(self.store, self.keys[principal], op,
                       {"room": room, "request_id": uuid.uuid4().hex, "input": fields})

    def room(self, **completion):
        return self.ok("lead", "room.create", workflow="project", correlation_key="undo",
                       objective="Agree on how undo works",
                       invite=["dev", "qa", "auditor"], completion=completion or {"type": "decision"})["room"]

    def join(self, room, *actors):
        for actor in actors:
            self.ok(actor, "member.accept", room)

    def test_addressed_question_and_canonical_history(self):
        room = self.room(type="question")
        self.join(room, "qa", "dev", "auditor")
        self.ok("qa", "post.add", room, body="Fixture is available")
        self.assertEqual(self.ok("dev", "activation.list")["activations"], [])
        q = self.ok("qa", "question.ask", room, body="Is undo safe on retry?", to=["dev"])
        grant, = self.ok("dev", "activation.list")["activations"]
        self.assertEqual(grant["obligation"], q["obligation"])
        self.assertEqual(self.ok("auditor", "activation.list")["activations"], [])
        args = {"turn": grant["turn"], "generation": grant["generation"]}
        self.ok("dev", "floor.accept", room, **args)
        answer = self.ok("dev", "floor.reply", room, **args, body="Yes with a stable operation ID")
        for actor in ("lead", "qa", "auditor"):
            events = self.ok(actor, "events.list", room)["events"]
            self.assertEqual([e["id"] for e in events if e["type"] == "question.answered"], [answer["event"]])
        self.ok("qa", "question.accept", room, obligation=q["obligation"])
        result = self.ok("lead", "room.resolve", room, summary="Use a stable operation ID")
        self.assertEqual(self.ok("lead", "workflow.result", room)["resolution"]["id"], result["resolution"])

    def test_actor_scope_and_request_replay(self):
        room = self.room()
        self.join(room, "dev", "qa", "auditor")
        for actor, op, fields in (("outsider", "room.get", {}),
                                  ("auditor", "room.pause", {"reason": "test"}),
                                  ("dev", "floor.assign", {"topic": "main", "actor_id": "qa",
                                                          "obligation": "q", "reason": "test"})):
            rc, error = self.invoke(actor, op, room, **fields)
            self.assertNotEqual(rc, 0)
            self.assertIn(error["code"], ("unavailable", "forbidden"))
        first = self.ok("qa", "post.add", room, key="unique-post", body="A")
        self.assertEqual(first, self.ok("qa", "post.add", room, key="unique-post", body="A"))
        self.assertEqual(self.invoke("qa", "post.add", room, key="unique-post", body="B")[1]["code"],
                         "request_reused")
        self.ok("lead", "member.remove", room, actor_id="qa", reason="Handed off")
        self.assertEqual(self.invoke("qa", "post.add", room, key="unique-post", body="A")[1]["code"],
                         "unavailable")

    def test_moderator_redirect_fences_old_speaker(self):
        room = self.room()
        self.join(room, "dev", "qa")
        self.ok("lead", "question.ask", room, body="Review the result", to=["dev"])
        old, = self.ok("dev", "activation.list")["activations"]
        status = self.ok("qa", "room.get", room)["state"]
        self.ok("qa", "floor.assign", room, topic="main", actor_id="qa",
                obligation=old["obligation"], reason="Dev is offline", revision=status["revision"])
        rejected = self.invoke("dev", "floor.reply", room, turn=old["turn"],
                               generation=old["generation"], body="Stale response")
        self.assertEqual(rejected[1]["code"], "grant_expired")
        replacement, = self.ok("qa", "activation.list")["activations"]
        self.assertEqual(replacement["obligation"], old["obligation"])

    def test_sealed_review_and_autonomous_verified_delivery(self):
        room = self.room(type="deliverable", auto=True, require_verification=True)
        self.join(room, "dev", "qa", "auditor")
        review = self.ok("qa", "review.open", room, prompt="Inspect independently", reviewers=["dev", "qa"])
        self.ok("dev", "review.submit", room, review=review["review"], body="SENSITIVE UNTIL REVEAL")
        snapshot = self.ok("qa", "room.get", room)
        self.assertNotIn("SENSITIVE UNTIL REVEAL", json.dumps(snapshot))
        events = self.ok("auditor", "events.list", room)
        self.assertNotIn("SENSITIVE UNTIL REVEAL", json.dumps(events))
        self.ok("qa", "review.submit", room, review=review["review"], body="Checked independently")
        self.assertIn("SENSITIVE UNTIL REVEAL", json.dumps(self.ok("auditor", "events.list", room)))
        task = self.ok("qa", "task.create", room, title="Implement undo", assignee="dev",
                       resources=["project/undo.py"])
        lease = self.ok("dev", "task.claim", room, task=task["task"])
        lease_args = {"task": task["task"], "generation": lease["generation"]}
        self.ok("dev", "task.start", room, **lease_args)
        self.ok("dev", "effect.record", room, **lease_args, key_id="write-undo", intent="Write undo")
        self.assertEqual(self.invoke("dev", "task.report", room, **lease_args, result="Wrote it")[1]["code"],
                         "blocked")
        self.ok("qa", "effect.reconcile", room, key_id="write-undo", disposition="applied", evidence="Release hash")
        self.ok("dev", "task.report", room, **lease_args, result="Wrote it")
        self.assertEqual(self.invoke("dev", "task.verify", room, task=task["task"], evidence="mine")[1]["code"],
                         "forbidden")
        self.ok("qa", "task.verify", room, task=task["task"], evidence="Fixture passes")
        self.assertEqual(self.ok("auditor", "room.get", room)["state"]["status"], "resolved")

    def test_native_dispatch_wakes_only_the_addressed_session(self):
        dispatcher_token = secrets.token_urlsafe(32)
        self.ok("admin", "actor.bind", actor="dispatch", role="dispatcher", workflow="project",
                credential_hash=hashlib.sha256(dispatcher_token.encode()).hexdigest())
        self.keys["native"] = secrets.token_urlsafe(32)
        self.ok("admin", "actor.bind", actor="native", role="participant", workflow="project",
                address="codex:group-native",
                credential_hash=hashlib.sha256(self.keys["native"].encode()).hexdigest())
        self.ok("native", "directory.advertise", delivery="codex-queue", invites="auto")
        rc, data = self.cli("register", "--tool", "codex", "--session", "group-native")
        self.assertEqual(rc, 0, data)
        room = self.room()
        self.ok("lead", "member.invite", room, actors=["native"], reason="Test native transport")
        self.ok("lead", "post.add", room, body="Passive information")
        self.ok("lead", "question.ask", room, body="QUESTION ONLY AVAILABLE VIA CONTEXT", to=["native"])
        log_path = Path(self.tmp.name) / "native.log"
        env = {**self.env, "STUB_LOG": str(log_path),
               "AGENT_MAILBOX_GROUP_DISPATCH_TOKEN": dispatcher_token}
        command = [sys.executable, str(ROOT / "dispatcher.py"), "--once",
                   "--codex", str(ROOT / "tests" / "stub_codex.py"),
                   "--log", str(Path(self.tmp.name) / "dispatcher.log")]
        for _ in range(2):
            proc = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr)
        call, = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(call["argv"][:4], ["queue", "--thread", "group-native", "--resume"])
        self.assertNotIn("QUESTION ONLY AVAILABLE VIA CONTEXT", call["argv"][-1])
        wake, = self.ok("native", "activation.list")["activations"]
        self.assertEqual(wake["delivery"], "delivered")
        self.assertIn("QUESTION ONLY AVAILABLE VIA CONTEXT",
                      json.dumps(self.ok("native", "context.get", room, activation=wake["id"])))
        rc, data = self.cli("send", "--from", "claude:lead", "--to", "codex:group-native",
                            "--body", "Direct mail waits for the current floor")
        self.assertEqual(rc, 0, data)
        proc = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(log_path.read_text(encoding="utf-8").splitlines()), 1)
        turn = {"turn": wake["turn"], "generation": wake["generation"]}
        self.ok("native", "floor.accept", room, **turn)
        self.ok("native", "floor.reply", room, **turn, body="Done")
        proc = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(len(log_path.read_text(encoding="utf-8").splitlines()), 2)

    def test_reserved_authority_can_decide_without_room_membership(self):
        self.keys["operator"] = secrets.token_urlsafe(32)
        self.ok("admin", "actor.bind", actor="operator", role="observer", workflow="project",
                credential_hash=hashlib.sha256(self.keys["operator"].encode()).hexdigest())
        room = self.ok("lead", "room.create", workflow="project", correlation_key="reserved",
                       objective="Choose release timing", authority="operator",
                       completion={"type": "decision", "auto": True})["room"]
        decision = self.ok("lead", "decision.open", room, title="Release timing",
                           options=["today", "tomorrow"], reserved="operator")["decision"]
        wake, = self.ok("operator", "activation.list")["activations"]
        self.assertEqual(self.invoke("operator", "room.get", room)[1]["code"], "unavailable")
        for action, fields in (("escalation.resolve", {"resolution": "Choose without operator input"}),
                               ("escalation.route", {"actor_id": "lead", "reason": "Route away from the operator"})):
            rc, response = self.invoke("lead", action, room, escalation=decision, **fields)
            self.assertNotEqual(rc, 0)
            self.assertEqual(response["code"], "forbidden")
        for _ in range(2):
            self.ok("operator", "escalation.respond", room_id=room, escalation=decision,
                    option="tomorrow", rationale="Allow one more review", key="approval")
        self.assertEqual(wake["obligation"], decision)
        self.assertEqual(self.ok("lead", "room.get", room)["state"]["status"], "resolved")

    def test_viewer_moderation_uses_actor_scope_and_command_receipt(self):
        import viewer
        from http.server import ThreadingHTTPServer
        from unittest.mock import patch

        room = self.room()
        self.join(room, "qa")
        request = {"room": room, "request_id": "viewer-pause",
                   "input": {"reason": "Wait for a dependency"}}
        server = ThreadingHTTPServer(("127.0.0.1", 0), viewer.Handler)
        host = f"127.0.0.1:{server.server_port}"
        self.addCleanup(server.server_close)
        self.addCleanup(setattr, viewer.Handler, "allowed_hosts", viewer.Handler.allowed_hosts)
        viewer.Handler.allowed_hosts = {host}
        background = threading.Thread(target=server.serve_forever, daemon=True)
        background.start()
        self.addCleanup(background.join, 5)
        self.addCleanup(server.shutdown)
        with patch.dict(os.environ, {**self.env, "AGENT_MAILBOX_GROUP_VIEWER_TOKEN": self.keys["qa"]}):
            base = f"http://{host}"
            with urlopen(base + "/groups", timeout=5) as page:
                self.assertIn(b"Assigned exceptions", page.read())
            with urlopen(base + "/api/groups/session", timeout=5) as response:
                csrf = json.load(response)["csrf"]
                cookie = response.headers["Set-Cookie"].split(";", 1)[0]
            body = json.dumps({"op": "room.pause", "command": request}).encode()
            headers = {"Content-Type": "application/json", "Cookie": cookie, "X-Mailbox-CSRF": csrf}
            endpoint = base + "/api/groups"
            with self.assertRaises(HTTPError) as forbidden:
                urlopen(Request(endpoint, body, {**headers, "Origin": "https://elsewhere.test"}), timeout=5)
            self.assertEqual(forbidden.exception.code, 403)
            forbidden.exception.close()
            with urlopen(Request(endpoint, body, {**headers, "Origin": base}), timeout=5) as response:
                viewer_receipt = json.load(response)
        cli_receipt = self.ok("qa", "room.pause", room, key="viewer-pause", reason="Wait for a dependency")
        self.assertEqual(cli_receipt, viewer_receipt)
        self.assertEqual(self.ok("lead", "room.get", room)["state"]["status"], "paused")

    def test_competing_claims_concentrate_one_exclusive_resource(self):
        room = self.room(type="deliverable")
        self.join(room, "qa", "dev")
        first = self.ok("lead", "task.create", room, title="Update config", resources=["project/config"])["task"]
        second = self.ok("lead", "task.create", room, title="Update JSON", resources=["project/config/a.json"])["task"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            left = pool.submit(self.invoke, "dev", "task.claim", room, task=first)
            right = pool.submit(self.invoke, "qa", "task.claim", room, task=second)
            results = [left.result(), right.result()]
        self.assertEqual(sorted(code for code, _ in results), [0, 1])
        self.assertEqual(next(value for code, value in results if code)["code"], "busy")

    def test_paused_external_effect_holds_resource_until_reconciled(self):
        room = self.room(type="deliverable", auto=True)
        self.join(room, "qa", "dev")
        first = self.ok("lead", "task.create", room, title="Update config", resources=["project/config"])["task"]
        second = self.ok("lead", "task.create", room, title="Update JSON", resources=["project/config/a.json"])["task"]
        generation = self.ok("dev", "task.claim", room, task=first)["generation"]
        self.ok("dev", "task.start", room, task=first, generation=generation)
        self.ok("dev", "effect.record", room, task=first, generation=generation, key_id="effect1", intent="Write config")
        revision = self.ok("qa", "room.get", room)["state"]["revision"]
        self.ok("qa", "room.pause", room, reason="Interrupted task")
        replay = self.ok("qa", "room.get", room, through=revision)
        self.assertEqual(replay["state"]["tasks"][first]["status"], "started")
        self.ok("qa", "room.resume", room, reason="Verify work before continuing")
        self.assertEqual(self.invoke("qa", "task.claim", room, task=second)[1]["code"], "busy")
        self.ok("qa", "effect.reconcile", room, key_id="effect1", disposition="applied", evidence="Release hash")
        self.assertEqual(self.invoke("qa", "task.claim", room, task=second)[1]["code"], "busy")
        self.ok("qa", "task.adopt", room, task=first, result="Observed existing write", evidence="Release hash")
        self.ok("qa", "task.claim", room, task=second)

    def test_interrupted_applied_effect_requires_adoption(self):
        room = self.room(type="deliverable")
        self.join(room, "qa", "dev")
        task = self.ok("lead", "task.create", room, title="Update config", resources=["project/config"])["task"]
        generation = self.ok("dev", "task.claim", room, task=task)["generation"]
        self.ok("dev", "task.start", room, task=task, generation=generation)
        self.ok("dev", "effect.record", room, task=task, generation=generation, key_id="effect1", intent="Write config")
        self.ok("dev", "effect.reconcile", room, key_id="effect1", disposition="applied", evidence="Release hash")
        self.ok("qa", "task.reassign", room, task=task, assignee="qa", reason="Worker disconnected before report")
        rc, blocked = self.invoke("qa", "task.claim", room, task=task)
        self.assertNotEqual(rc, 0)
        self.assertEqual(blocked["code"], "blocked")
        self.ok("qa", "task.adopt", room, task=task, result="Observed existing write", evidence="Release hash")
        self.assertEqual(self.ok("qa", "room.get", room)["state"]["tasks"][task]["status"], "reported")

    def test_history_revocation_removes_topic_and_work_details(self):
        room = self.room()
        topic = self.ok("lead", "topic.open", room, title="Earlier topic")["topic"]
        question = self.ok("lead", "question.ask", room, topic=topic, body="Earlier question")
        self.join(room, "qa")
        self.assertNotIn(topic, self.ok("qa", "room.get", room)["state"]["topics"])
        self.ok("lead", "history.grant", room, actor_id="qa", from_seq=0, reason="Invite to earlier topic")
        wake, = self.ok("qa", "activation.list")["activations"]
        self.assertEqual(wake["obligation"], question["obligation"])
        self.ok("lead", "history.revoke", room, actor_id="qa", reason="Withdraw earlier context")
        self.assertEqual(self.ok("qa", "activation.list", all=True)["activations"], [])
        self.assertEqual(self.invoke("qa", "context.get", room, activation=wake["id"])[1]["code"], "unavailable")

    def test_reserved_authority_can_see_exception_after_budget_exhaustion(self):
        self.keys["operator"] = secrets.token_urlsafe(32)
        self.fast("admin", "actor.bind", actor="operator", role="observer", workflow="project",
                  credential_hash=hashlib.sha256(self.keys["operator"].encode()).hexdigest())
        room = self.fast("lead", "room.create", workflow="project", correlation_key="budget",
                         objective="Evaluate exception routing", authority="operator",
                         policy={"activations": 2}, completion={"type": "decision", "auto": False})["room"]
        self.fast("lead", "question.ask", room, body="Consume the normal wake", to=["lead"])
        self.fast("lead", "escalation.raise", room, key_id="first", question="Consume the reserve")
        decision = self.fast("lead", "decision.open", room, title="Release timing",
                             options=["today", "tomorrow"], reserved="operator")["decision"]
        self.assertEqual(self.fast("operator", "activation.list")["activations"], [])
        item, = self.fast("operator", "escalation.list")["escalations"]
        self.assertEqual(item["obligation"], decision)

    def test_owner_failover_and_timed_out_turns_need_no_viewer(self):
        from groups import tick

        for actor in ("qa", "dev"):
            self.fast(actor, "directory.advertise", invites="auto")
        room = self.fast("lead", "room.create", workflow="project", correlation_key="failover",
                         objective="Recover an offline owner", invite=["qa", "dev"], fallback="qa",
                         completion={"type": "question"})["room"]
        question = self.fast("lead", "question.ask", room, body="Investigate the fixture", to=["dev"],
                             substitutes=["qa"])["obligation"]
        old, = self.fast("dev", "activation.list")["activations"]
        self.fast("lead", "directory.advertise", available=False)
        tick(self.store, clock=lambda: old["due"] + 1)
        state = self.fast("qa", "room.get", room)["state"]
        self.assertEqual(state["owner"], "qa")
        self.assertEqual(state["floors"]["main"]["actor"], "qa")
        self.assertEqual(state["floors"]["main"]["obligation"], question)
        self.assertEqual(self.invoke("dev", "floor.reply", room, turn=old["turn"],
                                     generation=old["generation"], body="Stale")[1]["code"], "grant_expired")

    def test_informational_volume_does_not_create_model_wakes(self):
        invite = []
        for i in range(19):
            actor = f"listener-{i}"
            token = self.keys[actor] = secrets.token_urlsafe(32)
            self.fast("admin", "actor.bind", actor=actor, role="participant", workflow="project",
                      credential_hash=hashlib.sha256(token.encode()).hexdigest())
            self.fast(actor, "directory.advertise", invites="auto")
            invite.append(actor)
        room = self.fast("lead", "room.create", workflow="project", correlation_key="volume",
                         objective="Observe the timeline", invite=invite, completion={"type": "question"})["room"]
        for i in range(1000):
            self.fast("lead", "post.add", room, body=f"Observation {i}")
        state = self.fast("lead", "room.get", room)["state"]
        self.assertEqual(state["activations_used"], 0)
        count = cursor = 0
        while cursor < state["revision"]:
            page = self.fast(invite[0], "events.list", room, after=cursor, limit=200)
            count += sum(event["type"] == "post.added" for event in page["events"])
            cursor = page["cursor"]
        self.assertEqual(count, 1000)
        self.fast("lead", "question.ask", room, body="Confirm the final observation", to=[invite[0]])
        self.assertEqual(len(self.fast(invite[0], "activation.list")["activations"]), 1)
        self.assertEqual(self.fast(invite[1], "activation.list")["activations"], [])

    def test_antigravity_and_cursor_receive_only_group_context_pointers(self):
        from contextlib import redirect_stdout
        import io
        from unittest.mock import patch
        import dispatcher

        tmp = Path(self.tmp.name)
        dispatch_key = secrets.token_urlsafe(32)
        self.fast("admin", "actor.bind", actor="dispatch", role="dispatcher", workflow="project",
                  credential_hash=hashlib.sha256(dispatch_key.encode()).hexdigest())
        env = {**self.env, "AGENT_MAILBOX_GROUP_DISPATCH_TOKEN": dispatch_key}
        hub = tmp / "hub"
        hub.mkdir()
        (hub / "hub_test.json").write_text(json.dumps({"pid": 1, "httpPort": 59445,
                                                      "httpsPort": 59444, "csrfToken": "stub-token"}))
        workspace = tmp / "workspace"
        dispatcher.cur.ensure_worker_folder(workspace)
        chats = tmp / "chats"
        chats.mkdir()
        cursor_key_path = tmp / "cursor-token"
        (chats / "native.json").write_text(json.dumps({"workspace": str(workspace), "model": "stub",
                                                       "group_token_file": str(cursor_key_path)}))
        env.update(AGENT_MAILBOX_AGENTAPI=str(ROOT / "tests" / "stub_agentapi.py"),
                   AGENT_MAILBOX_AG_HUB_DIR=str(hub), STUB_AG_LOG=str(tmp / "agentapi.log"),
                   STUB_EXPECT_TOKEN="stub-token", STUB_AG_MODE="ok",
                   AGENT_MAILBOX_CURSOR_AGENT=str(ROOT / "tests" / "stub_cursor.py"),
                   STUB_CURSOR_LOG=str(tmp / "cursor.log"), STUB_CURSOR_MODE="ok")
        for tool, mode in (("antigravity", "antigravity-send"), ("cursor", "cursor-resume")):
            token = self.keys[tool] = secrets.token_urlsafe(32)
            if tool == "cursor":
                cursor_key_path.write_text(token, encoding="utf-8")
            self.fast("admin", "actor.bind", actor=tool, role="participant", workflow="project",
                      address=f"{tool}:native", credential_hash=hashlib.sha256(token.encode()).hexdigest())
            self.fast(tool, "directory.advertise", invites="auto", delivery=mode)
            room = self.fast("lead", "room.create", workflow="project", correlation_key=tool,
                             objective="Test native transport", invite=[tool], completion={"type": "question"})["room"]
            self.fast("lead", "question.ask", room, body="PRIVATE QUESTION TEXT", to=[tool])
        with patch.dict(os.environ, env), redirect_stdout(io.StringIO()):
            worker = dispatcher.Dispatcher(None, tmp / "dispatcher.log", 0)
            worker.chat_dir = chats
            try:
                worker.run(once=True)
                worker.run(once=True)
            finally:
                if worker.conn:
                    worker.conn.close()
        ag_log = json.loads((tmp / "agentapi.log").read_text(encoding="utf-8"))
        cur_log = json.loads((tmp / "cursor.log").read_text(encoding="utf-8"))
        self.assertEqual(ag_log["argv"][:2], ["send-message", "native"])
        self.assertEqual(cur_log["chat"], "native")
        self.assertFalse(cur_log["dispatch_credential_present"])
        self.assertTrue(cur_log["worker_binding_present"])
        for tool, payload in (("antigravity", ag_log["argv"][-1]), ("cursor", cur_log["message"])):
            self.assertIn("group context.get", payload)
            self.assertNotIn("PRIVATE QUESTION TEXT", payload)
            wake, = self.fast(tool, "activation.list")["activations"]
            self.assertEqual(wake["delivery"], "delivered")


if __name__ == "__main__":
    unittest.main()
