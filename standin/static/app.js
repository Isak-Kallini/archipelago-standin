"use strict";
// Stand-in control panel. Everything from the server is inserted as text, never as HTML:
// location, item and player names come from other people's apworlds and YAMLs.

const $ = (sel) => document.querySelector(sel);
const POST_HEADERS = { "Content-Type": "application/json", "X-Standin": "1" };

const ui = {
  status: null,
  rows: [],
  players: [],
  sort: { key: "sphere", dir: 1 },
  filter: { text: "", logic: "", receiver: "", classes: new Set(), sphere: null },
  preview: null,
  tab: "unblock",
  auto: null,
  autoDirty: false,
  setup: null,         // GET /api/setup
  draft: null,         // the setup form's current values
  setupDirty: false,
  roomPlayers: null,
  setupOpen: false,
};

// ------------------------------------------------------------------ helpers

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "dataset") Object.assign(node.dataset, v);
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

function plural(n, one, many = one + "s") { return `${n} ${n === 1 ? one : many}`; }

async function api(path, body) {
  const opts = body === undefined ? {} : { method: "POST", headers: POST_HEADERS, body: JSON.stringify(body) };
  const res = await fetch(path, opts);
  if (!res.ok) {
    let msg = `${res.status} ${res.statusText}`;
    try { msg = (await res.json()).detail || msg; } catch (_) { /* not json */ }
    throw new Error(msg);
  }
  return res.json();
}

function toast(text, bad = false) {
  const t = el("div", { class: bad ? "toast bad" : "toast", role: bad ? "alert" : "status" }, text);
  $("#toasts").append(t);
  setTimeout(() => t.remove(), bad ? 8000 : 4000);
}

function depthOf(sphere) { return Math.min(sphere, 5); }

// ------------------------------------------------------------------ status / masthead / gauge

function renderStatus() {
  const s = ui.status;
  if (!s) return;
  $("#dry-wrap").hidden = !s.configured;
  if (!s.configured) {
    $("#slot-name").textContent = "Stand-in";
    document.title = "Stand-in setup";
    $("#slot-meta").textContent = "Not set up yet";
    $("#conn").dataset.state = "down";
    $("#conn-text").textContent = "Not connected";
    $("#auto-badge").hidden = true;
    return;
  }
  $("#slot-name").textContent = s.slot;
  document.title = `${s.slot} stand-in`;
  const bits = [s.game];
  if (s.seed) bits.push(`seed ${s.seed}`);
  bits.push(`${s.counts.checked} checked, ${s.counts.missing} missing, ${s.counts.received} items received`);
  $("#slot-meta").textContent = bits.join(", ");

  const conn = $("#conn");
  if (s.synced) { conn.dataset.state = "up"; $("#conn-text").textContent = `Connected to ${s.server.replace(/^wss?:\/\//, "")}`; }
  else if (s.connected) { conn.dataset.state = "sync"; $("#conn-text").textContent = "Syncing…"; }
  else { conn.dataset.state = "down"; $("#conn-text").textContent = s.last_error ? `Reconnecting: ${s.last_error}` : "Connecting…"; }

  const badge = $("#auto-badge");
  badge.hidden = !s.auto.enabled;
  badge.textContent = s.auto.waiting === "Waiting for the next send" && s.auto.next_at
    ? `Auto mode on, next send ${clockTime(s.auto.next_at)}` : `Auto mode on: ${s.auto.waiting.toLowerCase()}`;
  const dry = $("#dry-toggle");
  dry.checked = s.dry_run;
  document.body.classList.toggle("live", !s.dry_run);
  $("#dry-title").textContent = s.dry_run ? "Dry run" : "Live";
  $("#dry-sub").textContent = s.dry_run ? "Sends are only logged" : "Sends go to the server";

  const note = $("#logic-note");
  const L = s.logic;
  note.classList.remove("warn");
  if (L.status === "ready") {
    const how = L.mode === "slot_data" ? "rebuilt from the server's slot data" : "rebuilt from the player's YAML";
    note.textContent = L.exact ? `Logic ${how}.` : `Logic ${how}, approximate: ${L.warnings.join("; ")}`;
    if (!L.exact) note.classList.add("warn");
  } else if (L.status === "error") {
    const details = Object.entries(L.error_details || {}).map(([k, v]) => `${k}: ${Array.isArray(v) ? v.join(", ") : v}`);
    note.textContent = `Logic unavailable: ${L.error}${details.length ? ". " + details.join(". ") : ""}`;
    note.classList.add("warn");
  } else if (L.status === "building") {
    note.textContent = "Rebuilding the world…";
  } else {
    note.textContent = "Logic starts once connected.";
  }
  if (s.generator_version && s.generator_version !== s.ap_version) {
    note.textContent += ` The multiworld was generated with Archipelago ${s.generator_version}; this service runs ${s.ap_version}, so logic may differ.`;
    note.classList.add("warn");
  }
  renderGauge();
}

