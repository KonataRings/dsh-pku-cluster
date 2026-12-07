#!/usr/bin/env bash
# pku must dial exactly the target the driver used: this pins the relay
# address and port, the direct-mode host, and the stale-socket cleanup, using
# synthetic session files and a fake ssh (no cluster, no network).
#
# Run with: bash tests/test_pku.sh
set -euo pipefail

root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/bin" "$work/sessions"

if ! python3 -c 'import socket; socket.AF_UNIX' >/dev/null 2>&1; then
  echo "pku: skipped (this python has no AF_UNIX sockets)"
  exit 0
fi

# Any -O check fails, so every case lands on the "not connected" path where the
# computed socket name is printed.
cat > "$work/bin/ssh" <<'SH'
#!/bin/sh
exit 1
SH
chmod +x "$work/bin/ssh"

export PATH="$work/bin:$PATH"
export PKU_CLUSTER_DIR="$work"
pku="$root/resources/pku"

fail() {
  printf 'FAIL: %s\n' "$*" >&2
  exit 1
}

expect() { # text, needle
  case "$1" in
    *"$2"*) ;;
    *) fail "expected '$2' in: $1" ;;
  esac
}

run() { # key, command...
  local key=$1
  shift
  set +e
  out=$(bash "$pku" -c "$key" "$@" 2>&1)
  set -e
  printf '%s' "$out"
}

socket_at() { # absolute path
  mkdir -p "$(dirname "$1")"
  python3 - "$1" <<'PY'
import socket, sys
socket.socket(socket.AF_UNIX, socket.SOCK_STREAM).bind(sys.argv[1])
PY
}

# 1. relay mode dials relayHost:relayPort, not the WSL default gateway.
cat > "$work/sessions/wm1-login.json" <<'JSON'
{ "key": "wm1:login", "host": "endpoint.example", "port": 22, "user": "alice",
  "mode": "relay", "relayHost": "127.0.0.1", "relayPort": 2345, "controlPath": "" }
JSON
expect "$(run wm1:login status)" "alice@127.0.0.1-2345"

# 2. A missing relayPort falls back to 2222, exactly like login.py does.
cat > "$work/sessions/wm1-login.json" <<'JSON'
{ "key": "wm1:login", "host": "endpoint.example", "port": 22, "user": "alice",
  "mode": "relay", "relayHost": "127.0.0.1", "controlPath": "" }
JSON
expect "$(run wm1:login status)" "alice@127.0.0.1-2222"

# 3. Direct mode dials loginHost, the field the driver uses, when both exist.
cat > "$work/sessions/wm1-login.json" <<'JSON'
{ "key": "wm1:login", "host": "endpoint.example", "loginHost": "login.example",
  "loginPort": 22, "user": "alice", "mode": "direct", "controlPath": "" }
JSON
expect "$(run wm1:login status)" "alice@login.example-22"

# 4. A stale socket is removed and named instead of being timed out on.
cat > "$work/sessions/wm1-login.json" <<'JSON'
{ "key": "wm1:login", "host": "endpoint.example", "port": 22, "user": "alice",
  "mode": "relay", "relayHost": "127.0.0.1", "relayPort": 2345, "controlPath": "" }
JSON
sock="$work/cm/wm1-login/alice@127.0.0.1-2345"
socket_at "$sock"
expect "$(run wm1:login status)" "removed a stale socket at $sock"
test -e "$sock" && fail "stale socket was not removed"

# 5. down cleans one up too.
socket_at "$sock"
expect "$(run wm1:login down)" "removed a stale socket for wm1:login"
test -e "$sock" && fail "down left the stale socket behind"

# 6. The session list reads the same host the dial would.
expect "$(bash "$pku" sessions 2>&1)" "wm1:login"

# 7. A command holds the session lock, so a second one waits and then says so
#    instead of opening a second session on the same master (which the cluster's
#    sshd answers by tearing the whole connection down).
mkdir -p "$work/locks"
flock -w 10 "$work/locks/wm1-login.lock" -c 'sleep 3' &
lock_holder=$!
sleep 0.3
out=$(PKU_LOCK_TIMEOUT=1 bash "$pku" -c wm1:login status 2>&1 || true)
case "$out" in
  *"another pku command is still using 'wm1:login'"*) ;;
  *) fail "expected the lock message, got: $out" ;;
esac
wait "$lock_holder" 2>/dev/null || true

# The fake SSH transport permits one remote exec for the entire login.
export TRANSPORT_TEST="$work"
mkdir -p "$work/remote"
cat > "$work/bin/ssh" <<'SH'
#!/usr/bin/env bash
case "$*" in
  *" -O check "*) printf 'Master running (pid=1234)\r\n' >&2; exit 0 ;;
  *" -O exit "*) kill "$(cat "$TRANSPORT_TEST/transport.pid")"; exit $? ;;
esac
printf 'open\n' >> "$TRANSPORT_TEST/opens"
[ "$(wc -l < "$TRANSPORT_TEST/opens")" -eq 1 ] || exit 255
echo "$$" > "$TRANSPORT_TEST/transport.pid"
cd "$TRANSPORT_TEST/remote" || exit 1
exec sh -c "${!#}"
SH
chmod +x "$work/bin/ssh"

out=$(bash "$pku" -c wm1:login check)
expect "$out" "Master running"
test ! -e "$work/opens" || fail "check opened a remote channel"
out=$(bash "$pku" -c wm1:login run 'echo first')
expect "$out" "first"
out=$(bash "$pku" -c wm1:login run 'echo second; echo error-stream >&2; exit 7' 2>&1) && fail "lost remote exit status"
expect "$out" "second"
expect "$out" "error-stream"
out=$(PKU_RUN_TIMEOUT=0.5 bash "$pku" -c wm1:login run 'sleep 8' 2>&1) && fail "timeout unexpectedly succeeded"
expect "$out" "remote command timed out after 0.5s"
out=$(bash "$pku" -c wm1:login run 'echo recovered')
expect "$out" "recovered"

# Cancel a local caller and confirm the next request works over the same channel.
timeout 1s bash "$pku" -c wm1:login run 'sleep 20' && fail "cancellation unexpectedly succeeded"
out=$(timeout 5s bash "$pku" -c wm1:login run 'echo after-cancel')
expect "$out" "after-cancel"

if command -v rsync >/dev/null; then
  python3 -c 'import sys; open(sys.argv[1], "wb").write(bytes(range(256)) * 2049)' "$work/input"
  mkdir "$work/remote/a folder"
  bash "$pku" -c wm1:login push "$work/input" 'a folder/data file'
  bash "$pku" -c wm1:login pull 'a folder/data file' "$work/result"
  cmp "$work/input" "$work/result"
  cat > "$work/bin/sbatch" <<'SH'
#!/bin/sh
test -f "$1" && echo 'job submitted'
SH
  chmod +x "$work/bin/sbatch"
  out=$(bash "$pku" -c wm1:login sbatch "$work/input" jobs)
  expect "$out" "job submitted"
fi

bash "$pku" -c wm1:login down
out=$(bash "$pku" -c wm1:login run 'echo unexpected' 2>&1) && fail "dead channel unexpectedly succeeded"
expect "$out" "SSH command channel closed"
[ "$(wc -l < "$work/opens")" -eq 1 ] || fail "opened more than one remote command channel"

echo "pku: single SSH channel, exit codes, cancellation, deadlines and transfers OK"
