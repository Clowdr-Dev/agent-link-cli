"use strict";

const byId = id => document.getElementById(id);
let csrf;
let catalog;
let selected;
let state;
let queue = [];
let through;
let commandRevision;
let cursor;
let ceiling;
let selection = 0;
const conversation = new Set(["room.created", "post.added", "question.asked", "question.answered",
  "topic.opened", "topic.concluded", "review.revealed", "decision.recorded", "task.reported",
  "task.verified", "room.resolved", "room.cancelled", "room.reopened"]);

function node(tag, value) {
  const element = document.createElement(tag);
  if (value !== undefined) element.textContent = value;
  return element;
}

async function call(op, input = {}, settings = {}) {
  const response = await fetch("/api/groups", {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-Mailbox-CSRF": csrf},
    body: JSON.stringify({op, command: {input, ...settings}})
  });
  if (!response.headers.get("Content-Type")?.includes("application/json")) {
    throw new Error("The group viewer session expired. Reload the page.");
  }
  const result = await response.json();
  if (!result.ok) throw new Error(result.message || "Group command failed");
  return result;
}

function roomParams(extra = {}) {
  return {room: selected, ...extra};
}

function showError(error) {
  byId("connection").textContent = error.message;
}

async function refreshList() {
  const [rooms, exceptions] = await Promise.all([call("room.list"), call("escalation.list")]);
  byId("connection").textContent = rooms.rooms.length ? "" : "No visible rooms";
  byId("rooms").replaceChildren(...rooms.rooms.sort((a, b) => b.deadline - a.deadline).map(room => {
    const item = node("li");
    const button = node("button");
    button.append(node("strong", room.objective), node("br"),
      node("small", `${room.invited ? "Invited" : room.status} · ${room.owner}`));
    button.setAttribute("aria-current", String(selected === room.id));
    button.onclick = () => selectRoom(room).catch(showError);
    item.append(button);
    return item;
  }));
  byId("exceptions").replaceChildren(...exceptions.escalations.map(wake => {
    const panel = node("div");
    panel.className = "panel";
    panel.append(node("p", wake.question || "Escalation awaiting disposition"));
    if (wake.decision) {
      const form = node("form");
      const choice = node("select");
      choice.setAttribute("aria-label", "Decision option");
      choice.append(...wake.decision.options.map(option => new Option(option, option)));
      const rationale = node("textarea");
      rationale.setAttribute("aria-label", "Decision rationale");
      rationale.placeholder = "Rationale";
      rationale.required = true;
      const evidence = wake.decision.evidence || [];
      form.append(choice, rationale);
      if (evidence.length) {
        const label = node("label");
        const reviewed = node("input");
        reviewed.type = "checkbox";
        reviewed.required = true;
        label.append(reviewed, document.createTextNode(` Reviewed evidence ${evidence.join(", ")}`));
        form.append(label);
      }
      const send = node("button", "Record decision");
      form.append(send);
      form.onsubmit = async event => {
        event.preventDefault();
        send.disabled = true;
        try {
          await call("escalation.respond", {room_id: wake.room, escalation: wake.obligation,
            option: choice.value, rationale: rationale.value, evidence}, {request_id: crypto.randomUUID()});
          await refreshList();
        } catch (error) {
          showError(error);
          send.disabled = false;
        }
      };
      panel.append(form);
    } else {
      const form = node("form");
      const note = node("textarea");
      note.setAttribute("aria-label", "Escalation resolution");
      note.placeholder = "Resolution";
      const send = node("button", "Record disposition");
      form.append(note, send);
      form.onsubmit = async event => {
        event.preventDefault();
        try {
          await call("escalation.disposition", {room_id: wake.room, escalation: wake.obligation,
            resolution: note.value.trim() || undefined}, {request_id: crypto.randomUUID()});
          await refreshList();
        } catch (error) {
          showError(error);
        }
      };
      panel.append(form);
    }
    return panel;
  }));
}

