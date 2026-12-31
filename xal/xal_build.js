// Build a Talon `xal` blob outside the browser.
// Mirrors talon_sdk.deobf.pretty.js:6680-6725 (framing), 6735-7036 (ChaCha20), 7039-7156 (MT19937),
// 7159-7200 (FNV-1a), 7202-10767 (mix checksum, extracted verbatim into mixer_extracted.js),
// 11372-12017 (collector: field order + 10 probes).
//
//   const { buildXal } = require("./xal_build");
//   const xal = buildXal(fieldValues, probeStrings, Date.now());
//
// fieldValues: array of 15 JS values in collector order (see 04-xal-fields.md).
// probeStrings: array of 10 strings in probe order (see 04-xal-fields.md), or omit for Chromium defaults.
const zlib = require("zlib");
const { chacha20, fnv1a } = require("./decrypt_xal.js");
const makeMixer = require("./mixer_extracted.js");

const KEY = Buffer.from("9d20438b914ab23a2db23993efe341ad66ee15ec943035ced5e12df7bdd97d06", "hex");
const NONCE_CONST = [0x20d46bb8, 0x0d920d66, 0x7a422911];
const PROBE_KEYS = [0xcc0a49a8, 0x3be01ea4, 0xe2314e2b, 0xab2c82e5, 0x2f497ecc, 0x6558fdc2, 0xc9312b06, 0x4e399bc4, 0x3c958377, 0x777d800b];
const nat = (n) => `[object Function]/function ${n}() { [native code] },`;
const DEFAULT_PROBES = [
  "false|[object Boolean]|false",                               // navigator.webdriver
  "",                                                           // automation globals present on window
  nat("query") + nat("toDataURL") + nat("getParameter"),        // permissions.query / toDataURL / getParameter native?
  "[object Function]|function atob() { [native code] }|yes",    // atob native + throws on Symbol
  "[object Navigator]",
  "false",                                                      // Function.prototype.toString(userFn) contains "[native code]"?
  "true|true",                                                  // self===window | window===window
  "[object HTMLDocument]",
  "[object Screen]",
  "false|false",                                                // proto(navigator)===Object.prototype | ===null
];

function mt19937(seed) {
  const N = 624, M = 397, mt = new Array(N);
  mt[0] = seed >>> 0;
  for (let i = 1; i < N; i++) mt[i] = (Math.imul(0x6c078965, mt[i - 1] ^ (mt[i - 1] >>> 30)) + i) >>> 0;
  let idx = 0;
  return function () {
    let i = idx, j = i - (N - 1); if (j < 0) j += N;
    let y = (mt[i] & 0x80000000) | (mt[j] & 0x7fffffff);
    let yy = y >>> 1; if (y & 1) yy ^= 0x9908b0df;
    let k = i - (N - M); if (k < 0) k += N;
    y = mt[k] ^ yy; mt[i++] = y >>> 0; if (i >= N) i = 0; idx = i;
    y ^= y >>> 11; y ^= (y << 7) & 0x9d2c5680; y ^= (y << 15) & 0xefc60000;
    return (y ^ (y >>> 18)) >>> 0;
  };
}
function probe(seed, str) {
  let h = 0x811c9dc5;
  for (const b of [seed & 0xff, (seed >>> 8) & 0xff, (seed >>> 16) & 0xff, (seed >>> 24) & 0xff]) h = Math.imul(h ^ b, 0x1000193) >>> 0;
  for (let i = 0; i < str.length; i++) h = Math.imul(h ^ (str.charCodeAt(i) & 0xff), 0x1000193) >>> 0;
  return h >>> 0;
}
function le32(n) { const b = Buffer.alloc(4); b.writeUInt32LE(n >>> 0); return b; }

function buildXal(fieldValues, probeStrings = DEFAULT_PROBES, nowMs = Date.now()) {
  if (fieldValues.length !== 15) throw new Error("expected 15 fields, got " + fieldValues.length);
  const seed = mt19937(Math.floor(nowMs / 1000))();
  const mixer = makeMixer();
  const parts = [];
  for (const v of fieldValues) {
    const json = Buffer.from(JSON.stringify(v === undefined ? null : v), "utf8");
    mixer(Array.from(json));
    parts.push(le32(fnv1a(json)), le32(json.length), json);
  }
  probeStrings.forEach((s, i) => mixer.mix(probe(PROBE_KEYS[i], s)));
  parts.push(le32((mixer() >>> 0) ^ seed));
  const plain = Buffer.concat(parts);
  // SDK uses pako.deflate() defaults. pako 2.x reproduces the captured bytes exactly; Node's zlib
  // emits a different (still valid) stream, so prefer pako when installed (`npm i pako`).
  let deflated;
  try { deflated = Buffer.from(require("pako").deflate(plain)); } catch { deflated = zlib.deflateSync(plain); }
  const inner = Buffer.concat([le32(fnv1a(deflated)), le32(deflated.length), deflated]);
  const nonce = NONCE_CONST.map((c) => (c ^ seed) >>> 0);
  const enc = chacha20(KEY, nonce, inner);
  return Buffer.concat([le32(nonce[0]), le32(nonce[1]), le32(nonce[2]), le32(seed), enc]).toString("base64");
}

module.exports = { buildXal, mt19937, probe, DEFAULT_PROBES, PROBE_KEYS };

if (require.main === module) {
  // self-test: rebuild the HAR execute xal from its decrypted fields at the same second, compare byte-exact
  const fs = require("fs");
  const { decryptXal } = require("./decrypt_xal.js");
  const har = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
  const ex = JSON.parse(har.log.entries[72].request.postData.text);
  const d = decryptXal(ex.xal);
  const ts = Date.parse(d.fields[4].value);
  const rebuilt = buildXal(d.fields.map((f) => f.value), DEFAULT_PROBES, ts);
  console.log("rebuilt length", rebuilt.length, "original", ex.xal.length);
  console.log("byte-exact match:", rebuilt === ex.xal);
  const rd = decryptXal(rebuilt);
  console.log("rebuilt decrypts: fields", rd.fieldCount, "hashOk", rd.hashOk, "mix", "0x" + rd.mixChecksum.toString(16), "expected 0x" + d.mixChecksum.toString(16));
}
