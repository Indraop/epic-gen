// Runs in the PopularCaptcha frame's own JavaScript world, before the widget's scripts (manifest: world MAIN,
// document_start). It has two jobs and touches nothing else:
//   1. pick up the challenge when the widget decodes it. The getcaptcha response usually arrives encrypted, so the
//      network copy is useless; the decoder writes a "tasklist" field onto the challenge object, which a setter on
//      Object.prototype sees. The widget asks for plain JSON instead when the site has encryption off, and for the
//      rest of the frame's life after any failed getcaptcha (a slow network, a proxy): then JSON.parse (XHR) or
//      Response.json (fetch) builds the object without running setters, so both are watched as well.
//   2. note where the canvas draws each challenge image, so answers given in image pixels can be clicked exactly.
// Both go to the extension's isolated script (frame.js) as JSON strings on "stack-ext:*" document events.
(() => {
  "use strict";

  // Only inside the captcha's own frames: injection into an already-open tab reaches the site's frames as well.
  if (!/(^|\.)hcaptcha\.com$/.test(location.hostname) || !/\/captcha\//.test(location.pathname)) return;
  // Already installed in this frame (the manifest copy, or one injected into an open page after an install or
  // update): the existing hooks keep emitting, whichever frame.js copy is alive listens. Our setter carries MARK;
  // a "tasklist" hook that is not ours (another captcha extension) is chained below, not a reason to stand down.
  const MARK = Symbol.for("stk.hook.7f3c1e");
  const own = () => {
    const d = Object.getOwnPropertyDescriptor(Object.prototype, "tasklist");
    return !!(d && d.set && d.set[MARK]);
  };
  if (own()) return;

  const emitRaw = (type, json) => {
    try {
      document.dispatchEvent(new CustomEvent("stack-ext:" + type, { detail: json }));
    } catch (e) {}
  };

  // Patched natives keep their native source text, so integrity checks see what they expect.
  const nativeToString = Function.prototype.toString;
  const sources = new WeakMap();
  const toString = { toString() { return sources.has(this) ? sources.get(this) : nativeToString.call(this); } }.toString;
  sources.set(toString, nativeToString.call(nativeToString));
  Object.defineProperty(Function.prototype, "toString", { value: toString, writable: true, enumerable: false, configurable: true });
  const disguise = (fn, original) => {
    sources.set(fn, nativeToString.call(original));
    Object.defineProperty(fn, "length", { value: original.length, configurable: true });
    return fn;
  };

  // 1. the challenge
  const offered = new WeakSet();
  let offeredCount = 0;
  let drawCount = 0;
  const offer = (obj) => {
    try {
      if (!obj || offered.has(obj) || !Array.isArray(obj.tasklist) || !obj.tasklist.length || typeof obj.request_type !== "string") return;
      offered.add(obj);
      offeredCount += 1;
      emitRaw("challenge", JSON.stringify(obj));
    } catch (e) {}
  };
  // own: our setter alone; chained: another script's tasklist hook runs first, then ours; locked: another script
  // made the property non-configurable, so nothing can be caught here
  const install = () => {
    if (own()) return "own";
    const prev = Object.getOwnPropertyDescriptor(Object.prototype, "tasklist");
    if (prev && !prev.configurable) return "locked";
    const prevSet = prev && prev.set;
    const set = {
      set tasklist(value) {
        if (prevSet) {
          try { prevSet.call(this, value); } catch (e) {}
        }
        if (!Object.prototype.hasOwnProperty.call(this, "tasklist")) {
          Object.defineProperty(this, "tasklist", { value, writable: true, enumerable: true, configurable: true });
        }
        const target = this;
        setTimeout(() => offer(target), 0); // the decoder fills the remaining fields synchronously
      },
    };
    const setter = Object.getOwnPropertyDescriptor(set, "tasklist").set;
    Object.defineProperty(setter, MARK, { value: true });
    Object.defineProperty(Object.prototype, "tasklist", { configurable: true, enumerable: false, get: prev && prev.get, set: setter });
    return prev ? "chained" : "own";
  };
  let mode = install();

  // the plain JSON route: only the parsed top level is looked at, so other JSON costs one property read
  let plainCount = 0;
  const offerParsed = (out) => {
    if (out && typeof out === "object" && Array.isArray(out.tasklist)) {
      plainCount += 1;
      setTimeout(() => offer(out), 0);
    }
    return out;
  };
  const parse = JSON.parse;
  const patchedParse = {
    parse(text, reviver) {
      return offerParsed(parse.apply(this, arguments));
    },
  }.parse;
  Object.defineProperty(JSON, "parse", { value: disguise(patchedParse, parse), writable: true, enumerable: false, configurable: true });
  const resp = window.Response && window.Response.prototype;
  if (resp && typeof resp.json === "function") {
    const json = resp.json;
    const patchedJson = {
      json() {
        return json.apply(this, arguments).then(offerParsed);
      },
    }.json;
    Object.defineProperty(resp, "json", { value: disguise(patchedJson, json), writable: true, enumerable: true, configurable: true });
  }

  // frame.js asks when a challenge is on screen but none arrived: hook again if another script replaced ours since,
  // and report the state for the popup's diagnostics
  document.addEventListener("stack-ext:ping", () => {
    if (!own()) mode = install();
    emitRaw("pong", JSON.stringify({ mode, offered: offeredCount, plain: plainCount, draws: drawCount, build: (location.pathname.split("/")[3] || "").slice(0, 8) }));
  });

  // 2. where images are drawn
  const proto = window.CanvasRenderingContext2D && window.CanvasRenderingContext2D.prototype;
  if (!proto) return;
  const drawImage = proto.drawImage;
  const last = new Map();
  const note = (ctx, img, a) => {
    const url = img && (img.currentSrc || img.src);
    const canvas = ctx.canvas;
    if (typeof url !== "string" || !/^https:/.test(url) || !(canvas instanceof HTMLCanvasElement)) return;
    const nw = img.naturalWidth || img.videoWidth || img.width || 0;
    const nh = img.naturalHeight || img.videoHeight || img.height || 0;
    let sx = 0, sy = 0, sw = nw, sh = nh, dx, dy, dw, dh;
    if (a.length >= 8) [sx, sy, sw, sh, dx, dy, dw, dh] = a;
    else if (a.length >= 4) [dx, dy, dw, dh] = a;
    else if (a.length >= 2) { [dx, dy] = a; dw = nw; dh = nh; }
    else return;
    const m = ctx.getTransform();
    const x0 = m.a * dx + m.c * dy + m.e, y0 = m.b * dx + m.d * dy + m.f;
    const x1 = m.a * (dx + dw) + m.c * (dy + dh) + m.e, y1 = m.b * (dx + dw) + m.d * (dy + dh) + m.f;
    const rec = { url, nw, nh, sx, sy, sw, sh, x: x0, y: y0, w: x1 - x0, h: y1 - y0, cw: canvas.width, ch: canvas.height };
    const sig = [rec.x, rec.y, rec.w, rec.h, rec.cw, rec.ch, sx, sy, sw, sh].map(Math.round).join(",");
    if (last.get(url) === sig) return;
    last.set(url, sig);
    drawCount += 1;
    emitRaw("draw", JSON.stringify(rec));
  };
  const patched = {
    drawImage(img) {
      const out = drawImage.apply(this, arguments);
      try { note(this, img, Array.prototype.slice.call(arguments, 1)); } catch (e) {}
      return out;
    },
  }.drawImage;
  Object.defineProperty(proto, "drawImage", { value: disguise(patched, drawImage), writable: true, enumerable: true, configurable: true });
})();
