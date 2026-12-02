"""Room lifecycle, identity, membership, conversation, and floor commands."""

import json

from groups import (HASH, OPS, ROLES, TERMINAL, GroupError, active, actor_active,
                    operation, public_wake, require, role_for, uid, valid, wake_access)


OPEN = ("open",)
ACTIVE = ("open", "blocked", "paused")
DEFAULT_POLICY = {"activations": 32, "duration": 3600, "substitutes": 2, "parallel": 4}


@operation("actor.bind", "owner", "actor:id role:id workflow:text credential_hash:id machine?:id address?:id expires?:int", room=False)
@operation("mandate.issue", "owner", "actor:id role:id workflow:text credential_hash:id machine?:id address?:id expires?:int", room=False)
def bind(cmd, actor, role, workflow, credential_hash, machine=None, address=None, expires=None):
    """Create a scoped identity from a launcher-generated credential hash."""
    issuer = cmd.actor
    require(HASH.fullmatch(credential_hash), "invalid_input", "Use a SHA-256 credential hash")
    require(actor != "mailbox" and not cmd.tx.actor(actor) and not cmd.tx.authenticate(credential_hash),
            "conflict", "Actor or credential already exists")
    require(role in ROLES and role != "admin", "invalid_input", "Unsupported delegated role")
    require(valid(workflow, "id") or (issuer["role"] == "admin" and role == "dispatcher" and workflow == "*"),
            "invalid_input", "Invalid workflow scope")
    require(issuer["role"] == "admin" or (role != "dispatcher" and address is None),
            "forbidden", "Native session and dispatcher bindings need installation authority")
    require(issuer["role"] == "admin" or (workflow == issuer["workflow"] and
                                         ROLES[role] < ROLES[issuer["role"]] and
                                         machine in (None, issuer["machine"])),
            "forbidden", "Grant exceeds the issuer's scope")
    if "expires" in issuer:
        expires = min(expires or issuer["expires"], issuer["expires"])
    require(expires is None or expires > cmd.now, "invalid_input", "Grant expiry must be in the future")
    machine = machine or issuer["machine"]
    if address:
        local_address = address.split("/")
        if machine == "local":
            tool, separator, session = address.partition(":")
            correct = bool(separator and valid(tool, "id") and valid(session, "id") and "/" not in address)
        else:
            correct = len(local_address) == 3 and local_address[0] == machine and all(
                valid(segment, "id") and ":" not in segment for segment in local_address)
        require(correct, "invalid_input", "Native address does not belong to the bound machine")
        require(not any(a.get("address") == address and active(a, cmd.now) for a in cmd.tx.actor_list()),
                "conflict", "Native session already has an active group actor")
    entry = {"id": actor, "issuer": cmd.me, "role": role, "workflow": workflow, "machine": machine,
             "address": address, "capabilities": [], "available": True, "invites": "manual"}
    if expires is not None:
        entry["expires"] = expires
    cmd.tx.bind(entry, credential_hash)
    return {"actor": entry}


@operation("actor.revoke", "owner", "actor_id:id", room=False, reason=True)
@operation("mandate.revoke", "owner", "actor_id:id", room=False, reason=True)
def revoke(cmd, actor_id, reason):
    actor = cmd.tx.actor(actor_id)
    require(actor and actor.get("issuer") and
            (cmd.actor["role"] == "admin" or actor.get("issuer") == cmd.me),
            "unavailable", "Actor unavailable")
    actor.update(revoked=True, revoked_by=cmd.me, revoked_at=cmd.now, reason=reason)
    cmd.tx.save_actor(actor)
    for room in cmd.tx.rooms():
        if room["status"] in TERMINAL or actor_id not in room["members"]:
            continue
        cmd.room = room
        cmd.emit("actor.revoked", actor_id=actor_id, reason=reason)
        cmd.schedule()
        cmd.tx.save_room(room)
    cmd.room = None
    return {"actor": actor_id}


@operation("mandate.get", fields="actor_id?:id", room=False, read=True)
def scope(cmd, actor_id=None):
    actor = cmd.tx.actor(actor_id) if actor_id else cmd.actor
    require(actor and (actor["id"] == cmd.me or actor.get("issuer") == cmd.me or cmd.actor["role"] == "admin"),
            "unavailable", "Mandate unavailable")
    return {"mandate": actor}


