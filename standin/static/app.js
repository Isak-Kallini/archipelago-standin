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
  const statusText = { sent: "Sent", dry_run: "Dry run", failed: "Failed", pending: "Pending" };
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

// ------------------------------------------------------------------ refresh loop

let refreshing = false;
let again = false;
async function refresh() {
  if (refreshing) { again = true; return; }
  refreshing = true;
  try {
    const [status, locs, players] = await Promise.all([api("/api/status"), api("/api/locations"), api("/api/players")]);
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
loadUnblock();
refresh();
connectEvents();
