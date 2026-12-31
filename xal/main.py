r"""Talon `xal` generator — standalone module.

Import from code:

    import sys; sys.path.insert(0, r"d:\Main\Test\amd shit")   # parent of this folder
    from xal.main import XalSession, build_xal

    xs = XalSession(register_url, user_agent=UA)   # one per account
    ex = xs.build("execute")   # {"xal","ewa","kid","timestamp"} -> POST /v1/init/execute
    fin = xs.build("final")    # -> `xal`/`ewa`/`kid` of the base64 `captcha` object
    xs.close()

    # one-shot, no cross-blob state:
    build_xal(register_url, "execute", user_agent=UA)

CLI:
    python main.py <register url> [execute|final] [--ua "<UA>"] [--state s.json]

Backed by xal_gen.js (Node). Format and fields: ../talon-docs/03-xal-format.md, 04-xal-fields.md.
Needs `node` on PATH. `node_modules/pako` is bundled (byte-identical deflate to the browser SDK).
"""
import atexit
import itertools
import json
import os
import shutil
import subprocess
import tempfile
import threading

HERE = os.path.dirname(os.path.abspath(__file__))
GEN = os.path.join(HERE, "xal_gen.js")
PROFILE = os.path.join(HERE, "profile.default.json")
NODE = shutil.which("node") or "node"

EWA = "b"
KID = "Yjqmlr"


def _run(args, timeout=60):
    out = subprocess.run([NODE, GEN] + args, capture_output=True, text=True, timeout=timeout, cwd=HERE)
    if out.returncode != 0:
        raise RuntimeError(f"xal_gen failed ({out.returncode}): {out.stderr.strip()[:400]}")
    return json.loads(out.stdout)