function renderGauge() {
  const g = $("#gauge");
  const L = ui.status.logic;
  g.replaceChildren();
  const spheres = Object.entries(L.spheres || {}).map(([k, v]) => [Number(k), v]).sort((a, b) => a[0] - b[0]);
  if (!spheres.length && !L.blocked) {
    g.append(el("p", { class: "gauge-empty" }, L.status === "ready" ? "Nothing left to reach." : "No logic yet."));
    return;
  }
  const band = (key, count, label, extra) => el("button", {
    type: "button", class: "band" + (extra || ""), style: `flex-grow:${count}`,
    "aria-pressed": String(ui.filter.sphere === key),
    dataset: key === "blocked" ? {} : { depth: depthOf(key) },
    title: `Show only ${label.toLowerCase()}`,
    onclick: () => { ui.filter.sphere = ui.filter.sphere === key ? null : key; renderGauge(); renderTable(); },
  }, el("span", { class: "n" }, count), el("span", { class: "l" }, label));
  for (const [s, count] of spheres) g.append(band(s, count, `Sphere ${s}`));
  if (L.blocked) g.append(band("blocked", L.blocked, "Blocked", " land"));
  const max = spheres.length ? spheres[spheres.length - 1][0] : 0;
  const input = $("#sphere-input");
  input.max = String(max);
  if (Number(input.value) > max) input.value = String(max);
}

// ------------------------------------------------------------------ table

function rowMatches(r) {
  const f = ui.filter;
  if (f.sphere === "blocked" ? r.logic !== "blocked" : f.sphere !== null && r.sphere !== f.sphere) return false;
  if (f.logic && r.logic !== f.logic) return false;
  if (f.receiver && String(r.receiver_slot) !== f.receiver) return false;
  if (f.classes.size && !f.classes.has(r.classification)) return false;
  if (f.text) {
    const hay = `${r.location}\n${r.item}\n${r.receiver}`.toLowerCase();
    if (!hay.includes(f.text)) return false;
  }
  return true;
}

function compare(a, b) {
  const { key, dir } = ui.sort;
  const va = key === "sphere" ? (a.sphere ?? 1e9) : String(a[key] ?? "").toLowerCase();
  const vb = key === "sphere" ? (b.sphere ?? 1e9) : String(b[key] ?? "").toLowerCase();
  if (va < vb) return -dir;
  if (va > vb) return dir;
  return a.location.localeCompare(b.location);
}

function renderTable() {
  const meSlot = ui.players.find((p) => p.is_me)?.slot;
  const rows = ui.rows.filter(rowMatches).sort(compare);
  $("#loc-count").textContent = rows.length === ui.rows.length ? `(${ui.rows.length})` : `(${rows.length} of ${ui.rows.length})`;
  const body = $("#loc-body");
  const frag = document.createDocumentFragment();
  for (const r of rows) {
    const depth = r.logic === "blocked" ? el("div", { class: "depth land" }, el("span", {}, "Blocked"))
      : r.sphere === null ? el("div", { class: "depth unknown" }, el("span", {}, "?"))
      : el("div", { class: "depth", dataset: { depth: depthOf(r.sphere) } }, el("span", {}, r.sphere));
    frag.append(el("tr", {},
      el("td", { class: "sphere" }, depth),
      el("td", {}, r.location, r.excluded ? el("span", { class: "tag", title: "The world marks this location as excluded: it never holds progression" }, "excluded") : null),
      el("td", { class: "item" }, el("i", { class: `dot c-${r.classification || "unknown"}`, title: r.classification || "unknown" }), r.item ?? "Not scouted"),
      el("td", { class: r.receiver_slot === meSlot ? "recv me" : "recv" }, r.receiver_slot === meSlot ? "This slot" : (r.receiver ?? "")),
      el("td", { class: "act" }, el("button", {
        class: "btn", type: "button", "aria-label": `Send ${r.location}`,
        onclick: () => openPreview({ kind: "manual", location_id: r.location_id }),
      }, "Send")),
    ));
  }
  body.replaceChildren(frag);
  const empty = $("#loc-empty");
  empty.hidden = rows.length > 0;
  empty.textContent = ui.rows.length ? "No locations match these filters." : "No missing locations, or not scouted yet.";
  for (const th of document.querySelectorAll("#loc-table th")) {
    const key = th.querySelector("button")?.dataset.sort;
    if (!key) continue;
    th.setAttribute("aria-sort", key === ui.sort.key ? (ui.sort.dir > 0 ? "ascending" : "descending") : "none");
  }
}

