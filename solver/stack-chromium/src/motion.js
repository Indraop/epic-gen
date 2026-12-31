// Human pointer motion for the challenge frame: plans WHERE the pointer goes (trajectory) and HOW FAST it moves along
// it (velocity) as one model, then plays the plan as mouse and pointer events at display-frame pace.
//
//   duration    Fitts' law: T = a + b * log2(distance / target + 1), with per-move noise
//   trajectory  a cubic Bezier bowed to one side (bow grows with distance), plus 8-12 Hz hand tremor that fades out
//               at both ends; long moves sometimes overshoot the target and come back with a short correction
//   velocity    minimum-jerk position profile s(u) = 10u^3 - 15u^4 + 6u^5 (bell-shaped speed, zero at both ends),
//               time-warped so the speed peak lands a little before the middle, as in real reaching movements
//   matching    the curve is re-parameterised by ARC LENGTH, so each sample sits at exactly the distance the velocity
//               profile asks for at that moment: the speed along the path is the planned bell, not an artefact of the
//               Bezier's own parameter
//
// Shared by frame.js (content script) as globalThis.StackMotion; also loadable in Node for tests (module.exports).
(() => {
  "use strict";

  const rand = (a, b) => a + Math.random() * (b - a);
  const clamp = (v, a, b) => Math.max(a, Math.min(b, v));
  const gauss = () => {
    let u = 0, v = 0;
    while (u === 0) u = Math.random();
    while (v === 0) v = Math.random();
    return Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * v);
  };

  // minimum-jerk position, 0..1 -> 0..1
  const minJerk = (u) => u * u * u * (10 - 15 * u + 6 * u * u);

  function fittsMs(distance, target) {
    const id = Math.log2(distance / Math.max(6, target) + 1);
    return clamp(110 + 135 * id + gauss() * 28, 90, 1500);
  }

  function bezier(p0, p1, p2, p3, t) {
    const u = 1 - t;
    return {
      x: u * u * u * p0.x + 3 * u * u * t * p1.x + 3 * u * t * t * p2.x + t * t * t * p3.x,
      y: u * u * u * p0.y + 3 * u * u * t * p1.y + 3 * u * t * t * p2.y + t * t * t * p3.y,
    };
  }

  // arc-length table of the curve, so a distance along the path maps back to a point
  function arcTable(p0, p1, p2, p3, n = 240) {
    const pts = [p0];
    const len = [0];
    for (let i = 1; i <= n; i++) {
      const p = bezier(p0, p1, p2, p3, i / n);
      len.push(len[i - 1] + Math.hypot(p.x - pts[i - 1].x, p.y - pts[i - 1].y));
      pts.push(p);
    }
    return { pts, len, total: len[n] };
  }

  function pointAt(table, s) {
    const { pts, len } = table;
    let lo = 0, hi = len.length - 1;
    while (hi - lo > 1) {
      const mid = (lo + hi) >> 1;
      if (len[mid] < s) lo = mid; else hi = mid;
    }
    const seg = len[hi] - len[lo] || 1;
    const k = clamp((s - len[lo]) / seg, 0, 1);
    return { x: pts[lo].x + (pts[hi].x - pts[lo].x) * k, y: pts[lo].y + (pts[hi].y - pts[lo].y) * k };
  }

  // One submovement: timed samples [{t, x, y}] from a to b (t in ms from the start of this submovement).
  function submovement(a, b, opts) {
    const dx = b.x - a.x, dy = b.y - a.y;
    const d = Math.hypot(dx, dy);
    if (d < 0.5) return [{ t: 0, x: b.x, y: b.y }];
    const ux = dx / d, uy = dy / d;          // along the move
    const nx = -uy, ny = ux;                 // normal to it
    const bow = (opts.bow ?? 1) * d * clamp(0.06 + Math.abs(gauss()) * 0.07, 0.02, 0.22) * (Math.random() < 0.5 ? -1 : 1);
    const p1 = { x: a.x + dx * rand(0.22, 0.38) + nx * bow * rand(0.7, 1.2), y: a.y + dy * rand(0.22, 0.38) + ny * bow * rand(0.7, 1.2) };
    const p2 = { x: a.x + dx * rand(0.62, 0.8) + nx * bow * rand(0.5, 1.0), y: a.y + dy * rand(0.62, 0.8) + ny * bow * rand(0.5, 1.0) };
    const table = arcTable(a, p1, p2, b);
    const T = (opts.durationMs ?? fittsMs(d, opts.target ?? 24)) * (opts.slow ?? 1);
    const warp = rand(0.82, 0.95);           // < 1: the speed peak comes a little before the middle
    const frame = opts.frameMs ?? 16.7;
    const tremorA = opts.tremor ?? rand(0.25, 0.7);
    const tremorF = rand(8, 12) / 1000;      // cycles per ms
    const phase = rand(0, 2 * Math.PI);
    const out = [];
    for (let t = 0; ; t += frame + gauss() * 1.2) {
      const tt = Math.min(t, T);
      const u = tt / T;
      const s = table.total * minJerk(Math.pow(u, warp));
      const p = pointAt(table, s);
      const fade = Math.sin(Math.PI * u);    // tremor is zero at both ends, so the end point is exact
      const w = tremorA * fade * Math.sin(2 * Math.PI * tremorF * tt + phase);
      out.push({ t: tt, x: p.x + nx * w, y: p.y + ny * w });
      if (tt >= T) break;
    }
    return out;
  }

  // The whole move: a primary submovement, and on long moves sometimes an overshoot plus a correction.
  function plan(from, to, opts = {}) {
    const d = Math.hypot(to.x - from.x, to.y - from.y);
    const target = opts.target ?? 24;
    const overshoot = opts.overshoot !== false && d > 140 && Math.random() < 0.3;
    let samples;
    if (overshoot) {
      const ux = (to.x - from.x) / d, uy = (to.y - from.y) / d;
      const over = d * rand(0.03, 0.08);
      const side = d * rand(-0.02, 0.02);
      const mid = { x: to.x + ux * over - uy * side, y: to.y + uy * over + ux * side };
      const first = submovement(from, mid, { ...opts, target: target * 2 });
      const pause = rand(25, 70);
      const fix = submovement(mid, to, { ...opts, bow: 0.4, target, tremor: 0.2 });
      const t0 = first[first.length - 1].t + pause;
      samples = first.concat(fix.slice(1).map((p) => ({ ...p, t: p.t + t0 })));
    } else {
      samples = submovement(from, to, opts);
    }
    // what a browser reports: whole CSS pixels, and only when the position changed
    const out = [];
    for (const p of samples) {
      const q = { t: Math.round(p.t), x: Math.round(p.x), y: Math.round(p.y) };
      const last = out[out.length - 1];
      if (!last || last.x !== q.x || last.y !== q.y) out.push(q);
    }
    const end = { t: Math.round(samples[samples.length - 1].t), x: Math.round(to.x), y: Math.round(to.y) };
    const last = out[out.length - 1];
    if (last.x !== end.x || last.y !== end.y) out.push(end);
    return out;
  }

  // ── playing a plan in a document ─────────────────────────────────────────────────────────────────
  function create(win) {
    const doc = win.document;
    let pos = null;           // last pointer position in this frame
    let over = null;          // element currently under the pointer
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

    function dispatch(target, type, x, y, buttons, extra = {}) {
      const init = {
        bubbles: !/enter|leave/.test(type), cancelable: !/enter|leave/.test(type), composed: true, view: win,
        clientX: x, clientY: y, screenX: x + win.screenX, screenY: y + win.screenY,
        button: 0, buttons, detail: type === "click" ? 1 : 0, ...extra,
      };
      if (type.startsWith("pointer")) {
        target.dispatchEvent(new win.PointerEvent(type, { ...init, pointerId: 1, pointerType: "mouse", isPrimary: true, width: 1, height: 1, pressure: buttons ? 0.5 : 0 }));
      } else {
        target.dispatchEvent(new win.MouseEvent(type, init));
      }
    }

    function hit(x, y, fallback) {
      const el = doc.elementFromPoint(x, y);
      return el || fallback || doc.body || doc.documentElement;
    }

    function hover(el, x, y, buttons) {
      if (el === over) return;
      if (over && over.isConnected) {
        dispatch(over, "pointerout", x, y, buttons, { relatedTarget: el });
        dispatch(over, "pointerleave", x, y, buttons, { relatedTarget: el });
        dispatch(over, "mouseout", x, y, buttons, { relatedTarget: el });
        dispatch(over, "mouseleave", x, y, buttons, { relatedTarget: el });
      }
      dispatch(el, "pointerover", x, y, buttons, { relatedTarget: over });
      dispatch(el, "pointerenter", x, y, buttons, { relatedTarget: over });
      dispatch(el, "mouseover", x, y, buttons, { relatedTarget: over });
      dispatch(el, "mouseenter", x, y, buttons, { relatedTarget: over });
      over = el;
    }

    // a pointer that enters this frame comes in from one of its edges
    function entry(to) {
      const w = win.innerWidth, h = win.innerHeight;
      const edge = Math.floor(rand(0, 4));
      if (edge === 0) return { x: rand(0, w), y: h - 1 };
      if (edge === 1) return { x: w - 1, y: rand(0, h) };
      if (edge === 2) return { x: 0, y: rand(0, h) };
      return { x: clamp(to.x + rand(-120, 120), 0, w - 1), y: 0 };
    }

    async function moveTo(x, y, { target = 24, buttons = 0, fallback = null, slow = 1 } = {}) {
      const from = pos || entry({ x, y });
      const samples = plan(from, { x, y }, { target, slow, overshoot: !buttons });
      const t0 = performance.now();
      let prev = from;
      for (const p of samples) {
        const wait = t0 + p.t - performance.now();
        if (wait > 1) await sleep(wait);
        const el = buttons && fallback ? fallback : hit(p.x, p.y, fallback); // a held button keeps its target
        if (!buttons) hover(el, p.x, p.y, buttons);
        const mv = { movementX: Math.round(p.x - prev.x), movementY: Math.round(p.y - prev.y) };
        dispatch(el, "pointermove", p.x, p.y, buttons, mv);
        dispatch(el, "mousemove", p.x, p.y, buttons, mv);
        prev = p;
      }
      pos = { x: Math.round(x), y: Math.round(y) };
    }

    async function click(x, y, { target = 24, fallback = null } = {}) {
      await moveTo(x, y, { target, fallback });
      await sleep(rand(70, 190));            // eyes confirm the target before the press
      const el = hit(pos.x, pos.y, fallback);
      dispatch(el, "pointerdown", pos.x, pos.y, 1);
      dispatch(el, "mousedown", pos.x, pos.y, 1);
      await sleep(rand(65, 135));
      dispatch(el, "pointerup", pos.x, pos.y, 0);
      dispatch(el, "mouseup", pos.x, pos.y, 0);
      dispatch(el, "click", pos.x, pos.y, 0);
    }

    async function drag(from, to, { target = 24, fallback = null } = {}) {
      await moveTo(from.x, from.y, { target: 30, fallback });
      await sleep(rand(80, 180));
      const el = hit(pos.x, pos.y, fallback);
      dispatch(el, "pointerdown", pos.x, pos.y, 1);
      dispatch(el, "mousedown", pos.x, pos.y, 1);
      await sleep(rand(90, 170));            // the grip settles before the pull
      await moveTo(to.x, to.y, { target, buttons: 1, fallback: el, slow: rand(1.15, 1.4) });
      await sleep(rand(70, 160));            // aligning the piece before letting go
      dispatch(el, "pointerup", pos.x, pos.y, 0);
      dispatch(el, "mouseup", pos.x, pos.y, 0);
    }

    return { moveTo, click, drag, get position() { return pos; } };
  }

  const api = { plan, create, fittsMs, minJerk };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else globalThis.StackMotion = api;
})();
