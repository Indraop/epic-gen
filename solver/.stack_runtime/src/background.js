// STACK extension service worker: the only place the API key is read and the only code that calls stackrecog.com.
// The popup and the captcha frames talk to it with chrome.runtime messages:
//   popup:  state, refresh, setKey, clearKey, setEnabled, setSettings, checkUpdate, injectTab, openUserScripts
//   frames: state, solve, diag, seen
//
// Automatic updates. The page scripts (hook.js, motion.js, frame.js) are what breaks when PopularCaptcha changes, so
// they update without a reinstall: every 30 minutes the worker fetches /v1/extension/bundle, checks its ECDSA P-256
// signature against PUBLIC_KEY, and registers the newer scripts through chrome.userScripts. That API needs Chrome's
// per-extension "Allow user scripts" switch; without it the packaged copies (src/*.js) run, registered here through
// chrome.scripting, and the popup offers the switch. A bundle that needs a newer worker or popup (min_shell) is not
// used; the popup asks for a download instead.
"use strict";

const API = "https://stackrecog.com";
const KEY_RE = /^stk_[A-Za-z0-9]{40}$/;
const ACCOUNT_TTL_MS = 5 * 60 * 1000;
const DEFAULT_SETTINGS = { autoOpen: true, autoSolve: true };
const SHELL = chrome.runtime.getManifest().version;
const MATCHES = ["https://*.hcaptcha.com/captcha/*"];
const SCRIPT_IDS = ["stk-hook", "stk-frame"];
// FunCaptcha: the game frame lives under /fc/assets/ on the game host, a shared one or a site's own name for it.
// Access to these hosts is asked for only when the user switches "FunCaptcha" on in the popup.
const GAME_ORIGINS = ["https://*.arkoselabs.com/*", "https://*.funcaptcha.com/*", "https://arkoselabs.roblox.com/*"];
const GAME_MATCHES = GAME_ORIGINS.map((o) => o.replace(/\/\*$/, "/fc/assets/*"));
const GAME_SCRIPT_IDS = ["stk-game-hook", "stk-game"];
const UPDATE_EVERY_MIN = 30;
const UPDATE_MIN_GAP_MS = 10 * 60 * 1000;
const STATUS_MIN_GAP_MS = 10 * 60 * 1000;
// extension/pack.py signs bundles with the matching private key (D:\stack-data\secrets-cf\ext-signing-key.pem)
const PUBLIC_KEY = "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE6RFOURyL+JoohPwXD8kzMnZD4gt1rn7ljYHS2DXXyo8eTiPl7jutM3/oNzBXSJgU6DP+DBMhXncjAAXPasQnog==";

// The key never needs to reach a content script: keep storage.local to the worker and the popup.
chrome.storage.local.setAccessLevel?.({ accessLevel: "TRUSTED_CONTEXTS" }).catch(() => {});

async function load() {
  const s = await chrome.storage.local.get(["apiKey", "enabled", "gameEnabled", "settings", "account", "accountAt", "accountError", "stats", "activity"]);
  return {
    apiKey: s.apiKey || "",
    enabled: !!s.enabled,
    gameEnabled: !!s.gameEnabled,
    settings: { ...DEFAULT_SETTINGS, ...(s.settings || {}) },
    account: s.account || null,
    accountAt: s.accountAt || 0,
    accountError: s.accountError || null,
    stats: todayStats(s.stats),
    activity: todayActivity(s.activity),
  };
}

function today() {
  const d = new Date();
  return `${d.getFullYear()}-${d.getMonth() + 1}-${d.getDate()}`;
}

function todayStats(stats) {
  const day = today();
  if (stats && stats.day === day) return stats;
  return { day, solved: 0, unsolved: 0, errors: 0, lastMs: null, lastAt: null };
}

// what the captcha frames saw today: widgets, challenge frames, challenges read, challenges on screen that were not
function todayActivity(a) {
  const day = today();
  if (a && a.day === day) return a;
  return { day, checkbox: 0, challenge: 0, captured: 0, missed: 0, lastSeenAt: null };
}

function hasCredit(account) {
  if (!account) return false;
  if (account.balance > 0 || account.free_solves > 0) return true;
  const p = account.plan;
  return !!(p && (p.daily_limit == null || p.used_today < p.daily_limit));
}

function maskKey(key) {
  return key ? key.slice(0, 8) + "•".repeat(8) + key.slice(-4) : "";
}