@operation("actor.rotate", fields="credential_hash:id", room=False)
def rotate(cmd, credential_hash):
    require(HASH.fullmatch(credential_hash) and not cmd.tx.authenticate(credential_hash),
            "invalid_input", "Supply a new SHA-256 credential hash")
    cmd.tx.sql("UPDATE mb_group_actors SET digest=? WHERE id=?", credential_hash, cmd.me)
    return {"actor": cmd.me}


@operation("directory.advertise", "participant",
           "capabilities?:ids label?:text available?:bool invites?:id next_checkpoint?:int delivery?:id", room=False)
def advertise(cmd, **fields):
    require(fields.get("invites", "manual") in {"manual", "auto", "decline"},
            "invalid_input", "Invitation preference must be manual, auto, or decline")
    require(fields.get("delivery", "pull") in {"pull", "self", "codex-queue", "antigravity-send", "cursor-resume"},
            "invalid_input", "Unknown delivery mode")
    delivery = fields.get("delivery")
    if delivery and delivery not in ("self", "pull"):
        address = cmd.actor.get("address") or ""
        tool = address.split("/")[1] if "/" in address else address.partition(":")[0]
        require(tool == delivery.split("-")[0], "invalid_input", "Delivery mode needs a bound native session")
    cmd.actor.update(fields)
    cmd.tx.save_actor(cmd.actor)
    for room in cmd.tx.rooms():
        if room["status"] in ("open", "blocked") and cmd.me in room["members"]:
            cmd.room = room
            cmd.schedule()
            cmd.tx.save_room(room)
    cmd.room = None
    return {"actor": cmd.me}


@operation("directory.search", fields="workflow?:id capability?:id", room=False, read=True)
def directory(cmd, workflow=None, capability=None):
    scope = workflow or cmd.actor["workflow"]
    require(cmd.actor["role"] == "admin" or scope == cmd.actor["workflow"], "forbidden", "Workflow unavailable")
    return {"actors": [
        {key: actor[key] for key in ("id", "role", "label", "capabilities", "available", "next_checkpoint", "delivery")
         if key in actor}
        for actor in cmd.tx.actor_list() if actor_active(cmd.tx, actor, cmd.now)
        and (scope == "*" or actor["workflow"] == scope)
        and (capability is None or capability in actor.get("capabilities", []))]}


def summary(room):
    return {key: room[key] for key in ("id", "workflow", "objective", "status", "owner", "creator",
                                       "revision", "deadline", "correlation_key")}


@operation("room.list", fields="workflow?:id state?:id", room=False, read=True)
def room_list(cmd, workflow=None, state=None):
    rooms = []
    for room in cmd.tx.rooms():
        is_invited = room["members"].get(cmd.me, {}).get("status") == "invited"
        if role_for(cmd.actor, room) or is_invited:
            if workflow in (None, room["workflow"]) and state in (None, room["status"]):
                rooms.append({**summary(room), "invited": is_invited})
    return {"rooms": rooms}


@operation("room.find", fields="workflow:id correlation_key:id", room=False, read=True)
def room_find(cmd, workflow, correlation_key):
    room = cmd.tx.find_room(workflow, correlation_key)
    require(room and role_for(cmd.actor, room), "unavailable", "Room unavailable")
    return {"room": room["id"], "state": summary(room)}


def completion_rule(value):
    require(value.keys() <= {"type", "auto", "require_verification", "required"}
            and value.get("type") in ("question", "decision", "deliverable")
            and all(type(value.get(k, True)) is bool for k in ("auto", "require_verification"))
            and valid(value.get("required", []), "ids"), "invalid_input", "Invalid completion rule")
    return {"auto": False, "require_verification": True, "required": [], **value}


def policy_fields(value):
    require(value.keys() <= DEFAULT_POLICY.keys() and all(valid(i, "int") for i in value.values()),
            "invalid_input", "Invalid policy fields")
    for key, lower, upper in (("activations", 2, 256), ("duration", 60, 86400),
                              ("substitutes", 0, 8), ("parallel", 1, 16)):
        if key in value:
            require(lower <= value[key] <= upper, "invalid_input", f"{key} must be {lower}–{upper}")
    return value


@operation("room.create", "participant",
           "workflow:id correlation_key:id objective:text completion:object invite?:ids invite_roles?:ids "
           "owner?:id fallback?:id authority?:id policy?:object briefing?:text", room=False)