function renderReceivers() {
  const sel = $("#f-receiver");
  const keep = sel.value;
  const slots = new Map();
  for (const r of ui.rows) if (r.receiver_slot !== null) slots.set(r.receiver_slot, r.receiver);
  const meSlot = ui.players.find((p) => p.is_me)?.slot;
  sel.replaceChildren(el("option", { value: "" }, "Anyone's items"),
    ...[...slots].sort((a, b) => String(a[1]).localeCompare(String(b[1])))
      .map(([slot, name]) => el("option", { value: String(slot) }, slot === meSlot ? `${name} (this slot)` : name)));
  sel.value = [...sel.options].some((o) => o.value === keep) ? keep : "";
}

// ------------------------------------------------------------------ unblock / log

function renderUnblockPlayers() {
  const sel = $("#unblock-player");
  const keep = sel.value;
  const others = ui.players.filter((p) => !p.is_me);
  sel.replaceChildren(el("option", { value: "" }, "Choose a player"),
    ...others.map((p) => el("option", { value: String(p.slot) }, `${p.name} (${p.game})`)));
  sel.value = [...sel.options].some((o) => o.value === keep) ? keep : "";
}

async function loadUnblock() {
  const slot = $("#unblock-player").value;
  const list = $("#unblock-list");
  const empty = $("#unblock-empty");
  list.replaceChildren();
  if (!slot) { empty.hidden = false; empty.textContent = "Pick a player to see which of this slot's locations hold their progression."; return; }
  let options;
  try { options = await api(`/api/unblock/${slot}`); } catch (e) { empty.hidden = false; empty.textContent = e.message; return; }
  empty.hidden = options.length > 0;
  empty.textContent = "No reachable location holds progression for this player.";
  for (const o of options) {
    list.append(el("li", {},
      el("span", { class: "what" }, el("i", { class: "dot c-progression" }), " ", o.target.item),
      el("span", { class: "where" }, `${o.target.location}, sphere ${o.sphere}`),
      el("span", { class: "cost" }, plural(o.sends, "send"),
        el("button", { class: "btn", type: "button", onclick: () => openPreview({ kind: "unblock", location_id: o.target.location_id }) }, "Preview")),
    ));
  }
}

async function loadLog() {
  const rows = await api("/api/log?limit=150");
  const list = $("#log-list");
  $("#log-empty").hidden = rows.length > 0;
  const statusText = { sent: "Sent", dry_run: "Dry run", failed: "Failed", pending: "Pending",
    unconfirmed: "Not confirmed" };
  const sourceText = { manual: "manual", sphere: "sphere send", unblock: "unblock", auto: "auto" };
  list.replaceChildren(...rows.map((r) => el("li", {},
    el("span", { class: "when" },
      el("span", {}, new Date(r.ts * 1000).toLocaleString()),
      el("span", { class: `status-${r.status}` }, `${statusText[r.status] || r.status}, ${sourceText[r.source] || r.source}`)),
    el("span", {}, r.location),
    el("span", { class: "meta" }, `${r.item ?? "?"} for ${r.receiver ?? "?"}`),
    r.error ? el("span", { class: "status-failed" }, r.error) : null,
  )));
}

// ------------------------------------------------------------------ preview / send