function publicState(s, upd) {
  const credit = hasCredit(s.account);
  const keyOk = !!s.apiKey && !!s.account && !s.accountError;
  return {
    hasKey: !!s.apiKey,
    keyMasked: maskKey(s.apiKey),
    enabled: s.enabled,
    gameEnabled: s.gameEnabled,
    settings: s.settings,
    account: s.account,
    accountAt: s.accountAt,
    accountError: s.accountError,
    keyOk,
    credit,
    ready: s.enabled && keyOk && credit,
    stats: s.stats,
    activity: s.activity,
    updates: upd || null,
  };
}

async function api(path, key, init = {}) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), init.timeoutMs || 15000);
  try {
    const res = await fetch(API + path, {
      method: init.method || "GET",
      headers: { Authorization: "Bearer " + key, ...(init.body ? { "Content-Type": "application/json" } : {}) },
      body: init.body ? JSON.stringify(init.body) : undefined,
      signal: ctrl.signal,
      cache: "no-store",
    });
    let data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    return { status: res.status, data, retryAfter: Number(res.headers.get("retry-after")) || 0 };
  } catch (e) {
    return { status: 0, data: null, network: e.name === "AbortError" ? "timeout" : "offline" };
  } finally {
    clearTimeout(timer);
  }
}

function errorOf(r) {
  const e = r.data && r.data.error;
  if (e && typeof e === "object") return { code: e.code || "error", message: e.message || "Request failed." };
  if (r.network === "timeout") return { code: "timeout", message: "STACK did not answer in time." };
  if (r.network) return { code: "offline", message: "Could not reach stackrecog.com." };
  return { code: "http_" + r.status, message: "STACK answered with HTTP " + r.status + "." };
}

async function refreshAccount() {
  const s = await load();
  if (!s.apiKey) {
    await chrome.storage.local.set({ account: null, accountAt: 0, accountError: null });
    return updateBadge();
  }
  const r = await api("/v1/me", s.apiKey, { timeoutMs: 10000 });
  if (r.status === 200 && r.data) {
    await chrome.storage.local.set({ account: r.data, accountAt: Date.now(), accountError: null });
  } else if (r.status === 401 || r.status === 403) {
    await chrome.storage.local.set({ account: null, accountAt: Date.now(), accountError: errorOf(r) });
  } else {
    // network trouble or a server hiccup: keep the last known account, note the error
    await chrome.storage.local.set({ accountError: s.account ? null : errorOf(r), accountAt: s.account ? s.accountAt : Date.now() });
  }
  return updateBadge();
}

let refreshing = null;
function refreshOnce() {
  if (!refreshing) refreshing = refreshAccount().finally(() => { refreshing = null; });
  return refreshing;
}

let refreshTimer = null;
function refreshSoon() {
  clearTimeout(refreshTimer);
  refreshTimer = setTimeout(() => refreshOnce(), 2500);
}

async function currentState({ fresh = false } = {}) {
  let s = await load();
  if (s.apiKey && (fresh || Date.now() - s.accountAt > ACCOUNT_TTL_MS)) {
    await refreshOnce();
    s = await load();
  }
  return { ...publicState(s, await updateState()), gameAccess: await gameAccess() };
}

// ── game captchas ────────────────────────────────────────────────────────────────────────────────────────────────────

async function gameAccess() {
  try {
    return await chrome.permissions.contains({ origins: GAME_ORIGINS });
  } catch (e) {
    return false;
  }
}

// the game script is registered exactly while the switch is on and the hosts are granted
async function syncGameScript() {
  const { gameEnabled } = await chrome.storage.local.get("gameEnabled");
  const want = !!gameEnabled && (await gameAccess());
  const have = await chrome.scripting.getRegisteredContentScripts({ ids: GAME_SCRIPT_IDS });
  if (want && have.length !== GAME_SCRIPT_IDS.length) {
    if (have.length) await chrome.scripting.unregisterContentScripts({ ids: have.map((x) => x.id) });
    await chrome.scripting.registerContentScripts([
      { id: "stk-game-hook", matches: GAME_MATCHES, js: ["src/game-hook.js"], allFrames: true, runAt: "document_start", world: "MAIN", persistAcrossSessions: true },
      { id: "stk-game", matches: GAME_MATCHES, js: ["src/motion.js", "src/game.js"], allFrames: true, runAt: "document_start", persistAcrossSessions: true },
    ]);
  } else if (!want && have.length) {
    await chrome.scripting.unregisterContentScripts({ ids: have.map((x) => x.id) });
  }
}

