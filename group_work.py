"""Work, independent review, decisions, escalation, and room resolution."""

from groups import TERMINAL, actor_active, operation, require, role_for, uid
from group_rooms import ACTIVE, OPEN


WORKING = ("open", "blocked")
TASK_RUNNING = {"claimed", "started", "reconciling"}


def task_ready(cmd, task):
    return all(cmd.room["tasks"][key]["status"] in {"verified", "waived"} or
               (not cmd.room["completion"]["require_verification"] and
                cmd.room["tasks"][key]["status"] == "reported") for key in task["depends"])


def task_lease(cmd, task, generation, allow_expired=False):
    entry = cmd.item("tasks", task)
    require(entry["owner"] == cmd.me and entry["generation"] == generation and
            (allow_expired or (entry.get("expires") or 0) > cmd.now),
            "grant_expired", "Task lease unavailable", recovery="queue.get")
    return entry


def expire_object_wakes(cmd, item_id, kinds=None):
    for wake in cmd.room["activations"].values():
        if wake["obligation"] == item_id and (kinds is None or wake["kind"] in kinds):
            cmd.expire_activation(wake["id"])


def task_effects(cmd, task):
    return [effect for effect in cmd.room["effects"].values() if effect["task"] == task]


def has_effect(cmd, task, *states):
    return any(effect["status"] in states for effect in task_effects(cmd, task))


@operation("task.create", "participant", "title:text assignee?:id resources?:ids depends?:ids verifier?:id required?:bool",
           states=OPEN)
def create_task(cmd, title, assignee=None, resources=(), depends=(), verifier=None, required=True):
    for key in depends:
        cmd.item("tasks", key)
    for actor in filter(None, (assignee, verifier)):
        require(cmd.eligible(actor, seq=cmd.room["revision"] + 1), "unavailable", "Task actor unavailable")
    require(not verifier or verifier != assignee, "invalid_input", "Assignee and verifier must be different")
    resources = sorted(set(path.replace("\\", "/").strip("/").casefold() for path in resources))
    require(all(path and not set(path.split("/")) & {"", ".", ".."} for path in resources),
            "invalid_input", "Resources must be canonical workspace-relative identifiers")
    entry = cmd.new("tasks", title=title, assignee=assignee, verifier=verifier, resources=resources,
                    depends=list(depends), required=required, status="open", owner=None,
                    generation=0, expires=None, offered=False, offered_verify=False)
    cmd.emit("task.created", task=entry["id"], title=title, assignee=assignee, depends=list(depends),
             resources=resources, verifier=verifier, required=required)
    return {"task": entry["id"]}


def resources_conflict(a, b):
    return any(x == y or x.startswith(y + "/") or y.startswith(x + "/") for x in a for y in b)


@operation("task.claim", "participant", "task:id", states=OPEN)
def claim_task(cmd, task):
    entry = cmd.item("tasks", task)
    require(entry["status"] == "open" and entry["assignee"] in (None, cmd.me) and task_ready(cmd, entry),
            "blocked", "Task is unavailable, assigned elsewhere, or waiting on dependencies")
    for room in cmd.tx.rooms():
        if room["workflow"] != cmd.room["workflow"]:
            continue
        scope = cmd.room if room["id"] == cmd.room["id"] else room
        running = [item for item in scope["tasks"].values() if item["status"] in TASK_RUNNING]
        if scope is cmd.room:
            require(len(running) < cmd.room["policy"]["parallel"], "busy", "Room work capacity is full")
        for item in running:
            require(item["owner"] != cmd.me, "busy", "Actor already holds work")
            require(not resources_conflict(item["resources"], entry["resources"]),
                    "busy", "Declared resource already has an exclusive claim")
    entry.update(owner=cmd.me, status="claimed", expires=min(cmd.now + 600, cmd.room["deadline"]),
                 generation=entry["generation"] + 1)
    require(entry["expires"] > cmd.now, "blocked", "Room deadline elapsed")
    expire_object_wakes(cmd, task, {"work"})
    cmd.emit("task.claimed", task=task, actor_id=cmd.me, generation=entry["generation"], expires=entry["expires"])
    return {"task": task, "generation": entry["generation"], "expires": entry["expires"]}


@operation("task.start", "participant", "task:id generation:int", states=OPEN)
def start_task(cmd, task, generation):
    entry = task_lease(cmd, task, generation)
    require(entry["status"] in ("claimed", "started"), "blocked", "Task is not claimed")
    if entry["status"] != "started":
        entry["status"] = "started"
        cmd.emit("task.started", task=task, generation=generation)
    return {"task": task}


