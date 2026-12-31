#!/usr/bin/env node
// Generate a fresh, valid Talon `xal` blob from a device profile.
//
//   node xal_gen.js --profile profile.default.json --url "<register url>" --phase execute --state state.json
//   node xal_gen.js --profile profile.default.json --url "<register url>" --phase final   --state state.json
//
// Prints JSON: {"xal": "...", "ewa": "b", "kid": "Yjqmlr", "timestamp": "...", "fields": 15}
//
// `--state` persists what must stay consistent between the execute-time blob and the final
// (captcha) blob of one registration: navigation start, accumulated input events, random seed.
// Use a new state file per account. `--new-identity` randomizes FingerprintJS hashes/visitor_id.
// `--ua "<ua>"` overrides navigator.user_agent (keep it equal to the HTTP client's UA).
//
// Field semantics: talon-docs/04-xal-fields.md. Byte format: 03-xal-format.md.
const fs = require("fs");
const path = require("path");
const crypto = require("crypto");
const { buildXal, DEFAULT_PROBES } = require("./xal_build.js");

const SCHEMA_VERSION = 51;
const EWA = "b";
const KID = "Yjqmlr";

function arg(name, dflt) {
  const i = process.argv.indexOf("--" + name);
  if (i < 0) return dflt;
  const v = process.argv[i + 1];
  return v === undefined || v.startsWith("--") ? true : v;
}

// deterministic PRNG per state so execute/final blobs agree
function rng(seedHex) {
  let s = parseInt(seedHex.slice(0, 8), 16) >>> 0 || 1;
  return () => { s ^= s << 13; s >>>= 0; s ^= s >>> 17; s ^= s << 5; s >>>= 0; return s / 0x100000000; };
}
const rnd = (r, a, b) => a + (b - a) * r();
const rint = (r, a, b) => Math.floor(rnd(r, a, b + 1));

function randomHex13() { return Math.floor(1e16 * Math.random()).toString(16); }

// The captured `performance.resources` list carries per-session junk: cache-busting `now=`/`t=`
// timestamps, a featureassets session id and the hCaptcha asset subdomain. Rewrite them per state
// so two accounts never ship the identical list, and so the timestamps sit inside this page view.
function freshenResources(list, state) {
  const r = rng(state.seed + ":res");
  const hex = (n) => Array.from({ length: n }, () => "0123456789abcdef"[rint(r, 0, 15)]).join("");
  const sid = `${hex(8)}-${hex(4)}-4${hex(3)}-${"89ab"[rint(r, 0, 3)]}${hex(3)}-${hex(12)}`;
  const hcHost = hex(12);
  let k = 0;
  const stamp = () => String(state.navStart + 200 + (k++) * rint(r, 90, 400));
  return list.map((u) =>
    u.replace(/\b(now|t)=\d{10,}/g, (_, p) => `${p}=${stamp()}`)
      .replace(/\bsid=[0-9a-f-]{36}/g, `sid=${sid}`)
      .replace(/\/\/[0-9a-f]{12}\.w\.hcaptcha\.com/g, `//${hcHost}.w.hcaptcha.com`)
  );
}

// ---- input-event synthesis -------------------------------------------------------------------
// Produces events shaped like the SDK's ring buffers (04-xal-fields.md, field 13). Times are
// event.timeStamp = ms since navigation start, floats with the typical Chromium .x99999 tail.
function jitterT(r, t) { return Math.round(t * 10) / 10 + [0, -0.0000000006, 0.0000000004][rint(r, 0, 2)]; }