def create(cmd, workflow, correlation_key, objective, completion, invite=(), invite_roles=(),
           owner=None, fallback=None, authority=None, policy=None, briefing=None):
    require(cmd.actor["workflow"] in (workflow, "*"), "forbidden", "Workflow outside the actor's grant")
    existing = cmd.tx.find_room(workflow, correlation_key)
    if existing:
        require(role_for(cmd.actor, existing), "unavailable", "Room unavailable")
        return {"room": existing["id"], "revision": existing["revision"], "existing": True}
    require(not cmd.tx.settings().get("suspended"), "blocked", "Group scheduling is suspended")
    rule = completion_rule(completion)
    require(not rule["required"], "invalid_input", "Add specific required item IDs after creating the room")
    owner = owner or cmd.me
    active_rooms = sum(room["workflow"] == workflow and room["status"] not in TERMINAL for room in cmd.tx.rooms())
    require(active_rooms < 32, "budget_exhausted", "Workflow has too many active rooms")
    cfg = {**DEFAULT_POLICY, **policy_fields(policy or {})}
    if cmd.actor["role"] != "admin":
        require(all(cfg[key] <= DEFAULT_POLICY[key] for key in cfg), "forbidden", "Policy exceeds workflow limits")
    for target in filter(None, (owner, fallback, authority)):
        actor = cmd.tx.actor(target)
        require(actor_active(cmd.tx, actor, cmd.now) and actor["workflow"] in ("*", workflow),
                "unavailable", "A named authority is unavailable")
    if owner != cmd.me or fallback:
        for target in dict.fromkeys(filter(None, (owner if owner != cmd.me else None, fallback))):
            require(ROLES[cmd.tx.actor(target)["role"]] >= ROLES["moderator"],
                    "forbidden", "The named owner or deputy needs a moderation grant")
    room = {"id": uid(), "workflow": workflow, "correlation_key": correlation_key, "objective": objective,
            "owner": owner, "creator": cmd.me, "fallback": fallback, "authority": authority,
            "status": "open", "policy": cfg, "policy_revision": 1, "revision": 0, "activations_used": 0,
            "created": cmd.now, "deadline": cmd.now + cfg["duration"], "deadline_hit": False,
            "members": {cmd.me: {"status": "joined", "joined": 0}}, "resolution": None,
            "resolution_revision": 0, "completion": rule, "topics": {"main": {"title": "Main", "status": "open"}}}
    room.update({name: {} for name in ("questions", "floors", "tasks", "effects", "reviews",
                                       "decisions", "escalations", "activations")})
    cmd.room = room
    cmd.tx.insert_room(room)
    cmd.emit("room.created", objective=objective, owner=owner, workflow=workflow, completion=rule)
    targets = list(invite)
    if invite_roles:
        targets.extend(a["id"] for a in cmd.tx.actor_list() if actor_active(cmd.tx, a, cmd.now)
                       and a["workflow"] == workflow and set(invite_roles) & set(a.get("capabilities", [])))
    targets.extend(filter(None, (owner, fallback)))
    add_members(cmd, list(dict.fromkeys(targets)), briefing=briefing)
    return {"owner": owner, "existing": False}


def add_members(cmd, actors, briefing=None, reason=None):
    room = cmd.room
    require(len(set(room["members"]) | set(actors)) <= 64, "invalid_input", "Room membership limit reached")
    for actor_id in actors:
        peer = cmd.tx.actor(actor_id)
        require(actor_active(cmd.tx, peer, cmd.now) and peer["role"] != "dispatcher"
                and peer["workflow"] in (room["workflow"], "*"),
                "unavailable", "Invitee unavailable")
        if room["members"].get(actor_id, {}).get("status") in {"joined", "invited"}:
            continue
        preference = peer.get("invites", "manual")
        status = {"auto": "joined", "manual": "invited", "decline": "declined"}[preference]
        member = {"status": status, "briefing": briefing}
        if status == "joined":
            member["joined"] = room["revision"] + 1
        room["members"][actor_id] = member
        cmd.emit("member." + status, actor_id=actor_id, reason=reason)
        if status == "invited":
            cmd.activation(actor_id, "invitation", actor_id, room["deadline"])