@operation("task.renew", "participant", "task:id generation:int", states=WORKING)
def renew_task(cmd, task, generation):
    entry = task_lease(cmd, task, generation)
    require(entry["status"] in ("claimed", "started"), "blocked", "Task is no longer active")
    entry["expires"] = min(cmd.now + 600, cmd.room["deadline"])
    cmd.emit("task.renewed", task=task, expires=entry["expires"])
    return {"task": task, "expires": entry["expires"]}


def return_task(cmd, entry, reason, assignee=None):
    if has_effect(cmd, entry["id"], "uncertain", "applied"):
        entry.update(status="reconciling", expires=None)
        cmd.emit("task.reconciling", task=entry["id"], reason=reason)
        cmd.escalate(entry["id"], "Reconcile uncertain effects and adopt verified work before retrying",
                     cmd.room["owner"])
    else:
        entry.update(status="open", expires=None, owner=None, assignee=assignee, offered=False,
                     generation=entry["generation"] + 1)
        cmd.emit("task.reassigned", task=entry["id"], reason=reason, assignee=assignee)


@operation("task.release", "participant", "task:id generation:int", states=ACTIVE, reason=True)
def release_task(cmd, task, generation, reason):
    entry = task_lease(cmd, task, generation)
    require(entry["status"] in ("claimed", "started"), "blocked", "Task is not active")
    return_task(cmd, entry, reason)
    return {"task": task, "status": entry["status"]}


@operation("task.reassign", "moderator", "task:id assignee?:id", states=ACTIVE, reason=True)
def reassign_task(cmd, task, reason, assignee=None):
    entry = cmd.item("tasks", task)
    require(entry["status"] in ("open", "claimed", "started", "reconciling"), "blocked", "Task has a result")
    require(not assignee or cmd.eligible(assignee, seq=entry["seq"]), "unavailable", "Assignee unavailable")
    expire_object_wakes(cmd, task, {"work"})
    return_task(cmd, entry, reason, assignee)
    return {"task": task, "status": entry["status"]}


@operation("effect.record", "participant", "task:id generation:int key_id:id intent:text", states=OPEN)
def record_effect(cmd, task, generation, key_id, intent):
    entry = task_lease(cmd, task, generation)
    require(entry["status"] == "started", "blocked", "Start the task before recording an effect")
    existing = cmd.room["effects"].get(key_id)
    if existing:
        require(existing["task"] == task and existing["status"] == "safe_to_retry"
                and existing["intent"] == intent, "conflict", "Operation key already exists")
        existing.update(generation=generation, actor=cmd.me, status="uncertain")
        cmd.emit("effect.retried", key_id=key_id, task=task, generation=generation)
        return {"effect": key_id}
    for room in cmd.tx.rooms():
        require(room["workflow"] != cmd.room["workflow"] or key_id not in room["effects"],
                "conflict", "Operation key already exists")
    effect = {"id": key_id, "seq": cmd.room["revision"] + 1, "task": task, "generation": generation,
              "actor": cmd.me, "intent": intent, "status": "uncertain"}
    cmd.room["effects"][key_id] = effect
    cmd.emit("effect.recorded", key_id=key_id, task=task, intent=intent, generation=generation)
    return {"effect": key_id}


@operation("effect.reconcile", "participant", "key_id:id disposition:id evidence:text")
def reconcile_effect(cmd, key_id, disposition, evidence):
    effect = cmd.item("effects", key_id)
    require(disposition in {"applied", "safe_to_retry", "failed"}, "invalid_input", "Unknown disposition")
    task = cmd.room["tasks"][effect["task"]]
    authorized = cmd.me == effect["actor"] and task.get("expires") and task["expires"] > cmd.now
    require(authorized or role_for(cmd.actor, cmd.room) in ("moderator", "owner", "admin"),
            "forbidden", "Reconciliation needs the active worker or a moderator")
    require(effect["status"] == "uncertain" or (effect["status"] == "failed" and disposition == "safe_to_retry"),
            "conflict", "Effect already has a disposition")
    effect.update(status=disposition, evidence=evidence, reconciled_by=cmd.me)
    cmd.emit("effect.reconciled", key_id=key_id, task=task["id"], disposition=disposition, evidence=evidence)
    if task["status"] == "reconciling" and not has_effect(cmd, task["id"], "uncertain", "applied"):
        if cmd.room["status"] not in TERMINAL:
            return_task(cmd, task, "Effect reconciliation completed")
        else:
            task["status"] = "cancelled"
        close_escalation(cmd, task["id"], "Effects reconciled")
    return {"effect": key_id, "status": disposition}


