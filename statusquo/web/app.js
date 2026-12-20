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
  director: ["Give me a status check on Mobile approvals", "What's blocking the Billing team right now?",
             "Is SSO + SCIM on track?", "Which features will miss their dates?"],
  default: ["What's the status of my features?", "What's blocking us right now?", "Are any dates slipping?"],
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

  const sw = $("switcher");
  sw.replaceChildren();
  sw.hidden = !CFG.demo;
  sw.parentElement.hidden = !CFG.demo;
  if (CFG.demo) {
    for (const p of CFG.demo.people) {
      const o = el("option", null, `${p.display_name} (${ROLE[p.role] || p.role})`);
      o.value = p.email;
      if (p.email === ME.email) o.selected = true;
      sw.append(o);
    }
  }

  const scope = $("scope");
  scope.replaceChildren(el("span", "muted", "You can see: "));
  if (!ME.features.length) scope.append(el("span", "chip none", "no features"));
  for (const f of ME.features) scope.append(el("span", "chip", f.name));

  const sg = $("suggestions");
  sg.replaceChildren();
  for (const q of (ME.role === "director" ? SUGGEST.director : SUGGEST.default)) {
    const b = el("button", "suggest", q);
    b.type = "button";
    b.addEventListener("click", () => { $("question").value = q; $("question").focus(); });
    sg.append(b);
  }
  $("thread").replaceChildren();
  closeSource();
}

async function ask(ev) {
  ev.preventDefault();
  const q = $("question").value.trim();
  if (q.length < 3) return;
  const thread = $("thread");
  const you = el("div", "msg you");
  you.append(el("div", "bubble", q));
  thread.append(you);
  const bot = el("div", "msg bot");
  const pending = el("div", "bubble pending", "Checking the sources you can see…");
  bot.append(pending);
  thread.append(bot);
  bot.scrollIntoView({ behavior: "smooth", block: "end" });
  $("question").value = "";
  $("ask-btn").disabled = true;
  try {
    const body = { question: q, as_of: $("as-of").value || null, model: $("use-model").checked };
    const res = await api("/api/ask", { method: "POST", headers: { "content-type": "application/json" },
                                        body: JSON.stringify(body) });
    bot.replaceChildren(renderAnswer(res));
  } catch (e) {
    bot.replaceChildren(el("div", "bubble error", `Error: ${e.message}`));
  } finally {
    $("ask-btn").disabled = false;
    bot.scrollIntoView({ behavior: "smooth", block: "end" });
  }
}

// ------------------------------------------------------------------ answer rendering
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
  const day = (s.at || "").slice(5, 10);
  const label = { meeting: "Meeting", slack: "Slack", jira: "Jira", github: "GitHub", figma: "Figma", calendar: "Calendar" }[s.source] || s.source;
  if (s.source === "jira") return id.replace("jira:", "");
  return `${label} ${day}`;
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
  card.append(el("p", "summary", a.summary));

  for (const f of a.features || []) {
    const row = el("div", "feature");
    const head = el("div", "feature-head");
    head.append(el("strong", null, nameOf(res, f.feature)), el("span", `verdict ${f.verdict}`, VERDICT[f.verdict] || f.verdict));
    row.append(head);
    const dates = el("div", "dates muted");
    dates.textContent = `Projected ${f.projected_date || "can't project"} · Jira due ${f.jira_due || "none"}`;
    row.append(dates);
    if (f.reported_status) row.append(el("div", "reported", `Reported: ${f.reported_status}`));
    const reason = el("div", "reason", f.reason);
    reason.append(cites(f.citations, res.sources));
    row.append(reason);
    card.append(row);
  }

  section(card, "Blockers", a.blockers, (b) => {
    const li = el("li");
    const tag = b.tracked_in_jira ? el("span", "tag ok", `ticket ${b.ticket || ""}`.trim()) : el("span", "tag bad", "NO TICKET");
    li.append(el("span", `tag ${b.status === "active" ? "warn" : "ok"}`, b.status), tag,
              el("span", null, ` ${nameOf(res, b.feature)}: ${b.summary}`));
    li.append(cites(b.citations, res.sources));
    return li;
  });

  section(card, "In Progress with no activity", a.stale_tickets, (s) => {
    const li = el("li");
    li.append(el("strong", null, s.ticket),
              el("span", null, ` (${s.owner || "unassigned"}) idle ${s.idle_working_days ?? "?"} working days since ${s.last_activity || "?"}. ${s.note || ""}`));
    li.append(cites(s.citations, res.sources));
    return li;
  });

  section(card, "Sources disagree", a.contradictions, (c) => {
    const li = el("li", "contra");
    li.append(el("div", null, `${nameOf(res, c.feature)} (${c.topic}): ${c.what}`));
    const ul = el("ul");
    for (const x of c.claims || []) {
      const cl = el("li", null, x.claim);
      cl.append(cites([x.citation], res.sources));
      ul.append(cl);
    }
    li.append(ul, el("div", "assess", `Assessment: ${c.assessment}`));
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
      for (const v of [nameOf(res, x.feature), x.date, x.source, x.said_by || "", x.said_on || ""]) tr.append(el("td", null, v));
      const td = el("td");
      td.append(cites([x.citation], res.sources));
      tr.append(td);
      t.append(tr);
    }
    d.append(t);
    card.append(d);
  }

  const au = res.audit || {};
  const foot = [`${res.answerer}`, `${au.db_queries ?? "?"} DB queries`, `${au.evidence_released ?? "?"} items you may see`,
                `${res.verify?.dropped_citations ?? 0} citations dropped`, `${res.ms} ms`];
  if (res.cost) foot.push(`$${res.cost.usd.toFixed(4)}`);
  card.append(el("div", "foot muted", foot.join(" · ")));
  return card;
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

function openSource(id, s) {
  $("source-panel").hidden = false;
  $("source-title").textContent = s ? s.title : id;
  $("source-meta").textContent = s ? `${s.source} · ${s.at || ""} · ${id}` : id;
  $("source-text").textContent = s ? s.text : "(source text not returned)";
}
function closeSource() { $("source-panel").hidden = true; }

// ------------------------------------------------------------------ boot
async function boot() {
  CFG = await (await fetch("/api/config")).json();
  $("as-of").min = CFG.as_of.min;
  $("as-of").max = CFG.as_of.max;
  $("as-of").value = CFG.as_of.default;
  $("model-label").hidden = !CFG.gemini;

  $("login-form").addEventListener("submit", (e) => {
    e.preventDefault();
    doSignIn($("login-email").value, $("login-password").value);
  });
  $("ask-form").addEventListener("submit", ask);
  $("question").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("ask-form").requestSubmit(); }
  });
  $("signout").addEventListener("click", () => { clearSession(); ME = null; renderSignin(); });
  $("switcher").addEventListener("change", (e) => doSignIn(e.target.value, CFG.demo.password));
  $("source-close").addEventListener("click", closeSource);

  if (loadSession()) {
    try { await enterApp(); return; } catch { clearSession(); }
  }
  renderSignin();
}

boot();
