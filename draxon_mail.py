"""Draxon Mail provider — Deadly Epic Gen.

Supports both anonymous public-pool mailboxes (no API key) and private
account-owned mailboxes (Bearer API key via mails.json or DRAXON_KEY env var).
"""

import os
import re
import time
from urllib.parse import quote as _quote

from curl_cffi import requests as curl_requests

DRAXON_BASE_URL = "http://38.87.117.178:8080"
PROMO_RE = re.compile(
    r"https://(?:promos\.discord\.gg|discord\.com/billing/promotions)/[A-Za-z0-9_-]+"
)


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
    """Extract a 6-digit verification OTP from a Draxon Mail message dict."""
    if not isinstance(message, dict):
        return None

    codes = message.get("codes")
    if isinstance(codes, list) and codes:
        for c in codes:
            cs = str(c).strip()
            if re.fullmatch(r"\d{6}", cs):
                return cs
        return str(codes[0]).strip()

    combined = "\n".join([
        str(message.get("subject") or ""),
        str(message.get("preview") or ""),
        str(message.get("text") or ""),
        strip_html(message.get("html") or message.get("body") or ""),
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


def extract_promo_link_from_message(message):
    """Extract a Discord Nitro promo URL from a Draxon Mail message dict."""
    if not isinstance(message, dict):
        return None

    links = message.get("links")
    if isinstance(links, list):
        for link in links:
            hit = PROMO_RE.search(str(link).replace("&amp;", "&"))
            if hit:
                return hit.group(0)

    combined = "\n".join([
        str(message.get("subject") or ""),
        str(message.get("text") or ""),
        str(message.get("html") or message.get("body") or ""),
        str(message.get("preview") or ""),
    ]).replace("&amp;", "&")
    hit = PROMO_RE.search(combined)
    return hit.group(0) if hit else None


def _resolve_api_key(api_key=None):
    k = (api_key or "").strip()
    if k:
        return k
    return (os.environ.get("DRAXON_KEY") or "").strip()


def _auth_headers(is_private=False, api_key=None, with_json=False):
    h = {"Accept": "application/json"}
    if with_json:
        h["Content-Type"] = "application/json"
    key = _resolve_api_key(api_key)
    if is_private and key:
        h["Authorization"] = f"Bearer {key}"
    return h


def _request(method, url, impersonate="chrome", **kw):
    kw.setdefault("impersonate", impersonate)
    return curl_requests.request(method, url, **kw)


def fetch_domains(impersonate="chrome", timeout=15):
    """Fetch active domains from custom mail server or Draxon Mail API."""
    base, cfg_key = _get_draxon_cfg()
    hdrs = {"Accept": "application/json"}
    if _is_custom_mail(base) and cfg_key:
        hdrs["X-API-Key"] = cfg_key
        try:
            r = _request("GET", f"{base}/public/domains", impersonate=impersonate, timeout=timeout, headers=hdrs)
            if r.status_code < 400:
                data = r.json() or {}
                doms = [d for d in (data.get("domains") or []) if isinstance(d, dict) and d.get("name")]
                if doms:
                    return doms
        except Exception:
            pass
        return [{"name": "deadlyguy.shop"}]
    r = _request(
        "GET",
        f"{base}/public/domains",
        impersonate=impersonate,
        timeout=timeout,
        headers=hdrs,
    )
    if r.status_code >= 400:
        raise RuntimeError(f"Draxon domains HTTP {r.status_code}")
    data = r.json() or {}
    domains = [d for d in (data.get("domains") or []) if isinstance(d, dict) and d.get("name")]
    if not domains:
        raise RuntimeError("No active domains returned by Draxon Mail API")
    return domains


def _get_draxon_cfg():
    import json
    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mails.json")
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            d = (json.load(f) or {}).get("draxon") or {}
            base = str(d.get("api_base") or DRAXON_BASE_URL).rstrip("/")
            key = str(d.get("api_key") or "").strip()
            return base, key
    except Exception:
        return DRAXON_BASE_URL, ""

def _is_custom_mail(base):
    return "38.87.117.178" in base or "deadlyguy.shop" in base

def create_mailbox(api_key=None, impersonate="chrome", timeout=15):
    """Create a disposable mailbox on deadlyguy.shop or Draxon Mail."""
    base, cfg_key = _get_draxon_cfg()
    key = _resolve_api_key(api_key) or cfg_key
    if _is_custom_mail(base):
        r = _request(
            "POST",
            f"{base}/generate",
            impersonate=impersonate,
            timeout=timeout,
            headers={"X-API-Key": key, "Accept": "application/json"},
            json={},
        )
        if r.status_code >= 400:
            raise RuntimeError(f"Custom mail HTTP {r.status_code}: {(r.text or '')[:120]}")
        data = r.json() or {}
        addr = (data.get("email") or data.get("address") or "").strip()
        if not addr:
            raise RuntimeError("Custom mail API did not return a mailbox address")
        return {"address": addr, "is_private": True}

    if key:
        r = _request(
            "POST",
            f"{base}/mailboxes",
            impersonate=impersonate,
            timeout=timeout,
            headers=_auth_headers(is_private=True, api_key=key, with_json=True),
            json={"count": 1, "password": "none"},
        )
        if r.status_code >= 400:
            raise RuntimeError(f"Draxon private mailbox HTTP {r.status_code}: {(r.text or '')[:120]}")
        data = r.json() or {}
        items = data.get("data") or []
        item = items[0] if items and isinstance(items[0], dict) else {}
        addr = (item.get("address") or "").strip()
        if not addr:
            raise RuntimeError("Draxon Mail API did not return a mailbox address")
        return {"address": addr, "is_private": True}

    r = _request(
        "POST",
        f"{base}/public/random",
        impersonate=impersonate,
        timeout=timeout,
        headers=_auth_headers(is_private=False, with_json=True),
        json={},
    )
    if r.status_code >= 400:
        raise RuntimeError(f"Draxon public mailbox HTTP {r.status_code}: {(r.text or '')[:120]}")
    data = r.json() or {}
    addr = (data.get("address") or "").strip()
    if not addr:
        raise RuntimeError("Draxon public mailbox endpoint did not return an address")
    return {"id": data.get("id"), "address": addr, "domain": data.get("domain"), "is_private": False}


def list_messages(address, is_private=False, api_key=None, impersonate="chrome", timeout=15):
    """List current messages for a deadlyguy.shop or Draxon mailbox."""
    base, cfg_key = _get_draxon_cfg()
    key = _resolve_api_key(api_key) or cfg_key
    if _is_custom_mail(base):
        r = _request(
            "GET",
            f"{base}/messages?email={_quote(address, safe='')}",
            impersonate=impersonate,
            timeout=timeout,
            headers={"X-API-Key": key, "Accept": "application/json"},
        )
        if r.status_code >= 400:
            raise RuntimeError(f"Custom mail list messages HTTP {r.status_code}")
        data = r.json()
        return data if isinstance(data, list) else ((data or {}).get("data") or [])

    base_path = "mailboxes" if is_private else "public/mailboxes"
    url = f"{base}/{base_path}/{_quote(address, safe='')}/messages"
    r = _request(
        "GET",
        url,
        impersonate=impersonate,
        timeout=timeout,
        headers=_auth_headers(is_private=is_private, api_key=key),
    )
    if r.status_code >= 400:
        raise RuntimeError(f"Draxon list messages HTTP {r.status_code}")
    return (r.json() or {}).get("data") or []


def get_message_by_id(address, message_id, is_private=False, api_key=None, impersonate="chrome", timeout=15):
    """Fetch a full message payload (including html, text, links) by message ID."""
    base_path = "mailboxes" if is_private else "public/mailboxes"
    url = (
        f"{DRAXON_BASE_URL}/{base_path}/{_quote(address, safe='')}"
        f"/messages/{_quote(str(message_id), safe='')}"
    )
    r = _request(
        "GET",
        url,
        impersonate=impersonate,
        timeout=timeout,
        headers=_auth_headers(is_private=is_private, api_key=api_key),
    )
    if r.status_code >= 400:
        return None
    return r.json() or None


def check_promo_link_once(address, is_private=False, api_key=None, impersonate="chrome"):
    """Single-pass check of current Draxon messages for a Discord Nitro promo link."""
    messages = list_messages(address, is_private=is_private, api_key=api_key, impersonate=impersonate)
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        link = extract_promo_link_from_message(msg)
        if link:
            return link
        if msg.get("id"):
            full = get_message_by_id(
                address, msg["id"], is_private=is_private, api_key=api_key, impersonate=impersonate
            )
            link = extract_promo_link_from_message(full)
            if link:
                return link
    return None


def wait_for_message_match(
    address,
    matcher,
    is_private=False,
    api_key=None,
    timeout_sec=120,
    fetch_full=False,
    impersonate="chrome",
):
    """Check existing messages and long-poll /messages/wait until matcher returns a value.

    timeout_sec <= 0 or None waits indefinitely.
    """
    base_path = "mailboxes" if is_private else "public/mailboxes"
    encoded = _quote(address, safe="")
    deadline = (time.time() + int(timeout_sec)) if (timeout_sec and int(timeout_sec) > 0) else None
    seen_ids = set()

    def inspect(msg):
        if not isinstance(msg, dict):
            return None
        direct = matcher(msg)
        if direct:
            return direct
        if fetch_full and msg.get("id"):
            try:
                full = get_message_by_id(
                    address, msg["id"], is_private=is_private, api_key=api_key, impersonate=impersonate
                )
            except Exception:
                full = None
            return matcher(full)
        return None

    while deadline is None or time.time() < deadline:
        try:
            existing = list_messages(
                address, is_private=is_private, api_key=api_key, impersonate=impersonate
            )
            for msg in existing:
                mid = msg.get("id") if isinstance(msg, dict) else None
                if mid and mid in seen_ids:
                    continue
                if mid:
                    seen_ids.add(mid)
                res = inspect(msg)
                if res:
                    return res

            if deadline is not None:
                rem = int(deadline - time.time())
                if rem <= 0:
                    break
                wait_sec = max(1, min(30, rem))
            else:
                wait_sec = 30
            if _is_custom_mail(DRAXON_BASE_URL):
                time.sleep(min(2.5, wait_sec))
                continue
            wait_url = f"{DRAXON_BASE_URL}/{base_path}/{encoded}/messages/wait?timeout={wait_sec}"
            r = _request(
                "GET",
                wait_url,
                impersonate=impersonate,
                timeout=wait_sec + 10,
                headers=_auth_headers(is_private=is_private, api_key=api_key),
            )
            if r.status_code < 400:
                msg = (r.json() or {}).get("message")
                if isinstance(msg, dict):
                    if msg.get("id"):
                        seen_ids.add(msg["id"])
                    res = inspect(msg)
                    if res:
                        return res
            else:
                time.sleep(2.5)
        except Exception:
            if deadline is not None and time.time() >= deadline:
                break
            time.sleep(2.5)

    return None


def wait_for_otp_code(address, is_private=False, api_key=None, timeout_sec=120, impersonate="chrome", skip_codes=None):
    """Long-poll Draxon Mail for an incoming Epic verification OTP."""
    skip = {str(c) for c in (skip_codes or ())}

    def _match(msg):
        code = extract_otp_from_message(msg)
        if code and str(code) not in skip:
            return code
        return None

    return wait_for_message_match(
        address,
        _match,
        is_private=is_private,
        api_key=api_key,
        timeout_sec=timeout_sec,
        fetch_full=True,
        impersonate=impersonate,
    )


def wait_for_promo_link(address, is_private=False, api_key=None, timeout_sec=1800, impersonate="chrome"):
    """Long-poll Draxon Mail for the Discord Nitro promo link emailed by Epic Games."""
    return wait_for_message_match(
        address,
        extract_promo_link_from_message,
        is_private=is_private,
        api_key=api_key,
        timeout_sec=timeout_sec,
        fetch_full=True,
        impersonate=impersonate,
    )
