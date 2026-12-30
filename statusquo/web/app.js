// StatusQuo web app. No build step, no framework.
// Sign-in talks to Firebase Auth's REST API (the local emulator, or real Firebase later).
// The API only trusts the Firebase ID token we send; it never takes a person id from us.
// Everything the server or the model returns is written with textContent, never innerHTML.
"use strict";

const $ = (id) => document.getElementById(id);
let CFG = null;
let ME = null;
const SESSION_KEY = "statusquo.session";

const ROLE = { director: "Director", em: "Eng manager", pm: "Product manager", dev: "Engineer", designer: "Designer" };
const VERDICT = { on_track: "On track", at_risk: "At risk", off_track: "Off track", shipped: "Shipped",
                  shipped_late: "Shipped late", unknown: "Unknown" };
const SUGGEST = {
  director: ["What needs my attention first?", "Give me a status check on Mobile approvals", "What's blocking the Billing team right now?",
             "Is SSO + SCIM on track?", "Which features will miss their dates?"],
  default: ["What should I work on first?", "What's the status of my features?", "What's blocking us right now?", "Are any dates slipping?"],
};

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined && text !== null) e.textContent = String(text);
  return e;
}

// ------------------------------------------------------------------ Firebase Auth (REST)
function authUrl(service, path) {
  const fb = CFG.firebase;
  const base = fb.emulatorUrl ? `${fb.emulatorUrl.replace(/\/$/, "")}/${service}` : `https://${service}`;
  return `${base}${path}?key=${encodeURIComponent(fb.apiKey)}`;
}

async function signIn(email, password) {
  const r = await fetch(authUrl("identitytoolkit.googleapis.com", "/v1/accounts:signInWithPassword"), {
    method: "POST", headers: { "content-type": "application/json" },
    body: JSON.stringify({ email, password, returnSecureToken: true }),
  });
  const d = await r.json();
  if (!r.ok) throw new Error((d.error && d.error.message) || "sign-in failed");
  saveSession(d.idToken, d.refreshToken, d.expiresIn);
}

