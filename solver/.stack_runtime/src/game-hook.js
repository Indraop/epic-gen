// STACK: game captchas, page world. The game frame fetches its own game (/fc/gfct/) and each answer's reply
// (/fc/ca/, which carries the next wave) over XHR or fetch. Their JSON is handed to game.js (isolated world) as a
// DOM event; nothing is changed, delayed or read beyond those two replies.
(() => {
  if (window.__stkGameHook) return;
  window.__stkGameHook = true;
  const WANT = /\/fc\/(gfct|ca)\//;
  const hand = (text) => {
    try {
      if (typeof text === "string" && text.length < 2000000 && text.trim().startsWith("{")) {
        document.dispatchEvent(new CustomEvent("stk-game-data", { detail: text }));
      }
    } catch (e) { /* never in the game's way */ }
  };

  const open = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url) {
    try {
      if (WANT.test(String(url))) {
        this.addEventListener("load", () => {
          try {
            hand(this.responseType === "" || this.responseType === "text" ? this.responseText : JSON.stringify(this.response));
          } catch (e) { /* ignore */ }
        });
      }
    } catch (e) { /* ignore */ }
    return open.apply(this, arguments);
  };

  const origFetch = window.fetch;
  if (origFetch) {
    window.fetch = function (input, init) {
      const p = origFetch.apply(this, arguments);
      try {
        const url = typeof input === "string" ? input : (input && input.url) || "";
        if (WANT.test(String(url))) p.then((res) => res.clone().text().then(hand)).catch(() => {});
      } catch (e) { /* ignore */ }
      return p;
    };
  }
})();