@operation("member.invite", "moderator", "actors:ids briefing?:text", states=OPEN, reason=True)
def invite(cmd, actors, reason, briefing=None):
    add_members(cmd, actors, briefing, reason)
    return {"invited": actors}


@operation("member.join", states=OPEN)
@operation("member.accept", states=OPEN)
def accept(cmd):
    member = cmd.room["members"][cmd.me]
    if member["status"] != "joined":
        member.update(status="joined", joined=cmd.room["revision"] + 1)
        cmd.emit("member.joined", actor_id=cmd.me)
    for wake in cmd.room["activations"].values():
        if wake["actor"] == cmd.me and wake["kind"] == "invitation":
            cmd.expire_activation(wake["id"])
    return {"membership": member}


def set_membership(cmd, actor_id, status, reason=None):
    member = cmd.room["members"].get(actor_id)
    require(member and member["status"] in {"joined", "invited"}, "unavailable", "Membership unavailable")
    member["status"] = status
    for wake in cmd.room["activations"].values():
        if wake["actor"] == actor_id and wake["kind"] != "escalation":
            cmd.expire_activation(wake["id"])
    cmd.emit("member." + status, actor_id=actor_id, reason=reason)
    return {"actor_id": actor_id}


@operation("member.decline", states=ACTIVE)
def decline(cmd):
    require(cmd.room["members"][cmd.me]["status"] == "invited", "conflict", "Use member.leave after joining")
    return set_membership(cmd, cmd.me, "declined")


@operation("member.leave", states=ACTIVE)
def leave(cmd):
    return set_membership(cmd, cmd.me, "left")


@operation("member.remove", "moderator", "actor_id:id", states=ACTIVE, reason=True)
def remove(cmd, actor_id, reason):
    require(actor_id != cmd.room["owner"] or cmd.actor["role"] == "admin",
            "forbidden", "Transfer ownership before removing the owner")
    return set_membership(cmd, actor_id, "removed", reason)


def set_mute(cmd, actor_id, muted, reason):
    member = cmd.room["members"].get(actor_id)
    require(member and member["status"] == "joined", "unavailable", "Membership unavailable")
    member["muted"] = muted
    cmd.emit("member.muted" if muted else "member.unmuted", actor_id=actor_id, reason=reason)
    return {"actor_id": actor_id, "muted": muted}


@operation("member.mute", "moderator", "actor_id:id", states=ACTIVE, reason=True)
def mute(cmd, actor_id, reason):
    return set_mute(cmd, actor_id, True, reason)


@operation("member.unmute", "moderator", "actor_id:id", states=ACTIVE, reason=True)
def unmute(cmd, actor_id, reason):
    return set_mute(cmd, actor_id, False, reason)


@operation("history.grant", "owner", "actor_id:id from_seq:int", reason=True)
def grant_history(cmd, actor_id, from_seq, reason):
    member = cmd.room["members"].get(actor_id)
    require(member and member["status"] == "joined", "unavailable", "Membership unavailable")
    require(from_seq <= member["joined"], "invalid_input", "History starts before the join")
    member["history_from"] = from_seq
    cmd.emit("history.granted", actor_id=actor_id, from_seq=from_seq, reason=reason)
    return {"actor_id": actor_id}


@operation("history.revoke", "owner", "actor_id:id", reason=True)
def revoke_history(cmd, actor_id, reason):
    member = cmd.room["members"].get(actor_id)
    require(member and member["status"] == "joined", "unavailable", "Membership unavailable")
    member.pop("history_from", None)
    cmd.emit("history.revoked", actor_id=actor_id, reason=reason)
    return {"actor_id": actor_id}


@operation("room.get", fields="through?:int", read=True)
def room_get(cmd, through=None):
    if through is None or through >= cmd.room["revision"]:
        return {"state": cmd.visible_state()}
    snapshot = cmd.tx.snapshot(cmd.room["id"], through)
    require(snapshot and snapshot["revision"] >= cmd.history_start(),
            "unavailable", "No authorized committed snapshot at that sequence")
    return {"state": cmd.visible_state(snapshot), "snapshot": snapshot["revision"]}


@operation("policy.get", read=True)
def policy_get(cmd):
    return {"policy": cmd.room["policy"], "completion": cmd.room["completion"],
            "policy_revision": cmd.room["policy_revision"]}