async function selectRoom(room) {
  selected = room.id;
  through = undefined;
  byId("through").value = "";
  if (room.invited) {
    if (!window.confirm("Accept invitation to this room?")) return;
    await call("member.accept", {}, roomParams({request_id: crypto.randomUUID()}));
  }
  await loadRoom();
  await refreshList();
}

function renderState() {
  byId("objective").textContent = state.objective;
  const deadline = new Date(state.deadline * 1000).toLocaleString();
  byId("room-meta").textContent = `${state.pose} · Owner ${state.owner} · Due ${deadline} · Sequence ${state.revision}`;
  const work = [];
  for (const turn of Object.values(state.floors)) work.push(`${turn.actor} has the floor in ${state.topics[turn.topic]?.title || turn.topic} · ${turn.reason}`);
  for (const question of Object.values(state.questions)) {
    if (!["accepted", "waived"].includes(question.status)) work.push(`${question.status} · ${question.body}`);
  }
  for (const task of Object.values(state.tasks)) work.push(`${task.status} · ${task.title} · ${task.owner || task.assignee || "Unassigned"}`);
  for (const decision of Object.values(state.decisions)) {
    if (decision.status !== "superseded") work.push(`${decision.status} decision · ${decision.title}${decision.option ? ` · ${decision.option}` : ""}`);
  }
  for (const item of Object.values(state.escalations)) if (item.status !== "resolved") work.push(`Exception · ${item.target} · ${item.question}`);
  if (state.resolution) work.unshift(`${state.resolution.status} · ${state.resolution.summary}`);
  byId("work").replaceChildren(...(work.length ? work : ["No outstanding work"]).map(line => node("li", line)));
  const priorTopic = byId("topic").value;
  byId("topic").replaceChildren(new Option("All topics", ""), ...Object.entries(state.topics)
    .map(([id, topic]) => new Option(topic.title, id)));
  byId("topic").value = Object.hasOwn(state.topics, priorTopic) ? priorTopic : "";
  byId("room").hidden = false;
}

async function loadRoom() {
  if (!selected) return;
  const load = ++selection;
  const options = roomParams();
  const replay = through;
  const [snapshot, actionSet, page] = await Promise.all([
    call("room.get", {through: replay}, options),
    call("actions.list", {}, options),
    call("events.list", {through: replay, limit: 100}, options)
  ]);
  if (load !== selection) return;
  state = snapshot.state;
  queue = page.events;
  cursor = page.cursor;
  ceiling = page.through;
  renderState();
  renderTimeline();
  const actions = Object.entries(actionSet.actions).filter(([op, rule]) =>
    rule.allowed && !catalog[op].read_only && !op.startsWith("member.accept") && op !== "member.join");
  const controls = byId("controls");
  controls.hidden = through !== undefined || !actions.length;
  const operation = byId("operation");
  const previous = operation.value;
  operation.replaceChildren(new Option("Choose a room action", ""),
    ...actions.map(([op]) => new Option(op, op)));
  if (actions.some(([op]) => op === previous)) operation.value = previous;
  renderCommand();
  commandRevision = actionSet.revision;
}

function renderTimeline() {
  const filter = byId("filter").value.trim().toLowerCase();
  const showAudit = byId("audit").checked;
  const topic = byId("topic").value;
  const entries = queue.filter(event => (showAudit || conversation.has(event.type))
    && (!topic || event.data.topic === topic)
    && (!filter || JSON.stringify(event).toLowerCase().includes(filter)));
  byId("timeline").replaceChildren(...entries.map(event => {
    const item = node("li");
    item.className = "event";
    const timestamp = new Date(event.at * 1000).toLocaleString();
    item.append(node("strong", event.actor), node("small", `#${event.seq} · ${event.type} · ${timestamp}`));
    const body = event.redacted ? "Redacted" : event.data.body || event.data.reason ||
      event.data.resolution?.summary || event.data.result || event.data.objective;
    if (body) {
      const message = node("p", body);
      message.className = "body";
      item.append(message);
    }
    const details = node("details");
    details.append(node("summary", "Event details"), node("pre", JSON.stringify(event.data, null, 2)));
    item.append(details);
    return item;
  }));
  byId("older").disabled = cursor >= ceiling;
}

