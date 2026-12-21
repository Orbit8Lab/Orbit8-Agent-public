"""Sandboxed execution of agent-generated code.

Two independent walls:

1. **Containment** — the script runs as a separate process (`python -I -S`:
   isolated mode, no site-packages, no user site), in a scratch directory
   holding only a COPY of the input file, with an empty environment, a hard
   wall-clock timeout, and POSIX resource limits (CPU, address space, file
   size, no core dumps). Process-level limits stop accidents; deployments
   that ingest adversarial files should wrap this in a container
   (`docker run --network none --read-only`) — documented, not pretended.

2. **Distrust of output** — callers never look at the sandbox's side
   effects. Only stdout crosses back, and the caller must validate it
   against a schema before anything downstream sees it (codegen.py).

With ``packages=True`` (intake and task scripts, #63/#100) a guard is
prepended to the script:

- **imports:** the standard library plus the vetted parsers only;
  network, process and ctypes modules (and their C halves) are refused;
- **files** (a Python audit hook): reads only inside the sandbox folder
  and the Python install; writes, deletes, renames and sqlite databases
  only inside the sandbox folder; no processes, signals, permission
  changes or sqlite extensions. So a script can read the copies it was
  given (a source file, a job snapshot) and nothing else on the machine,
  e.g. another job's folder.

The audit hook is a guard against mistakes and casual misuse inside one
interpreter, not a security boundary against hostile native code; the
container remains the boundary for that.
"""
from __future__ import annotations

import resource
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

MAX_OUTPUT_BYTES = 20_000_000        # refuse runaway stdout

#: Third-party packages an intake script may import (#63): read-only
#: parsers for the formats clients send. Everything else outside the
#: standard library is refused at import time.
VETTED_PACKAGES = frozenset({"openpyxl", "et_xmlfile", "xlrd", "yaml",
                             "defusedxml"})
#: Standard-library modules refused even so: no network, no processes.
#: (Containment is the process limits and, in production, the container;
#: this makes an attempt fail loudly and early instead.)
REFUSED_STDLIB = frozenset({"socket", "ssl", "http.client", "http.server",
                            "urllib.request", "ftplib", "smtplib", "poplib",
                            "imaplib", "telnetlib", "xmlrpc.client",
                            "subprocess", "multiprocessing", "asyncio",
                            "ctypes", "webbrowser",
                            # their C halves, importable under another name
                            "_socket", "_ssl", "_posixsubprocess", "_ctypes",
                            "_multiprocessing"})

_GUARD = r"""
import sys as _sys, os as _os
_SITE = __SITE__
_ALLOWED = __ALLOWED__
_REFUSED = __REFUSED__
_STDLIB = set(_sys.stdlib_module_names)
_HERE = _os.path.realpath(_os.path.dirname(_os.path.abspath(__file__)))
_READ_ROOTS = tuple(_os.path.realpath(p) + _os.sep for p in
                    {_HERE, _SITE, _sys.prefix, _sys.base_prefix,
                     _sys.exec_prefix, _sys.base_exec_prefix,
                     "/usr/share/zoneinfo"} if p)
_DEVICES = {"/dev/null", "/dev/urandom", "/dev/random"}
_WRITE_FLAGS = _os.O_WRONLY | _os.O_RDWR | _os.O_CREAT | _os.O_APPEND | _os.O_TRUNC
class _Guard:
    def find_spec(self, name, path=None, target=None):
        top = name.split(".")[0]
        if name in _REFUSED or top in _REFUSED:
            raise ImportError(f"{name} is not allowed in an intake script")
        if top in _STDLIB or top in _ALLOWED or top == "orbit8_read":
            return None
        raise ImportError(f"{name} is not allowed in an intake script "
                          f"(allowed: the standard library, "
                          f"{', '.join(sorted(_ALLOWED))})")
def _real(path):
    if isinstance(path, int) or path is None:
        return None                       # an fd already open, or cwd
    if isinstance(path, bytes):
        path = path.decode("utf-8", "replace")
    return _os.path.realpath(_os.fspath(path))
def _inside(real, roots):
    return real == _HERE or (real + _os.sep).startswith(roots)
# #100: AI-written code only reads. Reads stay inside the scratch folder
# and the Python install; writes stay inside the scratch folder; no
# processes, signals, deletes or permission changes anywhere.
_BANNED = ("os.system", "os.exec", "os.posix_spawn", "os.spawn", "os.fork",
           "os.forkpty", "os.kill", "os.killpg", "os.chmod", "os.chown",
           "os.chflags", "os.symlink", "os.link", "os.truncate",
           "os.startfile", "socket.", "subprocess.", "ctypes.", "pty.",
           "urllib.Request", "webbrowser.", "shutil.rmtree", "os.putenv",
           "os.unsetenv", "os.setxattr", "os.removexattr",
           "sqlite3.enable_load_extension", "sqlite3.load_extension")
_PATHS_IN_SCRATCH = ("os.remove", "os.rmdir", "os.rename", "os.mkdir",
                     "os.utime", "shutil.copyfile", "shutil.copytree",
                     "shutil.move")
_LISTING = ("os.listdir", "os.scandir", "glob.glob", "os.walk")
def _hook(event, args):
    if event == "open":
        real = _real(args[0])
        if real is None or real in _DEVICES:
            return
        mode, flags = args[1] or "r", args[2] or 0
        writing = any(c in str(mode) for c in "wax+") or flags & _WRITE_FLAGS
        if writing and not _inside(real, (_HERE + _os.sep,)):
            raise PermissionError(f"writing outside the sandbox folder is not allowed: {real}")
        if not _inside(real, _READ_ROOTS):
            raise PermissionError(f"reading outside the sandbox folder is not allowed: {real}")
        return
    if event == "sqlite3.connect":
        # sqlite opens files in C, past the "open" event
        database = args[0] if args else ":memory:"
        if database in (":memory:", b":memory:", ""):
            return
        real = _real(database)
        if real is not None and not _inside(real, (_HERE + _os.sep,)):
            raise PermissionError(f"opening a database outside the sandbox folder is not allowed: {real}")
        return
    if event.startswith(_BANNED):
        raise PermissionError(f"{event} is not allowed in an intake script")
    if event.startswith(_PATHS_IN_SCRATCH):
        for arg in args[:2]:
            real = _real(arg) if isinstance(arg, (str, bytes, _os.PathLike)) else None
            if real is not None and not _inside(real, (_HERE + _os.sep,)):
                raise PermissionError(f"{event} outside the sandbox folder is not allowed: {real}")
    if event.startswith(_LISTING) and args:
        real = _real(args[0]) if isinstance(args[0], (str, bytes, _os.PathLike)) else None
        if real is not None and not _inside(real, _READ_ROOTS):
            raise PermissionError(f"listing outside the sandbox folder is not allowed: {real}")
_sys.meta_path.insert(0, _Guard())
_sys.path.append(_SITE)
# the script's own folder, for orbit8_read (python -I leaves it out); the
# import guard refuses every other name found there
_sys.path.insert(0, _HERE)
_os.environ["TMPDIR"] = _HERE
# system data some parsers read once on first use (openpyxl → mimetypes
# reads /etc/mime.types): load it before the walls go up
import mimetypes as _mt
_mt.init()
del _mt
_sys.addaudithook(_hook)
del _Guard
"""