@operation("task.adopt", "moderator", "task:id result:text evidence:text correction?:id")
def adopt_task(cmd, task, result, evidence, correction=None):
    entry = cmd.item("tasks", task)
    require(entry["status"] == "reconciling" and has_effect(cmd, task, "applied") and
            not has_effect(cmd, task, "uncertain"), "blocked", "Resolve uncertain effects before adoption")
    if has_effect(cmd, task, "failed", "safe_to_retry"):
        require(correction is not None, "blocked", "Record a required corrective task for the remaining work")
        followup = cmd.item("tasks", correction)
        require(followup["id"] != task and followup["required"] and followup["status"] == "open",
                "blocked", "Record a required corrective task for the remaining work")
    entry.update(status="reported", result=result, evidence=evidence, adopted_by=cmd.me)
    cmd.emit("task.adopted", task=task, result=result, evidence=evidence, correction=correction)
    close_escalation(cmd, task, "Verified external work adopted")
    return {"task": task, "status": "reported"}


@operation("task.report", "participant", "task:id generation:int result:text evidence?:text", states=ACTIVE)
def report_task(cmd, task, generation, result, evidence=None):
    entry = task_lease(cmd, task, generation)
    require(entry["status"] in ("started", "claimed"), "blocked", "Task has no reportable lease")
    require(not has_effect(cmd, task, "uncertain", "failed", "safe_to_retry"),
            "blocked", "Complete or reconcile recorded effects before reporting")
    entry.update(status="reported", expires=None, result=result, evidence=evidence)
    cmd.emit("task.reported", task=task, result=result, evidence=evidence)
    return {"task": task, "status": "reported"}


@operation("task.verify", "participant", "task:id evidence:text accepted?:bool", states=WORKING)
def verify_task(cmd, task, evidence, accepted=True):
    entry = cmd.item("tasks", task)
    require(entry["status"] == "reported", "blocked", "Task has no result awaiting verification")
    require(entry["owner"] != cmd.me and (entry["verifier"] == cmd.me or
            (entry["verifier"] is None and role_for(cmd.actor, cmd.room) in ("moderator", "owner", "admin"))),
            "forbidden", "Verification needs an authorized independent reviewer")
    expire_object_wakes(cmd, task, {"verify"})
    if accepted:
        entry.update(status="verified", verified_by=cmd.me, verification=evidence)
    else:
        require(not any(effect["task"] == task and effect["status"] == "applied"
                        for effect in cmd.room["effects"].values()),
                "blocked", "Create a corrective task for an already-applied result")
        entry.update(status="open", owner=None, offered=False, offered_verify=False)
    cmd.emit("task.verified" if accepted else "task.rejected", task=task, evidence=evidence)
    return {"task": task, "status": entry["status"]}


@operation("review.open", "moderator", "prompt:text reviewers:ids quorum?:int deadline?:int", states=OPEN)
def open_review(cmd, prompt, reviewers, quorum=None, deadline=None):
    end = min(deadline or cmd.now + 1800, cmd.room["deadline"])
    count = len(reviewers) if quorum is None else quorum
    require(0 < count <= len(reviewers) <= cmd.room["policy"]["parallel"] and end > cmd.now,
            "invalid_input", "Invalid review quorum, parallelism, or deadline")
    require(all(cmd.eligible(peer, seq=cmd.room["revision"] + 1) for peer in reviewers),
            "unavailable", "Reviewer unavailable")
    review = cmd.new("reviews", prompt=prompt, reviewers=reviewers, submissions={}, quorum=count,
                     deadline=end, status="open")
    cmd.emit("review.opened", review=review["id"], reviewers=reviewers, prompt=prompt, quorum=count, deadline=end)
    for peer in reviewers:
        require(cmd.activation(peer, "review", review["id"], end), "budget_exhausted", "Review exceeds wake budget")
    return {"review": review["id"]}


def publish_review(cmd, entry, reason):
    available = {peer: response for peer, response in entry["submissions"].items()
                 if cmd.eligible(peer, seq=entry["seq"])}
    missing = [peer for peer in entry["reviewers"] if peer not in available]
    quorum_met = len(available) >= entry["quorum"]
    entry.update(status="revealed", submissions=available, missing=missing, quorum_met=quorum_met)
    expire_object_wakes(cmd, entry["id"], {"review"})
    cmd.emit("review.revealed", review=entry["id"], submissions=available, missing=missing,
             quorum_met=quorum_met, reason=reason)
    if not quorum_met:
        cmd.escalate(entry["id"], "Independent review did not reach quorum", cmd.room["owner"])