function synthEvents(r, state, untilMs) {
  const ev = state.events;
  let t = state.lastT;
  let { x, y } = state.cursor;
  // targets roughly where the register form fields sit on a 1920x1080 page
  const targets = state.targets;
  while (t < untilMs - 600) {
    // move cursor toward next target in 6-18 steps, 35-70 ms apart (SDK throttles mousemove to 50 ms)
    const tgt = targets[state.targetIdx % targets.length];
    const steps = rint(r, 12, 34);
    for (let i = 1; i <= steps && t < untilMs - 300; i++) {
      t += rnd(r, 38, 72);
      const k = i / steps, ease = k * k * (3 - 2 * k);
      x = Math.round(state.cursor.x + (tgt.x - state.cursor.x) * ease + rnd(r, -3, 3));
      y = Math.round(state.cursor.y + (tgt.y - state.cursor.y) * ease + rnd(r, -2, 2));
      ev.mousemove.push({ t: jitterT(r, t), x, y });
    }
    state.cursor = { x, y };
    // click it
    t += rnd(r, 120, 400);
    ev.mousedown.push({ t: jitterT(r, t), x, y });
    t += rnd(r, 55, 95);
    ev.mouseup.push({ t: jitterT(r, t), x, y });
    // type into it
    if (tgt.type) {
      const n = rint(r, tgt.min, tgt.max);
      t += rnd(r, 250, 700);
      for (let i = 0; i < n && t < untilMs - 200; i++) {
        const down = t + rnd(r, 70, 260);
        const up = down + rnd(r, 45, 120);
        ev.keydown.push({ t: jitterT(r, down) });
        ev.keyup.push({ t: jitterT(r, up) });
        t = up;
      }
    }
    if (tgt.paste && r() < 0.35) {
      t += rnd(r, 120, 400);
      ev.paste.push({ t: jitterT(r, t), tg: tgt.paste });
    }
    if ((tgt.wheel || r() < 0.3) && r() < 0.75) {
      for (let i = 0, n = rint(r, 1, 4); i < n; i++) {
        t += rnd(r, 25, 60);
        ev.wheel.push({ t: jitterT(r, t), x, y: y + i, dy: 100, dx: 0 });
      }
    }
    state.targetIdx++;
    t += rnd(r, 250, 900);
  }
  state.lastT = t;
  // enforce ring-buffer depths and throttle like the SDK
  const cap = (arr, depth) => { while (arr.length > depth) arr.shift(); };
  cap(ev.mousemove, 500); cap(ev.touchmove, 500); cap(ev.wheel, 100);
  for (const k of ["mousedown", "mouseup", "touchstart", "touchend", "scroll", "keydown", "keyup", "resize", "paste"]) cap(ev[k], 50);
  return ev;
}

function emptyEvents() {
  return { mousemove: [], mousedown: [], mouseup: [], wheel: [], touchstart: [], touchend: [], touchmove: [], scroll: [], keydown: [], keyup: [], resize: [], paste: [] };
}

// ---- state -----------------------------------------------------------------------------------
function makeInitialState(profile) {
  const seed = crypto.randomBytes(8).toString("hex");
  const r = rng(seed);
  const sw = profile.screen.width, sh = profile.screen.height;
  return {
    seed,
    // the user filled the form for a while before "Continue" triggered the execute-time blob.
    // A real capture spanned ~42 s of events; keep the same order so field 13 and Epic's
    // `x-epic-duration` tell the same story.
    navStart: Date.now() - rint(r, 32000, 52000),
    lastT: rnd(r, 1800, 4200),
    cursor: { x: rint(r, sw * 0.5, sw * 0.65), y: rint(r, sh * 0.25, sh * 0.4) },
    targetIdx: 0,
    targets: [
      { x: rint(r, 760, 820), y: rint(r, 320, 345), type: "text", min: 3, max: 9 },   // first name
      { x: rint(r, 960, 1010), y: rint(r, 320, 345), type: "text", min: 3, max: 9 },  // last name
      { x: rint(r, 860, 910), y: rint(r, 420, 440), type: "text", min: 8, max: 20 },  // display name
      { x: rint(r, 860, 910), y: rint(r, 500, 520), type: "text", min: 14, max: 30, paste: "input#email.field-input" }, // email
      { x: rint(r, 860, 910), y: rint(r, 580, 600), type: "text", min: 10, max: 16 }, // password
      { x: rint(r, 700, 740), y: rint(r, 500, 520), wheel: true },                     // checkbox / scroll
      { x: rint(r, 900, 930), y: rint(r, 640, 665) },                                  // continue button
    ],
    events: emptyEvents(),
    identity: null,
  };
}

