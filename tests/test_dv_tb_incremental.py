"""FR-05: after a decision round the plain testbench's `tb` step writes only what changed (flows/dv/plain/tb.py, flows/dv/plain/inputs.py).

tb_top.sv is built from the spec sections of its interface (not every spec document's text), the parameters and the answers that concern it; a
test case from its plan entry, its requirements, the parameters and the answers that concern it, in normalised text; after any write of
tb_top.sv only the test cases using a task / signal / macro whose declaration changed are written again. The log says why. Records of an older
Q3TUI are taken over when they still match. Fake LLM and fake tools only."""

from __future__ import annotations

import json

import pytest

from q3tui.core.project import Project, read_json, write_json
from q3tui.flows.dv.plain import inputs as tb_in
from q3tui.flows.dv.plain import plan as tb_plan
from q3tui.flows.dv.plain.plan import TbQuestion, TbUnitResult
from q3tui.flows.spec.lib import artifacts
from q3tui.llm.runtime import StageResult
from q3tui.pipeline.engine import Engine
from tests import vlsit_fakes
from tests.test_dv_plain import TB_TOP, _tc_text, llm, make_engine, run_step, run_tb, spec_json, tools_dir  # noqa: F401 - fixtures
from tests.test_dv_triage_scope import TOP_WITH_HELPER, top_change  # noqa: F401 - fixture

SPEC = """# demo — Block Specification

## 1. Overview
The demo registers a and b.

## 6. External Interfaces and Ports
### 6.2 Port list
| Port | Dir | Width |
|------|-----|-------|
| i_a  | in  | 8     |

## 10. Detailed Functional Behavior
### 10.3 Cycle-level behaviour
a is registered one cycle after i_a.

## 20. Assumptions, Dependencies, and Decisions
None yet.
"""

PLAN = [{"tc_id": "TC-001", "name": "a_reg", "description": "a", "req_ids": ["REQ-001", "REQ-003"]},
        {"tc_id": "TC-002", "name": "b_reg", "description": "b", "req_ids": ["REQ-002"]}]


@pytest.fixture
def asks():
    """Questions the test case stages raise: {test case file name: [TbQuestion fields]} (the stage that writes that file returns them once)."""
    state: dict[str, list[dict]] = {}

    def handler(fake, stage, emit):
        if not stage.name.startswith("tb_g"):
            return None
        qs = []
        for p in stage.write_files:
            p.write_text(_tc_text(p, False))
            qs += [TbQuestion(**q) for q in state.pop(p.name, [])]
        return StageResult("", TbUnitResult(summary="tcs", questions=qs), 0.0, 1, "s")

    vlsit_fakes.HANDLERS.insert(0, handler)
    yield state
    vlsit_fakes.HANDLERS.remove(handler)


def engine(tmp_path, tools_dir, extra_cfg=""):
    eng = make_engine(tmp_path, tools_dir, extra_cfg)
    (tmp_path / "spec" / "spec.md").write_text(SPEC)
    return Engine(Project.open(tmp_path))


def again(tmp_path):
    return Engine(Project.open(tmp_path))


def tb_run(eng):
    """The decision round's tail: testplan (it updates when its inputs changed), then tb; the stages and the log lines of tb."""
    seen = []
    eng.bus.subscribe(seen.append)
    n = len(LLM.calls)
    run_tb(eng)
    logs = [e.data["message"] for e in seen if e.kind == "log" and e.step == "tb"]
    return LLM.calls[n:], logs


def written(calls) -> list[str]:
    return sorted(f.name for c in calls if c.name.startswith("tb_g") for f in c.write_files)


LLM = None


@pytest.fixture(autouse=True)
def _llm(llm):
    global LLM
    LLM = llm
    llm.vlsit_tb_plans = [[dict(c) for c in PLAN]]
    yield
    LLM = None


# -- the text compared -----------------------------------------------------------------------------------------------------------