@operation("actions.list", read=True)
def actions_list(cmd):
    actions = {}
    for name, (_, spec) in OPS.items():
        if not spec["room"]:
            continue
        try:
            cmd.auth(spec, name)
        except GroupError as error:
            actions[name] = {"allowed": False, "reason": str(error)}
        else:
            actions[name] = {"allowed": True}
    return {"actions": actions, "revision": cmd.room["revision"]}


@operation("events.watch", fields="after?:int through?:int limit?:int", read=True)
@operation("events.list", fields="after?:int through?:int limit?:int", read=True)
@operation("audit.export", fields="after?:int through?:int limit?:int", read=True)
def events(cmd, after=0, through=None, limit=100):
    return {"version": 1, "room": cmd.room["id"], **cmd.events(after, through, limit)}


@operation("audit.search", fields="text:text after?:int through?:int limit?:int", read=True)
def search(cmd, text, after=0, through=None, limit=100):
    page = cmd.events(after, through, limit)
    page["events"] = [event for event in page["events"]
                      if text.casefold() in json.dumps(event, ensure_ascii=False).casefold()]
    return page


@operation("audit.redact", "owner", "seq:int", reason=True)
def redact_post(cmd, seq, reason):
    check_parent(cmd, seq)
    entries = cmd.tx.events(cmd.room["id"], seq - 1, seq, 1)
    require(entries and entries[0]["type"] == "post.added" and not entries[0].get("redacted"),
            "unavailable", "Informational post unavailable")
    post = entries[0]
    post["data"].pop("body", None)
    post["redacted"] = True
    cmd.tx.update_event(cmd.room["id"], post)
    cmd.emit("audit.redacted", target_seq=seq, target_event=post["id"], reason=reason)
    return {"redacted": post["id"]}


@operation("cursor.checkpoint", fields="seq:int")
def checkpoint(cmd, seq):
    require(cmd.history_start() <= seq <= cmd.room["revision"], "unavailable", "Cursor unavailable")
    actor = cmd.room["members"].get(cmd.me)
    require(actor, "unavailable", "Room membership required")
    cursor = max(actor.get("checkpoint", 0), seq)
    if cursor != actor.get("checkpoint"):
        actor["checkpoint"] = cursor
        cmd.emit("cursor.checkpointed", cursor=cursor)
    return {"checkpoint": cursor}


@operation("subscription.set", fields="mode:id")
def subscribe(cmd, mode):
    require(mode in ("follow", "muted"), "invalid_input", "Use follow or muted")
    member = cmd.room["members"].get(cmd.me)
    require(member, "unavailable", "Room membership required")
    member["subscription"] = mode
    cmd.emit("subscription.changed", mode=mode)
    return {"subscription": mode}


@operation("context.get", fields="activation?:id after?:int", read=True)
def context(cmd, activation=None, after=0):
    wake = cmd.room["activations"].get(activation) if activation else None
    if activation:
        require(wake and wake["actor"] == cmd.me and wake_access(cmd.room, wake, cmd.actor),
                "unavailable", "Activation unavailable")
    return {"state": cmd.visible_state(), "activation": public_wake(wake) if wake else None,
            "briefing": cmd.room["members"].get(cmd.me, {}).get("briefing"),
            **cmd.events(after)}


@operation("activation.watch", fields="all?:bool", room=False, read=True)
@operation("activation.list", fields="all?:bool", room=False, read=True)
def activations(cmd, all=False):
    items = []
    for room in cmd.tx.rooms():
        member = room["members"].get(cmd.me, {})
        for wake in room["activations"].values():
            persistent = wake["kind"] in {"escalation", "result"}
            if (wake["actor"] != cmd.me or
                (not all and (wake["acknowledged"] or (not persistent and wake["due"] <= cmd.now)))):
                continue
            if wake_access(room, wake, cmd.actor):
                details = {"invitation": member.get("briefing") or room["objective"]} if wake["kind"] == "invitation" else {}
                if wake["kind"] == "escalation":
                    item = room["escalations"].get(wake["obligation"], {})
                    details = {"question": item.get("question")}
                    decision = room["decisions"].get(wake["obligation"], {})
                    if decision.get("reserved") == cmd.me:
                        details["decision"] = {key: decision[key] for key in ("id", "title", "options", "evidence")}
                if wake["kind"] == "result":
                    details = {"resolution": wake.get("result")}
                items.append({**public_wake(wake), **details})
    return {"activations": sorted(items, key=lambda a: (a["due"], a["id"]))}


