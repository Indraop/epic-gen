"""Epic Games account generator — request-based, no browser.

FLOW
  1. GET  /id/register/guided                  -> cookies (XSRF-TOKEN, EPIC_DEVICE)
  2. GET  /id/api/location                     -> country
  3. GET  /id/api/account/displayName/generate -> a suggested displayName
  4. CAPTCHA (Talon-wrapped hCaptcha):
       a. POST talon /v1/init          -> session wrapper + hCaptcha site_key
       b. POST talon /v1/init/execute  -> rqdata (bound to the xal we send)
       c. solve hCaptcha               -> P1_… token (solver/solver.py)
       d. base64({session_wrapper, plan_results, xal, ewa, kid})
  5. POST /id/api/account  WITH captcha  -> 400 email_verification_required
                                            (this is what sends the code)
  6. POST /id/api/email/verify {code}    -> 204
  7. POST /id/api/account  NO captcha    -> 200, account created
  8. store: claim the Discord Nitro offer, then read the promos.discord.gg link
     out of the mailbox.

WHY IT IS FIDDLY
  xal/ewa/kid are produced client-side by talon_sdk.js and appear in no response;
  ./xal rebuilds them from a device profile. Because the xal describes a browser
  that was never opened, every other part of the request has to tell the same
  story: one register URL everywhere (page, Referer, /v1/init `url`, xal field 5),
  the UA in the xal equal to the UA header and to the browser that solves the
  hCaptcha, x-epic-duration rebased onto the xal's navigation start, and the token
  solved through the same IP that posts the account.

CONFIG
  config.json  — features (only_create_account, fast_mode, otp_poll, promo_poll)
                 and use_proxy.
  solver/config.json — the solver: hidden browser, max windows, window size, the
                 120s per-captcha timeout, the STACK / NoneCap keys.
  mails.json   — where mailboxes come from: draxon (Draxon Mail API),
                 input/mails.txt (Graph or IMAP), or mailcow (a mailbox per account).
  Everything else is fixed in the FIXED block below.

OUTPUT (output/)
  created.txt         email:password            — the moment Epic creates the account
  verified.txt        email:password:<session>  — code verified, with cookies + tokens
  promo_claimed.txt   email:password:<link>     — the Discord promo link, completed
  available_promo.txt email:password[:refresh…] — verified, promo not in yet
  promos.txt          <link>                    — the promo links on their own
  failed.txt          <mail line>  # reason
"""

import os
import re
import sys
import json
import time
import random
import string
import base64
import uuid
import ctypes
import imaplib
import socket
import email as _email_mod
from email.header import decode_header as _decode_header, make_header as _make_header
from email.utils import parsedate_to_datetime as _parsedate
from datetime import datetime, timezone
from threading import Lock, Thread
from urllib.parse import quote as _quote, urljoin as _urljoin, urlsplit as _urlsplit
from zoneinfo import ZoneInfo

# every request in this tool goes over curl_cffi (libcurl-impersonate): the signup
# session, the solver call, Microsoft Graph and the mailcow API all carry a real
# Chrome TLS/HTTP2 fingerprint. ChromeSession below adds Chrome's per-request-kind
# header lists on top of it.
import curl_cffi
from curl_cffi import requests as curl_requests

try:
    import cloak_client as _cloak
except Exception:
    _cloak = None

from colorama import Fore, init
from pystyle import Colorate, Colors

init(autoreset=True)

# ── paths / config ────────────────────────────────────────────────────────────
_HERE      = os.path.dirname(os.path.abspath(__file__))
INPUT_DIR  = os.path.join(_HERE, "input")
OUTPUT_DIR = os.path.join(_HERE, "output")
os.makedirs(INPUT_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)

MAIL_FILE  = os.path.join(INPUT_DIR, "mails.txt")
PROXY_FILE = os.path.join(INPUT_DIR, "proxies.txt")

CREATED_FILE    = os.path.join(OUTPUT_DIR, "created.txt")
VERIFIED_FILE   = os.path.join(OUTPUT_DIR, "verified.txt")
CLAIMED_FILE    = os.path.join(OUTPUT_DIR, "promo_claimed.txt")
AVAILABLE_FILE  = os.path.join(OUTPUT_DIR, "available_promo.txt")
PROMO_FILE      = os.path.join(OUTPUT_DIR, "promos.txt")
FAILED_FILE     = os.path.join(OUTPUT_DIR, "failed.txt")