def test_normalised_text_and_the_sections_tb_top_is_built_from():
    assert tb_in.norm_text("a  is\n registered.") == tb_in.norm_text("a is registered") == "a is registered"
    assert tb_in.norm_text("| i_a  |  in |\n|------|:---:|") == tb_in.norm_text("|i_a|in|\n|---|---|")
    assert tb_in.norm_text("`o_y` is “registered”") == tb_in.norm_text('o_y is "registered"')
    assert tb_in.norm_text("2*N") != tb_in.norm_text("2N")
    secs = tb_in.top_sections([("spec/spec.md", SPEC)])
    assert list(secs) == ["spec/spec.md § External Interfaces and Ports", "spec/spec.md § External Interfaces and Ports / Port list"]
    renumbered = SPEC.replace("## 6. External", "## 7. External").replace("### 6.2 Port", "### 7.1 Port")
    assert tb_in.top_sections([("spec/spec.md", renumbered)]) == secs  # (renumbered sections keep their key)
    assert tb_in.top_sections([("spec/notes.txt", "free text, no headings")]) == {"spec/notes.txt § (whole document)": tb_in.short("free text, no headings")}
    fenced = SPEC.replace("None yet.", "```\n# Port: not a heading\n```")
    assert tb_in.top_sections([("spec/spec.md", fenced)]) == secs  # (a `#` inside a code block is not a heading)


def test_what_a_question_concerns():
    known = {"TC-001", "TC-002", "TC-003"}
    assert tb_in.concerns("g1", [], ["TC-001", "TC-002"], known) == ["TC-001", "TC-002"]  # nothing named: the group's
    assert tb_in.concerns("g1", ["TC-003", "TC-999"], ["TC-001"], known) == ["TC-003"]  # named (unknown ids dropped)
    assert tb_in.concerns("g1", ["all"], ["TC-001"], known) == [tb_in.ALL]
    assert tb_in.concerns("top", [], [], known) == [tb_in.TOP] and tb_in.concerns("top", ["TC-002"], [], known) == [tb_in.TOP, "TC-002"]
    assert tb_in.concerns("code", [], [], known) == [tb_in.ALL]
    # asked before Q3TUI recorded it
    assert tb_in.legacy_concerns("g3", "TC-002 can only compare against TC-009's run", known) == ["TC-002"]
    assert tb_in.legacy_concerns("g3", "How should split bursts be covered?", known) == [tb_in.ALL]
    req_tcs = {"REQ-040": ["TC-001", "TC-003"]}
    assert tb_in.legacy_concerns("g2", "REQ-040 (REQ-REG-009) states PREADY only for access-phase cycles", known, req_tcs) == ["TC-001", "TC-003"]
    assert tb_in.legacy_concerns("top", "TC-001 and the APB model?", known) == [tb_in.TOP]


# -- §6.1: a decision round that changes a section tb_top is not built from, and one plan entry ---------------------------------------

def test_a_spec_change_outside_tb_top_s_sections_keeps_it_and_one_changed_plan_entry_is_the_one_test_case_written(tmp_path, tools_dir):
    eng = engine(tmp_path, tools_dir)
    calls, _ = tb_run(eng)
    assert [c.name for c in calls if c.name.startswith("tb_top")] == ["tb_top"] and written(calls) == ["tc_001_a_reg.sv", "tc_002_b_reg.sv"]
    # the decision is written into a behaviour section and the decisions list; the test plan changes TC-002 only
    spec = tmp_path / "spec" / "spec.md"
    spec.write_text(SPEC.replace("one cycle after i_a.", "one cycle after i_a, also out of reset.").replace("None yet.", "D-1: out of reset too."))
    eng = again(tmp_path)
    parsed = spec_json()
    parsed["requirements"][1]["text"] = "b is registered, also out of reset"  # (parse updates REQ-002; the planner TC-002)
    artifacts.write(eng.project, "structured_spec.json", parsed, check=False)
    LLM.vlsit_tb_plans = [[PLAN[0], {**PLAN[1], "description": "b, also out of reset"}]]
    calls, logs = tb_run(eng)
    assert "tb_plan" in [c.name for c in calls] and not [c for c in calls if c.name.startswith("tb_top")]  # kept: none of its sections changed
    assert written(calls) == ["tc_002_b_reg.sv"]
    assert "tb_top.sv kept: the spec sections, parameters and answers it is built from did not change" in logs
    assert "TC-002: its test plan entry changed; REQ-002 changed" in logs and "test cases: 1 to write, 1 kept" in logs