async function openPreview(req) {
  let p;
  try { p = await api("/api/preview", req); } catch (e) { toast(e.message, true); return; }
  ui.preview = p;
  const n = p.summary.count;
  const verb = p.dry_run ? "Log" : "Send";
  $("#pv-title").textContent = `${verb} ${plural(n, "location")}`;
  const receivers = Object.entries(p.summary.by_receiver).map(([who, c]) => `${who} (${c})`).join(", ");
  $("#pv-summary").textContent = `${plural(p.summary.progression, "progression item")} among them. Items go to ${receivers}.`
    + (p.kind === "unblock" ? " Earlier locations are included because the target needs their items first." : "");
  $("#pv-warnings").replaceChildren(...p.warnings.map((w) => el("li", { class: w.startsWith("dry run") ? "dry" : "" }, w[0].toUpperCase() + w.slice(1) + ".")));
  $("#pv-body").replaceChildren(...p.rows.map((r, i) => el("tr", {},
    el("td", {}, i + 1),
    el("td", {}, r.location),
    el("td", { class: "item" }, el("i", { class: `dot c-${r.classification || "unknown"}` }), r.item ?? "?"),
    el("td", {}, r.receiver ?? "?"),
    el("td", {}, r.sphere ?? "Blocked"),
  )));
  const go = $("#pv-go");
  go.textContent = `${verb} ${plural(n, "location")}`;
  go.classList.toggle("dry", p.dry_run);
  go.disabled = false;
  $("#pv-error").hidden = true;
  $("#preview").showModal();
  go.focus();
}

async function executePreview() {
  const p = ui.preview;
  const go = $("#pv-go");
  go.disabled = true;
  try {
    const r = await api("/api/execute", { preview_id: p.id });
    $("#preview").close();
    toast(r.dry_run ? `Logged ${plural(r.count, "location")} (dry run)` : `Sent ${plural(r.count, "location")}`);
    refresh();
  } catch (e) {
    $("#pv-error").textContent = e.message;
    $("#pv-error").hidden = false;
  }
}

// ------------------------------------------------------------------ auto mode

