"""Fmail REST API client (https://fmail.bd/developers).

Supports:
  - Reachability check via inbox status probe (GET /inboxes/:address/messages)
  - Disposable inbox creation (POST /inboxes, optional localpart)
  - Inbox listing (GET /inboxes/:address/messages)
  - Full message fetching (GET /inboxes/:address/messages/:id)
  - Epic OTP extraction and Discord Nitro promo link extraction

Anonymous usage needs no API key (30 req/min per IP). Passing a Bearer key
(`fmail_live_...` via mails.json or FMAIL_KEY env var) raises the limit to 60/min.
"""

import os
import random
import re
import threading
import time
from email.utils import parsedate_to_datetime as _parsedate
from urllib.parse import quote as _quote

from curl_cffi import requests as curl_requests

DEFAULT_BASE_URL = "https://fmail.bd/api/v1"
DEFAULT_USER_AGENT = "JaxxyPromoGen/1.0"
PROMO_RE = re.compile(
    r"https://(?:promos\.discord\.gg|discord\.com/billing/promotions)/[A-Za-z0-9_-]+"
)
VIEW_MSG_RE = re.compile(r"https://view\.acct\.epicgames\.com/messages/[^\s\"'<>]+")


def _norm_base(base_url=None):
    u = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
    return u or DEFAULT_BASE_URL


def _resolve_api_key(api_key=None):
    k = (api_key or "").strip()
    if k:
        return k
    return (os.environ.get("FMAIL_KEY") or "").strip()


