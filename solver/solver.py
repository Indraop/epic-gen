"""Requests-based hCaptcha solver - NoneCap REST API, no browser.

Drop-in replacement for the old browser/extension solver. main.py still does:

    from solver.solver import solve, TASK_TIMEOUT, kill_all
    token = solve(sitekey, rqdata, url="https://www.epicgames.com/id/register",
                  proxy="http://user:pass@host:port", ua=None, timeout=90)

Instead of launching Brave/Chrome with a solver extension and reading the token
off the wire, this POSTs the captcha to https://api.nonecap.com/v1/solves and
returns the real P1_ token NoneCap hands back.

How it fits the Epic/Talon flow (unchanged from before):

  * main.py builds a Talon `xal` blob per account (xal.XalSession). xal is still
    used end to end - it is what talon /v1/init/execute binds the rqdata to.
  * That rqdata is forwarded here and submitted to NoneCap as an
    `hcaptcha_enterprise` task, so the token NoneCap mints matches the xal.
  * The account proxy is forwarded too, so (on enterprise sitekeys) the token is
    minted on the same exit IP that will post the account - NoneCap's own advice.

What the solver returns is still just the raw hCaptcha token string, or None, so
nothing downstream in main.py changes. kill_all() is kept as a no-op: there is
no browser to kill anymore.

Config: solver/config.json. The one value you must set is NONECAP_KEY
(nc_live_... minted in the NoneCap dashboard).
"""

import json
import os
import re
import sys
import threading
import time

import requests

_DIR = os.path.dirname(os.path.abspath(__file__))