async function refresh() {
  const s = loadSession();
  if (!s) return false;
  const r = await fetch(authUrl("securetoken.googleapis.com", "/v1/token"), {
    method: "POST", headers: { "content-type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ grant_type: "refresh_token", refresh_token: s.refreshToken }),
  });
  if (!r.ok) return false;
  const d = await r.json();
  saveSession(d.id_token, d.refresh_token, d.expires_in);
  return true;
}

function saveSession(idToken, refreshToken, expiresIn) {
  sessionStorage.setItem(SESSION_KEY, JSON.stringify({
    idToken, refreshToken, exp: Date.now() + (Number(expiresIn) - 60) * 1000 }));
}
function loadSession() {
  try { return JSON.parse(sessionStorage.getItem(SESSION_KEY)); } catch { return null; }
}
function clearSession() { sessionStorage.removeItem(SESSION_KEY); }

async function api(path, opts = {}, retry = true) {
  let s = loadSession();
  if (s && Date.now() > s.exp) { await refresh(); s = loadSession(); }
  const headers = { ...(opts.headers || {}) };
  if (s) headers.authorization = `Bearer ${s.idToken}`;
  const r = await fetch(path, { ...opts, headers });
  if (r.status === 401 && retry && await refresh()) return api(path, opts, false);
  const d = await r.json().catch(() => ({}));
  if (!r.ok) { const e = new Error(d.detail ? (typeof d.detail === "string" ? d.detail : JSON.stringify(d.detail)) : r.statusText); e.status = r.status; throw e; }
  return d;
}

// ------------------------------------------------------------------ sign-in screen
function renderSignin() {
  $("app").hidden = true;
  $("signin").hidden = false;
  const demo = CFG.demo;
  $("demo-block").hidden = !demo;
  $("email-heading").textContent = demo ? "Or sign in with email" : "Sign in with email";
  if (!demo) return;
  const box = $("people");
  box.replaceChildren();
  const teams = {};
  for (const p of demo.people) (teams[p.team || "leadership"] ||= []).push(p);
  for (const [team, ps] of Object.entries(teams)) {
    const g = el("div", "team");
    g.append(el("div", "team-name", team));
    for (const p of ps) {
      const b = el("button", "person");
      b.type = "button";
      b.append(el("span", "pname", p.display_name), el("span", "prole", ROLE[p.role] || p.role));
      b.addEventListener("click", () => doSignIn(p.email, demo.password));
      g.append(b);
    }
    box.append(g);
  }
}

async function doSignIn(email, password) {
  $("login-error").textContent = "";
  try {
    await signIn(email, password);
    await enterApp();
  } catch (e) {
    $("login-error").textContent = `Couldn't sign in: ${e.message}`;
  }
}

// ------------------------------------------------------------------ app screen
async function enterApp() {
  ME = await api("/api/me");
  $("signin").hidden = true;
  $("app").hidden = false;
  $("who-name").textContent = ME.name;
  $("who-role").textContent = ROLE[ME.role] || ME.role;

  const scope = $("scope");
  scope.replaceChildren();
  if (!ME.features.length) scope.append(el("li", "none", "No features"));
  for (const f of ME.features) scope.append(el("li", null, f.connected ? `${f.name} (live GitHub)` : f.name));

  const sg = $("suggestions");
  sg.replaceChildren();
  const live = ME.features.filter((f) => f.connected).map((f) => `What's happening in the ${f.name} repo?`);
  for (const q of [...(ME.role === "director" ? SUGGEST.director : SUGGEST.default), ...live]) {
    const b = el("button", "suggest", q);
    b.type = "button";
    b.addEventListener("click", () => sendQuestion(q));
    sg.append(b);
  }
  $("welcome-title").textContent = `Hi ${ME.name.split(" ")[0]}, what do you want to check?`;
  newChat();
  CURRENT_MEETING = null;
  $("meeting-detail").replaceChildren(el("p", "muted", "Pick a meeting to draft tickets from it."));
  const ctx = $("up-context");
  ctx.replaceChildren();
  if (ME.team) { const o = el("option", null, `Team: ${ME.team}`); o.value = ME.team; ctx.append(o); }
  for (const f of ticketFeatures()) { const o = el("option", null, f.name); o.value = f.id; ctx.append(o); }
  showView(VIEW);
  loadEngine();
}

// ------------------------------------------------------------------ views
let VIEW = "chat";
let CURRENT_MEETING = null;
const KIND = { standup: "Standup", kickoff: "Kickoff", design: "Design review", director_review: "Director review",
               empm_sync: "EM/PM sync", upload: "Uploaded" };

function showView(v) {
  VIEW = v;
  for (const t of document.querySelectorAll(".tab")) {
    const on = t.dataset.view === v;
    t.classList.toggle("active", on);
    if (on) t.setAttribute("aria-current", "page"); else t.removeAttribute("aria-current");
  }
  for (const name of ["chat", "meetings", "jira", "connections"]) $(`view-${name}`).hidden = name !== v;
  closeSource();
  if (v === "meetings") loadMeetings();
  if (v === "jira") loadJira();
  if (v === "connections") loadConnections();
}

// Connected GitHub repositories have no Jira project, so tickets can't be filed on them.
function ticketFeatures() { return ME.features.filter((f) => !f.connected); }
function featureName(fid) {
  const f = (ME.features || []).find((x) => x.id === fid);
  return f ? f.name : fid;
}
function personName(pid) {
  for (const list of Object.values(ME.assignable || {})) {
    const p = list.find((x) => x.id === pid);
    if (p) return p.name;
  }
  return pid;
}

async function loadMeetings() {
  const box = $("meeting-items");
  box.replaceChildren(el("p", "muted small", "Loading…"));
  try {
    const { meetings } = await api("/api/meetings");
    box.replaceChildren();
    if (!meetings.length) box.append(el("p", "muted", "No meetings with parts you can see."));
    for (const m of meetings) {
      const b = el("button", "meeting");
      b.type = "button";
      b.dataset.id = m.id;
      const d = m.drafts || {};
      const counts = [d.draft && `${d.draft} to review`, d.approved && `${d.approved} approved`].filter(Boolean).join(", ");
      b.append(el("div", "mt", m.title),
               el("div", "mm", `${day(m.at)} · ${KIND[m.kind] || m.kind}${counts ? " · " + counts : ""}`));
      b.addEventListener("click", () => openMeeting(m));
      box.append(b);
    }
    markCurrentMeeting();
  } catch (e) {
    box.replaceChildren(el("p", "error", `Error: ${e.message}`));
  }
}

// By id: every standup in a series has the same title.
function markCurrentMeeting() {
  for (const b of document.querySelectorAll(".meeting")) {
    const on = b.dataset.id === CURRENT_MEETING;
    b.classList.toggle("active", on);
    if (on) b.setAttribute("aria-current", "true"); else b.removeAttribute("aria-current");
  }
}

async function openMeeting(m) {
  CURRENT_MEETING = m.id;
  markCurrentMeeting();
  const box = $("meeting-detail");
  box.replaceChildren(el("p", "muted", "Loading…"));
  try {
    const d = await api(`/api/meetings/${encodeURIComponent(m.id)}`);
    if (CURRENT_MEETING === m.id) renderMeeting(m, d);      // another one may have been picked meanwhile
  } catch (e) {
    if (CURRENT_MEETING === m.id) box.replaceChildren(el("p", "error", `Error: ${e.message}`));
  }
}

function renderMeeting(m, d, run) {
  const box = $("meeting-detail");
  box.replaceChildren();
  const head = el("div", "detail-head");
  head.append(el("h3", null, m.title),
              el("div", "muted small", `${day(m.at)} · ${KIND[m.kind] || m.kind} · ` +
                 `${d.segments.length} part(s) you can see · about ${m.features.map(featureName).join(", ")}`));
  const segs = el("details", "segments");
  segs.append(el("summary", null, "Transcript (only the parts about your features)"));
  for (const s of d.segments) segs.append(el("pre", null, s.text));
  head.append(segs);
  const row = el("div", "run-row");
  const go = el("button", null, "Draft tickets");
  go.type = "button";
  row.append(go);
  if (run) {
    const parts = [`${run.run.extractor}`, `${run.drafts.length} draft(s)`, `${run.dropped.length} dropped by checks`,
                   `${run.audit.db_queries} DB reads`, `${run.audit.ms} ms`];
    if (run.cost) parts.push(`$${run.cost.usd.toFixed(4)}`);
    row.append(el("span", null, parts.join(" · ")));
  }
  head.append(row);
  if (run?.fallback) head.append(el("p", "fallback", fallbackText(run.fallback, "drafts")));
  if (run?.missed_blockers?.length) {
    const box = el("div", "differs");
    section(box, "Blockers in the transcript with no draft", run.missed_blockers, (b) =>
      el("li", null, `"${b.quote}" (${b.blocks.join(", ")})`));
    head.append(box);
  }
  go.addEventListener("click", async () => {
    go.disabled = true;
    const stop = waiting(go, "Drafting…");
    try {
      const r = await api(`/api/meetings/${encodeURIComponent(m.id)}/drafts`, {
        method: "POST", headers: { "content-type": "application/json" }, body: "{}" });
      const fresh = await api(`/api/meetings/${encodeURIComponent(m.id)}`);
      if (CURRENT_MEETING === m.id) renderMeeting(m, fresh, r);
      loadMeetings();
    } catch (e) {
      go.disabled = false;
      go.textContent = "Draft tickets";
      row.append(el("span", "error", `Error: ${e.message}`));
    } finally {
      stop();
      loadEngine();
    }
  });
  box.append(head);
  const segById = Object.fromEntries(d.segments.map((s) => [s.id, s]));
  const open = d.drafts.filter((x) => x.status === "draft");
  const done = d.drafts.filter((x) => x.status !== "draft");
  if (!d.drafts.length) box.append(el("p", "muted", "No drafts yet."));
  if (open.length) box.append(el("h4", null, `To review (${open.length})`));
  for (const x of open) box.append(renderDraft(x, segById, m));
  if (done.length) box.append(el("h4", null, `Decided (${done.length})`));
  for (const x of done) box.append(renderDraft(x, segById, m));
}

function field(label, input) {
  const l = el("label", null, label);
  l.append(input);
  return l;
}

function renderDraft(x, segById, m) {
  const card = el("div", `draft ${x.status}`);
  const top = el("div", "top");
  top.append(el("span", `tag ${x.kind === "blocker" ? "bad" : "ok"}`, x.kind === "blocker" ? "blocker" : "action item"),
             el("span", "chip", featureName(x.feature)));
  if (x.existing_ticket) top.append(el("span", "tag warn", `already tracked as ${x.existing_ticket}`));
  else if (x.duplicate_hint) top.append(el("span", "tag warn", `looks like ${x.duplicate_hint}`));
  if (x.kind === "blocker" && !x.existing_ticket && x.status !== "approved") top.append(el("span", "tag bad", "no ticket yet"));
  if (x.blocks && x.blocks.length) top.append(el("span", "muted small", `blocks ${x.blocks.join(", ")}`));
  if (x.confidence) top.append(el("span", "muted small", `${x.confidence} confidence`));
  card.append(top);

  if (x.status !== "draft") {
    card.append(el("strong", null, x.summary));
    const who = personName(x.decided_by);
    if (x.status === "approved" && x.jira) card.append(jiraProgress(x, who, m));
    else card.append(el("div", "decided", x.status === "approved"
      ? `Approved by ${who} as ${x.issue_key}${x.edits ? " (edited: " + Object.keys(x.edits).join(", ") + ")" : ""}`
      : `Rejected by ${who}${x.decision_note ? ": " + x.decision_note : ""}`));
    return card;
  }

  const summary = el("input", "summary-in");
  summary.value = x.summary;
  summary.maxLength = 120;
  card.append(summary);
  const grid = el("div", "grid");
  const type = el("select");
  for (const t of ["Story", "Task", "Bug"]) { const o = el("option", null, t); o.value = t; o.selected = t === x.issuetype; type.append(o); }
  const feat = el("select");
  for (const f of ticketFeatures()) { const o = el("option", null, f.name); o.value = f.id; o.selected = f.id === x.feature; feat.append(o); }
  const who = el("select");
  const fillWho = () => {
    const cur = who.value || x.assignee || "";
    who.replaceChildren();
    const none = el("option", null, "Unassigned");
    none.value = "";
    who.append(none);
    for (const p of (ME.assignable[feat.value] || [])) { const o = el("option", null, p.name); o.value = p.id; o.selected = p.id === cur; who.append(o); }
  };
  fillWho();
  feat.addEventListener("change", fillWho);
  const est = el("input");
  est.type = "number"; est.min = "0.5"; est.max = "60"; est.step = "0.5";
  est.value = x.estimate_days ?? "";
  const due = el("input");
  due.type = "date";
  due.value = x.due_date || "";
  grid.append(field("Type", type), field("Feature", feat), field("Assignee", who), field("Estimate (days)", est), field("Due", due));
  card.append(grid);
  const desc = el("textarea");
  desc.rows = 3;
  desc.value = x.description || "";
  card.append(field("Description", desc));
  if (x.quote) {
    const q = el("div", "quote", `“${x.quote}”`);
    q.append(cites(x.citations, Object.fromEntries((x.citations || []).map((c) => {
      const s = segById[c];
      return [c, s ? { source: "meeting", at: s.at, title: s.title, text: s.text } : null];
    }).filter(([, v]) => v))));
    card.append(q);
  }
  const actions = el("div", "actions");
  const ok = el("button", null, "Approve and create ticket");
  const no = el("button", "reject", x.existing_ticket || x.duplicate_hint ? "Reject (duplicate)" : "Reject");
  ok.type = no.type = "button";
  const msg = el("span", "small");
  actions.append(ok, no, msg);
  card.append(actions);

  ok.addEventListener("click", async () => {
    const body = {};
    const put = (k, v, orig) => { if ((v ?? null) !== (orig ?? null)) body[k] = v; };
    put("summary", summary.value.trim(), x.summary);
    put("description", desc.value, x.description || "");
    put("issuetype", type.value, x.issuetype);
    put("feature", feat.value, x.feature);
    put("assignee", who.value || null, x.assignee);
    put("estimate_days", est.value === "" ? null : Number(est.value), x.estimate_days);
    put("due_date", due.value || null, x.due_date);
    ok.disabled = no.disabled = true;
    try {
      const r = await api(`/api/drafts/${encodeURIComponent(x.id)}/approve`, {
        method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body) });
      msg.textContent = r.issue ? `Created ${r.issue.key}` : "Approved";
      if (CURRENT_MEETING === m.id) openMeeting(m);
      loadMeetings();
    } catch (e) {
      ok.disabled = no.disabled = false;
      msg.className = "small error";
      msg.textContent = e.message;
    }
  });
  no.addEventListener("click", async () => {
    ok.disabled = no.disabled = true;
    const note = x.existing_ticket ? `duplicate of ${x.existing_ticket}` : x.duplicate_hint ? `duplicate of ${x.duplicate_hint}` : null;
    try {
      await api(`/api/drafts/${encodeURIComponent(x.id)}/reject`, {
        method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ note }) });
      if (CURRENT_MEETING === m.id) openMeeting(m);
      loadMeetings();
    } catch (e) {
      ok.disabled = no.disabled = false;
      msg.className = "small error";
      msg.textContent = e.message;
    }
  });
  return card;
}

