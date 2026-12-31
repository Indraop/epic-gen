// STACK: FunCaptcha. Runs (isolated world) in the game frame a FunCaptcha opens under /fc/assets/, only
// when the user switched "FunCaptcha" on in the popup and granted access to the FunCaptcha hosts.
//
// The game frame does no networking of its own: its parent posts it the game (variant, game type, waves,
// sizes, the image list and the localized labels) and the frame shows the image, either by URL or, in
// encrypted mode, as a data: URI it decrypted itself. So the game is read from the parent's messages, the
// picture from what the frame displays (a signed image URL can be single-use: never fetched first), and the
// answer is given the way a person gives it: the right arrow `index` times, then Submit. Grid games (type 3)
// take a click on the cell. A game STACK declines is left alone for the person to answer.
(() => {
  if (window.__stkGame) return;
  window.__stkGame = true;

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const rand = (a, b) => a + Math.random() * (b - a);
  const motion = globalThis.StackMotion ? globalThis.StackMotion.create(window) : null;

  // ── status chip (same look as the PopularCaptcha frames) ─────────────────────────────────────────
  const chip = (() => {
    let box = null;
    let text = null;
    let hideTimer = null;
    const build = () => {
      if (box || !document.body) return;
      const host = document.createElement("div");
      host.style.cssText = "all:initial;position:fixed;z-index:2147483647;top:6px;right:6px;pointer-events:none;";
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
  })();

  const send = (msg) => new Promise((resolve) => {
    try {
      chrome.runtime.sendMessage(msg, (r) => resolve(chrome.runtime.lastError ? null : r));
    } catch (e) {
      resolve(null);                     // extension reloaded under us: this frame is orphaned
    }
  });

  // ── the game, from the parent's messages ─────────────────────────────────────────────────────────
  let game = null;          // { game_type, variant, question, key_size, answer_size, waves, labels }
  let labels = {};          // aria.right_arrow, 4.submit_button, ... in the user's language

  function parse(data) {
    if (typeof data === "string") {
      const s = data.trim();
      if (!s.startsWith("{") && !s.startsWith("[")) return null;
      try {
        return JSON.parse(s);
      } catch (e) {
        return null;
      }
    }
    return data && typeof data === "object" ? data : null;
  }

  // walk a message for the game object (gameType + customGUI) and a string table
  function scan(o, depth, found) {
    if (!o || typeof o !== "object" || depth > 7) return;
    if (Array.isArray(o)) {
      for (const v of o.slice(0, 50)) scan(v, depth + 1, found);
      return;
    }
    if ("gameType" in o && ("customGUI" in o || "instruction_string" in o)) found.game = o;
    if (o.string_table && typeof o.string_table === "object") found.table = o.string_table;
    for (const k of Object.keys(o).slice(0, 80)) {
      const v = o[k];
      if (v && typeof v === "object") scan(v, depth + 1, found);
      else if (typeof v === "string" && v.length > 20 && v.length < 200000 && (v[0] === "{" || v[0] === "[")) scan(parse(v), depth + 1, found);
    }
  }

  // the game frame's own /fc/gfct/ and /fc/ca/ replies, handed over by game-hook.js (page world)
  document.addEventListener("stk-game-data", (ev) => take(parse(ev.detail)));
  window.addEventListener("message", (ev) => take(parse(ev.data)));

  function take(data) {
    if (!data) return;
    verdictFrom(data);
    const found = {};
    scan(data, 0, found);
    if (found.table) labels = { ...labels, ...found.table };
    const g = found.game;
    if (!g) return;
    game = {
      game_type: Number(g.gameType) || 4,
      variant: String(g.instruction_string || g.game_variant || ""),
      question: "",
      key_size: g.key_width && g.key_height ? [Number(g.key_width), Number(g.key_height)] : undefined,
      answer_size: g.answer_width && g.answer_height ? [Number(g.answer_width), Number(g.answer_height)] : undefined,
      waves: Number(g.waves) || undefined,
    };
  }

  // the instruction line the frame shows: the question, in the user's language
  function instruction() {
    for (const el of document.querySelectorAll("h1, h2, h3, span, p, div")) {
      if (el.children.length) continue;
      const t = (el.textContent || "").trim();
      if (t.length >= 20 && t.length <= 300 && /[a-z]/i.test(t) && visible(el)) return t;
    }
    return "";
  }

  // ── what the frame shows ─────────────────────────────────────────────────────────────────────────
  const URL_RE = /url\(["']?(.*?)["']?\)/;
  const isChallengeUrl = (u) => !!u && (/\/rtig\//.test(u) || (/^data:image\//.test(u) && u.length > 4000) || /^blob:/.test(u));

  function shownImages() {
    const out = new Map();                 // url -> largest on-screen area
    for (const el of document.querySelectorAll("img, div, span, button, a")) {
      let u = el.tagName === "IMG" ? el.currentSrc || el.src : "";
      if (!isChallengeUrl(u)) {
        const bg = el.style.backgroundImage || getComputedStyle(el).backgroundImage;
        const m = bg && bg !== "none" ? URL_RE.exec(bg) : null;
        u = m ? m[1] : "";
      }
      if (!isChallengeUrl(u)) continue;
      const r = el.getBoundingClientRect();
      if (r.width < 40 || r.height < 40) continue;
      out.set(u, Math.max(out.get(u) || 0, r.width * r.height));
    }
    return out;
  }

  function currentImage() {
    let best = null;
    for (const [u, area] of shownImages()) if (!best || area > best[1]) best = [u, area];
    return best ? best[0] : null;
  }

  const toBase64 = (blob) => new Promise((resolve, reject) => {
    const fr = new FileReader();
    fr.onload = () => resolve(String(fr.result).replace(/^data:[^,]*,/, ""));
    fr.onerror = () => reject(fr.error);
    fr.readAsDataURL(blob);
  });

  // the picture as the frame has it: a data: URI is the bytes already; a URL is re-drawn from the copy the page
  // loaded (memory cache), and only fetched when the canvas refuses it
  async function imageBytes(u) {
    if (u.startsWith("data:")) return u.replace(/^data:[^,]*,/, "");
    try {
      const img = new Image();
      img.src = u;
      await img.decode();
      const c = document.createElement("canvas");
      c.width = img.naturalWidth;
      c.height = img.naturalHeight;
      c.getContext("2d").drawImage(img, 0, 0);
      return c.toDataURL("image/jpeg", 0.95).replace(/^data:[^,]*,/, "");
    } catch (e) {
      const res = await fetch(u, { credentials: "include" });
      if (!res.ok) throw new Error("image " + res.status);
      return toBase64(await res.blob());
    }
  }

  // ── controls ─────────────────────────────────────────────────────────────────────────────────────
  const visible = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 4 && r.height > 4 && s.visibility !== "hidden" && s.display !== "none" && Number(s.opacity) > 0.05;
  };

  function arrows() {
    const all = [...document.querySelectorAll('a[role="button"][aria-label], button[aria-label]')].filter(visible);
    const right = labels["aria.right_arrow"];
    const left = labels["aria.left_arrow"];
    let r = right ? all.find((a) => a.getAttribute("aria-label") === right) : null;
    let l = left ? all.find((a) => a.getAttribute("aria-label") === left) : null;
    if (!r) r = all.find((a) => /next|right|droite|direita|derecha|weiter|rechts/i.test(a.getAttribute("aria-label") || ""));
    if (!l) l = all.find((a) => /prev|left|gauche|esquerda|izquierda|zurück|links/i.test(a.getAttribute("aria-label") || ""));
    if (!r && all.length === 2) [l, r] = all;
    return { left: l, right: r };
  }

  function submitButton() {
    const label = labels["4.submit_button"];
    const buttons = [...document.querySelectorAll("button")].filter(visible)
      .filter((b) => !/audio|restart|reload|áudio|reiniciar|redémarrer/i.test((b.textContent || "") + " " + (b.getAttribute("aria-label") || "")));
    return (label && buttons.find((b) => (b.textContent || "").trim() === label))
      || buttons.find((b) => /submit|enviar|soumettre|valider|absenden|invia|verzenden/i.test(b.textContent || ""))
      || (buttons.length === 1 ? buttons[0] : null);
  }

  async function press(el) {
    const r = el.getBoundingClientRect();
    const x = r.left + r.width * (0.5 + 0.16 * (Math.random() + Math.random() - 1));
    const y = r.top + r.height * (0.5 + 0.16 * (Math.random() + Math.random() - 1));
    if (motion) await motion.click(x, y, { target: Math.min(r.width, r.height), fallback: el });
    else el.click();
  }

  async function clickCell(index) {
    // a grid game: the picture is 3 columns by 2 rows and the answer is a click on the cell
    const u = currentImage();
    const el = [...document.querySelectorAll("img, div")].find((e) => {
      const src = e.tagName === "IMG" ? e.currentSrc || e.src : "";
      const s = src === u ? src : (URL_RE.exec(getComputedStyle(e).backgroundImage) || [])[1];
      return s === u && visible(e);
    });
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const col = index % 3;
    const row = Math.floor(index / 3);
    const x = r.left + (col + 0.5 + rand(-0.18, 0.18)) * (r.width / 3);
    const y = r.top + (row + 0.5 + rand(-0.18, 0.18)) * (r.height / 2);
    if (motion) await motion.click(x, y, { target: Math.min(r.width / 3, r.height / 2), fallback: el });
    else el.click();
    return true;
  }

  // ── the loop: one wave at a time, until the frame stops showing a challenge ──────────────────────
  let done = new Set();     // images already answered (or declined) in this frame
  let wave = 0;
  let running = false;
  // Stop for good in this frame after a decline, after an answer the game rejected, or past the game's own wave
  // count: a rejected game restarts with new pictures, and answering those blindly only spends credit.
  let stopped = false;
  const ids = [];           // STACK task id per answered wave, in order
  let reported = false;

  function stop(kind, message) {
    stopped = true;
    if (message) chip.show(kind, message);
  }

  // The game's own /fc/ca/ reply is the verdict: relayed to STACK so accuracy is measured on real outcomes.
  function verdictFrom(d) {
    if (!d || typeof d !== "object" || d.response !== "answered" || typeof d.solved !== "boolean" || reported || !ids.length) return;
    if (d.solved) {
      reported = true;
      for (const id of ids) send({ type: "gameVerdict", id, passed: true });
      stop("ok", "Solved");
      chip.hide(5000);
      return;
    }
    const k = parseInt(d.incorrect_guess, 10);
    if (k >= 1 && k <= ids.length) {
      reported = true;
      ids.slice(0, k - 1).forEach((id) => send({ type: "gameVerdict", id, passed: true }));
      send({ type: "gameVerdict", id: ids[k - 1], passed: false });
      stop("warn", "Not accepted: over to you");
    }
  }

  function failShown() {
    const strip = (t) => String(t || "").replace(/<[^>]+>/g, "").trim();
    const text = document.body ? document.body.innerText || "" : "";
    const top = strip(labels["4.fail_top"]);
    const again = strip(labels["4.fail_button"]);
    if (top && text.includes(top)) return true;
    if (again && [...document.querySelectorAll("button")].some((b) => visible(b) && (b.textContent || "").trim() === again)) return true;
    return /not quite right|try again/i.test(text);
  }

  async function solveWave(u) {
    const st = await send({ type: "state" });
    if (!st || !st.gameEnabled) return;
    if (!st.ready) {
      chip.show("warn", st.keyOk ? "No credit left" : "Add your API key in STACK");
      return;
    }
    if (st.settings && st.settings.autoSolve === false) return;
    chip.show("busy", "Reading the game");
    let image;
    try {
      image = await imageBytes(u);
    } catch (e) {
      chip.show("error", "Could not read this game's picture");
      await send({ type: "gameDiag", reason: "image: " + String(e && e.message || e).slice(0, 80) });
      return;
    }
    const g = game || {};
    const r = await send({
      type: "gameSolve",
      payload: {
        game_type: g.game_type || (arrows().right ? 4 : 3), variant: g.variant || "", question: instruction(),
        image, key_size: g.key_size, answer_size: g.answer_size, waves: g.waves, wave_index: wave,
      },
    });
    if (!r) return;
    if (!r.ok) {
      if (r.unsolved) stop("warn", "This game is not supported yet: answer it yourself");
      else chip.show("error", (r.error && r.error.message) || "Could not solve");
      return;
    }
    if (r.id) ids.push(r.id);
    chip.show("busy", "Answering");
    const gt = (game && game.game_type) || 4;
    if (gt === 3) {
      if (!(await clickCell(r.index))) {
        chip.show("error", "Could not find the grid");
        return;
      }
    } else {
      const { right } = arrows();
      if (!right) {
        chip.show("error", "Could not find the arrows");
        return;
      }
      await sleep(rand(450, 900));                    // a look at the first picture before moving
      for (let i = 0; i < r.index; i++) {
        await press(right);
        await sleep(rand(320, 700));
      }
    }
    const submit = submitButton();
    if (submit) {
      await sleep(rand(250, 600));
      await press(submit);
    }
    wave += 1;
    chip.show("ok", `Answered ${wave}${game && game.waves ? " of " + game.waves : ""}`);
    chip.hide(4000);
    if (wave >= ((game && game.waves) || 6)) stopped = true;   // the game's waves are done: nothing more to answer
  }

  // the intro screen: one button that starts the puzzle (pressed only with "Open the checkbox" on)
  let started = false;
  async function startPuzzle() {
    if (started) return;
    const b = [...document.querySelectorAll("button")].filter(visible)
      .find((x) => /start|puzzle|begin|verify|commencer|iniciar|empezar|starten|avvia|inizia/i.test(x.textContent || ""));
    if (!b) return;
    const st = await send({ type: "state" });
    if (!st || !st.gameEnabled || !st.ready || (st.settings && st.settings.autoOpen === false)) return;
    started = true;
    await sleep(rand(600, 1300));
    await press(b);
  }

  async function tick() {
    if (running || stopped) return;
    if (wave > 0 && failShown()) {
      stop("warn", "Not accepted: over to you");
      return;
    }
    const u = currentImage();
    if (!u) {
      await startPuzzle();
      return;
    }
    if (done.has(u)) return;
    running = true;
    done.add(u);
    try {
      await solveWave(u);
    } finally {
      running = false;
    }
  }

  setInterval(() => {
    tick().catch(() => {});
  }, 700);
})();