# -- config --------------------------------------------------------------------
def _load_cfg():
    try:
        with open(os.path.join(_DIR, "config.json"), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


_CFG = _load_cfg()


def _get(key, default):
    v = _CFG.get(key, default)
    return default if v is None else v


NONECAP_KEY  = str(_get("NONECAP_KEY", "")).strip()
BASE_URL     = str(_get("nonecap_base_url", "https://api.nonecap.com")).rstrip("/")
# Seconds for the whole solve (queue + solving + our polling). main.py imports
# this as SOLVER_TIMEOUT and passes it back in as `timeout`.
TASK_TIMEOUT = max(10, int(_get("task_timeout", 90)))
# auto  -> hcaptcha_enterprise when an rqdata is supplied, hcaptcha otherwise
# (Epic's Talon sends rqdata, so auto resolves to enterprise there).
# You can also pin it to "hcaptcha" or "hcaptcha_enterprise".
CAPTCHA_TYPE = str(_get("nonecap_type", "auto")).strip().lower()
# Forward the account proxy to NoneCap so the token is minted on that exit IP.
# Enterprise sitekeys (Epic) commonly reject a token submitted from a different
# address, so this defaults on.
USE_PROXY    = bool(_get("use_proxy", True))
# Resubmit the same request when NoneCap reports a retryable failure
# (challenge_not_loaded, token_not_granted, capacity_exhausted, ...). Each retry
# only runs while time is left in the overall timeout.
MAX_RETRIES  = max(0, int(_get("nonecap_max_retries", 3)))
# Report rejected/accepted tokens back to NoneCap (POST /v1/feedback). Costs
# nothing and sharpens their quality read; purely optional.
SEND_FEEDBACK = bool(_get("nonecap_feedback", False))

VERBOSE = bool(_get("verbose", True))
DEBUG   = bool(_get("debug", False))

_KEY_RE      = re.compile(r"^nc_(live|test)_[A-Za-z0-9_-]{8,}$")
_TERMINAL    = {"solved", "failed", "cancelled", "expired"}
# NoneCap's documented retryable solve-failure codes. We prefer the per-solve
# error.retryable flag when present and fall back to this set.
_RETRYABLE   = {"challenge_not_loaded", "token_not_granted", "challenge_expired",
                "challenge_errored", "proxy_error", "vision_error",
                "internal_error", "capacity_exhausted", "expired"}
# Per-call cap on the `wait` query parameter NoneCap allows.
_WAIT_MAX    = 20

# -- key pool (nonecapkeys.txt + config.json fallback) -------------------------
_ROOT = os.path.dirname(_DIR)
_KEY_FILES = (
    os.path.join(_ROOT, "nonecapkeys.txt"),
    os.path.join(_ROOT, "input", "nonecapkeys.txt"),
    os.path.join(_DIR, "nonecapkeys.txt"),
)
_KEY_LOCK = threading.Lock()
_KEYS = []
_KEY_IDX = 0
_DEAD_KEYS = set()
_COOLDOWN_KEYS = {}  # key -> unix timestamp


def _load_keys():
    keys = []
    seen = set()
    for path in _KEY_FILES:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    k = line.strip()
                    if not k or k.startswith("#"):
                        continue
                    if _KEY_RE.match(k) and k not in seen:
                        seen.add(k)
                        keys.append(k)
        except Exception:
            pass
    if not keys and NONECAP_KEY and _KEY_RE.match(NONECAP_KEY):
        keys.append(NONECAP_KEY)
    return keys


_KEYS = _load_keys()


def reload_keys():
    global _KEYS, _KEY_IDX
    with _KEY_LOCK:
        _KEYS = _load_keys()
        _KEY_IDX = 0
        _DEAD_KEYS.clear()
        _COOLDOWN_KEYS.clear()
    return len(_KEYS)


def _next_key():
    """Return the next active NoneCap key (round-robin), skipping dead/cooled-down keys."""
    global _KEY_IDX
    with _KEY_LOCK:
        if not _KEYS:
            return None
        now = time.time()
        n = len(_KEYS)
        best_cooled = None
        best_until = float("inf")
        for _ in range(n):
            k = _KEYS[_KEY_IDX % n]
            _KEY_IDX = (_KEY_IDX + 1) % n
            if k in _DEAD_KEYS:
                continue
            until = _COOLDOWN_KEYS.get(k, 0.0)
            if until <= now:
                _COOLDOWN_KEYS.pop(k, None)
                return k
            if until < best_until:
                best_until = until
                best_cooled = k
        return best_cooled


def _mark_dead(key, reason=""):
    with _KEY_LOCK:
        if key and key not in _DEAD_KEYS:
            _DEAD_KEYS.add(key)
            rem = sum(1 for k in _KEYS if k not in _DEAD_KEYS)
            _say(f"key {key[:14]}... exhausted/invalid ({reason or 'dead'}) - {rem} key(s) left")


def _mark_cooldown(key, seconds=2.0):
    with _KEY_LOCK:
        if key:
            _COOLDOWN_KEYS[key] = max(_COOLDOWN_KEYS.get(key, 0.0), time.time() + max(0.5, float(seconds)))


def _has_ready_key(exclude=None):
    with _KEY_LOCK:
        now = time.time()
        return any(
            k != exclude and k not in _DEAD_KEYS and _COOLDOWN_KEYS.get(k, 0.0) <= now
            for k in _KEYS
        )

# Where solve() stashes extra detail from the last successful solve, for a caller
# that wants the UA/resp_key the token was minted with (main.py currently needs
# neither, so this is just available, never required).
last_solve = {}
_tls_err = threading.local()


def last_error():
    """Return the failure code from the current thread's most recent solve() call."""
    return getattr(_tls_err, "code", "") or ""


def _say(msg):
    if VERBOSE:
        print(f"[solver] {msg}", flush=True)


def _dbg(msg):
    if DEBUG:
        print(f"[solver] {msg}", flush=True)


def _headers(api_key=None):
    k = api_key or NONECAP_KEY
    return {
        "Authorization": f"Bearer {k}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


# -- proxy ---------------------------------------------------------------------
def _normalize_proxy(proxy):
    """Return a proxy URL string NoneCap accepts, or None.

    main.py passes scheme://user:pass@host:port. NoneCap takes exactly that
    string; we only make sure a scheme is present (it defaults to http)."""
    if not proxy:
        return None
    raw = str(proxy).strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    return raw


def _major(ua):
    """Chrome major version out of a user-agent string, or 0."""
    m = re.search(r"Chrome/(\d+)", str(ua or ""))
    return int(m.group(1)) if m else 0


# -- captcha type --------------------------------------------------------------
def _resolve_type(rqdata):
    if CAPTCHA_TYPE in ("hcaptcha", "hcaptcha_enterprise"):
        return CAPTCHA_TYPE
    # auto
    return "hcaptcha_enterprise" if rqdata else "hcaptcha"


# -- HTTP ----------------------------------------------------------------------
def _retry_after(resp, default=2.0):
    with_header = resp.headers.get("Retry-After")
    if with_header:
        try:
            return max(0.0, float(with_header))
        except (TypeError, ValueError):
            pass
    return default


def _error_of(resp):
    """Pull {code, message} out of NoneCap's error envelope, best effort."""
    try:
        err = (resp.json() or {}).get("error") or {}
        return str(err.get("code") or ""), str(err.get("message") or "")
    except Exception:
        return "", (resp.text or "")[:160]


def _await_terminal(sess, solve_obj, deadline, api_key):
    """Given a freshly created solve (which may already be terminal), block until
    it reaches a terminal state or the deadline passes. Returns the terminal
    solve object, or None if it never went terminal in time."""
    status = str(solve_obj.get("status") or "")
    if status in _TERMINAL:
        return solve_obj
    sid = solve_obj.get("id")
    if not sid:
        return None
    while time.time() < deadline:
        wait = max(1, min(_WAIT_MAX, int(deadline - time.time())))
        try:
            r = sess.get(f"{BASE_URL}/v1/solves/{sid}",
                         params={"wait": wait}, headers=_headers(api_key),
                         timeout=wait + 20)
        except requests.RequestException as exc:
            _dbg(f"poll error: {str(exc)[:120]}")
            time.sleep(1.0)
            continue
        if r.status_code == 200:
            data = r.json()
            if str(data.get("status") or "") in _TERMINAL:
                return data
        elif r.status_code == 202:
            # still pending/solving; the wait window just elapsed, poll again
            continue
        elif r.status_code == 404:
            _say("solve id not found while polling")
            return None
        else:
            code, msg = _error_of(r)
            _dbg(f"poll {r.status_code} {code}: {msg[:120]}")
            time.sleep(_retry_after(r, 1.0))
    return None


# -- public API ----------------------------------------------------------------
def solve(sitekey, rqdata="", url="https://www.epicgames.com/id/register",
          proxy=None, ua=None, timeout=None, hl="en"):
    """Solve one hCaptcha via NoneCap.

    Returns, as the NoneCap docs prescribe, everything needed to submit the
    token: a dict {token, user_agent, resp_key, solve_id}. The caller must send
    `token` with `user_agent` as its User-Agent header (some sites refuse a
    token sent from a different browser version) and pass `resp_key` wherever
    the target verifies the token and key together. Returns None on failure.

    sitekey   the widget's sitekey (UUID; data-sitekey on the page)
    rqdata    Talon's rqdata from /v1/init/execute, bound to the account's xal.
              When present the task is submitted as hcaptcha_enterprise.
    url       the page URL the widget is mounted on (origin matters to hCaptcha)
    proxy     scheme://user:pass@host:port - forwarded to NoneCap when use_proxy
              is on, so the token is minted on the IP that will post the account
    ua        user agent to present; forwarded to NoneCap. The solve may present
              a different browser and reports which in `user_agent`; because Epic
              also binds the token to the xal built from this `ua`, a solve whose
              Chrome major differs is retried (its token would be rejected).
    timeout   seconds for the whole solve; config task_timeout by default
    hl        accepted for call-shape compatibility; NoneCap picks the language
    """
    if not sitekey:
        _say("no sitekey - nothing to solve")
        return None
    if not _KEYS:
        _say("no valid NoneCap keys in nonecapkeys.txt or solver/config.json - cannot call the API")
        return None

    timeout = max(10, int(timeout or TASK_TIMEOUT))
    if not rqdata:
        _dbg("no rqdata - Epic enterprise sitekeys usually reject such a token")

    ctype = _resolve_type(rqdata)
    payload = {"type": ctype, "sitekey": str(sitekey), "url": str(url)}
    if rqdata and ctype == "hcaptcha_enterprise":
        payload["rqdata"] = str(rqdata)
    if ua:
        payload["user_agent"] = str(ua)
    proxy_url = _normalize_proxy(proxy) if USE_PROXY else None
    if proxy_url:
        payload["proxy"] = proxy_url
    elif proxy and not USE_PROXY:
        _dbg("use_proxy is off - NoneCap solves from its own pool")

    _dbg(f"submitting {ctype} (sitekey={str(sitekey)[:8]}..., "
         f"rqdata={'yes' if payload.get('rqdata') else 'no'}, "
         f"proxy={'yes' if proxy_url else 'no'}, timeout={timeout}s)")

    started = time.time()
    deadline = started + timeout
    last_solve.clear()
    _tls_err.code = ""

    with requests.Session() as sess:
        attempt = 0
        key_switches = 0
        max_key_switches = max(1, len(_KEYS))
        while time.time() < deadline and attempt <= MAX_RETRIES:
            api_key = _next_key()
            if not api_key:
                _tls_err.code = "all_keys_exhausted"
                _say("all NoneCap keys exhausted")
                return None
            attempt += 1
            wait = max(1, min(_WAIT_MAX, int(deadline - time.time())))
            try:
                r = sess.post(f"{BASE_URL}/v1/solves", params={"wait": wait},
                              json=payload, headers=_headers(api_key), timeout=wait + 15)
            except requests.RequestException as exc:
                _tls_err.code = "network_error"
                _say(f"submit failed: {str(exc)[:140]}")
                attempt -= 1
                time.sleep(1.5)
                continue

            if r.status_code in (200, 202):
                solve_obj = _await_terminal(sess, r.json(), deadline, api_key)
                if solve_obj is None:
                    _tls_err.code = "timeout"
                    _say(f"no terminal state before the {timeout}s deadline")
                    break
                status = str(solve_obj.get("status") or "")
                if status == "solved":
                    token = solve_obj.get("token") or ""
                    if not token:
                        _say("solve marked solved but carried no token")
                        return None
                    nua = solve_obj.get("user_agent") or ""
                    # The token is submitted with the solve's own user_agent
                    # (NoneCap docs). Our xal/session are pinned to `ua`, so the
                    # solve UA must name the same Chrome major or Epic rejects the
                    # token - retry it while we still can, then report it rejected.
                    if ua and nua and _major(nua) != _major(ua):
                        can_retry = attempt <= MAX_RETRIES and time.time() < deadline
                        _say(f"solve UA Chrome/{_major(nua)} != requested "
                             f"Chrome/{_major(ua)}"
                             + (" - retrying" if can_retry else " - using anyway"))
                        if can_retry:
                            feedback(solve_obj.get("id"), "rejected", "ua_major_mismatch", api_key=api_key)
                            continue
                    result = {
                        "token": token,
                        "user_agent": nua or (ua or ""),
                        "resp_key": solve_obj.get("resp_key") or "",
                        "solve_id": solve_obj.get("id"),
                    }
                    last_solve.update(result)
                    last_solve["credits_charged"] = solve_obj.get("credits_charged")
                    took = time.time() - started
                    _say(f"solved in {took:.1f}s (token {len(token)} chars, "
                         f"UA Chrome/{_major(result['user_agent']) or '?'}"
                         f"{', resp_key' if result['resp_key'] else ''}, "
                         f"{solve_obj.get('credits_charged')} credits)")
                    return result
                # failed / cancelled / expired
                err = solve_obj.get("error") or {}
                code = str(err.get("code") or status)
                _tls_err.code = code
                retryable = err.get("retryable")
                if retryable is None:
                    retryable = code in _RETRYABLE
                _say(f"solve {status}: {code}"
                     f"{' (retryable)' if retryable else ''}")
                if retryable and attempt <= MAX_RETRIES and time.time() < deadline:
                    continue
                return None

            if r.status_code in (401, 402, 403):
                code, msg = _error_of(r)
                _mark_dead(api_key, f"{r.status_code} {code or msg[:40]}")
                attempt -= 1
                key_switches += 1
                if key_switches <= max_key_switches:
                    continue
                return None

            if r.status_code == 429:
                code, msg = _error_of(r)
                _tls_err.code = code or "rate_limited"
                delay = _retry_after(r, 2.5)
                _mark_cooldown(api_key, delay)
                attempt -= 1  # a rate-limit wait/switch is not a solve attempt
                if _has_ready_key(exclude=api_key):
                    _dbg(f"rate limited ({code or '429'}) on {api_key[:14]}... - rotating key")
                    continue
                _say(f"rate limited ({code or '429'}); waiting {delay:.0f}s")
                if time.time() + delay >= deadline:
                    break
                time.sleep(delay)
                continue

            # 400 / 401 / 402 / 403 / 415 / 422 / 5xx - not worth resubmitting
            code, msg = _error_of(r)
            _say(f"NoneCap {r.status_code} {code}: {msg[:140]}")
            if r.status_code in (500, 502, 503, 504, 520, 522, 524, 525) and attempt <= MAX_RETRIES \
                    and time.time() < deadline:
                time.sleep(_retry_after(r, 2.0))
                continue
            return None

    _say(f"no token after {time.time() - started:.1f}s")
    return None


def feedback(solve_id, outcome="rejected", reason="", context="", api_key=None):
    """Report a token's downstream verdict to NoneCap. Optional; no new scope.

    outcome: accepted | rejected | unknown | unused | error. Only accepted and
    rejected count toward the acceptance rate. Safe to ignore failures."""
    k = api_key or _next_key()
    if not (SEND_FEEDBACK and k and solve_id):
        return False
    body = {"outcome": outcome}
    if reason:
        body["reason"] = str(reason)[:512]
    if context:
        body["context"] = str(context)[:2000]
    try:
        r = requests.post(f"{BASE_URL}/v1/solves/{solve_id}/feedback",
                          json=body, headers=_headers(k), timeout=15)
        return r.status_code == 200
    except requests.RequestException as exc:
        _dbg(f"feedback failed: {str(exc)[:120]}")
        return False


def account():
    """GET /v1/me - account + credit balance. Handy as a pre-flight; returns the
    parsed dict or None."""
    k = _next_key()
    if not k:
        return None
    try:
        r = requests.get(f"{BASE_URL}/v1/me", headers=_headers(k), timeout=15)
        return r.json() if r.status_code == 200 else None
    except requests.RequestException:
        return None


def kill_all():
    """No-op. Kept so main.py's `from solver.solver import kill_all` still works;
    the requests-based solver launches no browser, so there is nothing to close."""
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
    acct = account()
    if acct:
        print(f"account: {acct.get('email')} credits={acct.get('credits_balance')}")
    else:
        print("account: could not fetch /v1/me (check NONECAP_KEY)")
    key = sys.argv[1] if len(sys.argv) > 1 else ""
    where = sys.argv[2] if len(sys.argv) > 2 else "https://www.epicgames.com/id/register"
    if not key:
        print("usage: python solver/solver.py <sitekey> [url]")
        sys.exit(0)
    out = solve(key, url=where)
    if out:
        print(f"token: {out['token'][:60]}... "
              f"ua={out['user_agent']} resp_key={'yes' if out['resp_key'] else 'no'}")
    else:
        print("token: None")