def _load_json(name):
    try:
        with open(os.path.join(_HERE, name), "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        print(f"{name}: not found")
        return {}
    except Exception as e:
        print(f"{name}: {e}")
        return {}


config = _load_json("config.json")
mails_config = _load_json("mails.json")


def _sect(d, key):
    v = d.get(key)
    return v if isinstance(v, dict) else {}


def _get(d, key, default=None):
    v = d.get(key)
    return default if v is None else v


# ── features (config.json) ───────────────────────────────────────────────────
_FEAT = _sect(config, "features")
# only_create_account: claim Nitro, then stop — do not sit on the inbox waiting for
# the promo mail. The mailbox line goes to output/available_promo.txt for puller.py.
ONLY_CREATE = bool(_get(_FEAT, "only_create_account", False))
# fast_mode: the worker hands the post-captcha tail (verify + claim + promo) to a
# background thread and starts the next account's captcha at once.
FAST_MODE   = bool(_get(_FEAT, "fast_mode", True))
OTP_POLL    = max(1, int(_get(_FEAT, "otp_poll", 5)))
PROMO_POLL  = max(1, int(_get(_FEAT, "promo_poll", 60)))

USE_PROXY = bool(_get(config, "use_proxy", True))

# ── the solver (solver/solver.py) ────────────────────────────────────────────
# Imported and called straight from here: no Flask, no HTTP hop, nothing to
# start first. Its own settings (hidden browser, max windows, window size, the
# 120s timeout, the STACK / NoneCap keys) live in solver/config.json.
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from draxon_mail import (
    fetch_domains as _draxon_fetch_domains,
    create_mailbox as _draxon_create_mailbox,
    wait_for_otp_code as _draxon_wait_otp,
    wait_for_promo_link as _draxon_wait_promo,
    check_promo_link_once as _draxon_check_promo,
)
from novamail import (
    check_health as _novamail_health,
    fetch_domains as _novamail_fetch_domains,
    create_mailbox as _novamail_create_mailbox,
    create_mailboxes_bulk as _novamail_create_bulk,
    wait_for_otp_code as _novamail_wait_otp,
    wait_for_promo_link as _novamail_wait_promo,
    check_promo_link_once as _novamail_check_promo,
    NovaMailError as _NovaMailError,
)
from fmail import (
    DEFAULT_BASE_URL as FMAIL_DEFAULT_BASE_URL,
    check_health as _fmail_health,
    create_mailbox as _fmail_create_mailbox,
    wait_for_otp_code as _fmail_wait_otp,
    wait_for_promo_link as _fmail_wait_promo,
    check_promo_link_once as _fmail_check_promo,
    FmailError as _FmailError,
)
try:
    from xal import XalSession
except Exception as _xal_exc:
    XalSession = None
    _XAL_ERR = str(_xal_exc)
else:
    _XAL_ERR = ""

try:
    from solver.solver import (solve as _solve_captcha,
                               TASK_TIMEOUT as SOLVER_TIMEOUT,
                               kill_all as _kill_browsers,
                               feedback as _report_solve,
                               last_error as _solver_last_error)
except Exception as _solver_exc:        # missing folder, missing websockets, …
    _solve_captcha = None
    _kill_browsers = lambda: None
    _report_solve = lambda *a, **k: False
    _solver_last_error = lambda: ""
    SOLVER_TIMEOUT = 120
    _SOLVER_ERR = str(_solver_exc)
else:
    _SOLVER_ERR = ""


def _report_solve_async(solve_id, outcome, reason=""):
    """Tell NoneCap how a token fared downstream (POST /v1/feedback), off the hot
    path. A token can pass hCaptcha and still be refused by Epic, and this is the
    only signal NoneCap gets for that — rejected is the one that matters, accepted
    just sharpens their read. Best-effort and fire-and-forget."""
    if not solve_id:
        return
    Thread(target=lambda: _report_solve(solve_id, outcome, reason), daemon=True).start()

# ── mailboxes (mails.json) ───────────────────────────────────────────────────
MAIL_SOURCE = str(_get(mails_config, "source", "novamail")).strip().lower()

_NOVAMAIL_CFG       = _sect(mails_config, "novamail")
NOVAMAIL_API_KEY    = str(_get(_NOVAMAIL_CFG, "api_key", "") or os.environ.get("NOVAMAIL_KEY", "") or "").strip()
NOVAMAIL_BASE_URL   = str(_get(_NOVAMAIL_CFG, "base_url", "https://mailapi.vexoo.cc") or "https://mailapi.vexoo.cc").strip().rstrip("/")
_nm_doms            = _get(_NOVAMAIL_CFG, "domains", []) or []
if isinstance(_nm_doms, str):
    _nm_doms = [_nm_doms]
NOVAMAIL_DOMAINS    = [str(d).strip().lstrip("@").lstrip(".").lower() for d in _nm_doms if str(d).strip()]
NOVAMAIL_COUNT      = max(1, int(_get(_NOVAMAIL_CFG, "count", 50)))
NOVAMAIL_BULK_SIZE  = max(1, min(2000, int(_get(_NOVAMAIL_CFG, "bulk_size", 50))))
NOVAMAIL_PREFIX     = str(_get(_NOVAMAIL_CFG, "prefix", "") or "").strip()

_DRAXON_CFG    = _sect(mails_config, "draxon")
DRAXON_API_KEY = str(_get(_DRAXON_CFG, "api_key", "") or os.environ.get("DRAXON_KEY", "") or "").strip()
DRAXON_COUNT   = max(1, int(_get(_DRAXON_CFG, "count", 50)))

_FMAIL_CFG     = _sect(mails_config, "fmail")
FMAIL_API_KEY  = str(_get(_FMAIL_CFG, "api_key", "") or os.environ.get("FMAIL_KEY", "") or "").strip()
FMAIL_BASE_URL = str(_get(_FMAIL_CFG, "base_url", FMAIL_DEFAULT_BASE_URL) or FMAIL_DEFAULT_BASE_URL).strip().rstrip("/")
FMAIL_PREFIX   = str(_get(_FMAIL_CFG, "localpart_prefix", "") or "").strip()
FMAIL_COUNT    = max(1, int(_get(_FMAIL_CFG, "count", 50)))

_MAILS_CFG = _sect(mails_config, "mails")
# The public Microsoft client id every hotmail refresh token in circulation was
# minted against; a line carrying its own UUID uses that one instead.
GRAPH_CLIENT_ID = "9e5f94bc-e8a4-4e73-b8be-63364c29d753"
MAILS_IMAP = {
    "server":  str(_get(_MAILS_CFG, "imap_server", "") or "").strip(),
    "port":    int(_get(_MAILS_CFG, "imap_port", 993)),
    # fixed: 993 is TLS and 143 is STARTTLS, so the port already says which
    "ssl":     int(_get(_MAILS_CFG, "imap_port", 993)) != 143,
    # Junk as well as INBOX: Epic's mail often lands there on a fresh domain
    "folders": ["INBOX", "Junk"],
}

_MC = _sect(mails_config, "mailcow")
_mc_doms = _get(_MC, "domains", []) or []
if isinstance(_mc_doms, str):
    _mc_doms = [_mc_doms]
MC_DOMAINS    = [str(d).strip().lstrip("@").lstrip(".").lower() for d in _mc_doms if str(d).strip()]
MC_API_KEY    = str(_get(_MC, "api_key", "") or "").strip()
MC_IMAP = {
    "server":  str(_get(_MC, "imap_server", "") or "").strip(),
    "port":    int(_get(_MC, "imap_port", 993)),
    "ssl":     int(_get(_MC, "imap_port", 993)) != 143,
    "folders": ["INBOX", "Junk"],
}
# The API and IMAP are one mailcow host, so the API is not asked for separately.
MC_API_HOST   = MC_IMAP["server"]
MC_VERIFY_TLS = True       # a mailcow behind a real certificate; flip for self-signed
MC_LOCAL_LEN  = 15         # characters in the random local part
MC_QUOTA      = 0          # MiB per mailbox, 0 = unlimited
MC_COUNT      = max(1, int(_get(_MC, "count", 50)))   # accounts offered by default in mailcow mode
MC_DELETE     = bool(_get(_MC, "delete_after", False)) # keep the mailbox after the account is done
MC_RAISE_LIM  = bool(_get(_MC, "raise_domain_limits", True))  # lift each domain's mailbox cap at startup
MC_MAX_BOXES  = 100000     # what that cap is lifted to
# mailcow REJECTS defquota=0 ("defquota_empty"), so the limit-lift call always sends a
# real per-mailbox value: the configured quota when set, else 50 MB.
MC_DEF_QUOTA = max(1, MC_QUOTA or 50)
MC_MAX_QUOTA = max(MC_DEF_QUOTA, 4096)

# ═══ FIXED — deliberately not in config.json ═════════════════════════════════
BASE  = "https://www.epicgames.com"
TALON = "https://talon-service-prod.ecosec.on.epicgames.com"
STORE = "https://store.epicgames.com"
CALLBACK = f"{STORE}/auth/callback"
# the SSO fan-out hosts the register flow pings after an account is created
SSO_HOSTS = ["https://www.unrealengine.com", "https://www.metahuman.com",
             "https://www.twinmotion.com", "https://www.fortnite.com"]

CLIENT_ID = "875a3b57d3a640a6b7f9b4e883463ab4"
FLOW_ID   = "registration_prod"
# the real page carries the store's own lang query inside redirect_uri, and the xal
# profile's performance.resources were captured with this exact value
REDIRECT  = "https://store.epicgames.com/?lang=en-US"

# the Discord Nitro promo: ADD_ON offer on /p/discord--discord-nitro, a CLAIM offer
# (rawPrice 0). NOT the base Discord app (SOFTWARE, /p/discord) — but Nitro answers
# MISSING_PREREQUISITES until that base app is owned, so it is claimed first.
OFFER_ID      = "1cc324d7dbad41c1973953a99eae5139"
OFFER_NS      = "5f3c898b2a3244af99e9900e015717f8"
OFFER_SLUG    = "discord--discord-nitro"
OFFER_PREREQS = ["41d30a1df0474cc698d1c5f8e30feb1d"]
SALES_CHANNEL = "Windows-Store-EGSWebV2"

THREADS_DEFAULT  = 10
CAPTCHA_ATTEMPTS = 2      # fresh talon session + xal + rqdata per attempt
DISPLAY_ATTEMPTS = 5      # retries on 409 duplicate_display_name
CLAIM_ATTEMPTS   = 7      # retries on store 403 / quick-purchase settle
CODE_WAIT        = 110    # total seconds to wait for the Epic verify code
OTP_RESENDS      = 2      # resend attempts if the OTP does not arrive in time
OTP_ROUND_WAIT   = 35     # seconds to wait per round before resending
PROMO_MAX_WAIT   = 360    # seconds to wait for the Discord promo mail (0 = forever)
HTTP_TIMEOUT     = 20
# The capture's browser sent en-GB on documents and talon, while the account-portal SPA
# overrode it to en-US on /id/api/*. navigator.language inside the xal is en-GB, so the
# browser value has to stay en-GB — see api_headers() for the per-call override.
BROWSER_LANG = "en-GB,en-US;q=0.9,en;q=0.8"
API_LANG     = "en-US"
PROMO_RE     = re.compile(
    r"https://(?:promos\.discord\.gg|discord\.com/billing/promotions)/[A-Za-z0-9_-]+"
)

DEBUG    = False   # per-step detail
HTTP_LOG = False   # one line per request: METHOD path -> status
# ═════════════════════════════════════════════════════════════════════════════


def register_url(path="/id/register"):
    """The one register URL used everywhere: the page we load, the Referer the API
    calls carry, the `url` field of talon /v1/init and `location.href` inside the xal
    (field 5). These must all be the same string — Talon binds the session to it."""
    return (f"{BASE}{path}?lang=en-US&redirect_uri={_quote(REDIRECT, safe='')}"
            f"&client_id={CLIENT_ID}")


# ── logging ───────────────────────────────────────────────────────────────────
stats_lock  = Lock()
_print_lock = Lock()
success_count  = 0
failed_count   = 0
verified_count = 0
promo_count    = 0
_start_time    = time.time()

# Deadly 24-bit palette & [TAG] badges.
class _C24:
    p = "\033[38;2;168;85;247m"
    c = "\033[38;2;34;211;238m"
    g = "\033[38;2;80;220;120m"
    y = "\033[38;2;250;204;21m"
    r = "\033[38;2;248;113;113m"
    pink = "\033[38;2;236;72;153m"
    b = "\033[38;2;96;165;250m"
    w = "\033[38;2;241;245;249m"
    d = "\033[38;2;100;116;139m"
    bold = "\033[1m"
    x = "\033[0m"


def _tag24(label, col):
    return f"{col}{_C24.bold}[{label}]{_C24.x}"


_RST = Fore.RESET
_SYM = {
    "SUCCESS": Colorate.Color(Colors.green,   " <+> "),
    "ERROR":   Colorate.Color(Colors.red,     " <!> "),
    "INFO":    Colorate.Color(Colors.blue,    " <-> "),
    "NOTE":    Colorate.Color(Colors.blue,    " <-> "),
    "WARNING": Colorate.Color(Colors.yellow,  " <?> "),
    "UPDATED": Colorate.Color(Colors.purple,  " <*> "),
    "STEP":    Colorate.Color(Colors.cyan,    " <> "),
    "DEBUG":   Colorate.Color(Colors.gray,    " <d> "),
}
_INPUT_TAG = Colorate.Color(Colors.purple, " <> ")


def _ts():
    return f"{Fore.LIGHTBLACK_EX}[{datetime.now().strftime('%H:%M:%S')}]{Fore.RESET}"


def log(kind, msg):
    tag = _SYM.get(str(kind).upper(), f" <{kind}> ")
    msg = re.sub(r"(\[[^\[\]\x1b]*\])", f"{Fore.LIGHTBLACK_EX}\\1{Fore.RESET}", str(msg))
    with _print_lock:
        print(f"{_ts()}{tag}{msg}", flush=True)


def input_data(message):
    with _print_lock:
        return input(f"{_ts()}{_INPUT_TAG}{message}").strip()


def blank(n=1):
    """A blank line, taken through the same lock as every other printer."""
    with _print_lock:
        for _ in range(n):
            print(flush=True)


def plain(text=""):
    """An un-decorated line (banner art) under the print lock."""
    with _print_lock:
        print(text, flush=True)


def dbg(msg):
    if DEBUG:
        log("DEBUG", msg)


def rlog(method, url, resp, title=None):
    """One compact line per request: `METHOD path -> status`. A short body is shown
    only for a non-2xx, so failures stay visible without a wall of successes."""
    if not (HTTP_LOG or DEBUG):
        return
    short = url.replace(BASE, "").replace(TALON, "talon").split("?")[0]
    code = getattr(resp, "status_code", "?")
    extra = ""
    try:
        if isinstance(code, int) and code >= 400:
            body = (resp.text or "")[:200]
            if body:
                extra = f"  {body}"
    except Exception:
        pass
    tag = f" [{title}]" if title else ""
    with _print_lock:
        print(f"{_ts()}{Fore.LIGHTBLACK_EX}   {method} {short} -> {code}{tag}{extra}{Fore.RESET}",
              flush=True)


# One tag per milestone, so a run reads down the glyph column instead of a wall of
# identical arrows. Every tag is the same 3 visible chars (<x>) so the text stays
# aligned. First match wins, so the order matters: "captcha failed — retry" has to be
# caught before "captcha ...".
_STEP_TAGS = [
    ("retry",     Colorate.Color(Colors.red,          " <!> ")),
    ("failed",    Colorate.Color(Colors.red,          " <!> ")),
    ("creating",  Colorate.Color(Colors.blue,         " <~> ")),
    ("detected",  Colorate.Color(Colors.yellow,       " <?> ")),
    ("solved",    Colorate.Color(Colors.green,        " <+> ")),
    ("created",   Colorate.Color(Colors.light_green,  " <*> ")),
    ("otp",       Colorate.Color(Colors.light_blue,   " <@> ")),
    ("verified",  Colorate.Color(Colors.cyan,         " <=> ")),
    ("purchased", Colorate.Color(Colors.purple,       " <$> ")),
    ("nitro",     Colorate.Color(Colors.purple,       " <$> ")),
    ("promo",     Colorate.Color(Colors.pink,         " <%> ")),
    ("mailbox",   Colorate.Color(Colors.light_blue,   " <@> ")),
]
_STEP_DEFAULT = Colorate.Color(Colors.cyan, " <> ")


def _step_tag(text):
    low = str(text).lower()
    for needle, tag in _STEP_TAGS:
        if needle in low:
            return tag
    return _STEP_DEFAULT


def step(email, text, arrow=None):
    right = arrow if arrow is not None else (email or "")
    with _print_lock:
        print(f"{_ts()}{_step_tag(text)}{text}"
              f"{Fore.LIGHTBLACK_EX} --> [{Fore.RESET}{right}"
              f"{Fore.LIGHTBLACK_EX}]{Fore.RESET}", flush=True)


def mask_email(addr):
    """Hide the full mailbox address on console output while keeping a short prefix
    so a run stays traceable:
        7soczb1t2xtw@cubiccircle.lol -> 7soc*****@cub***.lol"""
    addr = str(addr or "")
    local, sep, dom = addr.partition("@")
    if not sep:
        return addr
    loc_vis = local[:4] if len(local) > 4 else local[:2]
    host, dot, tld = dom.rpartition(".")
    if dot and host:
        dom_mask = f"{host[:3]}***.{tld}"
    else:
        dom_mask = f"{dom[:3]}***"
    return f"{loc_vis}*****@{dom_mask}"


def _short_err(detail):
    """Turn verbose HTTP/curl error strings into clean short console reasons."""
    s = str(detail or "").strip()
    low = s.lower()
    if "captcha_invalid" in low:
        return "[400] captcha invalid"
    if "common.throttled" in low or low.startswith("[429]"):
        return "[429] rate throttled"
    if "duplicate_email" in low:
        return "[409] duplicate email"
    if "captcha unsolved" in low:
        return s.replace(" attempts)", ")").replace("(", "(")
    if "no email code" in low:
        return "otp timeout"
    if "401" in low and "unauthorized" in low:
        return "claim unauthorized (401)"
    if "curl: (28)" in low or "timed out" in low or "deadline exceeded" in low:
        return "network timeout (curl 28)"
    if "curl: (35)" in low or "ssl_connect" in low or "tls handshake" in low:
        return "ssl connection dropped (curl 35)"
    if ("curl: (5)" in low or "could not resolve" in low or "failed to resolve" in low
            or "no such host" in low or "getaddrinfo" in low):
        return "proxy dns error (curl 5)"
    if "dial_proxy" in low:
        tail = s.split("dial_proxy", 1)[1].strip()
        if "bootstrap error:" in low:
            tail = tail.split(":", 1)[-1].strip()
        return f"proxy error: {tail[:60]}"
    if "bootstrap error:" in low:
        return s.split("bootstrap error:", 1)[1].strip()[:70]
    return s[:80]


def mask_link(link, keep=7):
    """A promo link with its id cut short for the console: the full link is what gets
    written to the output files, this is only what is shown.
        https://promos.discord.gg/_6TmdcPg17a33xrVOPwgzx
     -> https://promos.discord.gg/_6TmdcP*****"""
    link = str(link or "")
    head, sep, tail = link.rpartition("/")
    if not sep or len(tail) <= keep:
        return link
    return f"{head}/{tail[:keep]}*****"


# ── http ──────────────────────────────────────────────────────────────────────
def local_chrome_major():
    """Major version of the Chrome the manual solver will launch.

    The hCaptcha token carries that browser's own fingerprint and Epic compares it
    with the request. curl_cffi only ships TLS profiles for the Chrome versions it was
    built against, so the UA is pinned to the *installed* browser while TLS stays on the
    nearest profile — a minor-version gap is invisible in TLS but very visible in a
    user-agent string."""
    for base in (r"C:\Program Files\Google\Chrome\Application",
                 r"C:\Program Files (x86)\Google\Chrome\Application",
                 os.path.expandvars(r"%LOCALAPPDATA%\Google\Chrome\Application")):
        try:
            vs = [d for d in os.listdir(base) if re.fullmatch(r"\d+(\.\d+){3}", d)]
        except OSError:
            continue
        if vs:
            vs.sort(key=lambda v: [int(x) for x in v.split(".")])
            return int(vs[-1].split(".")[0])
    return 0


def _curl_build():
    """The libcurl build string, so the accept-encoding sent is one curl can decode."""
    v = getattr(curl_cffi, "__curl_version__", "") or ""
    if isinstance(v, bytes):
        v = v.decode("utf-8", "replace")
    return str(v)


def _chrome_impersonate_versions():
    """The desktop-Chrome impersonation targets curl_cffi was built with, oldest first
    as (major, target-name) pairs. These are the only TLS/HTTP2 fingerprints available,
    so the Chrome the whole run claims to be is picked out of this list."""
    try:
        names = list(curl_requests.BrowserType.__members__)
    except Exception:
        return [(0, "chrome")]
    cands = sorted((int(m.group(1)), n) for n in names
                   for m in [re.fullmatch(r"chrome(\d+)[a-z]?", n)] if m)
    return cands or [(0, "chrome")]


def _pick_impersonate(major):
    """Take the newest desktop Chrome target that is not above `major`, so the TLS
    fingerprint matches the Chrome the rest of the run claims to be. Falls back to the
    oldest target when the installed browser is older than anything curl_cffi ships."""
    cands = _chrome_impersonate_versions()
    fit = [n for v, n in cands if v <= int(major or 0)]
    return fit[-1] if fit else cands[0][1]


_LOCAL_MAJOR = local_chrome_major()
# Cloudflare challenges store.epicgames.com on older TLS/UA targets (<136) and 142
_SAFE_LOCAL = _LOCAL_MAJOR if (_LOCAL_MAJOR >= 136 and _LOCAL_MAJOR != 142) else 0
_CLOAK_VERS = _cloak.versions() if _cloak is not None else []
# The TLS/HTTP2 profile actually used (curl_cffi). curl_cffi only ships
# fingerprints up to a point, so the Chrome major it belongs to is the HARD
# CEILING for the whole run: a UA that claims a newer Chrome than the handshake
# can present is exactly what Epic/Cloudflare flagged as captcha_invalid (local
# Chrome 159 over a 154 handshake). Nothing below is allowed above this.
IMPERSONATE = _pick_impersonate(_SAFE_LOCAL or _chrome_impersonate_versions()[-1][0])
_m = re.search(r"\d+", IMPERSONATE)
_TLS_CEILING = int(_m.group()) if _m else (_SAFE_LOCAL or _chrome_impersonate_versions()[-1][0])
# One Chrome major the run claims EVERYWHERE — the UA header, sec-ch-ua, the
# cloak TLS layer, the xal's navigator, and the UA we hand NoneCap (it honours
# the requested UA, so it solves as this Chrome too). The newest both the TLS
# ceiling and the cloak can present, never above the ceiling, so all five agree.
if _CLOAK_VERS:
    _cfit = [v for v in _CLOAK_VERS if v <= _TLS_CEILING]
    CHROME_VERSION = _cfit[-1] if _cfit else _CLOAK_VERS[0]
else:
    CHROME_VERSION = _TLS_CEILING
UA_VERSION = CHROME_VERSION
USER_AGENT = (f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              f"(KHTML, like Gecko) Chrome/{UA_VERSION}.0.0.0 Safari/537.36")
SEC_CH_UA  = (f'"Google Chrome";v="{UA_VERSION}", "Not;A=Brand";v="99", '
              f'"Chromium";v="{UA_VERSION}"')
SEC_CH_PLATFORM = '"Windows"'
# what curl is built to decode; it must equal the accept-encoding actually sent
ACCEPT_ENCODING = "gzip, deflate, br, zstd" if "zstd" in _curl_build() \
                  else "gzip, deflate, br"
NAV_ACCEPT = ("text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
              "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7")


class _CurlHTTP:
    """requests-shaped facade over curl_cffi: .get/.post with Chrome impersonation on
    by default. One curl session per call, so it is safe across the worker threads."""

    def _call(self, method, url, **kw):
        kw.setdefault("impersonate", IMPERSONATE)
        # curl_cffi takes a single proxy string or a proxies dict; accept either, and
        # drop an empty one instead of passing None through
        if kw.get("proxies") in (None, {}):
            kw.pop("proxies", None)
        return curl_requests.request(method, url, **kw)

    def get(self, url, **kw):
        return self._call("GET", url, **kw)

    def post(self, url, **kw):
        return self._call("POST", url, **kw)


http = _CurlHTTP()


# ── the Chrome-shaped session (curl_cffi only) ───────────────────────────────
# curl_cffi gives the TLS ClientHello and the HTTP/2 settings of a real Chrome, but it
# does not know what *kind* of request this is. Chrome sends a different header list,
# `sec-fetch-*` set, `origin`, `referer` and `priority` for a typed navigation, a link
# click and a fetch() from a page — and Epic's bot checks read exactly those. The
# session below adds that layer: `kind=` picks the header template, `page=` names the
# document the request comes from (its origin decides `sec-fetch-site` and `origin`,
# its URL is the referrer), and redirects are followed by hand so every hop is
# recomputed instead of libcurl replaying the first hop's headers.

def _url_of(page):
    """`page=` takes a Response (what a navigate returned) or a URL string."""
    if page is None:
        return ""
    if isinstance(page, str):
        return page
    return getattr(page, "url", "") or ""


def _origin_of(url):
    try:
        p = _urlsplit(url)
    except Exception:
        return ""
    if not p.scheme or not p.netloc:
        return ""
    return f"{p.scheme}://{p.netloc}"


def _host_of(url):
    try:
        return (_urlsplit(url).hostname or "").lower()
    except Exception:
        return ""


def _registrable(host):
    """Good enough for the hosts in this flow: the last two labels
    (www.epicgames.com and talon-service-prod.ecosec.on.epicgames.com are both
    epicgames.com, so they are same-site)."""
    parts = (host or "").split(".")
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


_SITE_RANK = {"none": 0, "same-origin": 1, "same-site": 2, "cross-site": 3}


def _fetch_site(target_url, initiator_url):
    """Chrome's `sec-fetch-site`: no initiator at all is `none`."""
    if not initiator_url:
        return "none"
    if _origin_of(target_url) == _origin_of(initiator_url):
        return "same-origin"
    if _registrable(_host_of(target_url)) == _registrable(_host_of(initiator_url)):
        return "same-site"
    return "cross-site"


def _worst_site(a, b):
    """A redirect never *upgrades* the site value: once a hop went cross-site, every
    later hop of that navigation keeps saying cross-site."""
    return a if _SITE_RANK.get(a, 0) >= _SITE_RANK.get(b, 0) else b


def _referer_for(target_url, initiator_url):
    """strict-origin-when-cross-origin, Chrome's default referrer policy: the full URL
    to the same origin, the bare origin across origins, nothing on a downgrade."""
    if not initiator_url:
        return ""
    if _urlsplit(target_url).scheme != "https" and _urlsplit(initiator_url).scheme == "https":
        return ""
    if _origin_of(target_url) == _origin_of(initiator_url):
        return initiator_url
    return _origin_of(initiator_url) + "/"


class _Jar:
    """The cookie-jar view the flow expects: `get`/`get_dict` take a *host* and match
    it against each cookie's domain the way a browser does (a `.epicgames.com` cookie
    answers for www.epicgames.com), where curl_cffi's own jar compares the domain
    attribute literally. `set` is passed straight through."""

    def __init__(self, cookies):
        self._c = cookies

    @staticmethod
    def _match(cookie_domain, host):
        cd = (cookie_domain or "").lstrip(".").lower()
        hs = (host or "").lstrip(".").lower()
        return (not hs) or cd == hs or hs.endswith("." + cd)

    def _all(self):
        try:
            return list(self._c.jar)
        except Exception:
            return []

    def get(self, name, default=None, domain=None, path=None):
        best = None
        for ck in self._all():
            if ck.name != name or (path is not None and ck.path != path):
                continue
            if domain is not None and not self._match(ck.domain, domain):
                continue
            # the most specific domain wins, as the browser would send it
            if best is None or len((ck.domain or "").lstrip(".")) > len((best.domain or "").lstrip(".")):
                best = ck
        return best.value if best is not None else default

    def get_dict(self, domain=None, path=None):
        out = {}
        # least specific first, so a host cookie overwrites a domain cookie
        for ck in sorted(self._all(), key=lambda c: len((c.domain or "").lstrip("."))):
            if domain is not None and not self._match(ck.domain, domain):
                continue
            if path is not None and ck.path != path:
                continue
            out[ck.name] = ck.value
        return out

    def set(self, name, value, domain="", path="/", secure=False):
        self._c.set(name, value, domain, path, secure)

    def delete(self, name, domain="", path="/"):
        try:
            self._c.delete(name, domain, path)
        except Exception:
            pass

    def clear(self):
        try:
            self._c.clear()
        except Exception:
            pass

    def __iter__(self):
        return iter(self._all())


def _hdr_first(headers, key):
    """Return the first stripped header value even if a client yields a list/tuple."""
    if not headers:
        return ""
    val = headers.get(key)
    if val is None:
        val = headers.get(key.title())
    if isinstance(val, (list, tuple)):
        val = val[0] if val else ""
    return str(val or "").strip()


class ChromeSession:
    """One browser session: a curl_cffi session with Chrome's per-kind header lists.

    Request options beyond curl's own: `kind` (navigate, navigate_renderer, fetch,
    fetch_post, xhr), `page` (the Response or URL the request is made from),
    `referer` (an alias for `page` when only a URL is known) and
    `user_activation` (a click, so `sec-fetch-user: ?1`)."""

    MAX_REDIRECTS = 20
    _REDIRECT_CODES = (301, 302, 303, 307, 308)

    def __init__(self, proxy=None, timeout=HTTP_TIMEOUT, headers=None,
                 accept_language=BROWSER_LANG):
        self._proxy = proxy or None
        self._timeout = timeout
        self._lang = accept_language
        self._overrides = {k.lower(): v for k, v in (headers or {}).items()}
        self._s = curl_requests.Session()
        self.cookies = _Jar(self._s.cookies)
        self._epic_t0 = None
        self._phaser_timing = []
        self._phaser_last = 0.0

    def set_proxy(self, proxy=None):
        self._proxy = proxy or None

    # -- headers ----------------------------------------------------------
    def _template(self, kind, method, site, referer, origin, has_body,
                  user_activation):
        """Chrome's header list, in Chrome's order, for this kind of request."""
        nav = kind in ("navigate", "navigate_renderer")
        h = []
        if nav:
            h += [("sec-ch-ua", SEC_CH_UA),
                  ("sec-ch-ua-mobile", "?0"),
                  ("sec-ch-ua-platform", SEC_CH_PLATFORM),
                  ("upgrade-insecure-requests", "1"),
                  ("user-agent", USER_AGENT),
                  ("accept", NAV_ACCEPT),
                  ("__custom__", None),
                  ("sec-fetch-site", site),
                  ("sec-fetch-mode", "navigate")]
            if user_activation:
                h += [("sec-fetch-user", "?1")]
            h += [("sec-fetch-dest", "document")]
            if referer:
                h += [("referer", referer)]
            h += [("accept-encoding", ACCEPT_ENCODING),
                  ("accept-language", self._lang),
                  ("priority", "u=0, i")]
            return h
        # fetch / xhr: Chrome threads content-type through the client-hint block and
        # only sends `origin` when the body is not a plain GET or the call is not
        # same-origin
        h += [("sec-ch-ua", SEC_CH_UA)]
        if has_body:
            h += [("content-type", "application/json")]
        h += [("sec-ch-ua-mobile", "?0"),
              ("user-agent", USER_AGENT),
              ("sec-ch-ua-platform", SEC_CH_PLATFORM),
              ("accept", "*/*"),
              ("__custom__", None)]
        if origin:
            h += [("origin", origin)]
        h += [("sec-fetch-site", site),
              ("sec-fetch-mode", "cors"),
              ("sec-fetch-dest", "empty")]
        if referer:
            h += [("referer", referer)]
        h += [("accept-encoding", ACCEPT_ENCODING),
              ("accept-language", self._lang),
              ("priority", "u=1, i")]
        return h

    def _headers(self, kind, method, url, initiator, site, has_body,
                 user_activation, extra):
        """Fill the template, let the caller's headers override a slot in place, and
        put anything the template has no slot for (x-epic-*, x-xsrf-token, …) where
        Chrome puts author headers: after `accept`."""
        want = dict(self._overrides)
        want.update({k.lower(): v for k, v in (extra or {}).items() if v is not None})
        origin = ""
        if kind not in ("navigate", "navigate_renderer"):
            if method not in ("GET", "HEAD") or site not in ("same-origin", "none"):
                origin = _origin_of(initiator) or _origin_of(url)
        referer = _referer_for(url, initiator)
        tmpl = self._template(kind, method, site, referer, origin, has_body,
                              user_activation)
        named = {k for k, _ in tmpl}
        out = {}
        for key, val in tmpl:
            if key == "__custom__":
                for ck, cv in want.items():
                    if ck not in named:
                        out[ck] = str(cv)
                continue
            if key in want:
                val = want[key]
            if val is None or val == "":
                continue
            out[key] = str(val)
        return out

    # -- requests ---------------------------------------------------------
    def request(self, method, url, kind=None, page=None, referer=None,
                user_activation=False, headers=None, timeout=None,
                allow_redirects=True, follow_redirects=None, max_redirects=None,
                json=None, data=None, **kw):
        method = method.upper()
        if kind is None:
            kind = "navigate"
        if follow_redirects is not None:
            allow_redirects = follow_redirects
        initiator = _url_of(page) or (referer or "")
        site = _fetch_site(url, initiator)
        hops = int(self.MAX_REDIRECTS if max_redirects is None else max_redirects)
        cur_url, cur_method, cur_json, cur_data = url, method, json, data
        kw.pop("impersonate", None)
        kw.pop("default_headers", None)
        for hop in range(hops + 1):
            has_body = cur_json is not None or cur_data is not None
            h = self._headers(kind, cur_method, cur_url, initiator, site, has_body,
                              user_activation, headers)
            r = self._s.request(
                cur_method, cur_url, headers=h,
                json=cur_json, data=cur_data,
                timeout=self._timeout if timeout is None else timeout,
                allow_redirects=False, impersonate=IMPERSONATE,
                default_headers=False, accept_encoding=ACCEPT_ENCODING,
                **({"proxy": self._proxy} if self._proxy else {}), **kw)
            if not allow_redirects or r.status_code not in self._REDIRECT_CODES:
                return r
            loc = _hdr_first(r.headers, "location")
            if not loc:
                return r
            nxt = _urljoin(cur_url, loc)
            if hop == hops:
                return r
            # Chrome turns a 301/302/303 POST into a GET without the body, and keeps
            # the method (and the body) on 307/308
            if cur_method == "POST" and r.status_code in (301, 302, 303):
                cur_method, cur_json, cur_data = "GET", None, None
            # `sec-fetch-site` is recomputed for the new URL and never upgraded
            site = _worst_site(site, _fetch_site(nxt, initiator))
            cur_url = nxt
        return r

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)

    def head(self, url, **kw):
        return self.request("HEAD", url, **kw)

    def close(self):
        try:
            self._s.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def make_session(proxy=None):
    if _cloak is not None:
        return _cloak.Client(chrome=CHROME_VERSION, os="windows",
                             headers={"user-agent": USER_AGENT, "sec-ch-ua": SEC_CH_UA},
                             proxy=proxy or None, timeout=HTTP_TIMEOUT,
                             accept_language=BROWSER_LANG)
    return ChromeSession(proxy=proxy or None, timeout=HTTP_TIMEOUT,
                         headers={"user-agent": USER_AGENT, "sec-ch-ua": SEC_CH_UA},
                         accept_language=BROWSER_LANG)


def align_page_clock(client, nav_start_ms):
    """Rebase x-epic-duration onto the page view the xal claims.

    The xal ships ~30-50 s of input events measured from navigation start. If
    x-epic-duration on the account POST says 900 ms, the two halves of the same
    request contradict each other. nav_start comes from XalSession.build()."""
    try:
        client._epic_t0 = float(nav_start_ms) / 1000.0
    except Exception:
        pass


