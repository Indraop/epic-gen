"""Compatibility client wrapping httpcloak.Session for main.py."""

import re
from urllib.parse import urlparse

import httpcloak


def versions():
    """Return sorted list of supported Chrome major versions from httpcloak."""
    found = set()
    for name in httpcloak.available_presets():
        m = re.match(r"^chrome-(\d+)(?:-windows)?$", name)
        if m:
            found.add(int(m.group(1)))
    return sorted(found) if found else [148]


def _pick_preset(chrome, os_name):
    presets = httpcloak.available_presets()
    os_suffix = f"-{os_name.lower()}" if os_name else ""
    candidates = []
    if chrome is not None:
        if os_suffix:
            candidates.append(f"chrome-{chrome}{os_suffix}")
        candidates.append(f"chrome-{chrome}")
    if os_suffix:
        candidates.append(f"chrome-latest{os_suffix}")
    candidates.append("chrome-latest")
    for p in candidates:
        if p in presets:
            return p
    return "chrome-latest"


def _domain_matches(cookie_domain, target_domain):
    if not target_domain:
        return True
    cd = (cookie_domain or "").lstrip(".").lower()
    td = target_domain.lstrip(".").lower()
    if not cd:
        return False
    return td == cd or td.endswith("." + cd)


def _site_relation(source_url, target_url):
    if not source_url:
        return "none"
    s = urlparse(source_url)
    t = urlparse(target_url)
    if s.scheme == t.scheme and s.netloc == t.netloc:
        return "same-origin"
    s_host = (s.hostname or "").lower()
    t_host = (t.hostname or "").lower()
    s_base = ".".join(s_host.split(".")[-2:]) if "." in s_host else s_host
    t_base = ".".join(t_host.split(".")[-2:]) if "." in t_host else t_host
    if s_base and s_base == t_base:
        return "same-site"
    return "cross-site"


class _CookieJarWrapper:
    """Dict-like cookie jar facade over httpcloak.Session cookie methods."""

    def __init__(self, session):
        self._session = session

    def _all(self):
        try:
            return list(self._session.get_cookies_detailed())
        except Exception:
            return []

    def get(self, name, default=None, domain=None, path=None):
        best = None
        for c in self._all():
            if c.name != name:
                continue
            if path is not None and getattr(c, "path", "/") != path:
                continue
            if not _domain_matches(c.domain, domain):
                continue
            if best is None or len((c.domain or "").lstrip(".")) > len((best.domain or "").lstrip(".")):
                best = c
        return best.value if best is not None else default

    def set(self, name, value, domain="", path="/", secure=False,
            http_only=False, same_site="", max_age=0, expires=None):
        self._session.set_cookie(
            name,
            value,
            domain=domain,
            path=path,
            secure=secure,
            http_only=http_only,
            same_site=same_site,
            max_age=max_age,
            expires=expires,
        )

    def delete(self, name, domain="", path="/"):
        try:
            self._session.delete_cookie(name, domain or "")
        except Exception:
            pass

    def clear(self):
        try:
            self._session.clear_cookies()
        except Exception:
            pass

    def get_dict(self, domain=None, path=None):
        out = {}
        for c in sorted(self._all(), key=lambda x: len((x.domain or "").lstrip("."))):
            if not _domain_matches(c.domain, domain):
                continue
            if path is not None and getattr(c, "path", "/") != path:
                continue
            out[c.name] = c.value
        return out

    def __iter__(self):
        return iter(self._all())

    def __len__(self):
        return len(self._all())

    def __bool__(self):
        return bool(self._all())


class Client:
    """Browser-like HTTP client backed by httpcloak.Session."""

    def __init__(self, chrome=None, os="windows", headers=None, proxy=None,
                 timeout=30, accept_language=None, **kwargs):
        preset = _pick_preset(chrome, os)
        self._timeout = max(1, int(round(timeout or 30)))
        self._session = httpcloak.Session(
            preset=preset,
            proxy=proxy or None,
            timeout=self._timeout,
            **kwargs,
        )
        self._default_headers = {}
        if headers:
            self._default_headers.update({k: v for k, v in headers.items() if v is not None})
        if accept_language and not any(k.lower() == "accept-language" for k in self._default_headers):
            self._default_headers["accept-language"] = accept_language
        self.cookies = _CookieJarWrapper(self._session)

    def _merge_headers(self, extra):
        merged = dict(self._default_headers)
        if extra:
            lower_map = {k.lower(): k for k in merged}
            for k, v in extra.items():
                if v is None:
                    continue
                existing = lower_map.get(k.lower())
                if existing and existing != k:
                    del merged[existing]
                merged[k] = str(v)
        return merged

    def request(self, method, url, kind=None, page=None, referer=None,
                user_activation=False, headers=None, follow_redirects=None,
                max_redirects=None, timeout=None, **kwargs):
        merged = self._merge_headers(headers)
        lower_keys = {k.lower() for k in merged}

        if follow_redirects is not None and "allow_redirects" not in kwargs:
            kwargs["allow_redirects"] = follow_redirects
        if timeout is not None:
            kwargs["timeout"] = max(1, int(round(timeout)))
        else:
            kwargs["timeout"] = self._timeout

        page_url = None
        if page is not None:
            page_url = page.url if hasattr(page, "url") else str(page)

        ref = referer or page_url
        if ref and "referer" not in lower_keys:
            merged["referer"] = ref
            lower_keys.add("referer")

        if method.upper() in ("POST", "PUT", "PATCH", "DELETE") and ref and "origin" not in lower_keys:
            parsed = urlparse(ref)
            if parsed.scheme and parsed.netloc:
                merged["origin"] = f"{parsed.scheme}://{parsed.netloc}"
                lower_keys.add("origin")

        fetch_mode = kwargs.pop("fetch_mode", None)
        if kind in ("navigate", "navigate_renderer"):
            fetch_mode = fetch_mode or "navigate"
            if "sec-fetch-site" not in lower_keys:
                merged["sec-fetch-site"] = _site_relation(ref, url)
            if "sec-fetch-mode" not in lower_keys:
                merged["sec-fetch-mode"] = "navigate"
            if "sec-fetch-dest" not in lower_keys:
                merged["sec-fetch-dest"] = "document"
            if user_activation and "sec-fetch-user" not in lower_keys:
                merged["sec-fetch-user"] = "?1"
        elif kind in ("fetch", "fetch_post", "xhr"):
            fetch_mode = fetch_mode or "cors"
            if "sec-fetch-site" not in lower_keys:
                merged["sec-fetch-site"] = _site_relation(ref, url)
            if "sec-fetch-mode" not in lower_keys:
                merged["sec-fetch-mode"] = "cors"
            if "sec-fetch-dest" not in lower_keys:
                merged["sec-fetch-dest"] = "empty"

        return self._session.request(
            method.upper(),
            url,
            headers=merged,
            fetch_mode=fetch_mode,
            **kwargs,
        )

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    def put(self, url, **kwargs):
        return self.request("PUT", url, **kwargs)

    def delete(self, url, **kwargs):
        return self.request("DELETE", url, **kwargs)

    def patch(self, url, **kwargs):
        return self.request("PATCH", url, **kwargs)

    def head(self, url, **kwargs):
        return self.request("HEAD", url, **kwargs)

    def options(self, url, **kwargs):
        return self.request("OPTIONS", url, **kwargs)

    def close(self):
        try:
            self._session.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
