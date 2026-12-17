"""Updates of the plain testbench's test plan (flows/dv/plain/{plan,planning}.py): the planner answers with the whole plan and says what it changed; what it does not
name stays, under the id it had. Fake LLM only."""

from __future__ import annotations

import json

import pytest

from q3tui.flows.dv.plain.plan import TbCase, keep_entries, named_by, normalize
from tests.test_dv_plain import REQS, llm, run_step, tools_dir  # noqa: F401 - fixtures
from tests.test_dv_tb_import import PLAN, TC1, TC2, again, log_of, plan_file, planner, project, run_dv, set_reqs, stages, tb_dir, written  # noqa: F401


def case(tc_id: str, name: str, reqs: list[str], description: str | None = None, **kw) -> dict:
    return {"tc_id": tc_id, "name": name, "description": description or name, "req_ids": reqs, "conditional_param": None, "conditional_value": None, **kw}


@pytest.fixture
def made(tmp_path, tools_dir, llm):
    """A project with a plain testbench of its own: two test cases."""
    llm.vlsit_tb_plans = [[dict(c) for c in PLAN]]
    eng = project(tmp_path / "p", tools_dir)
    run_step(eng, "rtl")
    run_dv(eng)
    llm.calls.clear()
    return eng


def plan_step(eng, **kw) -> list[str]:
    eng = again(eng)
    log = log_of(eng, "testplan")
    run_step(eng, "testplan", **kw)
    return log


def entries(eng) -> dict[str, str]:
    return {c["tc_id"]: c["name"] for c in plan_file(eng)["test_cases"]}


def answer(eng, text: str, qid: str = "Q-TP1") -> None:
    q = eng.project.root / "schemas" / "questions" / "testplan.json"
    q.write_text(json.dumps([{"id": qid, "question": "Is one clock enough?", "blocking": False, "default_assumption": "yes", "kind": "design_choice", "options": []}]))
    again(eng).answer(qid, text)


# -- the same test case under another number ------------------------------------------------------------------------------------------


def ids(returned: list[dict], previous: list[dict], never=()) -> dict[str, str]:
    norm, _ = normalize([TbCase(**c) for c in returned], {"REQ-001", "REQ-002", "REQ-003", "REQ-004"}, previous, never)
    assert len({c.tc_id for c in norm}) == len(norm)
    return {c.name: c.tc_id for c in norm}


def test_a_test_case_is_known_by_its_name_when_the_planner_numbers_the_plan_anew():
    a, b, d = case("TC-001", "a", ["REQ-001"]), case("TC-002", "b", ["REQ-002"]), case("TC-003", "d", ["REQ-001"])
    assert ids([a, {**d, "tc_id": "TC-002"}], [a, b, d]) == {"a": "TC-001", "d": "TC-003"}
    new = case("TC-002", "new", ["REQ-004"])
    assert ids([a, new, {**b, "tc_id": "TC-003"}, {**d, "tc_id": "TC-004"}], [a, b, d]) == {"a": "TC-001", "b": "TC-002", "d": "TC-003", "new": "TC-005"}
    # renamed: its id, and a requirement it had; a new test on an id that was given is a new one
    assert ids([a, {**b, "name": "b2", "req_ids": ["REQ-002", "REQ-003"]}], [a, b]) == {"a": "TC-001", "b2": "TC-002"}
    assert ids([a, new], [a, b]) == {"a": "TC-001", "new": "TC-003"}
    # two of one name: each its own
    twin = {**d, "tc_id": "TC-004"}
    norm, _ = normalize([TbCase(**c) for c in (a, d, twin)], {"REQ-001"}, [a, d, twin])
    assert [c.tc_id for c in norm] == ["TC-001", "TC-003", "TC-004"]
    # a number of its own for a new one is taken, not one that is another's, given before
    assert ids([a, case("TC-007", "new", ["REQ-004"])], [a]) == {"a": "TC-001", "new": "TC-007"}
    assert ids([a, case("TC-002", "new", ["REQ-004"])], [a], never=["TC-002"]) == {"a": "TC-001", "new": "TC-003"}


def test_a_plan_the_planner_numbers_anew_loses_no_test_case(made, llm, planner):
    planner.append({"test_cases": [*PLAN, case("", "d_flush", ["REQ-001"])], "changed": []})
    again(made).request_change("testplan", "one test for the flush")
    run_dv(made)
    llm.calls.clear()
    set_reqs(made.project.root, {**REQS, "REQ-004": "c is registered"})
    planner.append({"test_cases": [PLAN[0], case("TC-002", "c_new", ["REQ-004"]), {**PLAN[1], "tc_id": "TC-003"}, case("TC-004", "d_flush", ["REQ-001"])], "changed": []})
    run_dv(made)
    assert entries(made) == {"TC-001": "a_reg", "TC-002": "b_reg", "TC-003": "d_flush", "TC-005": "c_new"} and written(llm) == ["tc_005_c_new.sv"]
    assert list(entries(made)) == ["TC-001", "TC-002", "TC-003", "TC-005"]  # (in the order they were, the new one last)
    # one left out without a word stays, with a warning; one that is dropped on purpose goes, and the log says so
    llm.calls.clear()
    again(made).request_change("testplan", "drop the test of b")
    planner.append({"test_cases": [PLAN[0], case("TC-002", "d_flush", ["REQ-001"]), case("TC-003", "c_new", ["REQ-004"])], "changed": []})
    log = plan_step(made)
    assert entries(made) == {"TC-001": "a_reg", "TC-002": "b_reg", "TC-003": "d_flush", "TC-005": "c_new"}
    assert any("TC-002" in x and "left out" in x and "kept as it was" in x for x in log)
    again(made).request_change("testplan", "drop the test of b")
    planner.append({"test_cases": [PLAN[0], case("TC-003", "d_flush", ["REQ-001"]), case("TC-005", "c_new", ["REQ-004"]),
                                   case("TC-006", "ab", ["REQ-002"])], "changed": ["TC-002"]})
    log = plan_step(made)
    assert "TC-002" not in entries(made) and "TC-002 b_reg: dropped from the test plan" in log