def api_headers(client, with_json=False, action="register"):
    """Epic account-portal headers as the register page sends them. `action` is
    "guided" on the /id/register/guided screen, "register" on the details form, and
    None for the first few calls, which go out before the client metadata is known."""
    t0 = getattr(client, "_epic_t0", None)
    if t0 is None:
        t0 = time.time()
        try:
            client._epic_t0 = t0
        except Exception:
            pass
    h = {
        "accept": "application/json, text/plain, */*",
        "accept-language": API_LANG,
        "x-epic-client-id": CLIENT_ID,
        "x-epic-display-mode": "web",
        "x-epic-duration": str(int((time.time() - t0) * 1000)),
        "x-epic-event-action": action,          # dropped below when action is None
        "x-epic-event-category": "register",
        "x-epic-event-entrypoint": "ACCOUNT_REGISTER_EPIC_OPEN",
        "x-epic-flow": "register",
        "x-epic-platform": "WEB",
        "x-epic-strategy-flags": ("isolatedTestFlagEnabled=false;accountportal_-_fe_test=true;"
                                  "accountportal_disable_sid=false;"
                                  "login_page_by_login_id.show_guided_first=false;"
                                  "accountportal_authn_receipts=true"),
        "x-requested-with": "XMLHttpRequest",
    }
    if action is None:
        del h["x-epic-event-action"]
    try:
        xsrf = client.cookies.get("XSRF-TOKEN", domain="www.epicgames.com") \
            or client.cookies.get("XSRF-TOKEN")
    except Exception:
        xsrf = None
    if xsrf:
        h["x-xsrf-token"] = xsrf
    if with_json:
        h["content-type"] = "application/json"
    return h


# ── captcha: Talon-wrapped hCaptcha ───────────────────────────────────────────
def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def phaser(s, page, talon_session, events):
    """Fire-and-forget SDK telemetry (/v1/phaser/batch).

    One item per event in this batch, each carrying the **cumulative** timing list for
    the whole session; `sdk_init` carries no session (it fires before /v1/init answers).
    Silence here is a free tell, so send it."""
    try:
        timing = getattr(s, "_phaser_timing", None)
        if timing is None:
            timing = []
            s._phaser_timing = timing
        now = time.time()
        last = float(getattr(s, "_phaser_last", 0.0) or 0.0)
        for i, e in enumerate(events):
            # a few hundred ms apart, just before now, never earlier than the last event
            t = min(max(last + random.uniform(0.005, 0.4), now - (len(events) - 1 - i) * 0.2), now)
            last = t
            timing.append({"event": e, "timestamp": _iso(t)})
        s._phaser_last = last
        batch = []
        for e in events:
            item = {"event": e}
            if e != "sdk_init":
                item["session"] = talon_session
            item["timing"] = list(timing)
            item["errors"] = []
            batch.append(item)
        r = s.post(f"{TALON}/v1/phaser/batch", kind="fetch", page=page, json=batch, timeout=6)
        dbg(f"phaser {events} -> {r.status_code}")
    except Exception as e:
        dbg(f"phaser {events} failed (non-fatal): {str(e)[:80]}")


def talon_init(s, page):
    """POST talon /v1/init -> the session wrapper + the hCaptcha site_key."""
    d = None
    last_err = ""
    for attempt in range(2):
        try:
            r = s.post(f"{TALON}/v1/init", kind="fetch", page=page,
                       json={"flow_id": FLOW_ID, "url": register_url()}, timeout=10)
            rlog("POST", f"{TALON}/v1/init", r)
            d = r.json()
            break
        except Exception as e:
            last_err = str(e)[:140]
            dbg(f"talon init error ({attempt + 1}/2): {last_err}")
            if attempt == 0:
                time.sleep(0.05)
    else:
        return None, None, f"__NET__:{last_err[:120]}"
    if not isinstance(d, dict):
        return None, None, ""
    plan = (((d.get("session") or {}).get("plan")) or {}).get("h_captcha") or {}
    site_key = plan.get("site_key")
    rqdata = plan.get("data") or plan.get("rqdata") or plan.get("rqData") or ""
    dbg(f"talon init -> mode={((d.get('session') or {}).get('plan') or {}).get('mode')} "
        f"site_key={site_key} rqdata={'yes' if rqdata else 'no'}")
    return d, site_key, rqdata


def talon_execute(s, page, talon_session, xal=None):
    """POST talon /v1/init/execute -> h_captcha.data (the hCaptcha rqdata).

    Body mirrors talon_sdk.js: {session, xal, ewa, kid}. The returned rqdata is bound
    server-side to the fingerprint inside that xal, so the final blob must carry a
    matching xal built from the same XalSession."""
    body = {"session": talon_session}
    if xal:
        body.update({"xal": xal["xal"], "ewa": xal["ewa"], "kid": xal["kid"]})
    else:
        body["xal"] = ""
    for attempt in range(2):
        try:
            r = s.post(f"{TALON}/v1/init/execute", kind="fetch", page=page, json=body, timeout=10)
            rlog("POST", f"{TALON}/v1/init/execute", r)
            return ((r.json().get("h_captcha") or {}).get("data")) or ""
        except Exception as e:
            dbg(f"talon execute error ({attempt + 1}/2): {str(e)[:120]}")
            if attempt == 0:
                time.sleep(0.05)
    return ""


def build_captcha_blob(talon_session, hcaptcha_token, xal=None, resp_key=""):
    """The base64 `captcha` for the account POST: a Talon session + a raw hCaptcha
    token + the final-phase xal (XalSession.build("final")).

    resp_key is hCaptcha's response key (E0_…) the solver read off the solve;
    Epic verifies the token and key together, so it travels with the token."""
    wrapper = {
        "session_wrapper": {
            "session": talon_session.get("session"),
            "signature": talon_session.get("signature"),
        },
        "plan_results": {"h_captcha": {"value": hcaptcha_token, "resp_key": resp_key or ""}},
        "xal": xal["xal"] if xal else "",
        "ewa": xal["ewa"] if xal else "b",
        "kid": xal["kid"] if xal else "",
    }
    return base64.b64encode(json.dumps(wrapper, separators=(",", ":")).encode()).decode()


def _sec_ch_ua_brands():
    """The Sec-CH-UA brand list a real Chrome of CHROME_VERSION sends, so the browser
    that mints the token presents the same brands as these requests."""
    v = CHROME_VERSION
    return f'"Chromium";v="{v}", "Google Chrome";v="{v}", "Not=A?Brand";v="24"'


def solve_captcha(site_key, rqdata, proxy_url=None, ua=None):
    """Hand the captcha to solver/solver.py and wait for the token.

    Everything that binds the token is forwarded: the sitekey, the rqdata from
    talon /v1/init/execute (without it hCaptcha mints a token Epic rejects), the
    register URL (the origin the widget must believe it is on), this session's UA
    and the proxy — the token has to be minted on the IP that posts the account.
    Returns the solver result dict {token, user_agent, resp_key, solve_id}, or
    None. The token is submitted with that user_agent and resp_key."""
    if _solve_captcha is None:
        log("ERROR", f"solver/solver.py could not be imported: {_SOLVER_ERR[:140]}")
        return None
    if not rqdata:
        dbg("no rqdata for the solver — Epic will reject the token")
    dbg(f"solving (sitekey={str(site_key)[:8]}…, timeout={SOLVER_TIMEOUT}s)")

    try:
        res = _solve_captcha(
            sitekey=site_key,
            rqdata=rqdata or "",
            url=register_url(),             # where the widget is mounted
            proxy=proxy_url,
            ua=ua,
            timeout=SOLVER_TIMEOUT,
            hl=BROWSER_LANG.split(",")[0].split(";")[0].split("-")[0].strip() or "en",
        )
    except Exception as e:
        log("ERROR", f"solver call failed: {str(e)[:140]}")
        return None
    if res and res.get("token"):
        dbg(f"solver token len={len(res['token'])} ua={res.get('user_agent') or '?'} "
            f"resp_key={'yes' if res.get('resp_key') else 'no'}")
        return res
    dbg("solver returned no token")
    return None


_BLOCKED_GEOS = ("RU", "BY", "CN", "KP", "IR", "SY", "CU")
_CC_TZ_FALLBACK = {
    "US": "America/New_York", "CA": "America/Toronto", "GB": "Europe/London",
    "DE": "Europe/Berlin", "FR": "Europe/Paris", "NL": "Europe/Amsterdam",
    "ES": "Europe/Madrid", "IT": "Europe/Rome", "PL": "Europe/Warsaw",
    "BR": "America/Sao_Paulo", "MX": "America/Mexico_City", "AU": "Australia/Sydney",
    "JP": "Asia/Tokyo", "SG": "Asia/Singapore", "IN": "Asia/Kolkata",
}


def _geo_xal_opts(loc_json, fallback_country="US"):
    """Extract clean country code + XAL timezone/offset/locale from /id/api/location."""
    d = loc_json if isinstance(loc_json, dict) else {}
    raw_cc = str(d.get("country") or "").strip().upper()
    country = raw_cc if (len(raw_cc) == 2 and raw_cc.isalpha()) else fallback_country
    coords = d.get("coordinates") if isinstance(d.get("coordinates"), dict) else {}
    tz_zone = str(coords.get("time_zone") or _CC_TZ_FALLBACK.get(country) or "").strip() or None
    tz_offset = None
    if tz_zone:
        try:
            utcoff = datetime.now(ZoneInfo(tz_zone)).utcoffset()
            if utcoff is not None:
                tz_offset = -int(round(utcoff.total_seconds() / 60))
        except Exception:
            tz_zone = None
    locale = "en-US" if country == "US" else "en-GB"
    return country, tz_zone, tz_offset, locale


def get_captcha(s, page, proxy_url, email=None, sink=None, tz_zone=None, tz_offset=None, locale=None):
    """Full captcha step -> the base64 string for the account POST, or None.

    When `sink` is a dict, the NoneCap solve id behind the returned blob is left
    in sink["solve_id"], so the caller can report that solve's downstream verdict
    (accepted / rejected) to NoneCap once Epic answers."""
    talon_session, site_key, rqdata = talon_init(s, page)
    if isinstance(rqdata, str) and rqdata.startswith("__NET__:"):
        raise RuntimeError(f"bootstrap error: talon init {rqdata[8:]}")
    if not site_key:
        log("ERROR", "talon init gave no site_key")
        return None

    # xal: one XalSession per account; "execute" blob now, "final" blob after the solve
    if XalSession is None:
        log("ERROR", f"xal could not be imported: {_XAL_ERR[:140]}")
        return None
    # navigator.user_agent inside the xal, the UA header, the TLS profile and the
    # browser NoneCap solves with must all name the same Chrome. They are pinned
    # to one major (the curl_cffi TLS ceiling) — see UA_VERSION / _TLS_CEILING.
    ua = USER_AGENT
    xs = XalSession(register_url(), user_agent=ua, tz_zone=tz_zone, tz_offset=tz_offset, locale=locale)
    try:
        xal_exec = xs.build("execute")
        align_page_clock(s, xal_exec.get("nav_start"))
        dbg(f"xal(execute) len={len(xal_exec['xal'])} ts={xal_exec['timestamp']} "
            f"events_span={xal_exec.get('event_span_ms')}ms")
    except Exception as e:
        log("ERROR", f"xal build failed: {str(e)[:160]}")
        xs.close()
        return None

    # the rqdata lives in /v1/init/execute, not /v1/init
    rqdata = talon_execute(s, page, talon_session, xal_exec) or rqdata
    if not rqdata:
        xs.close()
        cooldown_proxy(proxy_url, 60)
        raise RuntimeError("bootstrap error: talon execute empty rqdata")

    # Emit telemetry cleanly in one batch without sharing `s` across concurrent threads.
    phaser(s, page, talon_session,
           ["sdk_init", "sdk_init_complete", "challenge_ready", "sdk_execute", "challenge_execute"])

    def finish(result):
        phaser(s, page, talon_session, ["challenge_complete"])
        try:
            xal_fin = xs.build("final")
            dbg(f"xal(final) len={len(xal_fin['xal'])} ts={xal_fin['timestamp']}")
        except Exception as e:
            log("ERROR", f"xal(final) build failed: {str(e)[:160]}")
            xal_fin = None
        finally:
            xs.close()
        if sink is not None:
            sink["solve_id"] = result.get("solve_id")
        # Submit the token with its own resp_key (NoneCap docs). Its user_agent
        # is held equal to our session UA by the solver's UA guard, so the UA
        # this account POST already sends is the one the token was solved with.
        return build_captcha_blob(talon_session, result["token"], xal_fin,
                                  resp_key=result.get("resp_key"))

    # everything above is prep; the captcha request goes out now, so announce it here
    # and time the real solve
    step(email, "captcha detected")
    _t0 = time.time()
    result = solve_captcha(site_key, rqdata, proxy_url, ua)
    if not result:
        xs.close()
        serr = str(_solver_last_error() or "").lower()
        if any(k in serr for k in ("proxy", "timeout", "network")):
            cooldown_proxy(proxy_url, 180)
            raise RuntimeError(f"bootstrap error: solver {serr}")
        return None
    step(email, f"captcha solved successfully in {time.time() - _t0:.1f}s")
    return finish(result)


# ── generators ────────────────────────────────────────────────────────────────
_FIRST = ["harsh", "alex", "sam", "john", "mike", "chris", "ryan", "jack"]
_LAST  = ["singh", "smith", "jones", "brown", "lee", "khan", "patel", "wells"]


def gen_password(n=14):
    while True:
        pw = "".join(random.choices(string.ascii_letters, k=n - 4))
        pw += random.choice("!@#$%^&*") + random.choice(string.digits)
        pw += random.choice(string.ascii_uppercase) + random.choice(string.ascii_lowercase)
        if any(c.isdigit() for c in pw) and any(c.isupper() for c in pw):
            return pw


def gen_display(seed=None):
    """A long, high-entropy Epic display name. Epic caps them at 16 chars and enforces
    global uniqueness, so this fills the whole budget with a short name prefix +
    random letters/digits; the account POST still retries on the rare collision."""
    base = "".join(ch for ch in str(seed or random.choice(_FIRST)) if ch.isalnum())[:4]
    if not base:
        base = random.choice(_FIRST)[:4]
    tail = "".join(random.choices(string.ascii_lowercase + string.digits, k=16 - len(base)))
    return (base + tail)[:16]


def rand_adult_dob():
    return f"{random.randint(1988, 2003)}-{random.randint(1, 12):02d}-{random.randint(1, 28):02d}"


# ── mailboxes: shared ─────────────────────────────────────────────────────────
def _extract_epic_code(*parts):
    """The 6-digit verification code out of an Epic mail. HTML mails carry a <style>
    block full of 6-digit colour values (595959, 333333, …) that a naive 6-digit match
    grabs by mistake — the code_invalid cause — so strip style/script/tags first, then
    take the 6-digit that sits just after the 'code' wording."""
    blob = " ".join(p or "" for p in parts)
    blob = re.sub(r"(?is)<style.*?</style>", " ", blob)
    blob = re.sub(r"(?is)<script.*?</script>", " ", blob)
    blob = re.sub(r"<[^>]+>", " ", blob)
    blob = re.sub(r"&[a-z]+;", " ", blob)
    m = re.search(r"code[^0-9]{0,40}(?<!\d)(\d{6})(?!\d)", blob, re.I)
    if m:
        return m.group(1)
    six = re.findall(r"(?<!\d)(\d{6})(?!\d)", blob)
    if six:
        return six[0]
    loose = re.findall(r"(?<!\d)(\d{5,8})(?!\d)", blob)
    return loose[0] if loose else None


def imap_settings(mail):
    """Which IMAP host this mailbox lives on: the mailcow one for a mailbox we made,
    the mails.json one for a custom-domain mails.txt line."""
    return MC_IMAP if mail.get("_mailcow") else MAILS_IMAP


# ── mailboxes: Microsoft Graph (hotmail / outlook) ───────────────────────────
def graph_access_token(client_id, refresh_token):
    """Microsoft refresh token -> Graph access token. Tries the .default scope, then
    the delegated Mail.Read scope consumer accounts need (.default answers
    AADSTS90023 for them). None if the mailbox is dead / the token was revoked."""
    for scope in ("https://graph.microsoft.com/.default",
                  "https://graph.microsoft.com/Mail.Read offline_access"):
        try:
            r = http.post(
                "https://login.microsoftonline.com/common/oauth2/v2.0/token",
                data={"client_id": client_id, "grant_type": "refresh_token",
                      "refresh_token": refresh_token, "scope": scope}, timeout=30)
            if r.status_code == 200 and r.json().get("access_token"):
                return r.json()["access_token"]
        except Exception:
            continue
    return None


def _received_at(m):
    raw = (m.get("receivedDateTime") or "").replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(raw).timestamp()
    except Exception:
        return 0.0


def graph_messages(access_token, top=15):
    try:
        r = http.get(
            "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages"
            f"?$top={int(top)}&$orderby=receivedDateTime desc"
            "&$select=subject,body,bodyPreview,from,receivedDateTime",
            headers={"Authorization": f"Bearer {access_token}"}, timeout=30)
        if r.status_code != 200:
            return []
        return r.json().get("value", []) or []
    except Exception:
        return []


def _graph_code(client_id, email, refresh, max_wait, since, skip_codes=None, warn_on_timeout=True):
    at = graph_access_token(client_id, refresh)
    if not at:
        log("ERROR", f"graph token dead [{email}]")
        return None
    skip = {str(c).strip() for c in (skip_codes or ()) if c}
    deadline = time.time() + max_wait
    check = 0
    while True:
        check += 1
        for m in graph_messages(at, 15):
            frm = (m.get("from", {}).get("emailAddress", {}).get("address", "") or "").lower()
            subj = (m.get("subject") or "").lower()
            if "epic" not in frm and "epic" not in subj:
                continue
            if since and _received_at(m) < (since - 20):
                continue
            code = _extract_epic_code(m.get("subject"), m.get("bodyPreview"),
                                      (m.get("body") or {}).get("content"))
            if code and code not in skip:
                return code
        left = deadline - time.time()
        if left <= 0:
            break
        dbg(f"graph: no code yet [{email}] (check #{check}, every {OTP_POLL}s)")
        time.sleep(min(OTP_POLL, left))
    if warn_on_timeout:
        log("WARNING", f"no epic code mail [{email}] after {check} checks")
    return None


def _graph_promo_link(access_token):
    """The newest promos.discord.gg link in the inbox, or None. The mail is from
    help@acct.epicgames.com, subject 'DISCORD NITRO: GET ONE MONTH ON US' — but match
    on the link, not the sender, so a wording change does not break it."""
    for m in graph_messages(access_token, 25):
        body = (m.get("body") or {}).get("content", "") or m.get("bodyPreview", "") or ""
        hit = PROMO_RE.search(body.replace("&amp;", "&"))
        if hit:
            return hit.group(0)
    return None


# ── mailboxes: IMAP (custom domain + mailcow) ────────────────────────────────
def _imap_open(cfg, addr, password):
    """A logged-in IMAP connection, or None."""
    if not cfg.get("server"):
        return None
    try:
        if cfg.get("ssl", True):
            m = imaplib.IMAP4_SSL(cfg["server"], int(cfg["port"]))
        else:
            m = imaplib.IMAP4(cfg["server"], int(cfg["port"]))
            try:
                m.starttls()
            except Exception:
                pass
        m.login(addr, password)
        return m
    except Exception as e:
        dbg(f"imap login failed [{addr}]: {str(e)[:120]}")
        return None


def _imap_hdr(raw):
    try:
        return str(_make_header(_decode_header(raw or "")))
    except Exception:
        return str(raw or "")


def _imap_body(msg):
    """Every text/plain + text/html part of a message, flattened."""
    out = []
    try:
        parts = msg.walk() if msg.is_multipart() else [msg]
    except Exception:
        return ""
    for part in parts:
        try:
            if part.get_content_type() not in ("text/plain", "text/html"):
                continue
            raw = part.get_payload(decode=True)
            if raw is None:
                continue
            out.append(raw.decode(part.get_content_charset() or "utf-8", errors="ignore"))
        except Exception:
            continue
    return " ".join(out)


def _imap_when(msg):
    try:
        return _parsedate(msg.get("Date")).timestamp()
    except Exception:
        return 0.0


