"""Sweep the Discord promo links for accounts that do not have one yet.

Reads output/available_promo.txt — the lines main.py writes for every verified
account whose promo link is still outstanding:

    email:account_password                            (own domain / mailcow, read over IMAP)
    email:account_password:M.refresh…:client_id       (hotmail / outlook, read over Graph)

For each one it finds the https://promos.discord.gg/<id> link in the mailbox,
marks it completed with a GET, and records it:

    output/promo_claimed.txt    email:password:<link>
    output/promos.txt           <link>

One pull per run, nothing else: it asks how many threads, sweeps every mailbox in
the file once, and exits. Run it again whenever you want another pull.

As it goes it keeps available_promo.txt clean: duplicates are dropped, and every
address whose link is now in promo_claimed.txt is removed, so each run shrinks the
file down to the mailboxes still waiting. A mailbox with no promo mail yet stays in
the file for the next run, and so does a line the tool cannot read.

    python puller.py                   # ask threads, then pull once
    python puller.py --threads 10      # skip the prompt
    python puller.py --no-complete     # fetch + save the link, don't GET it
    python puller.py --file path.txt   # a different input file

Mailbox settings (IMAP hosts, the Graph client id) come from mails.json, the same
file main.py reads.
"""
import os
import re
import sys
import json
import time
import ctypes
import imaplib
import argparse
import email as _email_mod
from email.header import decode_header as _decode_header, make_header as _make_header
from threading import Lock, Thread
from datetime import datetime

from curl_cffi import requests as curl_requests

from colorama import Fore, init
from pystyle import Colorate, Colors

init(autoreset=True)

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from draxon_mail import check_promo_link_once as _draxon_check_promo
from novamail import check_promo_link_once as _novamail_check_promo

OUTPUT_DIR = os.path.join(_HERE, "output")
os.makedirs(OUTPUT_DIR, exist_ok=True)

DEFAULT_INPUT = os.path.join(OUTPUT_DIR, "available_promo.txt")
CLAIMED_FILE  = os.path.join(OUTPUT_DIR, "promo_claimed.txt")
PROMO_FILE    = os.path.join(OUTPUT_DIR, "promos.txt")

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")
IMPERSONATE = "chrome"