# -- what the planner means with `changed` ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("named", ["TC-002", "TC-002 b_reg", "b_reg", "TC-2", "tc_002", "TC-002: both clocks"])
def test_however_the_planner_spells_it_the_test_case_it_names_is_changed(made, llm, planner, named):
    answer(made, "no: b runs on a slow clock, check both edges")
    planner.append({"test_cases": [{**PLAN[0], "description": "a, in other words"}, {**PLAN[1], "description": "b, on both clocks"}], "changed": [named]})
    plan_step(made)
    assert [c["description"] for c in plan_file(made)["test_cases"]] == ["a", "b, on both clocks"]


def test_a_name_in_changed_that_is_no_test_case_is_said():
    a, b = case("TC-001", "a", ["REQ-001"]), case("TC-002", "b", ["REQ-002"])
    assert named_by(["TC-001", "TC-9", "the flush"], {}, [a, b]) == ({"TC-001"}, ["TC-9", "the flush"])
    assert named_by(["TC-003"], {"TC-003": "TC-003"}, [a, b]) == (set(), [])  # (a new one it names too)
    assert named_by(["TC-003"], {"TC-003": "TC-002"}, [a, b]) == ({"TC-002"}, [])  # (its own new number for b)


def test_a_test_case_a_request_wants_left_alone_stays_when_the_planner_names_what_it_changed(made, llm, planner):
    again(made).request_change("testplan", "TC-002 also checks the flush; leave TC-001 as it is")
    planner.append({"test_cases": [{**PLAN[0], "description": "a, in other words"}, {**PLAN[1], "description": "b and the flush"}], "changed": ["TC-002"]})
    run_dv(made)
    assert written(llm) == [TC2]


def test_an_answer_that_changes_nothing_is_said(made, llm, planner):
    answer(made, "yes")
    planner.append({"test_cases": [PLAN[0], {**PLAN[1], "description": "b, in other words"}], "changed": []})
    log = plan_step(made)
    assert "the planner changed no test case for the answer(s) Q-TP1" in log and [c["description"] for c in plan_file(made)["test_cases"]] == ["a", "b"]


def test_a_scoped_change_request_for_the_plan_reaches_the_planner(made, llm, planner):
    again(made).request_change("testplan", "[testplan:TC-002] also check the flush")
    planner.append({"test_cases": [PLAN[0], {**PLAN[1], "description": "b and the flush"}], "changed": ["TC-002"]})
    run_dv(made)
    assert "- TC-002: also check the flush" in llm.calls[0].prompt and written(llm) == [TC2]


# -- what is left out of simulation -----------------------------------------------------------------------------------------------------------


def test_what_is_left_out_of_simulation_keeps_its_reason_and_hides_no_request_without_effect(tmp_path, tools_dir, llm, planner):
    eng = project(tmp_path / "p", tools_dir)
    mine = [{**PLAN[0], "req_ids": ["REQ-001"]}, PLAN[1]]
    planner.append({"test_cases": mine, "excluded": [{"req_id": "REQ-003", "reason": "wiring, seen at elaboration"}]})
    plan_step(eng)
    again(eng).request_change("testplan", "also check that b follows its input")
    planner.append({"test_cases": [mine[0], {**mine[1], "description": "b follows its input"}], "changed": [],
                    "excluded": [{"req_id": "REQ-003", "reason": "it is wiring: elaboration shows it"}]})
    log = plan_step(eng)
    assert any("changed no test case for the change request" in x for x in log)
    assert plan_file(eng)["excluded"] == [{"req_id": "REQ-003", "reason": "wiring, seen at elaboration"}]
    # a test case for it ends that, whichever of the two calls made it
    set_reqs(eng.project.root, {**REQS, "REQ-004": "c is registered"})
    planner += [{"test_cases": mine, "changed": [], "excluded": []}, {"test_cases": [*mine, case("", "c_reg", ["REQ-004", "REQ-003"])], "changed": []}]
    plan_step(eng)
    assert plan_file(eng)["excluded"] == [] and "REQ-003" in plan_file(eng)["coverage"]["covered_req_ids"]


# -- a plan made anew ----------------------------------------------------------------------------------------------------------------------------


def test_a_plan_made_anew_is_the_planner_s_and_its_prompt_promises_nothing_else(made, llm, planner):
    planner.append({"test_cases": [{**PLAN[0], "req_ids": ["REQ-001", "REQ-002", "REQ-003"], "description": "all of it"}]})
    log = plan_step(made, regenerate=True)
    (stage,) = llm.calls
    assert "`changed`" not in stage.prompt and "changed" not in stage.output_model.model_fields
    assert entries(made) == {"TC-001": "a_reg"} and "TC-002 b_reg: dropped from the test plan" in log


def test_what_stays_and_what_goes():
    a, b, c = (case(f"TC-00{i}", f"n{i}", [f"REQ-00{i}"], "d") for i in (1, 2, 3))
    assert keep_entries([a, c], [a, b], set(), []) == ([a, b, c], {"TC-002": "left out"})
    assert keep_entries([a, c], [a, b], set(), ["TC-002"]) == ([a, c], {})
    assert keep_entries([a, c], [a, b], {"REQ-002"}, []) == ([a, c], {})  # (its requirement went)
    assert keep_entries([a, c], [a, b], set()) == ([a, c], {})  # (it does not say what it changed: the plan is what it returned)
