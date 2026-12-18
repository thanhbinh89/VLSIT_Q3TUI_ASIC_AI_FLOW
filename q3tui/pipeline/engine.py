"""Pipeline engine: step graph, staleness, gates, entry points (docs/spec/pipeline.md)."""

from __future__ import annotations

import json
import os
import re
import shutil
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

import anyio

from q3tui.core.events import EventBus
from q3tui.pipeline.base import ImportTake, StepContext, StepDef, StepFailed, checkpoint_dir
from q3tui.pipeline.state import GateRecord, PipelineState
from q3tui.core.project import Project, sha256_file, sha256_json

DECISION_PREFIX = "[decision]"  # change requests that come from the user's own answers to a later step's question

Status = Literal["pending", "stale", "done", "user", "failed", "running", "missing_input", "unavailable"]
PACKAGE = Path(__file__).resolve().parents[1]  # the q3tui package: its files are named relative to it in the hashes

# runs of several flows share the design (`Engine._take_design`): the lock file of this process's outermost run (set by `Engine.run`), where
# the run says what it does with the design (`phase`: running, step, fix_wait, fixing), and what the step of this task holds of it
RUN_LOCK: ContextVar[Path | None] = ContextVar("q3tui_run_lock", default=None)
HOLD: ContextVar[str | None] = ContextVar("q3tui_design_hold", default=None)


def design_steps(project: Project) -> set[str]:
    """The steps of the design flows (`pipeline.design_flows`: spec … RTL): running one changes the design."""
    cached = getattr(project, "_design_steps", None)
    if cached is None:
        from q3tui import flows

        cached = set()
        for name in project.cfg.pipeline.design_flows:
            try:
                cached |= {s.id for s in flows.load_flow(name, project.root).steps}
            except Exception:  # noqa: BLE001 - a design flow that is not there makes no design step
                continue
        project._design_steps = cached  # type: ignore[attr-defined]
    return cached


@dataclass
class _Turn:
    """What a step took of the design (`Engine._take_design`): the phase its run goes back to when it ends."""

    restore: dict
    token: Token
    waited: bool


def _child_name(f: Path, real: Path, names: list[tuple[Path, str]]) -> str | None:
    """A child project's file by the child's name in the hashes and its place in the child (`Engine._key`, FR-14), None for a file of no child
    (`real`: `f` resolved; `names`: (root, name), the deepest first). Its place as the path gives it first: a file the child lists that is a
    link elsewhere is still the child's file."""
    if not names:
        return None
    for p in (Path(os.path.normpath(os.path.abspath(f))), real):
        for root, name in names:
            if p.is_relative_to(root):
                inside = p.relative_to(root).as_posix()
                return name if inside == "." else f"{name}/{inside}"
    return None


