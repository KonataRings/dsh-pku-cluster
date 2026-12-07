/**
 * The optional "remember password" store.
 *
 * Session files live in the target — a WSL distribution has its own home — while
 * the page and this process run on the host. Keeping the password host-side
 * means one file per user instead of one per distribution, and the secret never
 * has to be read back through `bash -c`.
 *
 * The value is plaintext with mode 600, the same trade-off every command-line
 * password cache makes. It is opt-in per session: only a successful login writes
 * it, and the one-time code is never stored, so the second factor is still
 * required for every new connection.
 */

import { chmodSync, mkdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import path from 'node:path';

import { CREDENTIALS_FILE } from './paths.js';

/** Long enough for any real password, short enough to spot a bug or a paste. */
const MAX_PASSWORD = 4096;

function normalise(entry) {
  if (!entry || typeof entry !== 'object') return null;
  if (typeof entry.password !== 'string' || !entry.password) return null;
  return {
    user: typeof entry.user === 'string' ? entry.user : '',
    password: entry.password,
    savedAt: Number(entry.savedAt) || 0,
  };
}

/**
 * Every stored entry, keyed by session (`wm1:login`, …).
 *
 * A file that cannot be parsed reads as empty: a broken cache must never stop a
 * login, and the next successful one rewrites it.
 */
export function list() {
  let raw;
  try {
    raw = JSON.parse(readFileSync(CREDENTIALS_FILE, 'utf8'));
  } catch {
    return {};
  }
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {};
  const out = {};
  for (const [key, entry] of Object.entries(raw)) {
    const value = normalise(entry);
    if (value) out[key] = value;
  }
  return out;
}

function save(all) {
  mkdirSync(path.dirname(CREDENTIALS_FILE), { recursive: true, mode: 0o700 });
  const text = `${JSON.stringify(all, null, 2)}\n`;
  const tmp = `${CREDENTIALS_FILE}.tmp`;
  // Write, then rename: a half-written file would drop every other session's
  // password, and a failed write must not truncate the live one.
  writeFileSync(tmp, text, { mode: 0o600 });
  try { chmodSync(tmp, 0o600); } catch { /* Windows has no POSIX modes */ }
  renameSync(tmp, CREDENTIALS_FILE);
  try { chmodSync(CREDENTIALS_FILE, 0o600); } catch { /* idem */ }
}

/**
 * True when `entry` may be used for `user`.
 *
 * The account id is stored with the password because one cluster can be used
 * with another account later; a password saved for the old id must not be
 * prefilled into the form for the new one. An unknown account on either side
 * (first login, empty field) is not a reason to hide it.
 */
export function matches(entry, user) {
  if (!entry) return false;
  const wanted = String(user ?? '').trim();
  return !entry.user || !wanted || entry.user === wanted;
}

export function get(key, user) {
  const entry = list()[String(key ?? '')];
  return matches(entry, user) ? entry : null;
}

/** Store one session's password. Returns { ok } or { ok: false, error }. */
export function remember(key, user, password) {
  const name = String(key ?? '');
  if (!name) return { ok: false, error: 'missing session key' };
  if (typeof password !== 'string' || !password) return { ok: false, error: 'empty password' };
  if (password.length > MAX_PASSWORD) return { ok: false, error: 'password is implausibly long' };
  const all = list();
  all[name] = { user: String(user ?? '').trim(), password, savedAt: Date.now() };
  try {
    save(all);
    return { ok: true };
  } catch (error) {
    return { ok: false, error: String(error?.message ?? error) };
  }
}

/** Drop one session's password; the file goes away with its last entry. */
export function forget(key) {
  const name = String(key ?? '');
  const all = list();
  if (!name || !(name in all)) return { ok: true, removed: false };
  delete all[name];
  try {
    if (Object.keys(all).length) save(all);
    else rmSync(CREDENTIALS_FILE, { force: true });
    return { ok: true, removed: true };
  } catch (error) {
    return { ok: false, removed: false, error: String(error?.message ?? error) };
  }
}
