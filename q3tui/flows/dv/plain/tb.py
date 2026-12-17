"""The plain SystemVerilog testbench of the dv flow's `tb` step (the helper the step dispatches to when the testbench kind is `plain`): the test plan (step
`testplan`: schemas/test_plan.json) + spec + structured spec + final config → src/tb/ (plain SystemVerilog, no UVM) and schemas/selected_testplan.json (the
plan with the compile result). The runs are the `simulate` step's.

Independence: the testbench is written from the spec, the requirements and the configuration only — the stages never
see src/rtl or src/sva (deny_dirs); the RTL is used by code for the compile check only.

Code: the TC ↔ REQ bookkeeping, REQ coverage (an uncovered REQ is always reported — a blocking question when it cannot be
fixed), conditional test cases by parameter, the result macros / test includes / runner (`TC_RESULT <tc_id> PASS|FAIL`),
filelists, the compile check (tool role `sim`) and the test plan file. The LLM writes `tb_top.sv` and, in groups, the test case files (only its own
files); the test cases themselves are planned by the `testplan` step. Changes propagate as updates (`inputs`: what each file is built from,
recorded in the step's meta, normalised text):
- tb_top.sv is built from the DUT top, the parameters, the answers that concern it and the spec sections it is built from (`tb.top_sections`:
  ports, interfaces, clocks / resets, parameters, registers …). A spec changed elsewhere keeps it; a change of those inputs, or a change request
  for tb_top only (`[tb:top]`: a monitor the simulation triage found wrong), is a small session on tb_top.sv (`tb_top_change`) with what changed.
  It is written in full only the first time, on `--regenerate`, a change request for the whole step, a broken framework contract or a new DUT top.
- A test case is written again only when its plan entry, the text of its requirements, a parameter or an answer that concerns it changed
  (a question concerns the test cases it names — `tc_ids` of the stage that asked it — or its stage's; tb_top's tb_top; a compile question all),
  when a scoped change request `[tb:<TC-id>]` names it, when it uses a task, signal or macro of tb_top whose declaration changed or went
  (`gen.interface_changes`, after any write of tb_top), or when it fails the code checks. The log says why for each, and how many are kept.
- A testbench imported from another Q3TUI project (`q3tui import … --kind tb`, `imported.py`) is adopted: an imported file with no record yet was built from what
  its own project built it from; when that is what it would be built from here and the file passes the code checks, it is kept and recorded, without the LLM.

In the step's meta, besides what each file was built from (`top_inputs`, `tc_inputs`, `configs`: the configurations those name by their hash), by file name:
- `writing`: the files a session is at work on. One that does not end may leave them half written: they are looked at again;
- `touched`: the test case files that use a declaration of tb_top.sv that changed since they were written, and why;
- `top_iface`: the declarations tb_top.sv had before the session that is at work on it;
- `adopted`, `origins`: the files taken from an import, as they were then; where a file of this project's own came from, when they were taken in place;
- `files`: the hashes of the files as the step left them (each as its session ended).
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from q3tui.llm.runtime import Stage
from q3tui.pipeline.base import ImportTake, StepContext, StepFailed
from q3tui.core.project import read_json, sha256_file, write_json
from q3tui.steps.common import (Question, assign_question_ids, drop_settled, load_answers, render_questions, settled_block, split_feedback,
                                used_question_ids)
from q3tui.flows.spec.lib import artifacts
from q3tui.flows.dv.plain import gen as tb_gen
from q3tui.flows.dv.plain import imported as tb_imp
from q3tui.flows.dv.plain import inputs as tb_in
from q3tui.flows.dv.plain import plan as tb_plan
from q3tui.flows.dv.plain import task as tb_prompts
from q3tui.flows.spec.lib.base import VlsitStep
from q3tui.flows.dv.plain.plan import TbUnitResult


@dataclass
class _Run:
    ctx: StepContext
    lay: object
    tools: object
    spec: dict
    params: dict[str, str]
    reqs: dict[str, str]
    spec_files: list[str]
    top: str | None
    answers: dict[str, str]
    settled: str
    general: list[str]
    by_unit: dict[str, list[str]]
    meta: dict
    asked: dict[str, list[Question]] = field(default_factory=dict)  # unit -> questions its stage raised this run
    asked_tcs: dict[str, list[str]] = field(default_factory=dict)  # unit (a test case group) -> the test cases it was given
    cases: list[dict] = field(default_factory=list)  # the test plan's test cases, also those that do not apply to this configuration
    known: set[str] = field(default_factory=set)  # their ids
    scopes: dict[str, list[str]] = field(default_factory=dict)  # question id -> what an answer to it concerns (inputs.concerns)
    answer_sets: list[dict[str, str]] = field(default_factory=list)  # the answers as they were at each earlier time (inputs.answer_history)
    wrote: set[str] = field(default_factory=set)
    defines: dict[str, str] = field(default_factory=dict)  # the compile's defines (the option `defines`)
    by_define: dict[str, list[str]] = field(default_factory=dict)  # the parameters one of them brings, each with its macros
    imported: dict = field(default_factory=dict)  # the import record of the testbench ({}: it was not imported)
    view: tb_imp.View | None = None  # the test plan imported with it, in this project's REQ ids
    taken: dict[str, str] = field(default_factory=dict)  # (requirements not compared by their text: the hash of it when `testplan` took the plan)
    adopted: list[str] = field(default_factory=list)  # the imported files this run took as they are ("top", TC ids)
    reasons: dict[str, str] = field(default_factory=dict)  # test cases whose file is there to go on from (imported, or left by a stopped session): why they are written
    llm_calls: int = 0

    def tb_path(self, name: str) -> Path:
        return self.lay.tb / name

    def tc_path(self, c: dict) -> Path:
        return self.lay.tb / "tests" / tb_plan.file_name(c)


class PlainTb(VlsitStep):
    name = "tb"
    title = "Testbench (plain SystemVerilog)"
    deps = ("config",)
    artifact = "selected_testplan.json"
    gate_fields = {"gate_4_approved": True, "gate_4_at": ""}
    tool_roles = ("sim",)
    checks_version = 3  # 2: the filelist lists tb_top only (test cases are included, not sources); 3: `TC_SUMMARY ends with ;

    # -- files -------------------------------------------------------------------------------------

    def inputs(self, engine) -> list[Path]:
        p = engine.project
        lay = self.lay(engine)
        # the RTL too: the testbench is compiled with it (a changed RTL is compiled again; the writers never see it — `_deny` — and skip their LLM
        # stages by their own hashes, which leave the RTL out), else simulate runs a simv older than the RTL
        rtl = [*tb_gen.rtl_files(p.root, lay.rtl), lay.rtl / "filelist.f"]
        return [*p.spec_documents(), artifacts.path(p, "structured_spec.json"), artifacts.path(p, "final_config.json"), artifacts.path(p, "test_plan.json"),
                self._q_paths(engine)[1], *rtl]

    def outputs(self, engine) -> list[Path]:
        lay = self.lay(engine)
        files: list[Path] = []
        if lay.tb.is_dir():
            files += sorted(lay.tb.glob("*.sv")) + sorted(lay.tb.glob("*.svh")) + sorted((lay.tb / "tests").glob("*.sv"))
            files += [f for f in (lay.tb / "filelist.f", lay.tb / "run.sh") if f.is_file()]
        files += [f for f in (lay.artifact("selected_testplan.json"), self._q_paths(engine)[2]) if f.is_file()]
        return files

    def reset_files(self, engine) -> list[Path]:
        return [*self.outputs(engine), *super().reset_files(engine)]

    def extra_hash(self, engine) -> dict | None:
        """A file that a stopped session may have left half written is something to run for, also when the run was cancelled (the step is back to where it was)
        and no input changed."""
        writing = (engine.state.step_meta.get(self.name) or {}).get("writing")
        return {"stopped": writing} if writing else None

    # -- imports: a testbench made in another project is the starting point (flows/dv/plain/imported.py) ---------------

    def import_dir(self, engine, kind: str) -> Path | None:
        return self.lay(engine).tb if kind == "tb" else None

    def take_import(self, engine, kind: str, files: list[Path], options: dict) -> ImportTake:
        root, why = tb_imp.testbench_root(files)
        if root is None:
            return ImportTake([], refused=why)
        tb, p = self.lay(engine).tb, engine.project
        record, notes = tb_imp.bring(p, tb, root, options, p.cfg.tb.top_sections or tb_in.TOP_SECTIONS)
        planned = {tb_plan.file_name(c) for c in (record["plan"] or {}).get("test_cases") or []}  # (a test case file its plan does not name is none of it)
        mine = [f for f in files if f.is_relative_to(root) and not (planned and f.parent == root / "tests" and tb_imp.is_case(f.name) and f.name not in planned)]
        tb_imp.check_text(mine)
        top, new = tb / "tb_top.sv", root / "tb_top.sv"  # (the one that is replaced, and the one that comes)
        same = record["own"] or not top.is_file() or top.read_bytes() == new.read_bytes()
        changed = set() if same else tb_gen.interface_changes(top.read_text(errors="replace"), new.read_text())
        record.update(answers=self._answered(engine, {f.name for f in mine}, record["own"]), macros=sorted(tb_gen.used_macros(root)),
                      declarations=None if changed is None else sorted(changed))
        before = engine.import_record(kind) or {}
        if record["own"] and before.get("own") and before["files"] == {p.rel(f): sha256_file(f) for f in mine} and tb_imp.same_entries(
                *((r["plan"] or {}).get("test_cases") or [] for r in (before, record))):
            record = {k: before[k] for k in record}  # (nothing of it changed since it was taken in place: what came since, a requirement or an answer, still waits)
        return ImportTake(mine, root, record, notes)

    def _answered(self, engine, brought: set[str], own: bool) -> dict:
        """The answers there are when files are imported. They were given about the testbench there was: an imported file is not written again for one (`all`),
        unless it replaces a file of its name, the same test case or tb_top.sv (`again`): then it needs the ones that concern it, but for those about a compile
        (`compile`: of files that are gone now)."""
        q_json, answers_path, _ = self._q_paths(engine)
        answers, tb = load_answers(answers_path), self.lay(engine).tb
        plan = (artifacts.read(engine.project, "test_plan.json") or {}).get("test_cases") or []
        here = {f.name for f in (tb / "tests").glob("*.sv")} | {tb_plan.file_name(c) for c in plan}
        again = [] if own else [f"TC-{n.split('_')[1]}" for n in sorted(brought & here) if tb_imp.is_case(n)]
        if not own and (tb / "tb_top.sv").is_file():
            again.append(tb_in.TOP)
        code = {q["id"] for q in read_json(q_json, default=[]) or [] if q.get("code")}
        return {"all": answers, "again": again, "compile": {q: a for q, a in answers.items() if q in code}}

    def on_import(self, engine, kind: str, files: list[Path]) -> None:
        """The step runs again (the test plan too: the import record is an input of `testplan`), with the records that are about the files there are now:
        - the files of another project replace the ones there were: what those were built from is no record of theirs. The test cases made here that the import did
          not bring keep theirs; one that uses a declaration that is another one in the new tb_top.sv is written again;
        - this project's own files, imported in place: a record holds for a file that is as this step left it, and says what still waits for it. One that another
          checkout brought up to date since (a pull) is taken as it is: the file is another one, or the testbench was built for the plan entry there is now and
          the record is for another."""
        record, meta = engine.import_record(kind) or {}, engine.state.step_meta.setdefault(self.name, {})
        tb, rel, own, done = self.lay(engine).tb, engine.project.rel, record.get("own"), engine.state.steps.pop(self.name, None)
        left = meta.get("files") or (done.outputs if done else {})
        brought = {f.name for f in files}
        plan = {c["tc_id"]: c for c in (artifacts.read(engine.project, "test_plan.json") or {}).get("test_cases") or []}

        def about(f: Path) -> bool:
            return f.is_file() and (left.get(rel(f)) == sha256_file(f) if own else f.name not in brought)

        records = {}
        for tc, rec in (meta.get("tc_inputs") or {}).items():
            name = rec.get("file") or (tb_plan.file_name(plan[tc]) if tc in plan else None)
            older = own and tc in plan and rec["plan"] != tb_in.entry_hash(plan[tc]) and tb_imp.built_for(engine.project.schemas_dir, plan[tc])
            if name and about(tb / "tests" / name) and not older:
                records[tc] = {**rec, "file": name}
        meta["tc_inputs"] = records
        if not about(tb / "tb_top.sv"):
            meta.pop("top_inputs", None)
            meta.pop("top_hash", None)
        if own:  # (where each came from: what the last run said of it)
            last = (artifacts.read(engine.project, "selected_testplan.json") or {}).get("test_cases") or []
            meta["origins"] = {c["tc_id"]: [c.get("origin"), sha256_file(f)] for c in last if (f := tb / "tests" / tb_plan.file_name(c)).is_file()}
            return
        meta["origins"] = {tc: was for tc, was in (meta.get("origins") or {}).items() if tc in records}
        changed = record.get("declarations")
        meta["writing"] = [n for n in meta.get("writing") or [] if n not in brought]
        meta["touched"] = {n: why for n in (rec["file"] for rec in records.values()) if (why := (meta.get("touched") or {}).get(n) or tb_gen.touched(
            None if changed is None else set(changed), tb / "tests" / n))}
        for k in ("adopted", "tcs", "top_iface"):
            meta.pop(k, None)

    def missing_input(self, engine) -> str | None:
        p = engine.project
        if not artifacts.path(p, "structured_spec.json").is_file():
            return "the parsed spec is needed first (step parse: schemas/structured_spec.json)"
        if not artifacts.path(p, "final_config.json").is_file():
            return "the configuration is needed first (step config: schemas/final_config.json)"
        if not artifacts.path(p, "test_plan.json").is_file():
            return "the test plan is needed first (step testplan: schemas/test_plan.json)"
        imp = tb_imp.plan_of(engine.import_record("tb"))
        if imp and ((artifacts.read(p, "test_plan.json") or {}).get("import") or {}).get("id") != imp["id"]:
            return "the test plan imported with the testbench is not taken yet (step testplan)"
        from q3tui.eda.base import ToolUnavailable
        from q3tui.eda.tools import available, binary_of, load_tools

        try:
            tools = load_tools(p.cfg, p.root)
        except ToolUnavailable as exc:
            return str(exc)
        if "sim" not in tools.roles:
            return "no tool for role 'sim': add roles.sim (compile command, e.g. vcs …) to config/tools.json or tools.roles — `q3tui tools init` writes one to start from"
        if not available(tools, "sim"):
            return f"the simulator '{binary_of(tools.roles['sim'])}' (role 'sim') was not found (check config/tools.json, modules / setup_script)"
        return None

    # -- stages --------------------------------------------------------------------------------------

    def _deny(self, run: _Run) -> list[Path]:
        p = run.ctx.project
        # independence: spec + requirements only. Not the testbench folder (project.tb_dir): the stages write their files there and must read them to edit them
        # (it once held an older testbench that was kept away from the stages; denying it now blocks every write: "not accessible to this stage")
        return [run.lay.rtl, run.lay.sva, p.model_dir, p.arch_dir, p.rtl_dir]

    def _write_stage(self, run: _Run, name: str, prompt: str, files: list[Path]) -> Stage:
        ctx = run.ctx
        return Stage(name=name, system_prompt=tb_prompts.WRITE_SYSTEM, prompt=prompt, cwd=ctx.project.root,
                     builtin_tools=["Read", "Grep", "Glob", "Write", "Edit"], output_model=TbUnitResult, deny_dirs=self._deny(run),
                     write_dirs=[run.lay.tb], write_files=files, max_turns=ctx.cfg.tb.max_turns)

    # -- run -------------------------------------------------------------------------------------------

    async def run(self, ctx: StepContext) -> None:
        import anyio

        from q3tui.eda.base import ToolUnavailable
        from q3tui.eda.tools import load_tools

        engine, project = ctx.engine, ctx.project
        lay = self.lay(engine)
        spec = artifacts.read(project, "structured_spec.json")
        config = artifacts.read(project, "final_config.json")
        if not spec or not config:
            raise StepFailed("schemas/structured_spec.json and schemas/final_config.json are needed (steps parse and config)")
        try:
            tools = load_tools(ctx.cfg, project.root)
        except ToolUnavailable as exc:
            raise StepFailed(str(exc)) from exc
        params = {k: str((v or {}).get("value")) for k, v in (config.get("parameters") or {}).items()}
        try:
            defines = tb_gen.compile_defines(self.options.get("defines"), params)
        except ValueError as exc:
            raise StepFailed(str(exc)) from exc
        reqs = {r["req_id"]: r.get("text", "") for r in spec.get("requirements", []) if r.get("req_id")}
        meta = engine.state.step_meta.setdefault(self.name, {})
        q_json, answers_path, q_md = self._q_paths(engine)
        by_unit, general = split_feedback(ctx.feedback, self.name)
        run = _Run(ctx, lay, tools, spec, params, reqs, [project.rel(p) for p in project.spec_documents()],
                   (spec.get("metadata") or {}).get("top_module"), load_answers(answers_path), settled_block(engine.settled_questions(self.name)),
                   general, by_unit, meta, defines=defines)
        run.imported = engine.import_record("tb") or {}
        if (imp := tb_imp.plan_of(run.imported)) is not None:
            run.view = tb_imp.view(imp, reqs)
        meta.setdefault("files", dict(engine.state.step(self.name).outputs))  # (an earlier Q3TUI: the files of its last run)
        run.by_define = tb_gen.defined_params(self.options.get("defines"))
        configs = meta.setdefault("configs", {})
        if before := (meta.get("top_inputs") or {}).get("params"):  # (records of a Q3TUI that did not keep them)
            configs.setdefault(tb_in.short(before), before)
        configs[tb_in.short(params)] = params
        lay.tb.mkdir(parents=True, exist_ok=True)
        (lay.tb / "tests").mkdir(parents=True, exist_ok=True)
        if not run.top:
            from q3tui.flows.rtl.rtl.plan import plan_from_spec

            pl = plan_from_spec(spec)
            run.top = pl.top if pl else None

        # 1. the plan (step testplan: schemas/test_plan.json) ----------------------------------------
        plan_file = artifacts.read(project, "test_plan.json")
        if not plan_file:
            raise StepFailed("schemas/test_plan.json is needed (step testplan)")
        cases: list[dict] = list(plan_file.get("test_cases") or [])
        selected = [c for c in cases if tb_plan.applies(c, params)]
        run.taken = (plan_file.get("import") or {}).get("reqs") or {}
        run.cases, run.known = cases, {c["tc_id"] for c in cases}
        run.scopes = self._scopes(run, q_json, cases)
        closed = engine.state.closed_questions.get(self.name, {})
        run.answer_sets = tb_in.answer_history(run.answers, {q: (closed.get(q) or {}).get("at") or "" for q in run.answers})
        for c in cases:
            if c not in selected:
                ctx.emit("log", message=f"{c['tc_id']} {c['name']}: left out — {c['conditional_param']} is {params.get(c['conditional_param'])}")
        cov = tb_plan.coverage(selected, spec, {e["req_id"] for e in plan_file.get("excluded") or []})
        if cov["uncovered_req_ids"]:
            ctx.emit("warning", message=f"requirements with no test case: {', '.join(cov['uncovered_req_ids'])} (the test plan step asked about them)")

        # 2. generated framework, tb_top, test case files ---------------------------------------------
        tb_gen.write_framework(lay.tb, selected)
        await self._write_top(run, selected)
        await self._write_cases(run, selected)
        wanted = {tb_plan.file_name(c) for c in cases}  # (one that does not apply to this configuration keeps its file: it may to the next)
        for f in sorted((lay.tb / "tests").glob("*.sv")):  # test cases no longer in the plan
            if f.name not in wanted:
                project.backup([f])
                f.unlink()
                ctx.emit("log", message=f"{f.name}: no longer in the test plan — removed (backed up)")
        # a test case file missing after all this = a stage that did not write it
        missing = [tb_plan.file_name(c) for c in selected if not run.tc_path(c).is_file()]
        if missing:
            raise StepFailed("test case file(s) not written: " + ", ".join(missing))

        # 3. filelist + compile check (+ fixes) -----------------------------------------------------------
        compile_info = await self._compile_loop(run, selected)

        meta["files"] = {project.rel(f): sha256_file(f) for f in (run.tb_path("tb_top.sv"), *sorted((lay.tb / "tests").glob("*.sv"))) if f.is_file()}

        # 4. test plan file, questions -------------------------------------------------------------------
        self._write_plan_file(run, cases, selected, cov, compile_info, params)
        code_questions = self._code_questions(run, cov, compile_info)
        self._write_questions(run, q_json, answers_path, q_md, code_questions)
        ctx.unchanged = not run.wrote and not run.adopted and compile_info["status"] in ("pass", "skipped")
        ctx.emit("log", message=f"testbench: {len(selected)}/{len(cases)} test case(s), REQ coverage {cov['coverage_pct']}%"
                                f" ({len(cov['covered_req_ids'])}/{cov['total_req_ids']}), compile {compile_info['status']}")

    # -- an imported testbench: its files are adopted (imported.py) ------------------------------------------------------

    def _unseen_import(self, run: _Run, path: Path, recorded: bool) -> bool:
        """An imported file as the import brought it that this step has neither adopted nor written yet."""
        sha = (run.imported.get("files") or {}).get(run.ctx.project.rel(path))
        return not recorded and sha is not None and path.is_file() and sha256_file(path) == sha

    def _adopt(self, run: _Run, unit: str, path: Path) -> None:
        run.adopted.append(unit)
        sha = run.meta["files"][run.ctx.project.rel(path)] = sha256_file(path)
        run.meta.setdefault("adopted", {})[unit] = sha  # (the file as it was taken: what is written later is not the imported one)

    def _origin(self, run: _Run, c: dict) -> dict:
        """Where the file of a test case comes from, in a project with an imported testbench: `origin` imported-kept | written (it came with the import
        and was written or changed here) | new."""
        if not run.imported:
            return {}
        p = run.tc_path(c)
        was, sha = (run.meta.get("origins") or {}).get(c["tc_id"]), sha256_file(p) if p.is_file() else ""
        if was and was[1] == sha:
            return {"origin": was[0]} if was[0] else {}
        return {"origin": "imported-kept" if self._as_brought(run, c) else "written" if run.ctx.project.rel(p) in run.imported["files"] else "new"}

    @staticmethod
    def _as_brought(run: _Run, c: dict) -> bool:
        """The test case's file is the one the import brought."""
        p = run.tc_path(c)
        return p.is_file() and (run.meta.get("adopted") or {}).get(c["tc_id"]) == sha256_file(p)

    # -- tb_top --------------------------------------------------------------------------------------------

    def _top_now(self, run: _Run) -> dict:
        p = run.ctx.project
        secs = tb_in.top_sections(tb_imp.documents(p.spec_documents(), p.rel), run.ctx.cfg.tb.top_sections or tb_in.TOP_SECTIONS)
        return tb_in.top_inputs(run.top, run.params, run.answers, run.scopes, secs)

    def _top_built(self, run: _Run, now: dict, before: str) -> dict | None:
        """What tb_top.sv was built from: the record, or the hash an older Q3TUI recorded when it still matches (with the answers of that time)."""
        rec = run.meta.get("top_inputs")
        if rec is not None:
            return rec
        old = run.meta.get("top_hash")
        if not old or not before:
            return None
        spec = [p.read_text() if p.suffix in (".md", ".txt") else p.name for p in run.ctx.project.spec_documents()]
        for answers in run.answer_sets:
            if tb_in.legacy_top_hash(run.top, run.params, answers, spec) == old:
                return {**now, "answers": tb_in.scoped_answers(answers, run.scopes, tb_in.TOP)}
        return None

    def _applied(self, run: _Run, unit: str) -> dict[str, str]:
        """The answers given here that an imported file needs no change for (`_answered`), as the records have them."""
        there = run.imported.get("answers") or {}
        return tb_in.scoped_answers(there.get("compile" if unit in (there.get("again") or []) else "all") or {}, run.scopes, unit)

    @contextmanager
    def _writing(self, run: _Run, files: list[Path]):
        """On record while a session writes these files: one that does not end (an error, Ctrl-C, a kill) may leave them half written."""
        names = [f.name for f in files]
        run.meta["writing"] = sorted({*(run.meta.get("writing") or []), *names})
        run.ctx.engine.save()
        yield
        run.meta["writing"] = [n for n in run.meta["writing"] if n not in names]
        run.meta["files"].update({run.ctx.project.rel(f): sha256_file(f) for f in files if f.is_file()})

    def _taken_here(self, run: _Run) -> set[str]:
        """The parameters tb_top.sv takes by a compile define as it is now: no change of it, it is compiled again."""
        return tb_gen.taken_params(self.options.get("defines"), tb_gen.used_macros(run.lay.tb)) if run.by_define else set()

    async def _write_top(self, run: _Run, selected: list[dict]) -> None:
        ctx, project = run.ctx, run.ctx.project
        path = run.tb_path("tb_top.sv")
        now = self._top_now(run)
        before = path.read_text() if path.is_file() else ""
        built = self._top_built(run, now, before)
        imported = self._unseen_import(run, path, built is not None) or bool((built or {}).get("imported"))  # (the mark: a session on it was stopped)
        if imported and built is None:
            built = tb_imp.made_from(tb_imp.plan_of(run.imported) or {}, {**now, "answers": self._applied(run, tb_in.TOP)})
        if built is not None:
            built = {**built, "params": tb_in.with_taken(built.get("params") or {}, run.params, self._taken_here(run))}
        changes = tb_in.top_changes(built, now) if built is not None else []
        if stopped := path.name in (run.meta.get("writing") or []):
            changes.append("the session on this file before this one was stopped: look for what it left half done")
        requests = run.by_unit.get("top", [])
        problems = "\n".join(f"- {p}" for p in tb_gen.top_problems(before)) if before else ""
        # written in full only when nothing smaller fits; else a small session on tb_top.sv with what changed and its change requests (a monitor
        # the simulation triage found wrong): the test cases stay unless they use a task / signal / macro whose declaration changed
        full = ("regenerate" if ctx.regenerate else "a change request for the whole step" if run.general else "no tb_top.sv yet" if not before
                else f"imported, does not pass the checks: {'; '.join(tb_gen.top_problems(before))}" if problems and imported
                else "it does not meet the framework contract" if problems else "what it was built from is not on record" if built is None
                else "the DUT top module changed" if built.get("top") != now["top"] and not imported else "")
        if not full and not changes and not requests:
            run.meta["top_inputs"] = now
            run.meta.pop("top_hash", None)
            if imported := imported and self._unseen_import(run, path, False):  # (as it was brought: no stopped session wrote into it)
                self._adopt(run, "top", path)
            ctx.emit("log", message="tb_top.sv: imported — checked and kept" if imported else
                     "tb_top.sv kept: the spec sections, parameters and answers it is built from did not change")
            return
        if imported:  # (what it was built from is on record before its session: one that is stopped goes on as one, not as a full write)
            run.meta["top_inputs"] = {**built, "imported": True}
        if before:
            run.meta.setdefault("top_iface", tb_gen.top_interface(before))
        with self._writing(run, [path]):
            if full:
                ctx.emit("log", message=f"writing tb_top.sv ({full}) …")
                res = await ctx.llm(self._write_stage(run, "tb_top", tb_prompts.top_prompt(
                    path=project.rel(path), top=run.top, params=run.params, spec_files=run.spec_files, answers=run.answers, settled=run.settled,
                    feedback=[*run.general, *requests], problems=problems, existing=bool(before), cases=selected, defines=run.by_define), [path]))
            else:
                ctx.emit("log", message="updating tb_top.sv: " + "; ".join([*(["imported"] if imported else []), *changes, *(f"change request: {r}" for r in requests)]))
                res = await ctx.llm(self._write_stage(run, "tb_top_change", tb_prompts.top_change_prompt(
                    path=project.rel(path), requests=requests, changes=changes, spec_files=run.spec_files, params=run.params, defines=run.by_define,
                    answers={q: run.answers[q] for q in run.answers if tb_in.concerned(run.scopes.get(q), tb_in.TOP)}, text=before), [path]))
            run.llm_calls += 1
            run.asked["top"] = res.output.questions if res.output else []
            for attempt in range(ctx.cfg.tb.max_fix_attempts):
                probs = tb_gen.top_problems(path.read_text()) if path.is_file() else [f"{path.name} was not written"]
                if not probs:
                    break
                ctx.emit("warning", message=f"tb_top: {len(probs)} problem(s); fixing …")
                await ctx.llm(self._write_stage(run, "tb_top_fix", tb_prompts.fix_prompt(
                    label="tb_top", problems="\n".join(f"- {p}" for p in probs),
                    files={project.rel(path): path.read_text() if path.is_file() else ""}), [path]))
                run.llm_calls += 1
            if not path.is_file() or tb_gen.top_problems(path.read_text()):
                raise StepFailed("tb_top.sv does not meet the framework contract: " + "; ".join(tb_gen.top_problems(path.read_text() if path.is_file() else "")))
        run.meta["top_inputs"] = now
        run.meta.pop("top_hash", None)
        after, was = path.read_text(), run.meta.pop("top_iface", None)
        changed = tb_gen.interface_changes(was, after) if was is not None else None  # (also what a session that was stopped changed)
        if after == before and not stopped:
            ctx.emit("log", message="tb_top.sv: nothing in it depends on what changed: unchanged, the test cases stay")
            return
        run.wrote.add("top")
        touched = run.meta.setdefault("touched", {})  # (on record: a run that is stopped before it gets to a test case does not forget it)
        touched.update({p.name: why for p in map(run.tc_path, run.cases) if p.is_file() and (why := tb_gen.touched(changed, p))})
        ctx.engine.save()
        if before:
            ctx.emit("log", message="tb_top.sv changed: " + ("its interface could not be compared: every test case is checked against it" if changed is None else
                                                             f"{', '.join(sorted(changed))} changed, the test cases using them are rewritten"
                                                             if changed else "no task, signal or macro the test cases use changed: they stay"))

    # -- test case files --------------------------------------------------------------------------------------

    def _tc_now(self, run: _Run, c: dict) -> dict:
        """What the test case would be built from now, its file, and the parameters its writer is told to take from a compile define."""
        return {**tb_in.tc_inputs(c, run.reqs, run.params, run.answers, run.scopes), "file": tb_plan.file_name(c), "taken": sorted(run.by_define)}

    def _tc_built(self, run: _Run, c: dict, now: dict) -> dict | None:
        """What the test case was built from: the record, or the hash an older Q3TUI recorded when it still matches (with the answers of that time)."""
        rec = self._tc_record(run, c)
        if rec is not None:
            return {**rec, "params": now["params"]} if rec["params"] != now["params"] and self._same_config(run, c, rec) else rec
        old = (run.meta.get("tcs") or {}).get(c["tc_id"])
        for answers in run.answer_sets if old else []:
            if tb_in.legacy_tc_hash(c, run.reqs, run.params, answers) == old:
                return {**now, "answers": tb_in.scoped_answers(answers, run.scopes, c["tc_id"])}
        if not self._unseen_import(run, run.tc_path(c), bool(old)):
            return None
        now = {**now, "answers": self._applied(run, c["tc_id"])}
        return tb_imp.case_made_from(tb_imp.plan_of(run.imported), run.view, c, now, run.taken) if run.view else now

    def _same_config(self, run: _Run, c: dict, rec: dict) -> bool:
        """Only parameters that the test case takes by a compile define have another value than it was built for: tb_top.sv uses the macro, and whoever wrote the
        test case knew: its writer was told (`taken`), or it is an imported one, as it came with a testbench that uses it."""
        was = (run.meta.get("configs") or {}).get(rec["params"])
        if was is None:
            return False
        knew = set(rec.get("taken") or [])
        if self._as_brought(run, c):
            knew |= tb_gen.taken_params(self.options.get("defines"), run.imported.get("macros") or [])
        return tb_in.with_taken(was, run.params, knew & self._taken_here(run)) == run.params

    @staticmethod
    def _tc_record(run: _Run, c: dict) -> dict | None:
        """The record of a test case's file. In a project with an imported testbench the same id may have been another file's before."""
        rec = (run.meta.get("tc_inputs") or {}).get(c["tc_id"])
        return None if rec is not None and run.imported and rec.get("file") not in (None, tb_plan.file_name(c)) else rec

    def _first_line_problems(self, run: _Run, c: dict) -> list[str]:
        """An imported test case names the requirements of its plan entry in its first line: the entry of the project it was made in, with that project's ids."""
        have = tb_imp.first_line_ids(run.tc_path(c).read_text())
        want = (run.view.first.get(c["tc_id"]) if run.view else None) or c["req_ids"]
        return [] if have is not None and set(have) == set(want) else [
            f"its first line names {', '.join(have or []) or 'no requirement'}, its test plan entry {', '.join(want) or 'none'}"]

    def _tc_reasons(self, run: _Run, c: dict, now: dict, built: dict | None) -> list[str]:
        """Why this test case is written in this run ([]: it is kept). `built`: what it was built from (`_tc_built`)."""
        why = []
        if run.ctx.regenerate:
            why.append("regenerate")
        if run.general:
            why.append("a change request for the whole step")
        if c["tc_id"] in run.by_unit or tb_plan.file_name(c) in run.by_unit:
            why.append("its change request")
        if not run.tc_path(c).is_file():
            why.append("new" if built is None else "its file is missing")
        elif built is None:
            why.append("changed since an older Q3TUI wrote it (its record does not say what)" if (run.meta.get("tcs") or {}).get(c["tc_id"])
                       else "no record of what it was built from")
        else:
            why += tb_in.tc_changes(built, now)
        if tb_plan.file_name(c) in (run.meta.get("writing") or []):
            why.append("the session that wrote it was stopped")
        touched = (run.meta.get("touched") or {}).get(tb_plan.file_name(c))
        return [*why, touched] if touched else why

    def _tc_problems(self, run: _Run, c: dict) -> list[str]:
        p = run.tc_path(c)
        if not p.is_file() or not p.read_text().strip():
            return [f"{p.name} was not written"]
        text = p.read_text()
        out = []
        if f"task automatic {tb_plan.task_name(c)}" not in text:
            out.append(f"{p.name} must define `task automatic {tb_plan.task_name(c)}();` (no arguments)")
        if "`TC_CHECK" not in text:
            out.append(f"{p.name}: no `TC_CHECK in the test case (every test case must check something)")
        if c["tc_id"] not in text.splitlines()[0]:
            out.append(f"{p.name}: the first line must be `// {c['tc_id']} | {', '.join(c['req_ids'])}`")
        return out

    def _adopt_cases(self, run: _Run, cases: list[dict]) -> None:
        """Take imported test cases as they are: the first line gets this project's REQ ids (by code; the rest of the file stays as it is)."""
        ctx, files = run.ctx, {}
        for c in cases:
            text = run.tc_path(c).read_text()
            if run.view and set(tb_imp.first_line_ids(text) or []) != set(c["req_ids"]):
                files[run.tc_path(c)] = tb_imp.with_first_line(text, run.view.ids)
        ctx.project.backup(list(files))
        for p, text in files.items():
            p.write_text(text)
        for c in cases:
            self._adopt(run, c["tc_id"], run.tc_path(c))
        ids = [c["tc_id"] for c in cases]
        ctx.emit("log", message=f"{tb_imp.ranges(ids)}: imported — checked and kept" + (f" ({len(ids)})" if len(ids) > 2 else ""))
        if files:
            moved = [f"{r} → {o or 'dropped'}" for r, o in run.view.ids.items() if o != r]
            ctx.emit("log", message=f"the first line of {len(files)} of them names this project's requirement ids now ({tb_imp.few(moved)}); ids in their "
                                    "comments and messages stay as they were")
        there = tb_in.with_taken((tb_imp.plan_of(run.imported) or {}).get("params") or run.params, run.params, self._taken_here(run))
        other = [f"{k} = {run.params.get(k)} (was {there.get(k)})" for k in sorted(set(there) | set(run.params)) if there.get(k) != run.params.get(k)]
        if other:
            ctx.emit("warning", message=f"another configuration than the imported testbench was made for: {tb_imp.few(other)} — its test cases are kept: they must "
                                        "follow the configuration through tb_top.sv, or ask for the change ([tb:TC-…] …)")

    async def _write_cases(self, run: _Run, selected: list[dict]) -> None:
        import anyio

        ctx, project = run.ctx, run.ctx.project
        records = run.meta.setdefault("tc_inputs", {})
        legacy = run.meta.get("tcs") or {}  # (an older Q3TUI's hashes: taken over as each test case gets its record)
        todo: list[tuple[dict, dict]] = []
        adopt: list[dict] = []  # the imported test cases taken as they are
        follow: dict[str, list[str]] = {}  # another value of a parameter → the test cases that stay, since it comes by a compile define
        seen = False
        for c in selected:
            now = self._tc_now(run, c)
            imported = self._unseen_import(run, run.tc_path(c), self._tc_record(run, c) is not None or c["tc_id"] in legacy)
            built = self._tc_built(run, c, now)
            why = self._tc_reasons(run, c, now, built)
            if imported:
                seen = True
                bad = self._tc_problems(run, c) or self._first_line_problems(run, c)
                if not bad:  # (its own project's record is this project's from now on: a run that is stopped goes on from it)
                    records[c["tc_id"]] = built
                why = [f"imported{', does not pass the checks: ' + '; '.join(bad) if bad else ''}", *why] if why or bad else []
            elif not why:
                # (a test case file that changed outside this step or fails the code checks is repaired too)
                why = [f"code check: {p}" for p in self._tc_problems(run, c)[:1]]
            if why:
                todo.append((c, now))
                if not (ctx.regenerate or run.general):
                    ctx.emit("log", message=f"{c['tc_id']}: {'; '.join(why)}")
                    if imported or tb_plan.file_name(c) in (run.meta.get("writing") or []):
                        run.reasons[c["tc_id"]] = "; ".join(why)
            else:
                was = run.meta["configs"].get((records.get(c["tc_id"]) or now)["params"]) or {}
                for k in (k for k in run.params if not imported and was and was.get(k) != run.params[k]):
                    follow.setdefault(f"{k} = {run.params[k]} (was {was.get(k)})", []).append(c["tc_id"])
                records[c["tc_id"]] = {**now, "taken": built.get("taken") or []}  # (what its writer knew)
                legacy.pop(c["tc_id"], None)
                if imported:
                    adopt.append(c)
        if adopt:
            self._adopt_cases(run, adopt)
        if follow:
            ctx.emit("log", message=f"{'; '.join(sorted(follow))}: the testbench takes it by a compile define, it is compiled again and "
                                    f"{tb_imp.ranges(sorted({t for ids in follow.values() for t in ids}))} stay as they are")
        touched, planned = run.meta.setdefault("touched", {}), {tb_plan.file_name(c) for c in run.cases}
        for gone, there in ((records, run.known), (touched, planned)):  # (no longer in the test plan)
            for k in [k for k in gone if k not in there]:
                gone.pop(k)
        run.meta["writing"] = [n for n in run.meta.get("writing") or [] if n == "tb_top.sv" or n in planned]
        used = {tb_in.short(run.params), *(r["params"] for r in records.values())}
        run.meta["configs"] = {h: v for h, v in run.meta["configs"].items() if h in used}
        if seen:
            ctx.engine.save()  # (a run that is killed later, writing or compiling, must not find its adopted files without a record)
        if not legacy:
            run.meta.pop("tcs", None)
        ctx.emit("log", message=f"test cases: {len(todo)} to write"
                                + (f" ({'regenerate' if ctx.regenerate else 'a change request for the whole step'})" if todo and (ctx.regenerate or run.general) else "")
                                + f", {len(selected) - len(todo)} kept")
        if not todo:
            return
        size = max(1, ctx.cfg.tb.tests_per_agent)
        groups = [todo[i:i + size] for i in range(0, len(todo), size)]
        limiter = anyio.CapacityLimiter(max(1, ctx.cfg.tb.parallel))
        top_path = project.rel(run.tb_path("tb_top.sv"))

        async def one(k: int, group: list[tuple[dict, dict]]) -> None:
            async with limiter:
                cs = [c for c, _ in group]
                paths = {c["tc_id"]: project.rel(run.tc_path(c)) for c in cs}
                fb = [*run.general] + [f for c in cs for f in run.by_unit.get(c["tc_id"], []) + run.by_unit.get(tb_plan.file_name(c), [])]
                ctx.emit("log", message=f"writing {', '.join(c['tc_id'] for c in cs)} …")
                with self._writing(run, [run.tc_path(c) for c in cs]):
                    res = await ctx.llm(self._write_stage(run, f"tb_g{k + 1}", tb_prompts.group_prompt(
                        cases=cs, paths=paths, reqs=run.reqs, params=run.params, spec_files=run.spec_files, top_path=top_path,
                        answers=run.answers, settled=run.settled, feedback=fb, problems="", defines=run.by_define,
                        existing={c["tc_id"] for c in cs if run.tc_path(c).is_file()},
                        reasons={c["tc_id"]: run.reasons[c["tc_id"]] for c in cs if c["tc_id"] in run.reasons}), [run.tc_path(c) for c in cs]))
                    run.llm_calls += 1
                    run.asked[f"g{k + 1}"] = res.output.questions if res.output else []
                    run.asked_tcs[f"g{k + 1}"] = [c["tc_id"] for c in cs]
                    for attempt in range(ctx.cfg.tb.max_fix_attempts):
                        bad = {c["tc_id"]: self._tc_problems(run, c) for c in cs}
                        bad = {k2: v for k2, v in bad.items() if v}
                        if not bad:
                            break
                        ctx.emit("warning", message=f"{', '.join(bad)}: {sum(map(len, bad.values()))} problem(s); fixing …")
                        files = {project.rel(run.tc_path(c)): run.tc_path(c).read_text() if run.tc_path(c).is_file() else ""
                                 for c in cs if c["tc_id"] in bad}
                        await ctx.llm(self._write_stage(run, f"tb_fix_g{k + 1}", tb_prompts.fix_prompt(
                            label=", ".join(bad), problems="\n".join(f"- {p}" for v in bad.values() for p in v), files=files),
                            [run.tc_path(c) for c in cs if c["tc_id"] in bad]))
                        run.llm_calls += 1
                for c, now in group:
                    if not self._tc_problems(run, c):
                        records[c["tc_id"]] = now
                        legacy.pop(c["tc_id"], None)
                        touched.pop(tb_plan.file_name(c), None)
                    run.wrote.add(c["tc_id"])

        async with anyio.create_task_group() as tg:
            for k, g in enumerate(groups):
                tg.start_soon(one, k, g)
        if not legacy:
            run.meta.pop("tcs", None)
        left = {c["tc_id"]: self._tc_problems(run, c) for c in selected}
        left = {k: v for k, v in left.items() if v}
        if left:
            raise StepFailed("test case files fail the framework checks after the fix rounds:\n" + "\n".join(
                f"- {k}: {'; '.join(v)}" for k, v in left.items()))

    # -- compile check --------------------------------------------------------------------------------------------

    def _compile(self, run: _Run, selected: list[dict]):
        return compile_simv(run.tools, run.ctx.project, run.lay, selected, run.defines)

    async def _compile_loop(self, run: _Run, selected: list[dict]) -> dict:
        import anyio

        from q3tui.eda.tools import binary_of

        ctx, project, lay = run.ctx, run.ctx.project, run.lay
        if not tb_gen.rtl_files(project.root, lay.rtl):
            ctx.emit("warning", message="no RTL yet (src/rtl): the testbench compile check is skipped")
            tb_gen.filelists(project.root, lay.tb, lay.rtl, lay.sim / "tb", selected, run.defines)
            self._run_script(run, selected)
            return {"tool": binary_of(run.tools.roles["sim"]), "status": "skipped", "error_count": 0, "errors": [], "by_file": {},
                    "note": "no RTL to compile against"}
        by_file: dict[str, list[str]] = {}
        external: list[str] = []
        errors: list = []
        res = None
        for attempt in range(ctx.cfg.tb.max_fix_attempts + 1):
            res = await anyio.to_thread.run_sync(lambda: self._compile(run, selected))
            errors = [d for d in res.diagnostics if d.severity == "error"]
            by_file, external = {}, []
            if res.ok and not errors:
                break
            for d in errors:
                msg = f"{d.code}{f' line {d.line}' if d.line else ''}: {d.message}"
                name = Path(d.file).name if d.file else ""
                if name and ((lay.tb / "tests" / name).is_file() or (lay.tb / name).is_file()):
                    by_file.setdefault(name, []).append(msg)  # a testbench file: ours to fix
                else:
                    external.append(f"{name}: {msg}" if name else msg)  # RTL or unknown: not ours
            if not errors:
                external.append(f"the compile failed (rc={res.returncode}) without a diagnostic; see {project.rel(Path(res.log_path))}")
            if not by_file or attempt == ctx.cfg.tb.max_fix_attempts:
                break
            ctx.emit("warning", message=f"compile: {sum(map(len, by_file.values()))} error(s) in {', '.join(by_file)}; fixing …")
            limiter = anyio.CapacityLimiter(max(1, ctx.cfg.tb.parallel))

            async def fix(path: Path, msgs: list[str]):
                async with limiter:
                    with self._writing(run, [path]):
                        await ctx.llm(self._write_stage(run, f"tb_fix_{path.stem}", tb_prompts.fix_prompt(
                            label=path.name, problems="\n".join(f"- {m}" for m in msgs), files={project.rel(path): path.read_text()}), [path]))
                    run.llm_calls += 1
                    run.wrote.add(path.stem)

            async with anyio.create_task_group() as tg:
                for name, msgs in by_file.items():
                    path = lay.tb / "tests" / name if (lay.tb / "tests" / name).is_file() else lay.tb / name
                    tg.start_soon(fix, path, msgs)
        self._run_script(run, selected)
        passed = res is not None and res.ok and not errors
        return {"tool": binary_of(run.tools.roles["sim"]), "status": "pass" if passed else "fail", "error_count": len(errors),
                "errors": [f"{d.file}:{d.line}: {d.message}" if d.file else d.message for d in errors[:10]],
                "by_file": by_file, "external": external}

    def _run_script(self, run: _Run, selected: list[dict]) -> None:
        from q3tui.eda.tools import render

        lay, project = run.lay, run.ctx.project
        try:
            absf = lay.sim / "tb" / "filelist_tb_abs.f"
            variables = {"filelist": absf, "top": "tb_top", "files": [], "incdirs": [f"+incdir+{lay.tb.resolve()}"], "workdir": lay.sim / "tb",
                         "project": project.root}
            import shlex

            def cmd(role: str, **more) -> str | None:
                r = run.tools.roles.get(role)
                return shlex.join(render(r, {**variables, **more})) if r else None

            runs = [cmd("run", tc=c["tc_id"]) for c in selected] if "run" in run.tools.roles else []
            (lay.tb / "run.sh").write_text(tb_gen.run_script(cmd("sim"), [c for c in runs if c]))
        except Exception:  # noqa: BLE001 - a convenience file: never fails the step
            pass

    # -- outputs -----------------------------------------------------------------------------------------------------

    def _write_plan_file(self, run: _Run, cases: list[dict], selected: list[dict], cov: dict, compile_info: dict, params: dict) -> None:
        project, ids = run.ctx.project, {c["tc_id"] for c in selected}
        bad_files = set(compile_info.get("by_file") or {})
        tcs = []
        for c in cases:
            sel = c["tc_id"] in ids
            fname = tb_plan.file_name(c)
            tcs.append({
                "tc_id": c["tc_id"], "name": c["name"], "title": c["name"], "description": c.get("description", ""),
                "req_ids": c["req_ids"], "selected": sel, "conditional_param": c.get("conditional_param"),
                **({"file": project.rel(run.tc_path(c)), **self._origin(run, c)} if sel else {}),
                "compile_status": ("not selected" if not sel else "fail" if fname in bad_files else
                                   "skipped" if compile_info["status"] == "skipped" else "pass" if compile_info["status"] == "pass" else "fail")})
        old = artifacts.read(project, "selected_testplan.json") or {}
        md = {"ip_name": (run.spec.get("metadata") or {}).get("ip_name") or run.top or "", "phase": 4,
              "gate_4_approved": False, "gate_4_at": None}
        if run.ctx.engine.state.gates.get(self.name) and run.ctx.engine.state.gates[self.name].status == "approved" and not run.wrote and not run.adopted:
            md.update({k: v for k, v in (old.get("metadata") or {}).items() if k.startswith("gate_4")})  # unchanged: the approval stays
        data = {"metadata": md, "test_cases": tcs,
                "coverage": cov,
                "compile_check": {"tool": compile_info["tool"], "status": compile_info["status"], "error_count": compile_info["error_count"],
                                  **({"defines": run.defines} if run.defines else {})},
                "result_format": tb_gen.RESULT_FORMAT, "filelist": project.rel(run.lay.tb / "filelist.f"),
                **({"dut_references": self._dut_references(run)} if run.imported else {})}
        artifacts.write(project, "selected_testplan.json", data)

    def _dut_references(self, run: _Run) -> list[dict]:
        """An imported testbench was written elsewhere: where it looks into the DUT past its ports is reported (the testbench checks a black box)."""
        ctx, project = run.ctx, run.ctx.project
        files = [p for p in sorted(run.lay.tb.rglob("*")) if p.is_file() and p.suffix in (".sv", ".svh", ".v", ".vh")]
        refs = tb_gen.dut_references({project.rel(p): p.read_text(errors="replace") for p in files}, run.top)
        if refs:
            ctx.emit("warning", message=f"{len(refs)} reference(s) of the imported testbench look into the DUT past its ports ({tb_imp.few([f'{Path(r["file"]).name}:'
                                        f'{r["line"]} {r["ref"]}' for r in refs], 5)}): the testbench checks a black box — a change request takes one out ([tb:TC-…] …)")
        return refs

    def _code_questions(self, run: _Run, cov: dict, compile_info: dict) -> list[Question]:
        out = []
        answers = run.answers
        q_raw = read_json(self._q_paths(run.ctx.engine)[0], default=[]) or []
        if compile_info["status"] == "fail":
            where = compile_info.get("errors", [])[:3] + compile_info.get("external", [])[:3]
            out.append(Question(id="", question="The testbench does not compile against the RTL (after the fix rounds): "
                                + " | ".join(where) + ". Which side is wrong — the testbench (spec reading) or the RTL (port / interface names)?",
                                blocking=True, default_assumption="Regenerate the testbench from the spec once the RTL interface is checked",
                                kind="design_choice"))
        return out

    def _scopes(self, run: _Run, q_json: Path, cases: list[dict]) -> dict[str, list[str]]:
        """What an answer to each question concerns (`inputs.concerns`): the record; a question asked before Q3TUI recorded it: from its
        unit and the TC / REQ ids its text names (`inputs.legacy_concerns`)."""
        scopes = dict(run.meta.get("q_scope") or {})
        req_tcs: dict[str, list[str]] = {}
        for c in cases:
            for r in c.get("req_ids") or []:
                req_tcs.setdefault(r, []).append(c["tc_id"])
        for e in read_json(q_json, default=[]) or []:
            if e.get("id") and e["id"] not in scopes:
                scopes[e["id"]] = e.get("concerns") or tb_in.legacy_concerns(e.get("unit"), e.get("question", ""), run.known, req_tcs)
        closed = run.ctx.engine.state.closed_questions.get(self.name, {})
        for q in run.answers:
            if q not in scopes:
                scopes[q] = tb_in.legacy_concerns(None, (closed.get(q) or {}).get("question", ""), run.known, req_tcs)
        run.meta["q_scope"] = scopes
        return scopes

    def _write_questions(self, run: _Run, q_json: Path, answers_path: Path, q_md: Path, code_questions: list[Question]) -> None:
        ctx, engine = run.ctx, run.ctx.engine
        prev_raw = read_json(q_json, default=[]) or []
        rerun = set(run.asked) | {"code"}
        kept = [q for q in prev_raw if (q.get("unit") or "") not in rerun and q.get("code") is None]
        new: list[tuple[str, Question, dict]] = []
        for unit, qs in run.asked.items():
            fresh, dropped = drop_settled(qs, engine.settled_questions(self.name))
            new += [(unit, q, {}) for q in fresh]
            if dropped:
                ctx.emit("log", message=f"{unit}: dropped question(s) already settled: " + ", ".join(sid for _, sid in dropped))
        for q in code_questions:
            new.append(("code", q, {"code": "compile"}))
        # code questions keep their answered history: earlier answered ones stay as they are
        old_code = [q for q in prev_raw if q.get("code") and q["id"] in run.answers]
        ided = assign_question_ids([q for _, q, _ in new], [Question.model_validate(q) for q in prev_raw], "Q-TB",
                                   used_question_ids(engine, self, load_answers(answers_path)))  # (FR-11 R2)
        kept_ids = {q["id"] for q in kept} | {q["id"] for q in old_code}
        entries = kept + [q for q in old_code if q["id"] not in {n.id for n in ided}] + [
            {**q.model_dump(), "unit": unit if unit != "code" else "",
             "concerns": tb_in.concerns(unit, getattr(q, "tc_ids", None), run.asked_tcs.get(unit, []), run.known), **extra}
            for (unit, _, extra), q in zip(new, ided) if q.id not in kept_ids]
        q_json.parent.mkdir(parents=True, exist_ok=True)
        write_json(q_json, entries)
        answers = load_answers(answers_path)
        # what an answer concerns outlives the question in this file (a unit that runs again drops its old questions): kept while answered
        scopes = {**run.scopes, **{e["id"]: e["concerns"] for e in entries if e.get("concerns")}}
        run.meta["q_scope"] = {q: v for q, v in scopes.items() if q in answers or q in {e["id"] for e in entries}}
        qs = [Question.model_validate(q) for q in entries]
        if qs:
            q_md.write_text(render_questions(qs, answers, f"Open questions — {self.title}", engine.state.accepted_defaults.get(self.name, {}),
                                             engine.state.closed_questions.get(self.name, {})))
        open_q = [q for q in qs if q.id not in answers]
        ctx.emit("questions", count=len(open_q), blocking=sum(q.blocking for q in open_q))


def compile_simv(tools, project, lay, selected: list[dict], defines: dict[str, str] | None = None):
    """Compile the testbench with the RTL (the tool role `sim`) into build/sim/tb; when it compiled, the sources it was built from are stamped
    (`tb_gen.write_stamp`): `simulate` compiles again when they changed since (an RTL changed by a flow, or by hand)."""
    from q3tui.eda.tools import check_broken, run_role

    work = lay.sim / "tb"
    fl, absf, files = tb_gen.filelists(project.root, lay.tb, lay.rtl, work, selected, defines)
    res = run_role(tools, "sim", work, {"filelist": absf, "top": "tb_top", "files": [str(f) for f in files],
                                        "incdirs": [f"+incdir+{lay.tb.resolve()}"], "workdir": work, "project": project.root},
                   log_name="compile.log")
    check_broken(res, "sim")
    if res.ok and not res.errors:
        tb_gen.write_stamp(work, tb_gen.sources_hash(project.root, lay.tb, lay.rtl))
    return res
