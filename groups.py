"""Agent Mailbox group commands, access rules, and deterministic scheduling."""

from copy import deepcopy
from hashlib import sha256
import json
import re
import secrets
import time
import uuid

from group_store import encode


VERSION = 1
ROLES = {"dispatcher": -1, "observer": 0, "participant": 1, "moderator": 2, "owner": 3, "admin": 4}
TERMINAL = {"resolved", "cancelled"}
PUSH_MODES = {"codex-queue", "antigravity-send", "cursor-resume"}
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}\Z")
HASH = re.compile("[0-9a-f]{64}\\Z")
OPS = {}


class GroupError(Exception):
    def __init__(self, code, message, **details):
        super().__init__(message)
        self.code = code
        self.details = details

    def response(self):
        return {"ok": False, "code": self.code, "message": str(self),
                "retryable": self.code in {"revision_conflict", "busy", "grant_expired"}, **self.details}


def require(condition, code, message, **details):
    if not condition:
        raise GroupError(code, message, **details)


def digest(text):
    return sha256(text.encode("utf-8")).hexdigest()


def uid():
    return uuid.uuid4().hex


def operation(name, role="observer", fields="", *, room=True, read=False, states=None, reason=False):
    """Register validation metadata and one implementation for every caller."""
    spec = {field.rstrip("?"): {"type": kind, "required": not field.endswith("?")}
            for entry in fields.split() for field, kind in [entry.split(":")]}
    if reason:
        spec["reason"] = {"type": "text", "required": True}

    def register(handler):
        OPS[name] = (handler, {"role": role, "fields": spec, "room": room, "read_only": read,
                               "states": states, "description": handler.__doc__ or name})
        return handler
    return register


def valid(value, kind):
    if kind == "id":
        return isinstance(value, str) and bool(IDENTIFIER.fullmatch(value))
    if kind == "text":
        return isinstance(value, str) and 0 < len(value) <= 16000 and bool(value.strip())
    if kind == "int":
        return type(value) is int and 0 <= value <= 2**53 - 1
    if kind == "bool":
        return type(value) is bool
    if kind == "ids":
        return (isinstance(value, list) and len(value) <= 64
                and all(valid(item, "id") for item in value) and len(set(value)) == len(value))
    return isinstance(value, dict)


def describe():
    return {"ok": True, "version": VERSION, "operations": {name: spec for name, (_, spec) in OPS.items()},
            "envelope": {"room": "room ID for room-scoped commands",
                         "request_id": "required for mutations; reuse with the same input on retry",
                         "expected_revision": "revision of the room observed before a moderation action",
                         "input": "operation fields"}}


def active(actor, now):
    return bool(actor and not actor.get("revoked") and actor.get("expires", now + 1) > now)


def actor_active(tx, actor, now):
    while active(actor, now):
        parent = actor.get("issuer")
        if not parent:
            return True
        actor = tx.actor(parent)
    return False


def bootstrap(store, actor):
    require(valid(actor, "id"), "invalid_input", "Actor identifier is invalid")
    token = secrets.token_urlsafe(32)
    store.initialize()
    with store.transaction() as tx:
        require(not tx.actor_list(), "forbidden", "An installation administrator already exists")
        tx.bind({"id": actor, "role": "admin", "workflow": "*", "machine": "local"}, digest(token))
    return {"ok": True, "actor": actor, "token": token}


def role_for(actor, room):
    if actor["role"] == "admin":
        return "admin"
    if actor["workflow"] not in ("*", room["workflow"]):
        return None
    member = room["members"].get(actor["id"], {})
    if member.get("status") != "joined":
        return None
    return actor["role"] if actor["role"] != "owner" or room["owner"] == actor["id"] else "moderator"


def visible_since(room, actor):
    if actor["role"] == "admin":
        return 0
    member = room["members"].get(actor["id"], {})
    return member.get("history_from", member.get("joined", 2**53 - 1))


