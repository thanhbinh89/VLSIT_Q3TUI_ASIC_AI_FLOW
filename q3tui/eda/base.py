"""EDA adapter base: roles, normalised results, subprocess runner. See docs/spec/architecture.md."""

from __future__ import annotations

import contextvars
import functools
import os
import shlex
import shutil
import subprocess
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

from q3tui.hdl.filelist import Filelist

ROLES = ("syntax", "simulator", "lint", "debug")


@dataclass
class ToolDiagnostic:
    severity: str  # error | warning | info
    code: str
    message: str
    file: str | None = None
    line: int | None = None


@dataclass
class ToolResult:
    role: str
    vendor: str
    ok: bool
    command: list[str] = field(default_factory=list)
    returncode: int | None = None
    duration_s: float = 0.0
    log_path: str | None = None
    diagnostics: list[ToolDiagnostic] = field(default_factory=list)
    timed_out: bool = False
    summary: str = ""
    stopped: bool = False  # killed on the caller's request (`stop`), not judged

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def errors(self) -> list[ToolDiagnostic]:
        return [d for d in self.diagnostics if d.severity == "error"]


@dataclass
class ToolRequest:
    """Inputs shared by all roles; adapters use what they need."""

    filelist: Filelist
    top: str
    extra_args: list[str] = field(default_factory=list)
    testbench_files: list[Path] = field(default_factory=list)
    script: Path | None = None  # formal TCL / lint rules etc.


class ToolAdapter(Protocol):
    role: str
    vendor: str

    def available(self) -> bool: ...

    def run(self, request: ToolRequest, workdir: Path) -> ToolResult: ...


class ToolUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class ToolEnv:
    """How to activate EDA tools: an optional setup script and/or environment modules.

    Commands run as `bash -c '<prelude> && exec <cmd>'` so `module load` works even though
    `module` is a shell function that subprocesses don't inherit.
    """

    setup_script: str | None = None
    modules: tuple[str, ...] = ()
    modules_init: str | None = None  # default: $MODULESHOME/init/bash

    def prelude(self) -> str:
        steps = []
        if self.setup_script:
            steps.append(f"source {shlex.quote(self.setup_script)} >/dev/null")
        if self.modules:
            init = self.modules_init or os.path.join(os.environ.get("MODULESHOME", "/usr/share/modules"), "init", "bash")
            steps.append(f"source {shlex.quote(init)}")
            steps.append(f"module load {shlex.join(self.modules)} >/dev/null")
        return " && ".join(steps)

    def wrap(self, cmd: list[str]) -> list[str]:
        prelude = self.prelude()
        return ["bash", "-c", f"{prelude} && exec {shlex.join(cmd)}"] if prelude else cmd

    @functools.lru_cache(maxsize=64)
    def which(self, binary: str) -> str | None:
        prelude = self.prelude()
        if not prelude:
            return shutil.which(binary)
        proc = subprocess.run(
            ["bash", "-c", f"{prelude} && command -v {shlex.quote(binary)}"],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else None


# The tools this process runs right now (FR-08 R3). A tool runs in a session (and process group) of its own, so the terminal's Ctrl-C never
# reaches it, and a cancelled step stops waiting for the thread that runs it: without this, a cancelled run left Design Compiler running
# (and the q3tui process alive, waiting for that thread at exit), and a second Ctrl-C left it with PPID 1. `TOOL_OWNER` names who runs the
# tool (the engine sets it to its run of a step; anyio's worker threads see it): a cancelled step stops only its own tools.
TOOL_OWNER: contextvars.ContextVar[object | None] = contextvars.ContextVar("q3tui_tool_owner", default=None)
_LIVE: dict[int, object | None] = {}  # process group -> its owner
_LIVE_LOCK = threading.Lock()
_ALL = object()
STOP_GRACE_S = 5.0  # SIGTERM, then SIGKILL after this


def live_tools(owner: object = _ALL) -> list[int]:
    """The process groups of the tools running now (those of `owner`, else all)."""
    with _LIVE_LOCK:
        return [g for g, o in _LIVE.items() if owner is _ALL or o is owner]


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def stop_tools(owner: object = _ALL, grace_s: float | None = None) -> list[int]:
    """Stop the tools this process runs (those of `owner`, else all) with everything they started: SIGTERM to each process group, SIGKILL
    to what is left after `grace_s`. Blocks until they are gone (at most `grace_s` + 2 s); returns the groups still alive (none, normally).
    The threads that waited for them return at once (the tool's result: no exit code)."""
    import signal

    grace = STOP_GRACE_S if grace_s is None else grace_s
    groups = live_tools(owner)
    for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 2.0)):
        groups = [g for g in groups if _group_alive(g)]
        for g in groups:
            try:
                os.killpg(g, sig)
            except (ProcessLookupError, PermissionError):
                pass
        end = time.monotonic() + wait
        while groups and time.monotonic() < end and any(_group_alive(g) for g in groups):
            time.sleep(0.1)
    return [g for g in groups if _group_alive(g)]


# A tool's output goes to its log as it comes, never whole into memory: a simulation that hangs and prints every cycle
# (a mutant that starves a channel: >2 GB in a minute) killed Q3TUI itself when it was buffered until the timeout.
LOG_REPEAT_KEEP = 20  # an identical line is logged this many times; the rest are counted (cover hits, a looping message)
LOG_HEAD_BYTES = 32 << 20  # then only the last LOG_TAIL_BYTES are kept
LOG_TAIL_BYTES = 4 << 20
_LOG_DISTINCT = 200_000  # distinct lines whose repeats are tracked