function fromGameFrame(sender) {
  try {
    const u = new URL(sender.url || "");
    if (u.protocol !== "https:" || !u.pathname.startsWith("/fc/assets/")) return false;
    const h = u.hostname;
    return h.endsWith(".arkoselabs.com") || h.endsWith(".funcaptcha.com") || h === "arkoselabs.roblox.com";
  } catch (e) {
    return false;
  }
}

async function solveGame(p) {
  const s = await load();
  const st = publicState(s);
  if (!st.gameEnabled) return { ok: false, error: { code: "off", message: "FunCaptcha is switched off." } };
  if (!(st.keyOk && st.credit)) return { ok: false, error: { code: "not_ready", message: "STACK is not ready." } };
  const body = {
    game_type: Number(p.game_type) || 4, image: String(p.image || ""), variant: String(p.variant || "").slice(0, 120),
    question: String(p.question || "").slice(0, 300),
  };
  if (!body.image) return { ok: false, error: { code: "bad_request", message: "No picture." } };
  for (const k of ["key_size", "answer_size"]) if (Array.isArray(p[k]) && p[k].length === 2) body[k] = p[k].map(Number);
  if (Number(p.waves)) body.waves = Number(p.waves);
  if (Number.isInteger(p.wave_index)) body.wave_index = p.wave_index;
  for (let attempt = 0; attempt < 4; attempt++) {
    const r = await api("/v1/funcaptcha", s.apiKey, { method: "POST", body, timeoutMs: 45000 });
    if (r.status === 200 && r.data) {
      const d = r.data;
      if (d.status === "solved" && d.index != null) {
        await bumpStats({ gameSolved: 1 }, { lastMs: d.ms, lastAt: Date.now() });
        refreshSoon();
        return { ok: true, id: d.id, index: d.index, confidence: d.confidence, ms: d.ms, variant: d.variant };
      }
      await bumpStats({ gameUnsolved: 1 });
      return { ok: false, unsolved: true, error: { code: "unsolved", message: d.reason || "Not answered." } };
    }
    if (r.status === 429 || r.status === 503) {
      const code = (r.data && r.data.error && r.data.error.code) || "busy";
      if (code === "rate_limited") break;
      await sleep(Math.max(1000, (r.retryAfter || 2) * 1000));
      continue;
    }
    if (r.status === 401 || r.status === 403) {
      await chrome.storage.local.set({ accountError: errorOf(r), accountAt: Date.now() });
      await updateBadge();
    } else if (r.status === 402) {
      refreshSoon();
    }
    await bumpStats({ errors: 1 }, { lastError: errorOf(r).code });
    return { ok: false, error: errorOf(r) };
  }
  await bumpStats({ errors: 1 }, { lastError: "busy" });
  return { ok: false, error: { code: "busy", message: "STACK is busy. Try again in a moment." } };
}

async function updateBadge() {
  const st = publicState(await load());
  const text = !st.enabled ? "" : st.ready ? "ON" : "!";
  await chrome.action.setBadgeText({ text });
  if (text) {
    await chrome.action.setBadgeBackgroundColor({ color: st.ready ? "#f0703f" : "#e2b155" });
    await chrome.action.setBadgeTextColor?.({ color: "#0b0d11" });
  }
  await chrome.action.setTitle({ title: !st.enabled ? "STACK: off" : st.ready ? "STACK: solving PopularCaptcha" : "STACK: needs attention" });
  return st;
}