@operation("activation.ack", fields="room_id:id activation:id", room=False)
def ack(cmd, room_id, activation):
    cmd.room = cmd.tx.room(room_id)
    wake = cmd.room["activations"].get(activation) if cmd.room else None
    require(wake and wake["actor"] == cmd.me and wake_access(cmd.room, wake, cmd.actor),
            "unavailable", "Activation unavailable")
    if not wake["acknowledged"]:
        cmd.expire_activation(activation)
        cmd.emit("activation.acknowledged", activation=activation)
    return {"activation": activation}


@operation("runtime.status", "admin", room=False, read=True)
def runtime_status(cmd):
    return {"settings": cmd.tx.settings()}


@operation("runtime.suspend", "admin", room=False, reason=True)
def suspend_runtime(cmd, reason):
    status = {"suspended": True, "reason": reason, "actor": cmd.me, "at": cmd.now}
    cmd.tx.save_settings(status)
    return {"settings": status}


@operation("runtime.resume", "admin", room=False, reason=True)
def resume_runtime(cmd, reason):
    status = {"suspended": False, "reason": reason, "actor": cmd.me, "at": cmd.now}
    cmd.tx.save_settings(status)
    for room in cmd.tx.rooms():
        if room["status"] not in ("open", "blocked"):
            continue
        cmd.room = room
        cmd.emit("runtime.resumed", reason=reason)
        cmd.schedule()
        cmd.tx.save_room(room)
    cmd.room = None
    return {"settings": status}


def topic_open(cmd, topic):
    entry = cmd.room["topics"].get(topic)
    require(entry and entry["status"] == "open" and (topic == "main" or entry["seq"] >= cmd.history_start()),
            "unavailable", "Topic unavailable")


@operation("topic.open", "participant", "title:text parent?:id", states=OPEN)
def open_topic(cmd, title, parent="main"):
    topic_open(cmd, parent)
    topic = uid()
    cmd.room["topics"][topic] = {"title": title, "parent": parent, "status": "open",
                                  "seq": cmd.room["revision"] + 1}
    cmd.emit("topic.opened", topic=topic, title=title, parent=parent)
    return {"topic": topic}


@operation("topic.link", "moderator", "topic:id target:id", states=ACTIVE, reason=True)
def link_topic(cmd, topic, target, reason):
    topics = cmd.visible_state()["topics"]
    require(topic in topics and target in topics and topic != target,
            "unavailable", "Topics unavailable")
    cmd.emit("topic.linked", topic=topic, target=target, reason=reason)
    return {"topic": topic, "target": target}


@operation("topic.conclude", "moderator", "topic:id summary:text", states=OPEN, reason=True)
def conclude_topic(cmd, topic, summary, reason):
    topic_open(cmd, topic)
    require(topic != "main" and not any(q["topic"] == topic and q["status"] not in ("accepted", "waived")
                                      for q in cmd.room["questions"].values()),
            "blocked", "Topic has unresolved questions or is the main topic")
    cmd.room["topics"][topic]["status"] = "concluded"
    cmd.emit("topic.concluded", topic=topic, summary=summary, reason=reason)
    return {"topic": topic}


def check_parent(cmd, parent):
    if parent is not None:
        require(cmd.history_start() <= parent <= cmd.room["revision"] and parent > 0,
                "unavailable", "Parent event unavailable")


@operation("post.add", "participant", "body:text topic?:id parent?:int evidence?:ids", states=OPEN)
def post(cmd, body, topic="main", parent=None, evidence=()):
    topic_open(cmd, topic)
    check_parent(cmd, parent)
    event = cmd.emit("post.added", body=body, topic=topic, parent=parent, evidence=list(evidence))
    return {"event": event["id"]}


@operation("question.ask", "participant",
           "body:text topic?:id parent?:int to?:ids substitutes?:ids role?:id responses?:int deadline?:int", states=OPEN)