function clockTime(epochSeconds) {
  return `around ${new Date(epochSeconds * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
}

function minutesUntil(epochSeconds) {
  const m = Math.round((epochSeconds * 1000 - Date.now()) / 60000);
  return m <= 0 ? "any moment" : `in ${plural(m, "minute")}`;
}

async function loadAuto() {
  ui.auto = await api("/api/auto");
  renderAuto();
}

function renderAuto() {
  const a = ui.auto;
  const s = a.settings;
  const live = ui.status && !ui.status.dry_run;
  let state = "Paused";
  if (s.enabled) {
    if (a.waiting === "Waiting for the next send" && a.next_at) state = `Next send ${clockTime(a.next_at)}`;
    else if (a.resumes_at) state = `${a.waiting}, sending again ${clockTime(a.resumes_at)}`;
    else state = a.waiting;
  }
  $("#auto-state").textContent = state;
  const detail = [];
  if (s.enabled && a.next_at && a.waiting === "Waiting for the next send") detail.push(`That is ${minutesUntil(a.next_at)}.`);
  if (s.enabled && !live) detail.push("Dry run is on, so auto sends are only logged.");
  if (a.last) {
    const when = new Date(a.last.at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    const what = a.last.location ?? `location ${a.last.location_id}`;
    detail.push(a.last.status === "failed" ? `Last attempt at ${when} failed: ${a.last.error}` :
      `Last ${a.last.status === "dry_run" ? "logged" : "sent"}: ${what} at ${when}.`);
  }
  $("#auto-detail").textContent = detail.join(" ");
  $("#auto-hour").textContent = s.max_per_hour ? `${a.sent_last_hour} of ${s.max_per_hour}` : String(a.sent_last_hour);
  $("#auto-day").textContent = s.max_per_day ? `${a.sent_last_day} of ${s.max_per_day}` : String(a.sent_last_day);
  $("#auto-cands").textContent = String(a.candidates);
  const toggle = $("#auto-toggle");
  toggle.textContent = s.enabled ? "Pause auto mode" : "Start auto mode";
  toggle.classList.toggle("pause", s.enabled);
  toggle.classList.toggle("dry", !live);
  if (!ui.autoDirty) {
    $("#a-interval").value = s.interval_minutes;
    $("#a-jitter").value = s.jitter_percent;
    $("#a-strategy").value = s.strategy;
    $("#a-excluded").value = s.excluded;
    $("#a-hour").value = s.max_per_hour;
    $("#a-day").value = s.max_per_day;
    $("#a-approx").checked = s.allow_approximate;
  }
}

async function toggleAuto() {
  const enable = !ui.auto.settings.enabled;
  if (enable && ui.status && !ui.status.dry_run &&
      !confirm("Start auto mode with dry run off? It will send locations to the multiworld for real, one at a time.")) return;
  try {
    ui.auto = await api("/api/auto", { enabled: enable });
    toast(enable ? "Auto mode started" : "Auto mode paused");
    renderAuto();
    refresh();
  } catch (e) { toast(e.message, true); }
}

async function saveAuto(e) {
  e.preventDefault();
  const body = {
    interval_minutes: Number($("#a-interval").value),
    jitter_percent: Number($("#a-jitter").value),
    strategy: $("#a-strategy").value,
    excluded: $("#a-excluded").value,
    max_per_hour: Number($("#a-hour").value),
    max_per_day: Number($("#a-day").value),
    allow_approximate: $("#a-approx").checked,
  };
  try {
    ui.auto = await api("/api/auto", body);
    ui.autoDirty = false;
    $("#auto-saved").textContent = "Settings saved";
    renderAuto();
  } catch (err) { $("#auto-saved").textContent = err.message; }
}

// ------------------------------------------------------------------ setup

const KIND_SINGLE = { players: "player_file", spoilers: "spoiler_file" };

function draftFrom(setup) {
  return {
    how: setup.room_url || !setup.server ? "room" : "server",
    room_url: setup.room_url || "",
    server: setup.server || "",
    slot: setup.slot || "",
    game: setup.game || "",
    password: "",
    clearPassword: false,
    player_file: setup.player_file,
    apworlds: new Set(setup.apworlds),
    spoiler_file: setup.spoiler_file,
    overrides: Object.keys(setup.option_overrides || {}).length
      ? Object.entries(setup.option_overrides).map(([k, v]) => `${k}: ${JSON.stringify(v)}`).join("\n") : "",
  };
}

function openSetup() {
  ui.setupOpen = true;
  document.body.classList.add("setup-mode");
  $("#setup").hidden = false;
  loadSetup().catch((e) => toast(e.message, true));
}

function closeSetup() {
  ui.setupOpen = false;
  document.body.classList.remove("setup-mode");
  $("#setup").hidden = true;
  refresh();
}

async function loadSetup() {
  ui.setup = await api("/api/setup");
  if (!ui.setupDirty || !ui.draft) ui.draft = draftFrom(ui.setup.setup);
  renderSetup();
}

function filesOf(kind) { return ui.setup ? ui.setup.files[kind] : []; }

function renderSetup() {
  const v = ui.setup, d = ui.draft;
  if (!v || !d) return;
  $("#close-setup").hidden = !v.configured;
  const problems = $("#setup-problems");
  problems.replaceChildren(...v.problems.map((p) => el("li", {}, p)));
  $("#ap-version").textContent = v.ap_version;

  const stale = filesOf("worlds").filter((f) => f.load && f.load.status === "superseded" && f.in_use);
  $("#restart-note").hidden = !(stale.length || v.restart_pending);
  if (stale.length) $("#restart-text").textContent = `${stale.map((f) => f.name).join(", ")}: ${stale[0].load.message}.`;

  for (const r of document.querySelectorAll('input[name="how"]')) r.checked = r.value === d.how;
  $("#how-room").hidden = d.how !== "room";
  $("#how-server").hidden = d.how !== "server";
  setValue("#s-room", d.room_url);
  setValue("#s-server", d.server);
  setValue("#s-slot", d.slot);
  setValue("#s-game", d.game);
  setValue("#s-overrides", d.overrides);
  $("#s-password-hint").textContent = v.setup.password_set
    ? "A password is saved. Leave this empty to keep it." : "Leave empty if the room has none.";
  $("#s-password-clear-wrap").hidden = !v.setup.password_set;
  $("#s-password-clear").checked = d.clearPassword;
  $("#game-list").replaceChildren(...v.games.map((g) => el("option", { value: g })));

  renderSlotList();
  for (const kind of ["players", "worlds", "spoilers"]) renderFiles(kind);
  const gameKnown = !d.game || v.games.includes(d.game) ||
    filesOf("worlds").some((f) => d.apworlds.has(f.name) && f.game === d.game);
  $("#setup-note").textContent = gameKnown ? "" :
    `No world for ${d.game} yet: upload its apworld to see logic. Sending by hand still works without it.`;
}

function setValue(sel, value) {
  const node = $(sel);
  if (document.activeElement !== node && node.value !== value) node.value = value;
}

function renderSlotList() {
  const d = ui.draft;
  const players = ui.roomPlayers;
  $("#slot-pick").hidden = !players || d.how !== "room";
  if (!players) return;
  $("#slot-list").replaceChildren(...players.map((p) =>
    el("label", {},
      el("input", { type: "radio", name: "slot-choice", value: p.name, checked: p.name === d.slot,
                    onchange: () => chooseSlot(p.name, p.game) }),
      el("span", {}, p.name), el("span", { class: "game" }, p.game))));
}

function chooseSlot(name, game) {
  const d = ui.draft;
  d.slot = name;
  d.game = game;
  ui.setupDirty = true;
  // Pick the files that go with this slot when there is an obvious match.
  const yaml = filesOf("players").find((f) => (f.players || []).some((p) => p.name === name));
  if (yaml) d.player_file = yaml.name;
  for (const w of filesOf("worlds")) if (w.game === game) d.apworlds.add(w.name);
  renderSetup();
}

function fileInfo(kind, f) {
  if (f.error) return { text: f.error, bad: true };
  if (kind === "players") {
    return { text: f.players.map((p) => `${p.name} (${p.games.join(" or ") || "no game"})`).join(", ") };
  }
  if (kind === "spoilers") {
    return { text: `Seed ${f.seed}, Archipelago ${f.ap_version}, ${plural(f.players.length, "player")}` };
  }
  const bits = [f.game || "Unknown game"];
  if (f.world_version) bits.push(`version ${f.world_version}`);
  if (f.load && f.load.status !== "loaded") return { text: `${bits.join(", ")}. ${f.load.message}.`, bad: f.load.status !== "builtin" };
  if (f.load) bits.push("loaded");
  return { text: bits.join(", ") };
}

function isChosen(kind, name) {
  const d = ui.draft;
  return kind === "worlds" ? d.apworlds.has(name) : d[KIND_SINGLE[kind]] === name;
}

function toggleChosen(kind, name) {
  const d = ui.draft;
  if (kind === "worlds") { if (d.apworlds.has(name)) d.apworlds.delete(name); else d.apworlds.add(name); }
  else d[KIND_SINGLE[kind]] = d[KIND_SINGLE[kind]] === name ? null : name;
  ui.setupDirty = true;
  renderSetup();
}

function renderFiles(kind) {
  const list = $(`#files-${kind}`);
  list.replaceChildren(...filesOf(kind).map((f) => {
    const chosen = isChosen(kind, f.name);
    const info = fileInfo(kind, f);
    return el("li", { class: chosen ? "chosen" : "" },
      el("input", { type: kind === "worlds" ? "checkbox" : "radio", name: `use-${kind}`, checked: chosen,
                    "aria-label": `Use ${f.name}`, onclick: (e) => { e.preventDefault(); toggleChosen(kind, f.name); } }),
      el("span", { class: "fname" }, f.name),
      el("button", { type: "button", class: "btn", disabled: f.in_use,
                     title: f.in_use ? "In use by the saved setup" : null,
                     onclick: () => deleteFile(kind, f.name) }, "Delete"),
      el("span", { class: info.bad ? "finfo bad" : "finfo" }, info.text));
  }));
}