// Real Jira only: the ticket is created in the background, so say how that is going.
function jiraProgress(x, who, m) {
  const j = x.jira;
  const box = el("div", "decided", `Approved by ${who}${x.edits ? " (edited: " + Object.keys(x.edits).join(", ") + ")" : ""}. `);
  if (j.state === "created") {
    box.append("Created in Jira as ", jiraLink(x.issue_key, j.url), ".");
    if (j.warning) box.append(el("div", "small error", j.warning));
  } else if (j.state === "failed") {
    box.append(el("div", "small error", `Jira refused the ticket: ${j.error}`));
    const again = el("button", "reject", "Try again");
    again.type = "button";
    again.addEventListener("click", async () => {
      again.disabled = true;
      try { await api(`/api/drafts/${encodeURIComponent(x.id)}/retry`, { method: "POST" }); } catch { /* shown on reload */ }
      if (CURRENT_MEETING === m.id) openMeeting(m);
    });
    box.append(again);
  } else {
    box.append(j.error ? `Not in Jira yet, still trying: ${j.error}` : "Creating it in Jira…");
    // Look again while this is on screen. Only this line is redrawn: other drafts may have unsaved edits.
    const look = async () => {
      if (!box.isConnected) return;
      try {
        const { drafts } = await api(`/api/drafts?meeting_id=${encodeURIComponent(m.id)}`);
        const now = drafts.find((d) => d.id === x.id);
        if (now?.jira && box.isConnected) box.replaceWith(jiraProgress(now, who, m));
      } catch { setTimeout(look, 20000); }
    };
    setTimeout(look, j.error ? 20000 : 3000);
  }
  return box;
}