function loadState(file, profile, stateObj) {
  if (stateObj && typeof stateObj === "object") return stateObj;
  if (file && fs.existsSync(file)) return JSON.parse(fs.readFileSync(file, "utf8"));
  return makeInitialState(profile);
}

function freshIdentity(profile) {
  const h = () => crypto.randomBytes(16).toString("hex");
  const fp = JSON.parse(JSON.stringify(profile.fingerprintjs));
  fp.visitor_id = h();
  for (const k of Object.keys(fp.hashes)) fp.hashes[k] = h();
  fp.confidence = [0.5, 0.6, 0.6, 0.6, 0.7][Math.floor(Math.random() * 5)];
  return fp;
}

const GPU_POOL = [
  { vendor: "Google Inc. (NVIDIA)", renderer: "ANGLE (NVIDIA, NVIDIA GeForce RTX 4060 (0x00002882) Direct3D11 vs_5_0 ps_5_0, D3D11)" },
  { vendor: "Google Inc. (NVIDIA)", renderer: "ANGLE (NVIDIA, NVIDIA GeForce RTX 4070 (0x00002786) Direct3D11 vs_5_0 ps_5_0, D3D11)" },
  { vendor: "Google Inc. (NVIDIA)", renderer: "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 (0x00002504) Direct3D11 vs_5_0 ps_5_0, D3D11)" },
  { vendor: "Google Inc. (NVIDIA)", renderer: "ANGLE (NVIDIA, NVIDIA GeForce RTX 3070 (0x00002484) Direct3D11 vs_5_0 ps_5_0, D3D11)" },
  { vendor: "Google Inc. (NVIDIA)", renderer: "ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 SUPER (0x000021C4) Direct3D11 vs_5_0 ps_5_0, D3D11)" },
  { vendor: "Google Inc. (AMD)", renderer: "ANGLE (AMD, AMD Radeon RX 6600 (0x000073FF) Direct3D11 vs_5_0 ps_5_0, D3D11)" },
  { vendor: "Google Inc. (AMD)", renderer: "ANGLE (AMD, AMD Radeon RX 6700 XT (0x000073DF) Direct3D11 vs_5_0 ps_5_0, D3D11)" },
  { vendor: "Google Inc. (Intel)", renderer: "ANGLE (Intel, Intel(R) UHD Graphics 770 (0x00004680) Direct3D11 vs_5_0 ps_5_0, D3D11)" },
  { vendor: "Google Inc. (Intel)", renderer: "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics (0x000046A6) Direct3D11 vs_5_0 ps_5_0, D3D11)" },
];
const SCREEN_POOL = [
  { width: 1920, height: 1080, avail_width: 1920, avail_height: 1040, avail_top: 0, color_depth: 24, dpr: 1 },
  { width: 2560, height: 1440, avail_width: 2560, avail_height: 1400, avail_top: 0, color_depth: 24, dpr: 1 },
  { width: 1920, height: 1200, avail_width: 1920, avail_height: 1160, avail_top: 0, color_depth: 24, dpr: 1 },
  { width: 1600, height: 900, avail_width: 1600, avail_height: 860, avail_top: 0, color_depth: 24, dpr: 1 },
  { width: 1536, height: 864, avail_width: 1536, avail_height: 824, avail_top: 0, color_depth: 24, dpr: 1.25 },
  { width: 1366, height: 768, avail_width: 1366, avail_height: 728, avail_top: 0, color_depth: 24, dpr: 1 },
];
const HW_POOL = [
  { cores: 4, mem: 8 },
  { cores: 6, mem: 8 },
  { cores: 8, mem: 16 },
  { cores: 12, mem: 16 },
  { cores: 12, mem: 32 },
  { cores: 16, mem: 32 },
  { cores: 20, mem: 32 },
];
const TZ_POOL = [
  { offset: 300, zone: "America/New_York" },
  { offset: 360, zone: "America/Chicago" },
  { offset: 420, zone: "America/Denver" },
  { offset: 480, zone: "America/Los_Angeles" },
];