def test_a_change_of_tb_top_s_sections_is_a_small_session_with_what_changed(tmp_path, tools_dir, top_change):
    eng = engine(tmp_path, tools_dir)
    _with_helper(tmp_path, eng)
    (tmp_path / "spec" / "spec.md").write_text(SPEC.replace("| i_a  | in  | 8     |", "| i_a  | in  | 16    |"))
    top_change["edit"] = lambda t: t.replace("// tb_top", "// tb_top (16-bit i_a)")  # (no declaration a test case uses)
    calls, logs = tb_run(again(tmp_path))
    assert [c.name for c in calls if c.name.startswith("tb_")] == ["tb_top_change"]  # no full rewrite, no test case
    prompt = calls[-1].prompt
    assert "spec section «spec/spec.md § External Interfaces and Ports / Port list» changed" in prompt and "spec/spec.md" in prompt
    assert any(l.startswith("updating tb_top.sv: spec section «spec/spec.md § External Interfaces and Ports / Port list» changed") for l in logs)
    assert "tb_top.sv changed: no task, signal or macro the test cases use changed: they stay" in logs
    # a session that finds nothing to change: the file stays, the test cases stay
    (tmp_path / "spec" / "spec.md").write_text(SPEC.replace("| i_a  | in  | 8     |", "| i_a  | in  | 32    |"))
    top_change["edit"] = lambda t: t
    eng = again(tmp_path)
    calls, logs = tb_run(eng)
    assert [c.name for c in calls if c.name.startswith("tb_")] == ["tb_top_change"]
    assert "tb_top.sv: nothing in it depends on what changed: unchanged, the test cases stay" in logs


# -- §6.2: a declaration of tb_top that changed -------------------------------------------------------------------------------------

def _with_helper(tmp_path, eng):
    """tb_top has a helper task; TC-001 calls it, TC-002 does not."""
    tb_run(eng)
    (tmp_path / "src" / "tb" / "tb_top.sv").write_text(TOP_WITH_HELPER)
    tc1 = tmp_path / "src" / "tb" / "tests" / "tc_001_a_reg.sv"
    tc1.write_text(tc1.read_text().replace("endtask", "  helper();\nendtask"))


def test_a_changed_declaration_in_tb_top_rewrites_only_the_test_cases_that_use_it(tmp_path, tools_dir, top_change):
    eng = engine(tmp_path, tools_dir)
    _with_helper(tmp_path, eng)
    (tmp_path / "spec" / "spec.md").write_text(SPEC.replace("| i_a  | in  | 8     |", "| i_a  | in  | 16    |"))
    top_change["edit"] = lambda t: t.replace("task automatic helper();", "task automatic helper(input int n);")
    calls, logs = tb_run(again(tmp_path))
    assert [c.name for c in calls if c.name.startswith("tb_")][0] == "tb_top_change" and written(calls) == ["tc_001_a_reg.sv"]
    assert "TC-001: uses `helper`, whose declaration in tb_top.sv changed or went" in logs and "test cases: 1 to write, 1 kept" in logs


def test_after_tb_top_is_written_in_full_only_the_test_cases_using_what_went_are_written(tmp_path, tools_dir):
    """R1: a full rewrite (here: tb_top.sv no longer meets the framework contract) compares the interface too."""
    eng = engine(tmp_path, tools_dir)
    _with_helper(tmp_path, eng)
    top = tmp_path / "src" / "tb" / "tb_top.sv"
    top.write_text(top.read_text().replace("    $finish;\n", ""))
    eng = again(tmp_path)
    eng.request_change("tb", "[tb:top] check the monitor")  # (the step runs; tb_top is broken: a full write, the fake writes TB_TOP)
    calls, logs = tb_run(eng)
    assert [c.name for c in calls if c.name.startswith("tb_top")] == ["tb_top"] and top.read_text() == TB_TOP
    assert written(calls) == ["tc_001_a_reg.sv"]  # helper went: TC-001; TC-002 uses nothing that changed
    assert any(l.startswith("writing tb_top.sv (it does not meet the framework contract)") for l in logs)


