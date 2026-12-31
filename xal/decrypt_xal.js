// Decrypt a Talon `xal` blob captured from the HAR.
// Layout (reconstructed from talon_sdk.js, builder at talon_sdk.deobf.pretty.js:6680-6725):
//   base64( LE32(n0^seed) LE32(n1^seed) LE32(n2^seed) LE32(seed) chacha20(key, nonce=[n0^seed,n1^seed,n2^seed], ctr=0, inner) )
//   inner  = LE32(fnv1a(deflated)) LE32(len(deflated)) deflated
//   inflate(deflated) = fields... LE32(mix ^ seed)
//   field  = LE32(fnv1a(json)) LE32(len(json)) json(utf8)
const fs = require("fs");
const zlib = require("zlib");

const KEY = Buffer.from("9d20438b914ab23a2db23993efe341ad66ee15ec943035ced5e12df7bdd97d06", "hex");
const NONCE_CONST = [0x20d46bb8, 0x0d920d66, 0x7a422911];

function rotl(v, c) { return ((v << c) | (v >>> (32 - c))) >>> 0; }
function chacha20(key, nonce3, data) {
  const st = new Array(16);
  st[0] = 0x61707865; st[1] = 0x3320646e; st[2] = 0x79622d32; st[3] = 0x6b206574;
  for (let i = 0; i < 8; i++) st[4 + i] = key.readUInt32LE(i * 4);
  st[12] = 0; st[13] = nonce3[0] >>> 0; st[14] = nonce3[1] >>> 0; st[15] = nonce3[2] >>> 0;
  const out = Buffer.alloc(data.length);
  let block = null, pos = 64;
  const qr = (x, a, b, c, d) => {
    x[a] = (x[a] + x[b]) >>> 0; x[d] = rotl(x[d] ^ x[a], 16);
    x[c] = (x[c] + x[d]) >>> 0; x[b] = rotl(x[b] ^ x[c], 12);
    x[a] = (x[a] + x[b]) >>> 0; x[d] = rotl(x[d] ^ x[a], 8);
    x[c] = (x[c] + x[d]) >>> 0; x[b] = rotl(x[b] ^ x[c], 7);
  };
  for (let i = 0; i < data.length; i++) {
    if (pos === 64) {
      const x = st.slice();
      for (let r = 0; r < 20; r += 2) {
        qr(x, 0, 4, 8, 12); qr(x, 1, 5, 9, 13); qr(x, 2, 6, 10, 14); qr(x, 3, 7, 11, 15);
        qr(x, 0, 5, 10, 15); qr(x, 1, 6, 11, 12); qr(x, 2, 7, 8, 13); qr(x, 3, 4, 9, 14);
      }
      block = Buffer.alloc(64);
      for (let j = 0; j < 16; j++) block.writeUInt32LE((x[j] + st[j]) >>> 0, j * 4);
      st[12] = (st[12] + 1) >>> 0;
      pos = 0;
    }
    out[i] = data[i] ^ block[pos++];
  }
  return out;
}
function fnv1a(buf) {
  let h = 0x811c9dc5;
  for (const b of buf) { h ^= b; h = Math.imul(h, 0x1000193) >>> 0; }
  return h >>> 0;
}

function decryptXal(b64) {
  const raw = Buffer.from(b64, "base64");
  const seed = raw.readUInt32LE(12);
  const nonce = [raw.readUInt32LE(0), raw.readUInt32LE(4), raw.readUInt32LE(8)];
  const nonceCheck = nonce.map((n, i) => ((n ^ seed) >>> 0) === NONCE_CONST[i]);
  const inner = chacha20(KEY, nonce, raw.subarray(16));
  const h = inner.readUInt32LE(0), len = inner.readUInt32LE(4);
  const deflated = inner.subarray(8, 8 + len);
  const hashOk = fnv1a(deflated) === h;
  let plain;
  try { plain = zlib.inflateSync(deflated); } catch (e) { plain = null; }
  const fields = [];
  let mix = null;
  if (plain) {
    let p = 0;
    while (p + 8 <= plain.length) {
      const fh = plain.readUInt32LE(p), fl = plain.readUInt32LE(p + 4);
      if (p + 8 + fl > plain.length) break;
      const body = plain.subarray(p + 8, p + 8 + fl);
      let val; try { val = JSON.parse(body.toString("utf8")); } catch { val = body.toString("utf8"); }
      fields.push({ hashOk: fnv1a(body) === fh, len: fl, value: val });
      p += 8 + fl;
    }
    if (plain.length - p === 4) mix = (plain.readUInt32LE(p) ^ seed) >>> 0;
    else mix = { trailing: plain.length - p };
  }
  return { seed, seedAsTime: new Date(0).toISOString(), nonce, nonceCheck, declaredLen: len, hashOk, inflatedLen: plain && plain.length, fieldCount: fields.length, mixChecksum: mix, fields };
}

if (require.main === module) {
  const har = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
  const ents = har.log.entries;
  const out = {};
  // 72: /v1/init/execute request body -> .xal
  const ex = JSON.parse(ents[72].request.postData.text);
  out.execute_xal = decryptXal(ex.xal);
  // 78: /id/api/account captcha blob -> base64 json -> .xal
  const acc = JSON.parse(ents[78].request.postData.text);
  const cap = JSON.parse(Buffer.from(acc.captcha, "base64").toString("utf8"));
  out.account_xal = decryptXal(cap.xal);
  fs.writeFileSync(process.argv[3], JSON.stringify(out, null, 2), "utf8");
  for (const [k, v] of Object.entries(out)) {
    console.log(`== ${k}: seed=0x${v.seed.toString(16)} nonceOk=${v.nonceCheck} hashOk=${v.hashOk} inflated=${v.inflatedLen} fields=${v.fieldCount} mix=${typeof v.mixChecksum === "number" ? "0x" + v.mixChecksum.toString(16) : JSON.stringify(v.mixChecksum)}`);
    v.fields.forEach((f, i) => console.log(`  [${i}] ok=${f.hashOk} len=${f.len} ${JSON.stringify(f.value).slice(0, 160)}`));
  }
}
module.exports = { decryptXal, chacha20, fnv1a };