// Each tool: real or sample, and when it was last read. One row for each connected account.
async function loadConnections() {
  const box = $("connections");
  box.replaceChildren(el("p", "muted", "Loading…"));
  try {
    const { connections } = await api("/api/connections");
    const t = el("table", "jira");
    const hr = el("tr");
    for (const h of ["Tool", "Data", "Account", "Items you may see", "Last read"]) hr.append(el("th", null, h));
    t.append(hr);
    for (const c of connections) {
      const rows = c.accounts.length ? c.accounts : [null];
      for (const a of rows) {
        const tr = el("tr");
        const late = c.real && (!a || !a.synced_at || a.age_s > c.late_after_s);
        const state = el("td");
        if (c.real) state.append(el("span", `tag ${a?.error ? "bad" : late ? "warn" : "ok"}`, "real"));
        if (c.sample) state.append(el("span", "tag", "sample"));
        const when = el("td", null, !c.real ? "" : a?.synced_at ? new Date(a.synced_at).toLocaleString() : "Not read yet");
        if (a?.error) when.append(el("div", "small error", `The latest attempt failed: ${a.error}`));
        tr.append(el("td", null, c.label), state, el("td", null, a ? a.account : ""), el("td", null, a ? a.items : ""), when);
        t.append(tr);
      }
    }
    box.replaceChildren(t);
  } catch (e) {
    box.replaceChildren(el("p", "error", `Error: ${e.message}`));
  }
}