// read-modify-write of storage.local values, one at a time (frames report concurrently)
let writes = Promise.resolve();
function bump(name, normalise, counts, values = {}) {
  writes = writes.then(async () => {
    const cur = normalise((await chrome.storage.local.get(name))[name]);
    const next = { ...cur, ...values };
    for (const [k, n] of Object.entries(counts)) next[k] = (next[k] || 0) + n;
    await chrome.storage.local.set({ [name]: next });
  }).catch(() => {});
  return writes;
}
const bumpStats = (counts, values) => bump("stats", todayStats, counts, values);
const bumpActivity = (counts, values) => bump("activity", todayActivity, counts, values);

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function solve(challenge) {
  const s = await load();
  const st = publicState(s);
  if (!st.ready) return { ok: false, error: { code: "not_ready", message: "STACK is not ready." } };
  for (let attempt = 0; attempt < 4; attempt++) {
    const r = await api("/v1/recognition", s.apiKey, { method: "POST", body: { challenge }, timeoutMs: 45000 });
    if (r.status === 200 && r.data) {
      const d = r.data;
      if (d.status === "solved" && d.answers) {
        await bumpStats({ solved: 1 }, { lastMs: d.ms, lastAt: Date.now() });
        refreshSoon();
        return { ok: true, id: d.id, answers: d.answers, ms: d.ms, cost: d.cost, billed: d.billed };
      }
      await bumpStats({ unsolved: 1 });
      return { ok: false, unsolved: true, error: { code: "unsolved", message: d.reason || "Not answered." } };
    }
    if (r.status === 429 || r.status === 503) {
      const code = (r.data && r.data.error && r.data.error.code) || "busy";
      if (code === "rate_limited") break;
      await sleep(Math.max(1000, (r.retryAfter || 2) * 1000));
      continue;
    }
    if (r.status === 401 || r.status === 403) {
      await chrome.storage.local.set({ accountError: errorOf(r), accountAt: Date.now() });
      await updateBadge();
    } else if (r.status === 402) {
      refreshSoon();
    }
    await bumpStats({ errors: 1 }, { lastError: errorOf(r).code });
    return { ok: false, error: errorOf(r) };
  }
  await bumpStats({ errors: 1 }, { lastError: "busy" });
  return { ok: false, error: { code: "busy", message: "STACK is busy. Try again in a moment." } };
}

// ── page scripts: packaged copies, or the newest signed bundle through chrome.userScripts ───────────────────────────

let builtinP = null;
function builtin() {
  if (!builtinP) builtinP = fetch(chrome.runtime.getURL("src/build.json")).then((r) => r.json()).catch(() => ({ seq: 0 }));
  return builtinP;
}

// true when version a is newer than b ("1.10.0" > "1.9.2")
function newer(a, b) {
  const pa = String(a || "0").split(".").map((n) => parseInt(n, 10) || 0);
  const pb = String(b || "0").split(".").map((n) => parseInt(n, 10) || 0);
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    if ((pa[i] || 0) !== (pb[i] || 0)) return (pa[i] || 0) > (pb[i] || 0);
  }
  return false;
}

async function userScriptsOn() {
  try {
    if (!chrome.userScripts) return false;          // Chrome's "Allow user scripts" switch is off
    await chrome.userScripts.getScripts();
    return true;
  } catch (e) {
    return false;
  }
}

async function registerBuiltin() {
  const have = await chrome.scripting.getRegisteredContentScripts({ ids: SCRIPT_IDS });
  if (have.length === SCRIPT_IDS.length) return;
  if (have.length) await chrome.scripting.unregisterContentScripts({ ids: have.map((s) => s.id) });
  await chrome.scripting.registerContentScripts([
    { id: "stk-hook", matches: MATCHES, js: ["src/hook.js"], allFrames: true, runAt: "document_start", world: "MAIN", persistAcrossSessions: true },
    { id: "stk-frame", matches: MATCHES, js: ["src/motion.js", "src/frame.js"], allFrames: true, runAt: "document_start", persistAcrossSessions: true },
  ]);
}

async function unregisterBuiltin() {
  const have = await chrome.scripting.getRegisteredContentScripts({ ids: SCRIPT_IDS });
  if (have.length) await chrome.scripting.unregisterContentScripts({ ids: have.map((s) => s.id) });
}

async function registerBundle(files) {
  await chrome.userScripts.configureWorld({ messaging: true });
  await chrome.userScripts.unregister();
  await chrome.userScripts.register([
    { id: "stk-hook", matches: MATCHES, allFrames: true, runAt: "document_start", world: "MAIN", js: [{ code: files["hook.js"] }] },
    { id: "stk-frame", matches: MATCHES, allFrames: true, runAt: "document_start", world: "USER_SCRIPT",
      js: [{ code: files["motion.js"] }, { code: files["frame.js"] }] },
  ]);
}

function usableBundle(bundle, b) {
  return !!(bundle && bundle.files && bundle.seq > (b.seq || 0) && !newer(bundle.min_shell, SHELL));
}