function freshDevice(seed) {
  const r = rng(seed + ":hw");
  const gpuSpec = GPU_POOL[rint(r, 0, GPU_POOL.length - 1)];
  const scr = SCREEN_POOL[rint(r, 0, SCREEN_POOL.length - 1)];
  const hw = HW_POOL[rint(r, 0, HW_POOL.length - 1)];
  const tz = TZ_POOL[rint(r, 0, TZ_POOL.length - 1)];
  const tlshHex = crypto.randomBytes(35).toString("hex").toUpperCase();
  return {
    gpu: {
      canvas_fingerprint: {
        length: rint(r, 24000, 44000),
        num_colors: rint(r, 2800, 5600),
        md5: crypto.randomBytes(16).toString("hex"),
        tlsh: tlshHex,
      },
      parameters: gpuSpec,
    },
    screen: {
      avail_height: scr.avail_height,
      avail_width: scr.avail_width,
      avail_top: scr.avail_top,
      height: scr.height,
      width: scr.width,
      color_depth: scr.color_depth,
    },
    dpr: scr.dpr,
    cores: hw.cores,
    mem: hw.mem,
    tz,
    history_length: rint(r, 3, 14),
  };
}

// ---- field assembly --------------------------------------------------------------------------
function makeFields(profile, state, url, phase, ua, opts) {
  const now = Date.now();
  const r = rng(state.seed + phase);
  const u = new URL(url);
  const nav = JSON.parse(JSON.stringify(profile.navigator));
  if (ua) nav.user_agent = ua;
  if (opts && opts.locale) {
    nav.language = opts.locale;
    nav.languages = opts.locale === "en-US" ? ["en-US", "en"] : [opts.locale, "en-US", "en"];
  }
  const mem = profile.performance_memory;
  const used = Math.round(mem.used_js_heap_size * rnd(r, 0.85, 1.25));
  const total = Math.max(used + 5e6, Math.round(mem.total_js_heap_size * rnd(r, 0.9, 1.2)));
  const events = synthEvents(rng(state.seed + ":" + phase + ":" + state.targetIdx), state, now - state.navStart);
  const fp = state.identity || profile.fingerprintjs;
  const dev = state.device;
  const scr = dev ? dev.screen : profile.screen;
  const tz = JSON.parse(JSON.stringify(profile.timezone));
  if (opts && opts.tzZone) {
    tz.format = Object.assign({}, tz.format, { time_zone: opts.tzZone });
  }
  if (opts && opts.tzOffset !== null && opts.tzOffset !== undefined && opts.tzOffset !== "") {
    const offNum = Number(opts.tzOffset);
    if (!Number.isNaN(offNum)) tz.timezone_offset = offNum;
  }
  if (opts && opts.locale) {
    tz.format = Object.assign({}, tz.format, { locale: opts.locale });
  }
  if (dev) {
    nav.hardware_concurrency = dev.cores;
    nav.device_memory = dev.mem;
  }

  const fields = [
    null,                                                                    // 0 acid "boron" flag
    {                                                                        // 1 window info
      location: { origin: u.origin, pathname: u.pathname, href: url },
      history: { length: dev ? dev.history_length : profile.page.history_length },
      screen: scr,
      performance: {
        memory: { js_heap_size_limit: mem.js_heap_size_limit, total_js_heap_size: total, used_js_heap_size: used },
        resources: freshenResources(profile.performance_resources, state),
      },
      device_pixel_ratio: dev ? dev.dpr : profile.device_pixel_ratio,
      dark_mode: profile.dark_mode,
      chrome: profile.chrome,
      property_list: profile.window_property_list,
    },
    { caller_stack_trace: phase === "final" ? profile.stack_final : profile.stack_execute }, // 2 stack trace
    true,                                                                    // 3 wasm ok
    new Date(now).toISOString(),                                             // 4 timestamp (same second as MT seed)
    { title: profile.page.title, referrer: profile.page.referrer },          // 5 page
    events,                                                                  // 6 input events
    phase === "final",                                                       // 7 is_final
    SCHEMA_VERSION,                                                          // 8 schema version (51)
    fp,                                                                      // 9 FingerprintJS
    nav,                                                                     // 10 navigator
    { sd_recurse: false },                                                   // 11 sd_recurse
    dev ? dev.gpu : profile.gpu,                                             // 12 gpu
    tz,                                                                      // 13 timezone
    randomHex13(),                                                           // 14 random hex13
  ];
  return { fields, now };
}

