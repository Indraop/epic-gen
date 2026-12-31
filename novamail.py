"""NovaMail API client (https://mailapi.vexoo.cc/).

Supports:
  - Health & domain discovery (GET /health, GET /v1/domains)
  - Single & bulk mailbox creation (POST /v1/inbox/create, POST /v1/inbox/bulk)
  - Inbox & spam listing + batch polling (POST /v1/inbox, /v1/spam, /v1/inbox/batch)
  - Message fetching (POST /v1/message, /v1/spam/message)
  - Epic OTP extraction and Discord Nitro promo link extraction
"""

import os
import random
import re
import threading
import time
from email.utils import parsedate_to_datetime as _parsedate

from curl_cffi import requests as curl_requests

DEFAULT_BASE_URL = "https://mailapi.vexoo.cc"
DEFAULT_USER_AGENT = "DeadlyPromoGen/1.0"
PROMO_RE = re.compile(
    r"https://(?:promos\.discord\.gg|discord\.com/billing/promotions)/[A-Za-z0-9_-]+"
)
VIEW_MSG_RE = re.compile(r"https://view\.acct\.epicgames\.com/messages/[^\s\"'<>]+")

# Standard keys allow 50 bulk / 25 batch; unlimited keys allow 2000 bulk / 200 batch.
_STD_BULK_CAP = 50
_STD_BATCH_CAP = 25


def _norm_base(base_url=None):
    u = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
    return u or DEFAULT_BASE_URL


def _resolve_api_key(api_key=None):
    k = (api_key or "").strip()
    if k:
        return k
    return (os.environ.get("NOVAMAIL_KEY") or "").strip()


def _headers(api_key=None, with_json=False, auth=True):
    h = {
        "Accept": "application/json",
        "User-Agent": DEFAULT_USER_AGENT,
    }
    if with_json:
        h["Content-Type"] = "application/json"
    if auth:
        key = _resolve_api_key(api_key)
        if key:
            h["Authorization"] = f"Bearer {key}"
    return h