class _NodeWorker:
    """One persistent resident `node xal_gen.js --worker` process."""

    def __init__(self):
        self._lock = threading.Lock()
        self._proc = None
        self._seq = 0

    def _ensure(self):
        if self._proc is None or self._proc.poll() is not None:
            self._proc = subprocess.Popen(
                [NODE, GEN, "--worker"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                cwd=HERE,
            )

    def call(self, payload):
        with self._lock:
            for attempt in range(2):
                self._ensure()
                self._seq += 1
                req = dict(payload, id=self._seq)
                try:
                    self._proc.stdin.write(json.dumps(req, separators=(",", ":")) + "\n")
                    self._proc.stdin.flush()
                    line = self._proc.stdout.readline()
                    if not line:
                        raise RuntimeError("xal worker EOF")
                    resp = json.loads(line)
                    if not resp.get("ok"):
                        raise RuntimeError(resp.get("error") or "xal worker error")
                    return resp["out"]
                except Exception:
                    self.close()
                    if attempt == 1:
                        raise

    def close(self):
        if self._proc is not None:
            try:
                self._proc.kill()
            except Exception:
                pass
            self._proc = None


_POOL = [_NodeWorker() for _ in range(8)]
_POOL_RR = itertools.cycle(range(len(_POOL)))
_POOL_RR_LOCK = threading.Lock()


def _call_worker(payload):
    with _POOL_RR_LOCK:
        w = _POOL[next(_POOL_RR)]
    return w.call(payload)


def _shutdown_pool():
    for w in _POOL:
        w.close()


atexit.register(_shutdown_pool)


class XalSession:
    """Keeps execute-time and final-time blobs of one registration consistent
    (same navigation start, same identity, accumulating input events)."""

    def __init__(self, page_url, user_agent=None, profile=PROFILE, new_identity=True, state_path=None,
                 tz_zone=None, tz_offset=None, locale=None):
        self.page_url = page_url
        self.user_agent = user_agent
        self.profile = profile
        self.new_identity = new_identity
        self.tz_zone = tz_zone
        self.tz_offset = tz_offset
        self.locale = locale
        self._state_dict = None
        if state_path:
            self.state = state_path
            self._own_state = False
        else:
            self.state = None
            self._own_state = False

    def build(self, phase):
        if phase not in ("execute", "final"):
            raise ValueError("phase must be 'execute' or 'final'")
        if self.state is None:
            try:
                out = _call_worker({
                    "url": self.page_url,
                    "phase": phase,
                    "profile": self.profile,
                    "state": self._state_dict,
                    "ua": self.user_agent,
                    "newIdentity": bool(self.new_identity),
                    "tzZone": self.tz_zone,
                    "tzOffset": self.tz_offset,
                    "locale": self.locale,
                })
                self._state_dict = out.pop("state", None)
                return out
            except Exception:
                fd, self.state = tempfile.mkstemp(prefix="xal_state_", suffix=".json")
                os.close(fd)
                os.unlink(self.state)
                self._own_state = True
        args = ["--url", self.page_url, "--phase", phase, "--profile", self.profile, "--state", self.state]
        if self.user_agent:
            args += ["--ua", self.user_agent]
        if self.new_identity:
            args += ["--new-identity"]
        if self.tz_zone:
            args += ["--tz-zone", str(self.tz_zone)]
        if self.tz_offset is not None:
            args += ["--tz-offset", str(int(self.tz_offset))]
        if self.locale:
            args += ["--locale", str(self.locale)]
        return _run(args)

    def close(self):
        self._state_dict = None
        if self._own_state and self.state:
            try:
                os.unlink(self.state)
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def build_xal(page_url, phase="execute", user_agent=None, profile=PROFILE, new_identity=True):
    """One-shot blob without persistent state. Prefer XalSession for a real flow."""
    with XalSession(page_url, user_agent=user_agent, profile=profile, new_identity=new_identity) as xs:
        return xs.build(phase)


def refresh_profile(profile_path=PROFILE, timeout=10):
    """Sync xal/profile.default.json chunk hashes + bundle line/col offsets to Epic's live build."""
    import re
    try:
        from curl_cffi import requests as _req
        def _get(url):
            return _req.get(url, impersonate="chrome136", timeout=timeout).text
    except Exception:
        import urllib.request
        def _get(url):
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")

    try:
        html = _get("https://www.epicgames.com/id/register/guided")
        m_idx = re.search(r"assets/(index-[A-Za-z0-9_-]+\.js)", html)
        if not m_idx:
            return False, None
        idx_name = m_idx.group(1)
        with open(profile_path, "r", encoding="utf-8") as f:
            txt = f.read()
        old_idx = re.search(r"assets/(index-[A-Za-z0-9_-]+\.js)", txt)
        if old_idx and old_idx.group(1) == idx_name:
            return True, idx_name

        base = "https://static-assets-prod.unrealengine.com/account-portal/static/"
        js = _get(f"{base}assets/{idx_name}")
        chunks = set(re.findall(r"assets/[A-Za-z0-9_.-]+\.(?:js|css|png)", js))
        chunks.update(re.findall(r"assets/[A-Za-z0-9_.-]+\.(?:js|css|png)", html))
        for sub_pfx in ("GuidedPage-", "RegisterPage-", "LoginPage-"):
            for c in list(chunks):
                if c.startswith(f"assets/{sub_pfx}"):
                    try:
                        chunks.update("assets/" + x for x in re.findall(r"[A-Za-z0-9_.-]+\.(?:js|png)", _get(base + c)))
                    except Exception:
                        pass

        # Map each old asset filename in profile.default.json to its live hash by prefix
        prof = json.loads(txt)
        new_by_prefix = {}
        for c in chunks:
            name = c.split("/")[-1]
            if "-" in name and "." in name:
                pfx = name.split("-", 1)[0]
                ext = name.rsplit(".", 1)[-1]
                new_by_prefix[(pfx, ext)] = name

        def _swap_asset(old_name):
            if "-" not in old_name or "." not in old_name:
                return old_name
            pfx = old_name.split("-", 1)[0]
            ext = old_name.rsplit(".", 1)[-1]
            # index bundle has 2 chunks (main index-* and smaller index-*)
            if pfx == "index" and ext == "js":
                return idx_name if old_name == (old_idx.group(1) if old_idx else old_name) else old_name
            return new_by_prefix.get((pfx, ext), old_name)

        # Preserve exact secondary index chunk if present
        other_idx = [c.split("/")[-1] for c in chunks if c.startswith("assets/index-") and c.endswith(".js") and not c.endswith(idx_name)]
        old_all_idx = sorted(set(re.findall(r"assets/(index-[A-Za-z0-9_-]+\.js)", txt)))
        for i, res_u in enumerate(prof.get("performance_resources", [])):
            if "/account-portal/static/assets/" in res_u:
                fn = res_u.rsplit("/", 1)[-1]
                if fn.startswith("index-") and fn.endswith(".js"):
                    new_fn = idx_name if (old_idx and fn == old_idx.group(1)) else (other_idx[0] if other_idx else fn)
                else:
                    new_fn = _swap_asset(fn)
                prof["performance_resources"][i] = res_u.rsplit("/", 1)[0] + "/" + new_fn

        # Update stack_execute and stack_final line:col inside index bundle
        def _pos(kw):
            ix = js.find(kw)
            if ix < 0:
                return None
            return f"{js[:ix].count(chr(10)) + 1}:{ix - js.rfind(chr(10), 0, ix)}"

        p_exec = _pos("talon.execute(this.getFlowID())")
        p_cap  = _pos("this.captchaRef.current.updateIfNeeded()")
        p_reg  = _pos("je.current?.updateIfNeeded()")
        for sk in ("stack_execute", "stack_final"):
            s = prof.get(sk, "")
            if old_idx:
                s = s.replace(old_idx.group(1), idx_name)
            lines_s = s.splitlines()
            for j, ln in enumerate(lines_s):
                if f"assets/{idx_name}:" in ln:
                    if "Talon.updateIfNeeded" in ln and p_exec:
                        lines_s[j] = re.sub(r"\d+:\d+\)$", p_exec + ")", ln)
                    elif "Captcha.updateIfNeeded" in ln and p_cap:
                        lines_s[j] = re.sub(r"\d+:\d+\)$", p_cap + ")", ln)
                    elif p_reg and j == 4:
                        lines_s[j] = re.sub(r"\d+:\d+\)$", p_reg + ")", ln)
            prof[sk] = "\n".join(lines_s)

        tmp = profile_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(prof, f, indent=1)
        os.replace(tmp, profile_path)
        return True, idx_name
    except Exception:
        return False, None


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Build a Talon xal blob")
    ap.add_argument("url")
    ap.add_argument("phase", nargs="?", default="execute", choices=["execute", "final"])
    ap.add_argument("--ua", default=None)
    ap.add_argument("--state", default=None, help="state file shared by the execute and final blobs")
    ap.add_argument("--profile", default=PROFILE)
    ap.add_argument("--same-identity", action="store_true", help="keep the profile's FingerprintJS identity")
    a = ap.parse_args()
    xs = XalSession(a.url, user_agent=a.ua, profile=a.profile, new_identity=not a.same_identity, state_path=a.state)
    try:
        print(json.dumps(xs.build(a.phase)))
    finally:
        if not a.state:
            xs.close()