# -- §6.3: an answer concerns the test cases its question names -----------------------------------------------------------------------

def test_an_answer_rewrites_the_test_cases_it_concerns_and_a_general_one_rewrites_all(tmp_path, tools_dir, asks, top_change):
    eng = engine(tmp_path, tools_dir, "tb: {tests_per_agent: 1}\n")
    asks["tc_002_b_reg.sv"] = [{"id": "", "question": "Is b sampled on the rising edge?", "blocking": False, "default_assumption": "yes",
                                "kind": "design_choice"}]
    tb_run(eng)
    (q,) = eng.by_name["tb"].question_list(eng)
    entry = read_json(tmp_path / "schemas" / "questions" / "tb.json")[0]
    assert entry["concerns"] == ["TC-002"]  # (nothing named: the test cases its stage was given)
    eng.answer(q["id"], "yes, and also on reset release")
    calls, logs = tb_run(again(tmp_path))
    assert written(calls) == ["tc_002_b_reg.sv"] and not [c for c in calls if c.name.startswith("tb_top")]
    assert f"TC-002: answer {q['id']} applies" in logs
    # one that names every test case
    asks["tc_002_b_reg.sv"] = [{"id": "", "question": "Should every test case wait 2 cycles after reset?", "blocking": False,
                                "default_assumption": "yes", "kind": "design_choice", "tc_ids": ["all"]}]
    eng = again(tmp_path)
    eng.request_change("tb", "[tb:TC-002] ask about the reset wait")
    tb_run(eng)
    q2 = next(x for x in eng.by_name["tb"].question_list(eng) if "2 cycles" in x["question"])
    eng.answer(q2["id"], "yes")
    calls, logs = tb_run(again(tmp_path))
    assert written(calls) == ["tc_001_a_reg.sv", "tc_002_b_reg.sv"]
    top = next(c for c in calls if c.name == "tb_top_change")  # (a general answer concerns tb_top too)
    assert f"answer {q2['id']} applies" in top.prompt and f"- {q2['id']}: yes" in top.prompt and q["id"] not in top.prompt
    # what an answer concerns is kept while it is answered (a stage that runs again drops its old questions from tb.json)
    assert again(tmp_path).state.step_meta["tb"]["q_scope"][q["id"]] == ["TC-002"]


def test_a_question_of_tb_top_s_stage_concerns_tb_top(tmp_path, tools_dir, top_change):
    eng = engine(tmp_path, tools_dir)
    tb_run(eng)
    write_json(tmp_path / "schemas" / "questions" / "tb.json", [
        {"id": "Q-TB1", "question": "Should the APB model predict read data?", "blocking": False, "default_assumption": "timing only",
         "kind": "design_choice", "options": [], "unit": "top", "concerns": ["tb_top"]}])
    eng = again(tmp_path)
    eng.answer("Q-TB1", "timing only")
    calls, logs = tb_run(again(tmp_path))
    assert [c.name for c in calls if c.name.startswith("tb_")] == ["tb_top_change"]
    assert "Q-TB1: timing only" in calls[-1].prompt and "answer Q-TB1 applies" in calls[-1].prompt


# -- §6.4: cosmetic changes ------------------------------------------------------------------------------------------------------------

def test_a_requirement_re_parsed_with_the_same_normalised_text_rewrites_nothing(tmp_path, tools_dir):
    eng = engine(tmp_path, tools_dir)
    tb_run(eng)
    spec = spec_json()
    spec["requirements"][0]["text"] = "a  is\nregistered."  # (was "a is registered")
    artifacts.write(eng.project, "structured_spec.json", spec, check=False)
    LLM.vlsit_tb_plans = [[{**PLAN[0], "description": "a "}, PLAN[1]]]  # (and the planner re-spaced a description)
    calls, logs = tb_run(again(tmp_path))
    assert [c.name for c in calls] == ["tb_plan"] and "test cases: 0 to write, 2 kept" in logs