def _load_json(name):
    try:
        with open(os.path.join(_HERE, name), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


_MJ = _load_json("mails.json")


def _sect(key):
    v = _MJ.get(key)
    return v if isinstance(v, dict) else {}


def _imap_cfg(sect, default_server=""):
    port = int(sect.get("imap_port") or 993)
    ssl = bool(sect["imap_ssl"]) if "imap_ssl" in sect else (port != 143)
    return {
        "server":  str(sect.get("imap_server") or default_server or "").strip(),
        "port":    port,
        "ssl":     ssl,
        "folders": [str(f).strip() for f in (sect.get("imap_folders")
                                             or ["INBOX", "Junk"]) if str(f).strip()],
    }


_MAILS_SECT    = _sect("mails")
_MC_SECT       = _sect("mailcow")
_DRAXON_SECT   = _sect("draxon")
_NOVAMAIL_SECT = _sect("novamail")
DRAXON_API_KEY = str(_DRAXON_SECT.get("api_key") or os.environ.get("DRAXON_KEY", "") or "").strip()
NOVAMAIL_API_KEY = str(_NOVAMAIL_SECT.get("api_key") or os.environ.get("NOVAMAIL_KEY", "") or "").strip()
NOVAMAIL_BASE_URL = str(_NOVAMAIL_SECT.get("base_url") or "https://mailapi.vexoo.cc").strip().rstrip("/")
GRAPH_CLIENT_ID = str(_MAILS_SECT.get("graph_client_id")
                      or "9e5f94bc-e8a4-4e73-b8be-63364c29d753").strip()
MAILS_IMAP = _imap_cfg(_MAILS_SECT)
MC_IMAP    = _imap_cfg(_MC_SECT, str(_MC_SECT.get("api_host") or ""))
_mc_doms = _MC_SECT.get("domains") or []
if isinstance(_mc_doms, str):
    _mc_doms = [_mc_doms]
MC_DOMAINS = [str(d).strip().lstrip("@").lstrip(".").lower() for d in _mc_doms if str(d).strip()]

# ── logging ───────────────────────────────────────────────────────────────────
class _C24:
    g = "\033[38;2;80;220;120m"
    r = "\033[38;2;255;95;95m"
    y = "\033[38;2;255;200;70m"
    b = "\033[38;2;100;180;255m"
    p = "\033[38;2;190;140;255m"
    pink = "\033[38;2;255;115;250m"
    c = "\033[38;2;80;220;230m"
    w = "\033[38;2;245;245;245m"
    d = "\033[38;2;160;160;170m"
    x = "\033[0m"
    bold = "\033[1m"


def _tag24(label, col):
    return f"{col}{_C24.bold}[{label}]{_C24.x}"


_RST = _C24.x
_SYM = {
    "SUCCESS": _tag24("OK",   _C24.g),
    "ERROR":   _tag24("ERR",  _C24.r),
    "INFO":    _tag24("INFO", _C24.b),
    "NOTE":    _tag24("INFO", _C24.b),
    "WARNING": _tag24("WARN", _C24.y),
    "UPDATED": _tag24("ADD",  _C24.g),
    "STEP":    _tag24("INFO", _C24.c),
    "DEBUG":   _tag24("..",   _C24.d),
}
_INPUT_TAG = _tag24("IN", _C24.y)
_print_lock = Lock()


def _ts():
    return f"{_C24.d}{datetime.now().strftime('%H:%M:%S')}{_C24.x}"


def log(kind, msg):
    tag = _SYM.get(str(kind).upper(), _tag24(str(kind)[:4].upper(), _C24.d))
    msg = re.sub(r"(\[[^\[\]\x1b]*\])", f"{_C24.d}\\1{_C24.x}", str(msg))
    with _print_lock:
        print(f"{_ts()}  {tag}  {_C24.bold}{_C24.w}{msg}{_C24.x}", flush=True)


def input_data(message):
    """A prompt in the same shape as a log line. Holds the print lock while it waits,
    so a worker line can never land in the middle of what is being typed."""
    with _print_lock:
        return input(f"{_ts()}  {_INPUT_TAG}  {_C24.w}{message}{_C24.x} ").strip()


def blank(n=1):
    """A blank line, taken through the same lock as every other printer."""
    with _print_lock:
        for _ in range(n):
            print(flush=True)


def plain(text=""):
    """An un-decorated line (banner art) under the print lock."""
    with _print_lock:
        print(text, flush=True)


# One tag per milestone, so a run reads down the glyph column instead of a wall of
# identical arrows. Every tag is the same 3 visible chars (<x>) so the text stays
# aligned. First match wins, so the order matters: "captcha failed — retry" has to be
# caught before "captcha ...".
_STEP_TAGS = [
    ("retry",     _tag24("WARN",   _C24.y)),
    ("failed",    _tag24("ERR",    _C24.r)),
    ("creating",  _tag24("ADD",    _C24.b)),
    ("detected",  _tag24("CAP",    _C24.y)),
    ("solved",    _tag24("CAP",    _C24.c)),
    ("created",   _tag24("ADD",    _C24.g)),
    ("verified",  _tag24("OK",     _C24.g)),
    ("purchased", _tag24("NITRO",  _C24.pink)),
    ("nitro",     _tag24("NITRO",  _C24.pink)),
    ("promo",     _tag24("PROMO",  _C24.pink)),
    ("mailbox",   _tag24("AUTH",   _C24.c)),
]
_STEP_DEFAULT = _tag24("INFO", _C24.b)


def _step_tag(text):
    low = str(text).lower()
    for needle, tag in _STEP_TAGS:
        if needle in low:
            return tag
    return _STEP_DEFAULT


def mask_email(addr):
    """Hide the full mailbox address on console output."""
    addr = str(addr or "")
    local, sep, dom = addr.partition("@")
    if not sep:
        return addr
    loc_vis = local[:4] if len(local) > 4 else local[:2]
    host, dot, tld = dom.rpartition(".")
    dom_mask = f"{host[:3]}***.{tld}" if (dot and host) else f"{dom[:3]}***"
    return f"{loc_vis}*****@{dom_mask}"


def step(email, text, arrow=None):
    """One clean milestone line: `<x> <text> --> [<right>]`, the glyph picked from the
    milestone. `right` is the masked mail address by default, or `arrow` when the step
    carries its own value there (the otp code, the promo link). The brackets are
    dimmed so the value itself stays the bright part."""
    right = arrow if arrow is not None else mask_email(email or "")
    with _print_lock:
        print(f"{_ts()}{_step_tag(text)}{text}"
              f" \x1b[38;5;99m-->{_RST} {Fore.LIGHTBLACK_EX}[{Fore.RESET}{right}"
              f"{Fore.LIGHTBLACK_EX}]{Fore.RESET}", flush=True)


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
def _req(method, url, **kw):
    kw.setdefault("impersonate", IMPERSONATE)
    return curl_requests.request(method, url, **kw)


# ── parsing ───────────────────────────────────────────────────────────────────
EMAIL_RE     = re.compile(r"[^\s:|,;]+@[^\s:|,;]+\.[^\s:|,;]+")
MS_TOKEN_RE  = re.compile(r"M\.[A-Za-z0-9._~*!$%\-]{30,}")
UUID_RE      = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
                          r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
PROMO_RE     = re.compile(
    r"https://(?:promos\.discord\.gg|discord\.com/billing/promotions)/[A-Za-z0-9_-]+"
)


def parse_line(line):
    """-> {"email","password","refresh","client_id","kind","is_private","mail_password"} or None.

    kind is "novamail" when tagged :novamail:<mailbox_pw>, "draxon" when tagged
    :draxon[:public|private], "graph" when the line carries an M.… refresh token,
    otherwise "imap" — read with the account password, which for an own-domain /
    mailcow mailbox is the mailbox password too. Tolerant of | or : and of trailing notes."""
    em = EMAIL_RE.search(line)
    if not em:
        return None
    email = em.group(0).lower()
    tok = MS_TOKEN_RE.search(line)
    refresh = tok.group(0) if tok else ""
    cid = UUID_RE.search(line)
    is_novamail = False
    mail_password = ""
    is_draxon = False
    is_private = False
    password = ""
    parts = [p.strip() for p in re.split(r"[|:,;\s]+", line.strip()) if p.strip()]
    skip_next = False
    for i, p in enumerate(parts):
        if skip_next:
            skip_next = False
            continue
        if p.startswith("#"):
            break
        low = p.lower()
        if low == email or p == refresh or (cid and p == cid.group(0)):
            continue
        if low == "novamail":
            is_novamail = True
            if i + 1 < len(parts) and not parts[i + 1].startswith("#"):
                mail_password = parts[i + 1]
                skip_next = True
            continue
        if low == "draxon":
            is_draxon = True
            if i + 1 < len(parts) and parts[i + 1].lower() in ("private", "public"):
                is_private = (parts[i + 1].lower() == "private")
            continue
        if is_draxon and low in ("private", "public"):
            continue
        if low.startswith(("acc_pw=", "pw=")):
            password = password or p.split("=", 1)[-1]
            continue
        if not password:
            password = p
    if email.lower().endswith("@deadlyguy.shop"):
        is_draxon = True
        is_private = True
    kind = "novamail" if is_novamail else ("draxon" if is_draxon else ("graph" if refresh else "imap"))
    return {"email": email, "password": password, "refresh": refresh,
            "client_id": (cid.group(0) if cid else GRAPH_CLIENT_ID),
            "kind": kind, "is_private": is_private, "mail_password": mail_password}


def imap_cfg_for(email):
    """The IMAP host this address lives on: the mailcow one when the domain is one of
    mailcow's, else the mails.json one."""
    dom = email.split("@", 1)[-1].lower()
    if MC_IMAP["server"] and any(dom == d or dom.endswith("." + d) for d in MC_DOMAINS):
        return MC_IMAP
    return MAILS_IMAP if MAILS_IMAP["server"] else MC_IMAP


# ── Microsoft Graph ───────────────────────────────────────────────────────────
def graph_access_token(client_id, refresh_token):
    for scope in ("https://graph.microsoft.com/.default",
                  "https://graph.microsoft.com/Mail.Read offline_access"):
        try:
            r = _req("POST", "https://login.microsoftonline.com/common/oauth2/v2.0/token",
                     data={"client_id": client_id, "grant_type": "refresh_token",
                           "refresh_token": refresh_token, "scope": scope}, timeout=30)
            if r.status_code == 200 and r.json().get("access_token"):
                return r.json()["access_token"]
        except Exception:
            continue
    return None


def graph_promo_link(access_token):
    try:
        r = _req("GET",
                 "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages"
                 "?$top=25&$orderby=receivedDateTime desc"
                 "&$select=subject,from,receivedDateTime,bodyPreview,body",
                 headers={"Authorization": f"Bearer {access_token}"}, timeout=30)
        if r.status_code != 200:
            return None
        for m in r.json().get("value", []):
            body = (m.get("body") or {}).get("content", "") or m.get("bodyPreview", "") or ""
            hit = PROMO_RE.search(body.replace("&amp;", "&"))
            if hit:
                return hit.group(0)
    except Exception:
        return None
    return None


# ── IMAP ──────────────────────────────────────────────────────────────────────
def _imap_open(cfg, addr, password):
    if not cfg.get("server") or not password:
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
    except Exception:
        return None


def _hdr(raw):
    try:
        return str(_make_header(_decode_header(raw or "")))
    except Exception:
        return str(raw or "")


def _body(msg):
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


def imap_promo_link(cfg, addr, password, limit=30):
    """Look for the promo link in the mailbox's configured folders.

    -> (logged_in, link). logged_in False means the mailbox could not be opened at
    all (wrong password, dead host) — a different thing from a mailbox that simply
    has no promo mail yet, which is (True, None)."""
    m = _imap_open(cfg, addr, password)
    if m is None:
        return False, None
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
                blob = (_hdr(msg.get("Subject")) + " " + _body(msg)).replace("&amp;", "&")
                hit = PROMO_RE.search(blob)
                if hit:
                    return True, hit.group(0)
    finally:
        try:
            m.logout()
        except Exception:
            pass
    return True, None


def complete_promo(link):
    try:
        r = _req("GET", link, headers={"User-Agent": USER_AGENT},
                 allow_redirects=True, timeout=45)
        return (200 <= int(r.status_code) < 400), int(r.status_code)
    except Exception:
        return False, None


# ── files ─────────────────────────────────────────────────────────────────────
_wlock = Lock()


def _append(path, line):
    with _wlock:
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception as e:
            log("WARNING", f"could not append {os.path.basename(path)}: {str(e)[:100]}")


def already_done():
    """Addresses already recorded in promo_claimed.txt, so a dupe is never kept."""
    done = set()
    try:
        with open(CLAIMED_FILE, "r", encoding="utf-8", errors="ignore") as f:
            for l in f:
                m = EMAIL_RE.search(l)
                if m:
                    done.add(m.group(0).lower())
    except FileNotFoundError:
        pass
    return done


def read_input(path):
    """-> (rows, dupes). rows is every line of the file, in order, as
    {"raw", "entry"} — entry is None for a line this tool cannot parse (no address),
    and such a line is carried through every rewrite untouched rather than dropped.
    A repeat address is counted in `dupes` and marked for removal."""
    rows, seen, dupes = [], set(), 0
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                raw = line.rstrip("\n")
                s = raw.strip()
                if not s:
                    continue
                if s.startswith("#"):
                    rows.append({"raw": raw, "entry": None})
                    continue
                e = parse_line(s)
                if not e:
                    rows.append({"raw": raw, "entry": None})
                    continue
                if e["email"] in seen:
                    dupes += 1
                    continue                 # drop the repeat, keep the first
                seen.add(e["email"])
                rows.append({"raw": raw, "entry": e})
    except FileNotFoundError:
        pass
    return rows, dupes


def rewrite_input(path, rows, drop=()):
    """Write the file back: every row in order, minus the addresses in `drop`. Rows
    this tool could not parse are always kept. Atomic, and the os.replace is retried —
    on Windows an indexer / AV / an open editor locks the file for a moment."""
    drop = set(drop)
    lines = [r["raw"] for r in rows
             if r["entry"] is None or r["entry"]["email"] not in drop]
    with _wlock:
        tmp = f"{path}.{int(time.time() * 1000)}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("".join(l + "\n" for l in lines))
            for attempt in range(8):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:
                    if attempt == 7:
                        raise
                    time.sleep(0.15)
        except Exception as e:
            log("WARNING", f"could not rewrite {os.path.basename(path)}: {str(e)[:100]}")
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass


# ── sweep ─────────────────────────────────────────────────────────────────────
# found   = promo link read and recorded (removed from the input file)
# pending = mailbox reachable, the promo mail simply is not there yet (kept)
# dead    = mailbox unreadable: revoked token, wrong password, no IMAP host (kept)
_counts = {"found": 0, "pending": 0, "dead": 0}
_clock = Lock()
_totals = {"found": 0, "dead": 0}


def _bump(key):
    with _clock:
        _counts[key] += 1
        if key in _totals:
            _totals[key] += 1


def sweep_one(entry, do_complete, found):
    email, password = entry["email"], entry["password"]
    if entry["kind"] == "novamail":
        if not NOVAMAIL_API_KEY:
            _bump("dead")
            log("WARNING", f"novamail.api_key missing --> [{mask_email(email)}]")
            return
        try:
            link = _novamail_check_promo(
                email,
                entry.get("mail_password") or password,
                api_key=NOVAMAIL_API_KEY,
                base_url=NOVAMAIL_BASE_URL,
                impersonate=IMPERSONATE,
            )
        except Exception as e:
            _bump("dead")
            log("WARNING", f"novamail check failed ({str(e)[:60]}) --> [{mask_email(email)}]")
            return
    elif entry["kind"] == "draxon":
        try:
            link = _draxon_check_promo(
                email,
                is_private=bool(entry.get("is_private")),
                api_key=DRAXON_API_KEY,
                impersonate=IMPERSONATE,
            )
        except Exception as e:
            _bump("dead")
            log("WARNING", f"draxon check failed ({str(e)[:60]}) --> [{mask_email(email)}]")
            return
    elif entry["kind"] == "graph":
        at = graph_access_token(entry["client_id"], entry["refresh"])
        if not at:
            _bump("dead")
            log("WARNING", f"mailbox dead / token revoked --> [{mask_email(email)}]")
            return
        link = graph_promo_link(at)
    else:
        if not password:
            _bump("dead")
            log("WARNING", f"missing password / refresh token --> [{mask_email(email)}]")
            return
        cfg = imap_cfg_for(email)
        if not cfg["server"]:
            _bump("dead")
            log("WARNING", f"no IMAP host --> [{mask_email(email)}]")
            return
        logged_in, link = imap_promo_link(cfg, email, password)
        if not logged_in:
            _bump("dead")
            log("WARNING", f"imap login failed --> [{mask_email(email)}] @ {cfg['server']}")
            return
    if not link:
        _bump("pending")
        log("NOTE", f"no promo yet --> [{mask_email(email)}]")
        return
    status = None
    if do_complete:
        ok, status = complete_promo(link)
        if not ok:
            log("WARNING", f"link found but not completed [{status}] --> [{mask_email(email)}]")
    _append(CLAIMED_FILE, f"{email}:{password}:{link}")
    _append(PROMO_FILE, link)
    _bump("found")
    with _clock:
        found.add(email)
    step(email, "successfully retrieved promo link", arrow=mask_link(link))


def pull(path, threads, do_complete):
    """Sweep every waiting mailbox once. -> how many are still in the file afterwards."""
    for k in _counts:
        _counts[k] = 0
    done = already_done()
    rows, dupes = read_input(path)
    entries = [r["entry"] for r in rows if r["entry"]]

    # clean the file up front: drop the duplicates read_input already skipped, and
    # anything whose link is already in promo_claimed.txt
    stale = {e["email"] for e in entries if e["email"] in done}
    if dupes or stale:
        rewrite_input(path, rows, stale)
        rows, _ = read_input(path)
        entries = [r["entry"] for r in rows if r["entry"]]

    todo = [e for e in entries if e["email"] not in done]
    if not todo:
        return 0

    found = set()
    work = list(todo)
    wlock = Lock()

    def worker():
        while True:
            with wlock:
                if not work:
                    return
                item = work.pop()
            try:
                sweep_one(item, do_complete, found)
            except Exception as e:
                _bump("pending")
                log("WARNING", f"sweep error --> [{mask_email(item.get('email'))}] ({str(e)[:60]})")

    ts = [Thread(target=worker, daemon=True) for _ in range(max(1, threads))]
    for t in ts:
        t.start()
    for t in ts:
        t.join()

    # drop the ones that just succeeded from the input file
    if found:
        rows, _ = read_input(path)
        rewrite_input(path, rows, found)
        rows, _ = read_input(path)

    left = len([r for r in rows if r["entry"] and r["entry"]["email"] not in found])
    log("SUCCESS", f"done | promos {_counts['found']} | pending {_counts['pending']} | "
                   f"dead {_counts['dead']}")
    return left


# ── console ───────────────────────────────────────────────────────────────────
def clear_screen():
    os.system("cls" if os.name == "nt" else "clear")


def set_console_title(title="Deadly Promo Puller v1 | @Deadly_1769"):
    try:
        if os.name == "nt":
            ctypes.windll.kernel32.SetConsoleTitleW(title)
    except Exception:
        pass


def print_ascii_logo():
    art_lines = [
        " ██████╗ ███████╗ █████╗ ██████╗ ██╗  ██╗   ██╗",
        " ██╔══██╗██╔════╝██╔══██╗██╔══██╗██║  ╚██╗ ██╔╝",
        " ██║  ██║█████╗  ███████║██║  ██║██║   ╚████╔╝ ",
        " ██║  ██║██╔══╝  ██╔══██║██║  ██║██║    ╚██╔╝  ",
        " ██████╔╝███████╗██║  ██║██████╔╝███████╗██║   ",
        " ╚═════╝ ╚══════╝╚═╝  ╚═╝╚═════╝ ╚══════╝╚═╝   ",
    ]
    width = max(len(l) for l in art_lines)
    title = "Deadly Promo Puller  |  @Deadly_1769"
    pad = " " * max(0, (width - len(title)) // 2)
    colored = "\n".join(f"{_C24.p}{_C24.bold}{ln}{_C24.x}" for ln in art_lines)
    plain(f"\n{colored}\n{_C24.bold}{_C24.w}{pad}{title}{_C24.x}\n")
    set_console_title("Deadly Promo Puller v1 | @Deadly_1769")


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


_start_time = time.time()


def _title_updater(total):
    while True:
        up = int(time.time() - _start_time)
        h, rem = divmod(up, 3600)
        m, s = divmod(rem, 60)
        with _clock:
            found, dead = _totals["found"], _totals["dead"]
            pending = _counts["pending"]
        set_console_title(f"Deadly Promo Puller v1 | @Deadly_1769 | Uptime: {h:02d}:{m:02d}:{s:02d} | "
                          f"Mailboxes: {total} | Promos: {found} | Pending: {pending} | "
                          f"Dead: {dead}")
        time.sleep(1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default=DEFAULT_INPUT)
    # left at None so the UI asks; pass the flag to skip the prompt
    ap.add_argument("--threads", type=int, default=None)
    ap.add_argument("--no-complete", action="store_true",
                    help="fetch + save the link but don't GET it")
    ap.add_argument("--yes", action="store_true", help="take the defaults, ask nothing")
    args = ap.parse_args()

    clear_screen()
    set_console_title()
    print_ascii_logo()

    do_complete = not args.no_complete
    rows, dupes = read_input(args.file)
    entries = [r["entry"] for r in rows if r["entry"]]
    done = already_done()
    todo = [e for e in entries if e["email"] not in done]

    log("NOTE", f"loaded {len(todo)} mailboxes from "
                f"output/{os.path.basename(args.file)}")
    log("NOTE", f"{len(done)} promos already claimed")
    if not todo:
        log("SUCCESS", "nothing to sweep — every mailbox in the file is already claimed")
        return

    interactive = not args.yes
    blank()
    if args.threads is not None:
        threads = max(1, args.threads)
    elif interactive:
        threads = ask_int("Threads: ", min(5, len(todo)), lo=1, hi=100)
        blank()                      # only when a prompt actually took a line
    else:
        threads = min(5, len(todo))

    Thread(target=_title_updater, args=(len(todo),), daemon=True).start()

    left = pull(args.file, threads, do_complete)
    if left:
        log("NOTE", f"{left} mailbox(es) still waiting — kept in "
                    f"{os.path.basename(args.file)}, run puller.py again later")
    else:
        log("SUCCESS", "every mailbox in the file is swept")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        blank()
        log("WARNING", "interrupted")
        sys.exit(0)
