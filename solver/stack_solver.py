"""Browser solver, called straight from main.py - no Flask, no HTTP hop.

main.py imports this and calls solve() the moment a captcha turns up:

    from solver.solver import solve
    token = solve(sitekey, rqdata, url="https://www.epicgames.com/id/register",
                  proxy="http://user:pass@host:port", ua=None)

What happens per call:

  1. A browser is picked - Brave if it is installed, Chrome if it is not, one of
     the two at random when both are. Nothing else is tried.
  2. It launches on a throwaway profile, off-screen (hidden mode only), with the
     same window size every time, carrying whichever solver extension is switched
     on in config.json (STACK and/or NoneCap), each keyed through a prepared copy.
  3. Our own page is served under the captcha's own URL through CDP Fetch, so the
     widget mounts on the origin the sitekey belongs to without a byte being
     fetched from the real site. rqdata is attached with
     hcaptcha.execute(widgetID, {rqdata}) - the same call Epic's SDK makes.
  4. The token is read off the wire from hCaptcha's own checkcaptcha/getcaptcha
     reply, with its h-captcha-response textarea as the fallback.
  5. TASK_TIMEOUT seconds (120) and the browser is killed either way.

Deliberately absent: fingerprinting, stealth patches beyond what an off-screen
window needs to keep painting, cookie warm-ups, proxy geo, nav hops, profile
pools, persistent browsers. One captcha, one browser, one token.
"""

import asyncio
import atexit
import base64
import contextlib
import inspect
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from urllib.parse import urlparse

import websockets

_DIR = os.path.dirname(os.path.abspath(__file__))


# ── config ────────────────────────────────────────────────────────────────────
def _load_cfg():
    for fn in ("stack_config.json", "config.json"):
        p = os.path.join(_DIR, fn)
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                pass
    return {}


_CFG = _load_cfg()


def _get(key, default):
    v = _CFG.get(key, default)
    return default if v is None else v


HIDDEN_BROWSER = bool(_get("hidden_browser", True))
MAX_WINDOWS    = max(1, int(_get("max_browser_windows", 5)))
WINDOW_SIZE    = str(_get("window_size", "800,700")).strip() or "800,700"
TASK_TIMEOUT   = max(10, int(_get("task_timeout", 120)))
NAV_TIMEOUT    = max(5,  int(_get("nav_timeout", 45)))
AUTOCLICK      = bool(_get("autoclick_checkbox", True))
# The solving browser must exit through the same sticky proxy the account POST
# uses. hCaptcha mints the token and its resp_key on one IP; Talon verifies them
# against the other, so a direct browser is captcha_invalid no matter how clean
# the solve is. Chrome takes no credentials on --proxy-server, so they ride in
# the proxy URL and are answered over CDP (Fetch.authRequired).
USE_PROXY      = bool(_get("use_proxy", False))
# A challenge STACK cannot answer is swapped for a new one. The extension already
# asks hCaptcha for another challenge up to 10 times on its own; when it runs out
# it shows "STACK cannot answer this challenge yet" and stops, and the widget then
# sits open doing nothing until the solve times out. These two decide when to give
# up on that challenge and reset the widget for a fresh one.
STALL_AFTER = max(5, int(_get("stall_reset_after", 20)))
MAX_RESETS  = max(0, int(_get("max_resets", 8)))
# A challenge is skipped when STACK itself says it cannot answer it - no list of
# question wordings to keep up to date. Two signals, both the extension's own:
#
#   1. its API's verdict. Every attempt is a POST to stackrecog.com/v1/recognition
#      and the reply says status: "solved" or not; an unanswered one is free and
#      is what puts "STACK cannot answer this challenge yet" on screen.
#   2. the kinds it handles at all (SUPPORTED in its src/frame.js). Anything else
#      it refuses without asking its API, so there is nothing to wait for.
STACK_TYPES = {"image_label_binary", "image_label_area_select", "image_drag_drop"}
SKIP_UNSUPPORTED = bool(_get("skip_unsupported_types", True))
# Where that verdict is read from, and the extension targets it can come from.
STACK_API_MATCH = "/v1/recognition"
STACK_API_PATTERN = "*stackrecog.com/v1/*"
# Nothing from the real site is ever fetched: our page is served under its URL
# and every other request to that domain is failed, so no favicon, no script, no
# redirect of theirs ever leaves the browser. hCaptcha's own hosts are untouched.
BLOCK_REAL_SITE = bool(_get("block_real_site", True))
BROWSERS       = [str(b).strip().lower() for b in _get("browsers", ["brave", "chrome"])]

USE_STACK        = bool(_get("USE_STACK", True))
STACK_KEY        = str(_get("STACK_KEY", "")).strip()
STACK_SETTINGS   = _get("STACK_SETTINGS", {"autoOpen": True, "autoSolve": True})
USE_NONECAP      = bool(_get("USE_NONECAP", False))
NONECAP_KEY      = str(_get("NONECAP_KEY", "")).strip()
NONECAP_SETTINGS = _get("NONECAP_SETTINGS", {"autoSolve": True, "style": "human",
                                             "showOverlay": False})

STACK_DIR    = os.path.join(_DIR, "stack-chromium")
NONECAP_DIR  = os.path.join(_DIR, "nonecap-chromium")
PROFILES_DIR = os.path.join(_DIR, "profiles")

# Every browser this module starts, so a caller that is shutting down (or an
# interpreter exiting) can close them instead of leaving windows behind.
_live = {}
_live_lock = threading.Lock()

# Off-screen, NOT minimised: a minimised window stops compositing, the widget
# never paints and the solve times out with nothing to show for it.
HIDDEN_POSITION = "-24000,-24000"

VERBOSE = bool(_get("verbose", True))
DEBUG   = bool(_get("debug", False))


def _say(msg):
    if VERBOSE:
        print(f"[solver] {msg}", flush=True)


def _dbg(msg):
    if DEBUG:
        print(f"[solver] {msg}", flush=True)


# At most this many browsers alive at once; the rest of the callers wait here.
_windows = threading.BoundedSemaphore(MAX_WINDOWS)


# ── browser detection ─────────────────────────────────────────────────────────
_PF    = os.environ.get("ProgramFiles", r"C:\Program Files")
_PF86  = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
_LOCAL = os.environ.get("LOCALAPPDATA", "")

