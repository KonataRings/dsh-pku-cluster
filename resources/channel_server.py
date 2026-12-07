"""Remote endpoint for the single SSH command channel."""

import errno
import json
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import termios
import time
import fcntl


HEADER = struct.Struct("!cI")
CHUNK = 65536
MAX_FRAME = 1024 * 1024
READY = b"pku-channel/1\n"


def read_exact(stream, size):
    data = bytearray()
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not chunk:
            raise EOFError
        data.extend(chunk)
    return bytes(data)


def receive(stream):
    kind, size = HEADER.unpack(read_exact(stream, HEADER.size))
    if size > MAX_FRAME:
        raise ValueError("oversized command-channel frame")
    return kind, read_exact(stream, size)


def send(stream, kind, data=b""):
    if len(data) > MAX_FRAME:
        raise ValueError("oversized command-channel frame")
    frame = memoryview(HEADER.pack(kind, len(data)) + data)
    while frame:
        frame = frame[stream.write(frame):]
    stream.flush()


class Command:
    def __init__(self, request):
        shell = os.environ.get("SHELL") or "/bin/sh"
        argv = [shell, "-c", request["command"]]
        self.terminal = request.get("terminal")
        self.process = None
        if self.terminal:
            self.pid, fd = pty.fork()
            if self.pid == 0:
                try:
                    fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", *self.terminal, 0, 0))
                    if request.get("term"):
                        os.environ["TERM"] = request["term"]
                    os.execvp(argv[0], argv)
                except OSError as error:
                    print(error, file=sys.stderr)
                    os._exit(127)
            self.input = fd
            self.outputs = {fd: b"O"}
        else:
            self.process = subprocess.Popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=True,
            )
            self.pid = self.process.pid
            self.input = self.process.stdin.fileno()
            self.outputs = {self.process.stdout.fileno(): b"O", self.process.stderr.fileno(): b"R"}
        os.set_blocking(self.input, False)
        self.pty_fd = self.input if self.terminal else None
        self.code = None

    def poll(self):
        if self.process is not None:
            return self.process.poll()
        if self.code is None:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
            if pid:
                self.code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else -os.WTERMSIG(status)
        return self.code

    def close_input(self):
        if self.input is not None and self.process is not None:
            self.process.stdin.close()
        self.input = None

    def stop(self):
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        if self.terminal:
            try:
                os.killpg(os.tcgetpgrp(self.pty_fd), signal.SIGKILL)
            except OSError:
                pass

    def close(self):
        if self.process is not None:
            for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
                stream.close()
        else:
            os.close(self.pty_fd)


def execute(request, incoming, outgoing, stopped):
    command = Command(request)
    limit = request["timeout"]
    deadline = time.monotonic() + limit if limit else float("inf")
    pending = b""
    try:
        while True:
            # A process blocked in filesystem I/O may never reap. Drop its
            # pipes and keep serving commands on the SSH channel.
            now = time.monotonic()
            if now >= deadline:
                send(outgoing, b"R", f"error: remote command timed out after {limit:g}s\n".encode())
                return 124
            code = command.poll()
            if code is not None and not command.outputs:
                return code if code >= 0 else 128 - code
            reads = list(command.outputs)
            if not pending:
                reads.append(incoming.fileno())
            ready, writable, _ = select.select(
                reads, [command.input] if pending else [], [], min(0.1, deadline - now),
            )
            for fd in ready:
                if fd == incoming.fileno():
                    kind, data = receive(incoming)
                    if kind == b"K":
                        return 130
                    if kind == b"I" and command.input is not None:
                        pending = data
                    if kind == b"E":
                        if command.terminal and command.input is not None:
                            pending = b"\x04"
                        else:
                            command.close_input()
                else:
                    try:
                        data = os.read(fd, CHUNK)
                    except OSError as error:
                        if not command.terminal or error.errno != errno.EIO:
                            raise
                        data = b""
                    if data:
                        send(outgoing, command.outputs[fd], data)
                    else:
                        del command.outputs[fd]
            if writable and pending and command.input is not None:
                try:
                    pending = pending[os.write(command.input, pending):]
                except BlockingIOError:
                    continue
                except BrokenPipeError:
                    pending = b""
                    command.close_input()
    finally:
        if command.poll() is None or command.outputs:
            command.stop()
        command.close()
        if command.poll() is None:
            stopped.append(command)


def serve():
    incoming = os.fdopen(0, "rb", buffering=0, closefd=False)
    outgoing = sys.stdout.buffer
    outgoing.write(READY)
    outgoing.flush()
    stopped = []
    while True:
        for command in stopped[:]:
            if command.poll() is not None:
                stopped.remove(command)
        if not select.select([incoming], [], [], 1)[0]:
            continue
        try:
            kind, data = receive(incoming)
            if kind != b"C":
                continue
            try:
                code = execute(json.loads(data), incoming, outgoing, stopped)
            except OSError as error:
                send(outgoing, b"R", f"error: {error}\n".encode())
                code = 127
            send(outgoing, b"X", str(code).encode())
        except (EOFError, BrokenPipeError):
            return


if __name__ == "__main__":
    serve()