@operation("review.submit", "participant", "review:id body:text", states=OPEN)
def submit_review(cmd, review, body):
    entry = cmd.item("reviews", review)
    require(cmd.me in entry["reviewers"], "forbidden", "Actor is outside the review")
    require(entry["status"] == "open" and entry["deadline"] > cmd.now and cmd.me not in entry["submissions"],
            "blocked", "Round closed or actor already responded")
    entry["submissions"][cmd.me] = body
    cmd.emit("review.submitted", review=review, reviewer=cmd.me)
    for wake in cmd.room["activations"].values():
        if wake["kind"] == "review" and wake["obligation"] == review and wake["actor"] == cmd.me:
            cmd.expire_activation(wake["id"])
    if len(entry["submissions"]) == len(entry["reviewers"]):
        publish_review(cmd, entry, "all reviewers responded")
    return {"review": review}


@operation("review.reveal", "moderator", "review:id", states=WORKING, reason=True)
def reveal_review(cmd, review, reason):
    entry = cmd.item("reviews", review)
    require(entry["status"] == "open", "blocked", "Review is closed")
    require(len(entry["submissions"]) >= entry["quorum"] or entry["deadline"] <= cmd.now,
            "blocked", "Wait for quorum or deadline")
    publish_review(cmd, entry, reason)
    return {"review": review}


@operation("decision.open", "moderator",
           "title:text options:ids voters?:ids threshold?:int evidence?:ids deadline?:int reserved?:id", states=OPEN)
def open_decision(cmd, title, options, voters=(), threshold=None, evidence=(), deadline=None, reserved=None):
    end = min(deadline or cmd.now + 1800, cmd.room["deadline"])
    needed = len(voters) // 2 + 1 if threshold is None else threshold
    require(len(options) >= 2 and 0 < needed <= max(1, len(voters)) and end > cmd.now,
            "invalid_input", "Invalid options, threshold, or deadline")
    require(all(cmd.eligible(peer, seq=cmd.room["revision"] + 1) for peer in voters),
            "unavailable", "Voter unavailable")
    if reserved:
        require(reserved == cmd.room["authority"] and not voters, "forbidden", "Reserved decision outside room policy")
    entry = cmd.new("decisions", title=title, options=options, voters=list(voters), threshold=needed,
                    evidence=list(evidence), deadline=end, reserved=reserved, votes={}, objections={},
                    status="open", policy_revision=cmd.room["policy_revision"])
    cmd.emit("decision.opened", decision=entry["id"], title=title, options=options, voters=list(voters),
             evidence=list(evidence), deadline=end, reserved=reserved)
    if reserved:
        cmd.escalate(entry["id"], f"Reserved decision: {title}. Options: {', '.join(options)}", reserved)
    else:
        for peer in voters or (cmd.room["owner"],):
            cmd.activation(peer, "decision", entry["id"], end)
    return {"decision": entry["id"]}


@operation("decision.vote", "participant", "decision:id option:id rationale:text", states=OPEN)
def vote(cmd, decision, option, rationale):
    item = cmd.item("decisions", decision)
    require(cmd.me in item["voters"], "forbidden", "Voter has no seat")
    require(item["status"] == "open" and item["deadline"] > cmd.now and cmd.me not in item["votes"]
            and option in item["options"], "blocked", "Vote unavailable")
    item["votes"][cmd.me] = {"option": option, "rationale": rationale}
    cmd.emit("decision.voted", decision=decision, option=option, rationale=rationale)
    return {"decision": decision}


@operation("decision.restart", "moderator", "decision:id voters?:ids threshold?:int deadline?:int", states=WORKING,
           reason=True)
def restart_decision(cmd, decision, reason, voters=None, threshold=None, deadline=None):
    item = cmd.item("decisions", decision)
    require(cmd.room["status"] == "open" and item["status"] in {"open", "blocked"},
            "blocked", "Room or decision is closed")
    require(not item["reserved"] or cmd.me in {cmd.room["owner"], item["reserved"]},
            "forbidden", "Reserved decisions can only be restarted by the owner or reserved authority")
    item["status"] = "superseded"
    expire_object_wakes(cmd, decision, {"decision"})
    close_escalation(cmd, decision, "Decision replaced by a new round")
    result = open_decision(cmd, item["title"], item["options"], item["voters"] if voters is None else voters,
                           item["threshold"] if threshold is None else threshold,
                           item["evidence"], deadline, item["reserved"])
    cmd.room["decisions"][result["decision"]]["supersedes"] = decision
    cmd.room["completion"]["required"] = [result["decision"] if key == decision else key
                                              for key in cmd.room["completion"]["required"]]
    cmd.emit("decision.restarted", decision=result["decision"], supersedes=decision, reason=reason)
    return result