def imap_messages(cfg, addr, password, limit=15):
    """The newest `limit` messages of each configured folder, newest first: a list of
    {"from","subject","body","at"}. [] on any failure."""
    m = _imap_open(cfg, addr, password)
    if m is None:
        return []
    out = []
    try:
        for folder in (cfg.get("folders") or ["INBOX"]):
            try:
                typ, _ = m.select(f'"{folder}"', readonly=True)
                if typ != "OK":
                    continue
                typ, data = m.search(None, "ALL")
                if typ != "OK" or not data or not data[0]:
                    continue
                ids = data[0].split()
            except Exception:
                continue
            for i in reversed(ids[-max(1, int(limit)):]):
                try:
                    typ, md = m.fetch(i, "(RFC822)")
                    if typ != "OK" or not md or not md[0]:
                        continue
                    msg = _email_mod.message_from_bytes(md[0][1])
                except Exception:
                    continue
                out.append({"from": _imap_hdr(msg.get("From")),
                            "subject": _imap_hdr(msg.get("Subject")),
                            "body": _imap_body(msg), "at": _imap_when(msg)})
    finally:
        try:
            m.logout()
        except Exception:
            pass
    out.sort(key=lambda x: x.get("at") or 0, reverse=True)
    return out


def _imap_code(cfg, addr, password, max_wait, since, skip_codes=None, warn_on_timeout=True):
    """Poll the mailbox over IMAP for the Epic verification code: check right away,
    then every OTP_POLL seconds until max_wait is up."""
    skip = {str(c).strip() for c in (skip_codes or ()) if c}
    deadline = time.time() + max_wait
    check = 0
    while True:
        check += 1
        for msg in imap_messages(cfg, addr, password, 15):
            frm, subj = msg["from"].lower(), msg["subject"].lower()
            if "epic" not in frm and "epic" not in subj:
                continue
            if since and (msg.get("at") or 0) and msg["at"] < (since - 120):
                continue
            code = _extract_epic_code(msg["subject"], msg["body"])
            if code and code not in skip:
                return code
        left = deadline - time.time()
        if left <= 0:
            break
        dbg(f"imap: no code yet [{addr}] (check #{check}, every {OTP_POLL}s, {int(left)}s left)")
        time.sleep(min(OTP_POLL, left))
    if warn_on_timeout:
        log("WARNING", f"no epic code mail [{addr}] after {check} imap checks")
    return None


def _imap_promo_link(cfg, addr, password):
    for msg in imap_messages(cfg, addr, password, 30):
        hit = PROMO_RE.search((msg["subject"] + " " + msg["body"]).replace("&amp;", "&"))
        if hit:
            return hit.group(0)
    return None


# ── mailboxes: mailcow (a mailbox per account, over its API) ─────────────────
_mc_lock      = Lock()
_mc_remaining = [0]        # accounts still to generate in mailcow mode


def mailcow_config_error():
    """A one-line reason mailcow mode cannot run, or None if it is configured."""
    if not MC_DOMAINS:
        return "mailcow.domains missing in mails.json (your mailcow domain, e.g. \"example.com\")"
    if not MC_API_KEY:
        return "mailcow.api_key missing in mails.json (a Read-Write API key)"
    if not MC_IMAP["server"]:
        return ("mailcow.imap_server missing in mails.json (your mailcow host — "
                "it serves both the API and IMAP)")
    return None


# curl_cffi impersonates Chrome on every call, and Chrome's navigation profile
# carries Sec-Fetch-Dest: document. mailcow's API refuses an API key on a request
# that looks like a top-level browser navigation — its guard against a logged-in
# admin being lured to an /api/v1/ URL — and answers 403 with an empty body, which
# is exactly what "mailbox create failed -> 403" was. The mailcow UI's own calls
# are XHR, so these say so and the key is accepted again.
MC_HEADERS = {
    "X-API-Key": MC_API_KEY,
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}


def _mailcow_http_error(r):
    """A 401/403 from mailcow carries no message of its own — 403 in particular
    comes back with an empty body, which told us nothing. Both mean the key was
    turned away rather than the request being wrong, so say what to change."""
    code = r.status_code
    body = (r.text or "").strip()[:150]
    if code == 401:
        return ("401 — mailcow does not recognise mailcow.api_key "
                "(Configuration -> Access -> API)")
    if code == 403:
        return ("403 — mailcow refused the key: check it is Active, has "
                "Read-Write access and allows this machine's IP "
                "(Configuration -> Access -> API)")
    return f"{code} {body}" if body else str(code)


def _mailcow(path, payload, timeout=30):
    """POST to the mailcow API. -> (ok, detail). mailcow answers 200 with a list of
    {"type":"success"|"danger","msg":…}, so a 200 alone does not mean it worked."""
    url = f"https://{MC_API_HOST}/api/v1/{path.lstrip('/')}"
    try:
        r = http.post(url, headers=MC_HEADERS, json=payload,
                      timeout=timeout, verify=MC_VERIFY_TLS)
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:120]}"
    if r.status_code != 200:
        return False, _mailcow_http_error(r)
    try:
        body = r.json()
    except Exception:
        return True, (r.text or "")[:150]
    for it in (body if isinstance(body, list) else [body]):
        if isinstance(it, dict) and str(it.get("type", "")).lower() in ("danger", "error", "warning"):
            return False, str(it.get("msg"))[:200]
    return True, ""


def _mailcow_get(path, timeout=30):
    url = f"https://{MC_API_HOST}/api/v1/{path.lstrip('/')}"
    try:
        r = http.get(url, headers=MC_HEADERS, timeout=timeout,
                     verify=MC_VERIFY_TLS)
        if r.status_code != 200:
            dbg(f"mailcow GET {path} -> {_mailcow_http_error(r)}")
            return None
        return r.json()
    except Exception as e:
        dbg(f"mailcow GET {path} failed: {str(e)[:120]}")
        return None


def domain_limits(domain):
    """What this domain currently allows: (used_mailboxes, max_mailboxes, quota_mb),
    any of them None when mailcow does not say."""
    d = _mailcow_get(f"get/domain/{domain}")
    if isinstance(d, list):
        d = d[0] if d else None
    if not isinstance(d, dict):
        return None, None, None

    def _int(*keys):
        for k in keys:
            v = d.get(k)
            if v is not None and str(v).strip() != "":
                try:
                    return int(float(v))
                except Exception:
                    pass
        return None

    return (_int("mboxes_in_domain", "mboxes_used", "mailboxes_in_domain"),
            _int("mailboxes", "max_num_mboxes_for_domain"),
            _int("max_quota_for_domain", "quota", "maxquota"))


def raise_domain_limits(domain):
    """Lift this domain's mailbox-count and quota caps so a long run is never stopped
    by mailcow's own limits. Best effort — a failure only warns."""
    used, maxboxes, _ = domain_limits(domain)
    if maxboxes is not None and maxboxes >= MC_MAX_BOXES and (used is None or used < maxboxes):
        dbg(f"mailcow: [{domain}] already allows {maxboxes} mailboxes — nothing to raise")
        return True
    payload = {"items": [domain], "attr": {
        "mailboxes": str(MC_MAX_BOXES),
        "aliases": str(MC_MAX_BOXES),
        # per-mailbox ceilings. defquota MUST be >= 1: mailcow answers "defquota_empty"
        # for 0 and rejects the whole edit. maxquota >= defquota, and >= the quota of
        # any existing mailbox on the domain, or mailcow refuses.
        "defquota": str(MC_DEF_QUOTA),
        "maxquota": str(MC_MAX_QUOTA),
        "quota": "0",          # total domain quota, 0 = unlimited
        "active": "1",
    }}
    ok, detail = _mailcow("edit/domain", payload)
    if ok:
        dbg(f"mailcow: lifted limits on [{domain}] -> up to {MC_MAX_BOXES} mailboxes")
    else:
        log("WARNING", f"mailcow: could not lift limits on [{domain}] -> {detail} "
                       f"(the API key may be read-only or lack domain write access)")
    return ok


def _raise_limits_bg():
    """Lift every domain's caps in the background, all at once, so the run starts
    immediately. Silent unless a domain is actually capped."""
    def one(dom):
        try:
            raise_domain_limits(dom)
        except Exception as e:
            dbg(f"mailcow: limit raise failed [{dom}]: {str(e)[:100]}")
    for d in MC_DOMAINS:
        Thread(target=one, args=(d,), daemon=True).start()


def create_mailcow_mailbox(domain=None, password=None, local=None):
    """Make one mailcow mailbox. -> (email, password) or (None, None). `password` is
    the Epic account password too, so the mailbox and the account share one credential."""
    err = mailcow_config_error()
    if err:
        log("ERROR", f"mailcow: {err}")
        return None, None
    domain = (domain or random.choice(MC_DOMAINS)).lstrip("@").lstrip(".")
    local = local or "".join(random.choices(string.ascii_lowercase + string.digits,
                                            k=MC_LOCAL_LEN))
    password = password or gen_password()
    # quota 0 is mailcow's "unlimited". Send it explicitly: leaving the field out makes
    # mailcow apply the domain's default quota, which is a limit we do not want.
    ok, detail = _mailcow("add/mailbox",
                          {"local_part": local, "domain": domain, "password": password,
                           "password2": password, "name": local, "active": 1,
                           "quota": MC_QUOTA})
    if not ok:
        low = (detail or "").lower()
        if ("max" in low and ("mailbox" in low or "quota" in low)) or "exceed" in low \
                or "limit" in low or "reached" in low:
            log("ERROR", f"mailcow: domain [{domain}] is at its limit -> {detail}")
            log("NOTE", "set mailcow.raise_domain_limits true in mails.json to lift "
                        "the mailbox-count / quota caps automatically")
        else:
            log("ERROR", f"mailcow: mailbox create failed [{local}@{domain}] -> {detail}")
        return None, None
    addr = f"{local}@{domain}"
    dbg(f"mailcow mailbox created [{addr}] pw={password}")
    return addr, password


def delete_mailcow_mailbox(addr):
    """Remove a mailbox again (mailcow.delete_after). Never raises."""
    if not addr or mailcow_config_error():
        return False
    ok, detail = _mailcow("delete/mailbox", [addr])
    if not ok:
        dbg(f"mailcow mailbox delete failed [{addr}]: {detail}")
    return ok


def gen_mailcow_mail():
    """One freshly created mailbox as a mail dict, shaped like the mails.txt ones."""
    addr, pw = create_mailcow_mailbox()
    if not addr:
        return None
    return {"email": addr, "password": pw, "refresh": "", "client_id": "",
            "_line": None, "_imap": True, "_mailcow": True}


# ── mailboxes: draxon (Draxon Mail API, ported from old promo gen) ──────────
_draxon_remaining = [0]
_draxon_consec_fails = [0]
_draxon_pool = []
_draxon_inflight = [0]
_draxon_prefetch_cap = [0]
_draxon_stop = [False]


def gen_draxon_mail(retries=6):
    """Create one Draxon Mail mailbox as a mail dict. Retries transient errors."""
    last_err = None
    backoffs = (2, 4, 8, 12, 15)
    for attempt in range(1, retries + 1):
        try:
            mb = _draxon_create_mailbox(api_key=DRAXON_API_KEY, impersonate=IMPERSONATE)
            addr = mb["address"]
            is_priv = bool(mb.get("is_private"))
            dbg(f"draxon mailbox created [{addr}] private={is_priv}")
            return {
                "email": addr,
                "password": "",
                "refresh": "",
                "client_id": "",
                "_line": None,
                "_draxon": True,
                "_draxon_private": is_priv,
            }
        except Exception as e:
            last_err = str(e)[:140]
            if attempt < retries:
                time.sleep(backoffs[min(attempt - 1, len(backoffs) - 1)])
    log("WARNING", f"draxon: mailbox create failed after {retries} tries -> {last_err}")
    return None


# ── mailboxes: novamail (https://mailapi.vexoo.cc/) ─────────────────────────
_novamail_remaining = [0]
_novamail_consec_fails = [0]
_novamail_pool = []
_novamail_inflight = [0]
_novamail_stop = [False]
_novamail_active_domains = []


def novamail_config_error():
    if not NOVAMAIL_API_KEY:
        return "novamail.api_key missing in mails.json (set your gx_... Bearer key or NOVAMAIL_KEY env var)"
    return None


def _novamail_pick_domain():
    pool = NOVAMAIL_DOMAINS or _novamail_active_domains
    if not pool:
        doms = _novamail_fetch_domains(
            api_key=NOVAMAIL_API_KEY,
            base_url=NOVAMAIL_BASE_URL,
            impersonate=IMPERSONATE,
        )
        _novamail_active_domains[:] = doms
        pool = doms
    return random.choice(pool)


def gen_novamail_batch(count=1, retries=4):
    """Create `count` NovaMail mailboxes (prefers POST /v1/inbox/bulk). Returns list of mail dicts."""
    count = max(1, int(count))
    last_err = None
    backoffs = (2, 4, 8, 12)
    for attempt in range(1, retries + 1):
        try:
            dom = _novamail_pick_domain()
            if count == 1 and not NOVAMAIL_PREFIX:
                try:
                    items = _novamail_create_bulk(
                        api_key=NOVAMAIL_API_KEY,
                        count=1,
                        domain=dom,
                        base_url=NOVAMAIL_BASE_URL,
                        impersonate=IMPERSONATE,
                    )
                except _NovaMailError as exc:
                    if exc.status in (400, 403, 404):
                        mb = _novamail_create_mailbox(
                            api_key=NOVAMAIL_API_KEY,
                            domain=dom,
                            base_url=NOVAMAIL_BASE_URL,
                            impersonate=IMPERSONATE,
                        )
                        items = [mb]
                    else:
                        raise
            else:
                items = _novamail_create_bulk(
                    api_key=NOVAMAIL_API_KEY,
                    count=count,
                    domain=dom,
                    prefix=NOVAMAIL_PREFIX or None,
                    base_url=NOVAMAIL_BASE_URL,
                    impersonate=IMPERSONATE,
                )
            out = []
            for mb in items:
                addr = mb["email"]
                pw = mb["password"]
                out.append({
                    "email": addr,
                    "password": "",
                    "refresh": "",
                    "client_id": "",
                    "_line": None,
                    "_novamail": True,
                    "_novamail_pw": pw,
                })
            if out:
                dbg(f"novamail created {len(out)} mailbox(es) on [{dom}]")
                return out
        except _NovaMailError as e:
            last_err = str(e)[:140]
            if e.status == 401:
                log("ERROR", f"novamail auth failed -> {last_err}")
                return []
            if attempt < retries:
                time.sleep(backoffs[min(attempt - 1, len(backoffs) - 1)])
        except Exception as e:
            last_err = str(e)[:140]
            if attempt < retries:
                time.sleep(backoffs[min(attempt - 1, len(backoffs) - 1)])
    log("WARNING", f"novamail: mailbox create failed after {retries} tries -> {last_err}")
    return []


# ── mailboxes: fmail (https://fmail.bd/api/v1) ─────────────────────────────
_fmail_remaining = [0]
_fmail_consec_fails = [0]
_fmail_pool = []
_fmail_inflight = [0]
_fmail_prefetch_cap = [0]
_fmail_stop = [False]


def _fmail_pick_proxy():
    if USE_PROXY and _proxies:
        return random.choice(_proxies)
    return None


def gen_fmail_mail(retries=4):
    """Create one Fmail disposable mailbox as a mail dict."""
    last_err = None
    backoffs = (2, 4, 8, 12)
    proxy_fn = _fmail_pick_proxy if (USE_PROXY and _proxies) else None
    for attempt in range(1, retries + 1):
        try:
            localpart = None
            if FMAIL_PREFIX:
                suffix = "".join(random.choices(string.ascii_lowercase + string.digits, k=8))
                localpart = f"{FMAIL_PREFIX}{suffix}"
            mb = _fmail_create_mailbox(
                api_key=FMAIL_API_KEY,
                localpart=localpart,
                base_url=FMAIL_BASE_URL,
                impersonate=IMPERSONATE,
                proxy=_fmail_pick_proxy(),
                proxy_fn=proxy_fn,
            )
            addr = mb["address"]
            dbg(f"fmail mailbox created [{addr}]")
            return {
                "email": addr,
                "password": "",
                "refresh": "",
                "client_id": "",
                "_line": None,
                "_fmail": True,
            }
        except Exception as e:
            last_err = str(e)[:140]
            if attempt < retries:
                time.sleep(backoffs[min(attempt - 1, len(backoffs) - 1)])
    log("WARNING", f"fmail: mailbox create failed after {retries} tries -> {last_err}")
    return None


# ── mailboxes: dispatch ───────────────────────────────────────────────────────
def mail_code(mail, max_wait=CODE_WAIT, since=None, skip_codes=None, warn_on_timeout=True):
    """The Epic verify code, read whichever way this mailbox allows: NovaMail, Draxon Mail,
    Fmail, IMAP for our own domains / mailcow, or Microsoft Graph for a hotmail line."""
    email = mail["email"]
    if mail.get("_fmail"):
        code = _fmail_wait_otp(
            email,
            api_key=FMAIL_API_KEY,
            timeout_sec=max_wait,
            poll_sec=OTP_POLL,
            since=since,
            skip_codes=skip_codes,
            base_url=FMAIL_BASE_URL,
            impersonate=IMPERSONATE,
            proxy_fn=_fmail_pick_proxy if (USE_PROXY and _proxies) else None,
        )
        if not code and warn_on_timeout:
            log("WARNING", f"otp timeout on fmail --> [{mask_email(email)}] ({max_wait}s)")
        return code
    if mail.get("_novamail"):
        code = _novamail_wait_otp(
            email,
            mail.get("_novamail_pw", ""),
            api_key=NOVAMAIL_API_KEY,
            timeout_sec=max_wait,
            poll_sec=OTP_POLL,
            since=since,
            skip_codes=skip_codes,
            base_url=NOVAMAIL_BASE_URL,
            impersonate=IMPERSONATE,
        )
        if not code and warn_on_timeout:
            log("WARNING", f"otp timeout on novamail --> [{mask_email(email)}] ({max_wait}s)")
        return code
    if mail.get("_draxon"):
        code = _draxon_wait_otp(
            email,
            is_private=bool(mail.get("_draxon_private")),
            api_key=DRAXON_API_KEY,
            timeout_sec=max_wait,
            impersonate=IMPERSONATE,
            skip_codes=skip_codes,
        )
        if not code and warn_on_timeout:
            log("WARNING", f"otp timeout on draxon --> [{mask_email(email)}] ({max_wait}s)")
        return code
    if mail.get("_imap") and mail.get("password"):
        return _imap_code(imap_settings(mail), email, mail["password"], max_wait, since,
                          skip_codes=skip_codes, warn_on_timeout=warn_on_timeout)
    if mail.get("refresh"):
        return _graph_code(mail.get("client_id") or GRAPH_CLIENT_ID, email,
                           mail["refresh"], max_wait, since,
                           skip_codes=skip_codes, warn_on_timeout=warn_on_timeout)
    log("ERROR", f"no way to read mailbox --> [{mask_email(email)}] (missing token / imap config)")
    return None


def mail_promo_link(mail):
    """The Discord promo link in this mailbox right now, or None."""
    email = mail["email"]
    if mail.get("_fmail"):
        try:
            return _fmail_check_promo(
                email,
                api_key=FMAIL_API_KEY,
                base_url=FMAIL_BASE_URL,
                impersonate=IMPERSONATE,
                proxy=_fmail_pick_proxy(),
                proxy_fn=_fmail_pick_proxy if (USE_PROXY and _proxies) else None,
            )
        except Exception as e:
            dbg(f"fmail promo check error [{email}]: {str(e)[:100]}")
            return None
    if mail.get("_novamail"):
        try:
            return _novamail_check_promo(
                email,
                mail.get("_novamail_pw", ""),
                api_key=NOVAMAIL_API_KEY,
                base_url=NOVAMAIL_BASE_URL,
                impersonate=IMPERSONATE,
            )
        except Exception as e:
            dbg(f"novamail promo check error [{email}]: {str(e)[:100]}")
            return None
    if mail.get("_draxon"):
        try:
            return _draxon_check_promo(
                email,
                is_private=bool(mail.get("_draxon_private")),
                api_key=DRAXON_API_KEY,
                impersonate=IMPERSONATE,
            )
        except Exception as e:
            dbg(f"draxon promo check error [{email}]: {str(e)[:100]}")
            return None
    if mail.get("_imap") and mail.get("password"):
        return _imap_promo_link(imap_settings(mail), email, mail["password"])
    if mail.get("refresh"):
        at = graph_access_token(mail.get("client_id") or GRAPH_CLIENT_ID, mail["refresh"])
        if not at:
            dbg(f"graph token failed [{email}] — mailbox dead / token revoked")
            return None
        return _graph_promo_link(at)
    return None


def account_password(mail):
    """The password the Epic account is created with. For a mailbox of our own that is
    the mailbox password itself, so one credential opens both the account and the
    inbox; a hotmail line gets a fresh random one."""
    if mail.get("_imap") and mail.get("password"):
        return mail["password"]
    return gen_password()