def _headers(api_key=None, with_json=False):
    h = {
        "Accept": "application/json",
        "User-Agent": DEFAULT_USER_AGENT,
    }
    if with_json:
        h["Content-Type"] = "application/json"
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
    """Extract a 6-digit Epic verification OTP from a Fmail message dict."""
    if not isinstance(message, dict):
        return None
    combined = "\n".join([
        str(message.get("subject") or ""),
        str(message.get("textBody") or message.get("text") or ""),
        strip_html(message.get("htmlBody") or message.get("html") or ""),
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


def _fetch_promo_from_view_url(view_url, impersonate="chrome", proxy=None):
    """Epic's plain-text Nitro mail omits the promo link and points to a hosted HTML copy."""
    for attempt in range(2):
        try:
            r = _raw_request(
                "GET",
                view_url,
                impersonate=impersonate,
                timeout=15,
                allow_redirects=True,
                proxy=proxy,
            )
            if r.status_code < 400 and r.text:
                hit = PROMO_RE.search(r.text.replace("&amp;", "&"))
                if hit:
                    return hit.group(0)
        except Exception:
            if attempt == 0:
                time.sleep(0.5)
    return None


def extract_promo_link_from_message(message, impersonate="chrome", proxy=None):
    """Extract a Discord Nitro promo URL from a Fmail message dict (resolving Epic's HTML view URL when needed)."""
    if not isinstance(message, dict):
        return None
    combined = "\n".join([
        str(message.get("subject") or ""),
        str(message.get("textBody") or ""),
        str(message.get("htmlBody") or ""),
        str(message.get("text") or ""),
        str(message.get("html") or ""),
    ]).replace("&amp;", "&")
    hit = PROMO_RE.search(combined)
    if hit:
        return hit.group(0)
    view = VIEW_MSG_RE.search(combined)
    if view:
        return _fetch_promo_from_view_url(view.group(0), impersonate=impersonate, proxy=proxy)
    return None


def _msg_timestamp(message):
    if not isinstance(message, dict):
        return 0.0
    raw = message.get("receivedAt") or message.get("date")
    if raw is None or raw == "":
        return 0.0
    if isinstance(raw, (int, float)):
        v = float(raw)
        return (v / 1000.0) if v > 1e12 else v
    s = str(raw).strip()
    if s.isdigit():
        v = float(s)
        return (v / 1000.0) if v > 1e12 else v
    try:
        return _parsedate(s).timestamp()
    except Exception:
        return 0.0


def _err_detail(r):
    try:
        data = r.json() or {}
        if isinstance(data, dict):
            for k in ("error", "message", "detail"):
                if data.get(k):
                    return str(data[k])
    except Exception:
        pass
    return (r.text or "").strip()[:160]


class FmailError(RuntimeError):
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


def _raw_request(method, url, impersonate="chrome", proxy=None, **kw):
    kw.setdefault("impersonate", impersonate)
    if proxy:
        kw["proxy"] = proxy
    try:
        return _session().request(method, url, **kw)
    except Exception:
        _tls.session = curl_requests.Session()
        return _tls.session.request(method, url, **kw)


def _api_request(method, path, api_key=None, base_url=None, impersonate="chrome",
                 json_body=None, timeout=15, max_429_retries=6, proxy=None, proxy_fn=None):
    url = f"{_norm_base(base_url)}/{path.lstrip('/')}"
    with_json = json_body is not None
    cur_proxy = proxy
    for attempt in range(max_429_retries + 1):
        kw = {
            "impersonate": impersonate,
            "timeout": timeout,
            "headers": _headers(api_key=api_key, with_json=with_json),
        }
        if cur_proxy:
            kw["proxy"] = cur_proxy
        if with_json:
            kw["json"] = json_body
        r = _raw_request(method, url, **kw)
        if r.status_code == 429 and attempt < max_429_retries:
            if proxy_fn is not None:
                try:
                    nxt = proxy_fn()
                    if nxt:
                        cur_proxy = nxt
                        time.sleep(0.25)
                        continue
                except Exception:
                    pass
            retry_after = r.headers.get("Retry-After") or r.headers.get("retry-after")
            try:
                wait_s = max(1.0, min(60.0, float(retry_after)))
            except Exception:
                wait_s = 3.0 * (attempt + 1)
            time.sleep(wait_s + random.uniform(0.15, 0.85))
            continue
        return r
    return r


def check_health(api_key=None, base_url=None, impersonate="chrome", timeout=10, proxy=None):
    """Verify Fmail API reachability via a read-only inbox probe."""
    r = _api_request(
        "GET",
        "/inboxes/_health_check_probe@fmail.bd/messages",
        api_key=api_key,
        base_url=base_url,
        impersonate=impersonate,
        timeout=timeout,
        max_429_retries=1,
        proxy=proxy,
    )
    if r.status_code >= 400:
        raise FmailError(f"Fmail health HTTP {r.status_code}: {_err_detail(r)}", r.status_code)
    data = r.json()
    if not isinstance(data, dict) or "messages" not in data:
        raise FmailError("Fmail health returned unexpected payload", r.status_code)
    return data


def create_mailbox(api_key=None, localpart=None, base_url=None,
                   impersonate="chrome", timeout=15, proxy=None, proxy_fn=None):
    """Create a disposable inbox via POST /inboxes."""
    payload = {"localpart": str(localpart).strip()} if localpart else {}
    r = _api_request(
        "POST",
        "/inboxes",
        api_key=api_key,
        base_url=base_url,
        impersonate=impersonate,
        json_body=payload,
        timeout=timeout,
        proxy=proxy,
        proxy_fn=proxy_fn,
    )
    if r.status_code >= 400:
        detail = _err_detail(r)
        raise FmailError(f"Fmail create HTTP {r.status_code}: {detail}", r.status_code, detail)
    data = r.json() or {}
    addr = (data.get("address") or data.get("email") or "").strip()
    if not addr:
        raise FmailError("Fmail create did not return address", r.status_code)
    return {
        "address": addr,
        "email": addr,
        "domain": (data.get("domain") or addr.split("@", 1)[-1]).strip(),
        "expires_at": data.get("expiresAt"),
    }


def list_messages(address, api_key=None, base_url=None, impersonate="chrome",
                  timeout=15, proxy=None, proxy_fn=None):
    """List inbox messages (newest first) via GET /inboxes/:address/messages."""
    path = f"/inboxes/{_quote(address.strip(), safe='')}/messages"
    r = _api_request(
        "GET",
        path,
        api_key=api_key,
        base_url=base_url,
        impersonate=impersonate,
        timeout=timeout,
        proxy=proxy,
        proxy_fn=proxy_fn,
    )
    if r.status_code >= 400:
        detail = _err_detail(r)
        raise FmailError(f"Fmail messages HTTP {r.status_code}: {detail}", r.status_code, detail)
    data = r.json() or {}
    return data.get("messages") or []


def get_message_by_id(address, message_id, api_key=None, base_url=None,
                      impersonate="chrome", timeout=15, proxy=None, proxy_fn=None):
    """Fetch full message body via GET /inboxes/:address/messages/:id."""
    path = (
        f"/inboxes/{_quote(address.strip(), safe='')}"
        f"/messages/{_quote(str(message_id), safe='')}"
    )
    r = _api_request(
        "GET",
        path,
        api_key=api_key,
        base_url=base_url,
        impersonate=impersonate,
        timeout=timeout,
        proxy=proxy,
        proxy_fn=proxy_fn,
    )
    if r.status_code == 404:
        return None
    if r.status_code >= 400:
        detail = _err_detail(r)
        raise FmailError(f"Fmail message HTTP {r.status_code}: {detail}", r.status_code, detail)
    data = r.json() or {}
    if isinstance(data, dict) and isinstance(data.get("message"), dict):
        return data["message"]
    return data if isinstance(data, dict) else None


def _poll_messages(address, matcher, api_key=None, timeout_sec=120, poll_sec=4,
                   since=None, subject_hints=None, exclude_subject_hints=None,
                   base_url=None, impersonate="chrome", proxy=None, proxy_fn=None):
    deadline = (time.time() + float(timeout_sec)) if (timeout_sec and float(timeout_sec) > 0) else None
    seen_ids = set()
    poll_sec = max(2.0, float(poll_sec or 4))

    while True:
        cur_proxy = proxy
        if cur_proxy is None and proxy_fn is not None:
            try:
                cur_proxy = proxy_fn()
            except Exception:
                cur_proxy = None
        try:
            msgs = list_messages(
                address, api_key=api_key, base_url=base_url,
                impersonate=impersonate, proxy=cur_proxy, proxy_fn=proxy_fn,
            )
        except FmailError as exc:
            if exc.status in (401, 403):
                raise
            msgs = []
        except Exception:
            msgs = []

        for msg in msgs:
            if not isinstance(msg, dict):
                continue
            mid = str(msg.get("id") or "")
            if mid and mid in seen_ids:
                continue
            if since:
                ts = _msg_timestamp(msg)
                if ts and ts < (float(since) - 120):
                    if mid:
                        seen_ids.add(mid)
                    continue
            frm = (msg.get("from") or "").lower()
            subj = (msg.get("subject") or "").lower()
            if exclude_subject_hints and any(h in subj for h in exclude_subject_hints):
                if mid:
                    seen_ids.add(mid)
                continue
            if subject_hints and (frm or subj):
                if not any(h in frm or h in subj for h in subject_hints):
                    if mid:
                        seen_ids.add(mid)
                    continue
            try:
                full = get_message_by_id(
                    address, mid, api_key=api_key, base_url=base_url,
                    impersonate=impersonate, proxy=cur_proxy, proxy_fn=proxy_fn,
                )
            except FmailError as exc:
                if exc.status in (401, 403):
                    raise
                full = None
            except Exception:
                full = None
            if full is None:
                continue
            hit = matcher(full)
            if mid:
                seen_ids.add(mid)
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


def wait_for_otp_code(address, api_key=None, timeout_sec=120, poll_sec=4,
                      since=None, skip_codes=None, base_url=None,
                      impersonate="chrome", proxy=None, proxy_fn=None):
    """Poll Fmail for an incoming Epic verification OTP."""
    skip = {str(c).strip() for c in (skip_codes or ()) if c}

    def _matcher(msg):
        code = extract_otp_from_message(msg)
        return code if (code and code not in skip) else None

    return _poll_messages(
        address, _matcher,
        api_key=api_key, timeout_sec=timeout_sec, poll_sec=poll_sec,
        since=since, subject_hints=("epic",),
        base_url=base_url, impersonate=impersonate,
        proxy=proxy, proxy_fn=proxy_fn,
    )


def check_promo_link_once(address, api_key=None, base_url=None,
                          impersonate="chrome", proxy=None, proxy_fn=None):
    """Single-pass check of a Fmail inbox for a Discord Nitro promo link."""
    msgs = list_messages(
        address, api_key=api_key, base_url=base_url,
        impersonate=impersonate, proxy=proxy, proxy_fn=proxy_fn,
    )
    for msg in msgs:
        if not isinstance(msg, dict) or not msg.get("id"):
            continue
        frm = (msg.get("from") or "").lower()
        subj = (msg.get("subject") or "").lower()
        if "verification" in subj:
            continue
        if (frm or subj) and not any(h in frm or h in subj for h in ("epic", "discord", "nitro")):
            continue
        full = get_message_by_id(
            address, msg["id"], api_key=api_key, base_url=base_url,
            impersonate=impersonate, proxy=proxy, proxy_fn=proxy_fn,
        )
        link = extract_promo_link_from_message(full, impersonate=impersonate, proxy=proxy)
        if link:
            return link
    return None


def wait_for_promo_link(address, api_key=None, timeout_sec=360, poll_sec=10,
                        base_url=None, impersonate="chrome", proxy=None, proxy_fn=None):
    """Poll Fmail for the Discord Nitro promo link emailed by Epic."""
    return _poll_messages(
        address,
        lambda m: extract_promo_link_from_message(m, impersonate=impersonate, proxy=proxy),
        api_key=api_key, timeout_sec=timeout_sec, poll_sec=poll_sec,
        since=None, subject_hints=("epic", "discord", "nitro"),
        exclude_subject_hints=("verification",),
        base_url=base_url, impersonate=impersonate,
        proxy=proxy, proxy_fn=proxy_fn,
    )