# -- records of an older Q3TUI --------------------------------------------------------------------------------------------------------

def _make_legacy(tmp_path, eng):
    """The step meta as Q3TUI up to FR-04 wrote it: one hash per test case and one for tb_top, of everything (no answers yet)."""
    meta = eng.state.step_meta["tb"]
    plan = read_json(tmp_path / "schemas" / "test_plan.json")
    spec = artifacts.read(eng.project, "structured_spec.json")
    reqs = {r["req_id"]: r.get("text", "") for r in spec["requirements"]}
    params = {"PR_W": "8"}
    docs = [p.read_text() for p in eng.project.spec_documents()]
    meta.clear()
    meta["top_hash"] = tb_in.legacy_top_hash("top", params, {}, docs)
    meta["tcs"] = {c["tc_id"]: tb_in.legacy_tc_hash(c, reqs, params, {}) for c in plan["test_cases"]}
    eng.save()


def test_records_of_an_older_q3tui_are_taken_over_when_they_still_match(tmp_path, tools_dir):
    eng = engine(tmp_path, tools_dir)
    tb_run(eng)
    _make_legacy(tmp_path, eng)
    eng = again(tmp_path)
    eng.request_change("tb", "[tb:nothing] (makes the step run)")
    calls, logs = tb_run(eng)
    assert not [c for c in calls if c.name.startswith("tb_")]  # nothing written after the pin
    meta = again(tmp_path).state.step_meta["tb"]
    assert "tcs" not in meta and "top_hash" not in meta and set(meta["tc_inputs"]) == {"TC-001", "TC-002"} and "top_inputs" in meta


def test_after_the_pin_an_answer_given_since_the_older_q3tui_ran_rewrites_only_what_it_concerns(tmp_path, tools_dir):
    eng = engine(tmp_path, tools_dir)
    tb_run(eng)
    _make_legacy(tmp_path, eng)
    # a question the older Q3TUI asked (no `concerns`), naming TC-002; answered after that run
    write_json(tmp_path / "schemas" / "questions" / "tb.json", [
        {"id": "Q-TB3", "question": "TC-002 checks b only once: check it twice?", "blocking": False, "default_assumption": "once",
         "kind": "design_choice", "options": [], "unit": "g1"}])
    eng = again(tmp_path)
    eng.answer("Q-TB3", "twice")
    calls, logs = tb_run(again(tmp_path))
    assert written(calls) == ["tc_002_b_reg.sv"] and not [c for c in calls if c.name.startswith("tb_top")]
    assert "TC-002: answer Q-TB3 applies" in logs
    # a record that no longer matches (its plan entry changed since): written, with that reason
    eng = again(tmp_path)
    eng.state.step_meta["tb"]["tcs"] = {"TC-001": "0" * 64}
    eng.state.step_meta["tb"]["tc_inputs"].pop("TC-001")
    eng.save()
    eng = again(tmp_path)
    eng.request_change("tb", "[tb:nothing] (makes the step run)")
    calls, logs = tb_run(eng)
    assert written(calls) == ["tc_001_a_reg.sv"] and "TC-001: changed since an older Q3TUI wrote it (its record does not say what)" in logs


def test_the_answer_history_goes_back_one_answer_at_a_time():
    h = tb_in.answer_history({"Q-TB2": "b", "Q-TB1": "a", "Q-TB9": "z"}, {"Q-TB1": "2026-11-28T10:00:00", "Q-TB2": "2026-11-29T10:00:00"})
    assert h == [{"Q-TB9": "z", "Q-TB1": "a", "Q-TB2": "b"}, {"Q-TB9": "z", "Q-TB1": "a"}, {"Q-TB9": "z"}, {}]  # (no time: the oldest)
