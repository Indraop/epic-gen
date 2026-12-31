// STACK popup: shows whether the extension can solve right now and lets the user set the key and switches.
// All state lives in the service worker (src/background.js); this file only renders it and sends changes.
"use strict";

const $ = (id) => document.getElementById(id);
const send = (msg) => chrome.runtime.sendMessage(msg).catch(() => null);

let editingKey = false;
let last = null;

function money(v) {
  const n = Number(v) || 0;
  if (n > 0 && n < 0.01) return "$" + n.toFixed(4);
  return "$" + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

const count = (v) => (Number(v) || 0).toLocaleString("en-US");

function date(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d)) return "";
  const opts = { month: "short", day: "numeric" };
  if (d.getFullYear() !== new Date().getFullYear()) opts.year = "numeric";   // "Oct 23" alone read as already past
  return d.toLocaleDateString("en-US", opts);
}

// numbers roll to their new value instead of jumping
function setNumber(el, value, format) {
  const to = Number(value) || 0;
  const from = Number(el.dataset.value);
  el.dataset.value = String(to);
  if (!isFinite(from) || from === to) { el.textContent = format(to); return; }
  const t0 = performance.now();
  const step = (t) => {
    const k = Math.min(1, (t - t0) / 600);
    const e = 1 - Math.pow(1 - k, 3);
    el.textContent = format(from + (to - from) * e);
    if (k < 1) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}

function setCheck(id, tone, text) {
  const el = $(id);
  el.dataset.tone = tone;
  el.querySelector(".v").textContent = text;
}

function creditText(a) {
  if (!a) return "Unknown";
  const parts = [];
  if (a.plan) parts.push(a.plan.name + " plan");
  if (a.balance > 0) parts.push(money(a.balance));
  if (a.free_solves > 0) parts.push(count(a.free_solves) + " free");
  return parts.length ? parts.join(", ") : "None";
}

function render(st) {
  if (!st || st.ok === false) return;
  last = st;
  const a = st.account;
  const keyRejected = st.hasKey && st.accountError && /invalid_key|account_banned|http_401|http_403/.test(st.accountError.code || "");
  const unreachable = st.hasKey && !a && st.accountError && !keyRejected;

  // header pill
  const pill = $("pill");
  let tone = "idle", label = "Checking";
  if (!st.enabled) { tone = "idle-off"; label = "Off"; }
  else if (st.ready) { tone = "ok"; label = "Ready"; }
  else if (!st.hasKey || keyRejected || (st.keyOk && !st.credit)) { tone = "warn"; label = "Needs attention"; }
  else if (unreachable) { tone = "bad"; label = "Offline"; }
  pill.dataset.tone = tone === "idle-off" ? "off" : tone;
  $("pillText").textContent = label;

  $("enabled").checked = !!st.enabled;
  $("gameEnabled").checked = !!st.gameEnabled && !!st.gameAccess;
  const gameSub = $("gameSub");
  gameSub.hidden = !(st.gameEnabled && !st.gameAccess);
  gameSub.textContent = "Allow access to the FunCaptcha hosts to turn this on.";

  // readiness
  if (!st.hasKey) setCheck("ckKey", "warn", "Not set");
  else if (keyRejected) setCheck("ckKey", "bad", "Rejected");
  else if (st.keyOk) setCheck("ckKey", "ok", "Verified");
  else if (unreachable) setCheck("ckKey", "bad", "Cannot reach STACK");
  else setCheck("ckKey", "idle", "Checking");

  if (!st.keyOk) setCheck("ckCredit", "idle", "Unknown");
  else setCheck("ckCredit", st.credit ? "ok" : "bad", st.credit ? creditText(a) : "None left");

  setCheck("ckService", st.enabled ? "ok" : "warn", st.enabled ? "Enabled" : "Off");

  // updates: the page scripts update themselves when Chrome allows user scripts for STACK; when it does not, the
  // value is a button that opens STACK's details page, where the switch is
  const u = st.updates;
  let action = null;
  if (!u) setCheck("ckUpdate", "idle", "Checking");
  else if (u.needShell) {
    setCheck("ckUpdate", "bad", "");
    action = { text: "Download " + (u.latestShell ? "v" + u.latestShell : "the update"), kind: "download",
               title: "This version is too old for the latest fixes." };
  } else if (u.mode === "live" || u.userScripts) {
    setCheck("ckUpdate", "ok", "Automatic");
  } else {
    setCheck("ckUpdate", "warn", "");
    action = { text: "Turn on", kind: "userScripts",
               title: (u.pending ? "A fix is waiting. " : "") + "Switch on “Allow user scripts” for STACK so fixes arrive without reinstalling." };
  }
  const btn = $("updateBtn");
  btn.hidden = !action;
  $("ckUpdate").querySelector(".v").hidden = !!action;
  if (action) {
    btn.textContent = action.text;
    btn.dataset.action = action.kind;
    btn.title = action.title;
  }
  $("ckUpdate").title = u && !action ? `Scripts build ${u.seq}${u.mode === "live" ? " (updated)" : " (packaged)"}` : "";

  const act = st.activity || {};
  const unreadable = st.ready && act.missed > 0 && !act.captured;

  const verdict = $("verdict");
  if (unreadable) verdict.textContent = "Challenges showed up but STACK could not read them. Reload that page; the details went to STACK support.";
  else if (st.ready) verdict.innerHTML = "<strong>Ready.</strong> Challenges are solved in this browser.";
  else if (!st.hasKey) verdict.textContent = "Paste your STACK API key below to start.";
  else if (keyRejected) verdict.textContent = /banned/.test(st.accountError.code || "")
    ? "This STACK account is suspended. Contact support."
    : "STACK did not accept this key. Copy it again from your dashboard.";
  else if (unreachable) verdict.textContent = "Could not reach stackrecog.com. Check your connection, then refresh.";
  else if (st.keyOk && !st.credit) verdict.innerHTML = 'No credit left. <a href="https://stackrecog.com/dashboard/billing" target="_blank" rel="noopener">Add funds or choose a plan</a>.';
  else if (!st.enabled) verdict.textContent = "Turn PopularCaptcha on to solve challenges.";
  else verdict.textContent = "Checking your account.";

  // key
  const showForm = !st.hasKey || editingKey;
  $("keyView").hidden = showForm;
  $("keyForm").hidden = !showForm;
  $("keyMasked").textContent = st.keyMasked || "";
  $("cancelKey").hidden = !(st.hasKey && editingKey);
  $("acctLabel").textContent = showForm || keyRejected ? "API key" : "Account";
  $("getKey").hidden = !showForm;
  $("refresh").hidden = showForm;

  // account
  $("accountCard").hidden = !a || showForm;
  if (a) {
    setNumber($("balance"), a.balance, money);
    setNumber($("free"), a.free_solves, count);
    $("plan").textContent = a.plan ? a.plan.name : "Pay as you go";
    $("threads").textContent = a.threads ? `${count(a.threads.in_use)} of ${count(a.threads.limit)}` : "0";
    const p = a.plan;
    $("planMeter").hidden = !p || !p.daily_limit;
    if (p && p.daily_limit) {
      $("planBar").style.width = Math.min(100, (100 * p.used_today) / p.daily_limit).toFixed(1) + "%";
      const ends = date(p.ends_at);
      $("planText").textContent = `${count(p.used_today)} of ${count(p.daily_limit)} plan solves used today${ends ? (p.auto_renew ? ", renews " : ", ends ") + ends : ""}`;
    }
  }

  // behaviour
  $("autoOpen").checked = !!st.settings.autoOpen;
  $("autoSolve").checked = !!st.settings.autoSolve;

  // today
  const s = st.stats || {};
  setNumber($("solvedToday"), (s.solved || 0) + (s.gameSolved || 0), count);
  $("lastSolve").textContent = s.lastMs != null ? `, last in ${(s.lastMs / 1000).toFixed(1)} s` : "";
}

function showFormError(text) {
  const el = $("formError");
  el.hidden = !text;
  el.textContent = text || "";
}

$("enabled").addEventListener("change", async (e) => render(await send({ type: "setEnabled", enabled: e.target.checked })));
// FunCaptcha hosts: asked for here because Chrome wants the click that switched it on
const GAME_ORIGINS = ["https://*.arkoselabs.com/*", "https://*.funcaptcha.com/*", "https://arkoselabs.roblox.com/*"];
$("gameEnabled").addEventListener("change", async (e) => {
  let on = e.target.checked;
  if (on) {
    try {
      on = await chrome.permissions.request({ origins: GAME_ORIGINS });
    } catch (err) {
      on = false;
    }
  }
  render(await send({ type: "setGameEnabled", enabled: on }));
});
$("autoOpen").addEventListener("change", async (e) => render(await send({ type: "setSettings", settings: { autoOpen: e.target.checked } })));
$("autoSolve").addEventListener("change", async (e) => render(await send({ type: "setSettings", settings: { autoSolve: e.target.checked } })));

$("showKey").addEventListener("click", () => {
  const input = $("key");
  input.type = input.type === "password" ? "text" : "password";
  $("showKey").textContent = input.type === "password" ? "Show" : "Hide";
});

$("keyForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const key = $("key").value.trim();
  if (!key) return showFormError("Paste your API key first.");
  const btn = $("saveKey");
  btn.disabled = true;
  btn.textContent = "Verifying";
  showFormError("");
  const st = await send({ type: "setKey", key });
  btn.disabled = false;
  btn.textContent = "Save and verify";
  if (!st) return showFormError("The extension did not answer. Try again.");
  if (st.formError) { render(st); return showFormError(st.formError); }
  if (!st.keyOk) {
    render(st);
    return showFormError(st.accountError ? "STACK did not accept this key. Copy it again from your dashboard." : "Could not reach stackrecog.com. Try again.");
  }
  editingKey = false;
  $("key").value = "";
  render(st);
  $("ckKey").querySelector(".v").classList.add("flash");
});