def question(cmd, body, topic="main", parent=None, to=(), substitutes=(), role=None, responses=1, deadline=None):
    topic_open(cmd, topic)
    check_parent(cmd, parent)
    require(1 <= responses <= max(1, len(to)), "invalid_input", "Response count exceeds addressees")
    end = min(deadline or cmd.now + 1800, cmd.room["deadline"])
    require(end > cmd.now, "blocked", "Question deadline elapsed")
    require(len(substitutes) <= cmd.room["policy"]["substitutes"] and (not substitutes or bool(to)),
            "invalid_input", "Substitutes must accompany a directed question and fit the policy")
    require(all(cmd.eligible(peer, seq=cmd.room["revision"] + 1) for peer in (*to, *substitutes)),
            "unavailable", "An addressee is not an eligible participant")
    q = cmd.new("questions", author=cmd.me, body=body, topic=topic, to=list(to), substitutes=list(substitutes), role=role,
                required=responses, status="open", deadline=end, answers=[], attempted=[], nominations=[])
    event = cmd.emit("question.asked", obligation=q["id"], body=body, topic=topic, parent=parent,
                     to=list(to), substitutes=list(substitutes), required=responses, deadline=end)
    return {"event": event["id"], "obligation": q["id"]}


@operation("floor.request", "participant", "obligation:id", states=OPEN, reason=True)
def request_floor(cmd, obligation, reason):
    q = cmd.item("questions", obligation)
    require(q["status"] == "open", "blocked", "Question is not open")
    if cmd.me not in q["nominations"]:
        q["nominations"].append(cmd.me)
        cmd.emit("floor.requested", obligation=obligation, reason=reason)
    return {"obligation": obligation}


@operation("queue.get", read=True)
def queue(cmd):
    room = cmd.visible_state()
    return {"floors": room["floors"], "questions": room["questions"], "tasks": room["tasks"],
            "revision": room["revision"]}


@operation("queue.reorder", "moderator", "obligation:id actors:ids", states=OPEN, reason=True)
def reorder(cmd, obligation, actors, reason):
    q = cmd.item("questions", obligation)
    require(q["status"] == "open" and actors and all(cmd.eligible(a, seq=q["seq"]) for a in actors),
            "unavailable", "Question or eligible candidates unavailable")
    q["reassigned"] = actors
    cmd.emit("queue.reordered", obligation=obligation, actors=actors, reason=reason)
    return {"obligation": obligation}


@operation("floor.assign", "moderator", "topic:id actor_id:id obligation:id", states=OPEN, reason=True)
def assign(cmd, topic, actor_id, obligation, reason):
    q = cmd.item("questions", obligation)
    require(q["status"] == "open" and q["topic"] == topic and cmd.eligible(actor_id, seq=q["seq"])
            and not any(answer["actor"] == actor_id for answer in q["answers"]),
            "unavailable", "Speaker or question unavailable")
    cmd.clear_floor(topic, reason)
    require(not cmd.current_actor_work(actor_id), "busy", "Native session already holds a turn")
    result = cmd.grant_floor(topic, actor_id, q, reason)
    require(result, "budget_exhausted", "Cannot reserve another turn")
    return {"turn": result["id"], "generation": result["generation"]}


@operation("floor.revoke", "moderator", "topic:id", states=ACTIVE, reason=True)
def revoke_floor(cmd, topic, reason):
    cmd.clear_floor(topic, reason, exclude=True)
    return {"topic": topic}


@operation("floor.accept", "participant", "turn:id generation:int", states=OPEN)
def accept_floor(cmd, turn, generation):
    lease = cmd.find_turn(turn, generation)
    if not lease["accepted"]:
        lease["accepted"] = True
        renew_floor(cmd, turn, generation)
        cmd.emit("floor.accepted", turn=turn, generation=generation)
    return {"turn": turn, "expires": lease["expires"]}


@operation("floor.renew", "participant", "turn:id generation:int", states=OPEN)
def renew_floor(cmd, turn, generation):
    lease = cmd.find_turn(turn, generation)
    require(lease["accepted"], "blocked", "Accept the turn first")
    lease["expires"] = min(cmd.now + 600, cmd.room["deadline"],
                           cmd.room["questions"][lease["obligation"]]["deadline"])
    cmd.emit("floor.renewed", turn=turn, expires=lease["expires"])
    return {"turn": turn, "expires": lease["expires"]}