async function deleteFile(kind, name) {
  if (!confirm(`Delete ${name}?`)) return;
  try {
    const res = await fetch(`/api/files/${kind}/${encodeURIComponent(name)}`, { method: "DELETE", headers: { "X-Standin": "1" } });
    if (!res.ok) throw new Error((await res.json()).detail || res.statusText);
    if (isChosen(kind, name)) toggleChosen(kind, name);
    toast(`Deleted ${name}`);
    await loadSetup();
  } catch (e) { toast(e.message, true); }
}

async function uploadFiles(kind, fileList) {
  for (const file of fileList) {
    try {
      const res = await fetch(`/api/files/${kind}?name=${encodeURIComponent(file.name)}`,
        { method: "POST", headers: { "X-Standin": "1", "Content-Type": "application/octet-stream" }, body: file });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(`${file.name}: ${body.detail || res.statusText}`);
      autoChoose(kind, body);
      toast(`Uploaded ${file.name}`);
    } catch (e) { toast(e.message, true); }
  }
  await loadSetup();
}

function autoChoose(kind, f) {
  const d = ui.draft;
  ui.setupDirty = true;
  if (kind === "players") {
    const me = f.players.find((p) => p.name === d.slot);
    if (me || (!d.slot && f.players.length === 1)) {
      d.player_file = f.name;
      if (!d.slot) d.slot = f.players[0].name;
      if (!d.game && (me || f.players[0]).games.length === 1) d.game = (me || f.players[0]).games[0];
    }
  } else if (kind === "worlds") {
    if (!d.game || f.game === d.game) d.apworlds.add(f.name);
  } else {
    d.spoiler_file = f.name;
  }
}

