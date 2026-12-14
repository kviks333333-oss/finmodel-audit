"""Serial, networkless calculation service. Only its Unix socket is shared with the API."""

import base64
import binascii
import json
import os
from pathlib import Path
import resource
import signal
import socket
import struct
import subprocess
import tempfile
import time
from contextlib import contextmanager

JAIL = Path("/jail")
SOCKET = Path("/run/finmodel-sandbox/research.sock")
REQUEST_LIMIT = 30 * 1024 * 1024
NOBODY = 65534
TRANSFER_TIMEOUT = 15


def receive(conn, size, deadline):
    body = bytearray()
    while len(body) < size:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Request transfer deadline exceeded")
        conn.settimeout(remaining)
        part = conn.recv(min(size - len(body), 65536))
        if not part:
            raise ValueError("Incomplete request")
        body.extend(part)
    return body


def read_request(conn):
    deadline = time.monotonic() + TRANSFER_TIMEOUT
    (size,) = struct.unpack("!I", receive(conn, 4, deadline))
    if not 0 < size <= REQUEST_LIMIT:
        raise ValueError("Request too large")
    return json.loads(receive(conn, size, deadline))


def enter_jail(work, is_script):
    os.chroot(JAIL)
    os.chdir(work)
    os.setgroups([])
    os.setgid(NOBODY)
    os.setuid(NOBODY)
    os.umask(0o077)
    memory = 384 if is_script else 1536
    for name, value in (
        (resource.RLIMIT_CPU, 8 if is_script else 40),
        (resource.RLIMIT_AS, memory * 1024**2),
        (resource.RLIMIT_FSIZE, (2 if is_script else 64) * 1024**2),
        (resource.RLIMIT_NOFILE, 96 if is_script else 256),
        (resource.RLIMIT_CORE, 0),
    ):
        resource.setrlimit(name, (value, value))


@contextmanager
def calc_temp(work, enabled):
    # LibreOffice uses /tmp for its local bootstrap socket even when TMPDIR is set.
    # The image symlinks /tmp here; only the active scenario receives a writable tmp.
    link = JAIL / "runs" / "calc-tmp"
    link.unlink(missing_ok=True)
    if enabled:
        link.symlink_to(work, target_is_directory=True)
    try:
        yield
    finally:
        link.unlink(missing_ok=True)


def execute(req):
    op = req.get("op")
    if op not in {"script", "scenario"}:
        raise ValueError("Unknown operation")
    data = req["data"]
    if not isinstance(data, dict) or len(json.dumps(data)) > 180000:
        raise ValueError("Invalid parameters")
    with tempfile.TemporaryDirectory(dir=JAIL / "runs") as run:
        root = Path(run)
        # Other run directories are removed before accepting the next connection.
        root.chmod(0o711)
        work = root / "work"
        work.mkdir(mode=0o700)
        os.chown(work, NOBODY, NOBODY)
        payload = root / "request.json"
        payload.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        payload.chmod(0o444)
        if req.get("book") is not None:
            content = base64.b64decode(req["book"], validate=True)
            if len(content) > 20 * 1024**2:
                raise ValueError("Workbook too large")
            source = root / "original.xlsx"
            source.write_bytes(content)
            source.chmod(0o444)
        cwd = "/" + str(work.relative_to(JAIL))
        with (
            calc_temp(cwd, op == "scenario"),
            tempfile.TemporaryFile() as stdout,
            tempfile.TemporaryFile() as stderr,
        ):
            proc = subprocess.Popen(
                ["/usr/local/bin/python", "-I", "/opt/research/execute.py", op],
                preexec_fn=lambda: enter_jail(cwd, op == "script"),
                start_new_session=True,
                close_fds=True,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                env={
                    "PATH": "/usr/local/bin:/usr/bin:/bin",
                    "HOME": cwd,
                    "TMPDIR": cwd,
                    "LANG": "C.UTF-8",
                    "SAL_USE_VCLPLUGIN": "svp",
                    "OPENBLAS_NUM_THREADS": "1",
                    "OMP_NUM_THREADS": "1",
                },
            )
            try:
                code = proc.wait(timeout=15 if op == "script" else 80)
            finally:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            if code:
                raise ValueError("Isolated execution failed or reached a resource limit")
            stdout.seek(0)
            raw = stdout.read(96_001)
            if len(raw) > 96_000:
                raise ValueError("Output exceeds limit")
            result = json.loads(raw)
            if type(result) is not dict:
                raise ValueError("Expected a JSON result")
            if op == "scenario" and result.get("ok"):
                target = work / "after" / "scenario.xlsx"
                if target.resolve().parent != (work / "after") or target.is_symlink():
                    raise ValueError("Unexpected scenario output")
                if target.stat().st_size > 20 * 1024**2:
                    raise ValueError("Recalculated copy exceeds the artifact limit")
                result["scenario_xlsx"] = base64.b64encode(target.read_bytes()).decode("ascii")
            return result


def main():
    SOCKET.parent.mkdir(exist_ok=True, parents=True)
    os.chown(SOCKET.parent, 0, 10001)
    SOCKET.parent.chmod(0o750)
    SOCKET.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(SOCKET))
        os.chown(SOCKET, 0, 10001)
        SOCKET.chmod(0o660)
        listener.listen(8)
        while True:
            conn, _ = listener.accept()
            with conn:
                try:
                    result = execute(read_request(conn))
                except (
                    ValueError,
                    KeyError,
                    TypeError,
                    OSError,
                    binascii.Error,
                    subprocess.SubprocessError,
                    RecursionError,
                ) as exc:
                    result = {"ok": False, "error": str(exc)[:350]}
                try:
                    raw = json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
                    conn.settimeout(TRANSFER_TIMEOUT)
                    conn.sendall(struct.pack("!I", len(raw)) + raw)
                except (ValueError, OSError):
                    pass


if __name__ == "__main__":
    main()
