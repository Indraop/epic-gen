// Runs in every PopularCaptcha frame (isolated world). The checkbox frame opens the challenge when STACK is ready;
// the challenge frame sends the decoded challenge (from hook.js) to the service worker, gets STACK's answers and
// enters them with mouse-like input: clicks for area tasks and tiles, drags for drag-and-drop pieces.
(() => {
  "use strict";

  const hash = location.hash || "";
  const role = /(?:^|[#&])frame=checkbox(?:&|$)/.test(hash) ? "checkbox" : /(?:^|[#&])frame=challenge(?:&|$)/.test(hash) ? "challenge" : "";
  if (!role) return;

  // extension/pack.py stamps the bundle number here; the copy in the source tree is 0
  const BUILD = 1793131572;

  // One live copy per frame. Copies can meet: the packaged one (isolated world) and an update from the bundle
  // (chrome.userScripts, its own world), or one injected into a frame that was open when STACK was installed or
  // updated. A copy whose extension context is gone (an update) is orphaned and does nothing. Live copies agree through
  // a synchronous DOM event: the newer build takes over, an older one retires; the same build keeps the first copy.
  let retired = false;
  const alive = () => {
    if (retired) return false;
    try {
      return !!(chrome.runtime && chrome.runtime.id);
    } catch (e) {
      return false;
    }
  };
  if (typeof globalThis.__stackFrameAlive === "function" && globalThis.__stackFrameAlive()) return;
  globalThis.__stackFrameAlive = alive;
  if (!globalThis.StackMotion) return;
  const token = Math.random().toString(36).slice(2);
  let outranked = false;
  const onHere = (e) => {
    let d = null;
    try { d = JSON.parse(e.detail); } catch (_) {}
    if (d && d.token !== token) outranked = true;
  };
  document.addEventListener("stack-ext:here", onHere);
  document.dispatchEvent(new CustomEvent("stack-ext:hello", { detail: JSON.stringify({ build: BUILD, token }) }));
  document.removeEventListener("stack-ext:here", onHere);
  if (outranked) {
    retired = true;
    return;
  }
  document.addEventListener("stack-ext:hello", (e) => {
    let other = null;
    try { other = JSON.parse(e.detail); } catch (_) {}
    if (!other || other.token === token || retired) return;
    if (alive() && !(Number(other.build) > BUILD)) {
      document.dispatchEvent(new CustomEvent("stack-ext:here", { detail: JSON.stringify({ token, build: BUILD }) }));
    } else {
      retired = true;
    }
  });

  const SUPPORTED = new Set(["image_label_binary", "image_label_area_select", "image_drag_drop"]);
  const MAX_ANSWERED_PER_PAGE = 8;     // a page that keeps failing stops spending the user's credit
  const MAX_REFRESHES = 10;            // a new challenge is free: unsolved and unreadable ones are swapped
  const READY_WAIT_MS = 60000;         // the worker may still be waking up or refreshing the account
  const MISSED_AFTER_MS = 4000;        // a challenge on screen that never reached this script
  // solve errors a new challenge cannot fix (background.js / the API's error codes)
  const PERMANENT = /^(invalid_key|account_banned|quota_exhausted|insufficient_balance|not_ready|forbidden|bad_request|bad_json|too_large|http_40[0-4])$/;

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const rand = (a, b) => a + Math.random() * (b - a);

  // promise form: the same call works here and in the update bundle's user-script world
  const send = (msg) =>
    new Promise((resolve) => {
      try {
        Promise.resolve(chrome.runtime.sendMessage(msg)).then((res) => resolve(res || null), () => resolve(null));
      } catch (e) {
        resolve(null); // extension reloaded or removed: this frame's script is orphaned
      }
    });

  let cachedState = null;
  let cachedAt = 0;
  async function getState(maxAgeMs = 3000) {
    if (!cachedState || performance.now() - cachedAt > maxAgeMs) {
      cachedState = (await send({ type: "state" })) || { ready: false, unreachable: true, settings: {} };
      cachedAt = performance.now();
    }
    return cachedState;
  }

  // why the service is not solving, for the chip; null when the user switched it off (then the chip stays hidden)
  function notReadyReason(st) {
    if (st.unreachable) return "Starting up";
    if (!st.enabled) return null;
    if (!st.hasKey) return "Add your API key in the extension";
    if (!st.keyOk) return (st.accountError && st.accountError.code === "offline") ? "Cannot reach stackrecog.com" : "Check your API key";
    if (!st.credit) return "No credit left on your account";
    return "Not ready";
  }

  // ── input: human pointer motion (src/motion.js plans trajectory and velocity together) ─────────────
  const motion = globalThis.StackMotion.create(window);

  async function clickAt(target, x, y, size = 24) {
    await motion.click(x, y, { target: size, fallback: target });
  }

  async function clickElement(el) {
    const r = el.getBoundingClientRect();
    // people aim near the middle of a control, not at its exact centre
    const x = r.left + r.width * (0.5 + 0.18 * (Math.random() + Math.random() - 1));
    const y = r.top + r.height * (0.5 + 0.18 * (Math.random() + Math.random() - 1));
    await clickAt(el, x, y, Math.min(r.width, r.height));
  }

  async function dragOn(target, a, b) {
    await motion.drag(a, b, { target: 24, fallback: target });
  }

  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    return r.width > 4 && r.height > 4;
  };

  // ── checkbox frame: open the challenge once the widget is on screen ─────────────────────────────
  function runCheckbox() {
    let opened = false;
    let onScreen = false;
    const tick = async () => {
      if (opened || !onScreen || document.visibilityState !== "visible" || !alive()) return;
      const box = document.getElementById("checkbox");
      if (!visible(box) || box.getAttribute("aria-checked") === "true") return;
      const st = await getState();
      if (opened || !st.ready || !st.settings.autoOpen) return;
      opened = true; // once per page load: an expired token is left for the page or the user to renew
      await sleep(rand(450, 1000));
      await clickElement(box);
    };
    const start = () => {
      new IntersectionObserver((entries) => {
        onScreen = entries.some((e) => e.intersectionRatio >= 0.5);
        tick();
      }, { threshold: [0, 0.5, 1] }).observe(document.documentElement);
      setInterval(tick, 1200);
    };
    if (document.documentElement) start();
    else document.addEventListener("DOMContentLoaded", start, { once: true });
  }

  // ── status chip inside the challenge frame ───────────────────────────────────────────────────────
  function makeChip() {
    let host = null;
    let box = null;
    let text = null;
    let hideTimer = null;
    const build = () => {
      if (host || !document.body) return;
      host = document.createElement("div");
      host.style.cssText = "all:initial;position:fixed;z-index:2147483647;top:8px;right:8px;pointer-events:none;";
      const root = host.attachShadow({ mode: "closed" });
      root.innerHTML = `<style>
        .c{display:flex;align-items:center;gap:7px;padding:5px 8px 5px 7px;background:#0b0d11;border:1px solid #363d47;border-radius:2px;
           color:#eceef1;font:600 11px/1.2 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;letter-spacing:.01em;
           opacity:0;transform:translateY(-6px);transition:opacity .35s cubic-bezier(.22,1,.36,1),transform .35s cubic-bezier(.22,1,.36,1)}
        .c.on{opacity:1;transform:none}
        .m{display:grid;grid-template-rows:3px 7px;width:10px;gap:0}
        .m i{display:block;background:#f0703f}.m b{display:block;background:#eceef1}
        .s{color:#a3a9b2;font-weight:500}
        .d{width:6px;height:6px;border-radius:50%;background:#858c97;flex:none}
        .busy .d{background:#f0703f;animation:p 1.1s ease-in-out infinite}
        .ok .d{background:#4cbf86}.warn .d{background:#e2b155}.error .d{background:#f2766b}
        @keyframes p{50%{opacity:.35}}
      </style><div class="c"><span class="m"><i></i><b></b></span><span>STACK</span><span class="d"></span><span class="s"></span></div>`;
      box = root.querySelector(".c");
      text = root.querySelector(".s");
      document.documentElement.appendChild(host);
    };
    return {
      show(kind, message) {
        build();
        if (!box) return;
        clearTimeout(hideTimer);
        box.className = "c on " + kind;
        text.textContent = message;
      },
      hide(afterMs = 0) {
        clearTimeout(hideTimer);
        hideTimer = setTimeout(() => box && (box.className = box.className.replace(" on", "")), afterMs);
      },
    };
  }

  // ── challenge frame ──────────────────────────────────────────────────────────────────────────────
  function runChallenge() {
    // image URL -> where the canvas drew it (from hook.js). Keys drop the query and the file extension: the widget
    // plays a task's video from "<datapoint_uri>.webm" and some images carry ".jpeg" on one side only.
    const draws = new Map();
    const norm = (u) => String(u || "").replace(/[?#].*$/, "").replace(/\.(?:jpe?g|png|webp|gif|avif|webm|mp4|m4v|mov)$/i, "");
    const drawOf = (u) => draws.get(norm(u));
    let pending = null;      // newest decoded challenge not handled yet
    let active = null;       // the challenge being handled
    let busy = false;
    let answered = 0;
    let refreshes = 0;
    let captured = 0;        // challenges that reached this script
    const chip = makeChip();

    document.addEventListener("stack-ext:draw", (e) => {
      if (!alive()) return;
      try {
        const d = JSON.parse(e.detail);
        if (d && d.url && d.w > 0 && d.h > 0 && d.sw > 0 && d.sh > 0) draws.set(norm(d.url), d);
      } catch (_) {}
    });
    document.addEventListener("stack-ext:challenge", (e) => {
      if (!alive()) return;
      let ch;
      try { ch = JSON.parse(e.detail); } catch (_) { return; }
      if (!ch || !Array.isArray(ch.tasklist) || (active && active.key === ch.key) || (pending && pending.key === ch.key)) return;
      captured += 1;
      send({ type: "seen", what: "captured" });
      pending = ch;
      pump();
    });

    // A challenge the widget decoded before this script was running (the page was open while STACK was installed or
    // updated) never arrives as an event, and the frame would sit there untouched. When a challenge has been on
    // screen for a few seconds and none reached us, load a new one: hook.js catches that one.
    let onScreen = false;
    let shownSince = 0;
    const start = () =>
      new IntersectionObserver((entries) => {
        onScreen = entries.some((e) => e.intersectionRatio > 0);
      }, { threshold: [0, 0.01] }).observe(document.documentElement);
    if (document.documentElement) start();
    else document.addEventListener("DOMContentLoaded", start, { once: true });
    const promptShown = () => {
      const p = document.querySelector(".prompt-text, #prompt-question");
      return !!p && visible(p) && !!(p.innerText || "").trim();
    };
    // hook.js answers a ping with its state (and hooks again if another script replaced it), for the popup's
    // diagnostics: "own" / "chained" (another captcha extension also hooks) / "locked" (it blocks STACK)
    let lastPong = null;
    let problem = false;
    document.addEventListener("stack-ext:pong", (e) => {
      try { lastPong = JSON.parse(e.detail); } catch (_) {}
    });
    const ping = () => {
      lastPong = null;
      document.dispatchEvent(new CustomEvent("stack-ext:ping"));   // listeners run synchronously
      return lastPong;
    };
    const report = (state) =>
      send({ type: "diag", diag: { state, hook: lastPong, captured, refreshes, ua: navigator.userAgent.slice(0, 160),
                                   screen: { dpr: devicePixelRatio, w: screen.width, h: screen.height } } });
    document.addEventListener("stack-ext:challenge", () => {
      if (problem && alive()) { problem = false; ping(); report("ok"); }
    });

    setInterval(async () => {
      if (!alive() || captured || busy || pending) return;
      if (!onScreen || !promptShown()) { shownSince = 0; return; }
      if (!shownSince) { shownSince = performance.now(); return; }
      if (performance.now() - shownSince < MISSED_AFTER_MS) return;
      const st = await getState();
      if (!st.ready || !st.settings.autoSolve || captured) return;
      shownSince = performance.now() + 6000;   // give the new challenge time to arrive before trying again
      const pong = ping();
      problem = true;
      if (refreshes >= MAX_REFRESHES) {
        report(pong ? "unreadable" : "no-hook");
        chip.show("error", pong && pong.mode === "locked" ? "Another extension blocks STACK here" : "STACK cannot read challenges on this page");
        return;
      }
      report(pong ? "missed" : "no-hook");
      await refresh("Loading a challenge STACK can read");
    }, 1000);

    // a newer challenge arrived, or a newer copy of this script took the frame over
    const stale = (ch) => !alive() || (!!pending && pending.key !== ch.key);

    async function pump() {
      if (busy || !pending) return;
      busy = true;
      active = pending;
      pending = null;
      try {
        await handle(active);
      } catch (e) {
        chip.show("error", "Could not finish this challenge");
      } finally {
        busy = false;
        if (pending) pump();
      }
    }

    async function waitFor(fn, ch, timeoutMs) {
      const end = performance.now() + timeoutMs;
      while (performance.now() < end) {
        if (stale(ch)) return null;
        const v = fn();
        if (v) return v;
        await sleep(100);
      }
      return null;
    }

    const tileImage = (tile) => {
      const el = tile.querySelector(".image") || tile;
      const m = /url\(["']?([^"')]+)["']?\)/.exec(getComputedStyle(el).backgroundImage || "");
      return m ? m[1] : "";
    };
    const tiles = () => [...document.querySelectorAll(".task-grid .task, .task-image")].filter(visible);

    function shown(ch) {
      if (ch.request_type === "image_label_binary") {
        const urls = new Set(ch.tasklist.map((t) => norm(t.datapoint_uri)));
        return tiles().some((t) => urls.has(norm(tileImage(t))));
      }
      return !!drawOf(ch.tasklist[0].datapoint_uri);
    }

    function canvasFor(d) {
      const all = [...document.querySelectorAll("canvas")].filter((c) => c.width === d.cw && c.height === d.ch);
      return all.find(visible) || all[0] || null;
    }

    // a point in the image's own pixels (how STACK answers) -> the client point on the canvas that shows it
    function toClient(d, ix, iy) {
      const canvas = canvasFor(d);
      if (!canvas) return null;
      const r = canvas.getBoundingClientRect();
      const cx = d.x + ((ix - d.sx) / d.sw) * d.w;
      const cy = d.y + ((iy - d.sy) / d.sh) * d.h;
      return { canvas, x: r.left + (cx * r.width) / d.cw, y: r.top + (cy * r.height) / d.ch };
    }

    function centerOf(d) {
      return toClient(d, d.sx + d.sw / 2, d.sy + d.sh / 2);
    }

    async function submit() {
      await sleep(rand(350, 750));
      const btn = document.querySelector(".button-submit");
      if (btn && visible(btn)) await clickElement(btn);
    }

    async function applyBinary(ch, answers) {
      const byUrl = new Map(ch.tasklist.map((t) => [norm(t.datapoint_uri), t]));
      const done = new Set();
      while (done.size < ch.tasklist.length) {
        const page = await waitFor(() => {
          const list = tiles().filter((t) => byUrl.has(norm(tileImage(t))) && !done.has(norm(tileImage(t))));
          return list.length ? list : null;
        }, ch, 15000);
        if (!page) return false;
        await sleep(rand(300, 700));
        for (const tile of page) {
          const url = norm(tileImage(tile));
          done.add(url);
          if (String(answers[byUrl.get(url).task_key]) === "true") {
            await clickElement(tile);
            await sleep(rand(120, 320));
          }
        }
        await submit();
      }
      return true;
    }

    async function applyCanvas(ch, answers) {
      const drag = ch.request_type === "image_drag_drop";
      for (const task of ch.tasklist) {
        const scene = await waitFor(() => drawOf(task.datapoint_uri), ch, 15000);
        if (!scene) return false;
        await sleep(rand(350, 800));
        const placements = Array.isArray(answers[task.task_key]) ? answers[task.task_key] : [];
        for (let i = 0; i < placements.length; i++) {
          const p = placements[i];
          const xy = p && p.entity_coords;
          if (!Array.isArray(xy) || xy.length < 2) continue;
          const to = toClient(scene, Number(xy[0]), Number(xy[1]));
          if (!to) return false;
          if (drag) {
            const ents = task.entities || [];
            const ent = ents.find((e) => String(e.entity_id) === String(p.entity_name)) || ents[i];
            const piece = ent && drawOf(ent.entity_uri);
            const from = piece && centerOf(piece);
            if (!from) return false;
            await dragOn(to.canvas, from, to);
          } else {
            await clickAt(to.canvas, to.x, to.y);
          }
          await sleep(rand(180, 420));
        }
        await submit();
      }
      return true;
    }

    // the widget's own "new challenge" button: free, and the new challenge arrives through hook.js again
    async function refresh(message) {
      const again = document.querySelector(".refresh.button");
      if (!again || !visible(again)) return false;
      refreshes += 1;
      chip.show("warn", message);
      await sleep(rand(500, 1000));
      await clickElement(again);
      return true;
    }

    async function handle(ch) {
      if (!alive()) return;
      let st = await getState(0);
      if (!st.ready) {
        // say why instead of leaving the challenge untouched, and keep checking while it is still the current one
        const reason = notReadyReason(st);
        if (reason === null) return;
        chip.show("warn", reason);
        const until = performance.now() + READY_WAIT_MS;
        while (!st.ready && performance.now() < until && !stale(ch) && alive()) {
          await sleep(2000);
          st = await getState(0);
          const r = notReadyReason(st);
          if (r === null) { chip.hide(); return; }
          if (!st.ready) chip.show("warn", r);
        }
        if (!st.ready || stale(ch)) return;
      }
      if (!st.settings.autoSolve) { chip.hide(); return; }
      if (!SUPPORTED.has(ch.request_type)) {
        chip.show("warn", "This challenge type is not supported");
        chip.hide(4000);
        return;
      }
      if (answered >= MAX_ANSWERED_PER_PAGE) {
        chip.show("warn", "Paused on this page, reload to retry");
        return;
      }
      if (!(await waitFor(() => shown(ch), ch, 15000))) {
        if (stale(ch)) return;
        // the task never showed up in a form the extension can read: ask for another one instead of waiting
        if (refreshes < MAX_REFRESHES && (await refresh("Could not read this challenge, loading another"))) return;
        chip.show("warn", "Could not read this challenge");
        return;
      }
      chip.show("busy", "Solving");
      const res = await send({ type: "solve", challenge: ch });
      if (stale(ch)) return;
      if (!res || !res.ok) {
        // unsolved challenges are not billed and a new one is free: swap it
        if (res && res.unsolved && refreshes < MAX_REFRESHES && (await refresh("Not answered, loading another"))) return;
        if (res && res.unsolved) {
          chip.show("warn", "STACK cannot answer this challenge yet");
          return;
        }
        // a slow or busy moment (the first request after a server update can outlast the 45 s wait) is not the
        // user's problem: try a new challenge. Key, account and credit errors stay on screen.
        const code = (res && res.error && res.error.code) || "offline";
        if (!PERMANENT.test(code) && refreshes < MAX_REFRESHES && (await refresh("STACK was slow, loading another"))) return;
        chip.show("error", (res && res.error && res.error.message) || "STACK could not be reached");
        return;
      }
      answered += 1;
      chip.show("busy", "Answering");
      const ok = ch.request_type === "image_label_binary" ? await applyBinary(ch, res.answers) : await applyCanvas(ch, res.answers);
      if (!ok) {
        if (!stale(ch)) chip.show("error", "The challenge changed while answering");
        return;
      }
      chip.show("ok", "Answered in " + (Math.max(0, res.ms || 0) / 1000).toFixed(1) + " s");
      chip.hide(3500);
    }
  }

  send({ type: "seen", what: role });
  if (role === "checkbox") runCheckbox();
  else runChallenge();
})();
