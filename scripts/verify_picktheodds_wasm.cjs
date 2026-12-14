// Run from the repository root: node scripts/verify_picktheodds_wasm.cjs
// Offline inspection only: no browser, credentials output, or network requests.
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const crypto = require('node:crypto');
const assert = require('node:assert/strict');
const { TextEncoder, TextDecoder } = require('node:util');

const dir = path.resolve('hars');
const file = fs.readdirSync(dir).filter(n => /picktheodds.*\.har$/i.test(n))
  .map(n => ({ n, time: fs.statSync(path.join(dir, n)).mtimeMs }))
  .sort((a, b) => b.time - a.time)[0];
if (!file) throw new Error('No PickTheOdds HAR found');
const entries = JSON.parse(fs.readFileSync(path.join(dir, file.n), 'utf8').replace(/^\uFEFF/, '')).log.entries;
const asset = entries.find(e => /\/8182\.[^/]+\.js$/.test(new URL(e.request.url).pathname) && e.response.content.text);
const binaryEntry = entries.find(e => new URL(e.request.url).pathname.endsWith('/405524216469f53a.wasm') && e.response.content.text);
if (!asset || !binaryEntry) throw new Error('Required captured WASM assets missing');
if (binaryEntry.response.content.encoding !== 'base64') throw new Error('Unexpected WASM encoding');
const bytes = Buffer.from(binaryEntry.response.content.text, 'base64');
assert.equal(bytes.subarray(0, 8).toString('hex'), '0061736d01000000');
const moduleObject = new WebAssembly.Module(bytes);
// The captured code runs in a separate context with no Node filesystem,
// process, require, timers, browser objects, or network APIs exposed to it.
const sandbox = vm.createContext({ TextEncoder, TextDecoder });
vm.runInContext('globalThis.self = globalThis; globalThis.webpackChunk_N_E = [];', sandbox);
vm.runInContext(asset.response.content.text, sandbox, { timeout: 2000 });
const modules = sandbox.webpackChunk_N_E[0][1];
const glue = {};
let imports;
const loader = id => {
  if (id === 151328) return glue;
  throw new Error('Unexpected dependency: ' + id);
};
loader.d = (out, fields) => { for (const [k, get] of Object.entries(fields)) Object.defineProperty(out, k, { get }); };
loader.v = (_out, _id, _hash, value) => { imports = value; return {}; };
modules[151328]({}, glue, loader);
modules[184818]({}, {}, loader);
sandbox.offlineModule = moduleObject;
sandbox.offlineImports = imports;
sandbox.offlineGlue = glue;
vm.runInContext('globalThis.offlineInstance = new WebAssembly.Instance(offlineModule, offlineImports); offlineGlue.lI(offlineInstance.exports); offlineInstance.exports.__wbindgen_start();', sandbox, { timeout: 3000 });
function pow(challenge, difficulty) {
  sandbox.offlineChallenge = challenge;
  sandbox.offlineDifficulty = difficulty;
  return vm.runInContext('offlineGlue.dD(offlineChallenge, offlineDifficulty)', sandbox, { timeout: 10000 });
}
// Independent check: SHA-256 of UTF-8 challenge + ':' + decimal nonce.
// Difficulty counts leading hexadecimal zeroes, not individual zero bits.
function independentCheck(challenge, difficulty, result) {
  assert.ok(Number.isSafeInteger(result.nonce) && result.nonce >= 0);
  const digest = nonce => crypto.createHash('sha256').update(challenge + ':' + nonce, 'utf8').digest('hex');
  const expected = digest(result.nonce);
  assert.equal(result.hash, expected);
  assert.ok(expected.startsWith('0'.repeat(difficulty)));
  for (let nonce = 0; nonce < result.nonce; nonce++) {
    assert.ok(!digest(nonce).startsWith('0'.repeat(difficulty)), 'WASM skipped an earlier valid nonce');
  }
  return true;
}
const report = {
  capture: file.n, network_requests: 0,
  wasm_bytes: bytes.length, wasm_sha256: crypto.createHash('sha256').update(bytes).digest('hex'),
  wasm_exports: WebAssembly.Module.exports(moduleObject).map(e => e.name),
  sample_pow: [], captured_proofs: [],
};
for (const [challenge, difficulty] of [['bookviewer-offline-test', 4], ['bookviewer-offline-test-2', 4], ['bookviewer-offline-unicode-\u03c0', 2], ['bookviewer-offline-zero', 0]]) {
  const result = pow(challenge, difficulty);
  const identical = JSON.stringify(pow(challenge, difficulty)) === JSON.stringify(result);
  assert.ok(identical);
  report.sample_pow.push({ challenge, difficulty, result, repeat_identical: identical, independent_sha256_and_first_nonce_valid: independentCheck(challenge, difficulty, result) });
}
const decode = s => JSON.parse(Buffer.from(s, 'base64url').toString('utf8'));
for (const e of entries) {
  const headers = Object.fromEntries(e.request.headers.map(h => [h.name.toLowerCase(), h.value]));
  if (!headers['x-pto-auth']) continue;
  const [h, p, signature] = headers['x-pto-auth'].split('.');
  const header = decode(h), claims = decode(p);
  const pub = crypto.createPublicKey({ key: header.jwk, format: 'jwk' });
  const valid = crypto.verify('sha256', Buffer.from(h + '.' + p), { key: pub, dsaEncoding: 'ieee-p1363' }, Buffer.from(signature, 'base64url'));
  const bucket = Math.floor(claims.iat_ms / 30000);
  const keyPrefix = JSON.stringify({ x: header.jwk.x, y: header.jwk.y }).substring(0, 32);
  const matches = [];
  for (const delta of [-1, 0, 1]) {
    const challenge = `${bucket + delta}:${claims.htu}:${keyPrefix}`;
    const result = pow(challenge, 4);
    if (result.nonce === claims._pow) {
      independentCheck(challenge, 4, result);
      matches.push(delta);
    }
  }
  assert.ok(valid, 'Captured request signature failed');
  assert.ok(matches.length > 0, 'Captured proof-of-work could not be reproduced');
  report.captured_proofs.push({ method: claims.htm, target: claims.htu, signature_valid: valid, pow_matches_bucket_offsets: matches });
}
assert.equal(report.captured_proofs.length, 11, 'Unexpected captured proof count; review new capture before drawing conclusions');
report.verification_passed = true;
console.log(JSON.stringify(report, null, 2));