// Only our own Jira site's address, which the server built, becomes a link.
function jiraLink(key, url) {
  if (!/^https:\/\/[a-z0-9-]+\.atlassian\.net\/browse\/[A-Z0-9]+-\d+$/.test(url || "")) return el("span", null, key);
  const a = el("a", null, key);
  a.href = url; a.target = "_blank"; a.rel = "noopener noreferrer";
  return a;
}

async function upload(ev) {
  ev.preventDefault();
  const msg = $("up-msg");
  msg.className = "small";
  msg.textContent = "Uploading…";
  $("up-btn").disabled = true;
  try {
    const r = await api("/api/meetings", { method: "POST", headers: { "content-type": "application/json" },
      body: JSON.stringify({ title: $("up-title").value.trim(), date: $("up-date").value,
                             context: $("up-context").value || null, text: $("up-text").value }) });
    msg.textContent = `Saved ${r.saved_segments} part(s) from ${r.lines} lines` +
      (r.dropped_segments ? `. ${r.dropped_segments} part(s) were about features outside your access and weren't saved.` : ".");
    $("up-title").value = "";
    $("up-text").value = "";
    $("up-file").value = "";
    CURRENT_MEETING = r.meeting_id;
    await loadMeetings();
    const { meetings } = await api("/api/meetings");
    const m = meetings.find((x) => x.id === r.meeting_id);
    if (m) openMeeting(m);
  } catch (e) {
    msg.className = "small error";
    msg.textContent = e.message;
  } finally {
    $("up-btn").disabled = false;
  }
}

async function loadJira() {
  const box = $("jira-table");
  box.replaceChildren(el("p", "muted", "Loading…"));
  try {
    const q = $("jira-all").checked ? "" : "?origin=statusquo";
    const { issues, sync } = await api(`/api/jira${q}`);
    box.replaceChildren();
    $("jira-sync").hidden = !sync;
    if (sync) {
      $("jira-sync").className = `small ${sync.error ? "error" : "muted"}`;
      $("jira-sync").textContent = (sync.synced_at ? `Last read from Jira ${new Date(sync.synced_at).toLocaleString()}.` : "Jira hasn't been read yet.")
        + (sync.error ? ` The latest attempt failed: ${sync.error}` : "");
    }
    if (!issues.length) {
      box.append(el("p", "muted", "No tickets created from meetings yet. Approve a draft under Meetings to tickets."));
      return;
    }
    const t = el("table", "jira");
    const hr = el("tr");
    for (const h of ["Key", "Type", "Summary", "Feature", "Status", "Assignee", "Estimate", "Reporter", "Created", "From"]) hr.append(el("th", null, h));
    t.append(hr);
    for (const i of issues) {
      const tr = el("tr");
      const src = i.source ? i.source.meeting_id : "";
      for (const v of [i.url ? jiraLink(i.key, i.url) : i.key, i.issuetype, i.summary, i.scope.map(featureName).join(", "), i.status,
                       i.assignee ? personName(i.assignee) : "Unassigned", i.estimate_days ?? "", i.reporter ? personName(i.reporter) : "",
                       day(i.created), src]) {
        const td = el("td");
        td.append(v);
        tr.append(td);
      }
      for (const n of [0, 4, 8]) tr.children[n].className = "nowrap";      // key, status, created
      t.append(tr);
    }
    box.append(t);
  } catch (e) {
    box.replaceChildren(el("p", "error", `Error: ${e.message}`));
  }
}

// Which model answers questions that need AI, or none. The server decides from each question whether
// it needs AI; this only shows what it would use. Checked again while the page is open, so starting or stopping
// LM Studio shows up without a reload.
let ENGINE = null;

async function loadEngine() {
  if (!ME) return;
  try { ENGINE = await api("/api/engine"); } catch { ENGINE = null; }
  const box = $("engine");
  box.className = `engine ${ENGINE && ENGINE.active !== "rules" ? "on" : ""}`;
  box.textContent = ENGINE ? (ENGINE.active === "rules" ? "AI for open questions: not available" : `AI for open questions: ${ENGINE.label}`) : "";
  box.title = ENGINE?.reason || "";
}

function fallbackText(reason, what) {
  return `${reason}, so ${what === "drafts" ? "these drafts were" : "this answer was"} made without AI.`;
}

// Counts the seconds on a pending element. A local model can take minutes on a broad question.
function waiting(node, text) {
  const t0 = Date.now();
  const show = () => {
    const s = Math.round((Date.now() - t0) / 1000);
    const slow = s >= 5 && ENGINE?.active === "local" ? " The local model can take a few minutes on a broad question." : "";
    node.textContent = s >= 5 ? `${text} ${s} s.${slow}` : text;
  };
  show();
  const timer = setInterval(show, 1000);
  return () => clearInterval(timer);
}

// Until someone picks a date the server chooses: today for a connected repository, otherwise
// the last day of the synthetic data.
let AS_OF_PICKED = false;

// The question being answered now, so that a new chat or signing out can drop it.
let ASKING = null;

