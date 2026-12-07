// The opt-in "remember password" store: one entry per session, written only
// after a successful login, never reused for another account, and removed with
// its last entry. A corrupt file must read as empty instead of breaking a login.
//
// Run with: node tests/test_credentials.mjs
import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';

// paths.js resolves the directory at import time, so this has to come first —
// which is why the module is imported dynamically.
const DIR = mkdtempSync(path.join(os.tmpdir(), 'pku-credentials-'));
process.env.PKU_CLUSTER_DIR = DIR;

const credentials = await import('../lib/credentials.js');
const FILE = path.join(DIR, 'credentials.json');

assert.deepEqual(credentials.list(), {}, 'a missing file reads as empty');
assert.equal(credentials.get('wm1:login', '2100012345'), null);

assert.deepEqual(credentials.remember('wm1:login', '2100012345', 'hunter2'), { ok: true });
assert.equal(credentials.get('wm1:login', '2100012345').password, 'hunter2');
assert.equal(credentials.get('wm1:login', '9999999999'), null, 'another account must not see it');
assert.equal(credentials.get('wm1:data', '2100012345'), null, 'entries are per session, not global');

// The file is the host's private state: mode 600 where that means anything, and
// plain JSON that a human can inspect or delete by hand.
if (process.platform !== 'win32') {
  assert.equal(statSync(FILE).mode & 0o777, 0o600, 'the credentials file must not be world-readable');
}
assert.equal(JSON.parse(readFileSync(FILE, 'utf8'))['wm1:login'].password, 'hunter2');

// A second session must not disturb the first.
credentials.remember('wm1:data', '2100012345', 'other');
assert.equal(credentials.list()['wm1:login'].password, 'hunter2');

// Clearing one keeps the other; clearing the last one removes the file, so no
// empty secrets file is left lying around.
assert.deepEqual(credentials.forget('wm1:login'), { ok: true, removed: true });
assert.equal(credentials.list()['wm1:login'], undefined);
assert.match(readFileSync(FILE, 'utf8'), /other/);
assert.deepEqual(credentials.forget('wm1:data'), { ok: true, removed: true });
assert.equal(existsSync(FILE), false, 'the last forget removes the file');
assert.deepEqual(credentials.forget('wm1:data'), { ok: true, removed: false });

// A damaged file reads as empty and is replaced by the next save.
writeFileSync(FILE, '{not json');
assert.deepEqual(credentials.list(), {});
assert.equal(credentials.remember('wm2:login', '2100012345', 'x').ok, true);
assert.equal(credentials.get('wm2:login', '2100012345').password, 'x');

// Nothing is written for input that could not have come from a login.
assert.equal(credentials.remember('wm2:login', '2100012345', '').ok, false);
assert.equal(credentials.remember('', '2100012345', 'x').ok, false);

rmSync(DIR, { recursive: true, force: true });
console.log('credentials store      ok');