# ── output files ──────────────────────────────────────────────────────────────
_write_lock = Lock()


def _append(path, line):
    with _write_lock:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception as e:
            dbg(f"could not append {os.path.basename(path)}: {str(e)[:80]}")


def save_created(email, password):
    """created.txt — written the moment Epic creates the account, verified or not."""
    _append(CREATED_FILE, f"{email}:{password}")


def save_verified(email, password, session):
    """verified.txt — the code is verified and the account is logged in: the login
    material and every cookie the session holds, as one JSON field after the
    credentials so the line stays `email:password:…`."""
    _append(VERIFIED_FILE, f"{email}:{password}:"
                           + json.dumps(session, separators=(",", ":")))


def save_promo_claimed(email, password, link):
    """promo_claimed.txt — the account's Discord promo link, completed."""
    _append(CLAIMED_FILE, f"{email}:{password}:{link}")
    _append(PROMO_FILE, link)


def save_available_promo(mail, password):
    """available_promo.txt — verified, but the promo link is not in yet. Starts with
    `email:password` (that password opens an own-domain mailbox too); a hotmail line
    carries its refresh token and client id after it, a Draxon line carries
    `:draxon:public` or `:draxon:private`, and a NovaMail line carries
    `:novamail:<mailbox_password>`, which is what puller.py needs to read it."""
    line = f"{mail.get('email','')}:{password}"
    if mail.get("_novamail"):
        line += f":novamail:{mail.get('_novamail_pw', '')}"
    elif mail.get("_fmail"):
        line += ":fmail"
    elif mail.get("_draxon"):
        line += ":draxon:" + ("private" if mail.get("_draxon_private") else "public")
    elif mail.get("refresh"):
        line += f":{mail['refresh']}:{mail.get('client_id') or GRAPH_CLIENT_ID}"
    _append(AVAILABLE_FILE, line)


def save_failed(record, detail):
    _append(FAILED_FILE, f"{record}  # {detail}")


# ── signup flow ───────────────────────────────────────────────────────────────
_BACKGROUNDED = object()      # create_account returns this when the tail went to bg


def create_account(mail, proxy_url, announce=True):
    s = make_session(proxy_url)
    try:
        ok, res = _run_head(s, mail, proxy_url, announce=announce)
    except Exception as e:
        ok, res = False, str(e)[:150]
    if not ok:
        try:
            s.close()
        except Exception:
            pass
        return False, res          # res is the failure detail
    ctx = res
    if FAST_MODE:
        # captcha solved — run the tail (verify + claim) in the background so this
        # worker returns now and starts the next account. The tail closes `s`.
        _spawn_tail(ctx)
        return _BACKGROUNDED, None
    try:
        ok, res = _run_tail(ctx)
        cooldown_proxy(ctx.get("proxy_url"), 180)
        return ok, res
    finally:
        try:
            cur_s = ctx.get("s")
            if cur_s is not None:
                cur_s.close()
        except Exception:
            pass


def _run_head(s, mail, proxy_url, announce=True):
    """Bootstrap + captcha. On success returns (True, ctx) the moment the captcha is
    solved; _run_tail(ctx) then does the account POST + email verify + claim."""
    email    = mail["email"]
    password = account_password(mail)
    dob      = rand_adult_dob()
    first, last = random.choice(_FIRST), random.choice(_LAST)
    if announce:
        step(email, "creating account")
    dbg(f"start [{email}] proxy={proxy_url or 'direct'} pw={password} dob={dob}")

    # 1) bootstrap: load the register page at its REAL url (query included — it becomes
    #    the Referer of every API call and must equal the url talon /v1/init is told)
    try:
        page = s.get(register_url("/id/register/guided"), kind="navigate",
                     user_activation=True, timeout=12)
        rlog("GET", register_url("/id/register/guided"), page)
        if page.status_code == 429:
            cooldown_proxy(proxy_url, 300)
            return False, "bootstrap error: HTTP 429"
        if page.status_code == 407 or page.status_code >= 500:
            cooldown_proxy(proxy_url, 60)
            return False, f"bootstrap error: HTTP {page.status_code}"
    except Exception as e:
        cooldown_proxy(proxy_url, 60)
        return False, f"bootstrap error: {str(e)[:120]}"

    # the document normally sets XSRF-TOKEN; /id/api/csrf is only a fallback
    try:
        if not s.cookies.get("XSRF-TOKEN"):
            rlog("GET", f"{BASE}/id/api/csrf",
                 s.get(f"{BASE}/id/api/csrf", kind="fetch", page=page,
                       headers=api_headers(s, action=None), timeout=12))
    except Exception as e:
        dbg(f"csrf fallback failed: {str(e)[:80]}")

    # 1b) the SPA's own calls, in the capture's order. Cheap, and this is where
    #     EPIC_DEVICE / _epicSID / the age-gate state come from. `action=None`
    #     reproduces the first calls, which go out before the client metadata is
    #     known; `epic=False` is for the i18n loads, which keep the browser's own
    #     accept-language.
    throttled_head = [False]

    def quiet(method, url, action="register", epic=True, ref=None, retries=1, timeout=8, **kw):
        h = api_headers(s, action=action) if epic else None
        for qtry in range(1, retries + 1):
            try:
                r = s.request(method, url, kind="fetch", page=ref or page,
                              headers=h, timeout=timeout, **kw)
                rlog(method, url, r)
                if int(r.status_code) == 429:
                    throttled_head[0] = True
                return r
            except Exception as e:
                if qtry < retries:
                    time.sleep(0.3)
                    continue
                dbg(f"{method} {url.replace(BASE, '')} failed (non-fatal): {str(e)[:80]}")
        return None

    def analytics(event_type, action="register"):
        return

    rl = quiet("GET", f"{BASE}/id/api/location", action=None, retries=2, timeout=10)
    quiet("GET", f"{BASE}/id/api/authenticate", action="guided", retries=1, timeout=6)

    # the SPA now routes to /id/register by pushState (no new document): from here on
    # the Referer of every call is that URL, the same one talon /v1/init is told about
    page = register_url()
    quiet("GET", f"{BASE}/id/api/age-gate", retries=2, timeout=10)
    # the age-gate screen leaves the chosen birthday in a cookie; the real account POST
    # carries it and it has to agree with dateOfBirth in the body
    try:
        s.cookies.set("EPIC_DATE_OF_BIRTH", dob, "www.epicgames.com", secure=True)
    except Exception as e:
        dbg(f"EPIC_DATE_OF_BIRTH cookie not set: {str(e)[:80]}")

    # 2) country + timezone + local high-entropy display name
    country, tz_zone, tz_offset, locale = "US", None, None, "en-US"
    display = gen_display(first)
    try:
        if rl is not None and rl.status_code == 200:
            country, tz_zone, tz_offset, locale = _geo_xal_opts(rl.json(), country)
        if str(country).upper() in _BLOCKED_GEOS:
            cooldown_proxy(proxy_url, 300)
            return False, f"bootstrap error: blocked geo {country}"
    except Exception as e:
        dbg(f"location fallback: {str(e)[:80]}")
    country = country if (isinstance(country, str) and len(country) == 2) else "US"
    display = (display or gen_display(first))[:16]

    if throttled_head[0]:
        cooldown_proxy(proxy_url, 300)
        return False, "bootstrap error: HTTP 429"

    # 3) captcha (Talon). On disposable Draxon/NovaMail mailboxes use 1 attempt so a
    #    stalled solve immediately moves to a fresh proxy/session instead of hanging 2x longer.
    c_tries = 1 if MAIL_SOURCE in ("draxon", "novamail") else CAPTCHA_ATTEMPTS
    captcha = None
    cap_sink = {}
    for attempt in range(1, c_tries + 1):
        captcha = get_captcha(s, page, proxy_url, email, sink=cap_sink,
                              tz_zone=tz_zone, tz_offset=tz_offset, locale=locale)
        if captcha:
            break
        if attempt < c_tries:
            step(email, f"captcha failed — retry {attempt + 1}/{c_tries}")
    if not captcha:
        return False, "captcha unsolved" if c_tries == 1 else f"captcha unsolved ({c_tries} attempts)"

    body = {
        "country": country, "name": first, "lastName": last,
        "displayName": display, "email": email, "password": password,
        "rememberMe": True, "captcha": captcha,
        "createdForClientId": CLIENT_ID, "dateOfBirth": dob,
    }
    return True, {"s": s, "mail": mail, "proxy_url": proxy_url, "email": email,
                  "password": password, "dob": dob, "country": country,
                  "tz_zone": tz_zone, "tz_offset": tz_offset, "locale": locale,
                  "page": page, "body": body, "analytics": analytics,
                  "solve_id": cap_sink.get("solve_id")}


def _run_tail(ctx):
    s, mail, proxy_url = ctx["s"], ctx["mail"], ctx["proxy_url"]
    email, password, dob = ctx["email"], ctx["password"], ctx["dob"]
    country, page, body = ctx["country"], ctx["page"], ctx["body"]
    analytics = ctx["analytics"]      # closure from _run_head, bound to this s/page
    cur_solve_id = ctx.get("solve_id")   # NoneCap solve behind body["captcha"]

    def _swap_tail_proxy(cd_secs=90, refresh_country=True):
        nonlocal proxy_url, country
        if not USE_PROXY:
            return country
        cooldown_proxy(proxy_url, cd_secs)
        npx = next_proxy()
        if npx:
            release_proxy(proxy_url)
            proxy_url = npx
            ctx["proxy_url"] = npx
            if hasattr(s, "set_proxy"):
                s.set_proxy(npx)
            else:
                s._proxy = npx
            if refresh_country:
                try:
                    rl = s.get(f"{BASE}/id/api/location", kind="fetch", page=page,
                               headers=api_headers(s, action=None), timeout=10)
                    if rl.status_code == 200:
                        cc, tzz, tzo, loc = _geo_xal_opts(rl.json(), country)
                        if cc:
                            country = cc
                            ctx["country"] = cc
                            ctx["tz_zone"] = tzz
                            ctx["tz_offset"] = tzo
                            ctx["locale"] = loc
                except Exception:
                    pass
        return country

    def _post_net_retry(url, json_data, timeout, tries=5, rotate_on_net=True):
        last_exc = None
        delays = (0.15, 0.35, 0.7, 1.2)
        for t in range(1, tries + 1):
            try:
                kw = {"json": json_data} if json_data is not None else {}
                return s.post(url, kind="fetch", page=page,
                              headers=api_headers(s, with_json=(json_data is not None)),
                              timeout=timeout, **kw)
            except Exception as exc:
                last_exc = exc
                if t < tries:
                    dbg(f"tail post retry {t}/{tries - 1} [{email}]: {str(exc)[:90]}")
                    if rotate_on_net:
                        _swap_tail_proxy(60)
                    time.sleep(delays[min(t - 1, len(delays) - 1)])
        raise last_exc

    # 4) account POST #1 — expect 400 email_verification_required. Epic enforces a
    # globally-unique displayName, so under concurrency it can answer 409
    # duplicate_display_name; regenerate the name and retry a few times.
    verify_needed = False
    signup_at = time.time()
    ttry1 = 0
    dtry = 0
    ctry = 0
    vtry = 0

    def _refresh_tail_session():
        nonlocal s, proxy_url, country, password, dob, page, body, analytics, cur_solve_id
        for _cap_net in range(8):
            if USE_PROXY:
                cooldown_proxy(proxy_url, 240)
                npx = next_proxy()
                if npx:
                    release_proxy(proxy_url)
                    proxy_url = npx
                    ctx["proxy_url"] = npx
            try:
                if s is not None:
                    s.close()
            except Exception:
                pass
            s = make_session(proxy_url)
            ctx["s"] = s
            try:
                ok_h, res_h = _run_head(s, mail, proxy_url, announce=False)
            except Exception as _ce:
                ok_h, res_h = False, f"bootstrap error: {str(_ce)[:100]}"
            if ok_h:
                ctx.update(res_h)
                password = res_h["password"]
                dob = res_h["dob"]
                country = res_h["country"]
                page = res_h["page"]
                body = res_h["body"]
                analytics = res_h["analytics"]
                cur_solve_id = res_h.get("solve_id")
                return True
            dbg(f"tail fresh retry error ({_cap_net + 1}/8): {str(res_h)[:100]}")
            if not _is_network_failure(res_h):
                return False
        return False

    while True:
        try:
            signup_at = time.time()
            r = _post_net_retry(f"{BASE}/id/api/account", body, timeout=25, tries=3, rotate_on_net=False)
            code = int(r.status_code)
            txt = r.text or ""
            rlog("POST", f"{BASE}/id/api/account", r)
        except Exception as e:
            return False, f"account post error: {str(e)[:120]}"
        verify_needed = (code == 400 and "email_verification_required" in txt)
        # Epic's verdict on this exact token: moving past the captcha (200, or the
        # 400 that asks for email verification) means it accepted it;
        # captcha_invalid means it refused it. Tell NoneCap either way.
        if (verify_needed or code == 200) and cur_solve_id:
            _report_solve_async(cur_solve_id, "accepted")
            cur_solve_id = None
        elif "captcha_invalid" in txt and cur_solve_id:
            _report_solve_async(cur_solve_id, "rejected", f"epic [{code}] captcha_invalid")
            cur_solve_id = None
        if verify_needed:
            step(email, "account created")
        if code == 200:
            # created outright, without an email code (Epic does this for some flows)
            save_created(email, password)
            step(email, "account created")
            return True, f"created [{code}] pw={password} (no email code asked)"
        if verify_needed:
            break
        if code == 429:
            if ttry1 < 3:
                ttry1 += 1
                if ttry1 == 1:
                    dbg(f"account POST#1 throttled (429) — short same-IP retry 1/3 [{email}]")
                    time.sleep(0.8)
                    continue
                dbg(f"account POST#1 throttled (429) — fresh session & proxy {ttry1}/3 [{email}]")
                if _refresh_tail_session():
                    signup_at = time.time()
                    continue
            cooldown_proxy(proxy_url, 600)
        if "captcha_invalid" in txt and ctry < 2:
            ctry += 1
            step(email, f"captcha failed — retry {ctry + 1}/3")
            if _refresh_tail_session():
                signup_at = time.time()
                continue
        if "validation.required" in txt and vtry < 1:
            vtry += 1
            dbg(f"validation.required on POST#1 — retrying fresh session [{email}]: {txt[:180]}")
            if _refresh_tail_session():
                signup_at = time.time()
                continue
        if "duplicate_display_name" in txt and dtry + 1 < DISPLAY_ATTEMPTS:
            dtry += 1
            body["displayName"] = gen_display(body.get("name"))
            dbg(f"duplicate display name — retry {dtry + 1}/{DISPLAY_ATTEMPTS} "
                f"as {body['displayName']}")
            continue
        try:
            jd = json.loads(txt or "{}")
            err = jd.get("errorCode") or jd.get("message") or txt[:120]
            vf = jd.get("validationFailures")
            if vf:
                err = f"{err} ({str(vf)[:80]})"
        except Exception:
            err = txt[:120]
        return False, f"[{code}] {err}"

    # 5) email verify — poll in rounds and resend the OTP if it hasn't landed yet
    analytics("EMAIL_VERIFICATION_OPEN")

    def _resend_otp():
        for rtry in range(1, 5):
            for payload in (None, {"email": email}):
                try:
                    rr = _post_net_retry(f"{BASE}/id/api/email/verify/resend", payload, timeout=20, tries=3)
                    rlog("POST", f"{BASE}/id/api/email/verify/resend", rr, "resend otp")
                    rc = int(rr.status_code)
                    if rc == 429:
                        if rtry < 4:
                            dbg(f"otp resend throttled (429) — rotating proxy & retry {rtry}/3 [{email}]")
                            _swap_tail_proxy(480)
                            time.sleep(1.0)
                            break
                        cooldown_proxy(proxy_url, 480)
                        return False
                    if rc in (200, 202, 204):
                        return True
                    if payload is None and rc in (400, 415, 422):
                        continue
                    dbg(f"otp resend failed [{rc}] [{email}]: {(rr.text or '')[:120]}")
                    return False
                except Exception as e:
                    dbg(f"otp resend error [{email}]: {str(e)[:100]}")
                    return False
        return False

    rejected_codes = set()
    verified_ok = False
    deadline_all = time.time() + CODE_WAIT
    resends_left = OTP_RESENDS
    while True:
        rem = int(deadline_all - time.time())
        if rem <= 0:
            break
        slice_wait = min(OTP_ROUND_WAIT, rem) if resends_left > 0 else rem
        is_last_wait = (resends_left == 0 or rem <= slice_wait)
        acode = mail_code(
            mail,
            max_wait=slice_wait,
            since=signup_at,
            skip_codes=rejected_codes,
            warn_on_timeout=is_last_wait,
        )
        if not acode:
            if resends_left > 0 and time.time() < deadline_all - 5:
                resends_left -= 1
                attempt_no = OTP_RESENDS - resends_left
                step(email, f"otp not received — resending ({attempt_no}/{OTP_RESENDS})")
                _resend_otp()
                continue
            break

        step(email, "otp received", arrow=acode)
        code_rejected = False
        for vtry in range(1, 6):
            try:
                r = _post_net_retry(f"{BASE}/id/api/email/verify", {"verificationCode": acode}, timeout=20)
                rlog("POST", f"{BASE}/id/api/email/verify", r)
                if int(r.status_code) == 429:
                    if vtry < 5:
                        dbg(f"email verify throttled (429) — rotating proxy & retry {vtry}/4 [{email}]")
                        _swap_tail_proxy(480)
                        time.sleep(0.8)
                        continue
                    cooldown_proxy(proxy_url, 480)
                if r.status_code in (200, 204):
                    verified_ok = True
                    break
                if r.status_code == 400 and time.time() < deadline_all - 5:
                    dbg(f"verify rejected [{acode}] ({(r.text or '')[:100]}) — waiting for newer otp [{email}]")
                    rejected_codes.add(acode)
                    code_rejected = True
                    break
                return False, f"verify failed [{r.status_code}] {r.text[:120]}"
            except Exception as e:
                return False, f"verify error: {str(e)[:120]}"
        if verified_ok:
            break
        if code_rejected:
            continue
        break

    if not verified_ok:
        return False, "no email code"
    dbg("email verified")

    # 6) account POST #2 — no captcha, now verified. Same duplicate-display-name retry
    # as POST #1 (the name can still collide between the two posts).
    body2 = {k: v for k, v in body.items() if k != "captcha"}
    r = None
    ttry2 = 0
    dtry2 = 0
    while True:
        try:
            r = _post_net_retry(f"{BASE}/id/api/account", body2, timeout=25)
            code = int(r.status_code)
            rlog("POST", f"{BASE}/id/api/account", r, "account created")
        except Exception as e:
            return False, f"account post2 error: {str(e)[:120]}"
        if code in (200, 201, 204):
            break
        if code == 429:
            if ttry2 < 5:
                ttry2 += 1
                dbg(f"account POST#2 throttled (429) — rotating proxy & retry {ttry2}/5 [{email}]")
                _swap_tail_proxy(480)
                time.sleep(0.8)
                continue
            cooldown_proxy(proxy_url, 480)
        if "duplicate_display_name" in (r.text or "") and dtry2 + 1 < DISPLAY_ATTEMPTS:
            dtry2 += 1
            body2["displayName"] = gen_display(body2.get("name"))
            dbg(f"duplicate display name (POST#2) — retry {dtry2 + 1}/{DISPLAY_ATTEMPTS}")
            continue
        break
    if code not in (200, 201, 204):
        try:
            err = json.loads(r.text or "{}").get("errorCode") or r.text[:120]
        except Exception:
            err = r.text[:120]
        return False, f"[{code}] {err}"

    # the account exists from here on
    save_created(email, password)
    # drop the mail from input/mails.txt now, before the claim/promo steps. The later
    # consume_mail() is idempotent, so it will not double-write.
    consume_mail(mail, True, "created")

    # log in and keep the session: cookies + the tokens the store handed out. The code
    # was verified to get here, so this is the verified.txt line.
    session = session_tokens(s, page, email, swap_proxy=_swap_tail_proxy)
    save_verified(email, password, session)
    global verified_count
    with stats_lock:
        verified_count += 1
    step(email, "account verified successfully")

    claim = claim_offer(s, email, country, dob, swap_proxy=_swap_tail_proxy)
    if claim.get("owned"):
        claim_note = " | nitro OWNED"
        global promo_count
        with stats_lock:
            promo_count += 1
        step(email, "bought nitro subscription successfully",
             arrow=claim.get("transaction_id") or claim.get("offer_id"))
    else:
        reason = claim.get("error") or claim.get("status") or "no status"
        claim_note = f" | nitro FAILED ({reason})"
        # the account itself is fine, only the claim is not — so this is the one thing
        # worth printing here
        log("ERROR", f"nitro claim failed \x1b[38;5;99m-->{_RST} [{mask_email(email)}] · {_short_err(reason)}")

    # the Nitro claim makes Epic e-mail a promos.discord.gg link
    if not claim.get("owned"):
        # no claim, so no promo mail is coming — account stays in created.txt / verified.txt
        pass
    elif ONLY_CREATE:
        # don't wait for it — the mailbox line goes to available_promo.txt so puller.py
        # can sweep the link later
        save_available_promo(mail, password)
        claim_note += " | saved for puller"
    else:
        # reading the promo mail can take minutes, so run it in the background: this
        # worker is free at once and the tool stays open until every promo is in
        _spawn_promo(mail, password, proxy_url)
    return True, f"pw={password}{claim_note}"