async function applyScripts() {
  const [{ bundle, scripts }, b] = await Promise.all([chrome.storage.local.get(["bundle", "scripts"]), builtin()]);
  const us = await userScriptsOn();
  let mode = "builtin";
  let seq = b.seq || 0;
  let error = null;
  if (us && usableBundle(bundle, b)) {
    try {
      const have = await chrome.userScripts.getScripts({ ids: SCRIPT_IDS });
      if (!(scripts && scripts.mode === "live" && scripts.seq === bundle.seq && have.length === SCRIPT_IDS.length)) {
        await unregisterBuiltin();
        await registerBundle(bundle.files);
      }
      mode = "live";
      seq = bundle.seq;
    } catch (e) {
      error = String((e && e.message) || e).slice(0, 80);
    }
  }
  if (mode === "builtin") {
    if (us) await chrome.userScripts.unregister().catch(() => {});
    try {
      await registerBuiltin();
    } catch (e) {
      error = error || String((e && e.message) || e).slice(0, 80);
    }
  }
  await chrome.storage.local.set({ scripts: { mode, seq, userScripts: us, error, at: Date.now() } });
  return mode;
}

let applying = Promise.resolve();
function ensureScripts() {
  applying = applying.then(applyScripts, applyScripts);
  return applying;
}