@operation("decision.object", "participant", "decision:id reason:text blocking?:bool", states=WORKING)
def object_to_decision(cmd, decision, reason, blocking=False):
    item = cmd.item("decisions", decision)
    require(item["status"] == "open", "blocked", "Decision is closed")
    require(not blocking or role_for(cmd.actor, cmd.room) in ("moderator", "owner", "admin"),
            "forbidden", "Blocking objections need a moderation grant")
    key = uid()
    item["objections"][key] = {"id": key, "reason": reason, "blocking": blocking, "actor": cmd.me}
    cmd.emit("decision.objected", decision=decision, objection=key, reason=reason, blocking=blocking)
    return {"objection": key}


@operation("decision.dispose", "moderator", "decision:id objection:id", states=WORKING, reason=True)
def dispose_objection(cmd, decision, objection, reason):
    item = cmd.item("decisions", decision)
    entry = item["objections"].get(objection)
    require(entry and not entry.get("disposition") and item["status"] in {"open", "blocked"},
            "unavailable", "Open objection unavailable")
    entry["disposition"] = reason
    cmd.emit("decision.objection_disposed", decision=decision, objection=objection, reason=reason)
    return {"objection": objection}


@operation("decision.record", "participant", "decision:id option:id rationale:text evidence?:ids", states=WORKING)
def decide(cmd, decision, option, rationale, evidence=()):
    item = cmd.item("decisions", decision)
    return record_choice(cmd, item, option, rationale, evidence)


def record_choice(cmd, item, option, rationale, evidence):
    decision = item["id"]
    require(cmd.me == (item["reserved"] or cmd.room["owner"]) or
            (not item["reserved"] and cmd.actor["role"] == "admin"), "forbidden", "Designated decision owner required")
    require(item["status"] in {"open", "blocked"} and option in item["options"],
            "blocked", "Decision is closed or choice is unavailable")
    require(not any(o["blocking"] and not o.get("disposition") for o in item["objections"].values()),
            "blocked", "Dispose of blocking objections first")
    if item["voters"]:
        require(all(cmd.eligible(peer, seq=item["seq"]) for peer in item["voters"]),
                "blocked", "The electorate changed. Open a new decision round")
        counts = {choice: sum(v["option"] == choice for v in item["votes"].values()) for choice in item["options"]}
        require(counts[option] >= item["threshold"] and
                all(counts[option] > n for choice, n in counts.items() if choice != option),
                "blocked", "Choice lacks a unique quorum")
    completed = set(evidence)
    require(set(item["evidence"]) <= completed, "blocked", "Required evidence is absent")
    item.update(status="recorded", option=option, rationale=rationale, evidence=list(evidence), decided_by=cmd.me)
    expire_object_wakes(cmd, decision, {"decision"})
    close_escalation(cmd, decision, "Decision recorded")
    cmd.emit("decision.recorded", decision=decision, option=option, rationale=rationale, evidence=list(evidence),
             objections=list(item["objections"].values()))
    return {"decision": decision, "option": option}


@operation("escalation.respond", fields="room_id:id escalation:id option:id rationale:text evidence?:ids", room=False)
def respond(cmd, room_id, escalation, option, rationale, evidence=()):
    cmd.room = cmd.tx.room(room_id)
    item = cmd.room["decisions"].get(escalation) if cmd.room else None
    exception = cmd.room["escalations"].get(escalation) if item else None
    require(exception and item["reserved"] == cmd.me and exception["target"] == cmd.me,
            "unavailable", "Reserved decision unavailable")
    require(cmd.room["status"] in WORKING, "blocked", "Room state does not allow this response")
    return record_choice(cmd, item, option, rationale, evidence)


@operation("escalation.list", fields="all?:bool", room=False, read=True)
def exceptions(cmd, all=False):
    results = []
    for room in cmd.tx.rooms():
        for item in room["escalations"].values():
            if item["target"] != cmd.me or (not all and item["status"] == "resolved"):
                continue
            result = {"room": room["id"], "obligation": item["id"], "question": item["question"],
                      "status": item["status"], "due": item["deadline"]}
            decision = room["decisions"].get(item["id"], {})
            if decision.get("reserved") == cmd.me:
                result["decision"] = {key: decision[key] for key in ("id", "title", "options", "evidence")}
            results.append(result)
    return {"escalations": sorted(results, key=lambda item: (item["due"], item["obligation"]))}


