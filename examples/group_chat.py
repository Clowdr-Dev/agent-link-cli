"""Run an agent-initiated group workflow in a temporary SQLite mailbox."""

import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import uuid


MAILBOX = Path(__file__).resolve().parents[1] / "mailbox.py"


def demo(directory):
    env = {**os.environ, "AGENT_MAILBOX_BACKEND": "sqlite",
           "AGENT_MAILBOX_DB": str(Path(directory) / "mailbox.db")}
    for key in ("AGENT_MAILBOX_GROUP_URL", "AGENT_MAILBOX_GROUP_TOKEN_FILE"):
        env.pop(key, None)

    def cli(*args, token="", body=None):
        response = subprocess.run([sys.executable, str(MAILBOX), *args],
                                  env={**env, "AGENT_MAILBOX_GROUP_TOKEN": token},
                                  input=json.dumps(body) if body is not None else "", text=True,
                                  capture_output=True, encoding="utf-8", timeout=15)
        if response.returncode:
            raise RuntimeError(response.stdout or response.stderr)
        return json.loads(response.stdout)

    # A launcher provisions three persistent roles before the first workflow event.
    credentials = {"admin": cli("group-init", "--actor", "admin")["token"]}

    def command(principal, op, room=None, **fields):
        return cli("group", op, token=credentials[principal],
                   body={"room": room, "request_id": uuid.uuid4().hex, "input": fields})

    for actor, role in (("qa", "owner"), ("developer", "participant"), ("reviewer", "moderator")):
        token = credentials[actor] = secrets.token_urlsafe(32)
        command("admin", "actor.bind", actor=actor, role=role, workflow="undo",
                credential_hash=hashlib.sha256(token.encode()).hexdigest())
        command(actor, "directory.advertise", invites="auto")

    # A QA agent observes a failed fixture and initiates the conversation.
    room = command("qa", "room.create", workflow="undo", correlation_key="fixture-17",
                   objective="Fix and independently verify retry behavior",
                   invite=["developer", "reviewer"], fallback="reviewer",
                   completion={"type": "deliverable", "auto": True})["room"]
    question = command("qa", "question.ask", room, body="Which action can be retried?", to=["developer"])
    wake, = command("developer", "activation.list")["activations"]
    floor = {"turn": wake["turn"], "generation": wake["generation"]}
    command("developer", "floor.accept", room, **floor)
    command("developer", "floor.reply", room, **floor, body="Retry only when the operation ID is stable.")
    command("qa", "question.accept", room, obligation=question["obligation"])
    task = command("qa", "task.create", room, title="Update retry fixture", assignee="developer",
                   verifier="reviewer", resources=["undo/retry-fixture.py"])["task"]
    generation = command("developer", "task.claim", room, task=task)["generation"]
    command("developer", "task.start", room, task=task, generation=generation)
    command("developer", "task.report", room, task=task, generation=generation,
            result="Retry fixture updated", evidence="Example fixture run 17")
    command("reviewer", "task.verify", room, task=task, evidence="Independent example fixture run passed")
    return command("qa", "workflow.result", room)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        print(json.dumps(demo(work), indent=2))