def wake_access(room, wake, actor):
    member = room["members"].get(actor["id"], {})
    if wake["kind"] == "invitation":
        return member.get("status") == "invited"
    if wake["kind"] == "result":
        return room["creator"] == actor["id"]
    if wake["kind"] == "escalation":
        return room["escalations"].get(wake["obligation"], {}).get("target") == actor["id"]
    if not role_for(actor, room) or member.get("muted") or wake["seq"] < visible_since(room, actor):
        return False
    for collection in ("questions", "tasks", "decisions", "reviews"):
        subject = room[collection].get(wake["obligation"])
        if subject:
            return subject["seq"] >= visible_since(room, actor)
    return False


class Command:
    def __init__(self, tx, actor, now, request=None):
        self.tx = tx
        self.actor = actor
        self.me = actor["id"]
        self.now = now
        self.request = request or {}
        self.room = None

    def emit(self, kind, **data):
        room = self.room
        room["revision"] += 1
        event = {"id": uid(), "seq": room["revision"], "type": kind, "room": room["id"],
                 "actor": self.me, "at": self.now, "request_id": self.request.get("request_id"),
                 "policy_revision": room["policy_revision"], "data": data}
        self.tx.append(room["id"], event)
        return event

    def new(self, collection, **fields):
        item = {"id": uid(), "seq": self.room["revision"] + 1, **fields}
        self.room[collection][item["id"]] = item
        return item

    def item(self, collection, key):
        item = self.room[collection].get(key)
        require(item and item.get("seq", 0) >= self.history_start(), "unavailable", "Item unavailable")
        return item

    def history_start(self):
        return visible_since(self.room, self.actor)

    def auth(self, spec, name, check_state=True):
        role = self.actor["role"]
        if self.room:
            role = role_for(self.actor, self.room)
            if name in {"member.accept", "member.decline", "member.join"}:
                require(self.room["members"].get(self.me, {}).get("status") in {"invited", "joined"},
                        "unavailable", "Invitation unavailable")
                role = self.actor["role"]
            require(role is not None, "unavailable", "Room unavailable")
        require(ROLES[role] >= ROLES[spec["role"]], "forbidden", "Action is outside the actor's grant")
        if check_state and spec["states"] and self.room:
            require(self.room["status"] in spec["states"], "blocked", "Room state does not allow this action")
        if self.room and self.room["members"].get(self.me, {}).get("muted"):
            require(not (name in {"post.add", "topic.open", "question.ask", "question.answer",
                                  "floor.request", "floor.accept", "floor.reply", "review.submit"}),
                    "forbidden", "Actor is muted")

    def eligible(self, actor_id, minimum="participant", seq=0):
        actor = self.tx.actor(actor_id)
        if not actor_active(self.tx, actor, self.now):
            return False
        member = self.room["members"].get(actor_id, {})
        return (member.get("status") == "joined" and not member.get("muted")
                and member.get("history_from", member.get("joined", 0)) <= seq
                and ROLES.get(role_for(actor, self.room), -1) >= ROLES[minimum])

    def activation(self, actor_id, kind, item, due, **details):
        room = self.room
        used = room["activations_used"]
        limit = room["policy"]["activations"] - (kind != "escalation")
        if (kind != "result" and used >= limit) or room["status"] == "paused" or self.tx.settings().get("suspended"):
            return None
        actor = self.tx.actor(actor_id)
        if not actor_active(self.tx, actor, self.now):
            return None
        if kind in {"work", "review", "verify"} and self.parallel_used() >= room["policy"]["parallel"]:
            return None
        if kind != "result":
            ceiling = 256 if kind == "escalation" else 255
            if self.tx.wake_count(room["workflow"], self.now - 3600) >= ceiling:
                return None
        activation = self.new("activations", actor=actor_id, kind=kind, obligation=item, due=due, created=self.now,
                              room=room["id"], acknowledged=False, delivery="pending", **details)
        if kind != "result":
            room["activations_used"] += 1
            self.tx.reserve_wake(activation["id"], room["workflow"], self.now)
        self.emit("activation.queued", activation=activation["id"], recipient=actor_id,
                  cause=kind, obligation=item, due=due)
        return activation

    def parallel_used(self):
        queued = sum(wake["kind"] in {"work", "review", "verify"} and not wake["acknowledged"]
                     and wake["due"] > self.now for wake in self.room["activations"].values())
        running = sum(task["status"] in {"claimed", "started"} for task in self.room["tasks"].values())
        return queued + running

    def expire_activation(self, activation_id):
        wake = self.room["activations"].get(activation_id)
        if wake:
            wake["acknowledged"] = True

    def current_actor_work(self, actor_id):
        actor = self.tx.actor(actor_id)
        address = actor.get("address") or actor_id
        for candidate in self.tx.rooms():
            room = self.room if candidate["id"] == self.room["id"] else candidate
            for turn in room["floors"].values():
                peer = self.tx.actor(turn["actor"])
                if peer and (peer.get("address") or peer["id"]) == address and turn["expires"] > self.now:
                    return True
        return False

    def clear_floor(self, topic, reason, exclude=False):
        turn = self.room["floors"].pop(topic, None)
        if not turn:
            return
        self.expire_activation(turn["activation"])
        q = self.room["questions"].get(turn["obligation"])
        if q and exclude:
            q["attempted"].append(turn["actor"])
        self.emit("floor.released", topic=topic, turn=turn["id"], actor_id=turn["actor"], reason=reason)

    def grant_floor(self, topic, actor_id, q, reason):
        offer = max(self.now + 120, self.tx.actor(actor_id).get("next_checkpoint", 0))
        expires = min(offer, q["deadline"], self.room["deadline"])
        if expires <= self.now:
            return None
        turn = {"id": uid(), "generation": self.room["revision"] + 1, "actor": actor_id, "topic": topic,
                "obligation": q["id"], "expires": expires, "accepted": False, "seq": q["seq"], "reason": reason}
        wake = self.activation(actor_id, "floor", q["id"], expires, turn=turn["id"],
                               generation=turn["generation"], topic=topic, reason=reason)
        if wake is None:
            return None
        turn["activation"] = wake["id"]
        self.room["floors"][topic] = turn
        self.emit("floor.assigned", topic=topic, turn=turn["id"], generation=turn["generation"],
                  actor_id=actor_id, obligation=q["id"], reason=reason)
        return turn

    def find_turn(self, turn, generation):
        for data in self.room["floors"].values():
            if (data["id"] == turn and data["generation"] == generation and data["actor"] == self.me
                    and data["expires"] > self.now):
                return data
        raise GroupError("grant_expired", "Turn is unavailable or expired", recovery="queue.get")

    def schedule(self):
        from group_work import advance_work

        room = self.room
        if self.tx.settings().get("suspended"):
            return
        if room["status"] not in ("open", "blocked"):
            room["due"] = None
            return
        for topic, turn in list(room["floors"].items()):
            if turn["expires"] <= self.now or not self.eligible(turn["actor"], seq=turn["seq"]):
                self.clear_floor(topic, "expired or ineligible", exclude=True)
        advance_work(self)
        if room["status"] in TERMINAL:
            room["due"] = None
            return
        if self.now >= room["deadline"]:
            if not room["deadline_hit"]:
                room["deadline_hit"] = True
                room["status"] = "blocked"
                self.emit("room.deadline_reached", deadline=room["deadline"])
                self.escalate("room-deadline", "The room deadline elapsed", room["owner"])
            due_escalations = [item["deadline"] for item in room["escalations"].values()
                               if item["status"] != "resolved" and not item.get("exhausted")]
            room["due"] = min(due_escalations, default=None)
            return
        def priority(q):
            fairness = room.get("priority_run", {}).get(q["topic"], 0) >= 3
            urgent = bool(q["to"]) and q["deadline"] <= self.now + 120
            band = 0 if urgent else 1 if fairness and not q["to"] else 2 if q["to"] else 3 if q["nominations"] else 4
            return band, q["deadline"], q["seq"]

        for q in sorted(room["questions"].values(), key=priority):
            if q["status"] != "open":
                continue
            if q["deadline"] <= self.now:
                q["status"] = "blocked"
                self.emit("question.blocked", obligation=q["id"], reason="response deadline elapsed")
                self.escalate(q["id"], "Question needs disposition", room["owner"])
                continue
            if room["status"] != "open" or q["topic"] in room["floors"]:
                continue
            asked = q.get("reassigned") or [*q["to"], *q.get("substitutes", [])]
            nominations = q.get("nominations", [])
            candidates = asked or [*nominations, *room["members"]]
            if q.get("role") and not asked:
                candidates = [i for i in candidates if i in nominations or
                              q["role"] in (self.tx.actor(i) or {}).get("capabilities", [])]
            candidates = list(dict.fromkeys([*candidates, *([room["owner"]] if not asked else [])]))
            excluded = set(q["attempted"]) | {reply["actor"] for reply in q["answers"]}
            if len(q["attempted"]) >= len(asked or ["initial"]) + room["policy"]["substitutes"]:
                q["status"] = "blocked"
                self.emit("question.blocked", obligation=q["id"], reason="substitute budget exhausted")
                self.escalate(q["id"], "Question has no remaining automatic substitutes", room["owner"])
                continue
            for actor_id in candidates:
                if (actor_id not in excluded and (actor_id != q["author"] or bool(asked))
                        and self.eligible(actor_id, seq=q["seq"])
                        and self.tx.actor(actor_id).get("available", True)
                        and self.tx.actor(actor_id).get("next_checkpoint", 0) < q["deadline"]
                        and not self.current_actor_work(actor_id)):
                    if self.grant_floor(q["topic"], actor_id, q, "directed question" if asked else "open question"):
                        runs = room.setdefault("priority_run", {})
                        runs[q["topic"]] = runs.get(q["topic"], 0) + 1 if q["to"] else 0
                        break
        wake_times = [room["deadline"]]
        wake_times.extend(turn["expires"] for turn in room["floors"].values())
        wake_times.extend(q["deadline"] for q in room["questions"].values() if q["status"] == "open")
        wake_times.extend(item["deadline"] for item in room["reviews"].values() if item["status"] == "open")
        wake_times.extend(item["deadline"] for item in room["decisions"].values() if item["status"] == "open")
        wake_times.extend(item["expires"] for item in room["tasks"].values() if item.get("expires"))
        wake_times.extend(item["deadline"] for item in room["escalations"].values()
                          if item["status"] != "resolved" and not item.get("exhausted"))
        # A session may become free after activity in another room.
        if any(q["status"] == "open" and q["topic"] not in room["floors"] for q in room["questions"].values()):
            wake_times.append(self.now + 5)
        room["due"] = min(wake_times)

    def escalate(self, key, question, target):
        room = self.room
        if key in room["escalations"]:
            return room["escalations"][key]
        owner = self.tx.actor(target)
        if not actor_active(self.tx, owner, self.now):
            target = room.get("fallback") or room.get("authority") or target
        item = {"id": key, "target": target, "question": question, "status": "open",
                "seq": room["revision"] + 1, "visited": [target], "deadline": self.now + 900}
        room["escalations"][key] = item
        self.emit("escalation.raised", escalation=key, target=target, question=question)
        self.activation(target, "escalation", key, item["deadline"])
        return item

    def visible_state(self, snapshot=None):
        room = deepcopy(snapshot or self.room)
        floor = self.history_start()
        for collection in ("questions", "tasks", "effects", "reviews", "decisions", "escalations", "floors"):
            room[collection] = {key: item for key, item in room[collection].items() if item["seq"] >= floor}
        room["topics"] = {key: topic for key, topic in room["topics"].items()
                          if key == "main" or topic["seq"] >= floor}
        for review in room["reviews"].values():
            if review["status"] == "open":
                review["submissions"] = {actor: {"submitted": True} for actor in review["submissions"]}
        if room.get("resolution") and room["resolution"]["seq"] < floor:
            room["resolution"] = None
        room["activations"] = {key: public_wake(value) for key, value in room["activations"].items()
                               if value["actor"] == self.me and wake_access(self.room, value, self.actor)}
        room["members"] = {key: {k: v for k, v in member.items() if k != "briefing" or key == self.me}
                           for key, member in room["members"].items()}
        room["pose"] = ("waiting" if room["status"] == "open" and not room["floors"] and
                        any(q["status"] == "open" for q in room["questions"].values()) else room["status"])
        return room

    def events(self, after=0, through=None, limit=100):
        room = self.room
        ceiling = room["revision"] if through is None else min(through, room["revision"])
        start = max(after, self.history_start() - 1)
        events = self.tx.events(room["id"], start, ceiling, min(200, max(1, limit)))
        return {"events": events, "cursor": events[-1]["seq"] if events else max(after, ceiling),
                "through": ceiling}


