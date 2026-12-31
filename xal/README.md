# xal — Talon `xal` blob generator

Standalone. Needs Node (`node` on PATH); `pako` is bundled in `node_modules`.

| File | Role |
|------|------|
| `main.py` | Python API (`XalSession`, `build_xal`) and CLI. Calls `xal_gen.js` via subprocess |
| `xal_gen.js` | Builds the 15 fields from a profile, synthesizes input events, keeps execute/final state |
| `xal_build.js` | Framing + deflate + ChaCha20 + MT19937 seed + mix checksum → base64 |
| `mixer_extracted.js` | The anti-tamper `mix` circuit, extracted verbatim from `talon_sdk.js` |
| `decrypt_xal.js` | Decrypt/inspect any blob: `node decrypt_xal.js <har> out.json`, or `require` and call `decryptXal(b64)` |
| `profile.default.json` | Device profile (Win11 / Chrome / RTX 5060) taken from a real capture |

```python
import sys; sys.path.insert(0, r"d:\Main\Test\amd shit")
from xal import XalSession

xs = XalSession(register_url, user_agent=UA)
ex  = xs.build("execute")   # send {"session": ..., **ex} to /v1/init/execute
fin = xs.build("final")     # put fin["xal"], fin["ewa"], fin["kid"] into the captcha object
xs.close()
```

Docs on the format and every field: `../talon-docs/`.
