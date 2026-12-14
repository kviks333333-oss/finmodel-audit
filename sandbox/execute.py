"""Entry point inside the read-only chroot. All stdout is a bounded JSON envelope."""

import contextlib
import ctypes
import errno
import importlib.metadata
import json
import math
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
from zipfile import ZipFile

ORIGINAL = Path("../original.xlsx").resolve()


def restrict_script():
    """Code runs as nobody, with no broker socket, /proc, other workspaces or credentials."""
    lib = ctypes.CDLL("libseccomp.so.2", use_errno=True)
    lib.seccomp_init.argtypes = [ctypes.c_uint32]
    lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    ctx = lib.seccomp_init(0x7FFF0000)
    if not ctx:
        raise RuntimeError("Sandbox initialization failed")
    try:
        for name in (
            "socket",
            "socketpair",
            "connect",
            "clone",
            "clone3",
            "fork",
            "vfork",
            "execve",
            "execveat",
            "ptrace",
            "process_vm_readv",
            "process_vm_writev",
            "kill",
            "tgkill",
            "pidfd_open",
            "pidfd_getfd",
            "io_uring_setup",
            "setns",
            "unshare",
            "mount",
        ):
            number = lib.seccomp_syscall_resolve_name(name.encode("ascii"))
            if number >= 0 and lib.seccomp_rule_add(ctx, 0x00050000 | errno.EPERM, number, 0):
                raise RuntimeError("Sandbox policy installation failed")
        if lib.seccomp_load(ctx):
            raise RuntimeError("Sandbox policy unavailable")
    finally:
        lib.seccomp_release(ctx)


def run_script(req):
    restrict_script()
    namespace = {"__name__": "financial_check", "WORKBOOK": str(ORIGINAL) if ORIGINAL.is_file() else None}
    log = Path("check.log")
    with (
        log.open("w", encoding="utf-8") as stream,
        contextlib.redirect_stdout(stream),
        contextlib.redirect_stderr(stream),
    ):
        exec(compile(req["code"], "financial_check.py", "exec"), namespace)
        result = namespace["check"](req["values"], req["params"])
    with log.open("r", encoding="utf-8", errors="replace") as stream:
        excerpt = stream.read(1500)
    return {
        "ok": True,
        "result": result,
        "log": excerpt,
        "versions": {"python": platform.python_version(), "openpyxl": importlib.metadata.version("openpyxl")},
    }


def calc_command(*options):
    # Direct startup avoids the desktop splash launcher's dependence on /proc.
    program = "/usr/lib/libreoffice/program"
    cmd = [
        program + "/soffice.bin",
        "-env:INIFILENAME=file://" + program + "/sofficerc",
        "-env:BRAND_BASE_DIR=file:///usr/lib/libreoffice",
        *options,
    ]
    env = {
        **os.environ,
        "LD_LIBRARY_PATH": program,
        "URE_BOOTSTRAP": "vnd.sun.star.pathname:" + program + "/fundamentalrc",
    }
    for _ in range(2):
        proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, env=env, timeout=32)
        if proc.returncode != 81:  # EXITHELPER_NORMAL_RESTART after the first profile initialization
            break
    if proc.returncode:
        raise ValueError(f"LibreOffice conversion failed (exit {proc.returncode})")
    return proc.stdout.decode(errors="replace").strip()


def recalc(source, out):
    out.mkdir()
    calc_command(
        "--headless",
        "--nologo",
        "--norestore",
        "--nolockcheck",
        "-env:UserInstallation=" + (Path.cwd() / "lo-profile").as_uri(),
        "--convert-to",
        "xlsx:Calc MS Excel 2007 XML",
        "--outdir",
        str(out.resolve()),
        str(source),
    )
    target = out / (source.stem + ".xlsx")
    if not target.is_file():
        raise ValueError("LibreOffice could not convert this workbook")
    return target


def scenario(req):
    from openpyxl import load_workbook

    with ZipFile(ORIGINAL) as archive:
        if any(
            "vbaproject" in n.lower()
            or "macrosheet" in n.lower()
            or n.lower().startswith(("xl/embeddings/", "xl/externallinks/", "xl/activex/", "xl/connections"))
            for n in archive.namelist()
        ):
            raise ValueError("Linked, embedded or macro-enabled content is outside scenario coverage")
    cached_book = load_workbook(ORIGINAL, data_only=True, read_only=True)
    editable = load_workbook(ORIGINAL)
    if any(
        cell.data_type == "f"
        and (
            not isinstance(cell.value, str)
            or re.search(r"(?:\[.+\]|\b(?:WEBSERVICE|DDE)\s*\()", cell.value, re.I)
        )
        for ws in editable
        for cell in ws._cells.values()
    ):
        raise ValueError("External, array or Data Table formulas exceed scenario coverage")
    targets = req["targets"]
    before_file = Path("base.xlsx").resolve()
    # The same serialization and engine are used on both sides of the comparison.
    if editable.calculation:
        editable.calculation.fullCalcOnLoad = True
        editable.calculation.calcMode = "auto"
    editable.save(before_file)
    changes = []
    for change in req["changes"]:
        sheet, addr, new = change["sheet"], change["cell"], change["value"]
        cell = editable[sheet][addr]
        if isinstance(new, str) and not new.startswith("="):
            raise ValueError("A scenario change must be a finite number or an Excel formula")
        if isinstance(new, str) and re.search(r"\[|\]|://|\||\b(?:WEBSERVICE|DDE)\s*\(", new, re.I):
            raise ValueError("External formulas are outside scenario coverage")
        changes.append({"sheet": sheet, "cell": addr, "old": cell.value, "new": new})
        cell.value = new
    after_file = Path("scenario.xlsx").resolve()
    editable.save(after_file)
    old = load_workbook(recalc(before_file, Path("before")), data_only=True, read_only=True)
    new = load_workbook(recalc(after_file, Path("after")), data_only=True, read_only=True)
    results = []
    for ref in targets:
        sheet, addr = ref["sheet"], ref["cell"]
        saved, before, after = [wb[sheet][addr].value for wb in (cached_book, old, new)]
        numeric = all(type(v) in (float, int) and math.isfinite(v) for v in (saved, before, after))
        same = numeric and math.isclose(saved, before, rel_tol=req["rel_tol"], abs_tol=req["abs_tol"])
        # A difference is reportable only after reconciliation with the source.
        results.append(
            {
                "sheet": sheet,
                "cell": addr,
                "saved": saved,
                "before": before,
                "after": after,
                "baseline_matches": same,
                "delta": after - before if same else None,
            }
        )
    engine = calc_command("--headless", "--version")
    return {
        "ok": True,
        "result": {"targets": results, "changes": changes},
        "versions": {"engine": engine, "openpyxl": importlib.metadata.version("openpyxl")},
        "log": "",
    }


if __name__ == "__main__":
    try:
        request = json.loads(Path("../request.json").read_text(encoding="utf-8"))
        output = run_script(request) if sys.argv[1] == "script" else scenario(request)
        print(json.dumps(output, allow_nan=False, ensure_ascii=False))
    except Exception as exc:
        print(
            json.dumps({"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:300]}"}, ensure_ascii=False)
        )