$("changeKey").addEventListener("click", () => {
  editingKey = true;
  render(last);
  $("key").focus();
});
$("cancelKey").addEventListener("click", () => {
  editingKey = false;
  showFormError("");
  render(last);
});
$("removeKey").addEventListener("click", async () => render(await send({ type: "clearKey" })));
$("refresh").addEventListener("click", async () => {
  const btn = $("refresh");
  btn.textContent = "Refreshing";
  render(await send({ type: "refresh" }));
  btn.textContent = "Refresh";
});

$("updateBtn").addEventListener("click", async () => {
  const action = $("updateBtn").dataset.action;
  if (action === "userScripts") await send({ type: "openUserScripts" });
  else if (action === "download") chrome.tabs.create({ url: "https://stackrecog.com/dashboard/extension" });
});

chrome.storage.onChanged.addListener(async (changes, area) => {
  if (area === "local" && (changes.stats || changes.account || changes.enabled || changes.gameEnabled || changes.scripts || changes.update || changes.activity)) {
    render(await send({ type: "state" }));
  }
});

// A page that was open before STACK was installed or updated has no STACK scripts in its captcha frames, and the
// worker may not inject into a site it has no access to. Opening this popup grants access to the current tab
// (activeTab), so the worker injects there now; a frame that already has a live copy keeps it.
async function injectCurrentTab() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab && tab.id) await send({ type: "injectTab", tabId: tab.id });
  } catch (e) {
    // a browser page, the web store, or a tab without captcha frames
  }
}

(async () => {
  $("version").textContent = "v" + chrome.runtime.getManifest().version;
  render(await send({ type: "state" }));
  // the worker re-checks "Allow user scripts" and the update feed, then the page gets the scripts that are active
  render(await send({ type: "popupOpened" }));
  injectCurrentTab();
  render(await send({ type: "state", fresh: true }));
})();