def _clear_store_auth_skip(s):
    """Remove any EPIC_AUTH_SKIP_* marker cookie so Store performs real OAuth."""
    try:
        for ck in list(s.cookies._all()):
            if (getattr(ck, "name", "") or "").startswith("EPIC_AUTH_SKIP"):
                try:
                    if hasattr(s.cookies, "delete"):
                        s.cookies.delete(ck.name, getattr(ck, "domain", ""), getattr(ck, "path", "/"))
                    else:
                        s.cookies._c.jar.clear(ck.domain, ck.path, ck.name)
                except Exception:
                    pass
    except Exception:
        pass


def _has_cf_challenge(r):
    """True when Cloudflare answered with cf-mitigated: challenge."""
    hdrs = getattr(r, "headers", None) or {}
    return any(str(k).lower() == "cf-mitigated" for k in hdrs)


def _session_proxy(s):
    """Return the active proxy URL on either cloak_client.Client or ChromeSession."""
    px = getattr(s, "_proxy", None)
    if not px and hasattr(s, "get_proxy"):
        try:
            px = s.get_proxy()
        except Exception:
            px = None
    return px or None


def _store_curl_req(s, method, url, allow_redirects=True, headers=None, json=None,
                    timeout=15, impersonate="safari180"):
    """Run one Store request through curl_cffi with s's proxy and synced cookie jar."""
    cs = curl_requests.Session()
    try:
        for ck in s.cookies._all():
            cs.cookies.set(
                ck.name,
                ck.value,
                domain=getattr(ck, "domain", "") or "",
                path=getattr(ck, "path", "/") or "/",
            )
        px = _session_proxy(s)
        kw = dict(
            impersonate=impersonate,
            allow_redirects=allow_redirects,
            timeout=timeout,
        )
        if headers:
            kw["headers"] = headers
        if json is not None:
            kw["json"] = json
        if px:
            kw["proxy"] = px
        r = cs.request(method.upper(), url, **kw)
        for ck in cs.cookies.jar:
            s.cookies.set(ck.name, ck.value, ck.domain or "", ck.path or "/", bool(ck.secure))
        return r
    finally:
        try:
            cs.close()
        except Exception:
            pass


def _store_get_resilient(s, url, kind="navigate", page=None, referer=None,
                       user_activation=False, allow_redirects=True, timeout=15):
    """GET a Store URL on `s`, falling back across Safari/Chrome curl_cffi if CF 403s."""
    r = None
    try:
        r = s.get(url, kind=kind, page=page, referer=referer,
                  user_activation=user_activation, allow_redirects=allow_redirects,
                  timeout=timeout)
        if r.status_code != 403 and not _has_cf_challenge(r):
            return r
    except Exception:
        r = None
    for imp in ("safari180", "chrome154"):
        try:
            rc = _store_curl_req(
                s, "GET", url, allow_redirects=allow_redirects,
                headers={"referer": referer} if referer else None,
                timeout=timeout, impersonate=imp,
            )
            r = rc
            if rc.status_code != 403 and not _has_cf_challenge(rc):
                return rc
        except Exception:
            pass
    return r


def _ensure_store_csrf(s):
    """Ensure `egs-csrf` is populated on store.epicgames.com (via /favicon.ico fallback)."""
    try:
        if s.cookies.get("egs-csrf", domain="store.epicgames.com") or s.cookies.get("egs-csrf"):
            return True
    except Exception:
        pass
    r = _store_get_resilient(s, f"{STORE}/favicon.ico", kind="fetch",
                             referer=f"{STORE}/", timeout=10)
    if r is not None:
        rlog("GET", f"{STORE}/favicon.ico", r, "store csrf")
    try:
        return bool(s.cookies.get("egs-csrf", domain="store.epicgames.com") or s.cookies.get("egs-csrf"))
    except Exception:
        return False


def _step_store_oauth(s, return_path="/?lang=en-US"):
    """Walk store /auth/login -> www /id/api/login -> store /auth/callback so Store sets
    its real OAuth state cookie and exchanges `code=` cleanly. Returns extracted `code`."""
    _clear_store_auth_skip(s)
    url = (f"{STORE}/auth/login?returnPath={_quote(return_path, safe='')}"
           f"&lang=en-US&clientId={CLIENT_ID}&prompt=none")
    ref = f"{STORE}/"
    code = None
    for _ in range(8):
        if _host_of(url) == "store.epicgames.com":
            r = _store_get_resilient(s, url, kind="navigate", referer=ref,
                                     user_activation=True, allow_redirects=False, timeout=30)
            if r is None:
                break
        else:
            r = s.get(url, kind="navigate", referer=ref, user_activation=True,
                      allow_redirects=False, timeout=30)
        rlog("GET", url.split("?")[0], r, "store oauth hop")
        loc = _hdr_first(r.headers, "location")
        if not loc:
            break
        m = re.search(r"[?&]code=([^&]+)", loc)
        if m:
            code = m.group(1)
        nxt = _urljoin(url, loc)
        if r.status_code not in (301, 302, 303, 307, 308):
            break
        # stop right after /auth/callback sets the store auth cookies
        if url.startswith(f"{CALLBACK}"):
            break
        ref = url
        url = nxt
    return code


def session_tokens(s, page, email, swap_proxy=None):
    """Log the fresh account in and keep everything that session is worth.

    The creating POST answers with an empty body, so this replays what the register
    page does next:
      1. GET /id/api/redirect   -> {redirectUrl, authorizationCode, exchangeCode, sid}
      2. GET <host>/id/api/set-sid?sid=… on the four SSO domains (204 each)
      3. Walk store /auth/login -> /id/api/login?prompt=none -> store /auth/callback?code=…
         so store.epicgames.com holds its genuine OAuth state cookie and sets
         EPIC_AUTH_<client_id>, EPIC_BEARER_TOKEN, EPIC_SSO, egs-csrf, etc.
    Returns the dict that goes into verified.txt."""
    out = {"at": datetime.now(timezone.utc).isoformat()}

    # 1) sid (+ the authorization/exchange code fields, when Epic fills them)
    try:
        r = s.get(f"{BASE}/id/api/redirect?redirectUrl={_quote(REDIRECT, safe='')}",
                  kind="fetch", page=page, headers=api_headers(s), timeout=30)
        rlog("GET", f"{BASE}/id/api/redirect", r, "sso sid")
        d = r.json() or {}
        out["sid"] = d.get("sid")
        out["authorization_code"] = d.get("authorizationCode")
        out["exchange_code"] = d.get("exchangeCode")
    except Exception as e:
        dbg(f"redirect/sid failed: {str(e)[:80]}")

    # 2) cross-domain SSO fan-out
    if out.get("sid"):
        for host in SSO_HOSTS:
            try:
                r = s.get(f"{host}/id/api/set-sid?sid={out['sid']}", kind="fetch",
                          page=page, timeout=3)
                dbg(f"set-sid {host.split('//')[1]} -> {r.status_code}")
            except Exception as e:
                dbg(f"set-sid {host} failed: {str(e)[:60]}")

    # 3) Store-initiated OAuth hop (with genuine store state cookie); rotate proxy if skipped
    for auth_try in range(4):
        try:
            code = _step_store_oauth(s)
            has_acc = bool(s.cookies.get(f"EPIC_AUTH_{CLIENT_ID}", domain="store.epicgames.com"))
            if code and has_acc:
                out["code"] = code
                break
            if code and not out.get("code"):
                out["code"] = code
            if auth_try < 3:
                dbg(f"store oauth incomplete ({auth_try + 1}/4, code={bool(code)}, acc={has_acc}) — rotating proxy & retrying")
                if swap_proxy:
                    swap_proxy(90)
                    try:
                        s.get(f"{BASE}/id/api/redirect?redirectUrl={_quote(REDIRECT, safe='')}",
                              kind="fetch", page=page, headers=api_headers(s), timeout=12)
                    except Exception:
                        pass
                time.sleep(0.4)
        except Exception as e:
            dbg(f"login/code failed ({auth_try + 1}/4): {str(e)[:80]}")
            if auth_try < 3 and swap_proxy:
                swap_proxy(60)
    _clear_store_auth_skip(s)

    # 5) every cookie the account now holds, per host
    out["cookies"] = {}
    for host in ["www.epicgames.com", "store.epicgames.com"] + \
                [h.split("//")[1] for h in SSO_HOSTS]:
        try:
            jar = s.cookies.get_dict(domain=host)
        except Exception:
            jar = {}
        if jar:
            out["cookies"][host] = jar
    # the account's actual login material, as seen on a real authed store request
    auth = out["cookies"].get("store.epicgames.com", {})
    out["eg1_access_token"]  = auth.get("EPIC_EG1")            # eg1~…, the API bearer
    out["eg1_refresh_token"] = auth.get("REFRESH_EPIC_EG1")    # outlives the session by a year
    out["refresh_expires"]   = auth.get("refreshTokenExpires")
    out["store_token_expires"] = auth.get("storeTokenExpires")
    out["access_token"] = auth.get(f"EPIC_AUTH_{CLIENT_ID}")   # JWE, store-side
    out["bearer_token"] = auth.get("EPIC_BEARER_TOKEN")
    out["bearer_token_hash"] = auth.get("bearerTokenHash")
    out["epic_sso"] = auth.get("EPIC_SSO")
    dbg(f"session sid={out.get('sid')} code={out.get('code')} "
        f"eg1={'yes' if out.get('eg1_access_token') else 'no'}")
    return out


def store_headers(s, json_body=False):
    """Headers the store's own XHRs carry. `x-csrf-token` is the value of the `egs-csrf`
    cookie the store set on the product page; without it every /proxy/api POST is
    rejected."""
    try:
        csrf = (s.cookies.get("egs-csrf", domain="store.epicgames.com")
                or s.cookies.get("egs-csrf"))
    except Exception:
        csrf = None
    h = {
        "accept": "*/*",
        "x-epic-correlation-id": str(uuid.uuid4()),
        "traceparent": f"00-{os.urandom(16).hex()}-{os.urandom(8).hex()}-01",
    }
    if csrf:
        h["x-csrf-token"] = csrf
    if json_body:
        h["content-type"] = "application/json"
    return h


def claim_offer(s, email, country="US", dob=None, swap_proxy=None):
    """Claim the Discord Nitro offer on a logged-in account:
      1. GET store/p/<slug>?purchaseIntentId=<ns>|<offer> — the store bounces through
         /auth/login -> www/id/api/login -> /auth/callback and returns 200 with its own
         cookies, `egs-csrf` among them
      2. POST /proxy/api/purchase/offer-entitlements -> status AVAILABLE
      3. POST /proxy/api/purchase/bulk-pricing       -> price {type:"CLAIM", rawPrice:0}
      4. POST /proxy/api/purchase/quick-purchase     -> {quickPurchaseStatus, transactionId}
      5. POST /proxy/api/account/developer-privacy/<ns> — the consent the page sends after
    The cart is never touched: each CLAIM offer is bought in one quick-purchase call."""
    out = {"email": email, "offer_id": OFFER_ID, "namespace": OFFER_NS, "country": country}
    country_ref = [country]
    product = f"{STORE}/p/{OFFER_SLUG}?lang=en-US&purchaseIntentId={OFFER_NS}%7C{OFFER_ID}"
    # the store keeps its own age gate in a cookie; keep it equal to the account's DOB
    if dob:
        try:
            s.cookies.set("egs_age_gate_dob", dob, "store.epicgames.com", secure=True)
        except Exception as e:
            dbg(f"egs_age_gate_dob not set: {str(e)[:80]}")
    # the first authed store navigate can 403 (store session not warm yet / Cloudflare IP gate),
    # or skip auth if EPIC_AUTH_SKIP_<client_id> was set. Clear any skip marker first and
    # ensure Store OAuth runs cleanly before hitting /proxy/api/purchase/*.
    def _load_product_page(force_reauth=False):
        nonlocal last_err, ref_page
        _clear_store_auth_skip(s)
        if force_reauth:
            try:
                _step_store_oauth(
                    s, return_path=f"/p/{OFFER_SLUG}?lang=en-US&purchaseIntentId={OFFER_NS}%7C{OFFER_ID}"
                )
            except Exception as e:
                dbg(f"store reauth error: {str(e)[:80]}")
        for attempt in range(1, CLAIM_ATTEMPTS + 1):
            try:
                _clear_store_auth_skip(s)
                r = _store_get_resilient(
                    s, product, kind="navigate", page=ref_page,
                    referer=None if ref_page else f"{BASE}/",
                    user_activation=True, timeout=15,
                )
                if r is not None:
                    rlog("GET", product, r)
                    if r.status_code == 200:
                        if s.cookies.get(f"EPIC_AUTH_SKIP_{CLIENT_ID}", domain="store.epicgames.com"):
                            dbg(f"store skipped auth (EPIC_AUTH_SKIP) — refreshing OAuth [{email}]")
                            _step_store_oauth(
                                s, return_path=f"/p/{OFFER_SLUG}?lang=en-US&purchaseIntentId={OFFER_NS}%7C{OFFER_ID}"
                            )
                            continue
                        last_err = None
                        return True
                    last_err = f"product page {r.status_code}"
                else:
                    last_err = "product page: no response"
            except Exception as e:
                last_err = f"product page: {str(e)[:100]}"
            if attempt < CLAIM_ATTEMPTS:
                dbg(f"product page attempt {attempt}/{CLAIM_ATTEMPTS} -> {last_err}; retrying")
                if swap_proxy and ("403" in str(last_err) or "429" in str(last_err) or "timed out" in str(last_err).lower() or "product page:" in str(last_err)):
                    new_cc = swap_proxy(300 if "429" in str(last_err) else 90, refresh_country=True)
                    if new_cc:
                        country_ref[0] = new_cc
                        out["country"] = new_cc
                    try:
                        _step_store_oauth(
                            s, return_path=f"/p/{OFFER_SLUG}?lang=en-US&purchaseIntentId={OFFER_NS}%7C{OFFER_ID}"
                        )
                    except Exception:
                        pass
                time.sleep(0.25 * attempt)
                try:
                    warm = _store_get_resilient(
                        s, f"{STORE}/?lang=en-US", kind="navigate",
                        referer=f"{BASE}/", user_activation=True, timeout=8,
                    )
                    if warm is not None:
                        rlog("GET", f"{STORE}/?lang=en-US", warm, "store warm")
                        if warm.status_code == 200:
                            ref_page = warm
                except Exception:
                    pass
        # If /p/<slug> stays CF-challenged (403) while we already hold valid Store auth,
        # pull egs-csrf from /favicon.ico and let /proxy/api/purchase/* execute directly.
        has_store_auth = any(
            s.cookies.get(ck, domain="store.epicgames.com")
            for ck in (f"EPIC_AUTH_{CLIENT_ID}", "EPIC_BEARER_TOKEN", "EPIC_EG1")
        )
        if has_store_auth and _ensure_store_csrf(s):
            dbg(f"product page gated ({last_err}); recovered egs-csrf via /favicon.ico [{email}]")
            last_err = None
            return True
        return False

    last_err = None
    ref_page = None
    if not _load_product_page():
        out["error"] = f"{last_err} ({CLAIM_ATTEMPTS} attempts)"
        return out
    if not store_headers(s).get("x-csrf-token"):
        _ensure_store_csrf(s)
    if not store_headers(s).get("x-csrf-token"):
        log("WARNING", "no egs-csrf cookie after the product page — the store session is "
                       "not authenticated, the purchase will be rejected")

    reauth_budget = [2]

    def post(path, body):
        for _ in range(2):
            hdrs = store_headers(s, json_body=True)
            r = s.post(f"{STORE}{path}", kind="fetch", page=product,
                       headers=hdrs, json=body, timeout=25)
            rlog("POST", f"{STORE}{path}", r)
            if int(r.status_code) == 403 and (_has_cf_challenge(r) or "csrf" in (r.text or "").lower()):
                _ensure_store_csrf(s)
                if _has_cf_challenge(r):
                    for imp in ("safari180", "chrome154"):
                        try:
                            rc_hdrs = store_headers(s, json_body=True)
                            rc_hdrs["origin"] = STORE
                            rc_hdrs["referer"] = product
                            rc = _store_curl_req(
                                s, "POST", f"{STORE}{path}",
                                headers=rc_hdrs, json=body, timeout=25, impersonate=imp,
                            )
                            r = rc
                            if int(rc.status_code) != 403 and not _has_cf_challenge(rc):
                                break
                        except Exception:
                            pass
                else:
                    r = s.post(f"{STORE}{path}", kind="fetch", page=product,
                               headers=store_headers(s, json_body=True), json=body, timeout=25)
                    rlog("POST", f"{STORE}{path}", r, "csrf retry")
            if int(r.status_code) == 401 and reauth_budget[0] > 0:
                reauth_budget[0] -= 1
                dbg(f"store 401 on {path} — re-authenticating store session [{email}]")
                _load_product_page(force_reauth=True)
                continue
            return r
        return r

    def entitlement(offer_id):
        try:
            r = post("/proxy/api/purchase/offer-entitlements",
                     {"offers": [{"offerId": offer_id, "sandboxId": OFFER_NS}]})
            return (((r.json() or {}).get("results") or [{}])[0]) or {}
        except Exception as e:
            dbg(f"entitlement[{offer_id[:8]}] failed: {str(e)[:80]}")
            return {}

    def _settle_entitlement(offer_id, want_status="OWNED", checks=5, delay=0.7):
        """Poll entitlement status briefly so async quick-purchase fulfillment settles."""
        st = None
        for i in range(max(1, checks)):
            st = entitlement(offer_id).get("status")
            if st == want_status or (isinstance(want_status, (tuple, set)) and st in want_status):
                return st
            if i + 1 < checks:
                time.sleep(delay * (1 + 0.3 * i))
        return st

    def _ensure_prereqs(rounds=3):
        """Claim every prerequisite offer and wait until it flips to OWNED."""
        for pid in OFFER_PREREQS:
            if pid == OFFER_ID:
                continue
            owned = False
            last_pr = {}
            for r_idx in range(1, rounds + 1):
                last_pr = claim_one(pid, "prereq")
                if last_pr.get("owned"):
                    owned = True
                    break
                if r_idx < rounds:
                    dbg(f"prereq {pid[:8]} attempt {r_idx}/{rounds} -> "
                        f"{last_pr.get('final_entitlement') or last_pr.get('error') or last_pr.get('status')}; retrying")
                    if swap_proxy and r_idx >= 2:
                        new_cc = swap_proxy(90, refresh_country=True)
                        if new_cc:
                            country_ref[0] = new_cc
                            out["country"] = new_cc
                        _load_product_page(force_reauth=True)
                    else:
                        time.sleep(0.8 * r_idx)
            dbg(f"prereq {pid[:8]} -> "
                + ("owned" if owned else f"NOT owned: {last_pr.get('error') or last_pr.get('status')}"))
            if not owned:
                return False, last_pr.get("error") or last_pr.get("status") or "prereq not owned"
        return True, None

    def claim_one(offer_id, label):
        """entitlement -> pricing -> quick-purchase -> verify, for one offer."""
        res = {"offer_id": offer_id, "label": label}
        ent = entitlement(offer_id)
        res["entitlement_status"] = ent.get("status")
        if ent.get("status") == "OWNED":
            res["owned"] = True
            res["already_owned"] = True
            return res
        # a free claim must price rawPrice 0 / type CLAIM
        try:
            r = post("/proxy/api/purchase/bulk-pricing",
                     {"country": country_ref[0], "locale": "en-US",
                      "offers": [{"offerId": offer_id, "sandboxId": OFFER_NS}]})
            price = (((r.json() or {}).get("pricing") or {})
                     .get(f"{OFFER_NS}:{offer_id}") or {}).get("price") or {}
            res["price"] = {"raw": price.get("rawPrice"), "type": price.get("type")}
            if price.get("rawPrice") not in (None, 0):
                res["error"] = f"not free: {res['price']}"
                return res
        except Exception as e:
            dbg(f"bulk-pricing[{label}] failed: {str(e)[:80]}")
        # the claim. quick-purchase sometimes comes back with no quickPurchaseStatus (an
        # empty/202 body, or an {"errorCode":…} the store returns while the entitlement
        # is still settling); retry and keep the real reason.
        for qp_try in range(1, CLAIM_ATTEMPTS + 1):
            try:
                r = post("/proxy/api/purchase/quick-purchase",
                         {"country": country_ref[0],
                          "lineOffers": [{"offerId": offer_id, "namespace": OFFER_NS}],
                          "salesChannel": SALES_CHANNEL})
                try:
                    d = r.json() or {}
                except Exception:
                    d = {}
                res["status"] = d.get("quickPurchaseStatus")
                res["transaction_id"] = d.get("transactionId")
                if res["status"]:
                    res.pop("qp_detail", None)
                    break
                detail = (d.get("errorCode") or d.get("errorMessage") or d.get("message")
                          or (r.text or "")[:120])
                res["qp_detail"] = f"HTTP {r.status_code} {detail}".strip()
            except Exception as e:
                res["qp_detail"] = f"quick-purchase: {str(e)[:100]}"
            if qp_try < CLAIM_ATTEMPTS:
                dbg(f"quick-purchase[{label}] attempt {qp_try}/{CLAIM_ATTEMPTS} "
                    f"-> {res.get('qp_detail')}; retrying")
                qpd = str(res.get("qp_detail") or "")
                if swap_proxy and ("HTTP 403" in qpd or "HTTP 429" in qpd or "timed out" in qpd.lower()):
                    new_cc = swap_proxy(300 if "HTTP 429" in qpd else 90, refresh_country=True)
                    if new_cc:
                        country_ref[0] = new_cc
                        out["country"] = new_cc
                    _load_product_page(force_reauth=True)
                time.sleep(0.35 * qp_try)
        # verify the entitlement actually flipped to OWNED (allow async CHECKOUT to settle)
        try:
            settle_checks = 6 if res.get("status") else 2
            res["final_entitlement"] = _settle_entitlement(offer_id, "OWNED", checks=settle_checks, delay=0.7)
            res["owned"] = (res["final_entitlement"] == "OWNED")
            if not res["owned"]:
                res["error"] = (f"quick-purchase {res.get('status') or 'no-status'}"
                                + (f" [{res['qp_detail']}]" if res.get("qp_detail") else "")
                                + f" but entitlement {res['final_entitlement']}, not OWNED")
        except Exception as e:
            dbg(f"verify[{label}] failed: {str(e)[:80]}")
            if not res.get("owned"):
                res["error"] = res.get("error") or f"verify failed: {str(e)[:80]}"
        return res

    # prerequisites first — the base Discord app, so Nitro stops reporting
    # MISSING_PREREQUISITES
    prereq_ok, prereq_err = _ensure_prereqs()
    if prereq_ok:
        _settle_entitlement(OFFER_ID, ("AVAILABLE", "OWNED"), checks=4, delay=0.6)

    main_res = claim_one(OFFER_ID, OFFER_SLUG)
    if (not main_res.get("owned")
            and main_res.get("final_entitlement") == "MISSING_PREREQUISITES"):
        dbg(f"nitro returned MISSING_PREREQUISITES — re-checking prereq & retrying [{email}]")
        prereq_ok2, _ = _ensure_prereqs(rounds=2)
        if prereq_ok2:
            _settle_entitlement(OFFER_ID, ("AVAILABLE", "OWNED"), checks=4, delay=0.6)
            main_res = claim_one(OFFER_ID, OFFER_SLUG)
    elif not prereq_ok and not main_res.get("owned") and not main_res.get("error"):
        main_res["error"] = f"prereq failed: {prereq_err}"
    out.update({k: main_res.get(k) for k in
                ("entitlement_status", "price", "status", "transaction_id",
                 "final_entitlement", "owned", "already_owned", "error")})

    # the consent the page posts right after a successful claim
    if out.get("owned") and not out.get("already_owned"):
        try:
            post(f"/proxy/api/account/developer-privacy/{OFFER_NS}",
                 {"privacySettings": {"RECEIVE_EMAILS_FROM_DEVELOPER": True}})
        except Exception as e:
            dbg(f"developer-privacy failed: {str(e)[:80]}")
    return out