def strip_html(html):
    """Strip style/script tags, HTML tags, and entities into flat text."""
    if not html:
        return ""
    s = str(html)
    s = re.sub(r"(?is)<style.*?</style>", " ", s)
    s = re.sub(r"(?is)<script.*?</script>", " ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"&nbsp;", " ", s, flags=re.I)
    s = re.sub(r"&#\d+;", " ", s)
    s = re.sub(r"&[a-z]+;", " ", s, flags=re.I)
    return re.sub(r"\s+", " ", s)


def extract_otp_from_message(message):
    """Extract a 6-digit Epic verification OTP from a NovaMail message dict."""
    if not isinstance(message, dict):
        return None
    combined = "\n".join([
        str(message.get("subject") or ""),
        strip_html(message.get("body_text") or message.get("text") or message.get("html") or ""),
    ])
    contextual = re.search(
        r"(?:code|otp|verification|verify|pin)[^\d]{0,40}(?<!\d)(\d{6})(?!\d)",
        combined,
        re.I,
    )
    if contextual:
        return contextual.group(1)
    fallback = re.search(r"(?<!\d)(\d{6})(?!\d)", combined)
    return fallback.group(1) if fallback else None


def _fetch_promo_from_view_url(view_url, impersonate="chrome"):
    """Epic's plain-text Nitro mail omits the promo link and points to a hosted HTML copy."""
    for attempt in range(2):
        try:
            r = _raw_request(
                "GET",
                view_url,
                impersonate=impersonate,
                timeout=15,
                allow_redirects=True,
            )
            if r.status_code < 400 and r.text:
                hit = PROMO_RE.search(r.text.replace("&amp;", "&"))
                if hit:
                    return hit.group(0)
        except Exception:
            if attempt == 0:
                time.sleep(0.5)
    return None


def extract_promo_link_from_message(message, impersonate="chrome"):
    """Extract a Discord Nitro promo URL from a NovaMail message dict (resolving Epic's HTML view URL when needed)."""
    if not isinstance(message, dict):
        return None
    combined = "\n".join([
        str(message.get("subject") or ""),
        str(message.get("body_text") or ""),
        str(message.get("text") or ""),
        str(message.get("html") or ""),
    ]).replace("&amp;", "&")
    hit = PROMO_RE.search(combined)
    if hit:
        return hit.group(0)
    view = VIEW_MSG_RE.search(combined)
    if view:
        return _fetch_promo_from_view_url(view.group(0), impersonate=impersonate)
    return None


def _msg_timestamp(message):
    raw = message.get("date") if isinstance(message, dict) else None
    if not raw:
        return 0.0
    try:
        return _parsedate(str(raw)).timestamp()
    except Exception:
        return 0.0


def _err_detail(r):
    try:
        data = r.json() or {}
        if isinstance(data, dict):
            for k in ("detail", "error", "message"):
                if data.get(k):
                    return str(data[k])
    except Exception:
        pass
    return (r.text or "").strip()[:160]


class NovaMailError(RuntimeError):
    def __init__(self, message, status=None, detail=""):
        super().__init__(message)
        self.status = status
        self.detail = detail


_tls = threading.local()


def _session():
    s = getattr(_tls, "session", None)
    if s is None:
        s = curl_requests.Session()
        _tls.session = s
    return s


def _raw_request(method, url, impersonate="chrome", **kw):
    kw.setdefault("impersonate", impersonate)
    try:
        return _session().request(method, url, **kw)
    except Exception:
        _tls.session = curl_requests.Session()
        return _tls.session.request(method, url, **kw)


def _api_request(method, path, api_key=None, base_url=None, impersonate="chrome",
                 json_body=None, auth=True, timeout=15, max_429_retries=6):
    url = f"{_norm_base(base_url)}/{path.lstrip('/')}"
    with_json = json_body is not None
    for attempt in range(max_429_retries + 1):
        kw = {
            "impersonate": impersonate,
            "timeout": timeout,
            "headers": _headers(api_key=api_key, with_json=with_json, auth=auth),
        }
        if with_json:
            kw["json"] = json_body
        r = _raw_request(method, url, **kw)
        if r.status_code == 429 and attempt < max_429_retries:
            retry_after = r.headers.get("Retry-After") or r.headers.get("retry-after")
            try:
                wait_s = max(1.0, min(60.0, float(retry_after)))
            except Exception:
                wait_s = 3.0 * (attempt + 1)
            time.sleep(wait_s + random.uniform(0.15, 0.85))
            continue
        return r
    return r


def check_health(base_url=None, impersonate="chrome", timeout=10):
    """Call GET /health (no auth)."""
    r = _api_request("GET", "/health", base_url=base_url, impersonate=impersonate,
                     auth=False, timeout=timeout, max_429_retries=1)
    if r.status_code >= 400:
        raise NovaMailError(f"NovaMail health HTTP {r.status_code}: {_err_detail(r)}", r.status_code)
    return r.json() or {}


def fetch_domains(api_key=None, base_url=None, impersonate="chrome", timeout=15):
    """Fetch active domains from GET /v1/domains."""
    r = _api_request("GET", "/v1/domains", api_key=api_key, base_url=base_url,
                     impersonate=impersonate, timeout=timeout)
    if r.status_code >= 400:
        detail = _err_detail(r)
        raise NovaMailError(f"NovaMail domains HTTP {r.status_code}: {detail}", r.status_code, detail)
    data = r.json() or {}
    domains = [str(d).strip().lower() for d in (data.get("domains") or []) if str(d).strip()]
    if not domains:
        raise NovaMailError("NovaMail returned no active domains", r.status_code, "no_domains")
    return domains


def create_mailbox(api_key=None, domain=None, local_part=None, base_url=None,
                   impersonate="chrome", timeout=15):
    """Create one mailbox via POST /v1/inbox/create."""
    if not domain:
        domain = fetch_domains(api_key=api_key, base_url=base_url, impersonate=impersonate)[0]
    payload = {"domain": domain}
    if local_part:
        payload["local_part"] = local_part
    r = _api_request("POST", "/v1/inbox/create", api_key=api_key, base_url=base_url,
                     impersonate=impersonate, json_body=payload, timeout=timeout)
    if r.status_code >= 400:
        detail = _err_detail(r)
        raise NovaMailError(f"NovaMail create HTTP {r.status_code}: {detail}", r.status_code, detail)
    data = r.json() or {}
    addr = (data.get("email") or "").strip()
    pw = (data.get("password") or "").strip()
    if not addr or not pw:
        raise NovaMailError("NovaMail create did not return email/password", r.status_code)
    return {"email": addr, "password": pw, "webmail": data.get("webmail", "")}


def create_mailboxes_bulk(api_key=None, count=50, domain=None, prefix=None,
                          base_url=None, impersonate="chrome", timeout=30):
    """Create `count` mailboxes via POST /v1/inbox/bulk (auto-chunks for standard keys)."""
    count = max(1, int(count))
    if not domain:
        domain = fetch_domains(api_key=api_key, base_url=base_url, impersonate=impersonate)[0]

    def _one_chunk(n):
        payload = {"domain": domain, "count": int(n)}
        if prefix:
            payload["prefix"] = str(prefix)
        r = _api_request("POST", "/v1/inbox/bulk", api_key=api_key, base_url=base_url,
                         impersonate=impersonate, json_body=payload, timeout=timeout)
        if r.status_code >= 400:
            detail = _err_detail(r)
            raise NovaMailError(f"NovaMail bulk HTTP {r.status_code}: {detail}", r.status_code, detail)
        data = r.json() or {}
        out = []
        for item in (data.get("mailboxes") or []):
            if isinstance(item, dict) and item.get("email") and item.get("password"):
                out.append({"email": str(item["email"]).strip(),
                            "password": str(item["password"]).strip()})
        return out

    try:
        return _one_chunk(count)
    except NovaMailError as exc:
        if exc.status == 403 and "bulk_requires_unlimited_key" in (exc.detail or "") and count > _STD_BULK_CAP:
            out = []
            rem = count
            while rem > 0:
                take = min(rem, _STD_BULK_CAP)
                out.extend(_one_chunk(take))
                rem -= take
            return out
        raise


def list_messages(address, password, api_key=None, folder="inbox", page=0, per_page=15,
                  base_url=None, impersonate="chrome", timeout=15):
    """List messages in `inbox` or `spam` via POST /v1/inbox or POST /v1/spam."""
    path = "/v1/spam" if folder == "spam" else "/v1/inbox"
    payload = {
        "email": address,
        "password": password,
        "page": int(page),
        "per_page": max(1, min(25, int(per_page))),
    }
    r = _api_request("POST", path, api_key=api_key, base_url=base_url,
                     impersonate=impersonate, json_body=payload, timeout=timeout)
    if r.status_code >= 400:
        detail = _err_detail(r)
        raise NovaMailError(f"NovaMail {path} HTTP {r.status_code}: {detail}", r.status_code, detail)
    return (r.json() or {}).get("messages") or []


def get_message_by_id(address, password, message_id, api_key=None, folder="inbox",
                      base_url=None, impersonate="chrome", timeout=15):
    """Fetch full message body via POST /v1/message or POST /v1/spam/message."""
    path = "/v1/spam/message" if folder == "spam" else "/v1/message"
    payload = {"email": address, "password": password, "id": str(message_id)}
    r = _api_request("POST", path, api_key=api_key, base_url=base_url,
                     impersonate=impersonate, json_body=payload, timeout=timeout)
    if r.status_code == 404:
        return None
    if r.status_code >= 400:
        detail = _err_detail(r)
        raise NovaMailError(f"NovaMail {path} HTTP {r.status_code}: {detail}", r.status_code, detail)
    return r.json() or None


def batch_check_inboxes(mailboxes, api_key=None, folder="inbox", limit=10,
                        base_url=None, impersonate="chrome", timeout=20):
    """Check multiple mailboxes in one request via POST /v1/inbox/batch.
    Returns {email_lower: [msg_dict, ...]}."""
    if not mailboxes:
        return {}

    def _one_batch(chunk):
        payload = {
            "mailboxes": [{"email": m["email"], "password": m["password"]} for m in chunk],
            "folder": folder,
            "limit": max(1, min(25, int(limit))),
        }
        r = _api_request("POST", "/v1/inbox/batch", api_key=api_key, base_url=base_url,
                         impersonate=impersonate, json_body=payload, timeout=timeout)
        if r.status_code >= 400:
            detail = _err_detail(r)
            raise NovaMailError(f"NovaMail batch HTTP {r.status_code}: {detail}", r.status_code, detail)
        out = {}
        for item in ((r.json() or {}).get("results") or []):
            if isinstance(item, dict) and item.get("email"):
                out[str(item["email"]).strip().lower()] = item.get("messages") or []
        return out

    try:
        return _one_batch(mailboxes)
    except NovaMailError as exc:
        if exc.status == 403 and "bulk_requires_unlimited_key" in (exc.detail or "") and len(mailboxes) > _STD_BATCH_CAP:
            merged = {}
            for i in range(0, len(mailboxes), _STD_BATCH_CAP):
                merged.update(_one_batch(mailboxes[i:i + _STD_BATCH_CAP]))
            return merged
        raise


# ── Coalescing batch hub (keeps concurrent worker polling well under rate limits) ──
class _BatchHub:
    def __init__(self, key):
        self.key = key  # (base_url, api_key, folder)
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.pending = {}       # email_lower -> {"email": ..., "password": ...}
        self.cache = {}         # email_lower -> (timestamp, messages)
        self.in_flight = False
        self.batch_ok = True
        self.batch_cap = 200

    def fetch(self, email, password, poll_sec, api_key, base_url, impersonate):
        em_low = email.strip().lower()
        base_url, _, folder = self.key
        now = time.time()
        batch_map = None
        with self.cond:
            cached = self.cache.get(em_low)
            if cached and (now - cached[0]) < max(0.8, poll_sec * 0.5):
                return cached[1]
            if self.batch_ok:
                self.pending[em_low] = {"email": email, "password": password}
                if not self.in_flight:
                    self.in_flight = True
                    # Brief coalescing window so sibling threads land in the same batch call
                    self.cond.wait(timeout=0.08)
                    batch_map = dict(self.pending)
                    self.pending.clear()
                else:
                    # Wait for the active leader's batch to finish
                    deadline = now + 20.0
                    while self.in_flight and time.time() < deadline:
                        self.cond.wait(timeout=0.5)
                    cached2 = self.cache.get(em_low)
                    if cached2 and cached2[0] >= now:
                        return cached2[1]

        if batch_map is not None:
            try:
                items = list(batch_map.values())
                res = {}
                for i in range(0, len(items), self.batch_cap):
                    res.update(batch_check_inboxes(
                        items[i:i + self.batch_cap],
                        api_key=api_key,
                        folder=folder,
                        limit=10,
                        base_url=base_url,
                        impersonate=impersonate,
                    ))
                ts = time.time()
                with self.cond:
                    if len(self.cache) > 500:
                        self.cache = {k: v for k, v in self.cache.items() if ts - v[0] < 60.0}
                    for k in batch_map:
                        self.cache[k] = (ts, res.get(k, []))
                    self.in_flight = False
                    self.cond.notify_all()
                return res.get(em_low, [])
            except NovaMailError as exc:
                with self.cond:
                    if exc.status == 403 and "bulk_requires_unlimited_key" in (exc.detail or ""):
                        self.batch_cap = _STD_BATCH_CAP
                    elif exc.status in (400, 404, 422):
                        # Folder (e.g. spam) unsupported on batch -> fall back to per-mailbox
                        self.batch_ok = False
                    self.in_flight = False
                    self.cond.notify_all()
                if exc.status == 401:
                    raise
            except Exception:
                with self.cond:
                    self.in_flight = False
                    self.cond.notify_all()

        # Direct fallback when batch is unavailable or leader errored
        msgs = list_messages(email, password, api_key=api_key, folder=folder,
                             per_page=15, base_url=base_url, impersonate=impersonate)
        with self.cond:
            self.cache[em_low] = (time.time(), msgs)
        return msgs


_hubs_lock = threading.Lock()
_hubs = {}


def _get_hub(base_url, api_key, folder):
    k = (_norm_base(base_url), _resolve_api_key(api_key), folder)
    with _hubs_lock:
        h = _hubs.get(k)
        if h is None:
            h = _BatchHub(k)
            _hubs[k] = h
        return h


def _list_folder_pooled(address, password, api_key, folder, poll_sec, base_url, impersonate):
    hub = _get_hub(base_url, api_key, folder)
    return hub.fetch(address, password, poll_sec, api_key, base_url, impersonate)


def _poll_messages(address, password, matcher, api_key=None, timeout_sec=120, poll_sec=5,
                   since=None, subject_hints=None, exclude_subject_hints=None,
                   base_url=None, impersonate="chrome"):
    deadline = (time.time() + float(timeout_sec)) if (timeout_sec and float(timeout_sec) > 0) else None
    seen_ids = set()
    poll_sec = max(1.0, float(poll_sec or 5))

    while True:
        for folder in ("inbox", "spam"):
            try:
                msgs = _list_folder_pooled(
                    address, password, api_key, folder, poll_sec, base_url, impersonate
                )
            except NovaMailError as exc:
                if exc.status == 401:
                    raise
                msgs = []
            except Exception:
                msgs = []

            for msg in msgs:
                if not isinstance(msg, dict):
                    continue
                mid = str(msg.get("id") or "")
                key = (folder, mid)
                if mid and key in seen_ids:
                    continue
                if since:
                    ts = _msg_timestamp(msg)
                    if ts and ts < (float(since) - 120):
                        if mid:
                            seen_ids.add(key)
                        continue
                frm = (msg.get("from") or "").lower()
                subj = (msg.get("subject") or "").lower()
                if exclude_subject_hints and any(h in subj for h in exclude_subject_hints):
                    if mid:
                        seen_ids.add(key)
                    continue
                if subject_hints and (frm or subj):
                    if not any(h in frm or h in subj for h in subject_hints):
                        if mid:
                            seen_ids.add(key)
                        continue
                try:
                    full = get_message_by_id(
                        address, password, mid, api_key=api_key, folder=folder,
                        base_url=base_url, impersonate=impersonate,
                    )
                except NovaMailError as exc:
                    if exc.status == 401:
                        raise
                    full = None
                except Exception:
                    full = None
                if full is None:
                    continue
                hit = matcher(full)
                if mid:
                    seen_ids.add(key)
                if hit:
                    return hit

        if deadline is not None:
            left = deadline - time.time()
            if left <= 0:
                break
            time.sleep(min(poll_sec, left))
        else:
            time.sleep(poll_sec)
    return None


def wait_for_otp_code(address, password, api_key=None, timeout_sec=120, poll_sec=4,
                      since=None, skip_codes=None, base_url=None, impersonate="chrome"):
    """Poll NovaMail (inbox + spam) for an incoming Epic verification OTP."""
    skip = {str(c).strip() for c in (skip_codes or ()) if c}

    def _matcher(msg):
        code = extract_otp_from_message(msg)
        return code if (code and code not in skip) else None

    return _poll_messages(
        address, password, _matcher,
        api_key=api_key, timeout_sec=timeout_sec, poll_sec=poll_sec,
        since=since, subject_hints=("epic",),
        base_url=base_url, impersonate=impersonate,
    )


def check_promo_link_once(address, password, api_key=None, base_url=None, impersonate="chrome"):
    """Single-pass check of inbox + spam on NovaMail for a Discord Nitro promo link."""
    for folder in ("inbox", "spam"):
        try:
            msgs = _list_folder_pooled(address, password, api_key, folder, 1.5, base_url, impersonate)
        except NovaMailError as exc:
            if exc.status == 401:
                raise
            msgs = []
        for msg in msgs:
            if not isinstance(msg, dict) or not msg.get("id"):
                continue
            frm = (msg.get("from") or "").lower()
            subj = (msg.get("subject") or "").lower()
            if "verification" in subj:
                continue
            if (frm or subj) and not any(h in frm or h in subj for h in ("epic", "discord", "nitro")):
                continue
            full = get_message_by_id(address, password, msg["id"], api_key=api_key,
                                     folder=folder, base_url=base_url, impersonate=impersonate)
            link = extract_promo_link_from_message(full, impersonate=impersonate)
            if link:
                return link
    return None


def wait_for_promo_link(address, password, api_key=None, timeout_sec=360, poll_sec=30,
                        base_url=None, impersonate="chrome"):
    """Poll NovaMail (inbox + spam) for the Discord Nitro promo link emailed by Epic."""
    return _poll_messages(
        address, password, lambda m: extract_promo_link_from_message(m, impersonate=impersonate),
        api_key=api_key, timeout_sec=timeout_sec, poll_sec=poll_sec,
        since=None, subject_hints=("epic", "discord", "nitro"),
        exclude_subject_hints=("verification",),
        base_url=base_url, impersonate=impersonate,
    )