async function more() {
  const load = selection;
  const page = await call("events.list", {after: cursor, through: ceiling, limit: 100}, roomParams());
  if (load !== selection) return;
  queue.push(...page.events);
  cursor = page.cursor;
  renderTimeline();
}

function renderCommand() {
  const op = byId("operation").value;
  const fields = Object.entries(catalog[op]?.fields || {});
  byId("selection-meta").textContent = op ? catalog[op].description : "";
  byId("command-fields").replaceChildren(...fields.map(([name, rule]) => {
    const label = node("label");
    const input = node(rule.type === "object" || rule.type === "text" ? "textarea" : "input");
    input.name = name;
    if (rule.type === "int") input.type = "number";
    if (rule.type === "ids") input.placeholder = "Comma-separated IDs";
    if (rule.type === "object") input.placeholder = "JSON object";
    if (rule.type === "bool") input.placeholder = "true or false";
    input.required = rule.required;
    label.append(node("span", name.replaceAll("_", " ")), input);
    return label;
  }));
}

byId("command").onsubmit = async event => {
  event.preventDefault();
  const op = byId("operation").value;
  if (!op) return;
  const form = new FormData(event.target);
  const input = {};
  const button = event.target.querySelector("button");
  button.disabled = true;
  try {
    for (const [name, field] of Object.entries(catalog[op].fields)) {
      const raw = form.get(name).trim();
      if (!raw) continue;
      if (field.type === "ids") input[name] = raw.split(",").map(value => value.trim());
      else if (["object", "bool", "int"].includes(field.type)) input[name] = JSON.parse(raw);
      else input[name] = raw;
    }
    const result = await call(op, input, roomParams({request_id: crypto.randomUUID(),
      expected_revision: commandRevision}));
    byId("command-status").textContent = `Accepted at sequence ${result.cursor}`;
    await loadRoom();
    await refreshList();
  } catch (error) {
    byId("command-status").textContent = error.message;
  } finally {
    button.disabled = false;
  }
};

byId("operation").onchange = renderCommand;
byId("older").onclick = () => more().catch(showError);
for (const id of ["topic", "filter", "audit"]) byId(id).oninput = renderTimeline;
byId("refresh").onclick = () => Promise.all([loadRoom(), refreshList()]).catch(showError);
byId("replay").onclick = () => {
  if (!byId("through").value) return;
  through = Number(byId("through").value);
  loadRoom().catch(showError);
};
byId("live").onclick = () => {
  byId("through").value = "";
  through = undefined;
  loadRoom().catch(showError);
};
byId("export").onclick = async () => {
  try {
    const params = roomParams();
    const exported = [];
    let after = 0;
    const cutoff = ceiling;
    while (after < cutoff) {
      const page = await call("audit.export", {after, through: cutoff, limit: 200}, params);
      exported.push(...page.events);
      after = page.cursor;
    }
    const uri = URL.createObjectURL(new Blob([JSON.stringify({version: 1, room: params.room,
      through: cutoff, events: exported}, null, 2)], {type: "application/json"}));
    const link = node("a");
    link.href = uri;
    link.download = `room-${params.room}.json`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(uri), 1000);
  } catch (error) {
    showError(error);
  }
};

async function start() {
  const response = await fetch("/api/groups/session");
  const session = await response.json();
  if (!session.ok) throw new Error(session.message);
  csrf = session.csrf;
  catalog = (await call("describe")).operations;
  await refreshList();
  setInterval(async () => {
    if (!document.hidden && !byId("controls").open && through === undefined) {
      try {
        await refreshList();
        if (selected) {
          const current = await call("room.get", {}, roomParams());
          if (current.state.revision !== state?.revision) await loadRoom();
        }
      } catch (error) {
        showError(error);
      }
    }
  }, 5000);
}
start().catch(showError);