def execute(store, token, name, request, clock=time.time):
    if name == "describe":
        return describe()
    require(name in OPS, "invalid_operation", "Unknown operation", recovery="describe")
    require(isinstance(request, dict), "invalid_input", "Expected a JSON command object")
    require(request.get("version", VERSION) == VERSION, "unsupported_version", "Use protocol version 1")
    require(isinstance(token, str) and 32 <= len(token) <= 128, "forbidden", "Actor credential required")
    handler, spec = OPS[name]
    fields = request.get("input", {})
    require(isinstance(fields, dict) and fields.keys() <= spec["fields"].keys(),
            "invalid_input", "Unexpected input fields", recovery="describe")
    for field, rule in spec["fields"].items():
        require((field not in fields and not rule["required"]) or
                (field in fields and valid(fields[field], rule["type"])),
                "invalid_input", f"Invalid or missing {field}", recovery="describe")
    request_id = request.get("request_id")
    revision = request.get("expected_revision")
    require(revision is None or valid(revision, "int"), "invalid_input", "Invalid expected revision")
    require(spec["read_only"] or valid(request_id, "id"), "invalid_input", "Mutation needs a request_id")
    payload_hash = digest(encode([name, request.get("room"), revision, fields]))
    with store.transaction(write=not spec["read_only"]) as tx:
        now = int(clock())
        actor = tx.authenticate(digest(token))
        require(actor_active(tx, actor, now), "forbidden", "Invalid or expired actor credential")
        cmd = Command(tx, actor, now, request)
        if spec["room"]:
            room_id = request.get("room")
            require(valid(room_id, "id"), "invalid_input", "A room ID is required")
            cmd.room = tx.room(room_id)
            require(cmd.room is not None, "unavailable", "Room unavailable")
        cmd.auth(spec, name, check_state=False)
        if not spec["read_only"]:
            receipt = tx.receipt(actor["id"], request_id)
            if receipt:
                require(receipt["digest"] == payload_hash, "request_reused", "Request ID already used")
                prior = json.loads(receipt["data"])
                if name == "room.create":
                    require(role_for(actor, tx.room(prior["room"])), "unavailable", "Room unavailable")
                return prior
            if cmd.room and revision is not None:
                require(cmd.room["revision"] == revision, "revision_conflict", "Room changed",
                        revision=cmd.room["revision"], recovery="room.get")
        cmd.auth(spec, name)
        response = {"ok": True, **handler(cmd, **fields)}
        if cmd.room and not spec["read_only"]:
            cmd.schedule()
            tx.save_room(cmd.room)
            response.update(room=cmd.room["id"], revision=cmd.room["revision"], cursor=cmd.room["revision"])
        if not spec["read_only"] and not (name == "delivery.claim" and response["claim"] is None):
            tx.save_receipt(actor["id"], request_id, payload_hash, response)
        return response


def tick(store, clock=time.time):
    with store.transaction() as tx:
        if tx.settings().get("suspended"):
            return 0
        now = int(clock())
        rooms = list(tx.rooms(due=now))
        for room in rooms:
            cmd = Command(tx, {"id": "mailbox", "role": "admin"}, now)
            cmd.room = room
            cmd.schedule()
            tx.save_room(room)
        return len(rooms)


def public_wake(wake):
    return {key: value for key, value in wake.items() if key not in {"claim", "dispatcher"}}