# ── Discord Nitro promo ───────────────────────────────────────────────────────
def fetch_promo_link(mail):
    """Poll the mailbox for the promo link every PROMO_POLL seconds, up to
    PROMO_MAX_WAIT (0 = no limit). Draxon Mail uses long-polling directly."""
    addr = mail["email"]
    if mail.get("_fmail"):
        try:
            link = _fmail_wait_promo(
                addr,
                api_key=FMAIL_API_KEY,
                timeout_sec=PROMO_MAX_WAIT,
                poll_sec=PROMO_POLL,
                base_url=FMAIL_BASE_URL,
                impersonate=IMPERSONATE,
                proxy_fn=_fmail_pick_proxy if (USE_PROXY and _proxies) else None,
            )
        except Exception as e:
            dbg(f"fmail promo wait error [{addr}]: {str(e)[:100]}")
            link = None
        if not link:
            log("WARNING", f"no promo mail on fmail --> [{mask_email(addr)}] ({PROMO_MAX_WAIT}s)")
        return link
    if mail.get("_novamail"):
        try:
            link = _novamail_wait_promo(
                addr,
                mail.get("_novamail_pw", ""),
                api_key=NOVAMAIL_API_KEY,
                timeout_sec=PROMO_MAX_WAIT,
                poll_sec=PROMO_POLL,
                base_url=NOVAMAIL_BASE_URL,
                impersonate=IMPERSONATE,
            )
        except Exception as e:
            dbg(f"novamail promo wait error [{addr}]: {str(e)[:100]}")
            link = None
        if not link:
            log("WARNING", f"no promo mail on novamail --> [{mask_email(addr)}] ({PROMO_MAX_WAIT}s)")
        return link
    if mail.get("_draxon"):
        link = _draxon_wait_promo(
            addr,
            is_private=bool(mail.get("_draxon_private")),
            api_key=DRAXON_API_KEY,
            timeout_sec=PROMO_MAX_WAIT,
            impersonate=IMPERSONATE,
        )
        if not link:
            log("WARNING", f"no promo mail on draxon --> [{mask_email(addr)}] ({PROMO_MAX_WAIT}s)")
        return link
    deadline = (time.time() + PROMO_MAX_WAIT) if PROMO_MAX_WAIT > 0 else None
    check = 0
    while True:
        check += 1
        link = mail_promo_link(mail)
        if link:
            return link
        if deadline is not None:
            left = deadline - time.time()
            if left <= 0:
                break
            sleep_for = min(PROMO_POLL, left)
        else:
            sleep_for = PROMO_POLL
        dbg(f"waiting for the Nitro promo mail [{addr}] (check #{check}, every {PROMO_POLL}s)")
        time.sleep(sleep_for)
    log("WARNING", f"no promo mail --> [{mask_email(addr)}] ({check} checks)")
    return None


def complete_promo(link, proxy=None):
    """Mark the promo completed by visiting the link. -> (ok, final_url, status)."""
    try:
        r = http.get(link, headers={"User-Agent": USER_AGENT}, allow_redirects=True,
                     timeout=45,
                     proxies={"http": proxy, "https": proxy} if proxy else None)
        return (200 <= int(r.status_code) < 400), (getattr(r, "url", None) or link), int(r.status_code)
    except Exception as e:
        dbg(f"complete_promo error: {str(e)[:100]}")
        return False, link, None


def do_promo(mail, password, proxy=None):
    """Read the promo link out of the inbox, complete it, record it. Never raises — a
    missing promo mail does not undo the account; the line just goes to
    available_promo.txt so puller.py can try again later."""
    addr = mail["email"]
    try:
        link = fetch_promo_link(mail)
    except Exception as e:
        dbg(f"fetch_promo_link error [{addr}]: {str(e)[:100]}")
        link = None
    if not link:
        save_available_promo(mail, password)
        return " | promo: no mail"
    ok, _final, status = complete_promo(link, proxy)
    dbg(f"promo completion [{addr}] -> {status} ({'ok' if ok else 'not completed'})")
    save_promo_claimed(addr, password, link)
    step(addr, "successfully retrieved promo link", arrow=mask_link(link))
    if MC_DELETE and mail.get("_mailcow"):
        delete_mailcow_mailbox(addr)
    return f" | promo {link}" + (f" ({status})" if status is not None else "")


# background promo polling: a worker spawns one per created account and moves on.
# main() joins them at the end so the tool only exits once every promo is in.
_promo_threads = []
_promo_lock = Lock()


def _spawn_promo(mail, password, proxy):
    def run():
        try:
            do_promo(mail, password, proxy)
        except Exception as e:
            dbg(f"promo thread error [{mail.get('email')}]: {str(e)[:100]}")
    t = Thread(target=run, daemon=True)
    with _promo_lock:
        _promo_threads[:] = [pt for pt in _promo_threads if pt.is_alive()]
        _promo_threads.append(t)
    t.start()


def _join_promos():
    """Wait for the background promo fetches. Silent on purpose: a good account only
    ever prints its own milestones, and each promo prints its own line when it lands."""
    with _promo_lock:
        snapshot = list(_promo_threads)
    for t in snapshot:
        t.join()


def _promos_pending():
    with _promo_lock:
        return sum(1 for t in _promo_threads if t.is_alive())


# ── proxy pool ────────────────────────────────────────────────────────────────
_proxy_lock = Lock()
_proxies = []          # normalised scheme://[user:pass@]host:port strings
_proxy_cooldown = {}   # proxy_url -> unix timestamp when eligible again
_proxy_in_use = set()  # proxies currently leased by active workers/tails


def normalize_proxy(raw):
    """Any common proxy spelling -> scheme://user:pass@host:port (or None if junk)."""
    if not raw:
        return None
    raw = str(raw).strip()
    if not raw:
        return None
    scheme = "http"
    if "://" in raw:
        scheme, raw = raw.split("://", 1)
        scheme = scheme.strip().lower() or "http"
        if scheme not in ("http", "https", "socks4", "socks5"):
            scheme = "http"
    user = pw = None
    host = raw
    if "@" in raw:
        creds, host = raw.rsplit("@", 1)
        if ":" in creds:
            user, pw = creds.split(":", 1)
        else:
            user = creds
    else:
        parts = raw.split(":")
        if len(parts) == 4:
            if parts[1].isdigit():          # host:port:user:pass
                host, user, pw = f"{parts[0]}:{parts[1]}", parts[2], parts[3]
            elif parts[3].isdigit():        # user:pass:host:port
                host, user, pw = f"{parts[2]}:{parts[3]}", parts[0], parts[1]
            else:
                return None
        elif len(parts) != 2:               # anything but host:port is unknown
            return None
    if ":" not in host:
        return None
    h, p = host.rsplit(":", 1)
    if not h.strip() or not p.strip().isdigit():
        return None
    auth = f"{user}:{pw or ''}@" if user else ""
    return f"{scheme}://{auth}{h.strip()}:{p.strip()}"


def load_proxies():
    try:
        with open(PROXY_FILE, "r", encoding="utf-8", errors="ignore") as f:
            raw = [l.strip() for l in f if l.strip() and not l.lstrip().startswith("#")]
    except FileNotFoundError:
        return []
    return [n for n in (normalize_proxy(r) for r in raw) if n]


def next_proxy():
    with _proxy_lock:
        if not _proxies:
            return None
        now = time.time()
        idle_ready = [p for p in _proxies if p not in _proxy_in_use and _proxy_cooldown.get(p, 0) <= now]
        if idle_ready:
            pick = random.choice(idle_ready)
        else:
            ready = [p for p in _proxies if _proxy_cooldown.get(p, 0) <= now]
            pool = ready or _proxies
            min_cd = min(_proxy_cooldown.get(p, 0) for p in pool)
            best = [p for p in pool if _proxy_cooldown.get(p, 0) <= min_cd + 1.0]
            pick = random.choice(best)
        _proxy_in_use.add(pick)
        return pick


def cooldown_proxy(proxy_url, seconds=300):
    if not proxy_url:
        return
    with _proxy_lock:
        until = time.time() + float(seconds)
        if until > _proxy_cooldown.get(proxy_url, 0):
            _proxy_cooldown[proxy_url] = until


def release_proxy(proxy_url):
    if not proxy_url:
        return
    with _proxy_lock:
        _proxy_in_use.discard(proxy_url)


# ── input/mails.txt ───────────────────────────────────────────────────────────
_mail_lock = Lock()
_mails = []
_raw_lines = []        # every line of mails.txt; a consumed line becomes None

