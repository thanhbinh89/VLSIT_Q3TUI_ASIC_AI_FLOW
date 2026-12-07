"""The waiver review of the Sanity flow (`<role>_waivers`): one decision per violation (`schemas/<role>_waivers.json`).

Deterministic first: the report is ground truth (code reads it, code writes the waivers). One read-only LLM stage per batch of violations reads
the RTL, the SDC and the spec, applies the knowledge (`<step>/md/knowledge.md`, the project's `config/sanity/<role>_knowledge.md`) and decides each one:

  waive   safe, with the evidence cited                      → a `waive_*` command (the `<role>_check` step applies it)
  fix_rtl the RTL is unprotected                              → a scoped change request for the owner flow's `rtl` step (`sanity_handoff`)
  spec    the spec owner has to decide                        → a change request for its `spec` step
  sdc     a constraint is missing or wrong in the SDC         → a request to YOU (the SDC is yours): the constraint to add, a question
  ask     a condition cannot be verified                      → a question to you, with suggested answers

Modules copied from child projects are read-only here: a `fix_rtl` aimed at one becomes a question naming its owner (it is fixed or waived in
the child), and the prompt lists the child's own reviewed waivers as context.

Changes propagate as updates: a decision stays while the RTL, the SDC and the knowledge it was made on are unchanged; only new violations and
the ones waiting for you (a new answer) go to the LLM again."""

from __future__ import annotations

from pathlib import Path

from q3tui.core.project import read_json, sha256_json, write_json
from q3tui.flows.sanity.lib import memory, table, waivers
from q3tui.flows.sanity.lib.base import SanityStep, report_json, waivers_json
from q3tui.flows.sanity.lib.waivers import Decision, Review
from q3tui.llm.runtime import Stage
from q3tui.pipeline.base import StepContext, StepFailed

BATCH = 40  # violations per LLM stage (option `batch`)
MAX_CHILD_WAIVERS = 20  # a child's reviewed waivers listed in the prompt (per child project)
SDC_OPTIONS = [{"label": "I will update the SDC", "description": "you change constraints/sdc/ (sdc_add / sdc_set, the SDC tab); the analysis runs again"},
               {"label": "No SDC change: decide again", "description": "the review looks again, with this answer, for a design reason"}]


