// The "remember password" wiring: the page's checkbox, the two HTTP routes the
// page talks to, and the loopback guard in front of them. A password stored for
// one account must not come back for another, and clearing the box must delete
// it immediately rather than at the next login.
//
// Only the HTTP handlers are exercised, so the plugin's deferred startup sync
// (which would talk to a real WSL distribution) is stubbed out: these routes do
// not need an execution target at all.
//
// Run with: node tests/test_remember_api.mjs
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { Readable } from 'node:stream';

const DIR = mkdtempSync(path.join(os.tmpdir(), 'pku-remember-'));
process.env.PKU_CLUSTER_DIR = DIR;
// apply() schedules syncSessions with setImmediate; a no-op keeps this test from
// installing helpers into whichever WSL distribution happens to be the default.
const realSetImmediate = globalThis.setImmediate;
globalThis.setImmediate = () => 0;

const plugin = await import('../lib/index.js');
const credentials = await import('../lib/credentials.js');

const BASE = '/plugins/dsh-pku-cluster';
const routes = new Map();
plugin.apply({
  logger: { warn: () => {}, info: () => {}, error: () => {} },
  effect: (fn) => fn(),
  webServer: {
    register: ({ path: routePath, handler }) => {
      routes.set(routePath, handler);
      return () => {};
    },
  },
}, { autoInstall: false });

/** Call one registered route with a fake request/response pair. */
async function call(method, url, { body, remote = '127.0.0.1', host = 'localhost' } = {}) {
  const pathname = new URL(url, 'http://localhost').pathname;
  const handler = routes.get(pathname);
  assert.ok(handler, `no route registered for ${pathname}`);
  const req = new Readable({ read() {} });
  req.method = method;
  req.url = url;
  req.headers = { host };
  req.socket = { remoteAddress: remote };
  if (body === undefined) req.push(null);
  else { req.push(JSON.stringify(body)); req.push(null); }

  let finish;
  const done = new Promise((resolve) => { finish = resolve; });
  const timer = setTimeout(() => finish(new Error(`timed out: ${method} ${url}`)), 5000);
  const res = {
    status: 0,
    writeHead(status) { this.status = status; },
    end(payload) { this.payload = String(payload ?? ''); finish(null); },
  };
  handler(req, res);
  const failure = await done;
  clearTimeout(timer);
  if (failure) throw failure;
  return {
    status: res.status,
    text: res.payload ?? '',
    body: res.payload && res.payload.startsWith('{') ? JSON.parse(res.payload) : null,
  };
}

// 1. The page really carries the box, and it is off until a password is stored.
const page = await call('GET', `${BASE}/`);
assert.equal(page.status, 200);
assert.match(page.text, /id="remember"[^>]*type="checkbox"|type="checkbox"[^>]*id="remember"/);
assert.match(page.text, /记住密码/);
assert.match(page.text, /api\/credential/);
console.log('page checkbox          ok');

// 2. The stored password only comes back for the account it belongs to.
const KEY = 'wm1:login';
assert.deepEqual(credentials.remember(KEY, '2100012345', 'hunter2'), { ok: true });
let row = await call('GET', `${BASE}/api/credential?key=${KEY}&user=2100012345`);
assert.equal(row.status, 200);
assert.equal(row.body.password, 'hunter2');
assert.equal(row.body.user, '2100012345');

row = await call('GET', `${BASE}/api/credential?key=${KEY}&user=9999999999`);
assert.equal(row.body.password, '', 'another account must not be prefilled');
assert.equal((await call('GET', `${BASE}/api/credential?key=wm1:data&user=2100012345`)).body.password, '');
assert.equal((await call('GET', `${BASE}/api/credential?key=nope:login&user=x`)).status, 404);
console.log('credential route       ok (account- and session-scoped)');

// 3. Clearing the box is immediate, and idempotent.
assert.deepEqual((await call('POST', `${BASE}/api/forget`, { body: { key: KEY } })).body,
  { ok: true, removed: true });
assert.equal(credentials.get(KEY, '2100012345'), null);
assert.deepEqual((await call('POST', `${BASE}/api/forget`, { body: { key: KEY } })).body,
  { ok: true, removed: false });
assert.equal((await call('GET', `${BASE}/api/credential?key=${KEY}&user=2100012345`)).body.password, '');
console.log('forget route           ok (immediate, repeatable)');

// 4. Nothing on these routes answers a request from off the machine.
const remote = await call('GET', `${BASE}/api/credential?key=${KEY}&user=2100012345`,
  { remote: '192.168.1.5' });
assert.equal(remote.status, 403, 'a LAN peer must not be able to read the store');
const foreignHost = await call('GET', `${BASE}/api/credential?key=${KEY}&user=2100012345`,
  { host: 'evil.example' });
assert.equal(foreignHost.status, 403, 'a non-local Host header is a rebinding attempt');
console.log('loopback guard         ok (403 off-host)');

globalThis.setImmediate = realSetImmediate;
rmSync(DIR, { recursive: true, force: true });
// Nothing was spawned, but exit before any deferred work could run anyway.
process.exit(0);