_CANDIDATES = {
    "edge": [
        os.path.join(_PF,   r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(_PF86, r"Microsoft\Edge\Application\msedge.exe"),
        os.path.join(_LOCAL, r"Microsoft\Edge\Application\msedge.exe"),
        "/usr/bin/microsoft-edge", "/usr/bin/microsoft-edge-stable",
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    ],
    "brave": [
        os.path.join(_PF,   r"BraveSoftware\Brave-Browser\Application\brave.exe"),
        os.path.join(_PF86, r"BraveSoftware\Brave-Browser\Application\brave.exe"),
        os.path.join(_LOCAL, r"BraveSoftware\Brave-Browser\Application\brave.exe"),
        "/usr/bin/brave-browser", "/usr/bin/brave",
        "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    ],
    "chrome": [
        os.path.join(_PF,   r"Google\Chrome\Application\chrome.exe"),
        os.path.join(_PF86, r"Google\Chrome\Application\chrome.exe"),
        os.path.join(_LOCAL, r"Google\Chrome\Application\chrome.exe"),
        "/usr/bin/google-chrome", "/usr/bin/chromium-browser", "/usr/bin/chromium",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    ],
}

_found_lock = threading.Lock()
_found = {}


def find_browsers():
    """{"edge": path, "brave": path, "chrome": path} for whichever are installed. Cached."""
    with _found_lock:
        if _found:
            return dict(_found)
        for name in BROWSERS:
            key = "edge" if name == "msedge" else name
            for path in _CANDIDATES.get(key, []):
                if path and os.path.isfile(path):
                    _found[key] = path
                    break
        return dict(_found)


def pick_browser():
    """Pick an installed browser from solver/config.json `browsers`."""
    found = find_browsers()
    if not found:
        raise RuntimeError("no configured browser found (edge / brave / chrome)")
    if len(found) == 1:
        return next(iter(found.items()))
    name = random.choice(sorted(found))
    return name, found[name]


# ── solver extensions ─────────────────────────────────────────────────────────
# Both extensions keep their key in per-profile extension storage, and every
# solve launches a brand-new profile - so the raw folder would load and then sit
# there switched off with no key. Each gets a prepared copy carrying a
# provision.json that seeds the key at startup; prepared once per run.

_STACK_RUNTIME   = os.path.join(_DIR, ".stack_runtime")
_NONECAP_RUNTIME = os.path.join(_DIR, ".nonecap_runtime")
_STACK_KEY_RE    = re.compile(r"^stk_[A-Za-z0-9]{40}$")
_NONECAP_KEY_RE  = re.compile(r"^nc_(live|test)_[A-Za-z0-9_-]{8,}$")

_ext_lock = threading.Lock()
_ext_ready = {}

# Appended to the STACK copy's service worker: the extension has no provision
# channel of its own, so these lines read provision.json at worker startup and
# seed the key, the switch and the settings - what the popup's "Save and verify"
# does, minus the typing. Everything else is left as shipped.
_STACK_SEED_MARK = "solver-provision-seed"
_STACK_SEED_JS = """

// -- """ + _STACK_SEED_MARK + """ (added by solver._prepare_stack) --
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
"""


def _prepare_stack():
    """Prepared STACK copy, or None when there is no usable key (it solves
    nothing without one, so the caller does not load it)."""
    with _ext_lock:
        cached = _ext_ready.get("stack")
        if cached and os.path.isfile(os.path.join(cached, "manifest.json")):
            return cached
        if not os.path.isdir(STACK_DIR):
            _say(f"STACK: folder not found: {STACK_DIR}")
            return None
        if not STACK_KEY:
            _say("STACK: no STACK_KEY in solver/config.json - not loading it")
            return None
        if not _STACK_KEY_RE.match(STACK_KEY):
            _say("STACK: STACK_KEY is not stk_ + 40 letters/digits - not loading it")
            return None

        provision = {"key": STACK_KEY}
        if STACK_SETTINGS:
            provision["settings"] = STACK_SETTINGS

        tmp = f"{_STACK_RUNTIME}.tmp.{uuid.uuid4().hex[:8]}"
        try:
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.copytree(STACK_DIR, tmp)
            with open(os.path.join(tmp, "provision.json"), "w", encoding="utf-8") as f:
                json.dump(provision, f, indent=2)
            worker = os.path.join(tmp, "src", "background.js")
            with open(worker, "r", encoding="utf-8") as f:
                src = f.read()
            if _STACK_SEED_MARK not in src:
                with open(worker, "a", encoding="utf-8") as f:
                    f.write(_STACK_SEED_JS)
            shutil.rmtree(_STACK_RUNTIME, ignore_errors=True)
            os.rename(tmp, _STACK_RUNTIME)
        except Exception as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            _say(f"STACK: could not prepare the extension ({exc}) - not loading it")
            return None

        _ext_ready["stack"] = _STACK_RUNTIME
        return _STACK_RUNTIME


def _prepare_nonecap():
    """Prepared NoneCap copy. provision.json is the extension's own documented
    channel for a fresh profile per run. Unkeyed it runs its free tier, so the
    raw folder is still worth loading."""
    with _ext_lock:
        cached = _ext_ready.get("nonecap")
        if cached and os.path.isfile(os.path.join(cached, "manifest.json")):
            return cached
        if not os.path.isdir(NONECAP_DIR):
            _say(f"NoneCap: folder not found: {NONECAP_DIR}")
            return None
        if not NONECAP_KEY:
            _say("NoneCap: no NONECAP_KEY - free tier (100 solves/day by IP)")
            return NONECAP_DIR
        if not _NONECAP_KEY_RE.match(NONECAP_KEY):
            # A malformed key makes the extension reject the whole file,
            # settings included, silently inside the browser.
            _say("NoneCap: NONECAP_KEY is not nc_live_/nc_test_ + 8 or more chars "
                 "- ignoring it")
            return NONECAP_DIR

        provision = {"key": NONECAP_KEY}
        if NONECAP_SETTINGS:
            provision["settings"] = NONECAP_SETTINGS

        tmp = f"{_NONECAP_RUNTIME}.tmp.{uuid.uuid4().hex[:8]}"
        try:
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.copytree(NONECAP_DIR, tmp)
            with open(os.path.join(tmp, "provision.json"), "w", encoding="utf-8") as f:
                json.dump(provision, f, indent=2)
            shutil.rmtree(_NONECAP_RUNTIME, ignore_errors=True)
            os.rename(tmp, _NONECAP_RUNTIME)
        except Exception as exc:
            shutil.rmtree(tmp, ignore_errors=True)
            _say(f"NoneCap: could not write provision.json ({exc}) - loading unkeyed")
            return NONECAP_DIR

        _ext_ready["nonecap"] = _NONECAP_RUNTIME
        return _NONECAP_RUNTIME


def extensions():
    """Folders to load. Running both solvers at once is refused: two extensions
    in one browser race for the same captcha and neither finishes it."""
    dirs = []
    if USE_STACK and USE_NONECAP:
        _say("USE_STACK and USE_NONECAP are both on - loading STACK only "
             "(two solvers race for the same captcha)")
        d = _prepare_stack()
        return [d] if d else []
    if USE_STACK:
        d = _prepare_stack()
        if d:
            dirs.append(d)
    if USE_NONECAP:
        d = _prepare_nonecap()
        if d:
            dirs.append(d)
    return dirs


# ── launch ────────────────────────────────────────────────────────────────────
def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _parse_proxy(proxy):
    """scheme://user:pass@host:port -> (flag value, {"username","password"}|None)."""
    if not proxy:
        return None, None
    raw = str(proxy).strip()
    if not raw:
        return None, None
    if "://" not in raw:
        raw = "http://" + raw
    u = urlparse(raw)
    if not u.hostname or not u.port:
        return None, None
    scheme = (u.scheme or "http").lower()
    if scheme not in ("http", "https", "socks4", "socks5"):
        scheme = "http"
    auth = None
    if u.username:
        # Chrome takes no credentials on --proxy-server; they go in over CDP
        # when the proxy challenges the first request.
        auth = {"username": u.username, "password": u.password or ""}
    return f"{scheme}://{u.hostname}:{u.port}", auth


def _launch(port, proxy_flag, ua, ext_dirs):
    """Start the browser on a throwaway profile. Returns (proc, profile_dir)."""
    name, path = pick_browser()
    os.makedirs(PROFILES_DIR, exist_ok=True)
    profile_dir = os.path.join(PROFILES_DIR, f"p_{uuid.uuid4().hex[:10]}")

    flags = [
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        "--disable-default-apps",
        "--disable-popup-blocking",
        "--disable-translate",
        "--disable-notifications",
        "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble",
        "--mute-audio",
        "--no-pings",
        "--metrics-recording-only",
        "--password-store=basic",
        "--use-mock-keychain",
        # Same size every launch: the widget has to lay out at a believable
        # viewport, and the checkbox is clicked at real coordinates inside it.
        f"--window-size={WINDOW_SIZE}",
    ]
    if HIDDEN_BROWSER:
        flags.append(f"--window-position={HIDDEN_POSITION}")
    if ua:
        flags.append(f"--user-agent={ua}")
    if proxy_flag:
        flags.append(f"--proxy-server={proxy_flag}")
        flags.append("--proxy-bypass-list=<-loopback>;127.0.0.1;localhost")
        # WebRTC dials STUN over UDP, which ignores the proxy entirely.
        flags.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")

    disabled_features = []
    if ext_dirs:
        paths = ",".join(ext_dirs)
        flags.append(f"--disable-extensions-except={paths}")
        flags.append(f"--load-extension={paths}")
        # Only the switches that re-enable --load-extension.
        disabled_features += ["DisableLoadExtensionCommandLineSwitch",
                              "DisableDisableExtensionsExceptCommandLineSwitch"]
    else:
        flags.append("--disable-extensions")
    if HIDDEN_BROWSER:
        # Without this the off-screen window is pointless: Chrome works out it
        # is on no monitor, calls it occluded and stops painting - the same end
        # state as minimising, which is what going off-screen was meant to avoid.
        disabled_features.append("CalculateNativeWinOcclusion")
    if disabled_features:
        flags.append("--disable-features=" + ",".join(disabled_features))

    proc = subprocess.Popen(
        [path] + flags + ["about:blank"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0,
    )
    with _live_lock:
        _live[proc.pid] = (proc, profile_dir)
    _say(f"{name} launched (pid {proc.pid}, port {port}"
         f"{', hidden' if HIDDEN_BROWSER else ''})")
    return proc, profile_dir


def _kill(proc, profile_dir):
    with _live_lock:
        _live.pop(getattr(proc, "pid", None), None)
    with contextlib.suppress(Exception):
        proc.terminate()
        try:
            proc.wait(timeout=6)
        except Exception:
            proc.kill()
            proc.wait(timeout=6)
    # The profile is a throwaway; Chrome sometimes still holds a lock for a
    # moment after exit, so a failed delete is not worth reporting.
    for _ in range(3):
        shutil.rmtree(profile_dir, ignore_errors=True)
        if not os.path.isdir(profile_dir):
            break
        time.sleep(0.4)


def kill_all():
    """Close every browser still open and drop its profile. Called on interpreter
    exit and by main.py when it is shutting down, so no window survives the run."""
    with _live_lock:
        items = list(_live.values())
    for proc, profile_dir in items:
        with contextlib.suppress(Exception):
            _kill(proc, profile_dir)


atexit.register(kill_all)


# ── the page ──────────────────────────────────────────────────────────────────
# A mount point, api.js and one render call - what any site embedding hCaptcha
# has. rqdata goes in with execute(widgetID, {rqdata}), which is the call Epic's
# own SDK makes; setData only writes challenge-data and never reaches the token.
# The token is never stashed anywhere for us to read, it comes off the wire.
PAGE_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="origin">
<title>Sign In</title>
<style>
  html,body{margin:0;padding:0;height:100%%;background:#121212;}
  #wrap{height:100%%;display:flex;align-items:center;justify-content:center;
        font-family:Arial,Helvetica,sans-serif;}
  .box{background:#202020;border-radius:6px;padding:28px;}
</style>
</head>
<body>
<div id="wrap"><div class="box"><div id="hcaptcha-mount"></div></div></div>
<script>
'use strict';
(function () {
  var SITEKEY = %(sitekey)s;
  var RQDATA  = %(rqdata)s;
  var HL      = %(hl)s;

  function render() {
    if (!window.hcaptcha) return;
    var opts = {
      sitekey: SITEKEY,
      size: 'normal',
      theme: 'dark',
      callback: function () {},
      'error-callback': function () {},
      'expired-callback': function () { try { hcaptcha.reset(wid); } catch (e) {} }
    };
    if (HL) { opts.hl = HL; }
    var wid = hcaptcha.render(document.getElementById('hcaptcha-mount'), opts);
    // The widget id is what getRespKey() addresses; the caller reads the key
    // through this after the token lands.
    window.__hcWidget = wid;
    // Epic's SDK starts the challenge with execute(widgetID, {rqdata}). setData
    // sends challenge-data to the iframe, but initChallenge takes rqdata from
    // the execute args only - the token comes out with no rqdata otherwise,
    // and Talon rejects it as captcha_invalid.
    window.__hcExecute = function () {
      try {
        if (RQDATA) { hcaptcha.execute(wid, { rqdata: RQDATA }); }
        else { hcaptcha.execute(wid); }
        return 1;
      } catch (e) { return 0; }
    };
  }

  window.hcaptchaOnLoad = function () { setTimeout(render, 150); };

  var s = document.createElement('script');
  s.src = 'https://js.hcaptcha.com/1/api.js?render=explicit&onload=hcaptchaOnLoad&recaptchacompat=off';
  s.async = true;
  s.defer = true;
  document.head.appendChild(s);
})();
</script>
</body>
</html>
"""


def build_page(sitekey, rqdata="", hl="en"):
    return PAGE_HTML % {
        "sitekey": json.dumps(str(sitekey or "")),
        "rqdata":  json.dumps(str(rqdata or "")),
        "hl":      json.dumps(str(hl or "en")),
    }


# Answers for a window parked off-screen. Without them the page reads back
# exactly what was done to it - screenX/screenY of -24000, visibilityState
# "hidden", hasFocus() false - and a captcha solved by a document that says
# nobody is looking at it is not a plausible session. The window really is the
# size it claims and really is painting; only these readings are corrected.
_HIDDEN_JS = """
(function () {
  var patchGetter = function (obj, key, get) {
    try { Object.defineProperty(obj, key, {get: get, configurable: true}); } catch (e) {}
  };
  var SX = 0, SY = 0;
  try {
    SX = Math.max(0, Math.round((screen.availWidth  - window.outerWidth)  / 2));
    SY = Math.max(0, Math.round((screen.availHeight - window.outerHeight) / 3));
  } catch (e) { SX = 120; SY = 80; }
  ['screenX', 'screenLeft'].forEach(function (k) { patchGetter(window, k, function () { return SX; }); });
  ['screenY', 'screenTop'].forEach(function (k) { patchGetter(window, k, function () { return SY; }); });
  patchGetter(Document.prototype, 'visibilityState', function () { return 'visible'; });
  patchGetter(Document.prototype, 'hidden', function () { return false; });
  try {
    var hadFocus = Document.prototype.hasFocus;
    Document.prototype.hasFocus = function hasFocus() { return true; };
    if (hadFocus) { Document.prototype.hasFocus.toString = hadFocus.toString.bind(hadFocus); }
  } catch (e) {}
  ['visibilitychange', 'webkitvisibilitychange'].forEach(function (evt) {
    window.addEventListener(evt, function (e) { e.stopImmediatePropagation(); }, true);
  });
})();
"""

# Fallback token read: hCaptcha's own hidden textarea, the element it writes its
# response into on any site that embeds it. Nothing of ours is on the page.
# The name carries the widget id on an explicit render (h-captcha-response-0),
# so it is matched by prefix - an exact name= match found nothing and the solve
# ran its whole timeout against a widget that had already answered.
TOKEN_EXPR = (
    "(function(){"
    "var sel='textarea[name^=\"h-captcha-response\"],textarea[id^=\"h-captcha-response\"]';"
    "var docs=[document];"
    "var fr=document.querySelectorAll('iframe');"
    "for(var i=0;i<fr.length;i++){try{if(fr[i].contentDocument)docs.push(fr[i].contentDocument);}catch(e){}}"
    "for(var d=0;d<docs.length;d++){var el=docs[d].querySelector(sel);"
    "if(el&&el.value)return el.value;}"
    "return '';"
    "})()"
)

# hCaptcha's own response key for the widget, the second half of the answer
# Epic's Talon verifies. talon_sdk.js builds
#   plan_results.h_captcha.resp_key = hcaptcha.getRespKey(widgetID)
# so an empty one is a complete-looking blob the service rejects as
# captcha_invalid before the token is even looked at.
RESP_KEY_EXPR = (
    "(function(){try{"
    "var w=window.__hcWidget;"
    "if(w===undefined||w===null)return '';"
    "var k=hcaptcha.getRespKey(w);"
    "return k?String(k):'';"
    "}catch(e){return '';}})()"
)

# The widget's own response string - the exact value Epic's SDK passes as
# plan_results.h_captcha.value. The wire reply carries several token-shaped
# fields; they are not interchangeable.
RESPONSE_EXPR = (
    "(function(){try{"
    "var w=window.__hcWidget;"
    "if(w===undefined||w===null)return '';"
    "var t=hcaptcha.getResponse(w);"
    "return t?String(t):'';"
    "}catch(e){return '';}})()"
)

_CHECKBOX_RECT_JS = """
(function(){
  var f = document.querySelector('#hcaptcha-mount iframe, iframe[src*="hcaptcha.com"], .h-captcha iframe');
  if (!f) return '';
  var r = f.getBoundingClientRect();
  if (!r.width || !r.height) return '';
  return JSON.stringify({x:r.left, y:r.top, w:r.width, h:r.height});
})()
"""

_WIDGET_STATE_JS = """
(function(){
  var out = {anchor:false, open:false, solved:false};
  var frames = document.querySelectorAll('iframe[src*="hcaptcha.com"]');
  for (var i = 0; i < frames.length; i++) {
    var f = frames[i], src = f.src || '';
    if (src.indexOf('frame=checkbox') !== -1) {
      out.anchor = true;
    } else if (src.indexOf('frame=challenge') !== -1) {
      var box = f.getBoundingClientRect();
      var host = f.parentElement, vis = true;
      while (host && host !== document.body) {
        var st = window.getComputedStyle(host);
        if (st.visibility === 'hidden' || st.display === 'none' || st.opacity === '0') { vis = false; break; }
        host = host.parentElement;
      }
      if (vis && box.width > 80 && box.height > 80) out.open = true;
    }
  }
  try {
    var r = document.querySelector('[name^="h-captcha-response"]');
    if (r && r.value) out.solved = true;
  } catch (e) {}
  return JSON.stringify(out);
})()
"""


def _is_token_like(value):
    if not isinstance(value, str):
        return False
    token = value.strip()
    if len(token) < 50:
        return False
    if re.match(r"^[PE]\d_", token):
        return len(token) >= 100
    if re.search(r"[._-]", token) and len(token) >= 50:
        return True
    return bool(re.search(r"[A-Za-z0-9_-]{50,}", token))


# ── CDP ───────────────────────────────────────────────────────────────────────
CDP_SEND_TIMEOUT = 45.0
RECLICK_AFTER = 7.0
RECLICK_LIMIT = 4


def _takes_session(callback):
    try:
        return len(inspect.signature(callback).parameters) >= 2
    except (TypeError, ValueError):
        return False


class CDPSession:
    """Minimal CDP client. session_id addresses an attached child target - a
    cross-origin iframe runs in its own process and gets its own session, so
    interception set up on the page alone never sees what the hCaptcha frame
    requests."""

    def __init__(self, websocket):
        self.ws = websocket
        self._id = 0
        self._pending = {}
        self._events = {}
        self._receiver = None
        self._closed = False

    async def start(self):
        self._receiver = asyncio.create_task(self._loop())

    async def _loop(self):
        try:
            async for message in self.ws:
                payload = json.loads(message)
                if "id" in payload:
                    fut = self._pending.pop(payload["id"], None)
                    if fut and not fut.done():
                        fut.set_result(payload)
                elif "method" in payload:
                    params = payload.get("params", {})
                    session_id = payload.get("sessionId")
                    for cb in self._events.get(payload["method"], []):
                        if _takes_session(cb):
                            asyncio.create_task(cb(params, session_id))
                        else:
                            asyncio.create_task(cb(params))
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        finally:
            # No reply is ever coming again: wake everything waiting on one,
            # or each waiter hangs for the rest of the process's life.
            self._closed = True
            pending, self._pending = self._pending, {}
            for fut in pending.values():
                if not fut.done():
                    fut.set_exception(RuntimeError("CDP connection closed"))

    async def send(self, method, params=None, session_id=None):
        if self._closed:
            raise RuntimeError(f"CDP closed, not sending {method}")
        self._id += 1
        mid = self._id
        message = {"id": mid, "method": method}
        if params is not None:
            message["params"] = params
        if session_id:
            message["sessionId"] = session_id
        fut = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        try:
            await asyncio.wait_for(self.ws.send(json.dumps(message)),
                                   timeout=CDP_SEND_TIMEOUT)
            result = await asyncio.wait_for(fut, timeout=CDP_SEND_TIMEOUT)
        except asyncio.TimeoutError:
            self._pending.pop(mid, None)
            raise RuntimeError(f"CDP timeout {method}")
        except BaseException:
            self._pending.pop(mid, None)
            raise
        if "error" in result:
            raise RuntimeError(f"CDP error {method}: {result['error']}")
        return result.get("result", {})

    def on(self, event, callback):
        self._events.setdefault(event, []).append(callback)

    async def close(self):
        if self._receiver:
            self._receiver.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._receiver
        with contextlib.suppress(Exception):
            await self.ws.close()


async def _fetch_json(url, timeout=5.0):
    def _sync():
        # never route the debugger call through a system proxy
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=timeout) as resp:
            return json.load(resp)

    return await asyncio.to_thread(_sync)


async def _wait_for_debugger(port, timeout=20.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            info = await _fetch_json(f"http://127.0.0.1:{port}/json/version")
            if info.get("webSocketDebuggerUrl"):
                return info
        except Exception as exc:
            last = exc
        await asyncio.sleep(0.1)
    raise RuntimeError(f"browser debugger did not come up ({last})")


# Browser-UI targets: Brave and Chrome both expose internal pages as targets,
# so "the first page target" can be the browser's own interface rather than a
# web tab - navigating that does nothing and the real tab sits on about:blank.
_UI_SCHEMES = ("chrome-extension://", "chrome://", "brave://", "devtools://",
               "chrome-untrusted://")


def _is_web_target(target):
    if target.get("type") != "page":
        return False
    url = (target.get("url") or "").lower()
    if url.startswith(_UI_SCHEMES):
        return False
    return url.startswith(("http://", "https://", "about:blank")) or url == ""


async def _new_target(port, url="about:blank"):
    """Open a tab. Chrome 111+ rejects GET on /json/new, so it goes as PUT."""
    def _sync():
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/json/new?{urllib.request.quote(url, safe='')}",
            method="PUT")
        with opener.open(req, timeout=8) as resp:
            return json.load(resp)

    return await asyncio.to_thread(_sync)


async def _page_ws_url(port, timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            for info in await _fetch_json(f"http://127.0.0.1:{port}/json/list"):
                if _is_web_target(info) and info.get("webSocketDebuggerUrl"):
                    return info["webSocketDebuggerUrl"]
        except Exception:
            pass
        await asyncio.sleep(0.1)
    with contextlib.suppress(Exception):
        info = await _new_target(port)
        if info.get("webSocketDebuggerUrl") and _is_web_target(info):
            return info["webSocketDebuggerUrl"]
    raise RuntimeError("browser exposes no debuggable web tab")


async def _click_checkbox(cdp, tries=12):
    """Click the widget's checkbox for real, at browser level. A visible widget
    issues its token on a click, and the extension's autoOpen needs the anchor
    pressed before there is a challenge for it to answer."""
    rect = None
    for _ in range(tries):
        raw = (await cdp.send("Runtime.evaluate", {
            "expression": _CHECKBOX_RECT_JS, "returnByValue": True,
        })).get("result", {}).get("value")
        if raw:
            rect = json.loads(raw)
            break
        await asyncio.sleep(0.4)
    if not rect:
        return False

    # The checkbox sits at the left of the anchor, vertically centred.
    tx = rect["x"] + min(rect["w"] * 0.13, 34)
    ty = rect["y"] + rect["h"] / 2
    with contextlib.suppress(Exception):
        await cdp.send("Input.dispatchMouseEvent",
                       {"type": "mouseMoved", "x": round(tx, 1), "y": round(ty, 1),
                        "buttons": 0})
    await asyncio.sleep(0.12)
    for event in ("mousePressed", "mouseReleased"):
        await cdp.send("Input.dispatchMouseEvent", {
            "type": event,
            "x": round(tx, 1),
            "y": round(ty, 1),
            "button": "left",
            "buttons": 1 if event == "mousePressed" else 0,
            "clickCount": 1,
        })
        if event == "mousePressed":
            await asyncio.sleep(0.06)
    return True


async def _widget_state(cdp):
    try:
        raw = (await cdp.send("Runtime.evaluate", {
            "expression": _WIDGET_STATE_JS, "returnByValue": True,
        })).get("result", {}).get("value")
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


async def _browser_ws_url(port, timeout=20.0):
    """The browser-level endpoint. The extension's service worker is not a child
    of the page, so it is reachable only from here."""
    info = await _wait_for_debugger(port, timeout)
    return info["webSocketDebuggerUrl"]


async def _watch_stack(port, captured):
    """Listen to STACK's own verdicts and flag the ones it cannot answer.

    Every attempt the extension makes is a POST to stackrecog.com/v1/recognition
    from its service worker, and the reply says status: "solved" or not. Anything
    else is the challenge behind "STACK cannot answer this challenge yet" - the
    extension does not bill for it and goes looking for another one, so reading
    that reply is how the solver knows, with no list of question wordings to keep
    up to date.

    The worker is its own target, invisible to the page's session, so this runs
    on a second connection to the browser endpoint. Failing here costs nothing:
    the stall timer still catches a challenge that goes quiet.
    """
    ws_url = await _browser_ws_url(port)
    async with websockets.connect(ws_url, max_size=8 * 1024 * 1024) as ws:
        cdp = CDPSession(ws)
        await cdp.start()

        async def on_paused(params, session_id=None):
            request_id = params.get("requestId")
            url = params.get("request", {}).get("url", "")
            done = "Fetch.continueResponse" if params.get("responseStatusCode") is not None \
                else "Fetch.continueRequest"
            if (params.get("responseStatusCode") is not None
                    and STACK_API_MATCH in url and not captured.get("token")):
                with contextlib.suppress(Exception):
                    reply = await cdp.send("Fetch.getResponseBody",
                                           {"requestId": request_id},
                                           session_id=session_id)
                    raw = reply.get("body") or ""
                    if reply.get("base64Encoded"):
                        raw = base64.b64decode(raw).decode("utf-8", "replace")
                    data = json.loads(raw)
                    if isinstance(data, dict):
                        status = str(data.get("status") or "")
                        _dbg(f"STACK verdict: {status or '?'}"
                             f"{' / ' + str(data.get('reason')) if data.get('reason') else ''}")
                        if status != "solved":
                            captured["skip"] = ("STACK: " + str(data.get("reason")
                                                or "cannot answer this one"))[:80]
            with contextlib.suppress(Exception):
                await cdp.send(done, {"requestId": request_id}, session_id=session_id)

        async def on_attached(params, _session_id=None):
            session_id = params.get("sessionId")
            info = params.get("targetInfo", {}) or {}
            # The extension's worker, and nothing else: every other target here
            # is the page we are already driving from the other connection.
            if not session_id or not str(info.get("url", "")).startswith("chrome-extension://"):
                return
            with contextlib.suppress(Exception):
                await cdp.send("Fetch.enable", {"patterns": [
                    {"urlPattern": STACK_API_PATTERN, "requestStage": "Response"},
                ]}, session_id=session_id)

        cdp.on("Fetch.requestPaused", on_paused)
        cdp.on("Target.attachedToTarget", on_attached)
        # Workers come and go: Chrome stops an idle service worker and starts it
        # again for the next solve, so this has to keep attaching, not attach once.
        with contextlib.suppress(Exception):
            await cdp.send("Target.setAutoAttach", {
                "autoAttach": True,
                "waitForDebuggerOnStart": False,
                "flatten": True,
            })
        while True:
            await asyncio.sleep(3600)


def _note_challenge(captured, data):
    """Record the kind hCaptcha just sent, and flag it if STACK is active and does not
    do that kind at all. Never skip STACK-unsupported types when running NoneCap."""
    kind = str(data.get("request_type") or "").strip().lower()
    if not kind:
        return
    captured["kind"] = kind
    if USE_STACK and SKIP_UNSUPPORTED and kind not in STACK_TYPES:
        captured["skip"] = f"STACK does not do {kind}"


async def _drive(port, target_url, html, timeout, proxy_auth, hl, has_rqdata=False):
    """Serve the page under target_url, let the extension solve it.

    Returns {"token", "resp_key"} or None. resp_key comes from the page's own
    hCaptcha API (hcaptcha.getRespKey), for callers that want it. has_rqdata
    means the page starts the challenge itself with execute({rqdata}); a plain
    click would open a second challenge with no rqdata attached."""
    body = html.encode("utf-8")
    parsed = urlparse(target_url)
    url_exact = f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"
    pattern = f"*://{parsed.netloc}{parsed.path}*"
    # epicgames.com from www.epicgames.com: the whole site, every subdomain.
    host = (parsed.hostname or "").lower()
    site_domain = ".".join(host.split(".")[-2:]) if host.count(".") >= 1 else host

    def _is_real_site(url):
        h = (urlparse(url).hostname or "").lower()
        return bool(site_domain) and (h == site_domain or h.endswith("." + site_domain))

    await _wait_for_debugger(port)
    ws_url = await _page_ws_url(port)

    async with websockets.connect(ws_url, max_size=8 * 1024 * 1024) as ws:
        cdp = CDPSession(ws)
        await cdp.start()

        loaded = asyncio.Event()
        captured = {}

        async def on_load(_params):
            loaded.set()

        async def on_auth(params, session_id=None):
            request_id = params["requestId"]
            if proxy_auth:
                await cdp.send("Fetch.continueWithAuth", {
                    "requestId": request_id,
                    "authChallengeResponse": {
                        "response": "ProvideCredentials",
                        "username": proxy_auth.get("username", ""),
                        "password": proxy_auth.get("password", ""),
                    },
                }, session_id=session_id)
            else:
                await cdp.send("Fetch.continueWithAuth", {
                    "requestId": request_id,
                    "authChallengeResponse": {"response": "CancelAuth"},
                }, session_id=session_id)

        async def on_paused(params, session_id=None):
            # Request stage on the page session only; response-stage pauses are
            # hCaptcha's replies and belong to the token reader below.
            if session_id or params.get("responseStatusCode") is not None:
                return
            request_id = params["requestId"]
            if params.get("authChallenge"):
                await on_auth(params)
                return
            url = params.get("request", {}).get("url", "")
            u = urlparse(url)
            if f"{u.scheme}://{u.netloc}{u.path.rstrip('/')}" == url_exact:
                await cdp.send("Fetch.fulfillRequest", {
                    "requestId": request_id,
                    "responseCode": 200,
                    "responseHeaders": [
                        {"name": "Content-Type", "value": "text/html; charset=utf-8"},
                        {"name": "Content-Security-Policy", "value": ""},
                        {"name": "X-Frame-Options", "value": ""},
                        {"name": "Cross-Origin-Opener-Policy", "value": ""},
                        {"name": "Cross-Origin-Embedder-Policy", "value": ""},
                    ],
                    "body": base64.b64encode(body).decode("utf-8"),
                })
                return
            # Everything else on the site's own domain is failed rather than
            # fetched: the page we serve is the only thing that exists here, so
            # a favicon, a script or a redirect of theirs would be the one part
            # of the session that really did talk to them.
            if BLOCK_REAL_SITE and _is_real_site(url):
                with contextlib.suppress(Exception):
                    await cdp.send("Fetch.failRequest", {
                        "requestId": request_id, "errorReason": "BlockedByClient"})
                return
            with contextlib.suppress(Exception):
                await cdp.send("Fetch.continueRequest", {"requestId": request_id})

        async def read_token(params, session_id=None):
            """Take the token out of hCaptcha's own reply.

            Response stage rather than asking for the body afterwards:
            Network.getResponseBody answers "No resource with given identifier"
            here, because Chrome has already discarded the body of a short-lived
            XHR by the time the event is handled.

            Runs for the page session AND child sessions - whether the hCaptcha
            frame gets its own process is Chrome's decision, not ours.
            """
            request_id = params.get("requestId")
            url = params.get("request", {}).get("url", "")
            if params.get("responseStatusCode") is None:
                if params.get("authChallenge"):
                    await on_auth(params, session_id=session_id)
                    return
                if "hcaptcha.com" in url and "getcaptcha" in url:
                    # rqdata travels to hCaptcha on this request, not with the
                    # render. Seeing it in the body is the only proof the token
                    # is being minted against Epic's challenge data.
                    post = params.get("request", {}).get("postData") or ""
                    _dbg(f"getcaptcha req {len(post)}b rqdata={'in body' if 'rqdata' in post else 'MISSING'} head={post[:160]!r}")
                # Request-stage pauses on the page belong to on_paused, which
                # fulfills them; answering one here races it over the same
                # requestId. On a child session nothing else runs, so anything
                # paused there has to be released here or it hangs for good.
                if not session_id:
                    return
                if BLOCK_REAL_SITE and _is_real_site(url):
                    with contextlib.suppress(Exception):
                        await cdp.send("Fetch.failRequest",
                                       {"requestId": request_id,
                                        "errorReason": "BlockedByClient"},
                                       session_id=session_id)
                    return
                with contextlib.suppress(Exception):
                    await cdp.send("Fetch.continueRequest", {"requestId": request_id},
                                   session_id=session_id)
                return

            wanted = ("hcaptcha.com" in url
                      and ("checkcaptcha" in url or "getcaptcha" in url))
            if wanted:
                # Each new challenge is a getcaptcha, each answer a checkcaptcha,
                # so this is the widget's pulse: STACK swapping challenges keeps
                # it beating, STACK giving up stops it.
                captured["beat"] = time.time()
            if wanted and not captured.get("token"):
                with contextlib.suppress(Exception):
                    reply = await cdp.send("Fetch.getResponseBody",
                                           {"requestId": request_id},
                                           session_id=session_id)
                    raw = reply.get("body") or ""
                    if reply.get("base64Encoded"):
                        raw = base64.b64decode(raw).decode("utf-8", "replace")
                    data = json.loads(raw)
                    if isinstance(data, dict):
                        token = (data.get("generated_pass_UUID")
                                 or data.get("pass_token")
                                 or data.get("token") or "")
                        if token and _is_token_like(token):
                            captured["token"] = token
                        elif "getcaptcha" in url:
                            _note_challenge(captured, data)
            with contextlib.suppress(Exception):
                await cdp.send("Fetch.continueResponse", {"requestId": request_id},
                               session_id=session_id)

        async def capture(token):
            """Pair the token with the widget's resp_key. The key can lag the
            token by a beat while the solver callback settles, so it is polled
            briefly rather than read once and shipped empty. The widget's own
            getResponse wins over the wire field when it is available: that is
            the exact string the site posts as plan_results.h_captcha.value."""
            key = ""
            for _ in range(8):
                with contextlib.suppress(Exception):
                    key = (await cdp.send("Runtime.evaluate", {
                        "expression": RESP_KEY_EXPR, "returnByValue": True,
                    })).get("result", {}).get("value") or ""
                with contextlib.suppress(Exception):
                    own = (await cdp.send("Runtime.evaluate", {
                        "expression": RESPONSE_EXPR, "returnByValue": True,
                    })).get("result", {}).get("value") or ""
                    if _is_token_like(own):
                        token = own
                if key:
                    break
                await asyncio.sleep(0.25)
            _dbg(f"resp_key {'captured' if key else 'EMPTY'}")
            return {"token": token, "resp_key": key}

        async def on_attached(params, _session_id=None):
            session_id = params.get("sessionId")
            if not session_id:
                return
            with contextlib.suppress(Exception):
                await cdp.send("Network.enable", {}, session_id=session_id)
            if HIDDEN_BROWSER:
                # The widget runs in its own document and answers the
                # visibility and focus questions for itself - patching only the
                # page would leave the frame telling the truth.
                with contextlib.suppress(Exception):
                    await cdp.send("Page.enable", {}, session_id=session_id)
                    await cdp.send("Emulation.setFocusEmulationEnabled",
                                   {"enabled": True}, session_id=session_id)
                    await cdp.send("Page.addScriptToEvaluateOnNewDocument",
                                   {"source": _HIDDEN_JS}, session_id=session_id)
            child_patterns = []
            if proxy_auth:
                # A proxy's 407 is attached to the CONNECT tunnel, not to the page
                # request, so it only surfaces on a broad request-stage pattern. No
                # broad pattern, no auth challenge, and the frame hangs on a tunnel
                # nobody answered.
                child_patterns.append({"urlPattern": "*", "requestStage": "Request"})
            if BLOCK_REAL_SITE and site_domain:
                child_patterns.append({"urlPattern": f"*://*{site_domain}/*",
                                       "requestStage": "Request"})
            child_patterns += [
                {"urlPattern": "*/checkcaptcha*", "requestStage": "Response"},
                {"urlPattern": "*/getcaptcha*", "requestStage": "Response"},
            ]
            with contextlib.suppress(Exception):
                await cdp.send("Fetch.enable", {"patterns": child_patterns,
                                                "handleAuthRequests": bool(proxy_auth)},
                               session_id=session_id)

        cdp.on("Page.loadEventFired", on_load)
        cdp.on("Fetch.requestPaused", on_paused)
        cdp.on("Fetch.requestPaused", read_token)
        cdp.on("Fetch.authRequired", on_auth)
        cdp.on("Target.attachedToTarget", on_attached)

        await cdp.send("Page.enable")
        await cdp.send("Network.enable")
        if HIDDEN_BROWSER:
            # Before any navigation, so the first document already sees it.
            with contextlib.suppress(Exception):
                await cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
                await cdp.send("Page.addScriptToEvaluateOnNewDocument",
                               {"source": _HIDDEN_JS})
            # A tab that is not the window's front tab is a background tab and
            # Chrome is free to freeze it, which stops the widget and the
            # extension working inside it.
            with contextlib.suppress(Exception):
                await cdp.send("Page.setWebLifecycleState", {"state": "active"})
        patterns = [{"urlPattern": pattern, "requestStage": "Request"}]
        if proxy_auth:
            # Same reason as the child session: the proxy challenge rides the CONNECT
            # tunnel. Narrow page patterns never report it, the navigation stalls
            # unauthenticated, and page load times out having solved nothing.
            patterns.append({"urlPattern": "*", "requestStage": "Request"})
        if BLOCK_REAL_SITE and site_domain:
            # Without this the site's other requests are never paused, so there
            # is nothing to fail and they go out as they always did.
            patterns.append({"urlPattern": f"*://*{site_domain}/*",
                             "requestStage": "Request"})
        patterns += [
            {"urlPattern": "*/checkcaptcha*", "requestStage": "Response"},
            {"urlPattern": "*/getcaptcha*", "requestStage": "Response"},
        ]
        await cdp.send("Fetch.enable", {
            "patterns": patterns,
            "handleAuthRequests": True,
        })
        # The hCaptcha widget is a cross-origin iframe with its own CDP session.
        with contextlib.suppress(Exception):
            await cdp.send("Target.setAutoAttach", {
                "autoAttach": True,
                "waitForDebuggerOnStart": False,
                "flatten": True,
            })
        if hl:
            with contextlib.suppress(Exception):
                await cdp.send("Emulation.setLocaleOverride", {"locale": hl})

        # STACK's verdicts, on their own connection (only needed when STACK is active).
        watcher = asyncio.create_task(_watch_stack(port, captured)) if USE_STACK else None

        async def _cleanup():
            if watcher is not None:
                watcher.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await watcher
            await cdp.close()

        async def start_challenge(tries=12):
            """Open the challenge the way the site does: execute() with rqdata
            when there is one, a real checkbox click otherwise."""
            if has_rqdata:
                with contextlib.suppress(Exception):
                    await cdp.send("Runtime.evaluate", {
                        "expression": "(function(){try{return window.__hcExecute"
                                      "?window.__hcExecute():0}catch(e){return 0}})()",
                        "returnByValue": True,
                    })
                return
            with contextlib.suppress(Exception):
                await _click_checkbox(cdp, tries=tries)

        try:
            await cdp.send("Page.navigate", {"url": target_url})
            try:
                await asyncio.wait_for(loaded.wait(), timeout=NAV_TIMEOUT)
            except asyncio.TimeoutError:
                return None

            with contextlib.suppress(Exception):
                await cdp.send("Page.bringToFront")

            if AUTOCLICK or has_rqdata:
                await asyncio.sleep(0.4)
                await start_challenge()

            started = time.time()
            last_click = time.time()
            captured["beat"] = time.time()
            reclicks = 0
            resets = 0
            open_since = None
            last_state = 0.0
            state = {}
            while time.time() - started < timeout:
                # 1. Off the wire: needs nothing from the page and cannot be broken
                #    by the page refusing to cooperate.
                if captured.get("token"):
                    return await capture(captured["token"])

                # 2. Out of the page, for anything the reader missed.
                with contextlib.suppress(Exception):
                    value = (await cdp.send("Runtime.evaluate", {
                        "expression": TOKEN_EXPR, "returnByValue": True,
                    })).get("result", {}).get("value") or ""
                    if _is_token_like(value):
                        return await capture(value)

                now = time.time()
                if now - last_state >= 1.0:
                    state = await _widget_state(cdp)
                    last_state = now
                open_since = now if (state.get("open") and not open_since) else (
                    open_since if state.get("open") else None)

                # 3. Drop this challenge and take another.
                skip = captured.pop("skip", None)
                stalled = (open_since and now - open_since >= STALL_AFTER
                           and now - captured.get("beat", now) >= STALL_AFTER)
                if MAX_RESETS and resets < MAX_RESETS and (skip or stalled):
                    resets += 1
                    if skip:
                        _say(f"skipping challenge [{skip}] - taking a new one "
                             f"({resets}/{MAX_RESETS})")
                    else:
                        _say(f"challenge stalled {STALL_AFTER}s - taking a new one "
                             f"({resets}/{MAX_RESETS})")
                    with contextlib.suppress(Exception):
                        await cdp.send("Runtime.evaluate", {
                            "expression": "(function(){try{hcaptcha.reset();return 1}"
                                          "catch(e){return 0}})()",
                            "returnByValue": True,
                        })
                    captured["beat"] = time.time()
                    captured.pop("skip", None)
                    open_since = None
                    state = {}
                    reclicks = 0
                    last_click = time.time()
                    if AUTOCLICK or has_rqdata:
                        await asyncio.sleep(0.8)
                        await start_challenge(tries=8)
                    await asyncio.sleep(0.35)
                    continue

                if ((AUTOCLICK or has_rqdata) and reclicks < RECLICK_LIMIT
                        and now - last_click >= RECLICK_AFTER):
                    if state.get("anchor") and not state.get("open") and not state.get("solved"):
                        reclicks += 1
                        last_click = now
                        await start_challenge(tries=4)
                    elif state.get("open") or state.get("solved"):
                        last_click = now

                await asyncio.sleep(0.35)

            return None
        finally:
            await _cleanup()


# ── public API ────────────────────────────────────────────────────────────────
def solve(sitekey, rqdata="", url="https://www.epicgames.com/id/register",
          proxy=None, ua=None, timeout=None, hl="en"):
    """Solve one hCaptcha and return the token, or None.

    sitekey   the widget's sitekey
    rqdata    talon's rqdata; without it hCaptcha mints a token Epic rejects
    url       where the widget must believe it is mounted (origin matters)
    proxy     scheme://user:pass@host:port - the token should be minted on the
              IP that will post the account
    ua        user agent for the launch, so the solving browser matches the client
    timeout   seconds for the solve itself; config task_timeout (120) by default
    """
    return (solve_full(sitekey, rqdata, url, proxy, ua, timeout, hl) or {}).get("token")


def solve_full(sitekey, rqdata="", url="https://www.epicgames.com/id/register",
               proxy=None, ua=None, timeout=None, hl="en", _ext_override=None):
    """solve() plus the widget's resp_key: {"token", "resp_key"} or None.

    The resp_key is returned for callers that want it, but Epic's own final blob
    carries it empty - a live SDK run created an account with resp_key: ''. This
    is the fallback path; solver.sdk_flow lets Epic's SDK mint the whole blob."""
    if not sitekey:
        _say("no sitekey - nothing to solve")
        return None

    timeout = max(10, int(timeout or TASK_TIMEOUT))
    if USE_PROXY:
        proxy_flag, proxy_auth = _parse_proxy(proxy)
    else:
        proxy_flag, proxy_auth = None, None
        if proxy:
            _say("use_proxy is off - the solving browser goes out direct")
    html = build_page(sitekey, rqdata, hl)
    ext_dirs = _ext_override if _ext_override is not None else extensions()
    if not ext_dirs:
        _say("no solver extension loaded - the captcha has to be clicked by hand")

    port = _free_port()
    proc = profile_dir = None
    started = time.time()

    # Nothing past this point may run outside the window budget: the browser is
    # the expensive part, not the solve.
    _windows.acquire()
    try:
        proc, profile_dir = _launch(port, proxy_flag, ua, ext_dirs)
        try:
            result = asyncio.run(asyncio.wait_for(
                _drive(port, url, html, timeout, proxy_auth, hl, bool(rqdata)),
                # The waits inside _drive end a solve tidily; this one
                # guarantees the call returns at all, navigation and teardown
                # included.
                timeout=timeout + NAV_TIMEOUT + 30))
        except Exception as exc:
            _say(f"solve failed: {str(exc)[:160]}")
            result = None
    finally:
        if proc is not None:
            _kill(proc, profile_dir)
        _windows.release()

    took = time.time() - started
    token = (result or {}).get("token")
    if token:
        key_len = len((result or {}).get("resp_key") or "")
        _say(f"solved in {took:.1f}s (token {len(token)} chars, resp_key {key_len})")
        return result
    _say(f"no token after {took:.1f}s")
    if USE_STACK and USE_NONECAP and _ext_override is None:
        nc_dir = _prepare_nonecap()
        if nc_dir:
            _say("STACK failed/out of service — falling back to NoneCap...")
            return solve_full(sitekey, rqdata, url, proxy, ua, timeout, hl, _ext_override=[nc_dir])
    return None


# Older call shape, kept so a caller can hand over the whole task dict.
def solve_task(task):
    task = task or {}
    return solve(
        sitekey=task.get("sitekey"),
        rqdata=task.get("rqdata") or "",
        url=task.get("url") or task.get("href") or "https://www.epicgames.com/id/register",
        proxy=task.get("proxy"),
        ua=task.get("ua"),
        timeout=task.get("timeout"),
        hl=(task.get("locale") or "en").split("-")[0],
    )


if __name__ == "__main__":
    # Smoke test: python solver/solver.py <sitekey> [url]
    key = sys.argv[1] if len(sys.argv) > 1 else ""
    where = sys.argv[2] if len(sys.argv) > 2 else "https://www.epicgames.com/id/register"
    found = find_browsers()
    print(f"browsers: {found or 'none found'}")
    if not key:
        print("usage: python solver/solver.py <sitekey> [url]")
        sys.exit(0)
    out = solve(key, url=where)
    print(f"token: {out[:60] + '...' if out else None}")