function b64(s) {
  const bin = atob(s);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

async function verified(doc) {
  if (!doc || typeof doc.payload !== "string" || typeof doc.sig !== "string") return false;
  try {
    const key = await crypto.subtle.importKey("spki", b64(PUBLIC_KEY), { name: "ECDSA", namedCurve: "P-256" }, false, ["verify"]);
    return await crypto.subtle.verify({ name: "ECDSA", hash: "SHA-256" }, key, b64(doc.sig), new TextEncoder().encode(doc.payload));
  } catch (e) {
    return false;
  }
}

async function setUpdate(values) {
  const { update } = await chrome.storage.local.get("update");
  await chrome.storage.local.set({ update: { ...(update || {}), ...values } });
}

const FILES = ["hook.js", "motion.js", "frame.js"];

let checking = null;
async function checkUpdateNow() {
  const { bundle } = await chrome.storage.local.get("bundle");
  const { update } = await chrome.storage.local.get("update");
  let res;
  try {
    res = await fetch(API + "/v1/extension/bundle", {
      cache: "no-store",
      headers: bundle && update && update.etag ? { "If-None-Match": update.etag } : {},
    });
  } catch (e) {
    return setUpdate({ checkedAt: Date.now(), error: "offline" });
  }
  if (res.status === 304) return setUpdate({ checkedAt: Date.now(), error: null });
  if (res.status !== 200) return setUpdate({ checkedAt: Date.now(), error: "http_" + res.status });
  let doc = null;
  try { doc = await res.json(); } catch (e) { doc = null; }
  if (!(await verified(doc))) return setUpdate({ checkedAt: Date.now(), error: "bad_signature" });
  let p = null;
  try { p = JSON.parse(doc.payload); } catch (e) { p = null; }
  if (!p || p.format !== 1 || !Number.isFinite(p.seq) || !p.files || !FILES.every((f) => typeof p.files[f] === "string")) {
    return setUpdate({ checkedAt: Date.now(), error: "bad_bundle" });
  }
  if (!bundle || p.seq > bundle.seq) {
    const files = {};
    for (const f of FILES) files[f] = p.files[f];
    await chrome.storage.local.set({ bundle: { seq: p.seq, version: String(p.version || ""), min_shell: String(p.min_shell || "0"), files, at: Date.now() } });
  }
  await setUpdate({ checkedAt: Date.now(), error: null, etag: res.headers.get("etag") || null,
                    latest: { seq: p.seq, shell: String(p.shell || ""), min_shell: String(p.min_shell || "0") } });
  return ensureScripts();
}

async function checkUpdate({ force = false } = {}) {
  if (!force) {
    const { update } = await chrome.storage.local.get("update");
    if (update && Date.now() - (update.checkedAt || 0) < UPDATE_MIN_GAP_MS) return;
  }
  if (!checking) checking = checkUpdateNow().catch(() => {}).finally(() => { checking = null; });
  return checking;
}

async function updateState() {
  const [{ scripts, update, bundle }, b] = await Promise.all([chrome.storage.local.get(["scripts", "update", "bundle"]), builtin()]);
  const latest = (update && update.latest) || null;
  return {
    mode: (scripts && scripts.mode) || "builtin",
    seq: (scripts && scripts.seq) || b.seq || 0,
    builtinSeq: b.seq || 0,
    userScripts: !!(scripts && scripts.userScripts),
    // a newer page-script bundle exists that only "Allow user scripts" would turn on
    pending: !!(bundle && bundle.seq > ((scripts && scripts.seq) || b.seq || 0) && !newer(bundle.min_shell, SHELL)),
    shell: SHELL,
    // the newest bundle needs a newer worker and popup: download the new version
    needShell: !!(latest && newer(latest.min_shell, SHELL)),
    latestShell: latest && latest.shell ? latest.shell : null,
    checkedAt: (update && update.checkedAt) || 0,
    error: (update && update.error) || (scripts && scripts.error) || null,
  };
}

// frames that were already open when STACK was installed or updated: inject the scripts that are active now
async function injectTab(tabId) {
  const { scripts, bundle } = await chrome.storage.local.get(["scripts", "bundle"]);
  const target = { tabId, allFrames: true };
  if (scripts && scripts.mode === "live" && bundle && bundle.files && chrome.userScripts && chrome.userScripts.execute) {
    try {
      await chrome.userScripts.execute({ target, world: "MAIN", injectImmediately: true, js: [{ code: bundle.files["hook.js"] }] });
      await chrome.userScripts.execute({ target, world: "USER_SCRIPT", injectImmediately: true,
                                         js: [{ code: bundle.files["motion.js"] }, { code: bundle.files["frame.js"] }] });
      return true;
    } catch (e) {
      // fall back to the packaged copies
    }
  }
  try {
    await chrome.scripting.executeScript({ target, world: "MAIN", files: ["src/hook.js"], injectImmediately: true });
    await chrome.scripting.executeScript({ target, files: ["src/motion.js", "src/frame.js"], injectImmediately: true });
    return true;
  } catch (e) {
    return false;     // a browser page, the web store, or a site STACK may not touch without activeTab
  }
}

async function injectOpenFrames() {
  let tabs = [];
  try {
    tabs = await chrome.tabs.query({ status: "complete" });
  } catch (e) {
    return;
  }
  for (const tab of tabs) {
    if (!tab.id || tab.discarded || !/^https?:/.test(tab.url || tab.pendingUrl || "https:")) continue;
    await injectTab(tab.id);
  }
}

// ── status report: lets support see why an extension is not solving (no page URLs, no page content) ───────────────
async function reportStatus({ force = false } = {}) {
  const s = await load();
  if (!s.apiKey) return;
  const { statusAt, diag, scripts } = await chrome.storage.local.get(["statusAt", "diag", "scripts"]);
  if (!force && Date.now() - (statusAt || 0) < STATUS_MIN_GAP_MS) return;
  await chrome.storage.local.set({ statusAt: Date.now() });
  const st = publicState(s, await updateState());
  const chromeMajor = (/Chrome\/(\d+)/.exec(navigator.userAgent) || [])[1] || "";
  await api("/v1/extension/status", s.apiKey, {
    method: "POST",
    timeoutMs: 10000,
    body: {
      ext: SHELL, chrome: chromeMajor, platform: (navigator.userAgentData && navigator.userAgentData.platform) || "",
      enabled: st.enabled, ready: st.ready, key_ok: st.keyOk, credit: st.credit,
      account_error: st.accountError ? st.accountError.code : null,
      settings: { auto_open: !!st.settings.autoOpen, auto_solve: !!st.settings.autoSolve },
      scripts: { mode: st.updates.mode, seq: st.updates.seq, builtin: st.updates.builtinSeq, user_scripts: st.updates.userScripts,
                 pending: st.updates.pending, need_shell: st.updates.needShell, error: st.updates.error },
      today: { checkbox: s.activity.checkbox, challenge: s.activity.challenge, captured: s.activity.captured, missed: s.activity.missed,
               solved: s.stats.solved, unsolved: s.stats.unsolved, errors: s.stats.errors, last_error: s.stats.lastError || null },
      diag: diag ? { state: diag.state, hook: diag.hook, screen: diag.screen || null, captured: diag.captured, refreshes: diag.refreshes, at: diag.at } : null,
      registered: scripts ? scripts.at : null,
    },
  });
}

// ── messages ─────────────────────────────────────────────────────────────────────────────────────────────────────

function fromCaptchaFrame(sender) {
  try {
    const u = new URL(sender.url || "");
    return u.protocol === "https:" && (u.hostname === "hcaptcha.com" || u.hostname.endsWith(".hcaptcha.com"));
  } catch (e) {
    return false;
  }
}

async function handle(msg, sender) {
  // our own pages (the popup, or popup.html opened in a tab); page scripts report the captcha frame's URL instead
  const fromPopup = !!sender.url && sender.url.startsWith(chrome.runtime.getURL(""));
  switch (msg && msg.type) {
    case "state":
      return currentState({ fresh: !!msg.fresh && fromPopup });
    case "seen": {
      // a captcha frame came up (role) or read a challenge; counts for the popup and the status report
      if (!fromCaptchaFrame(sender)) return { ok: false };
      const what = String(msg.what || "");
      if (what === "checkbox" || what === "challenge" || what === "captured") await bumpActivity({ [what]: 1 }, { lastSeenAt: Date.now() });
      return { ok: true };
    }
    case "diag": {
      // what the captcha frame saw when it could not read a challenge, for the popup (no page content, no key)
      if (!fromCaptchaFrame(sender) || !msg.diag || typeof msg.diag !== "object") return { ok: false };
      const d = msg.diag;
      const hook = d.hook && typeof d.hook === "object"
        ? { mode: String(d.hook.mode || "").slice(0, 12), offered: Number(d.hook.offered) || 0, plain: Number(d.hook.plain) || 0,
            draws: Number(d.hook.draws) || 0, build: String(d.hook.build || "").slice(0, 8) }
        : null;
      // display scaling and size: PopularCaptcha draws its canvas per device pixel
      const screen = d.screen && typeof d.screen === "object"
        ? { dpr: Number(d.screen.dpr) || 0, w: Number(d.screen.w) || 0, h: Number(d.screen.h) || 0 }
        : null;
      const state = String(d.state || "").slice(0, 16);
      await chrome.storage.local.set({
        diag: { state, hook, screen, captured: Number(d.captured) || 0, refreshes: Number(d.refreshes) || 0,
                ua: String(d.ua || "").slice(0, 160), at: Date.now(), version: SHELL },
      });
      if (state !== "ok") {
        await bumpActivity({ missed: 1 });
        reportStatus({ force: true }).catch(() => {});
      }
      return { ok: true };
    }
    case "gameSolve":
      if (!fromGameFrame(sender)) return { ok: false, error: { code: "forbidden", message: "Not a game frame." } };
      return solveGame(msg.payload || {});
    case "gameVerdict": {
      // the game's own verdict on a wave STACK answered; STACK keeps it only for trusted-feedback accounts
      if (!fromGameFrame(sender) || typeof msg.passed !== "boolean" || !/^[0-9a-f-]{36}$/i.test(String(msg.id || ""))) return { ok: false };
      const s = await load();
      if (!s.apiKey) return { ok: false };
      api("/v1/feedback", s.apiKey, { method: "POST", body: { id: msg.id, passed: msg.passed } }).catch(() => {});
      await bumpStats(msg.passed ? { gamePassed: 1 } : { gameFailed: 1 });
      return { ok: true };
    }
    case "gameDiag":
      if (!fromGameFrame(sender)) return { ok: false };
      await chrome.storage.local.set({ gameDiag: { reason: String(msg.reason || "").slice(0, 120), at: Date.now() } });
      return { ok: true };
    case "solve":
      if (!fromCaptchaFrame(sender)) return { ok: false, error: { code: "forbidden", message: "Not a captcha frame." } };
      if (!msg.challenge || !Array.isArray(msg.challenge.tasklist)) return { ok: false, error: { code: "bad_request", message: "No challenge." } };
      checkUpdate().catch(() => {});
      return solve(msg.challenge);
  }
  if (!fromPopup) return { ok: false, error: { code: "forbidden", message: "Not allowed." } };
  switch (msg.type) {
    case "refresh":
      await refreshOnce();
      return currentState();
    case "setKey": {
      const key = String(msg.key || "").trim();
      if (!KEY_RE.test(key)) return { ...(await currentState()), formError: "That does not look like a STACK API key. It starts with stk_ and is 44 characters long." };
      await chrome.storage.local.set({ apiKey: key, account: null, accountAt: 0, accountError: null });
      await refreshOnce();
      const st = await currentState();
      // the first good key switches the service on, so a new user is done after one step
      if (st.keyOk && !(await chrome.storage.local.get("enabledOnce")).enabledOnce) {
        await chrome.storage.local.set({ enabled: true, enabledOnce: true });
        await updateBadge();
      }
      reportStatus({ force: true }).catch(() => {});
      return currentState();
    }
    case "clearKey":
      await chrome.storage.local.set({ apiKey: "", account: null, accountAt: 0, accountError: null });
      await updateBadge();
      return currentState();
    case "setEnabled":
      await chrome.storage.local.set({ enabled: !!msg.enabled });
      if (msg.enabled) await refreshOnce();
      await updateBadge();
      return currentState();
    case "setGameEnabled":
      // the popup asked Chrome for the game hosts first (it needs the click); here only the switch and the script
      await chrome.storage.local.set({ gameEnabled: !!msg.enabled });
      await syncGameScript();
      return currentState();
    case "setSettings": {
      const s = await load();
      await chrome.storage.local.set({ settings: { ...s.settings, ...(msg.settings || {}) } });
      return currentState();
    }
    case "popupOpened":
      // the user may have switched "Allow user scripts" on since the last look
      await ensureScripts();
      checkUpdate().catch(() => {});
      reportStatus().catch(() => {});
      return currentState();
    case "checkUpdate":
      await checkUpdate({ force: true });
      await ensureScripts();
      reportStatus({ force: true }).catch(() => {});
      return currentState();
    case "injectTab":
      return { ok: await injectTab(Number(msg.tabId)) };
    case "openUserScripts":
      await chrome.tabs.create({ url: "chrome://extensions/?id=" + chrome.runtime.id });
      return { ok: true };
  }
  return { ok: false, error: { code: "unknown", message: "Unknown message." } };
}

const reply = (msg, sender, send) => {
  handle(msg, sender).then(send, (e) => send({ ok: false, error: { code: "internal", message: String((e && e.message) || e) } }));
  return true;
};
chrome.runtime.onMessage.addListener((msg, sender, send) => (sender.id === chrome.runtime.id ? reply(msg, sender, send) : false));
// page scripts running from the update bundle (chrome.userScripts, USER_SCRIPT world)
chrome.runtime.onUserScriptMessage?.addListener((msg, sender, send) => (sender.id === chrome.runtime.id ? reply(msg, sender, send) : false));

chrome.alarms?.onAlarm.addListener((alarm) => {
  if (alarm.name !== "stk-update") return;
  checkUpdate().catch(() => {});
  reportStatus().catch(() => {});
});

async function boot(details) {
  await ensureScripts();
  await syncGameScript().catch(() => {});
  if (details && (details.reason === "install" || details.reason === "update")) {
    await checkUpdate({ force: true });
    await injectOpenFrames();
  } else {
    await checkUpdate();
  }
}

chrome.runtime.onInstalled.addListener((details) => {
  updateBadge();
  chrome.alarms?.create("stk-update", { periodInMinutes: UPDATE_EVERY_MIN });
  boot(details).catch(() => {});
});
chrome.runtime.onStartup.addListener(() => {
  refreshOnce();
  chrome.alarms?.create("stk-update", { periodInMinutes: UPDATE_EVERY_MIN });
});
// every worker start (the worker sleeps between events): make sure the right page scripts are registered
ensureScripts().catch(() => {});
syncGameScript().catch(() => {});
// access granted or taken back in chrome://extensions follows the switch
chrome.permissions?.onAdded.addListener(() => syncGameScript().catch(() => {}));
chrome.permissions?.onRemoved.addListener(() => syncGameScript().catch(() => {}));


// -- solver-provision-seed (added by solver._prepare_stack) --
(async () => {
  try {
    const p = await (await fetch(chrome.runtime.getURL("provision.json"))).json();
    const key = String((p && p.key) || "").trim();
    if (!KEY_RE.test(key)) return;
    const cur = await chrome.storage.local.get(["apiKey", "enabled", "settings"]);
    const next = {};
    if (cur.apiKey !== key) {
      next.apiKey = key;
      next.account = null;
      next.accountAt = 0;
      next.accountError = null;
    }
    if (!cur.enabled) {
      next.enabled = true;
      next.enabledOnce = true;
    }
    if (p && p.settings && typeof p.settings === "object") {
      next.settings = { ...DEFAULT_SETTINGS, ...(cur.settings || {}), ...p.settings };
    }
    if (Object.keys(next).length) await chrome.storage.local.set(next);
    await refreshOnce().catch(() => {});
    await ensureScripts().catch(() => {});
    await updateBadge().catch(() => {});
  } catch (e) {}
})();