async function lookUpRoom() {
  const btn = $("#s-lookup");
  btn.disabled = true;
  try {
    const r = await api("/api/setup/room", { room_url: $("#s-room").value.trim() });
    ui.roomPlayers = r.players;
    renderSetup();
  } catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; }
}

async function saveSetup(e) {
  e.preventDefault();
  const d = ui.draft;
  const body = {
    room_url: d.how === "room" ? d.room_url.trim() || null : null,
    server: d.how === "server" ? d.server.trim() || null : null,
    slot: d.slot.trim() || null,
    game: d.game.trim() || null,
    password: d.clearPassword ? "" : (d.password ? d.password : null),
    player_file: d.player_file,
    apworlds: [...d.apworlds],
    spoiler_file: d.spoiler_file,
    option_overrides: d.overrides,
  };
  const wasConfigured = ui.setup && ui.setup.configured;
  const btn = e.submitter || $("#setup-form button[type=submit]");
  btn.disabled = true;
  $("#setup-note").textContent = "Saving…";
  try {
    ui.setup = await api("/api/setup", body);
    ui.setupDirty = false;
    ui.draft = draftFrom(ui.setup.setup);
    $("#s-password").value = "";
    renderSetup();
    if (ui.setup.configured && !ui.setup.problems.length) {
      toast(wasConfigured ? "Setup saved" : "Setup saved, connecting");
      closeSetup();
    } else {
      $("#setup-note").textContent = "Saved. Fill in what is missing above to connect.";
    }
  } catch (err) { $("#setup-note").textContent = err.message; }
  finally { btn.disabled = false; }
}

async function restartService() {
  if (!confirm("Restart the service? It reconnects to the multiworld after a few seconds.")) return;
  let boot;
  try { boot = (await api("/healthz")).boot; await api("/api/restart", {}); } catch (e) { toast(e.message, true); return; }
  $("#restart-text").textContent = "Restarting…";
  $("#restart-btn").disabled = true;
  for (let i = 0; i < 90; i++) {
    await new Promise((r) => setTimeout(r, 1000));
    try { if ((await api("/healthz")).boot !== boot) { location.reload(); return; } } catch (_) { /* still down */ }
  }
  toast("The service did not come back. Check that it is running.", true);
}

function wireSetup() {
  $("#open-setup").addEventListener("click", openSetup);
  $("#close-setup").addEventListener("click", closeSetup);
  $("#s-lookup").addEventListener("click", lookUpRoom);
  $("#restart-btn").addEventListener("click", restartService);
  $("#setup-form").addEventListener("submit", saveSetup);
  for (const r of document.querySelectorAll('input[name="how"]')) {
    r.addEventListener("change", () => { ui.draft.how = r.value; ui.setupDirty = true; renderSetup(); });
  }
  const bind = (sel, key, after) => $(sel).addEventListener("input", (e) => {
    ui.draft[key] = e.target.type === "checkbox" ? e.target.checked : e.target.value;
    ui.setupDirty = true;
    if (after) after();
  });
  bind("#s-room", "room_url", () => { ui.roomPlayers = null; renderSlotList(); });
  bind("#s-server", "server");
  bind("#s-slot", "slot", renderSlotList);
  bind("#s-game", "game");
  bind("#s-password", "password");
  bind("#s-password-clear", "clearPassword");
  bind("#s-overrides", "overrides");
  for (const input of document.querySelectorAll("input[data-upload]")) {
    input.addEventListener("change", () => { uploadFiles(input.dataset.upload, [...input.files]); input.value = ""; });
  }
}

// ------------------------------------------------------------------ refresh loop