function newChat() {
  if (ASKING) ASKING.abort();
  ASKING = null;
  $("thread").replaceChildren();
  $("welcome").hidden = false;
  $("new-chat").hidden = true;
  $("ask-btn").disabled = false;
  $("question").value = "";
  growQuestion();
  closeSource();
}

// The box grows with the question, up to the height the stylesheet allows.
function growQuestion() {
  const t = $("question");
  t.style.height = "auto";
  if (t.scrollHeight) t.style.height = `${t.scrollHeight}px`;
}

function ask(ev) {
  ev.preventDefault();
  sendQuestion($("question").value.trim());
}

async function sendQuestion(q) {
  if (q.length < 3 || ASKING) return;
  const mine = ASKING = new AbortController();
  $("welcome").hidden = true;
  $("new-chat").hidden = false;
  const you = el("div", "msg you");
  you.append(el("div", "bubble", q));
  const bot = el("div", "msg bot");
  const pending = el("div", "bubble pending");
  const stop = waiting(pending, "Checking the sources you can see…");
  bot.append(pending);
  $("thread").append(you, bot);
  bot.scrollIntoView({ block: "end" });
  $("question").value = "";
  growQuestion();
  $("ask-btn").disabled = true;
  try {
    const body = { question: q, as_of: AS_OF_PICKED ? $("as-of").value || null : null };
    const res = await api("/api/ask", { method: "POST", headers: { "content-type": "application/json" },
                                        body: JSON.stringify(body), signal: mine.signal });
    if (ASKING === mine) bot.replaceChildren(renderAnswer(res));
  } catch (e) {
    if (ASKING === mine) {
      bot.replaceChildren(el("div", "bubble error", `Error: ${e.message}`));
      if (!$("question").value) { $("question").value = q; growQuestion(); }     // so it can be sent again
    }
  } finally {
    stop();
    if (ASKING === mine) {
      ASKING = null;
      $("ask-btn").disabled = false;
      you.scrollIntoView({ block: "start" });      // long answers are read from the top
      loadEngine();
    }
  }
}

// ------------------------------------------------------------------ answer rendering
const SOURCE = { meeting: "Meeting", slack: "Slack", jira: "Jira", github: "GitHub", figma: "Figma", calendar: "Calendar" };
const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

// "2027-02-02" as "Feb 2, 2027". Anything that isn't a date comes back as it was.
function day(v, year = true) {
  const m = /^(\d{4})-(\d\d)-(\d\d)/.exec(v || "");
  if (!m || !MONTHS[m[2] - 1]) return v || "";
  return `${MONTHS[m[2] - 1]} ${Number(m[3])}${year ? `, ${m[1]}` : ""}`;
}