@operation("escalation.disposition", fields="room_id:id escalation:id resolution?:text", room=False)
def disposition(cmd, room_id, escalation, resolution=None):
    cmd.room = cmd.tx.room(room_id)
    item = cmd.room["escalations"].get(escalation) if cmd.room else None
    require(item and item["target"] == cmd.me, "unavailable", "Escalation unavailable")
    decision = cmd.room["decisions"].get(escalation, {})
    require(not resolution or decision.get("reserved") is None, "forbidden", "Use escalation.respond for the decision")
    if resolution:
        close_escalation(cmd, escalation, resolution)
    elif item["status"] == "open":
        item["status"] = "acknowledged"
        expire_object_wakes(cmd, escalation, {"escalation"})
        cmd.emit("escalation.acknowledged", escalation=escalation)
    cursor = cmd.room["revision"]
    cmd.schedule()
    cmd.tx.save_room(cmd.room)
    cmd.room = None
    return {"escalation": escalation, "status": item["status"], "cursor": cursor}


def close_escalation(cmd, key, resolution):
    item = cmd.room["escalations"].get(key)
    if item and item["status"] != "resolved":
        item.update(status="resolved", resolution=resolution)
        expire_object_wakes(cmd, key, {"escalation"})
        cmd.emit("escalation.resolved", escalation=key, resolution=resolution)


@operation("escalation.raise", "participant", "key_id:id question:text target?:id", states=ACTIVE)
def raise_escalation(cmd, key_id, question, target=None):
    require(target in (None, cmd.room["owner"], cmd.room["fallback"], cmd.room["authority"]),
            "forbidden", "Target is outside the authorized escalation route")
    entry = cmd.escalate(key_id, question, target or cmd.room["owner"])
    return {"escalation": entry["id"]}


@operation("escalation.ack", "participant", "escalation:id", states=ACTIVE)
def ack_escalation(cmd, escalation):
    item = cmd.item("escalations", escalation)
    require(item["target"] == cmd.me, "forbidden", "Escalation was routed to another actor")
    if item["status"] == "open":
        item["status"] = "acknowledged"
        expire_object_wakes(cmd, escalation, {"escalation"})
        cmd.emit("escalation.acknowledged", escalation=escalation)
    return {"escalation": escalation}


def route(cmd, item, target, reason):
    reserved = cmd.room["decisions"].get(item["id"], {}).get("reserved")
    require(not reserved or reserved == target, "forbidden", "Reserved decision stays with its designated authority")
    require(target in (cmd.room["owner"], cmd.room["fallback"], cmd.room["authority"])
            and target not in item["visited"] and len(item["visited"]) < 3
            and actor_active(cmd.tx, cmd.tx.actor(target), cmd.now),
            "unavailable", "Escalation route unavailable or already visited")
    expire_object_wakes(cmd, item["id"], {"escalation"})
    item.update(target=target, status="open", deadline=cmd.now + 900)
    item["visited"].append(target)
    cmd.emit("escalation.routed", escalation=item["id"], target=target, reason=reason)
    cmd.activation(target, "escalation", item["id"], item["deadline"])


@operation("escalation.route", "moderator", "escalation:id actor_id:id", states=ACTIVE, reason=True)
def route_escalation(cmd, escalation, actor_id, reason):
    item = cmd.item("escalations", escalation)
    require(item["status"] != "resolved", "blocked", "Escalation is closed")
    route(cmd, item, actor_id, reason)
    return {"escalation": escalation, "target": actor_id}


@operation("escalation.resolve", "participant", "escalation:id resolution:text", states=ACTIVE)
def resolve_escalation(cmd, escalation, resolution):
    item = cmd.item("escalations", escalation)
    require(not cmd.room["decisions"].get(escalation, {}).get("reserved"), "forbidden",
            "Use escalation.respond for a reserved decision")
    require(item["target"] == cmd.me or role_for(cmd.actor, cmd.room) in ("owner", "admin"),
            "forbidden", "Only the assigned authority or room owner can close this escalation")
    close_escalation(cmd, escalation, resolution)
    return {"escalation": escalation}


@operation("obligation.waive", "owner", "obligation:id", states=WORKING, reason=True)
def waive(cmd, obligation, reason):
    room = cmd.room
    require(obligation not in room["completion"]["required"], "forbidden", "Mandatory obligation cannot be waived")
    for collection in ("questions", "tasks", "decisions", "reviews"):
        if obligation not in room[collection]:
            continue
        item = cmd.item(collection, obligation)
        require(item["status"] in {"open", "answered", "blocked", "revealed"},
                "blocked", "Obligation already disposed or work in progress")
        require(not item.get("reserved"), "forbidden", "Reserved decision cannot be waived")
        require(not (collection == "tasks" and item["required"] and room["completion"]["require_verification"]),
                "forbidden", "Required verification cannot be waived")
        item.update(status="waived", waiver=reason)
        if collection == "questions":
            turn = room["floors"].get(item["topic"])
            if turn and turn["obligation"] == obligation:
                cmd.clear_floor(item["topic"], reason)
        if collection == "reviews":
            item["submissions"] = {}
        expire_object_wakes(cmd, obligation)
        close_escalation(cmd, obligation, reason)
        cmd.emit("obligation.waived", obligation=obligation, reason=reason)
        return {"obligation": obligation}
    require(False, "unavailable", "Obligation unavailable")