def _alive(pid: int) -> bool:
    """A process that is running (a run that ended and was not reaped yet, a zombie, has ended)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, IndexError):
        return True


def merge_states(disk: dict, mine: dict, base: dict) -> dict:
    """pipeline.json as another process left it (`disk`) with this process's changes since it last synced (`mine` against `base`) on top: per
    step, what this process changed wins and the rest is the disk's; change requests are merged item by item (one run consumes, another
    adds); the cost adds up. Runs of different flows share the file this way."""
    out = dict(disk)
    for field in ("steps", "gates", "accepted_defaults", "closed_questions", "step_meta", "sections"):
        d, m, b = dict(disk.get(field) or {}), mine.get(field) or {}, base.get(field) or {}
        for k in set(m) | set(b):
            if m.get(k, _NONE) == b.get(k, _NONE):
                continue
            if k in m:
                d[k] = m[k]
            else:
                d.pop(k, None)
        out[field] = d
    for field in ("feedback", "feedback_history"):
        d, m, b = {k: list(v) for k, v in (disk.get(field) or {}).items()}, mine.get(field) or {}, base.get(field) or {}
        for k in set(m) | set(b):
            mk, bk = m.get(k, []), b.get(k, [])
            if mk == bk:
                continue
            gone = [x for x in bk if x not in mk]
            cur = [x for x in d.get(k, []) if x not in gone] + [x for x in mk if x not in bk and x not in d.get(k, [])]
            if cur:
                d[k] = cur
            else:
                d.pop(k, None)
        out[field] = d
    out["total_cost_usd"] = float(disk.get("total_cost_usd") or 0) + float(mine.get("total_cost_usd") or 0) - float(base.get("total_cost_usd") or 0)
    for field in ("top", "cost_resets", "version"):
        if mine.get(field) != base.get(field):
            out[field] = mine.get(field)
    return out


_NONE = object()

# step_meta key: input file -> [the hash the step saw, the hash Q3TUI rewrote it to outside a run] (`_refresh_questions_file`, FR-11 R7)
SEEN = "inputs_seen"

Outcome = Literal["complete", "gate", "failed", "unavailable", "blocked", "cancelled", "restart"]


@dataclass
class StepView:
    name: str
    title: str
    status: Status
    gate: Literal["none", "open", "approved"]
    edited: list[str]
    open_questions: int
    detail: str = ""

    @property
    def ready(self) -> bool:
        return self.status in ("done", "user") and self.gate != "open"



def describe_error(exc: BaseException) -> str:
    """The real error(s) inside task-group wrappers, e.g. "StageError: model_x: …" instead of
    "ExceptionGroup: unhandled errors in a TaskGroup (1 sub-exception)"."""
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(describe_error(e) for e in exc.exceptions)
    if isinstance(exc, StepFailed):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"

def failure_kind(exc: BaseException) -> str:
    """`tool` when the step's tool failed (crashed, timed out, missing, bad command: eda.tools.ToolBroken / eda.base.ToolUnavailable, also as
    the cause of a StepFailed), else `step` (the design, the step's own checks, an LLM stage…)."""
    from q3tui.eda.base import ToolUnavailable
    from q3tui.eda.tools import ToolBroken

    seen = 0
    while exc is not None and seen < 5:
        if isinstance(exc, (ToolBroken, ToolUnavailable)):
            return "tool"
        exc, seen = exc.__cause__, seen + 1
    return "step"


class EngineError(RuntimeError):
    pass


class Engine:
    def __init__(self, project: Project, bus: EventBus | None = None, steps: list[StepDef] | None = None,
                 flow: "flows.Flow | None" = None):
        from q3tui import flows

        self.project = project
        self.bus = bus or EventBus()
        if steps is not None:  # built by the caller (tests, extensions): a flow of exactly these steps
            self.flow = flow or flows.Flow("custom", [flows.StepSpec(s.name, s.kind or s.name) for s in steps])
            self.steps: list[StepDef] = steps
        else:
            self.flow = flow or flows.load_flow(project.flow_ref(), project.root)
            self.steps = flows.build_steps(self.flow)
            flows.apply_overrides(self.flow, project.cfg.pipeline.step_flow)
            for step in self.steps:  # q3tui.yaml `pipeline.step_options` on top of the flow file's options
                step.options = {**step.options, **(project.cfg.pipeline.step_options.get(step.name) or {})}
        self.by_name = {s.name: s for s in self.steps}
        self.state_path = project.state_dir / "pipeline.json"
        self.state = PipelineState.load(self.state_path)
        self._upgrade_records()
        self._base = self.state.model_dump(mode="json")  # (the state as last synced with pipeline.json: what this process changed is the difference)
        self._running: set[str] = set()  # steps executing right now (0 or 1; `running_steps` lists them all)
        from q3tui.core.stats import StatsRecorder

        if not getattr(self.bus, "stats_recorder", None):  # once per bus, however many engines share it
            self.bus.stats_recorder = StatsRecorder(project.state_dir / "stats.jsonl")
            self.bus.subscribe(self.bus.stats_recorder)
        self._drop_decisions_for_user_steps()
        self._refresh_reports()

    @property
    def running(self) -> str | None:
        """One running step's name (None: nothing is running), for the single-name messages (quit confirm, reset's
        error); `running_steps` lists all of them."""
        return next(iter(self._running), None)

    @running.setter
    def running(self, value: str | None) -> None:
        self._running = {value} if value else set()

    @property
    def running_steps(self) -> list[str]:
        return sorted(self._running)

    def is_running(self, name: str) -> bool:
        return name in self._running

    def user_owned(self, name: str) -> bool:
        """The step's output is yours (a hand-written spec, imported RTL …): no step rewrites it for a decision."""
        step = self.by_name.get(name)
        rec = self.state.steps.get(name)
        return step is not None and ((rec is not None and rec.origin == "user") or (rec is None and step.existing_user_outputs(self)))

    def _drop_decisions_for_user_steps(self) -> None:
        """Decisions queued for a user-provided step (before they were refused: a later step's gap on your own spec) would
        make it "stale" and run it with nothing to regenerate from: dropped."""
        dropped = []
        for name, fb in list(self.state.feedback.items()):
            if fb and self.user_owned(name):
                keep = [f for f in fb if not f.startswith(DECISION_PREFIX)]
                if len(keep) != len(fb):
                    dropped.append(name)
                    self.state.feedback[name] = keep
        if dropped:
            self.save()
            self.bus.emit("log", None, message=f"dropped queued decisions for {', '.join(dropped)}: its output is yours, nothing rewrites it")

    def _refresh_reports(self) -> None:
        changed = False
        for step in self.steps:
            try:
                written = step.refresh_reports(self)
            except Exception as exc:  # noqa: BLE001 - a report is never worth failing the startup
                self.bus.emit("warning", step.name, message=f"could not re-render reports: {exc}")
                continue
            rec = self.state.steps.get(step.name)
            for path in written:
                rel = self.project.rel(path)
                if rec is not None and rel in rec.outputs:
                    rec.outputs[rel] = sha256_file(path)
                    changed = True
                self.bus.emit("log", step.name, message=f"re-rendered {rel} (newer report layout)")
        if changed:
            self.save()

    # -- state helpers ----------------------------------------------------------------------

    read_only = False  # `q3tui tui --read-only`: look, never change anything

    def save(self) -> None:
        """This process's changes into pipeline.json, merged with what runs of other flows wrote meanwhile (`merge_states`)."""
        if self.read_only:
            return
        other = self.owner_run()
        if other:  # another process runs this flow and owns its state: this one only watches
            if not getattr(self, "_warned_watch", False):
                self._warned_watch = True
                self.bus.emit("warning", None, message=f"a run of {self.flow.name} is going on in another process (pid {other['pid']}): "
                                                       "watching only — nothing is saved here until it ends")
            return
        import fcntl

        self.project.ensure_state_dir()
        mine = self.state.model_dump(mode="json")
        with open(self.project.state_dir / "pipeline.lock", "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)  # (one writer at a time: read, merge, write)
            try:
                disk = json.loads(self.state_path.read_text()) if self.state_path.is_file() else None
            except ValueError:
                disk = None
            merged = mine if disk is None else merge_states(disk, mine, self._base)
            PipelineState.model_validate(merged).save(self.state_path)
        self._base = mine

    def sync(self) -> None:
        """Between steps, while runs of other flows go on: this run's changes out, theirs in (a step they finished, a change they queued)."""
        if self.read_only or self.owner_run():
            return
        self.save()
        self.reload()

    # -- one run per flow (a TUI may watch a run started elsewhere) -----------------------------

    WAIT_S = 2.0  # how often a run looks again at a step another run is executing

    @property
    def lock_path(self) -> Path:
        return self.project.state_dir / f"run.{re.sub(r'[^A-Za-z0-9_.-]', '_', self.flow.name)}.lock"

    def other_runs(self) -> list[dict]:
        """The runs of other, live processes in this project folder, any flow ({pid, started, flow, phase}). `run.lock`: a Q3TUI from before
        runs were per flow (it ran whatever flow)."""
        out = []
        for f in sorted(self.project.state_dir.glob("run*.lock")):
            try:
                info = json.loads(f.read_text())
                pid = int(info["pid"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if pid != os.getpid() and _alive(pid):  # (a run that was killed left its lock behind)
                out.append({**info, "flow": info.get("flow") or ("?" if f.name == "run.lock" else f.name[4:-5])})
        return out

    def other_run(self) -> dict | None:
        """The run of this flow in another, live process ({pid, started, flow}), or None: one run per flow."""
        return next((r for r in self.other_runs() if r["flow"] in (self.flow.name, "?")), None)

    def owner_run(self) -> dict | None:
        """The run of this flow in another process that owns the state (only it saves pipeline.json): `other_run`, unless that run was
        cancelled and its process is only ending (phase `cancelled`: it saves nothing any more)."""
        other = self.other_run()
        return None if other and other.get("phase") == "cancelled" else other

    def _take_lock(self, phase: str | None = None) -> None:
        """This run's lock; phase None: as this process left it (a run that takes it again after a flow run inside it keeps what it holds of
        the design), else `running`."""
        self.project.ensure_state_dir()
        info = {"pid": os.getpid(), "started": datetime.now().isoformat(timespec="seconds"), "flow": self.flow.name, "phase": phase or "running"}
        if phase is None:
            try:
                old = json.loads(self.lock_path.read_text())
                if int(old["pid"]) == os.getpid():
                    info.update({k: old[k] for k in ("started", "phase", "step") if k in old})
            except (OSError, ValueError, KeyError, TypeError):
                pass
        self.lock_path.write_text(json.dumps(info))

    def _drop_lock(self) -> None:
        try:
            if int(json.loads(self.lock_path.read_text())["pid"]) == os.getpid():
                self.lock_path.unlink()
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def reload(self) -> None:
        self.state = PipelineState.load(self.state_path)
        self._upgrade_records()
        self._base = self.state.model_dump(mode="json")

    def _upgrade_records(self) -> None:
        """Done results an earlier Q3TUI recorded, taken as this one records them when nothing they were made from changed:
        - a step whose inputs grew (`StepDef.inputs_before`): its result, recorded with the hash of the inputs it had, is taken as made from the
          inputs of now when it still holds for the files added (`kept_on_upgrade`), else it is stale (FR-13 C: simulate and the RTL);
        - a step that reads files of child projects, recorded with those files named by their absolute path (before FR-14): its hash under those
          names is the record's (so only where its steps ran: elsewhere the names were others; `rekey` writes the new hash into pipeline.json,
          and takes the place they ran in).
        Done on the state as read, before this process changes anything: it is what pipeline.json says, never written over a newer record of
        another process; the step's next run records the new hash."""
        kids = self._child_names()
        for step in self.steps:
            rec = self.state.steps.get(step.name)
            if rec is None or rec.status != "done" or rec.origin == "user" or not rec.inputs_hash:
                continue
            try:
                before = step.inputs_before(self)
                ins = step.inputs(self) if before is not None or kids else []
                reads_child = self._reads_child(ins, kids)
                if before is None and not reads_child:
                    continue
                now = self.inputs_hash(step, inputs=ins, names=kids)
                if rec.inputs_hash == now:
                    continue
                if reads_child and rec.inputs_hash == self.inputs_hash(step, inputs=ins, names=[]):
                    rec.inputs_hash = now
                elif (before is not None and rec.inputs_hash in {self.inputs_hash(step, inputs=before, names=n) for n in (kids, [])}
                      and step.kept_on_upgrade(self, rec)):
                    rec.inputs_hash = now
            except Exception:  # noqa: BLE001 — a step whose files cannot be listed now: left as recorded (stale)
                continue

    def rekey(self, at: Path | None = None) -> list[str]:
        """FR-14: write into pipeline.json the inputs hash of this version for every done step of this flow that an earlier Q3TUI recorded with the
        files of the child projects named by their absolute path, when it is up to date under those names: here (`at` None), or with the project
        at `at` when its steps ran (its absolute path then: a copy made before the upgrade, `q3tui rekey --from`). Only that hash changes, and only
        while pipeline.json still holds the hash recorded then (under its lock: a step another run records meanwhile keeps its record). After it,
        a copy of the project and its children in the same layout finds those steps up to date. Returns the steps it changed."""
        from q3tui.flows.rtl.lib import children

        kids = self._child_names()
        if self.read_only or not kids or not self.state_path.is_file():
            return []
        then = [] if at is None else children.hash_names(self, Path(os.path.abspath(at)))
        import fcntl

        changed: list[str] = []
        with open(self.project.state_dir / "pipeline.lock", "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            self.reload()  # (the records as pipeline.json has them now: its change requests and seen versions are in the hashes)
            disk = json.loads(self.state_path.read_text())
            for step in self.steps:
                d = (disk.get("steps") or {}).get(step.name)
                if not isinstance(d, dict) or d.get("status") != "done" or d.get("origin") == "user" or not d.get("inputs_hash"):
                    continue
                try:
                    ins = step.inputs(self)
                    if not self._reads_child(ins, kids):
                        continue
                    now = self.inputs_hash(step, inputs=ins, names=kids)
                    if d["inputs_hash"] != now and d["inputs_hash"] == self.inputs_hash(step, inputs=ins, names=then):
                        d["inputs_hash"] = now
                        changed.append(step.name)
                except Exception:  # noqa: BLE001 — a step whose files cannot be listed now: left as recorded
                    continue
            if changed:
                PipelineState.model_validate(disk).save(self.state_path)
        self.reload()
        return changed

    def _child_names(self) -> list[tuple[Path, str]]:
        """The child projects' roots with the names their files have in the hashes (`children.hash_names`); [] without children."""
        from q3tui.flows.rtl.lib import children

        return children.hash_names(self)

    def _reads_child(self, files: list[Path], names: list[tuple[Path, str]]) -> bool:
        """Any of `files` is a child project's (its name in the hashes is the child's, `_child_name`)."""
        root = self.project.root
        return bool(names) and any(_child_name(f, r, names) is not None for f in files if not (r := f.resolve()).is_relative_to(root))

    def path_dependent_inputs(self, step: StepDef) -> list[str]:
        """The step's inputs named in its hash by their absolute path: outside the project, the q3tui package and the child projects (the user's
        ~/.q3tui, a library). At another place of the project they are still there under the same names; a copy of them elsewhere has other
        names, and the step reads stale (FR-14 R3: `status` says so)."""
        root, names = self.project.root, self._child_names()
        out = set()
        for f in step.inputs(self):
            r = f.resolve()
            if not (r.is_relative_to(root) or r.is_relative_to(PACKAGE) or _child_name(f, r, names) is not None):
                out.add(self.project.rel(f))
        return sorted(out)

    def _path_note(self, step: StepDef) -> str:
        """The note of a step whose inputs changed: its inputs hashed by their absolute path, when it has some (a copy of the project elsewhere
        names them otherwise: that alone makes it stale there); '' when none."""
        try:
            fixed = self.path_dependent_inputs(step)
        except Exception:  # noqa: BLE001 — a note never fails the status
            return ""
        return f"inputs hashed by absolute path: {', '.join(fixed[:2])}{' …' if len(fixed) > 2 else ''}" if fixed else ""

    def step(self, name: str) -> StepDef:
        if name not in self.by_name:
            raise EngineError(f"unknown step '{name}' (steps: {', '.join(self.by_name)})")
        return self.by_name[name]

    def _key(self, f: Path, names: list[tuple[Path, str]] | None = None) -> str:
        """A file's name in the hashes: relative to the project; a built-in one (a template, the default rules) relative to the q3tui package,
        so another checkout or install of Q3TUI with the same files leaves every step as it is (by its absolute path, running the TUI from a
        second checkout made each step with a built-in input stale); a child project's by the child as `child_projects` names it and its place
        in the child (`../isp_raw/src/rtl/filelist.f`), so another checkout, or a copy of the project with its children in the same layout,
        leaves every step as it is too (FR-14: by its absolute path, every step reading a child's file was stale there). `names`: the children's
        names (`_child_names`; [] names their files by their path, as before FR-14). Any other file outside the project by its absolute path:
        it stays where it is when the project moves (the user's ~/.q3tui, a library), `path_dependent_inputs`."""
        r = f.resolve()
        if not r.is_relative_to(self.project.root):
            if r.is_relative_to(PACKAGE):
                return "q3tui/" + str(r.relative_to(PACKAGE))
            name = _child_name(f, r, self._child_names() if names is None else names)
            if name is not None:
                return name
        return self.project.rel(f)

    def _hash_files(self, files: list[Path], names: list[tuple[Path, str]] | None = None) -> dict[str, str]:
        names = self._child_names() if names is None else names
        return {self._key(f, names): sha256_file(f) for f in files if f.is_file()}

    def _inputs_hash_without_feedback(self, step: StepDef, feedback: list[str], files: dict[str, str] | None = None) -> str:
        """The inputs hash as it was before `feedback` was queued (to tell if anything else changed)."""
        saved = self.state.feedback.get(step.name, [])
        self.state.feedback[step.name] = [f for f in saved if f not in feedback]
        try:
            return self.inputs_hash(step, files)
        finally:
            self.state.feedback[step.name] = saved

    def inputs_hash(self, step: StepDef, files: dict[str, str] | None = None, inputs: list[Path] | None = None,
                    names: list[tuple[Path, str]] | None = None) -> str:
        """The hash of what the step's result is made from. `inputs`: those files instead of the step's inputs (`inputs_before`); `names`: the
        child projects' names for their files (`_key`; [] as before FR-14)."""
        ins = step.inputs(self) if inputs is None else inputs
        names = self._child_names() if names is None else names
        data = {
            "files": self._as_seen(step.name, self._hash_files(ins, names)) if files is None else files,
            "missing": sorted(self._key(f, names) for f in ins if not f.is_file()),
            "feedback": self.state.feedback.get(step.name, []),
        }
        opts = {k: step.options[k] for k in step.hashed_options if step.options.get(k) not in (None, "", [], {})}
        if opts:
            data["options"] = opts
        if step.checks_version:  # Q3TUI's checks on this step's result changed: re-check it (no LLM when it passes)
            data["checks"] = step.checks_version
        extra = step.extra_hash(self)  # (settings outside its options that change its result: project.memory_modules)
        if extra:
            data["extra"] = extra
        spec = self.flow.spec(step.name)
        if spec is not None and (spec.options or spec.deps is not None or spec.passes or spec.notes):  # the flow file's settings for it are inputs too
            data["flow"] = spec.fingerprint()
        return sha256_json(data)

    # -- flow: gates, labels ------------------------------------------------------------------------

    def gate_modes(self) -> dict[str, str]:
        """step -> gate mode (human | auto | auto_answer) for every step with a review gate. The flow file sets them;
        `pipeline.gates` (when set) replaces which steps have one; `pipeline.gate_modes` overrides the mode."""
        pc = self.project.cfg.pipeline
        modes = dict(self.flow.gates)
        if "gates" in pc.model_fields_set:
            modes = {g: modes.get(g, "human") for g in pc.gates}
        modes.update(pc.gate_modes)
        return {k: v for k, v in modes.items() if v != "none" and k in self.by_name}

    def spec_template(self) -> str | None:
        """The spec template the flow asked the spec step for (`options: {template: vlsit}`), None: the default one. Everything
        that shows or edits the spec's sections must load the same template the spec step wrote it with."""
        step = next((s for s in self.steps if s.kind == "spec"), None)
        return (step.options.get("template") if step else None) or None

    def session_mode(self) -> str:
        """"flow": every LLM task of the flow goes to one persistent session (VLSIT, like the original single Claude Code
        conversation); "fresh": per-stage sessions (Q3TUI flows; team mode may group them by role)."""
        return self.project.cfg.pipeline.session or self.flow.session

    def gate_mode(self, name: str) -> str | None:
        return self.gate_modes().get(name)

    def label(self, name: str) -> str:
        """The short tag shown before a step's name: the flow's, else its position."""
        spec = self.flow.spec(name)
        if spec is not None and spec.label:
            return spec.label
        names = [s.name for s in self.pipeline_steps]
        return str(names.index(name) + 1) if name in names else ""

    def gate_required(self, step: StepDef) -> bool:
        """A configured review gate — or a one-off one: a gateless step asked blocking questions."""
        if step.name in self.gate_modes():
            return True
        rec = self.state.gates.get(step.name)
        return rec is not None and rec.for_questions and rec.status == "open"

    # -- evaluation ---------------------------------------------------------------------------

    def evaluate(self, step: StepDef) -> StepView:
        rec = self.state.steps.get(step.name)
        gate_rec = self.state.gates.get(step.name)
        gate = "none" if not self.gate_required(step) else ("approved" if gate_rec and gate_rec.status == "approved" else "open")
        edited: list[str] = []
        detail = ""

        if self.is_running(step.name):
            status: Status = "running"
        elif rec and rec.status == "running" and (_alive(rec.pid) and rec.pid != os.getpid() if rec.pid else bool(self.other_runs())):
            status, detail = "running", "running in another process"
        elif rec and rec.status == "running":
            # left "running" by a process that was killed mid-step: interrupted — it runs again (never "yours")
            status, detail = ("stale" if rec.outputs else "pending"), "interrupted (the run was stopped during this step)"
        elif rec and rec.status == "done":
            status = "user" if rec.origin == "user" else "done"
            moved = rec.inputs_hash != self.inputs_hash(step)
            if moved or self.state.feedback.get(step.name):
                status = "stale"  # (change requests queued for it are never in its result: it runs for them)
            if moved:
                detail = self._path_note(step)
            current = self._hash_files(step.outputs(self))
            edited = sorted(p for p, h in rec.outputs.items() if current.get(p) not in (None, h))
        elif rec and rec.status == "failed":
            status, detail = "failed", rec.error or ""
        elif step.existing_user_outputs(self):
            status = "user"
        elif not step.implemented:
            status, detail = "unavailable", f"planned for {step.milestone}"
        elif (msg := step.missing_input(self)) is not None:
            status, detail = "missing_input", msg
        else:
            status = "pending"

        if status in ("stale", "failed") and not self.is_running(step.name):
            # a step that would run again waits too when what it needs is not there (e.g. the top simulation while
            # blocks are still being verified)
            msg = step.missing_input(self)
            if msg is not None:
                status, detail = "missing_input", msg
        if status == "user":
            gate = "none" if gate == "none" else "approved"  # your own artifacts need no review
        if status in ("pending", "missing_input", "unavailable", "failed") and gate == "open":
            gate = "none" if not rec else gate
        return StepView(step.name, step.title, status, gate, edited, self.open_question_count(step.name) if status in ("done", "user", "stale") else 0, detail)

    def view_files(self, name: str) -> list[Path]:
        """Extra files the flow file wants shown for a step (its `view` globs)."""
        spec = self.flow.spec(name)
        return sorted({p for g in (spec.view if spec else []) for p in self.project.root.glob(g) if p.is_file()})

    @property
    def pipeline_steps(self) -> list[StepDef]:
        """The steps of the pipeline, in order."""
        return list(self.steps)

    def status(self) -> list[StepView]:
        self._questions_memo = self.questions()
        try:
            return [self.evaluate(s) for s in self.pipeline_steps]
        finally:
            self._questions_memo = None

    # -- user actions ------------------------------------------------------------------------

    def approve(self, name: str, force: bool = False, auto: bool = False) -> str:
        """Approve a gate. Open non-blocking questions are closed with their default
        assumption (already written into the output); open blocking questions refuse
        the approval unless `force`."""
        step = self.step(name)
        view = self.evaluate(step)
        if not self.gate_required(step):
            return f"'{name}' has no review gate"
        if view.status not in ("done", "user"):
            raise EngineError(f"cannot approve '{name}': step is {view.status}")
        open_q = [q for q in self.questions() if q["step"] == name and q.get("status") == "open"]
        blocking = [q for q in open_q if q.get("blocking")]
        if blocking and not force:
            ids = ", ".join(q["id"] for q in blocking)
            raise EngineError(f"cannot approve '{name}': blocking question(s) {ids} need an answer (or approve with force)")
        if not force and not auto and not self.auto_confirm_reviews():
            # `auto` (gate mode "auto", or --yes/auto-answer's own force=True call): the gate still signs itself —
            # unconfirmed items simply do not count (RTM condition 2, "SVA traced"), same as a human who signs with none reviewed
            pending = step.pending_reviews(self)
            if pending:
                shown = ", ".join(pending[:5]) + (f", … ({len(pending)} total)" if len(pending) > 5 else "")
                raise EngineError(f"cannot approve '{name}': {len(pending)} item(s) not reviewed yet ({shown}) "
                                  "— review them, turn on auto-confirm (Settings → General), or approve with force")
        self._accept_defaults(step, open_q)
        self.state.gates[name] = GateRecord(status="approved", approved_at=datetime.now().isoformat(timespec="seconds"))
        step.on_approve(self)
        rec = self.state.steps.get(name)
        if rec is not None and rec.status == "done":  # (the step's own writes at approval are not user edits)
            rec.outputs = self._hash_files(step.outputs(self))
        if name == "spec":
            from q3tui.steps.spec.sections import mark_reviewed

            mark_reviewed(self)
        self.save()
        self.bus.emit("gate_resolved", name, gate=name, decision="approved", accepted_defaults=[q["id"] for q in open_q])
        note = f"; accepted the default for {', '.join(q['id'] for q in open_q)}" if open_q else ""
        return f"approved {name}{note}"

    def _accept_defaults(self, step: StepDef, open_q: list[dict], defer: bool = False) -> None:
        """Close open questions with their default assumption (already in the step's output)."""
        name = step.name
        accepted = self.state.accepted_defaults.setdefault(name, {})
        for q in open_q:
            accepted[q["id"]] = q.get("default_assumption") or "(no default — approved without an answer)"
            self._close_question(name, q, accepted[q["id"]], "default")
            todo = getattr(step, "default_to_apply", lambda q: None)(q)
            if todo:  # a default that is not in the step's output yet: a change to make
                self.push_decision(name, name, f"From {name} question {q['id']} ({q['question']}): {todo}", rebase=False)
                continue
            target = self.gap_target(name, q)
            if target and q.get("default_assumption"):
                # the default is already in this step's output; hand it to the step it belongs to,
                # without making this step redo its work because of that edit
                # (a step that only proposes has nothing to rebase)
                # accepted automatically (run --yes, auto-approve, no gate): recorded on the owning step and folded in
                # the next time it runs anyway — writing it down alone must not re-run the pipeline behind it
                self._push_decision(name, target, q, q["default_assumption"],
                                    rebase=not getattr(step, "proposes_only", False), defer=defer)
        self._refresh_questions_file(step)

    def _auto_answer_proposals(self, step: StepDef) -> bool:
        """pipeline.auto_answer: a step that only proposes gets its proposals accepted as suggested — you
        chose to run unattended — and the fix loop goes on (bounded by pipeline.max_fix_iterations)."""
        open_q = [q for q in self.questions() if q["step"] == step.name and q["status"] == "open"]
        if not open_q:
            return True
        meta = self.state.step_meta.setdefault(step.name, {})
        run = getattr(self, "_run_id", None)
        if meta.get("auto_answered_run") != run:  # the bound is per run: an earlier run's rounds do not use this one's up
            meta["auto_answered"], meta["auto_answered_run"] = 0, run
        rounds = int(meta.get("auto_answered", 0))
        if rounds >= self.project.cfg.pipeline.max_fix_iterations:
            self.bus.emit("warning", step.name, message=f"auto-answer: {rounds} round(s) of accepted proposals already "
                                                        f"(pipeline.max_fix_iterations); waiting for you on "
                                                        f"{', '.join(q['id'] for q in open_q)}")
            self.bus.emit("gate_opened", step.name, gate=step.name, open_questions=len(open_q),
                          files=[self.project.rel(p) for p in step.outputs(self)])
            return False
        for q in open_q:
            self.answer(q["id"], q.get("default_assumption") or "yes")
        meta["auto_answered"] = rounds + 1
        meta["loop"] = True  # the accepted changes update their steps, then this step runs again
        self.save()
        self.bus.emit("warning", step.name, message=f"auto-answer: accepted {', '.join(q['id'] for q in open_q)} as proposed "
                                                    f"(a changed document is re-reviewed by nobody — you are running unattended)")
        return True

    def pending_approvals(self) -> list[str]:
        """Gates that are open on a finished, up-to-date step, in pipeline order."""
        return [v.name for v in self.status() if v.gate == "open" and v.status in ("done", "user")]

    def approve_all(self, force: bool = False) -> list[str]:
        """Approve every open gate that can be approved. Gates with blocking questions are
        skipped (unless `force`); returns one line per gate."""
        lines = []
        for name in self.pending_approvals():
            try:
                lines.append(self.approve(name, force=force))
            except EngineError as exc:
                lines.append(f"skipped {name}: {exc}")
        stale = [v.name for v in self.status() if v.gate == "open" and v.status == "stale"]
        if stale:
            lines.append(f"out of date, run first: {', '.join(stale)}")
        return lines or ["nothing waiting for review"]

    def request_change(self, name: str, text: str) -> str:
        """Queue feedback for a step (also used for 'reject with feedback'); makes it stale.

        A request naming several units of the step (`[rtl:a] …` / `[rtl:b] …` paragraphs, or `[rtl:a] [rtl:b] …`: steps.common.scope_parts)
        is queued as one request per unit, each with its own text, and each is checked by the step on its own (FR-08 R1). While a run of
        this flow goes on in another process (it owns the state: `save` writes nothing here), the request is handed to that run, which takes
        it before its next step (FR-08 R2). The answer names the units it was queued for."""
        from q3tui.steps.common import scope_parts

        step = self.step(name)
        if not step.implemented:
            raise EngineError(f"'{name}' is not implemented yet")
        parts = [(u, t if u is None else f"[{name}:{u}] {t}".strip()) for u, t in scope_parts(text.strip(), name)]
        kept, refused = [], []
        for unit, part in parts:
            why = step.refuse_change(self, part)
            if why:
                refused.append((unit, why))
                self.bus.emit("warning", name, message=f"change request refused: {why}")
            else:
                kept.append((unit, part))
        if not kept:
            return "refused: " + "; ".join(dict.fromkeys(why for _, why in refused))
        units = list(dict.fromkeys(u for u, _ in kept if u is not None))
        what = (f" (unit{'s' if len(units) > 1 else ''} {', '.join(units)}"
                + (" and the whole step" if any(u is None for u, _ in kept) else "") + ")") if units else ""
        also = ("; refused: " + "; ".join(f"[{name}:{u}] {why}" if u else why for u, why in refused)) if refused else ""
        other = None if self.read_only else self.owner_run()
        if other:
            self._queue_op({"op": "change", "step": name, "text": text.strip(), "parts": [p for _, p in kept]})
            return (f"queued change for {name}{what}; a run of {self.flow.name} is going on in process {other['pid']}: it takes the change "
                    f"before its next step (the step re-runs in that run when it comes to it, else on the next `run`){also}")
        for _, part in kept:
            self.state.feedback.setdefault(name, []).append(part)
        if self.gate_required(step):
            self.state.gates[name] = GateRecord(status="open")
        self.save()
        self.bus.emit("gate_resolved", name, gate=name, decision="changes_requested", feedback=text)
        return f"queued change for {name}{what}; it will re-run on the next `run`{also}"

    # -- what other processes queue while a run of this flow goes on (FR-08 R2) ----------------------------------------------

    @property
    def queue_path(self) -> Path:
        return self.project.state_dir / f"queue.{re.sub(r'[^A-Za-z0-9_.-]', '_', self.flow.name)}.json"

    def queued(self) -> list[dict]:
        """The changes and answers other processes handed to the run of this flow, not taken yet ({op, step|id, text, pid, at})."""
        try:
            ops = json.loads(self.queue_path.read_text())
        except (OSError, ValueError):
            return []
        return ops if isinstance(ops, list) else []

    def _queue_op(self, op: dict) -> None:
        import fcntl

        self.project.ensure_state_dir()
        with open(self.project.state_dir / "pipeline.lock", "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)  # (the run takes them under the same lock)
            ops = [*self.queued(), {**op, "pid": os.getpid(), "at": datetime.now().isoformat(timespec="seconds")}]
            tmp = self.queue_path.with_name(self.queue_path.name + ".tmp")
            tmp.write_text(json.dumps(ops, indent=1))
            os.replace(tmp, self.queue_path)
        self.bus.emit("log", op.get("step"), message=f"{op['op']} handed to the run of {self.flow.name} going on in another process")

    def apply_queued(self) -> int:
        """Take the changes and answers queued for this flow's run (by another process while it went on) and apply them here, as if they were
        given here. Called by the run that owns the state: when it starts, before each step and when it ends. Returns how many."""
        if self.read_only or not self.queue_path.is_file() or self.owner_run():
            return 0
        import fcntl

        with open(self.project.state_dir / "pipeline.lock", "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            ops = self.queued()
            self.queue_path.unlink(missing_ok=True)
        for op in ops:
            who = f"queued by process {op.get('pid', '?')} at {str(op.get('at', '?')).replace('T', ' ')}"
            try:
                if op.get("op") == "change":
                    said = self.request_change(op["step"], op["text"])
                elif op.get("op") == "answer":
                    said = self.answer(op["id"], op["text"])
                elif op.get("op") == "confirm":
                    said = self.confirm(op["id"])
                else:
                    continue
                self.bus.emit("log", op.get("step"), message=f"{who}: {said}")
            except (EngineError, KeyError) as exc:
                self.bus.emit("warning", op.get("step"), message=f"a {op.get('op', '?')} {who} could not be applied: {exc}")
        return len(ops)

    def _close_question(self, step: str, q: dict, answer: str, how: str) -> None:
        """Record how a question was closed (how: answered | default | confirmed), with its text: an answer closes only the question it was
        given to (FR-11 R3). A record of another text under the same id (an id reused before FR-11) moves to `earlier` (FR-11 R6)."""
        from q3tui.steps.common import same_question

        records = self.state.closed_questions.setdefault(step, {})
        old = records.get(q["id"]) or {}
        earlier = list(old.get("earlier") or [])
        owner = self.by_name.get(step)
        subject = owner is not None and owner.question_id_is_its_subject(q["id"])
        if old.get("question") and not subject and not same_question(old["question"], q["question"]):
            earlier.append({k: old[k] for k in ("question", "answer", "how", "at") if k in old})
        records[q["id"]] = {
            "question": q["question"], "answer": answer, "how": how, "blocking": q.get("blocking", False),
            "at": datetime.now().isoformat(timespec="seconds"), **({"earlier": earlier} if earlier else {}),
        }

    def _refresh_questions_file(self, step: StepDef) -> None:
        """Rewrite the step's questions Markdown outside a run of it (an answer, a confirmation, accepted defaults). That is nobody's change:
        the step's recorded output hash follows the file (not a user edit), and a step that takes the file as an input and was up to date
        with it stays so, its recorded inputs hash unchanged: it keeps counting the version it saw while the file is the one written here
        (`SEEN`, `_as_seen`; FR-11 R7: the plain testbench's `simulate` takes all of `tb`'s outputs, so confirming a `tb` question made it stale).
        A run of the step that writes the same file leaves it so; anything else that changes the file makes the step stale as before."""
        writer = getattr(step, "write_questions_file", None)
        if writer is None:
            return
        where = getattr(step, "questions_file", None)
        takers = self._up_to_date_takers(where(self)) if where else []
        path = writer(self)
        rec = self.state.steps.get(step.name)
        if path and rec and self.project.rel(path) in rec.outputs:
            rec.outputs[self.project.rel(path)] = sha256_file(path)
        if not (path and path.is_file()):
            return
        key, now = self._key(path), sha256_file(path)
        for name, saw in takers:
            meta = self.state.step_meta.setdefault(name, {})
            seen = meta.setdefault(SEEN, {})
            if now == saw:
                seen.pop(key, None)
            else:
                seen[key] = [saw, now]
            if not seen:
                meta.pop(SEEN)

    def _up_to_date_takers(self, path: Path | None) -> list[tuple[str, str]]:
        """(step, the hash of `path` it counts) for every step that takes `path` as an input and is up to date (with the change requests
        queued for it or without them: a request is not a changed input)."""
        if path is None or not path.is_file():
            return []
        key, target = self._key(path), path.resolve()
        out: list[tuple[str, str]] = []
        for st in self.steps:
            rec = self.state.steps.get(st.name)
            if rec is None or rec.status != "done" or self.is_running(st.name):
                continue
            ins = st.inputs(self)
            if target not in {f.resolve() for f in ins}:
                continue
            files = self._as_seen(st.name, self._hash_files(ins))
            queued = self.state.feedback.get(st.name, [])
            if rec.inputs_hash == self.inputs_hash(st, files) or (queued and rec.inputs_hash == self._inputs_hash_without_feedback(st, queued, files)):
                out.append((st.name, files[key]))
        return out

    def _as_seen(self, name: str, files: dict[str, str]) -> dict[str, str]:
        """A step's input file hashes, each file Q3TUI rewrote outside a run since the step ran (`_refresh_questions_file`) counted as the
        version the step saw, as long as it is the version written then."""
        seen = (self.state.step_meta.get(name) or {}).get(SEEN)
        if not seen:
            return files
        return {k: seen[k][0] if k in seen and v == seen[k][1] else v for k, v in files.items()}

    def answer(self, question_id: str, text: str) -> str:
        current = {q["id"]: q for q in self.questions()}
        other = None if self.read_only else self.owner_run()
        if other:  # that run owns the state (and may be running the step that asked): it takes the answer before its next step (FR-08 R2)
            if question_id not in current:
                raise EngineError(f"unknown question '{question_id}'")
            self._queue_op({"op": "answer", "step": current[question_id].get("step"), "id": question_id, "text": text.strip()})
            return (f"answer to {question_id} queued; a run of {self.flow.name} is going on in process {other['pid']}: it takes the answer "
                    f"before its next step")
        for step in self.steps:
            answer_fn = getattr(step, "answer", None)
            if answer_fn and answer_fn(self, question_id, text):
                self.state.accepted_defaults.get(step.name, {}).pop(question_id, None)
                auto = (self.state.step_meta.get(step.name) or {}).get("auto_answers")
                if auto and question_id in auto:
                    auto.remove(question_id)  # (yours now, not the default an unattended run gave: _auto_answer_failure)
                q = current.get(question_id)
                if q is not None:
                    self._close_question(step.name, q, text.strip(), "answered")
                target = self.gap_target(step.name, q) if q is not None else None
                routes = getattr(step, "routes_answer", None)
                if target and routes is not None and not routes(q, text):
                    target = None  # e.g. a rejected proposal: nothing is sent anywhere
                if target:
                    self._push_decision(step.name, target, q, text.strip(), rebase=False)
                gate = self.state.gates.get(step.name)
                if gate and gate.for_questions and not any(
                        x["step"] == step.name and x["status"] == "open" and x.get("blocking") for x in self.questions()):
                    self.state.gates.pop(step.name)  # the one-off review is over: the run can go on
                self._refresh_questions_file(step)
                self.save()
                self.bus.emit("log", step.name, message=f"answered {question_id}" + (f" (handed to {target})" if target else ""))
                where = f"{target}, then {step.name}," if target else step.name
                return f"answered {question_id}; {where} will update on the next `run`"
        raise EngineError(f"unknown question '{question_id}'")

    def confirm(self, question_id: str) -> str:
        """Confirm a question's assumption as its answer (FR-11 R4; `q3tui answer ID --accept-default`, TUI picker "Confirm the
        assumption"): for an open question, or one closed by its default. The step's output already says it, so nothing is handed to the
        step the question belongs to and no step runs again: the step's answers file (an input of the step) is not written — the
        confirmation is kept with the accepted defaults (`closed_questions` how = confirmed) and the question shows as answered. A plain
        `answer` with the same text still updates the step and the step it belongs to (`answer all` relies on that)."""
        known = [q for q in self.questions() if q["id"] == question_id]
        q = next((x for x in known if not x.get("history")), None)
        if q is None:
            raise EngineError(f"{question_id} is no longer asked by the latest output: nothing to confirm" if known
                              else f"unknown question '{question_id}'")
        other = None if self.read_only else self.owner_run()
        if other:  # (as `answer`: the run that owns the state takes it before its next step)
            self._queue_op({"op": "confirm", "step": q["step"], "id": question_id})
            return (f"confirmation of {question_id} queued; a run of {self.flow.name} is going on in process {other['pid']}: it takes it "
                    "before its next step")
        step = self.by_name[q["step"]]
        if q["status"] == "answered":
            if q.get("confirmed"):
                return f"{question_id} is already confirmed: {q['answer']}"
            raise EngineError(f"{question_id} is answered ({q['answer']}): answer it again to change the answer")
        if getattr(step, "proposes_only", False):
            raise EngineError(f"{question_id} is a proposal of {step.name}: accept or reject it with `answer`")
        accepted_text = (q.get("answer") or "") if q["status"] == "default" else ""
        text = (q.get("default_assumption") or "").strip() or accepted_text.strip()
        if not text:
            raise EngineError(f"{question_id} assumes nothing: answer it (`q3tui answer {question_id} \"...\"`)")
        if getattr(step, "default_to_apply", lambda q: None)(q):
            raise EngineError(f"{step.name}'s output does not contain {question_id}'s assumption yet: answer it, or approve "
                              f"{step.name} to accept the default")
        self.state.accepted_defaults.setdefault(step.name, {})[question_id] = text
        auto = (self.state.step_meta.get(step.name) or {}).get("auto_answers")
        if auto and question_id in auto:
            auto.remove(question_id)  # (yours now)
        self._close_question(step.name, q, text, "confirmed")
        gate = self.state.gates.get(step.name)
        if gate and gate.for_questions and not any(
                x["step"] == step.name and x["status"] == "open" and x.get("blocking") for x in self.questions()):
            self.state.gates.pop(step.name)  # the one-off review is over: the run can go on
        self._refresh_questions_file(step)
        self.save()
        self.bus.emit("log", step.name, message=f"confirmed {question_id} (its assumption is the answer; nothing runs again)")
        return f"confirmed {question_id}: {text} — recorded as your answer; nothing is handed on, no step runs again"

    def answer_all(self) -> str:
        """Answer every open question with its default assumption as a real answer (blocking ones too): the step updates its
        document with it (an assumption written in the spec becomes a statement), as if you had typed it. A step that only proposes changes to
        your documents is skipped: its proposals are never accepted on your behalf."""
        done: list[str] = []
        skipped: list[str] = []
        for step in self.steps:
            open_q = [q for q in self.questions() if q["step"] == step.name and q["status"] == "open"]
            if not open_q:
                continue
            if getattr(step, "proposes_only", False):
                skipped += [q["id"] for q in open_q]
                continue
            plain = []
            for q in open_q:
                if q.get("default_assumption"):  # a real answer: the step (and the one that owns it) update the document with it
                    try:
                        self.answer(q["id"], q["default_assumption"])
                        continue
                    except EngineError:
                        pass
                plain.append(q)
            if plain:  # no default text to apply
                self._accept_defaults(step, plain)
            gate = self.state.gates.get(step.name)
            if gate and gate.for_questions:
                self.state.gates.pop(step.name)  # the one-off stop for blocking questions is over
            done += [q["id"] for q in open_q]
            self.bus.emit("log", step.name, message=f"answered with the defaults: {', '.join(q['id'] for q in open_q)}")
        self.save()
        if not done and not skipped:
            return "no open questions"
        return (f"answered {len(done)} question(s) with their defaults ({', '.join(done)}); the steps update on the next `run`" if done else "") \
            + (f"{'; ' if done else ''}left for you (proposals change your documents): {', '.join(skipped)}" if skipped else "")

    def gap_target(self, origin: str, q: dict) -> str | None:
        """The earlier step a question belongs to ("→ spec", or the flow's `gap_targets`), or None when
        the answer stays in `origin` (design choice, or a gap toward itself / a later step)."""
        from q3tui.steps.common import GAP_TARGETS

        # no kind given: the testbench's question is about its own work (a design choice), anyone else's a gap
        kind = q.get("kind") or ("design_choice" if origin.split(":")[-1] in ("tb", "testplan") else "spec_gap")
        target = self.flow.gap_targets.get(kind, GAP_TARGETS.get(kind))
        order = [s.name for s in self.steps]
        if target not in order or origin not in order or order.index(target) >= order.index(origin):
            return None
        rec = self.state.steps.get(target)
        if (rec is not None and rec.origin == "user") or (rec is None and self.by_name[target].existing_user_outputs(self)):
            return None  # your own artifact: no step rewrites it for a decision — the answer stays with the step that asked
        return target

    _GAP_HINT = {"spec": "The spec did not settle this; state it in the appropriate section."}

    def _push_decision(self, origin: str, target: str, q: dict, answer: str, rebase: bool, defer: bool = False) -> None:
        """A gap found by a later step was decided (answered, or its default accepted): a change request on the step
        it belongs to, applied at once — the run goes back and updates that step (the documents always say what was
        decided). `defer` is ignored (decisions used to wait for the step's next run)."""
        text = f"From {origin} question {q['id']} ({q['question']}): {answer}. " + self._GAP_HINT.get(target, "")
        text = text.rstrip()
        self.push_decision(target, origin, text, rebase)

    def _apply_old_deferred(self) -> None:
        """Projects from when accepted defaults waited: their queued decisions become change requests now."""
        for name, meta in self.state.step_meta.items():
            for d in meta.pop("deferred_decisions", []):
                self.state.feedback.setdefault(name, []).append(f"{DECISION_PREFIX} {d['text']}")
                if d.get("rebase"):
                    meta["rebase"] = sorted(set(meta.get("rebase", [])) | {d["origin"]})
        self.save()

    def deferred_decisions(self, name: str) -> list[dict]:
        """Accepted defaults recorded for `name` but not written into it yet (applied when it next runs)."""
        return list(self.state.step_meta.get(name, {}).get("deferred_decisions", []))

    def push_decision(self, target: str, origin: str, text: str, rebase: bool) -> None:
        """Queue a user decision made in a later step as a change request on `target`.

        rebase=True: the origin step's output already reflects the decision, so once the target
        absorbs it the origin step is marked up to date instead of re-running (keeps user edits)."""
        if self.user_owned(target):  # (see gap_target: the answer stays with the step that asked)
            self.bus.emit("log", origin, message=f"decision not sent to {target}: its output is yours")
            return
        self.state.feedback.setdefault(target, []).append(f"{DECISION_PREFIX} {text}")
        if rebase:
            meta = self.state.step_meta.setdefault(target, {})
            meta["rebase"] = sorted(set(meta.get("rebase", [])) | {origin})
        self.save()

    def push_spec_decision(self, origin: str, text: str, rebase: bool) -> None:
        self.push_decision("spec", origin, text, rebase)

    def questions(self) -> list[dict]:
        """Current questions of every step (status open / answered / default) plus closed ones
        that later runs dropped (history=True). An answer or default closes a question only if it was given to that
        question (FR-11 R3, `steps.common.question_status`): one given to another text of the same id leaves it open, with
        `reused` (that record). `confirmed`: a default you confirmed (`confirm`); `earlier`: the other texts the id had."""
        from q3tui.steps.common import derive_options, question_status

        out = []
        for step in self.steps:
            fn = getattr(step, "question_list", None)
            seen: set[str] = set()
            accepted = self.state.accepted_defaults.get(step.name, {})
            records = self.state.closed_questions.get(step.name, {})
            for q in (fn(self) if fn else []):
                q = dict(q, step=step.name)
                if not q.get("options"):  # every question has a pick list
                    q["options"] = derive_options(q.get("question", ""), q.get("default_assumption") or "")
                seen.add(q["id"])
                q["status"], q["answer"], reused = question_status(q["id"], q.get("question", ""), q.get("answer"), accepted, records,
                                                                   compare=not step.question_id_is_its_subject(q["id"]))
                rec = records.get(q["id"]) or {}
                if reused is not None:
                    q["reused"] = {k: reused[k] for k in ("question", "answer", "how", "at") if k in reused}
                elif q["status"] == "answered" and rec.get("how") == "confirmed":
                    q["confirmed"] = True
                if rec.get("earlier") or reused is not None:
                    q["earlier"] = list(rec.get("earlier") or []) + ([q["reused"]] if reused is not None else [])
                out.append(q)
            for qid, h in records.items():
                if qid not in seen:
                    out.append({"id": qid, "step": step.name, "question": h["question"], "answer": h["answer"],
                                "blocking": h.get("blocking", False), "default_assumption": "",
                                "status": "default" if h["how"] == "default" else "answered", "history": True, "closed_at": h["at"],
                                **({"confirmed": True} if h["how"] == "confirmed" else {}),
                                **({"earlier": list(h["earlier"])} if h.get("earlier") else {})})
        return out

    def settled_questions(self, name: str) -> list[dict]:
        """Questions of the steps before `name` that the user answered or accepted a default
        for: decisions later steps must apply and never ask again."""
        before = {s.name for s in self.steps[: [s.name for s in self.steps].index(name)]}
        if name in self.flow.sees:  # independence: decisions only reach steps allowed to see the step that made them
            before &= set(self.flow.sees[name])
        return [q for q in self.questions() if q["step"] in before and q["status"] in ("answered", "default") and q.get("answer")]

    def open_question_count(self, name: str) -> int:
        qs = getattr(self, "_questions_memo", None) or self.questions()
        return sum(q["step"] == name and q["status"] == "open" for q in qs)

    # -- cost ------------------------------------------------------------------------------------

    def cost_summary(self) -> dict:
        return {
            "total_usd": self.state.total_cost_usd,
            "steps": {n: r.cost_usd for n, r in self.state.steps.items() if r.cost_usd},
            "resets": self.state.cost_resets,
        }

    def reset_cost(self) -> str:
        amount = self.state.total_cost_usd
        self.state.cost_resets.append({"at": datetime.now().isoformat(timespec="seconds"), "amount_usd": round(amount, 4)})
        self.state.total_cost_usd = 0.0
        for rec in self.state.steps.values():
            rec.cost_usd = 0.0
        self.save()
        return f"pipeline cost reset to $0.00 (was ${amount:.2f}; recorded in pipeline.json cost_resets)"

    # -- reset ---------------------------------------------------------------------------------

    def downstream(self, name: str) -> list[str]:
        """`name` and every step that depends on it (transitively), in pipeline order."""
        affected = {name}
        for step in self.steps:
            if any(d in affected for d in step.deps):
                affected.add(step.name)
        return [s.name for s in self.steps if s.name in affected]

    def reset_plan(self, name: str, only: bool = False) -> dict[str, list[Path]]:
        """Files a reset would delete, per step. User-provided artifacts are never deleted."""
        self.step(name)
        plan: dict[str, list[Path]] = {}
        for n in [name] if only else self.downstream(name):
            step = self.by_name[n]
            rec = self.state.steps.get(n)
            files: list[Path] = []
            user_provided = (rec is not None and rec.origin == "user") or (rec is None and step.existing_user_outputs(self))
            if user_provided:
                plan[n] = []  # your own artifacts: forget nothing on disk
                continue
            if rec and rec.origin == "generated":
                files += [self.project.root / rel for rel in rec.outputs]
            files += step.reset_files(self)
            seen, keep = set(), []
            for f in files:
                r = f.resolve()
                if f.is_file() and r not in seen:
                    seen.add(r)
                    keep.append(f)
            plan[n] = keep
        return plan

    def reset(self, name: str, only: bool = False) -> list[Path]:
        """Delete generated outputs + review/answer state of `name` (and downstream); back up first."""
        if self.running:
            raise EngineError(f"'{', '.join(self.running_steps)}' is running; stop it before resetting")
        if self.read_only:
            raise EngineError("read-only: this TUI only looks (start it without --read-only to reset)")
        if self.other_run():
            raise EngineError(f"a run is going on in another process (pid {self.other_run()['pid']}): stop it before resetting")
        plan = self.reset_plan(name, only)
        files = [f for fs in plan.values() for f in fs]
        full = set(plan) >= {s.name for s in self.pipeline_steps}
        if full and self.session_mode() == "flow":  # starting over: the flow's one session must not remember the old design
            from q3tui.llm import roles

            notes = roles.notes_path(self.project, "flow")
            files += [notes] if notes.is_file() else []
            roles.team(self.project).reset("flow")
            self.bus.emit("log", name, message="reset the flow's LLM session too (it would remember the old design)")
        backup = self.project.backup(files)
        for f in files:
            f.unlink(missing_ok=True)
        for n in plan:
            self.by_name[n].on_reset(self)
            self.state.sections.pop(n, None)
            self.state.accepted_defaults.pop(n, None)
            self.state.closed_questions.pop(n, None)
            self.state.step_meta.pop(n, None)
            self.state.steps.pop(n, None)
            self.state.gates.pop(n, None)
            self.state.feedback.pop(n, None)
        self.save()
        where = f" (backup: {self.project.rel(backup)})" if backup else ""
        self.bus.emit("log", name, message=f"reset {', '.join(plan)}: removed {len(files)} file(s){where}")
        return files

    # -- imports (bring your own artifacts) ---------------------------------------------------

    def import_intent(self, text: str) -> Path:
        path = self.project.spec_dir / "intent.md"
        if path.is_file() and path.read_text().strip() == text.strip():
            return path
        self.project.backup([path])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text.strip() + "\n")
        return path

    def import_spec(self, files: list[Path], names: dict[Path, str] | None = None) -> list[Path]:
        dest = []
        for f in files:
            target = self.project.spec_dir / ((names or {}).get(f) or f.name)
            if f.resolve() != target.resolve():
                self.project.backup([target])
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, target)
            dest.append(target)
        return dest

    def import_record(self, kind: str) -> dict | None:
        """What the last import of `kind` brought in: {source, files: {relpath: sha}, at, (rtl) design, (tb) project, plan}. The folders are named
        relative to the project (`Project.ref`), so the record goes with it to another checkout (docs/spec/project-layout.md "A project in git")."""
        from q3tui.core.project import read_json

        return read_json(self.import_record_path(kind), default=None)

    def import_record_path(self, kind: str) -> Path:
        return self.project.state_dir / "imports" / f"{kind}.json"

    def import_sources(self) -> list[Path]:
        """The folders imported from that lie inside the project, and the project such a folder belongs to: no LLM stage reads them (their
        content is in the project's own folders now; the originals would leak the RTL into the testbench and back). Not a folder that holds
        the imported files themselves (the project's own `src/tb`, imported in place): its steps write there. The records name them relative to
        the project (`Project.ref`; FR-DDR-02: by their absolute path, a checkout at another place denied the folders of the first one)."""
        from q3tui.core.importer import KINDS

        root = self.project.root.resolve()
        out = []
        for kind in KINDS:
            rec = self.import_record(kind) or {}
            mine = [(root / f).resolve() for f in rec.get("files", {})]
            for src in (rec.get("source"), rec.get("project")):
                p = (root / src).resolve() if src else root
                if p != root and p.is_relative_to(root) and p.is_dir() and not any(f.is_relative_to(p) for f in mine):
                    out.append(p)
        return list(dict.fromkeys(out))

    def import_path(self, path: Path, kinds: set[str] | None = None, options: dict | None = None) -> dict:
        """Import a folder (or one file): spec documents into spec/, RTL / testbench and tests / SVA into the step of the
        flow that takes them (`StepDef.import_dir`). Sorted by code (core/importer.py). `options`: what goes with the files of one kind
        (tb: `plan`, `req_map`), for the step that takes them (`StepDef.take_import`). Returns {kind: [targets],
        skipped: [files not imported], not_taken: {kind: [files no step of this flow takes]}, why_not: {kind: the step's reason},
        notes: {kind: what came along, in lines}}."""
        from q3tui.core import importer
        from q3tui.core.project import write_json

        plan = importer.scan(path)
        report: dict = {"source": str(plan.root), "skipped": [plan.rel(f) for f in plan.skipped], "not_taken": {}, "why_not": {}, "notes": {}}
        taken: list[tuple[str, StepDef | None, ImportTake]] = []
        for kind in importer.KINDS:  # (what each step takes, before anything is copied: an import that cannot be done changes nothing)
            files = plan.files[kind] if kinds is None or kind in kinds else []
            if not files:
                continue
            try:
                step = next((s for s in self.steps if s.import_dir(self, kind) is not None), None)
                if step is None and kind == "spec":  # no step ports documents: they are the spec, as they are
                    taken.append((kind, None, ImportTake(files)))
                    continue
                take = step.take_import(self, kind, files, options or {}) if step else ImportTake([], refused=next(
                    (why for s in self.steps if (why := s.refuse_import(self, kind))), ""))
            except ValueError as exc:
                raise EngineError(str(exc)) from exc
            if not take.files:
                report["not_taken"][kind] = [plan.rel(f) for f in files]
                if take.refused:
                    report["why_not"][kind] = take.refused
                continue
            report["skipped"] += [plan.rel(f) for f in files if f not in take.files]
            taken.append((kind, step, take))
        for kind, step, take in taken:
            if step is None:
                targets = self.import_spec(take.files, importer.flat_names(take.files, plan.root))
                report["spec"] = [self.project.rel(t) for t in targets]
                self._write_import_record(kind, plan, targets)
                continue
            dest = step.import_dir(self, kind)
            old = self.import_record(kind) or {}
            targets = self._copy_import(kind, take.files, plan.root, dest, old, take.base)
            record = self._write_import_record(kind, plan, targets, take.record)
            if kind == "rtl":
                record["design"] = importer.design_facts(targets)
                write_json(self.import_record_path(kind), record)
            step.on_import(self, kind, targets)
            report[kind] = [self.project.rel(t) for t in targets]
            report["notes"][kind] = take.notes
        self.save()
        return report

    def _copy_import(self, kind: str, files: list[Path], root: Path, dest: Path, old: dict, base: Path | None = None) -> list[Path]:
        from q3tui.core import importer

        if kind in ("rtl", "spec"):  # one flat folder: module files / documents by name
            names = importer.flat_names(files, root)
            targets = [dest / names[f] for f in files]
        else:  # a folder of its own: the files' own structure below `base`, else below their common folder
            base = base or Path(os.path.commonpath([str(f.parent) for f in files]))
            targets = [dest / f.relative_to(base) for f in files]
        # the previous import of this kind that this one does not bring again goes (backed up); not files of this project's own, imported in place (`own`)
        stale = [] if old.get("own") else [self.project.root / r for r in old.get("files", {}) if (self.project.root / r) not in targets]
        self.project.backup([*stale, *targets])
        for f in stale:
            f.unlink(missing_ok=True)
        for f, t in zip(files, targets):
            if f.resolve() != t.resolve():
                t.parent.mkdir(parents=True, exist_ok=True)
                t.unlink(missing_ok=True)
                shutil.copy2(f, t)
                t.chmod(t.stat().st_mode | 0o200)  # (the steps write there, also when the files are read-only where they come from)
        return targets

    def _write_import_record(self, kind: str, plan, targets: list[Path], more: dict | None = None) -> dict:
        from q3tui.core.project import write_json

        record = {"source": self.project.ref(plan.root), "files": {self.project.rel(t): sha256_file(t) for t in targets},
                  "at": datetime.now().isoformat(timespec="seconds"), **(more or {})}
        path = self.import_record_path(kind)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json(path, record)
        return record

    # -- execution -----------------------------------------------------------------------------

    # -- the design, shared by the runs of several flows ----------------------------------------------------------------------

    def _phase(self) -> dict:
        """What this process's run says it does with the design ({phase, step}); {} outside a run."""
        lock = RUN_LOCK.get()
        try:
            info = json.loads(lock.read_text()) if lock else {}
            return {k: info[k] for k in ("phase", "step") if k in info} if int(info.get("pid", 0)) == os.getpid() else {}
        except (OSError, ValueError, TypeError):
            return {}

    def _set_phase(self, phase: str, step: str | None = None) -> None:
        lock = RUN_LOCK.get()
        try:
            info = json.loads(lock.read_text()) if lock else None
        except (OSError, ValueError):
            return
        if not info or int(info.get("pid", 0)) != os.getpid():
            return
        info["phase"] = phase
        info.pop("step", None)
        if step:
            info["step"] = step
        tmp = lock.with_name(lock.name + ".tmp")  # (not a run*.lock: the others read it whole or not at all)
        tmp.write_text(json.dumps(info))
        os.replace(tmp, lock)

    def _design_lock(self):
        """Held while a run looks at the others and says what it does with the design: the two are one step for every run."""
        import fcntl

        fh = open(self.project.state_dir / "design.lock", "a")
        fcntl.flock(fh, fcntl.LOCK_EX)
        return fh

    async def _take_design(self, step: StepDef) -> _Turn | None:
        """Runs of several flows share the design (docs/spec/pipeline.md "Runs of several flows"). A step of a design flow (spec … RTL:
        `pipeline.design_flows`) changes it: it waits until no run of another process is in a step, and those runs start no step meanwhile
        (`fix_wait`). A step of any other flow reads it: it waits while another run changes the design or waits to. A run that changed the
        design holds it until it goes on with a step that only reads it, or ends: the fix is done (format, lint … included). None: nothing
        to take (not in a run, or the step runs inside a step that holds the design already: a check within the change)."""
        lock, held = RUN_LOCK.get(), HOLD.get()
        writer = step.name in design_steps(self.project)
        if lock is None or held == "fixing" or (held == "step" and not writer):
            return None
        mine = self._phase()
        if writer and mine.get("phase") == "fixing":  # (the next step of the change its run is making)
            return _Turn({"phase": "fixing", "step": mine.get("step")}, HOLD.set("fixing"), False)
        # a change holds the design until its run reads again; a step inside another (a hand-off within a check) gives back what that one held
        restore = mine if held else ({"phase": "fixing", "step": step.name} if writer else {"phase": "running"})
        want, blockers = ("fixing", ("step", "fixing")) if writer else ("step", ("fix_wait", "fixing"))
        self._set_phase("fix_wait" if writer else "running", step.name if writer else None)
        waited = False
        try:
            while True:
                with self._design_lock():
                    busy = [r for r in self.other_runs() if r.get("phase") in blockers]
                    if not busy:
                        self._set_phase(want, step.name)
                        break
                if not waited:
                    who = ", ".join(sorted({r["flow"] + (f" ({r['step']})" if r.get("step") else "") for r in busy}))
                    self.bus.emit("log", step.name, message=f"{step.name} changes the design: waiting for the step(s) of {who} to end" if writer
                                  else f"{step.name} waits: {who} is changing the design")
                    waited = True
                await anyio.sleep(self.WAIT_S)
        except BaseException:  # (stopped while waiting: the step does not run, nor does the one around it)
            self._set_phase("running")
            raise
        return _Turn(restore, HOLD.set(want), waited)

    def _give_design(self, turn: _Turn | None) -> None:
        if turn is not None:
            HOLD.reset(turn.token)
            self._set_phase(turn.restore.get("phase") or "running", turn.restore.get("step"))

    async def run_step(self, step: StepDef, regenerate: bool = False) -> None:
        turn = await self._take_design(step)
        try:
            if turn and turn.waited:
                self.sync()  # (what the run it waited for changed)
                if not regenerate and self.evaluate(step).status in ("done", "user"):
                    self.bus.emit("log", step.name, message=f"{step.name} was brought up to date by another run meanwhile: not run again")
                    return
            await self._run_step(step, regenerate)
        finally:
            self._give_design(turn)

    async def _stop_tools(self, owner: object, emit) -> None:
        """Stop the tools a step's run still runs (eda.base.stop_tools: SIGTERM to each process group, SIGKILL after a grace period) and
        wait until they are gone — in a worker thread, shielded from the cancel that got here; a second interrupt stops them at once."""
        from q3tui.eda.base import live_tools, stop_tools

        groups = live_tools(owner)
        if not groups:
            return
        emit("log", message=f"stopping the {len(groups)} tool process(es) it started (SIGTERM, then SIGKILL)")
        left = None
        try:
            with anyio.CancelScope(shield=True):
                left = await anyio.to_thread.run_sync(lambda: stop_tools(owner))
        finally:
            if left is None:  # (interrupted again while waiting: no grace)
                left = stop_tools(owner, grace_s=0.5)
            if left:
                emit("warning", message=f"tool process group(s) {', '.join(map(str, left))} did not stop: stop them by hand (kill -9 -<group>)")
            else:
                emit("log", message="its tools were stopped")

    async def _run_step(self, step: StepDef, regenerate: bool) -> None:
        emit = self.bus.scoped(step.name)
        rec = self.state.step(step.name)
        before = self._hash_files(step.inputs(self))  # (what it starts from: an input another run changes meanwhile does not count as read)
        others = bool(self.other_runs())
        previous = rec.model_copy()  # restored if the run is cancelled
        meta = self.state.step_meta.setdefault(step.name, {})
        for d in meta.pop("deferred_decisions", []):  # the step runs anyway: fold in the defaults accepted meanwhile
            self.state.feedback.setdefault(step.name, []).append(f"{DECISION_PREFIX} {d['text']}")
            if d.get("rebase"):
                meta["rebase"] = sorted(set(meta.get("rebase", [])) | {d["origin"]})
        feedback = list(self.state.feedback.get(step.name, []))
        prev_gate = self.state.gates.get(step.name)
        decisions_only = bool(feedback) and all(f.startswith(DECISION_PREFIX) for f in feedback)
        other_inputs_same = rec.status == "done" and rec.inputs_hash == self._inputs_hash_without_feedback(step, feedback)
        self._running.add(step.name)
        rec.status, rec.error, rec.failure, rec.pid = "running", None, None, os.getpid()
        self.save()
        emit("step_started", title=step.title, feedback=feedback, regenerate=regenerate)
        fspec = self.flow.spec(step.name)
        ctx = StepContext(self, emit, feedback=feedback, regenerate=regenerate, notes=fspec.notes if fspec else "")
        checkpoints = checkpoint_dir(self.project, step.name)
        if regenerate:
            shutil.rmtree(checkpoints, ignore_errors=True)
        from q3tui.eda.base import TOOL_OWNER

        tools_of = object()  # (the tools this run of the step starts carry it: a cancel stops them, FR-08 R3)
        owner_token = TOOL_OWNER.set(tools_of)
        try:
            await step.run(ctx)
            if fspec and fspec.passes:  # the flow file's pass conditions: a step that does not meet them has failed
                from q3tui.flows import check_pass

                unmet = check_pass(fspec.passes, self.project.root)
                if unmet:
                    raise StepFailed("pass condition not met: " + "; ".join(unmet))
        except BaseException as exc:
            while isinstance(exc, BaseExceptionGroup) and all(isinstance(e, (StepFailed, BaseExceptionGroup)) for e in exc.exceptions):
                exc = exc.exceptions[0]  # (a step's own failures raised inside a task group: the failure, not the wrapper)
            # the tools it still runs (cancelled: the one it waited for; failed: those of its other tasks) are stopped before it is recorded
            # cancelled / failed: a run that ended leaves no tool behind (FR-08 R3)
            await self._stop_tools(tools_of, emit)
            self._running.discard(step.name)
            self.state.total_cost_usd += ctx.cost_usd
            if isinstance(exc, StepFailed):  # its own checks failed: replaying the same answers would fail the same way
                shutil.rmtree(checkpoints, ignore_errors=True)
            if isinstance(exc, Exception):
                rec.status, rec.error, rec.pid = "failed", describe_error(exc), None
                rec.failure = {"kind": failure_kind(exc), "flow": self.flow.name, "at": datetime.now().isoformat(timespec="milliseconds")}
                rec.cost_usd += ctx.cost_usd
                self.save()
                self.record_version(f"{self.flow.name} · {step.name}: failed", step.name)
                emit("step_finished", status="failed", error=rec.error, failure=rec.failure["kind"])
            else:  # cancelled (stop / quit): back to where it was
                self.state.steps[step.name] = previous
                self.save()
                emit("step_finished", status="cancelled")
            raise exc
        finally:
            TOOL_OWNER.reset(owner_token)
        self._running.discard(step.name)
        shutil.rmtree(checkpoints, ignore_errors=True)  # finished: nothing to resume
        if feedback:
            self.state.feedback_history.setdefault(step.name, []).extend(feedback)
            self.state.feedback[step.name] = self.state.feedback.get(step.name, [])[len(feedback):]
        rec.status, rec.origin, rec.pid = "done", "generated", None
        rec.outputs = self._hash_files(step.outputs(self))
        # inputs another run changed while this one ran (the RTL fixed during a synthesis): the result is for what it read, so it stays stale
        files = self._hash_files(step.inputs(self))
        moved = sorted(k for k in set(before) | set(files) if before.get(k) != files.get(k) and k not in rec.outputs)
        if moved and (others or self.other_runs()):
            files = {k: v for k, v in {**files, **{k: before.get(k) for k in moved}}.items() if v is not None}
            emit("warning", message=f"{', '.join(moved[:4])}{' …' if len(moved) > 4 else ''} changed in another run while {step.name} ran: it stays out of date")
        # change requests that arrived DURING the run are not in its result yet: it stays stale for them
        arrived = list(self.state.feedback.get(step.name, []))
        rec.inputs_hash = self._inputs_hash_without_feedback(step, arrived, files) if arrived else self.inputs_hash(step, files)
        self.state.step_meta.get(step.name, {}).pop(SEEN, None)  # (it read the files as they are now)
        rec.finished = datetime.now().isoformat(timespec="seconds")
        rec.cost_usd += ctx.cost_usd  # (what the step cost in all its runs since the last cost reset)
        self.state.total_cost_usd += ctx.cost_usd
        blocking = [q for q in self.questions() if q["step"] == step.name and q["status"] == "open" and q.get("blocking")]
        if step.name not in self.gate_modes():
            # no review gate: blocking questions still stop the pipeline until you answer them
            if blocking:
                self.state.gates[step.name] = GateRecord(status="open", for_questions=True)
            else:
                self.state.gates.pop(step.name, None)
        elif self.gate_required(step):
            if decisions_only and other_inputs_same and prev_gate and prev_gate.status == "approved":
                # only your own decisions changed it: the review stays approved
                self.state.gates[step.name] = prev_gate
                emit("log", message="updated with your decisions; review kept (changed sections show as not reviewed)")
            elif ctx.unchanged and prev_gate and prev_gate.status == "approved":
                self.state.gates[step.name] = prev_gate
                emit("log", message="result unchanged; your approval is kept")
            else:
                self.state.gates[step.name] = GateRecord(status="open")
        names = [s.name for s in self.steps]
        for origin in self.state.step_meta.get(step.name, {}).pop("rebase", []):
            o_rec, o_step = self.state.steps.get(origin), self.by_name.get(origin)
            if o_rec and o_step and o_rec.status == "done" and self._rebase_ok(o_step, emit):
                o_step.on_rebase(self)
                # it already contains the decision — not the change requests queued for it meanwhile (a simulation's RTL fixes): it runs for those
                o_rec.inputs_hash = self._inputs_hash_without_feedback(o_step, self.state.feedback.get(origin, []))
                # the steps between (e.g. req, between spec and arch) update for the same decision next: the origin
                # already contains it, so their update must not send it round again
                between = names[names.index(step.name) + 1: names.index(origin)] if origin in names else []
                if between:
                    self.state.step_meta.setdefault(origin, {})["rebase_after"] = between
        own = [f for f in feedback if not f.startswith(DECISION_PREFIX)]
        for origin, m in list(self.state.step_meta.items()):
            chain = m.get("rebase_after") or []
            if step.name not in chain or not isinstance(m, dict):
                continue
            chain.remove(step.name)
            o_rec, o_step = self.state.steps.get(origin), self.by_name.get(origin)
            if not own and o_rec and o_step and o_rec.status == "done" and self._rebase_ok(o_step, emit):
                # it ran for the origin's decisions only
                o_step.on_rebase(self)
                queued = self.state.feedback.get(origin, [])
                o_rec.inputs_hash = self._inputs_hash_without_feedback(o_step, queued)
                emit("log", message=f"updated for {origin}'s own decisions: {origin} already contains them"
                                    + (f"; it runs next for the {len(queued)} change request(s) queued for it" if queued else " (kept, not re-run)"))
            if not chain:
                m.pop("rebase_after", None)
        self.save()
        self.record_version(f"{self.flow.name} · {step.name}: done", step.name)
        emit("step_finished", status="done", cost_usd=ctx.cost_usd, outputs=list(rec.outputs))

    def record_version(self, title: str, step: str | None = None, passed: bool = False) -> str | None:
        """A version of the project in Q3TUI's history (core/history.py) when it changed (`passed`: always, marked passed/<flow>). Never stops
        a run: a history that cannot be written is a warning."""
        from q3tui.core import history

        body = "\n".join(f"{k}: {v}" for k, v in (("flow", self.flow.name), ("step", step), ("run", getattr(self, "_run_id", None))) if v)
        try:
            return history.record(self.project, title, body, mark=self.flow.name if passed else None, always=passed)
        except history.HistoryError as exc:
            self.bus.emit("warning", step, message=f"history: no version recorded ({exc})")
            return None

    def _record_pass(self) -> None:
        """The flow passed: every step of it is done and up to date (a run of a few steps that ended is not a pass of the flow)."""
        if all(self.evaluate(s).status in ("done", "user") for s in self.steps):
            rev = self.record_version(f"{self.flow.name} passed", passed=True)
            if rev:
                self.bus.emit("log", message=f"history: version {rev[:8]} marked passed/{self.flow.name}")

    def _rebase_ok(self, step: StepDef, emit) -> bool:
        try:
            problems = step.rebase_problems(self)
        except Exception as exc:  # noqa: BLE001 — a check that cannot run: re-run the step rather than assume
            problems = [f"its checks could not run ({exc})"]
        if problems:
            emit("warning", message=f"{step.name} is not kept as it is — against its new inputs: "
                                    + "; ".join(problems[:5]) + f". {step.name} runs again")
        return not problems

    def _record_user(self, step: StepDef) -> None:
        rec = self.state.step(step.name)
        rec.status, rec.origin = "done", "user"
        rec.outputs = self._hash_files(step.outputs(self))
        self.state.step_meta.get(step.name, {}).pop(SEEN, None)
        rec.inputs_hash = self.inputs_hash(step)
        rec.finished = datetime.now().isoformat(timespec="seconds")
        self.save()

    def _range(self, start: str | None, stop: str | None, only: str | None) -> list[str]:
        names = [s.name for s in self.steps]
        if only:
            self.step(only)
            return [only]
        lo = names.index(self.step(start).name) if start else 0
        hi = names.index(self.step(stop).name) if stop else len(names) - 1
        if lo > hi:
            raise EngineError(f"--from {start} comes after --to {stop}")
        return names[lo : hi + 1]

    async def run(
        self,
        start: str | None = None,
        stop: str | None = None,
        only: str | None = None,
        yes: bool = False,
        regenerate: set[str] | None = None,
    ) -> Outcome:
        """Run pending/stale steps in order until done, a gate, or an error."""
        if self.read_only:
            self.bus.emit("error", message="read-only: this TUI only looks (start it without --read-only to run)")
            return "blocked"
        other = self.other_run()
        if other and other.get("phase") == "cancelled":
            other = await self._wait_cancelled(other)
        if other:
            if other.get("phase") == "cancelled":
                self.bus.emit("error", message=f"a cancelled run of {self.flow.name} (pid {other['pid']}) has not ended after "
                                               f"{self.CANCEL_WAIT_S:.0f} s: its process is still there — wait for it, or stop it (kill {other['pid']})")
            else:
                self.bus.emit("error", message=f"a run of {self.flow.name} is already going on in another process (pid {other['pid']}, started "
                                               f"{other.get('started', '?').replace('T', ' ')}): watch it, or stop it first")
            return "blocked"
        self._take_lock()
        token = RUN_LOCK.set(self.lock_path) if RUN_LOCK.get() is None else None  # (a flow run inside another run: the outer one's lock)
        cancelled = False
        try:
            return await self._run_locked(start, stop, only, yes, regenerate)
        except BaseException as exc:
            cancelled = not isinstance(exc, Exception)
            raise
        finally:
            if token is not None:
                RUN_LOCK.reset(token)
            self._apply_queued_quietly()  # (what other processes queued during the last step)
            if cancelled and self.exits_on_cancel:
                self._keep_lock_cancelled()
            else:
                self._drop_lock()
                self._apply_queued_quietly()  # (one queued while the lock went: no run owns the state now, this process takes it)

    # a cancelled run of a CLI process ends with the process: its lock stays (phase `cancelled`) until then, so that a run started meanwhile
    # waits for it (FR-08 R4) — the TUI goes on after a stop and drops it at once (its tools are stopped before the step is recorded cancelled)
    exits_on_cancel = False
    CANCEL_WAIT_S = 120.0  # how long a run waits for a cancelled run's process to end

    def _keep_lock_cancelled(self) -> None:
        import atexit

        try:
            info = json.loads(self.lock_path.read_text())
            if int(info["pid"]) != os.getpid():
                return
        except (OSError, ValueError, KeyError, TypeError):
            return
        info.update(phase="cancelled", cancelled=datetime.now().isoformat(timespec="seconds"))
        info.pop("step", None)
        tmp = self.lock_path.with_name(self.lock_path.name + ".tmp")
        tmp.write_text(json.dumps(info))
        os.replace(tmp, self.lock_path)
        atexit.register(self._drop_lock)  # (after the interpreter waited for the threads: the process is really ending)

    async def _wait_cancelled(self, other: dict) -> dict | None:
        """A cancelled run's process that is still ending (stopping its tools, finishing its threads): wait for it, at most CANCEL_WAIT_S.
        Returns the run of this flow in another process after that (None: there is none)."""
        self.bus.emit("log", None, message=f"a cancelled run of {self.flow.name} (pid {other['pid']}) is still ending: waiting for it "
                                           f"(at most {self.CANCEL_WAIT_S:.0f} s)")
        end = anyio.current_time() + self.CANCEL_WAIT_S
        while other and other.get("phase") == "cancelled" and anyio.current_time() < end:
            await anyio.sleep(min(self.WAIT_S, max(0.05, end - anyio.current_time())))
            other = self.other_run()
        return other

    def _apply_queued_quietly(self) -> None:
        try:
            self.apply_queued()
        except Exception as exc:  # noqa: BLE001 - never hides how the run ended
            self.bus.emit("warning", None, message=f"the changes queued for this run could not be taken: {describe_error(exc)}")

    def auto_reviews(self) -> bool:
        """Auto approve in the wide sense (project switches `pipeline.auto_approve` / `auto_answer`, or this run's --yes):
        besides the gates, the VLSIT flow confirms its assertions and signs its ready requirements itself
        (step options `sva.auto_confirm`, `verify.auto_sign` override per step)."""
        pc = self.project.cfg.pipeline
        return bool(pc.auto_approve or pc.auto_answer or getattr(self, "_yes", False))

    def auto_confirm_reviews(self) -> bool:
        """Confirm a step's own reviewable items (SVA assertions, flagged requirements, …) without asking: the
        dedicated `pipeline.auto_confirm_reviews` switch (Settings → General), or any wider unattended mode
        (`auto_reviews()`). Narrower than `auto_reviews()`: a project may skip per-item review while still
        stopping at every gate for a human to press Approve."""
        return bool(self.project.cfg.pipeline.auto_confirm_reviews or self.auto_reviews())

    def unattended_run(self) -> bool:
        """This run goes on without you (`pipeline.auto_approve` / `auto_answer`, or --yes): a step may then have the flow that owns a fix run
        within this run (`hand_to_flow`) instead of stopping for you to run it."""
        return self.auto_reviews()

    def hand_to_flow(self, step: str, flow: str) -> None:
        """`step` handed fixes to another flow (already in that flow's change requests) and wants to look again once it has run: the fix loop of
        this run runs that flow, then this flow again (its steps that read the other flow's outputs are stale by then). Mark the step's loop too."""
        meta = self.state.step_meta.setdefault(step, {})
        meta["run_flows"] = list(dict.fromkeys([*meta.get("run_flows", []), flow]))
        meta["loop"] = True

    async def _run_flow(self, name: str, origin: str, yes: bool) -> Outcome:
        """Run the flow `name` within this run (same process, lock and event log), from the fix loop (`hand_to_flow`)."""
        from q3tui import flows

        self.save()  # (the other engine reads and writes the same pipeline.json)
        other = Engine(self.project, self.bus, flow=flows.load_flow(name, self.project.root))
        other._yes, other._run_id = self._yes, getattr(self, "_run_id", None)
        self.bus.emit("log", origin, message=f"fix loop: running the {name} flow for the fixes handed to it, then this flow again")
        try:
            outcome = await other._drive(other._range(None, None, None), yes, set())
            if outcome == "complete":
                other._record_pass()
        except StepFailed as exc:
            self.bus.emit("error", message=f"the {name} flow (run for {origin}'s fixes): {exc}")
            outcome = "failed"
        except Exception as exc:  # noqa: BLE001 - reported, the state is saved
            self.bus.emit("error", message=f"the {name} flow (run for {origin}'s fixes): {describe_error(exc)}")
            outcome = "failed"
        self.reload()
        self.bus.emit("log", origin, message=f"fix loop: the {name} flow ended '{outcome}'")
        return outcome

    async def _drive(self, selected: list[str], yes: bool, regenerate: set[str]) -> Outcome:
        """Run the selected steps, the decisions they send upstream and the fix loop, until done, a gate or an error."""
        outcome = await self._run(selected, yes, regenerate)
        for _ in range(len(self.steps)):  # a gate sent decisions to an earlier step: update it, then go on
            if outcome != "restart":
                break
            outcome = await self._run(selected, yes, set())
        if outcome == "restart":
            outcome = "complete"
        # the fix loop: a step dispatched fixes (verify) -> the owning steps update, then it looks again
        # (bounded by pipeline.max_fix_iterations; a review gate or a failure stops it); fixes handed to another flow: that flow runs first
        while outcome in ("complete", "unavailable", "blocked") and (
                looping := [n for n, m in self.state.step_meta.items() if isinstance(m, dict) and m.get("loop")]):
            other_flows: dict[str, str] = {}
            for name in looping:
                meta = self.state.step_meta[name]
                meta["loop"] = False
                for f in meta.pop("run_flows", []):
                    other_flows.setdefault(f, name)
            self.save()
            for name in looping:
                self.bus.emit("log", name.split(":")[0], message="fix loop: updating the steps that got fixes, then running again")
            for f, origin in other_flows.items():
                ended = await self._run_flow(f, origin, yes)
                if ended not in ("complete",):
                    return "failed" if ended == "failed" else ended  # (it stopped at a gate / a missing input / an error: yours to look at)
            outcome = await self._run(selected, yes, set())
            while outcome == "restart":
                outcome = await self._run(selected, yes, set())
        return outcome

    async def _run_locked(self, start, stop, only, yes, regenerate) -> Outcome:
        self._yes = bool(yes)
        regenerate = regenerate or set()
        selected = self._range(start, stop, only)
        run_dir = self.project.new_run_dir()
        self._run_id = run_dir.name
        self.bus.log_to(run_dir / "events.jsonl")
        self.bus.emit("run_started", steps=selected, run_dir=str(run_dir))
        outcome: Outcome = "complete"
        self._apply_old_deferred()
        self._apply_queued_quietly()  # (changes / answers handed to a run of this flow that ended before it took them)
        try:
            outcome = await self._drive(selected, yes, regenerate)
        except StepFailed as exc:
            self.bus.emit("error", message=str(exc))
            outcome = "failed"
        except Exception as exc:  # noqa: BLE001 - reported to the user, state already saved
            self.bus.emit("error", message=describe_error(exc))
            outcome = "failed"
        except BaseException:
            self.bus.emit("run_finished", outcome="cancelled")
            raise
        if outcome == "complete":
            self._record_pass()
        self.bus.emit("run_finished", outcome=outcome, total_cost_usd=self.state.total_cost_usd)
        return outcome

    async def _run(self, selected: list[str], yes: bool, regenerate: set[str]) -> Outcome:
        first = selected[0]
        started = False
        for step in self.steps:
            self._apply_queued_quietly()  # (a change / an answer another process queued for this run meanwhile: FR-08 R2)
            if self.other_runs():
                self.sync()  # (runs of other flows: a step they finished, a change request they queued)
            view = self.evaluate(step)
            if view.status == "running" and not self.is_running(step.name):  # another run executes it (a step two flows share): wait, then go on
                self.bus.emit("log", step.name, message=f"{step.name} is running in another run: waiting for it")
                while view.status == "running":
                    await anyio.sleep(self.WAIT_S)
                    self.sync()
                    view = self.evaluate(step)
            in_range = step.name in selected
            if step.name == first:
                started = True
            if not started:
                # Upstream of the requested range: must already be usable.
                if view.status == "user":
                    self._record_user(step)
                if view.status not in ("done", "user", "stale"):
                    self.bus.emit("error", step.name, message=f"'{step.name}' is {view.status}; run it first or drop --from")
                    return "blocked"
                if view.status == "stale":
                    self.bus.emit("warning", step.name, message=f"'{step.name}' is stale but outside the requested range")
                if not self._gate_ok(step, yes):
                    return "gate"
                continue
            if not in_range:
                return "complete"

            regen = step.name in regenerate
            if view.status == "user" and not regen:
                if self.state.steps.get(step.name) is None or self.state.steps[step.name].origin != "user":
                    self._record_user(step)
                self.bus.emit("step_skipped", step.name, reason="user-provided")
            elif view.status == "done" and not regen:
                self.bus.emit("step_skipped", step.name, reason="up to date")
            elif view.status == "unavailable":
                done = [s.name for s in self.steps[: self.steps.index(step)]]
                self.bus.emit("log", step.name, message=f"everything up to {done[-1] if done else 'here'} is done; "
                                                        f"step '{step.name}' is not built yet ({view.detail})")
                return "unavailable"
            elif view.status == "missing_input":
                self.bus.emit("error", step.name, message=view.detail)
                return "blocked"
            else:
                try:
                    await self.run_step(step, regenerate=regen)
                except StepFailed:
                    if not self._auto_answer_failure(step):
                        raise
                    return "restart"  # (the answers update the steps they belong to, then this step runs again)
            if not self._gate_ok(step, yes):
                return "gate"
            if await self._unattended(step):
                return "restart"
            earlier = [s.name for s in self.steps[: self.steps.index(step)] if s.name in selected
                       and any(f.startswith(DECISION_PREFIX) for f in self.state.feedback.get(s.name, []))]
            if earlier:
                self.bus.emit("log", step.name, message=f"decisions for {', '.join(earlier)}: updating "
                                                        f"{'it' if len(earlier) == 1 else 'them'} first, then going on")
                return "restart"
        return "complete"

    def _auto_answer_failure(self, step: StepDef) -> bool:
        """pipeline.auto_answer: a step that failed waiting for your decision (a smoke test's blocking question) gets the defaults as the
        answers and runs again — you chose to run unattended — bounded per run by pipeline.max_fix_iterations. False: the failure stands."""
        if not (self.project.cfg.pipeline.auto_answer or self.gate_mode(step.name) == "auto_answer") or getattr(step, "proposes_only", False):
            return False
        open_q = [q for q in self.questions() if q["step"] == step.name and q["status"] == "open"]
        if not any(q.get("blocking") for q in open_q):
            return False
        ids = ", ".join(q["id"] for q in open_q)
        meta = self.state.step_meta.setdefault(step.name, {})
        run = getattr(self, "_run_id", None)
        if meta.get("auto_answered_run") != run:  # (as _auto_answer_proposals: the bound is per run)
            meta["auto_answered"], meta["auto_answered_run"] = 0, run
        rounds = int(meta.get("auto_answered", 0))
        if rounds >= self.project.cfg.pipeline.max_fix_iterations:
            self.bus.emit("warning", step.name, message=f"auto-answer: {rounds} round(s) of defaults already (pipeline.max_fix_iterations); "
                                                        f"waiting for you on {ids}")
            return False
        for q in open_q:
            self.answer(q["id"], q.get("default_assumption") or "yes")
        meta = self.state.step_meta.setdefault(step.name, {})  # (answering may have synced the state: this step's meta anew)
        meta["auto_answered"] = rounds + 1
        meta["auto_answers"] = sorted(set(meta.get("auto_answers") or []) | {q["id"] for q in open_q})  # (not yours: a step's fix rounds do not start over for them)
        self.save()
        self.bus.emit("warning", step.name, message=f"auto-answer: {step.name} failed waiting for {ids}: answered with the default(s), "
                                                    "running it again")
        return True

    async def _unattended(self, step: StepDef) -> bool:
        """StepDef.unattended for a step finished under auto-answer (project-wide or its own gate mode)."""
        if not (self.project.cfg.pipeline.auto_answer or self.gate_mode(step.name) == "auto_answer"):
            return False
        if self.evaluate(step).status not in ("done", "user"):
            return False
        return bool(await step.unattended(self))

    def _gate_ok(self, step: StepDef, yes: bool) -> bool:
        view = self.evaluate(step)
        if view.gate == "none" and view.status in ("done", "user") and not getattr(step, "proposes_only", False):
            # no review: its non-blocking questions take their defaults (already in the output)
            open_q = [q for q in self.questions() if q["step"] == step.name and q["status"] == "open" and not q.get("blocking")]
            if open_q:
                self._accept_defaults(step, open_q)
                self.save()
                self.bus.emit("log", step.name, message=f"no review gate: accepted the default for {', '.join(q['id'] for q in open_q)}")
        if view.gate != "open" or view.status not in ("done", "user") or (self.state.step_meta.get(step.name) or {}).get("loop"):
            return True  # (a step whose fixes went back upstream is pending again: the fix loop updates those steps and runs it again; nothing to approve now)
        mode = self.gate_mode(step.name)  # this gate's own policy, on top of the project-wide switches
        auto_answer = self.project.cfg.pipeline.auto_answer or mode == "auto_answer"
        if auto_answer and getattr(step, "proposes_only", False):
            return self._auto_answer_proposals(step)
        if yes or auto_answer:
            blocking = [q["id"] for q in self.questions() if q["step"] == step.name and q["status"] == "open" and q.get("blocking")]
            if blocking and getattr(step, "proposes_only", False):
                # proposals change your documents: never accepted on your behalf
                self.bus.emit("warning", step.name, message=f"waiting for your decision on {', '.join(blocking)}")
                self.bus.emit("gate_opened", step.name, gate=step.name, open_questions=view.open_questions,
                              files=[self.project.rel(p) for p in step.outputs(self)])
                return False
            if blocking:
                self.bus.emit("warning", step.name, message=f"{'auto-answer' if auto_answer and not yes else '--yes'}: approving with "
                                                            f"unanswered blocking question(s) {', '.join(blocking)} (their default assumptions are used)")
            self.approve(step.name, force=True, auto=True)
            return True
        if self.project.cfg.pipeline.auto_approve or mode == "auto":
            blocking = [q["id"] for q in self.questions() if q["step"] == step.name and q["status"] == "open" and q.get("blocking")]
            if not blocking:
                msg = self.approve(step.name, auto=True)
                self.bus.emit("log", step.name, message=f"auto-approve: {msg}")
                return True
            self.bus.emit("warning", step.name, message=f"auto-approve paused: blocking question(s) {', '.join(blocking)} need your answer")
        self.bus.emit("gate_opened", step.name, gate=step.name, open_questions=view.open_questions, files=[self.project.rel(p) for p in step.outputs(self)])
        return False