def run_command(
    cmd: list[str],
    workdir: Path,
    log_path: Path,
    timeout_s: int,
    tool_env: ToolEnv | None = None,
    env: dict[str, str] | None = None,
    stop=None,
) -> tuple[int | None, str, float, bool]:
    """Run a tool, combined output streamed to log_path (repeated lines and the middle of a huge output left out,
    with a note saying so). Returns (rc, output = the log, seconds, timed_out); a timeout kills the whole process tree, and so
    does `stop` (a threading.Event) once it is set: rc None, not timed out."""
    import collections
    import signal
    import threading

    workdir.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    argv = tool_env.wrap(cmd) if tool_env else cmd
    start = time.monotonic()
    with open(log_path, "wb") as log:
        log.write(f"$ {shlex.join(cmd)}\n".encode())
        try:
            proc = subprocess.Popen(argv, cwd=workdir, env={**os.environ, **(env or {})}, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        except FileNotFoundError as exc:
            log.write(f"command not found: {exc.filename}\n".encode())
            rc, timed_out = 127, False
        else:
            with _LIVE_LOCK:
                _LIVE[proc.pid] = TOOL_OWNER.get()  # (start_new_session: its pid is its process group)
            seen: dict[bytes, int] = {}
            tail: collections.deque[bytes] = collections.deque()
            st = {"written": 0, "tail": 0, "omitted": 0, "repeats": 0}

            def pump() -> None:
                for line in iter(proc.stdout.readline, b""):
                    key = line[:512]
                    n = seen.get(key, 0)
                    if n or len(seen) < _LOG_DISTINCT:
                        seen[key] = n + 1
                    if n >= LOG_REPEAT_KEEP:
                        st["repeats"] += 1
                    elif st["written"] < LOG_HEAD_BYTES:
                        log.write(line)
                        st["written"] += len(line)
                    else:
                        tail.append(line)
                        st["tail"] += len(line)
                        while st["tail"] > LOG_TAIL_BYTES:
                            st["tail"] -= len(dropped := tail.popleft())
                            st["omitted"] += len(dropped)

            reader = threading.Thread(target=pump, daemon=True)
            reader.start()
            stopped = False
            try:
                rc, timed_out = _wait(proc, timeout_s, stop), False
            except (subprocess.TimeoutExpired, _Stopped) as why:
                rc, timed_out, stopped = None, isinstance(why, subprocess.TimeoutExpired), isinstance(why, _Stopped)
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            try:
                left = _reap_group(proc.pid)  # (what the tool started and left running: a server whose client crashed, a background job)
            finally:
                with _LIVE_LOCK:
                    _LIVE.pop(proc.pid, None)
            reader.join(timeout=30)
            if st["omitted"]:
                log.write(f"\n[q3tui: {st['omitted']} bytes of output left out here]\n".encode())
            log.writelines(tail)
            if st["repeats"]:
                top = sorted(((k, v) for k, v in seen.items() if v > LOG_REPEAT_KEEP), key=lambda kv: -kv[1])[:5]
                log.write(f"\n[q3tui: {st['repeats']} repeated line(s) left out after {LOG_REPEAT_KEEP} copies each: ".encode()
                          + b"; ".join(k.rstrip(b"\n")[:120] + f" x{v}".encode() for k, v in top) + b"]\n")
            if timed_out:
                log.write(f"\n[q3tui: killed after {timeout_s} s (timeout)]\n".encode())
            if stopped:
                log.write(b"\n[q3tui: stopped (the run no longer needed it)]\n")
            if left:
                log.write(f"\n[q3tui: {left} process(es) the tool left running were stopped]\n".encode())
    elapsed = time.monotonic() - start
    text = log_path.read_text(errors="replace")
    return rc, text.split("\n", 1)[1] if "\n" in text else "", elapsed, timed_out


def _reap_group(pgid: int, grace_s: float = 3.0) -> int:
    """Stop what is left of a tool's process group once the tool is done (it runs in a session of its own): VC Static's server kept 25 GB after its shell crashed (rv32iv_sm). Gently first, then for sure. Returns how many were left."""
    import signal

    def alive() -> list[int]:
        out = []
        for d in Path("/proc").iterdir() if Path("/proc").is_dir() else []:
            if d.name.isdigit():
                try:
                    if os.getpgid(int(d.name)) == pgid:
                        out.append(int(d.name))
                except (ProcessLookupError, PermissionError, OSError):
                    pass
        return out

    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return 0
    left = len(alive()) or 1
    for sig, wait in ((signal.SIGTERM, grace_s), (signal.SIGKILL, 1.0)):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            return left
        end = time.monotonic() + wait
        while time.monotonic() < end:
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                return left
            time.sleep(0.1)
    return left


class _Stopped(Exception):
    pass


def _wait(proc, timeout_s: int, stop) -> int:
    """proc.wait(timeout_s), and _Stopped as soon as `stop` is set."""
    if stop is None:
        return proc.wait(timeout=timeout_s)
    end = time.monotonic() + timeout_s
    while True:
        try:
            return proc.wait(timeout=max(0.0, min(0.5, end - time.monotonic())))
        except subprocess.TimeoutExpired:
            if time.monotonic() >= end:
                raise
            if stop.is_set():
                raise _Stopped from None


def compile_settled(tool, request, workdir: Path):
    """A compile that did not finish (killed, timed out — rv32im: VCS hung 600 s while several units ran it) is the tool's problem, not the code's: run once more; the caller reports one that still does not
    finish as such, never as errors of the code it compiled."""
    result = tool.compile(request, workdir)
    if (result.timed_out or result.returncode is None) and not result.errors:
        result = tool.compile(request, workdir)
    return result


def unfinished(result) -> bool:
    """The tool never finished (no exit code / timed out) and reported no error: nothing to blame on the code."""
    return (result.timed_out or result.returncode is None) and not result.errors