def ready(room):
    completion = room["completion"]
    if any(entry["status"] in TASK_RUNNING for entry in room["tasks"].values()):
        return False
    if room.get("reopened_at") and not any(
        entry["seq"] > room["reopened_at"] for scope in ("questions", "reviews", "decisions", "tasks")
        for entry in room[scope].values()
    ):
        return False
    if any(effect["status"] == "uncertain" for effect in room["effects"].values()):
        return False
    if any(item["status"] not in ("resolved",) for item in room["escalations"].values()):
        return False
    states = {"questions": {"accepted", "waived"}, "decisions": {"recorded", "waived", "superseded"},
              "reviews": {"revealed", "waived", "superseded"},
              "tasks": {"verified", "waived"} if completion["require_verification"] else {"reported", "verified", "waived"}}
    kinds = {"question": ("questions", "accepted"), "decision": ("decisions", "recorded"),
             "deliverable": ("tasks", "verified" if completion["require_verification"] else "reported")}
    collection, done = kinds[completion["type"]]
    if not any(item["status"] == done or (done == "reported" and item["status"] == "verified")
               for item in room[collection].values()):
        return False
    for name, allowed in states.items():
        if any(item["status"] not in allowed for item in room[name].values()
               if item.get("required", True) or item["id"] in completion["required"]):
            return False
    return set(completion["required"]) <= {key for name in states for key in room[name]}


def finish(cmd, summary, evidence=(), status="resolved", automatic=False):
    room = cmd.room
    room["status"] = status
    room["resolution_revision"] += 1
    for topic in list(room["floors"]):
        cmd.clear_floor(topic, status)
    for task in room["tasks"].values():
        if task["status"] == "open" and not task["required"]:
            task["status"] = "cancelled"
            cmd.emit("task.cancelled", task=task["id"], reason="Room concluded")
    for wake in room["activations"].values():
        if wake["kind"] not in ("result", "escalation"):
            cmd.expire_activation(wake["id"])
    proof = list(dict.fromkeys([*evidence, *(entry["id"] for scope, done in (
        ("questions", "accepted"), ("reviews", "revealed"), ("decisions", "recorded"), ("tasks", "verified"),
    ) for entry in room[scope].values() if entry["status"] == done)]))
    resolution = {"id": uid(), "seq": room["revision"] + 1, "summary": summary, "evidence": proof,
                  "revision": room["resolution_revision"], "status": status,
                  "author": "mailbox" if automatic else cmd.me,
                  "decisions": [v["id"] for v in room["decisions"].values() if v["status"] == "recorded"],
                  "tasks": [v["id"] for v in room["tasks"].values() if v["status"] in ("verified", "reported")],
                  "policy_revision": room["policy_revision"], "supersedes": room.get("prior_resolution")}
    room["resolution"] = resolution
    cmd.emit("room." + status, resolution=resolution)
    cmd.activation(room["creator"], "result", resolution["id"], cmd.now + 86400, result=resolution)
    return resolution


@operation("room.resolve", "participant", "summary:text evidence?:ids", states=WORKING)
def resolve(cmd, summary, evidence=()):
    require(cmd.me == cmd.room["owner"] or cmd.actor["role"] == "admin", "forbidden", "Room owner required")
    require(ready(cmd.room), "blocked", "Completion rule or required work remains outstanding", recovery="queue.get")
    return {"resolution": finish(cmd, summary, evidence)["id"]}


@operation("room.cancel", "participant", fields="", states=ACTIVE, reason=True)
def cancel(cmd, reason):
    require(cmd.me == cmd.room["owner"] or cmd.actor["role"] == "admin", "forbidden", "Room owner required")
    for entry in cmd.room["tasks"].values():
        if entry["status"] in ("open", "claimed", "started", "reconciling"):
            return_task(cmd, entry, reason)
            if entry["status"] != "reconciling":
                entry["status"] = "cancelled"
    return {"resolution": finish(cmd, reason, status="cancelled")["id"]}