// Dates and full timestamps inside a sentence. Times stay in the time zone they were written in.
function plainTimes(text) {
  return String(text ?? "").replace(/(^|[\s(])(\d{4}-\d\d-\d\d)(?![\w-])/g, (_, before, d) => before + day(d)).replace(/\b(\d{4}-\d\d-\d\d)T(\d\d):(\d\d)(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)?/g,
    (_, d, h, m) => `${day(d)}, ${h % 12 || 12}:${m} ${h < 12 ? "AM" : "PM"}`);
}

function cites(ids, sources) {
  const w = el("span", "cites");
  for (const id of (ids || []).slice(0, 6)) {
    const s = sources[id];
    const b = el("button", "cite", s ? shortSource(id, s) : id);
    b.type = "button";
    b.title = id;
    b.addEventListener("click", () => openSource(id, s));
    w.append(b);
  }
  if ((ids || []).length > 6) w.append(el("span", "muted", ` +${ids.length - 6} more`));
  return w;
}

function shortSource(id, s) {
  if (s.source === "jira") return id.replace("jira:", "");
  const live = s.url && id.match(/^github:(pr|issue):.*#(\d+)$/);
  if (live) return `${live[1] === "pr" ? "PR" : "Issue"} #${live[2]}`;
  return `${SOURCE[s.source] || s.source} ${day(s.at, false)}`.trim();
}

function renderAnswer(res) {
  const a = res.answer;
  const card = el("div", "bubble answer");
  if (res.refused) {
    card.classList.add("refused");
    card.append(el("div", "refusal-title", "Not in your access"), el("p", null, a.summary),
                el("div", "foot muted", "Nothing was read from the database for this question (0 queries)."));
    return card;
  }
  const read = lastRead(res.last_read);
  if (read) card.append(el("p", "small muted", read));
  if (res.notice) card.append(el("p", "notice", res.notice));
  if (res.fallback) card.append(el("p", "fallback", fallbackText(res.fallback, "answer")));
  card.append(el("p", "summary", plainTimes(a.summary)));

  const differs = res.verify?.disagreements || [];
  if (differs.length) {
    const box = el("div", "differs");
    section(box, "Check this answer", differs, (x) => {
      const li = el("li", null, `${x.feature ? nameOf(res, x.feature) + ": " : ""}${x.what}`);
      li.append(cites(x.citations, res.sources));
      return li;
    });
    card.append(box);
  }

  if ((a.points || []).length) {
    section(card, "Based on", a.points, (x) => {
      const li = el("li", null, x.text);
      li.append(cites(x.citations, res.sources));
      return li;
    });
  }
  if (a.not_known) card.append(el("p", "not-known", `Not in the sources: ${a.not_known}`));
  if ((a.facts || []).length) {
    const box = el("div", "facts");
    section(box, "Computed from the sources, without AI", a.facts, (x) => {
      const li = el("li", null, x.text);
      li.append(cites(x.citations, res.sources));
      return li;
    });
    card.append(box);
  }

  if ((a.next_steps || []).length) {
    const ol = el("ol", "steps");
    for (const x of a.next_steps) {
      const li = el("li");
      li.append(el("strong", null, x.action), el("div", null, plainTimes(x.why)));
      li.append(cites(x.citations, res.sources));
      ol.append(li);
    }
    card.append(el("h4", null, "In this order"), ol);
  }

  for (const f of a.features || []) {
    const row = el("div", "feature");
    const head = el("div", "feature-head");
    const gh = (res.github || []).find((g) => g.feature === f.feature);
    head.append(el("strong", null, nameOf(res, f.feature)),
                el("span", `verdict ${f.verdict}`, gh ? "No due date to judge" : VERDICT[f.verdict] || f.verdict));
    row.append(head);
    const dates = el("div", "dates muted");
    dates.textContent = gh
      ? `Live from ${gh.repo} · as of ${day(res.as_of)} · synced ${gh.synced_at ? new Date(gh.synced_at).toLocaleString() : "never"}`
      : `Projected ${day(f.projected_date) || "can't project"} · Jira due ${day(f.jira_due) || "none"}`;
    row.append(dates);
    if (f.reported_status) row.append(el("div", "reported", `Reported: ${plainTimes(f.reported_status)}`));
    const reason = el("div", "reason", plainTimes(f.reason));
    reason.append(cites(f.citations, res.sources));
    row.append(reason);
    card.append(row);
  }

  for (const g of res.github || []) {
    const item = (label) => (p) => {
      const li = el("li");
      li.append(ghLink(p.url, `#${p.number}`), el("span", null, ` ${p.title} (${p.author}, ${label(p)})`));
      return li;
    };
    section(card, "Open pull requests", g.open_pull_requests, item((p) =>
      `${p.draft ? "draft, " : ""}opened ${p.opened}, ${p.reviews || "no"} review${p.reviews === 1 ? "" : "s"}` +
      `${p.stale ? `, idle ${p.idle_working_days} working days` : ""}`));
    section(card, "Merged in the last 7 days", g.merged_last_7_days, item((p) => `merged ${p.merged}`));
    section(card, "Open issues", g.open_issues, item((p) => `opened ${p.opened}`));
  }

  section(card, "Blockers", a.blockers, (b) => {
    const li = el("li");
    const tag = b.tracked_in_jira ? el("span", "tag ok", `ticket ${b.ticket || ""}`.trim()) : el("span", "tag bad", "no ticket");
    li.append(el("span", `tag ${b.status === "active" ? "warn" : "ok"}`, b.status), tag,
              el("span", null, ` ${nameOf(res, b.feature)}: ${plainTimes(b.summary)}`));
    li.append(cites(b.citations, res.sources));
    return li;
  });

  section(card, "In Progress with no activity", a.stale_tickets, (s) => {
    const li = el("li");
    li.append(el("strong", null, s.ticket),
              el("span", null, ` (${s.owner ? personName(s.owner) : "unassigned"}) idle ${s.idle_working_days ?? "?"} working days since ${day(s.last_activity) || "?"}. ${plainTimes(s.note)}`));
    li.append(cites(s.citations, res.sources));
    return li;
  });

  section(card, "Sources disagree", a.contradictions, (c) => {
    const li = el("li", "contra");
    li.append(el("div", null, `${nameOf(res, c.feature)} (${c.topic}): ${plainTimes(c.what)}`));
    const ul = el("ul");
    for (const x of c.claims || []) {
      const cl = el("li", null, plainTimes(x.claim));
      cl.append(cites([x.citation], res.sources));
      ul.append(cl);
    }
    li.append(ul, el("div", "assess", `Assessment: ${plainTimes(c.assessment)}`));
    return li;
  });

  if ((a.dates || []).length) {
    const d = el("details", "dates-table");
    d.append(el("summary", null, `Every date stated (${a.dates.length})`));
    const t = el("table");
    const hr = el("tr");
    for (const h of ["Feature", "Date", "Source", "Said by", "On", ""]) hr.append(el("th", null, h));
    t.append(hr);
    for (const x of a.dates) {
      const tr = el("tr");
      for (const v of [nameOf(res, x.feature), day(x.date), SOURCE[x.source] || x.source, x.said_by || "", day(x.said_on)]) tr.append(el("td", null, v));
      const td = el("td");
      td.append(cites([x.citation], res.sources));
      tr.append(td);
      t.append(tr);
    }
    d.append(t);
    card.append(d);
  }

  if (res.route && !res.fallback) {
    card.append(el("div", "route muted", `${res.route.used_ai ? "Answered with AI" : "Answered without AI"}. ${res.route.why}`));
  }
  const au = res.audit || {};
  const foot = [`${res.answerer}`, `${au.db_queries ?? "?"} DB queries`, `${au.evidence_released ?? "?"} items you may see`,
                `${res.verify?.dropped_citations ?? 0} citations dropped`, `${res.ms} ms`];
  if (res.cost) foot.push(`$${res.cost.usd.toFixed(4)}`);
  const how = el("details", "foot muted");
  how.append(el("summary", null, "How this was answered"), el("div", null, foot.join(" · ")));
  card.append(how);
  return card;
}

// A message posted after this moment can't be in the answer, so the answer says when that was.
function lastRead(tools) {
  const known = (tools || []).filter((t) => t.synced_at);
  const at = (t) => new Date(t.synced_at).toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" });
  return known.length ? `Last read: ${known.map((t) => `${t.label} ${at(t)}`).join(", ")}` : "";
}

function nameOf(res, fid) {
  const f = (res.features_in_scope || []).find((x) => x.id === fid) || (ME.features || []).find((x) => x.id === fid);
  return f ? f.name : fid;
}

function section(card, title, items, render) {
  if (!items || !items.length) return;
  card.append(el("h4", null, title));
  const ul = el("ul", "items");
  for (const it of items) ul.append(render(it));
  card.append(ul);
}

function ghLink(url, text) {
  const a = el("a", null, text);
  if (/^https:\/\/github\.com\//.test(url || "")) { a.href = url; a.target = "_blank"; a.rel = "noopener noreferrer"; }
  return a;
}

function slackLink(url) {
  const a = el("a", null, "Open in Slack");
  if (/^https:\/\/[a-z0-9-]+(\.enterprise)?\.slack\.com\/archives\/[A-Z0-9]+\/p\d+$/.test(url || "")) { a.href = url; a.target = "_blank"; a.rel = "noopener noreferrer"; }
  return a;
}

function openSource(id, s) {
  $("source-panel").hidden = false;
  $("source-title").textContent = s ? s.title : id;
  $("source-meta").textContent = s ? [SOURCE[s.source] || s.source, plainTimes(day(s.at) === s.at ? "" : s.at.length > 10 ? s.at : day(s.at)), id].filter(Boolean).join(" · ") : id;
  if (s && s.url) $("source-meta").append(document.createTextNode(" · "),
    s.source === "jira" ? jiraLink("Open in Jira", s.url) : s.source === "slack" ? slackLink(s.url) : ghLink(s.url, "Open on GitHub"));
  $("source-text").textContent = s ? s.text : "(source text not returned)";
}
function closeSource() { $("source-panel").hidden = true; }

// ------------------------------------------------------------------ boot
async function boot() {
  CFG = await (await fetch("/api/config")).json();
  $("as-of").min = CFG.as_of.min;
  $("as-of").max = CFG.as_of.max;
  $("as-of").value = CFG.as_of.default;
  $("as-of").addEventListener("change", () => { AS_OF_PICKED = true; });
  setInterval(() => { if (!document.hidden) loadEngine(); }, 15000);
  if (CFG.jira === "real") $("jira-tab").textContent = $("jira-title").textContent = "Jira";

  $("login-form").addEventListener("submit", (e) => {
    e.preventDefault();
    doSignIn($("login-email").value, $("login-password").value);
  });
  $("ask-form").addEventListener("submit", ask);
  $("question").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("ask-form").requestSubmit(); }
  });
  $("signout").addEventListener("click", () => { newChat(); clearSession(); ME = null; renderSignin(); });
  $("new-chat").addEventListener("click", () => { newChat(); $("question").focus(); });
  $("question").addEventListener("input", growQuestion);
  $("source-close").addEventListener("click", closeSource);
  for (const t of document.querySelectorAll(".tab")) t.addEventListener("click", () => showView(t.dataset.view));
  $("upload-open").addEventListener("click", () => { $("upload-form").hidden = !$("upload-form").hidden; });
  $("upload-form").addEventListener("submit", upload);
  $("up-date").value = CFG.as_of.default;
  $("up-file").addEventListener("change", async (e) => {
    const f = e.target.files[0];
    if (!f) return;
    const word = /\.docx?$/i.test(f.name);
    const msg = $("up-msg");
    msg.className = "small";
    msg.textContent = "";
    $("up-text").value = "";             // never leave the last file's text under this file's name
    if (f.size > (word ? 5000000 : 200000)) { msg.textContent = `That file is over ${word ? "5 MB" : "200 KB"}.`; return; }
    $("up-btn").disabled = true;
    try {
      const text = word ? (await api("/api/transcripts/text", { method: "POST", body: f })).text : await f.text();
      if ($("up-file").files[0] !== f) return;   // another file was picked while this one was read
      $("up-text").value = text;
    } catch (e) {
      msg.className = "small error";
      msg.textContent = e.message;
      return;
    } finally {
      $("up-btn").disabled = false;
    }
    if (!$("up-title").value) $("up-title").value = f.name.replace(/\.[^.]+$/, "");
  });
  $("jira-all").addEventListener("change", loadJira);

  if (loadSession()) {
    try { await enterApp(); return; } catch { clearSession(); }
  }
  renderSignin();
}

boot();