@operation("floor.pass", "participant", "turn:id generation:int referral?:id", states=ACTIVE, reason=True)
def pass_floor(cmd, turn, generation, reason, referral=None):
    lease = cmd.find_turn(turn, generation)
    q = cmd.room["questions"][lease["obligation"]]
    if referral:
        require(cmd.eligible(referral, seq=q["seq"]), "unavailable", "Referral unavailable")
        q["reassigned"] = list(dict.fromkeys([referral, *q.get("reassigned", q["to"])]))
    cmd.clear_floor(lease["topic"], reason, exclude=True)
    return {"turn": turn}


@operation("question.answer", "participant", "turn:id generation:int body:text", states=OPEN)
@operation("floor.reply", "participant", "turn:id generation:int body:text", states=OPEN)
def reply(cmd, turn, generation, body):
    lease = cmd.find_turn(turn, generation)
    require(lease["accepted"], "blocked", "Accept the turn first")
    q = cmd.room["questions"][lease["obligation"]]
    q["answers"].append({"actor": cmd.me, "body": body})
    if len(q["answers"]) >= q["required"]:
        q["status"] = "answered"
    event = cmd.emit("question.answered", obligation=q["id"], topic=q["topic"], turn=turn, body=body)
    cmd.clear_floor(lease["topic"], "answered")
    return {"event": event["id"], "obligation": q["id"]}


@operation("question.accept", "participant", "obligation:id", states=("open", "blocked"))
def accept_answer(cmd, obligation):
    q = cmd.item("questions", obligation)
    require(cmd.me in (q["author"], cmd.room["owner"]) or cmd.actor["role"] == "admin",
            "forbidden", "Requester or owner must accept")
    require(q["status"] == "answered", "blocked", "Question has no completed answer")
    q["status"] = "accepted"
    cmd.emit("question.accepted", obligation=obligation)
    return {"obligation": obligation}


@operation("room.pause", "moderator", states=("open", "blocked"), reason=True)
def pause(cmd, reason):
    from group_work import return_task

    cmd.room["paused_from"] = cmd.room["status"]
    cmd.room["status"] = "paused"
    for topic in list(cmd.room["floors"]):
        cmd.clear_floor(topic, reason)
    for task in cmd.room["tasks"].values():
        if task["status"] in ("claimed", "started"):
            return_task(cmd, task, reason, task["assignee"])
    cmd.emit("room.paused", reason=reason)
    return {"status": "paused"}


@operation("room.resume", "moderator", states=("paused",), reason=True)
def resume(cmd, reason):
    cmd.room["status"] = cmd.room.pop("paused_from")
    cmd.emit("room.resumed", reason=reason)
    return {"status": cmd.room["status"]}


@operation("owner.transfer", "moderator", "actor_id:id", states=ACTIVE, reason=True)
def transfer(cmd, actor_id, reason):
    require(cmd.eligible(actor_id, "moderator", seq=cmd.room["revision"]), "unavailable", "Successor unavailable")
    require(cmd.me in (cmd.room["owner"], cmd.room["fallback"]) or cmd.actor["role"] == "admin",
            "forbidden", "Ownership transfer needs the owner or deputy")
    previous = cmd.room["owner"]
    cmd.room["owner"] = actor_id
    cmd.emit("owner.transferred", actor_id=actor_id, previous=previous, reason=reason)
    return {"owner": actor_id}


@operation("policy.amend", "owner", "policy?:object completion?:object", states=ACTIVE, reason=True)
def amend(cmd, reason, policy=None, completion=None):
    policy = policy_fields(policy or {})
    room = cmd.room
    require(cmd.actor["role"] == "admin" or all(v <= DEFAULT_POLICY[k] for k, v in policy.items()),
            "forbidden", "Policy exceeds workflow limits")
    room["policy"].update(policy)
    if "duration" in policy:
        room["deadline"] = room["created"] + policy["duration"]
        if room["deadline"] > cmd.now:
            room["deadline_hit"] = False
            if room["status"] == "blocked":
                room["status"] = "open"
    if completion is not None:
        room["completion"] = completion_rule(completion)
        for collection in ("decisions", "reviews"):
            for entry in room[collection].values():
                if entry["status"] == "open":
                    entry["status"] = "superseded"
                    if "submissions" in entry:
                        entry["submissions"] = {}
    room["policy_revision"] += 1
    cmd.emit("policy.amended", reason=reason, policy=policy, completion=completion)
    return {"policy_revision": room["policy_revision"]}