_EMAIL_RE    = re.compile(r"[^\s:|,;]+@[^\s:|,;]+\.[^\s:|,;]+")
_MS_TOKEN_RE = re.compile(r"M\.[A-Za-z0-9._~*!$%\-]{30,}")
_UUID_RE     = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                          r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def parse_mail_line(line, idx=None):
    """One input/mails.txt line -> a mail dict, or None.

    Fields may be in any order and separated by | or : — the address, the M.… refresh
    token and the client-id UUID are recognised by shape, and whatever is left over is
    the password. With a refresh token the mailbox is read over Microsoft Graph; with
    only a password it is a custom-domain mailbox read over IMAP."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    em = _EMAIL_RE.search(line)
    if not em:
        return None
    email = em.group(0)
    tok = _MS_TOKEN_RE.search(line)
    refresh = tok.group(0) if tok else ""
    cid = _UUID_RE.search(line)
    client_id = cid.group(0) if cid else GRAPH_CLIENT_ID
    # the password is the first field that is none of the above
    password = ""
    for part in re.split(r"[|:,;\s]+", line):
        p = part.strip()
        if not p:
            continue
        if p.startswith("#"):
            break
        if p == email or p.lower() == email.lower() or p == refresh or (cid and p == cid.group(0)):
            continue
        if p.lower().startswith(("acc_pw=", "pw=")):
            password = password or p.split("=", 1)[-1]
            continue
        password = p
        break
    if refresh:
        return {"email": email, "password": password, "refresh": refresh,
                "client_id": client_id, "_line": idx}
    if password and MAILS_IMAP["server"]:
        # custom domain: the mailbox password is also the Epic account password
        return {"email": email, "password": password, "refresh": "", "client_id": "",
                "_line": idx, "_imap": True}
    log("WARNING", f"skipped [{email}] — no refresh token, and mails.imap_server is "
                   f"empty so a password-only line cannot be read")
    return None


def load_mails():
    global _raw_lines
    out = []
    try:
        with open(MAIL_FILE, "r", encoding="utf-8", errors="replace") as f:
            lines = [l.rstrip("\r\n") for l in f]
    except FileNotFoundError:
        log("ERROR", f"mail file not found: {MAIL_FILE}")
        return out
    _raw_lines = list(lines)
    for idx, line in enumerate(lines):
        m = parse_mail_line(line, idx)
        if m:
            out.append(m)
    return out


def consume_mail(mail, ok, detail):
    """Take a finished mail out of input/mails.txt, success or failure alike. A failure
    is recorded in output/failed.txt with its reason; a success is already in
    created.txt, so it is not written twice."""
    idx = mail.get("_line")
    with _mail_lock:
        line = None
        if idx is not None and 0 <= idx < len(_raw_lines) and _raw_lines[idx] is not None:
            line = _raw_lines[idx]
            _raw_lines[idx] = None
        elif idx is not None:
            return          # already consumed — keep this call idempotent
        if line is not None:
            # The consumed line is already dropped from _raw_lines (in memory), so even
            # if this rewrite fails the mail is excluded from the next one and never
            # retried. A unique temp name keeps parallel workers apart, and os.replace
            # is retried: on Windows an indexer / AV / an open editor briefly locks
            # mails.txt and the rename throws WinError 5 for a moment.
            data = "".join(l + "\n" for l in _raw_lines if l is not None)
            tmp = f"{MAIL_FILE}.{uuid.uuid4().hex}.tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(data)
                for attempt in range(8):
                    try:
                        os.replace(tmp, MAIL_FILE)
                        break
                    except PermissionError:
                        if attempt == 7:
                            raise
                        time.sleep(0.05)
            except Exception as e:
                dbg(f"could not rewrite mails.txt (kept in memory): {str(e)[:100]}")
            finally:
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
    if not ok:
        # a mailcow mailbox has no mails.txt line, so fall back to the address
        save_failed(line if line is not None else mail.get("email", "?"), detail)


def _draxon_prefetch_worker():
    while not _draxon_stop[0]:
        with _mail_lock:
            if _draxon_remaining[0] <= 0 or (len(_draxon_pool) + _draxon_inflight[0]) >= _draxon_prefetch_cap[0]:
                need = False
            else:
                _draxon_remaining[0] -= 1
                _draxon_inflight[0] += 1
                need = True
        if not need:
            time.sleep(0.25)
            continue
        m = gen_draxon_mail(retries=3)
        if m is not None:
            with _mail_lock:
                _draxon_inflight[0] = max(0, _draxon_inflight[0] - 1)
                _draxon_pool.append(m)
                _draxon_consec_fails[0] = 0
        else:
            with _mail_lock:
                _draxon_inflight[0] = max(0, _draxon_inflight[0] - 1)
                _draxon_remaining[0] += 1
            time.sleep(2.0)


def _start_draxon_prefetch(threads):
    _draxon_stop[0] = False
    _draxon_prefetch_cap[0] = min(24, max(6, threads * 2))
    for _ in range(min(4, max(2, threads // 3))):
        Thread(target=_draxon_prefetch_worker, daemon=True).start()


def _novamail_prefetch_worker(threads):
    low_watermark = max(16, threads * 2)
    while not _novamail_stop[0]:
        with _mail_lock:
            if _novamail_remaining[0] <= 0 or (len(_novamail_pool) + _novamail_inflight[0]) >= low_watermark:
                take = 0
            else:
                take = min(_novamail_remaining[0], NOVAMAIL_BULK_SIZE)
                _novamail_remaining[0] -= take
                _novamail_inflight[0] += take
        if not take:
            time.sleep(0.25)
            continue
        batch = gen_novamail_batch(count=take, retries=3)
        if batch:
            shortfall = max(0, take - len(batch))
            with _mail_lock:
                _novamail_inflight[0] = max(0, _novamail_inflight[0] - take)
                _novamail_pool.extend(batch)
                if shortfall:
                    _novamail_remaining[0] += shortfall
                _novamail_consec_fails[0] = 0
        else:
            with _mail_lock:
                _novamail_inflight[0] = max(0, _novamail_inflight[0] - take)
                _novamail_remaining[0] += take
                _novamail_consec_fails[0] += 1
            time.sleep(3.0)


def _start_novamail_prefetch(threads):
    _novamail_stop[0] = False
    Thread(target=_novamail_prefetch_worker, args=(threads,), daemon=True).start()


def _fmail_prefetch_worker():
    while not _fmail_stop[0]:
        with _mail_lock:
            if _fmail_remaining[0] <= 0 or (len(_fmail_pool) + _fmail_inflight[0]) >= _fmail_prefetch_cap[0]:
                need = False
            else:
                _fmail_remaining[0] -= 1
                _fmail_inflight[0] += 1
                need = True
        if not need:
            time.sleep(0.25)
            continue
        m = gen_fmail_mail(retries=3)
        if m is not None:
            with _mail_lock:
                _fmail_inflight[0] = max(0, _fmail_inflight[0] - 1)
                _fmail_pool.append(m)
                _fmail_consec_fails[0] = 0
        else:
            with _mail_lock:
                _fmail_inflight[0] = max(0, _fmail_inflight[0] - 1)
                _fmail_remaining[0] += 1
            time.sleep(2.0)


def _start_fmail_prefetch(threads):
    _fmail_stop[0] = False
    _fmail_prefetch_cap[0] = min(24, max(6, threads * 2))
    for _ in range(min(4, max(2, threads // 3))):
        Thread(target=_fmail_prefetch_worker, daemon=True).start()


def _next_mail():
    while True:
        wait_inflight = False
        take = 0
        with _mail_lock:
            if MAIL_SOURCE == "novamail":
                if _novamail_pool:
                    return _novamail_pool.pop(0)
                if _novamail_remaining[0] <= 0:
                    if _novamail_inflight[0] > 0:
                        wait_inflight = True
                    else:
                        return None
                else:
                    take = min(_novamail_remaining[0], max(1, min(50, NOVAMAIL_BULK_SIZE)))
                    _novamail_remaining[0] -= take
                    _novamail_inflight[0] += take
            elif MAIL_SOURCE == "fmail":
                if _fmail_pool:
                    return _fmail_pool.pop(0)
                if _fmail_remaining[0] <= 0:
                    if _fmail_inflight[0] > 0:
                        wait_inflight = True
                    else:
                        return None
                else:
                    _fmail_remaining[0] -= 1
            elif MAIL_SOURCE == "draxon":
                if _draxon_pool:
                    return _draxon_pool.pop(0)
                if _draxon_remaining[0] <= 0:
                    if _draxon_inflight[0] > 0:
                        wait_inflight = True
                    else:
                        return None
                else:
                    _draxon_remaining[0] -= 1
            elif MAIL_SOURCE == "mailcow":
                if _mc_remaining[0] <= 0:
                    return None
                _mc_remaining[0] -= 1
            else:
                return _mails.pop(0) if _mails else None
        if wait_inflight:
            time.sleep(0.05)
            continue
        # dynamic mailbox creation runs outside the lock
        if MAIL_SOURCE == "novamail":
            batch = gen_novamail_batch(count=take)
            if batch:
                shortfall = max(0, take - len(batch))
                with _mail_lock:
                    _novamail_inflight[0] = max(0, _novamail_inflight[0] - take)
                    _novamail_consec_fails[0] = 0
                    if shortfall:
                        _novamail_remaining[0] += shortfall
                    first_mail = batch.pop(0)
                    if batch:
                        _novamail_pool.extend(batch)
                return first_mail
            with _mail_lock:
                _novamail_inflight[0] = max(0, _novamail_inflight[0] - take)
                _novamail_consec_fails[0] += 1
                fails = _novamail_consec_fails[0]
                if fails >= 10:
                    _novamail_remaining[0] = 0
                    stop_now = True
                else:
                    _novamail_remaining[0] += take
                    stop_now = False
            if stop_now:
                log("ERROR", "novamail: could not create a mailbox (10 consecutive failures) — stopping")
                return None
            log("WARNING", f"novamail: retrying mailbox creation in 15s (failure {fails}/10)")
            time.sleep(15)
            continue
        if MAIL_SOURCE == "fmail":
            m = gen_fmail_mail()
            if m is not None:
                with _mail_lock:
                    _fmail_consec_fails[0] = 0
                return m
            with _mail_lock:
                _fmail_consec_fails[0] += 1
                fails = _fmail_consec_fails[0]
                if fails >= 10:
                    _fmail_remaining[0] = 0
                    stop_now = True
                else:
                    _fmail_remaining[0] += 1
                    stop_now = False
            if stop_now:
                log("ERROR", "fmail: could not create a mailbox (10 consecutive failures) — stopping")
                return None
            log("WARNING", f"fmail: retrying mailbox creation in 15s (failure {fails}/10)")
            time.sleep(15)
            continue
        if MAIL_SOURCE == "draxon":
            m = gen_draxon_mail()
            if m is not None:
                with _mail_lock:
                    _draxon_consec_fails[0] = 0
                return m
            with _mail_lock:
                _draxon_consec_fails[0] += 1
                fails = _draxon_consec_fails[0]
                if fails >= 10:
                    _draxon_remaining[0] = 0
                    stop_now = True
                else:
                    _draxon_remaining[0] += 1
                    stop_now = False
            if stop_now:
                log("ERROR", "draxon: could not create a mailbox (10 consecutive failures) — stopping")
                return None
            log("WARNING", f"draxon: retrying mailbox creation in 15s (failure {fails}/10)")
            time.sleep(15)
            continue
        m = gen_mailcow_mail()
        if m is None:
            with _mail_lock:
                _mc_remaining[0] = 0
            log("ERROR", "mailcow: could not create a mailbox — stopping")
        return m


# ── runner ────────────────────────────────────────────────────────────────────
_tail_threads = []
_tail_lock = Lock()


def _finish_account(mail, ok, detail):
    """Record one finished account: take its mail out of the input, bump the counters,
    print the one-line result."""
    global success_count, failed_count
    consume_mail(mail, ok, detail)
    if ok:
        # a good account already printed its milestones — nothing to add
        with stats_lock:
            success_count += 1
    else:
        with stats_lock:
            failed_count += 1
        log("ERROR", f"account failed \x1b[38;5;99m-->{_RST} "
                     f"[{mask_email(mail.get('email') or '?')}] · {_short_err(detail)}")


def _spawn_tail(ctx):
    """fast_mode: run the post-captcha tail in a daemon thread so the worker returns to
    grab the next account right away. The tail closes its session and records itself."""
    mail = ctx["mail"]

    def _tail():
        try:
            ok, detail = _run_tail(ctx)
        except Exception as e:
            ok, detail = False, f"exc: {str(e)[:150]}"
        finally:
            try:
                cur_s = ctx.get("s")
                if cur_s is not None:
                    cur_s.close()
            except Exception:
                pass
            cooldown_proxy(ctx.get("proxy_url"), 180)
            release_proxy(ctx.get("proxy_url"))
        _finish_account(mail, ok, detail)

    t = Thread(target=_tail, daemon=True)
    with _tail_lock:
        _tail_threads[:] = [tt for tt in _tail_threads if tt.is_alive()]
        _tail_threads.append(t)
    t.start()


# A network hiccup is not a dead mail: the proxy drops the TLS handshake, the
# connection resets, the request times out. Those attempts are retried on a new
# proxy without printing anything - only a failure that survives every retry,
# or one Epic itself caused, is worth the user's screen.
NET_RETRIES = 20
_NET_HINTS = (
    "bootstrap error", "tls handshake", "unexpected eof", "connection reset",
    "connection aborted", "connection refused", "connection closed",
    "timed out", "timeout", "deadline exceeded", "roundtrip", "dial_proxy",
    "httpcloak", "proxy", "ssl", "recv failure", "send failure",
    "failed to connect", "empty reply", "could not resolve", "broken pipe",
    "network", "eof occurred",
)


def _is_network_failure(detail):
    d = str(detail or "").lower()
    return any(h in d for h in _NET_HINTS)


def worker():
    while True:
        mail = _next_mail()
        if mail is None:
            return
        ok, detail = False, "no attempt"
        for attempt in range(NET_RETRIES + 1):
            proxy = next_proxy() if USE_PROXY else None
            if USE_PROXY and not proxy:
                log("ERROR", "no proxy in input/proxies.txt — stopping this thread")
                with _mail_lock:
                    if MAIL_SOURCE == "novamail":
                        _novamail_pool.insert(0, mail)
                    elif MAIL_SOURCE == "fmail":
                        _fmail_pool.insert(0, mail)
                    elif MAIL_SOURCE == "draxon":
                        _draxon_remaining[0] += 1
                    elif MAIL_SOURCE == "mailcow":
                        _mc_remaining[0] += 1
                    else:
                        _mails.insert(0, mail)
                return
            try:
                # the "creating account" line is printed once, not once per retry
                ok, detail = create_account(mail, proxy, announce=(attempt == 0))
            except Exception as e:
                ok, detail = False, f"exc: {str(e)[:150]}"
            if ok is not _BACKGROUNDED:
                release_proxy(proxy)
            if ok is _BACKGROUNDED or ok:
                break
            if attempt >= NET_RETRIES or not _is_network_failure(detail):
                break
            if "429" not in str(detail):
                cooldown_proxy(proxy, 60)
            if attempt in (5, 15, 30):
                log("WARNING", f"proxy retrying ({attempt}/{NET_RETRIES}) --> [{mask_email(mail.get('email'))}] · {_short_err(detail)}")
            dbg(f"retry {attempt + 1}/{NET_RETRIES} [{mail.get('email')}] {detail}")
        if ok is _BACKGROUNDED:
            continue      # fast_mode: the tail records the result itself
        _finish_account(mail, ok, detail)


# ── console ───────────────────────────────────────────────────────────────────
def ask_int(message, default, lo=1, hi=None):
    """One prompt, one answer, same as the other generators: a bad or blank answer
    takes `default` instead of asking again. The value is clamped to lo..hi."""
    try:
        v = int(input_data(message))
    except Exception:
        v = default
    if hi is not None:
        v = min(v, hi)
    return max(lo, v)


def clear_screen():
    os.system("cls" if os.name == "nt" else "clear")


def set_console_title(title="Deadly Epic Gen v1 | @Deadly_1769"):
    try:
        if os.name == "nt":
            ctypes.windll.kernel32.SetConsoleTitleW(title)
    except Exception:
        pass


def print_ascii_logo():
    banner = r"""
    ╔══════════════════════════════════════════════════════════════╗
    ║   ██████╗ ███████╗ █████╗ ██████╗ ██╗  ██╗   ██╗             ║
    ║   ██╔══██╗██╔════╝██╔══██╗██╔══██╗██║  ╚██╗ ██╔╝             ║
    ║   ██║  ██║█████╗  ███████║██║  ██║██║   ╚████╔╝              ║
    ║   ██║  ██║██╔══╝  ██╔══██║██║  ██║██║    ╚██╔╝               ║
    ║   ██████╔╝███████╗██║  ██║██████╔╝███████╗██║                ║
    ║   ╚═════╝ ╚══════╝╚═╝  ╚═╝╚═════╝ ╚══════╝╚═╝                ║
    ║                                                              ║
    ║   DEADLY EPIC 1M PROMO GEN  |  @Deadly_1769                  ║
    ╚══════════════════════════════════════════════════════════════╝
"""
    plain(Colorate.Horizontal(Colors.red_to_yellow, banner))
    plain(" ")
    set_console_title("DEADLY EPIC GEN")


def _title_updater():
    while True:
        uptime = int(time.time() - _start_time)
        h, rem = divmod(uptime, 3600)
        m, s = divmod(rem, 60)
        with stats_lock:
            sc, fc = success_count, failed_count
            vfc, pc = verified_count, promo_count
        set_console_title(f"Deadly Epic Gen v1 | @Deadly_1769 | Uptime: {h:02d}:{m:02d}:{s:02d} | Created: {sc} | "
                          f"Verified: {vfc} | Nitro: {pc} | Pending: {_promos_pending()} | "
                          f"Failed: {fc}")
        time.sleep(1)


def _filter_resolvable_proxies(proxies):
    """Drop proxies whose host:port fails DNS/TCP reachability before spinning workers."""
    cache = {}
    good = []
    bad_hosts = {}
    for p in proxies:
        parsed = _urlsplit(p)
        host = parsed.hostname or ""
        port = parsed.port or 80
        key = (host, port)
        if key not in cache:
            try:
                socket.getaddrinfo(host, port)
                try:
                    with socket.create_connection((host, port), timeout=4):
                        cache[key] = True
                except OSError:
                    cache[key] = False
                    bad_hosts[f"{host}:{port}"] = "TCP connect failed/timed out"
            except OSError:
                cache[key] = False
                bad_hosts[host or p] = "DNS failed"
        if cache[key]:
            good.append(p)
    return good, sorted(f"{h} ({why})" for h, why in bad_hosts.items())


def main():
    clear_screen()
    set_console_title()
    print_ascii_logo()
    Thread(target=_title_updater, daemon=True).start()
    if CHROME_VERSION and CHROME_VERSION < 136:
        log("ERROR", f"HTTP client is outdated (using Chrome {CHROME_VERSION}, need >= 136) — run setup.bat to upgrade or store will return 403")
    try:
        from xal.main import refresh_profile as _refresh_xal_profile
        _xal_ok, _xal_idx = _refresh_xal_profile()
        if _xal_ok and _xal_idx:
            dbg(f"xal profile synced to {_xal_idx}")
    except Exception:
        pass
    global _mails

    novamail_mode = (MAIL_SOURCE == "novamail")
    fmail_mode = (MAIL_SOURCE == "fmail")
    draxon_mode = (MAIL_SOURCE == "draxon")
    mailcow_mode = (MAIL_SOURCE == "mailcow")
    if novamail_mode:
        err = novamail_config_error()
        if err:
            log("ERROR", f"novamail: {err}")
            return
        try:
            _novamail_health(base_url=NOVAMAIL_BASE_URL, impersonate=IMPERSONATE)
            doms = _novamail_fetch_domains(
                api_key=NOVAMAIL_API_KEY,
                base_url=NOVAMAIL_BASE_URL,
                impersonate=IMPERSONATE,
            )
            _novamail_active_domains[:] = doms
            use_doms = NOVAMAIL_DOMAINS or doms
            log("SUCCESS", f"connected to NovaMail ({len(use_doms)} domain(s): {', '.join(use_doms)})")
        except _NovaMailError as e:
            if e.status == 401:
                log("ERROR", f"novamail: {e} — check novamail.api_key in mails.json")
                return
            log("WARNING", f"novamail preflight warning ({str(e)[:90]}) — continuing")
        except Exception as e:
            log("WARNING", f"novamail domains check failed ({str(e)[:90]}) — continuing")
        available = 1_000_000
    elif fmail_mode:
        mode_lbl = "keyed (60/min)" if FMAIL_API_KEY else "anonymous (30/min per IP)"
        try:
            _fmail_health(api_key=FMAIL_API_KEY, base_url=FMAIL_BASE_URL, impersonate=IMPERSONATE)
            log("SUCCESS", f"connected to Fmail ({FMAIL_BASE_URL}, {mode_lbl})")
        except _FmailError as e:
            if e.status in (401, 403):
                log("ERROR", f"fmail: {e} — check fmail.api_key in mails.json")
                return
            log("WARNING", f"fmail preflight warning ({str(e)[:90]}) — continuing ({mode_lbl})")
        except Exception as e:
            log("WARNING", f"fmail health check failed ({str(e)[:90]}) — continuing ({mode_lbl})")
        available = 1_000_000
    elif draxon_mode:
        mode_lbl = "private" if DRAXON_API_KEY else "public pool"
        try:
            doms = _draxon_fetch_domains(impersonate=IMPERSONATE)
            log("SUCCESS", f"connected to Draxon Mail ({len(doms)} active domains, {mode_lbl})")
        except Exception as e:
            log("WARNING", f"draxon domains check failed ({str(e)[:90]}) — continuing ({mode_lbl})")
        available = 1_000_000
    elif mailcow_mode:
        err = mailcow_config_error()
        if err:
            log("ERROR", f"mailcow: {err}")
            return
        log("NOTE", f"mailcow mode: a new mailbox per account on "
                    f"{len(MC_DOMAINS)} domain(s) @ {MC_API_HOST}")
        if MC_RAISE_LIM:
            _raise_limits_bg()
        available = 1_000_000          # mailboxes are created, so effectively unbounded
    elif MAIL_SOURCE == "mails":
        _mails = load_mails()
        if not _mails:
            log("ERROR", "no mails — put them in input/mails.txt "
                         "(email:password:refresh[:client_id] for hotmails, or "
                         "email:password for a custom domain with mails.imap_server set)")
            return
        available = len(_mails)
        log("NOTE", f"loaded {available} mails from input/mails.txt")
    else:
        log("ERROR", f"unknown mails.json source '{MAIL_SOURCE}' — use 'novamail', 'draxon', 'fmail', 'mails', or 'mailcow'")
        return

    _proxies[:] = load_proxies()
    if USE_PROXY and not _proxies:
        log("ERROR", "use_proxy is on but input/proxies.txt is empty — add proxies "
                     "(host:port:user:pass) or set \"use_proxy\": false in config.json")
        return
    if USE_PROXY:
        total_px = len(_proxies)
        _proxies[:], dead_hosts = _filter_resolvable_proxies(_proxies)
        if dead_hosts and not _proxies:
            log("ERROR", f"proxy check failed — unreachable host(s): {', '.join(dead_hosts)}. "
                         f"Fix input/proxies.txt or set \"use_proxy\": false in config.json")
            return
        if dead_hosts:
            log("WARNING", f"dropped {total_px - len(_proxies)}/{total_px} unreachable proxies: {', '.join(dead_hosts)}")
        log("NOTE", f"loaded {len(_proxies)} proxies")
    else:
        log("WARNING", "proxy disabled — the solver and the account POST share this "
                       "machine's IP; Epic will likely reject the captcha")
    blank()
    plain(Colorate.Color(Colors.cyan,   "  1. Req-Based (NoneCap API)"))
    plain(Colorate.Color(Colors.purple, "  2. Browser-Based (STACK)"))
    solver_mode = ask_int("Mode [1]: ", 1, lo=1, hi=2)
    if solver_mode == 2:
        global _solve_captcha, SOLVER_TIMEOUT, _kill_browsers, _report_solve, _solver_last_error, _SOLVER_ERR
        try:
            from solver.stack_solver import (
                solve_full as _stack_solve_full,
                TASK_TIMEOUT as _stack_timeout,
                kill_all as _stack_kill_all,
            )
            _solve_captcha = _stack_solve_full
            SOLVER_TIMEOUT = _stack_timeout
            _kill_browsers = _stack_kill_all
            _report_solve = lambda *a, **k: False
            _solver_last_error = lambda: ""
            _SOLVER_ERR = ""
            log("INFO", f"mode: Browser-Based (STACK) | timeout={SOLVER_TIMEOUT}s")
        except Exception as _st_exc:
            log("ERROR", f"solver/stack_solver.py could not be imported: {_st_exc}")
            return
    else:
        nonecap_path = os.path.join(_HERE, "nonecapkeys.txt")
        existing_keys = []
        if os.path.isfile(nonecap_path):
            with open(nonecap_path, "r", encoding="utf-8", errors="ignore") as _kf:
                existing_keys = [ln.strip() for ln in _kf if ln.strip() and not ln.strip().startswith("#")]
        if existing_keys:
            log("NOTE", f"loaded {len(existing_keys)} existing NoneCap key(s) from nonecapkeys.txt (press Enter on blank to keep)")
        entered_keys = []
        while True:
            k = input_data(f"NoneCap key #{len(entered_keys) + 1} (blank to finish): ")
            if not k:
                break
            if k not in entered_keys:
                entered_keys.append(k)
        if entered_keys:
            with open(nonecap_path, "w", encoding="utf-8") as _kf:
                _kf.write("\n".join(entered_keys) + "\n")
            from solver.solver import reload_keys as _reload_nonecap_keys
            _key_cnt = _reload_nonecap_keys()
            log("SUCCESS", f"saved {len(entered_keys)} NoneCap key(s) to nonecapkeys.txt ({_key_cnt} valid)")
        elif not existing_keys:
            log("ERROR", "no NoneCap keys provided — cannot run Req-Based mode")
            return
        log("INFO", f"mode: Req-Based (NoneCap) | timeout={SOLVER_TIMEOUT}s")

    default_amount = (
        NOVAMAIL_COUNT if novamail_mode else
        (FMAIL_COUNT if fmail_mode else
         (DRAXON_COUNT if draxon_mode else (MC_COUNT if mailcow_mode else available)))
    )
    amount = ask_int("Number of accounts (0 = infinite): ", default_amount, lo=0,
                     hi=available)
    if amount <= 0:                      # 0 = every mail there is / keep going
        amount = available
    n = ask_int("Threads: ", THREADS_DEFAULT, lo=1, hi=200)
    blank()

    if novamail_mode:
        _novamail_remaining[0] = amount
        _start_novamail_prefetch(min(n, amount))
    elif fmail_mode:
        _fmail_remaining[0] = amount
        _start_fmail_prefetch(min(n, amount))
    elif draxon_mode:
        _draxon_remaining[0] = amount
        _start_draxon_prefetch(min(n, amount))
    elif mailcow_mode:
        _mc_remaining[0] = amount
    else:
        del _mails[amount:]
    n = min(n, amount)

    threads = [Thread(target=worker, daemon=True) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # fast_mode: the create+captcha workers are done, but backgrounded tails may still
    # be verifying / claiming — wait for them, then for the promos
    for t in list(_tail_threads):
        t.join()
    _novamail_stop[0] = True
    _fmail_stop[0] = True
    _draxon_stop[0] = True
    _join_promos()
    log("SUCCESS", f"done | created {success_count} | failed {failed_count}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("WARNING", "interrupted")
    finally:
        # the solver's browsers are our children: close them here so quitting the
        # generator never leaves a hidden Chrome/Brave behind
        try:
            _kill_browsers()
        except Exception:
            pass