function generate({ profile, url, phase, stateFile, stateObj, ua, newIdentity, tzZone, tzOffset, locale }) {
  const state = loadState(stateFile, profile, stateObj);
  if (newIdentity && !state.identity) state.identity = freshIdentity(profile);
  if (newIdentity && !state.device) state.device = freshDevice(state.seed);
  const { fields, now } = makeFields(profile, state, url, phase, ua, { tzZone, tzOffset, locale });
  const xal = buildXal(fields, DEFAULT_PROBES, now);
  if (stateFile) fs.writeFileSync(stateFile, JSON.stringify(state));
  return {
    xal, ewa: EWA, kid: KID, timestamp: fields[4], fields: fields.length,
    // the page view this blob claims: the caller should make its own clocks agree with it
    nav_start: state.navStart,
    event_span_ms: Math.round(state.lastT),
    ...(stateObj !== undefined ? { state } : {}),
  };
}

module.exports = { generate, SCHEMA_VERSION, EWA, KID };

if (require.main === module) {
  if (process.argv.includes("--worker")) {
    const rl = require("readline").createInterface({ input: process.stdin, crlfDelay: Infinity });
    const profCache = new Map();
    const getProf = (p) => {
      if (!profCache.has(p)) profCache.set(p, JSON.parse(fs.readFileSync(p, "utf8")));
      return profCache.get(p);
    };
    rl.on("line", (line) => {
      if (!line.trim()) return;
      let id = null;
      try {
        const req = JSON.parse(line);
        id = req.id;
        const prof = getProf(req.profile || path.join(__dirname, "profile.default.json"));
        const out = generate({
          profile: prof,
          url: req.url,
          phase: req.phase,
          stateObj: req.state || null,
          ua: req.ua || null,
          newIdentity: !!req.newIdentity,
          tzZone: req.tzZone || null,
          tzOffset: req.tzOffset ?? null,
          locale: req.locale || null,
        });
        process.stdout.write(JSON.stringify({ id, ok: true, out }) + "\n");
      } catch (e) {
        process.stdout.write(JSON.stringify({ id, ok: false, error: String(e && e.message || e) }) + "\n");
      }
    });
  } else {
    const profilePath = arg("profile", path.join(__dirname, "profile.default.json"));
    const url = arg("url");
    const phase = arg("phase", "execute");
    if (!url || !["execute", "final"].includes(phase)) {
      console.error('usage: node xal_gen.js --url <register url> --phase execute|final [--profile p.json] [--state s.json] [--ua "<ua>"] [--new-identity]');
      process.exit(2);
    }
    const profile = JSON.parse(fs.readFileSync(profilePath, "utf8"));
    const out = generate({
      profile,
      url,
      phase,
      stateFile: arg("state", null),
      ua: arg("ua", null),
      newIdentity: arg("new-identity", false) === true,
      tzZone: arg("tz-zone", null),
      tzOffset: arg("tz-offset", null),
      locale: arg("locale", null),
    });
    process.stdout.write(JSON.stringify(out) + "\n");
  }
}