@operation("room.reopen", "participant", fields="", states=("resolved", "cancelled"), reason=True)
def reopen(cmd, reason):
    room = cmd.room
    require(cmd.me == room["owner"] or cmd.actor["role"] == "admin", "forbidden", "Room owner required")
    if room["resolution"]:
        room["prior_resolution"] = room["resolution"]["id"]
    room.update(status="open", resolution=None, deadline=cmd.now + room["policy"]["duration"],
                deadline_hit=False, reopened_at=room["revision"] + 1)
    cmd.emit("room.reopened", reason=reason, supersedes=room.get("prior_resolution"))
    return {"status": "open"}


@operation("workflow.result", read=True)
def result(cmd):
    require(cmd.me == cmd.room["creator"] or cmd.room["resolution"] is None or
            cmd.room["resolution"]["seq"] >= cmd.history_start(),
            "unavailable", "Resolution unavailable")
    return {"resolution": cmd.room["resolution"]}


def advance_work(cmd):
    room = cmd.room
    owner_actor = cmd.tx.actor(room["owner"]) or {}
    if not cmd.eligible(room["owner"], seq=room["revision"]) or not owner_actor.get("available", True):
        fallback = room.get("fallback")
        if fallback and cmd.eligible(fallback, "moderator", seq=room["revision"]):
            owner = room["owner"]
            room["owner"] = fallback
            cmd.emit("owner.transferred", actor_id=fallback, previous=owner, reason="owner unavailable")
        elif room["members"].get(room["owner"], {}).get("status") != "invited":
            cmd.escalate("owner-unavailable", "Appoint an eligible outcome owner",
                         room.get("authority") or room["creator"])
    for task in room["tasks"].values():
        lease_lost = task["status"] in ("claimed", "started") and (
            task["expires"] <= cmd.now or not cmd.eligible(task["owner"], seq=task["seq"]))
        if lease_lost:
            return_task(cmd, task, "worker unavailable or lease expired")
        if room["status"] != "open" or cmd.now >= room["deadline"]:
            continue
        assignee = task["assignee"] or room["owner"]
        if (task["status"] == "open" and not task["offered"] and task_ready(cmd, task)
                and cmd.eligible(assignee, seq=task["seq"])):
            task["offered"] = bool(cmd.activation(assignee, "work", task["id"], room["deadline"]))
        verifier = task["verifier"] or next((peer for peer in (room.get("fallback"), room["owner"], *room["members"])
                                             if peer and peer != task["owner"]
                                             and cmd.eligible(peer, "moderator", seq=task["seq"])), None)
        if (verifier and task["status"] == "reported" and not task["offered_verify"]
                and verifier != task["owner"] and room["completion"]["require_verification"]
                and cmd.eligible(verifier, seq=task["seq"])):
            task["offered_verify"] = bool(cmd.activation(verifier, "verify", task["id"], room["deadline"]))
    for review in room["reviews"].values():
        if review["status"] == "open" and review["deadline"] <= cmd.now:
            publish_review(cmd, review, "review deadline elapsed")
    for decision in room["decisions"].values():
        if decision["status"] == "open" and decision["deadline"] <= cmd.now:
            decision["status"] = "blocked"
            expire_object_wakes(cmd, decision["id"], {"decision"})
            cmd.emit("decision.deadline_reached", decision=decision["id"])
            cmd.escalate(decision["id"], "Decision needs disposition", decision["reserved"] or room["owner"])
    for entry in room["escalations"].values():
        if entry["status"] != "open" or any(wake["kind"] == "escalation" and wake["obligation"] == entry["id"]
                                            and wake["actor"] == entry["target"] for wake in room["activations"].values()):
            continue
        cmd.activation(entry["target"], "escalation", entry["id"], entry["deadline"])
    for entry in room["escalations"].values():
        if entry["status"] == "resolved" or entry.get("exhausted") or entry["deadline"] > cmd.now:
            continue
        choices = () if any(d["id"] == entry["id"] and d["reserved"]
                           for d in room["decisions"].values()) else (room.get("fallback"), room.get("authority"))
        eligible = next((target for target in choices if target and target not in entry["visited"] and
                         actor_active(cmd.tx, cmd.tx.actor(target), cmd.now)), None)
        if eligible and len(entry["visited"]) < 3:
            route(cmd, entry, eligible, "previous escalation deadline elapsed")
        else:
            entry["exhausted"] = True
            cmd.emit("escalation.waiting", escalation=entry["id"], target=entry["target"])
    if room["status"] == "open" and room["completion"]["auto"] and ready(room):
        latest = next((item for item in reversed(list(room["tasks"].values())) if item.get("result")), None)
        finish(cmd, latest["result"] if latest else room["objective"], automatic=True)
