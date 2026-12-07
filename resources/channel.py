"""Keep a local Unix socket attached to one SSH session channel per login."""

import hashlib
import json
import math
import os
from pathlib import Path
import select
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import termios
import threading
import time
import tty

from channel_server import CHUNK, READY, read_exact, receive, send


SCRIPT = Path(__file__).resolve()
BOOT_TIMEOUT = 15
IDLE_TIMEOUT = 8 * 60 * 60
CONNECTION_LOST = "SSH command channel closed; reconnect in the DSH sidebar"


def connect(path):
    connection = socket.socket(socket.AF_UNIX)
    try:
        connection.connect(str(path))
    except OSError:
        connection.close()
        raise
    return connection


def alive(path):
    try:
        with connect(path):
            return True
    except OSError:
        return False


def ensure(config_dir, key, master, ssh):
    folder = Path(config_dir).resolve() / "channels"
    folder.mkdir(mode=0o700, exist_ok=True)
    stat = folder.stat()
    if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
        raise OSError(f"command channel directory must be private: {folder}")
    name = hashlib.sha256(key.encode()).hexdigest()[:12]
    path = folder / (name + ".sock")
    generation = folder / (name + ".master")
    previous = generation.read_text() if generation.exists() else None
    if previous == master:
        if alive(path):
            return path
        raise OSError(CONNECTION_LOST)
    path.unlink(missing_ok=True)
    generation.write_text(master)
    log_path = folder / (name + ".log")
    with log_path.open("wb") as log:
        service = subprocess.Popen(
            [sys.executable, "-B", str(SCRIPT), "serve", str(path), *ssh],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
            start_new_session=True,
        )
    until = time.monotonic() + BOOT_TIMEOUT + 1
    while time.monotonic() < until:
        if alive(path):
            return path
        if service.poll() is not None:
            break
        time.sleep(0.05)
    if service.poll() is None:
        service.terminate()
    detail = log_path.read_bytes()[-1500:].decode(errors="replace").strip()
    raise OSError(f"{CONNECTION_LOST}{': ' + detail if detail else ''}")


def forward_input(client, remote, finished):
    try:
        while not finished.is_set():
            kind, data = receive(client)
            if kind not in (b"I", b"E"):
                raise ValueError("unexpected command input")
            if not finished.is_set():
                send(remote, kind, data)
    except (EOFError, ValueError, OSError):
        if not finished.is_set():
            try:
                send(remote, b"K")
            except OSError:
                pass


def relay(connection, worker):
    with connection.makefile("rb", buffering=0) as client, connection.makefile("wb", buffering=0) as output:
        try:
            kind, request = receive(client)
        except (EOFError, OSError, ValueError):
            return
        if kind != b"C":
            return
        send(worker.stdin, b"C", request)
        finished = threading.Event()
        uploader = threading.Thread(target=forward_input, args=(client, worker.stdin, finished))
        uploader.start()
        downstream = True
        try:
            while True:
                kind, data = receive(worker.stdout)
                if downstream:
                    try:
                        send(output, kind, data)
                    except OSError:
                        downstream = False
                if kind == b"X":
                    return
        finally:
            finished.set()
            connection.shutdown(socket.SHUT_RD)
            uploader.join()


def serve(path, ssh):
    remote = SCRIPT.with_name("channel_server.py").read_text(encoding="utf-8")
    command = "exec python3 -u -c " + shlex.quote(remote)
    worker = subprocess.Popen([*ssh, command], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
    try:
        if not select.select([worker.stdout], [], [], BOOT_TIMEOUT)[0]:
            raise OSError("timed out starting the remote Python command channel")
        if read_exact(worker.stdout, len(READY)) != READY:
            raise OSError("unexpected remote startup output instead of the command-channel handshake")
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(path)
            listener.listen()
            while True:
                ready = select.select([listener, worker.stdout], [], [], IDLE_TIMEOUT)[0]
                if worker.stdout in ready or not ready:
                    return
                connection, _ = listener.accept()
                with connection:
                    try:
                        relay(connection, worker)
                    except (EOFError, BrokenPipeError):
                        if worker.poll() is not None or select.select([worker.stdout], [], [], 0)[0]:
                            raise
    finally:
        worker.stdin.close()
        if worker.poll() is None:
            worker.terminate()
        try:
            worker.wait(timeout=2)
        except subprocess.TimeoutExpired:
            worker.kill()
            worker.wait()


def upload_stdin(connection, finished):
    with connection.makefile("wb", buffering=0) as output:
        try:
            while not finished.is_set():
                if not select.select([0], [], [], 0.1)[0]:
                    continue
                data = os.read(0, CHUNK)
                send(output, b"I" if data else b"E", data)
                if not data:
                    return
        except OSError:
            pass


def run(path, timeout, command, *, terminal=False, stdin=True):
    limit = float(timeout)
    if not math.isfinite(limit) or limit < 0:
        raise ValueError("command deadline must be a nonnegative number of seconds")
    request = {"timeout": limit, "command": command}
    old_terminal = None
    with connect(path) as connection, connection.makefile("rb", buffering=0) as incoming:
        if terminal and os.isatty(0):
            size = shutil.get_terminal_size()
            request["terminal"] = [size.lines, size.columns]
            request["term"] = os.environ.get("TERM")
            old_terminal = termios.tcgetattr(0)
        with connection.makefile("wb", buffering=0) as output:
            send(output, b"C", json.dumps(request).encode())
            if not stdin:
                send(output, b"E")
        finished = threading.Event()
        uploader = threading.Thread(target=upload_stdin, args=(connection, finished)) if stdin else None
        if old_terminal is not None:
            tty.setraw(0)
        if uploader:
            uploader.start()
        try:
            while True:
                kind, data = receive(incoming)
                if kind == b"X":
                    return int(data)
                output = sys.stdout.buffer if kind == b"O" else sys.stderr.buffer
                output.write(data)
                output.flush()
        finally:
            finished.set()
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            if uploader:
                uploader.join()
            if old_terminal is not None:
                termios.tcsetattr(0, termios.TCSADRAIN, old_terminal)


def interrupted(_signum, _frame):
    raise KeyboardInterrupt


def main(args):
    mode, *args = args
    if mode == "serve":
        serve(args[0], args[1:])
    elif mode == "start":
        print(ensure(*args[:3], args[3:]))
    elif mode == "run":
        return run(*args[:3], stdin=False)
    elif mode == "run-stdin":
        return run(*args[:3])
    elif mode == "shell":
        return run(args[0], "0", command='exec "${SHELL:-/bin/sh}" -i', terminal=True)
    elif mode == "rsync":
        # The first argument is rsync's destination host. The selected
        # authenticated channel already identifies that endpoint.
        if args[:1] != ["pku"] or args[1:3] != ["rsync", "--server"]:
            raise ValueError("unexpected rsync remote-shell arguments")
        # rsync supplies shell-escaped arguments. Let the remote shell unpack
        # them exactly as it would for the ordinary ssh transport.
        return run(os.environ["PKU_CHANNEL_SOCKET"], os.environ["PKU_CHANNEL_TIMEOUT"],
                   command=" ".join(args[1:]))
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)
    except (EOFError, OSError, ValueError) as error:
        print(f"error: {error or CONNECTION_LOST}", file=sys.stderr)
        sys.exit(255)