@dataclass
class SandboxResult:
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


def _child_limits() -> None:
    """Applied in the child just before exec. Each limit is best-effort —
    macOS enforces some of these loosely; the container is the real wall."""
    for limit, value in (
            (resource.RLIMIT_CPU, 10),                   # seconds of CPU
            (resource.RLIMIT_AS, 512 * 1024 * 1024),     # 512 MB address space
            (resource.RLIMIT_FSIZE, 10 * 1024 * 1024),   # 10 MB file writes
            (resource.RLIMIT_CORE, 0),                   # no core dumps
            (resource.RLIMIT_NPROC, 16)):                # no fork bombs
        try:
            resource.setrlimit(limit, (value, value))
        except (ValueError, OSError):
            pass


def _site_packages() -> str:
    import site
    paths = site.getsitepackages()
    return paths[0] if paths else ""


def run_sandboxed(script: str, input_file, *,
                  timeout: float = 15.0,
                  packages: bool = False,
                  helpers: Optional[str] = None) -> SandboxResult:
    """Run ``script`` against a copy of the input file(s) in a scratch dir.

    ``input_file`` is one path or a sequence of them; the copies are passed
    as argv[1:] in the order given. Nothing else the script does is trusted
    or kept.

    Multiple inputs exist because a converter frequently needs to SEE more
    than one file to do its job: game exports commonly ship one file per
    locale, so the source text and the translation live apart and neither
    file is bilingual on its own. Handing the adapter one file at a time
    made that layout unreadable — it could only ever find a source with no
    target, and produced correctly-shaped, entirely useless output.

    Every wall is unchanged: separate ``python -I -S`` process, empty env,
    POSIX rlimits, scratch copies, and only stdout crossing back.
    """
    files = ([input_file] if isinstance(input_file, (str, Path))
             else list(input_file))
    if not files:
        raise ValueError("no input file given")
    with tempfile.TemporaryDirectory(prefix="orbit8-sbx-") as scratch:
        scratch_dir = Path(scratch)
        names = []
        for index, source in enumerate(files):
            # Numbered copies: the real names may collide, contain spaces,
            # or leak a client path into the sandbox.
            target = scratch_dir / (
                f"input{index}{Path(source).suffix or '.dat'}")
            shutil.copyfile(source, target)
            names.append(target.name)
        adapter = scratch_dir / "adapter.py"
        if packages:
            # #63: the vetted parsers become importable through an import
            # guard; the process still runs isolated (-I -S), with an
            # empty environment and the same limits.
            script = (_GUARD.replace("__SITE__", repr(_site_packages()))
                      .replace("__ALLOWED__", repr(sorted(VETTED_PACKAGES)))
                      .replace("__REFUSED__", repr(sorted(REFUSED_STDLIB)))
                      + script)
        if helpers:
            (scratch_dir / "orbit8_read.py").write_text(helpers,
                                                         encoding="utf-8")
        adapter.write_text(script, encoding="utf-8")
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-S", str(adapter), *names],
                cwd=scratch_dir,
                env={},                       # no keys, no proxies, no HOME
                capture_output=True,
                timeout=timeout,
                preexec_fn=_child_limits,
            )
        except subprocess.TimeoutExpired as err:
            return SandboxResult(
                returncode=-1,
                stdout=(err.stdout or b"")[:2000].decode("utf-8", "replace"),
                stderr=f"timed out after {timeout}s",
                timed_out=True)
        stdout = proc.stdout[:MAX_OUTPUT_BYTES].decode("utf-8", "replace")
        stderr = proc.stderr[:20_000].decode("utf-8", "replace")
        if len(proc.stdout) > MAX_OUTPUT_BYTES:
            return SandboxResult(returncode=1, stdout="",
                                 stderr="stdout exceeded 20MB limit")
        return SandboxResult(returncode=proc.returncode,
                             stdout=stdout, stderr=stderr)
