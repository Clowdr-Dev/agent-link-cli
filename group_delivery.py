"""Transport claims. The receiver separately accepts the room's work."""

from groups import PUSH_MODES, actor_active, operation, require, role_for, uid, wake_access


def dispatch_actor(cmd):
    require(cmd.actor["role"] == "dispatcher", "forbidden", "Machine dispatcher credential required")


def transport_busy(cmd, rooms):
    busy = set()
    for room in rooms:
        for wake in room["activations"].values():
            candidate = cmd.tx.actor(wake["actor"])
            if not candidate or not candidate.get("address") or candidate["machine"] != cmd.actor["machine"]:
                continue
            live_claim = wake["delivery"] == "dispatching" and wake.get("claim_until", 0) > cmd.now
            live_wake = (wake["delivery"] in {"delivered", "uncertain"} and not wake["acknowledged"]
                         and wake["due"] > cmd.now and wake_access(room, wake, candidate))
            if live_claim or live_wake:
                busy.add(candidate["address"])
        for turn in room["floors"].values():
            wake = room["activations"][turn["activation"]]
            candidate = cmd.tx.actor(turn["actor"])
            if (candidate and candidate.get("address") and candidate["machine"] == cmd.actor["machine"]
                    and turn["expires"] > cmd.now and wake["delivery"] in {"delivered", "uncertain"}
                    and wake_access(room, wake, candidate)):
                busy.add(candidate["address"])
        for task in room["tasks"].values():
            if task["status"] not in {"claimed", "started"} or task["expires"] <= cmd.now:
                continue
            worker = cmd.tx.actor(task["owner"])
            if worker and worker.get("address") and worker["machine"] == cmd.actor["machine"]:
                busy.add(worker["address"])
    return busy


@operation("delivery.busy", "dispatcher", room=False, read=True)
def busy_sessions(cmd):
    dispatch_actor(cmd)
    addresses = [actor["address"] for actor in cmd.tx.actor_list() if actor.get("address")
                 and actor["machine"] == cmd.actor["machine"] and actor_active(cmd.tx, actor, cmd.now)]
    return {"busy": sorted(transport_busy(cmd, cmd.tx.rooms())), "bound": sorted(set(addresses))}


@operation("delivery.claim", "dispatcher", "busy?:ids lease?:int", room=False)
def claim(cmd, busy=(), lease=120):
    dispatch_actor(cmd)
    if cmd.tx.settings().get("suspended"):
        return {"claim": None}
    rooms = list(cmd.tx.rooms())
    held = set(busy) | transport_busy(cmd, rooms)
    for room in rooms:
        if cmd.actor["workflow"] not in (room["workflow"], "*"):
            continue
        if room["status"] == "paused":
            continue
        cmd.room = room
        for wake in room["activations"].values():
            actor = cmd.tx.actor(wake["actor"])
            if not actor or actor["machine"] != cmd.actor["machine"]:
                continue
            if wake["delivery"] == "dispatching" and wake.get("claim_until", 0) <= cmd.now:
                wake["delivery"] = "uncertain"
                cmd.emit("delivery.uncertain", activation=wake["id"], reason="transport claim expired")
                cmd.tx.save_room(room)
            if (wake["delivery"] not in ("pending", "retry") or wake["due"] <= cmd.now
                    or wake["acknowledged"] or wake.get("next_attempt", 0) > cmd.now):
                continue
            if not actor_active(cmd.tx, actor, cmd.now):
                continue
            address, delivery = actor.get("address"), actor.get("delivery")
            if not address or address in held or delivery not in PUSH_MODES or not wake_access(room, wake, actor):
                continue
            chat = address.split("/", 2)[2] if "/" in address else address.split(":", 1)[1]
            token = uid()
            wake.update(delivery="dispatching", claim=token, dispatcher=cmd.me, address=address,
                        claim_until=cmd.now + min(7200, max(60, lease)), attempts=wake.get("attempts", 0) + 1)
            cmd.emit("delivery.claimed", activation=wake["id"], recipient=wake["actor"], mode=delivery)
            cmd.tx.save_room(room)
            cmd.room = None
            return {"claim": {"id": wake["id"], "room": room["id"], "token": token,
                              "delivery": delivery, "recipient": address, "session_id": chat,
                              "kind": wake["kind"], "due": wake["due"]}}
    cmd.room = None
    return {"claim": None}


@operation("delivery.finish", "dispatcher", "room_id:id activation:id claim_id:id status:id", room=False)
def finish(cmd, room_id, activation, claim_id, status):
    dispatch_actor(cmd)
    room = cmd.tx.room(room_id)
    wake = room["activations"].get(activation) if room else None
    require(wake and cmd.actor["workflow"] in (room["workflow"], "*") and wake.get("dispatcher") == cmd.me
            and wake.get("claim") == claim_id, "unavailable", "Transport claim unavailable")
    require(status in ("delivered", "retry", "uncertain", "cancelled"), "invalid_input",
            "Unsupported delivery outcome")
    if wake["delivery"] != "dispatching":
        return {"updated": False, "delivery": wake["delivery"]}
    if wake["claim_until"] <= cmd.now:
        status = "uncertain"
    if status == "retry":
        status = "retry" if wake["attempts"] < 3 else "failed"
        wake["next_attempt"] = cmd.now + 5 * wake["attempts"]
    wake["delivery"] = status
    cmd.room = room
    cmd.emit("delivery." + status, activation=activation, attempts=wake["attempts"])
    cmd.tx.save_room(room)
    cmd.room = None
    return {"updated": True, "delivery": status}


@operation("delivery.check", "dispatcher", "room_id:id activation:id claim_id:id", room=False, read=True)
def check_claim(cmd, room_id, activation, claim_id):
    dispatch_actor(cmd)
    room = cmd.tx.room(room_id)
    wake = room["activations"].get(activation) if room else None
    require(wake and wake.get("dispatcher") == cmd.me and wake.get("claim") == claim_id,
            "unavailable", "Transport claim unavailable")
    actor = cmd.tx.actor(wake["actor"])
    allowed = (wake["delivery"] == "dispatching" and wake["claim_until"] > cmd.now
               and wake["due"] > cmd.now and not wake["acknowledged"] and room["status"] != "paused"
               and not cmd.tx.settings().get("suspended") and actor_active(cmd.tx, actor, cmd.now)
               and wake_access(room, wake, actor))
    return {"deliver": bool(allowed)}


@operation("delivery.inspect", fields="activation:id", read=True)
def inspect(cmd, activation):
    wake = cmd.room["activations"].get(activation)
    require(wake and ((wake["actor"] == cmd.me and wake_access(cmd.room, wake, cmd.actor)) or
                      role_for(cmd.actor, cmd.room) in ("moderator", "owner", "admin"))
            and wake["seq"] >= cmd.history_start(), "unavailable", "Activation unavailable")
    return {"activation": {key: value for key, value in wake.items() if key not in {"claim", "dispatcher"}}}


@operation("delivery.reconcile", "moderator", "activation:id disposition:id", reason=True)
def reconcile(cmd, activation, disposition, reason):
    wake = cmd.item("activations", activation)
    require(wake["delivery"] in ("uncertain", "failed") and disposition in ("delivered", "rejected"),
            "blocked", "Choose delivered or rejected for an uncertain activation")
    wake["delivery"] = disposition
    cmd.emit("delivery.reconciled", activation=activation, disposition=disposition, reason=reason)
    return {"activation": activation, "delivery": disposition}