let refreshing = false;
let again = false;
async function refresh() {
  if (refreshing) { again = true; return; }
  refreshing = true;
  try {
    const status = await api("/api/status");
    ui.status = status;
    if (!status.configured) {
      renderStatus();
      if (!ui.setupOpen) openSetup(); else await loadSetup();
      return;
    }
    if (ui.setupOpen) await loadSetup();
    const [locs, players] = await Promise.all([api("/api/locations"), api("/api/players")]);
    const playersChanged = JSON.stringify(players) !== JSON.stringify(ui.players);
    ui.status = status; ui.rows = locs.rows; ui.players = players;
    renderStatus();
    renderReceivers();
    renderTable();
    if (playersChanged) renderUnblockPlayers();
    if (ui.tab === "log") await loadLog();
    else if (ui.tab === "auto") await loadAuto();
    else if ($("#unblock-player").value) await loadUnblock();
  } catch (e) {
    $("#conn").dataset.state = "down";
    $("#conn-text").textContent = `Service unreachable: ${e.message}`;
  } finally {
    refreshing = false;
    if (again) { again = false; setTimeout(refresh, 100); }
  }
}

let pending = null;
function scheduleRefresh() {
  clearTimeout(pending);
  pending = setTimeout(refresh, 250);
}

function connectEvents() {
  const es = new EventSource("/api/events");
  es.addEventListener("change", scheduleRefresh);
  es.onerror = () => { /* EventSource reconnects by itself */ };
}

// ------------------------------------------------------------------ wiring

function wire() {
  $("#search").addEventListener("input", (e) => { ui.filter.text = e.target.value.trim().toLowerCase(); renderTable(); });
  $("#f-logic").addEventListener("change", (e) => { ui.filter.logic = e.target.value; renderTable(); });
  $("#f-receiver").addEventListener("change", (e) => { ui.filter.receiver = e.target.value; renderTable(); });
  for (const chip of document.querySelectorAll(".chip")) {
    chip.addEventListener("click", () => {
      const c = chip.dataset.class;
      if (ui.filter.classes.has(c)) ui.filter.classes.delete(c); else ui.filter.classes.add(c);
      chip.setAttribute("aria-pressed", String(ui.filter.classes.has(c)));
      renderTable();
    });
  }
  for (const btn of document.querySelectorAll("th button[data-sort]")) {
    btn.addEventListener("click", () => {
      const key = btn.dataset.sort;
      ui.sort = { key, dir: ui.sort.key === key ? -ui.sort.dir : 1 };
      renderTable();
    });
  }
  $("#sphere-form").addEventListener("submit", (e) => {
    e.preventDefault();
    openPreview({ kind: "sphere", sphere: Number($("#sphere-input").value) });
  });
  $("#dry-toggle").addEventListener("change", async (e) => {
    const wantDry = e.target.checked;
    const autoOn = ui.status?.auto?.enabled;
    const question = autoOn
      ? "Turn off dry run? Auto mode is running and will start sending locations to the multiworld for real."
      : "Turn off dry run? From now on, confirmed sends go to the multiworld for real.";
    if (!wantDry && !confirm(question)) {
      e.target.checked = true;
      return;
    }
    try { await api("/api/settings", { dry_run: wantDry }); toast(wantDry ? "Dry run on" : "Dry run off: sends are live"); }
    catch (err) { e.target.checked = !wantDry; toast(err.message, true); }
    refresh();
  });
  $("#pv-go").addEventListener("click", (e) => { e.preventDefault(); executePreview(); });
  $("#unblock-player").addEventListener("change", loadUnblock);
  for (const name of TABS) $(`#tab-${name}`).addEventListener("click", () => showTab(name));
  $("#auto-badge").addEventListener("click", () => showTab("auto"));
  $("#auto-toggle").addEventListener("click", toggleAuto);
  $("#auto-form").addEventListener("input", () => { ui.autoDirty = true; $("#auto-saved").textContent = ""; });
  $("#auto-form").addEventListener("submit", saveAuto);
  setInterval(() => { if (ui.auto) renderAuto(); }, 15000);
}

const TABS = ["unblock", "auto", "log"];
function showTab(name) {
  ui.tab = name;
  for (const t of TABS) {
    $(`#tab-${t}`).setAttribute("aria-selected", String(t === name));
    $(`#panel-${t}`).hidden = t !== name;
  }
  const load = { unblock: loadUnblock, auto: loadAuto, log: loadLog }[name];
  Promise.resolve(load()).catch((err) => toast(err.message, true));
}

wire();
wireSetup();
loadUnblock();
refresh();
connectEvents();