class WaiverStep(SanityStep):
    system = ""  # the system prompt (the step's md/skill.md)
    skill_path = Path()  # the step folder (md/knowledge.md is the flow's built-in knowledge)

    # -- files ------------------------------------------------------------------------------------

    def knowledge_file(self) -> Path:
        return self.skill_path / "md" / "knowledge.md"

    def project_knowledge(self, engine) -> Path:
        return engine.project.config_dir / "sanity" / f"{self.role}_knowledge.md"

    def answers_file(self, engine) -> Path:
        return engine.project.reviews_dir / f"{self.role}_answers.json"

    def answers(self, engine) -> dict[str, str]:
        return read_json(self.answers_file(engine), {}) or {}

    def inputs(self, engine) -> list[Path]:
        extra = [f for f in (self.knowledge_file(), self.project_knowledge(engine), self.answers_file(engine)) if f.is_file()]
        return [self.artifact(engine, report_json(self.role)), *self.rtl_files(engine), *self.sdc_files(engine), *engine.project.spec_documents(), *extra]

    def outputs(self, engine) -> list[Path]:
        return [p for p in (self.artifact(engine, waivers_json(self.role)), *self.table_files(engine)) if p.is_file()]

    def reset_files(self, engine) -> list[Path]:
        return self.outputs(engine)  # (your answers and your knowledge are yours: a reset keeps them)

    def missing_input(self, engine) -> str | None:
        if not self.artifact(engine, report_json(self.role)).is_file():
            return f"the analysis is needed first (step {self.role})"
        return None

    def plan(self, engine) -> dict:
        return self.read(engine, waivers_json(self.role), {}) or {}

    def items(self, engine) -> list[dict]:
        return self.plan(engine).get("items", [])

    # -- the review -------------------------------------------------------------------------------

    def _knowledge_hash(self, engine) -> str:
        return sha256_json(waivers.knowledge(self.knowledge_file(), engine.project.config_dir, self.role))[:12]

    def _applied(self, engine) -> str:
        """What the analysis script adds after `read_sdc` (clock groups, resets, your extra Tcl): the SDC files alone do not show it."""
        f = self.setup_script(engine)
        if not f.is_file():
            return ""
        lines = f.read_text().splitlines()
        start = next((i for i, x in enumerate(lines) if x.startswith("read_sdc")), None)
        end = next((i for i, x in enumerate(lines) if x.startswith("check_")), None)
        return "\n".join(lines[start + 1:end]) if start is not None and end is not None else ""

    def _child_block(self, engine, registry: dict[str, dict]) -> list[str]:
        """The prompt's part about the child projects' modules (read-only here), with the waivers each child reviewed for its own findings: context
        for `waive` (a finding inside a child module the child waived for a design reason), never a requirement. [] without child modules."""
        from q3tui.flows.rtl.lib import children

        if not registry:
            return []
        owners: dict[str, list[str]] = {}
        for unit, e in sorted(registry.items()):
            owners.setdefault(str(e.get("owner") or e.get("child") or "?"), []).append(unit)
        lines = ["## Modules of child projects (read-only here)",
                 "These modules are copies of another project's RTL: " + "; ".join(f"{', '.join(f'`{u}`' for u in units)} of {o}" for o, units in owners.items()) + ".",
                 "A fix there is never `fix_rtl` in this project: it is made in the child project (or waived here). Decide `waive` when the child's reviewed "
                 "waivers below or a design reason cover the finding, else `ask`.\n"]
        for child in children.resolve(engine.project.root, list(owners)):
            child_project = children.project_of(child)
            report = read_json(child_project.schemas_dir / report_json(self.role), {}) or {}
            plan = read_json(child_project.schemas_dir / waivers_json(self.role), {}) or {}
            try:
                by_id = {v["id"]: v for v in report.get("violations", [])}
                listed = [(by_id[i["id"]], i) for i in plan.get("items", []) if i.get("action") == "waive" and i.get("id") in by_id][:MAX_CHILD_WAIVERS]
                rows = [f"- `{v['tag']}`: {str(v.get('message', ''))[:200]} — reason: {str(i.get('reason', ''))[:260]}" for v, i in listed]
            except (AttributeError, KeyError, TypeError):  # (context, not a requirement: a file that cannot be read lists nothing)
                rows = []
            if rows:
                lines += [f"Waivers {child.label} reviewed for its own {self.role.upper()} findings:", *rows, ""]
        return lines

    def _prompt(self, engine, batch: list[dict], answers: dict[str, str], modules: list[str], prev_by_sig: dict | None = None,
                registry: dict[str, dict] | None = None) -> str:
        role = self.role
        lines = [f"## {role.upper()} violations to decide (the tool's report: ground truth)",
                 f"Top `{self.top(engine)}`; RTL modules (src/rtl/<module>.sv): {', '.join(modules)}.",
                 "SDC: " + ", ".join(f"`{engine.project.rel(f)}`" for f in self.sdc_files(engine)) + "; the spec: "
                 + ", ".join(f"`{engine.project.rel(f)}`" for f in engine.project.spec_documents()) + "\n"]
        applied = self._applied(engine)
        if applied:
            lines += ["The tool run adds these after the SDC (`" + engine.project.rel(self.setup_script(engine)) + "`; they are part of the constraints, "
                      "do not ask for them in the SDC):", "```tcl", applied, "```\n"]
        for v in batch:
            fields = "; ".join(f"{k}={str(x)[:160]}" for k, x in (v.get("fields") or {}).items())
            nested = "; ".join(f"{k} ({len(x)}): {', '.join(x)[:400]}" for k, x in (v.get("nested") or {}).items() if x)
            lines.append(f"- **{v['id']}** {v['severity']} `{v['tag']}`: {v['message'][:300]}" + (f"\n  fields: {fields}" if fields else "")
                         + (f"\n  every path of the report: {nested}" if nested else ""))
            sig = waivers.sig_id(role, v)
            if answers.get(sig):
                lines.append(f"  The user answered: {answers[sig]} (settled: follow it, do not ask again)")
            lines += memory.tried_lines(engine.project, sig)
            p = (prev_by_sig or {}).get(sig)
            if p:  # the same violation was decided before the RTL / SDC changed: the decision is the starting point, not a blank page
                lines.append(f"  Your earlier decision for it: {p['action']}"
                             + (f" ({p.get('rule')})" if p.get("rule") else "") + f" — {(p.get('reason') or '')[:260]}. The RTL or SDC changed since: "
                             "check the evidence again and keep the decision if it still holds; change it only for a reason you can cite.")
        lines += [""] + self._child_block(engine, registry or {})
        lines += [waivers.knowledge(self.knowledge_file(), engine.project.config_dir, role)]
        return "\n".join(lines)

    def _ask_repeated(self, d: Decision, v: dict, tries: list[dict]) -> Decision:
        last = tries[-1]
        return Decision(id=d.id, action="ask", reason=f"{len(tries)} RTL / spec request(s) were handed off for this violation and it is still open. "
                        f"Last: {last['kind']}{' in ' + last['module'] if last.get('module') else ''}: {last['text'][:200]}. The review wanted: {d.change or d.reason}"[:600],
                        question=f"{v['tag']} is still open after {len(tries)} hand-off(s) (last: {last['text'][:140]}). How should it be settled?",
                        options=["Decide it in the spec: say what the design must do", "Waive it: give the design reason", "Try another RTL fix: give a hint"])

    def _validate(self, engine, out: Review, batch: list[dict], modules: list[str], answers: dict[str, str],
                  registry: dict[str, dict] | None = None) -> list[dict]:
        by_id = {d.id: d for d in out.decisions}
        items = []
        for v in batch:
            d = by_id.get(v["id"]) or Decision(id=v["id"], action="ask", reason="the review gave no decision for this violation",
                                               question=f"The review made no decision for {v['tag']}: {v['message'][:120]}. How should it be handled?")
            if d.action == "fix_rtl" and d.module not in modules:
                d = Decision(id=d.id, action="spec", reason=d.reason, change=f"{d.change} (the review named the module '{d.module}', which is not in the RTL)")
            if d.action == "fix_rtl" and d.module in (registry or {}):  # (R3: a child's module is never changed here: it is fixed or waived in its project)
                owner = (registry[d.module].get("owner") or registry[d.module].get("child") or "?")
                d = Decision(id=d.id, action="ask", reason=d.reason, change=d.change,
                             question=f"{v['tag']} is inside {d.module}, a module of the child project {owner}: it is fixed or waived there. "
                                      f"Waive it here with the child's reason, or wait for the fix in {owner}?",
                             options=["Waive it here: the child project reviewed it", f"Fix it in {owner}, then run this project again"])
            if d.action == "fix_rtl" and memory.conflicts_with_requirement(d.reason, d.change):
                # its own text says the change goes against a requirement: that is the spec's decision (or yours), never a silent RTL change
                d = Decision(id=d.id, action="spec", reason=d.reason, change=f"{d.change} (an RTL change here would go against a requirement the reason cites: decide the requirement first)")
            if d.action in ("fix_rtl", "spec"):
                tries = memory.repeated(engine.project, waivers.sig_id(self.role, v), d.action, d.change or d.reason)
                if tries:
                    d = self._ask_repeated(d, v, tries)
            if d.action == "waive" and not d.reason.strip():
                d = Decision(id=d.id, action="ask", reason="a waiver needs its evidence and none was given", question=f"Waive {v['tag']}: {v['message'][:120]}?")
            if d.action == "waive" and waivers.waive_command(v, {"id": v["id"], **d.model_dump()}, self.role) is None:
                why = waivers.no_selector_reason(v)
                d = Decision(id=d.id, action="ask", reason=f"waivable by the review ({d.reason[:200]}), but {why}, so no waive command can be written",
                             question=f"{v['tag']} cannot be waived by command ({why}). Accept it as open?",
                             options=["Yes, accept it as open", "No, fix the RTL"])
            if d.action in waivers.OPEN_ASKING and not d.question.strip():
                d.question = f"{v['tag']}: {d.sdc_request or d.reason}"[:300]
            items.append(self._item(v, d.model_dump(), answers))
        return items

    def _item(self, v: dict, d: dict, answers: dict[str, str]) -> dict:
        sig = waivers.sig_id(self.role, v)
        return {**d, "id": v["id"], "sig": sig, "answer": answers.get(sig, ""), "handed_off": d.get("handed_off")}

    def _by_violation(self, violations: list[dict], keyed: dict) -> dict[str, object]:
        """{violation id: keyed[its sig id]}, else keyed[the id an older Q3TUI gave it (`legacy_sig_id`)] when no other violation of the report
        had that id and it is no violation's id now: decisions and answers stored before nested objects were read are found again."""
        role = self.role
        new = [waivers.sig_id(role, v) for v in violations]
        old = [waivers.legacy_sig_id(role, v) for v in violations]
        count, now = {o: old.count(o) for o in old}, set(new)
        out: dict[str, object] = {}
        for v, n, o in zip(violations, new, old):
            if n in keyed:
                out[v["id"]] = keyed[n]
            elif count[o] == 1 and o not in now and o in keyed:
                out[v["id"]] = keyed[o]
        return out

    @staticmethod
    def _unshare(it: dict) -> dict:
        """A waiver asked only because its selector was shared goes back to the review's `waive` (`_one_waiver_per_selector` decides again)."""
        s = it.get("shared")
        if not s:
            return it
        return {**{k: x for k, x in it.items() if k != "shared"}, "action": "waive", "rule": s.get("rule", ""), "reason": s.get("reason", ""),
                "question": "", "options": []}

    def _one_waiver_per_selector(self, violations: list[dict], items: list[dict]) -> list[dict]:
        """Never waive too much: a waiver applies to every violation of its tag its selector matches, so a `waive` whose selector also matches
        a violation the review did not waive becomes a question (its decision is kept in `shared` and taken up again by the next run)."""
        items = [self._unshare(i) for i in items]
        same = waivers.shared(violations, self.role)
        action = {i["id"]: i["action"] for i in items}
        by_id = {v["id"]: v for v in violations}
        out = []
        for it in items:
            others = [i for i in same.get(it["id"], []) if i != it["id"] and action.get(i) != "waive"]
            if it["action"] == "waive" and others:
                v = by_id[it["id"]]
                why = (f"{it['rule']}: " if it.get("rule") else "") + str(it.get("reason", ""))
                it = {**it, "action": "ask", "rule": "", "shared": {"rule": it.get("rule", ""), "reason": it.get("reason", ""), "with": others},
                      "reason": f"waivable by the review ({why[:200]}), but its waiver ({str(waivers.selector(v, self.role, violations))[:200]}) would also waive "
                                f"{', '.join(others)}, which the review did not waive: the tool cannot tell them apart, so no waiver is written",
                      "question": f"{v['tag']} {it['id']} can be waived only together with {', '.join(others)}, which stay open. Accept {it['id']} as open?",
                      "options": ["Yes, accept it as open", "No, fix the RTL"]}
            out.append(it)
        return out

    async def run(self, ctx: StepContext) -> None:
        engine, project, role = ctx.engine, ctx.project, self.role
        from q3tui.flows.rtl.lib import children

        try:
            registry = children.read_registry(children.rtl_dir(engine))
        except children.ChildError as exc:
            raise StepFailed(str(exc)) from exc
        report = self.read(engine, report_json(role), {})
        violations = report.get("violations", [])
        prev = self.plan(engine)
        answers = self.answers(engine)
        rtl, sdc, kn = self.rtl_hash(engine), self.sdc_hash(engine), self._knowledge_hash(engine)
        same = prev.get("rtl") == rtl and prev.get("sdc") == sdc and prev.get("knowledge") == kn and not ctx.regenerate
        earlier = self._by_violation(violations, {i["sig"]: i for i in prev.get("items", [])})  # {violation id: its earlier decision}
        yours = self._by_violation(violations, answers)
        said = {waivers.sig_id(role, v): yours[v["id"]] for v in violations if yours.get(v["id"])}  # your answers, by the ids of now
        prev_by_sig = {waivers.sig_id(role, v): earlier[v["id"]] for v in violations if v["id"] in earlier}
        kept: dict[str, dict] = {}
        todo = []
        for v in violations:
            p = earlier.get(v["id"])
            if p and same and (p["action"] not in waivers.OPEN_ASKING or p.get("answer") == said.get(waivers.sig_id(role, v), "")):
                kept[v["id"]] = self._item(v, p, said)
            else:
                todo.append(v)
        modules = sorted(f.stem for f in self.rtl_files(engine))
        decided: dict[str, dict] = {}
        size = int(self.options.get("batch") or BATCH)
        for n in range(0, len(todo), size):
            batch = todo[n:n + size]
            stage = Stage(name=f"{role}_waivers_{n // size + 1}", system_prompt=self.system, prompt=self._prompt(engine, batch, said, modules, prev_by_sig, registry),
                          cwd=project.root, builtin_tools=["Read", "Grep", "Glob"], output_model=Review,
                          deny_dirs=[project.src_dir / "tb", project.src_dir / "sva", project.tb_dir, project.model_dir])
            out: Review = (await ctx.llm(stage)).output
            for it in self._validate(engine, out, batch, modules, said, registry):
                old = earlier.get(it["id"])
                it["handed_off"] = (old or {}).get("handed_off") if old and old["action"] == it["action"] and old.get("change") == it.get("change") else None
                decided[it["id"]] = it
        items = self._one_waiver_per_selector(violations, [kept.get(v["id"]) or decided[v["id"]] for v in violations])
        plan = {"role": role, "top": report.get("top"), "rtl": rtl, "sdc": sdc, "knowledge": kn, "items": items}
        ctx.unchanged = not todo and prev.get("items") == items and bool(prev)
        write_json(self.artifact(engine, waivers_json(role)), plan)
        table.write(self.table_files(engine), role, report, plan)
        n_waive = sum(i["action"] == "waive" for i in items)
        asking = [i["id"] for i in items if i["action"] in waivers.OPEN_ASKING and not i["answer"] and not i.get("handed_off")]
        sent = sum(i["action"] in ("fix_rtl", "spec") for i in items)
        ctx.emit("log", message=f"{role.upper()} review: {len(items)} violation(s): {n_waive} waived, {sent} for the RTL / spec, "
                                f"{sum(i['action'] == 'sdc' for i in items)} SDC request(s), {len(asking)} question(s) for you"
                                + (f" ({len(todo)} decided now, {len(kept)} kept)" if kept else "") + f"; table: {project.rel(self.table_files(engine)[0])}")

    # -- questions (to you): the decisions `ask` and `sdc` -----------------------------------------

    def _asking(self, engine) -> list[dict]:
        """The decisions that wait for you, each with your latest answer (the answers file is ahead of the plan until the review runs again)."""
        answers = self.answers(engine)
        return [{**i, "answer": answers.get(i["sig"], i.get("answer", ""))} for i in self.items(engine) if i["action"] in waivers.OPEN_ASKING and not i.get("handed_off")]

    def question_id_is_its_subject(self, qid: str) -> bool:
        return True  # (the id is the violation's signature: the review may word its question anew)

    def question_list(self, engine) -> list[dict]:
        out = []
        for i in self._asking(engine):
            opts = SDC_OPTIONS if i["action"] == "sdc" else [{"label": o, "description": ""} for o in i.get("options") or []]
            text = i["question"] + (f"\n{i['reason']}" if i.get("reason") else "")
            out.append({"id": i["sig"], "question": text, "blocking": False, "default_assumption": "", "kind": "design_choice",
                        "options": opts, "answer": i["answer"] or None})
        return out

    def open_questions(self, engine) -> int:
        return sum(not i["answer"] for i in self._asking(engine))

    def pending_reviews(self, engine) -> list[str]:
        return [i["id"] for i in self._asking(engine) if not i["answer"]]

    def answer(self, engine, question_id: str, text: str) -> bool:
        if question_id not in {i["sig"] for i in self._asking(engine)}:
            return False
        answers = self.answers(engine)
        answers[question_id] = text.strip()
        write_json(self.answers_file(engine), answers)
        return True

    # -- after the gate ---------------------------------------------------------------------------

    def pending_handoff(self, engine) -> list[dict]:
        from q3tui.flows.fpga.lib import sdc as sdcmod

        has_json = sdcmod.load(engine.project) is not None  # (a hand-written SDC has no sdc.json to add to: its requests stay yours)
        return [i for i in self.items(engine) if not i.get("handed_off")
                and (i["action"] in ("fix_rtl", "spec") or (has_json and i["action"] == "sdc" and sdcmod.extra_lines(i.get("sdc_request", "")) is not None))]

    def follow_up(self, engine):
        """Gate approved, RTL / spec fixes proposed: offer to hand them to the flow that owns them and move there."""
        pending = self.pending_handoff(engine)
        if not pending:
            return None
        owner = str(self.options.get("handoff_flow") or "rtl")
        return {"title": f"Hand {len(pending)} {self.role.upper()} fix(es) to '{owner}' and switch to it?",
                "detail": f"{', '.join(i['id'] for i in pending)}: each becomes a scoped change request of the {owner} step that owns it (rtl / spec); an SDC request is added to "
                          f"constraints/sdc/extra.tcl here; run {owner} to apply the rest "
                          f"to apply them, then come back and run {engine.flow.name} again. No keeps them proposed (hand off later with sanity_handoff).",
                "action": "sanity_handoff", "switch": owner}
