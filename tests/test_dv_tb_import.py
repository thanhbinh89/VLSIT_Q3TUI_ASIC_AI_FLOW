"""FR-DDR-01: the dv flow's plain testbench takes a testbench imported from another Q3TUI project, with its test plan (flows/dv/plain/imported.py,
docs/spec/dv-flow.md "Importing a testbench"). Project `x` makes a testbench, project `y` imports it. Fake LLM and fake tools only."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from q3tui.core.ops import Ops
from q3tui.core.project import Project, read_json
from q3tui.flows.spec.lib import artifacts
from q3tui.pipeline.engine import Engine, EngineError
from tests.test_dv_plain import REQS, TB_TOP, calls, llm, make_engine, run_step, run_tb, spec_json, tools_dir  # noqa: F401 - fixtures
from tests.test_dv_tb_incremental import SPEC
from tests.test_dv_triage_scope import TOP_WITH_HELPER, top_change  # noqa: F401 - fixture

TC1, TC2 = "tc_001_a_reg.sv", "tc_002_b_reg.sv"
PLAN = [{"tc_id": "TC-001", "name": "a_reg", "description": "a", "req_ids": ["REQ-001", "REQ-003"]},
        {"tc_id": "TC-002", "name": "b_reg", "description": "b", "req_ids": ["REQ-002"]}]


def project(root: Path, tools_dir: Path, extra_cfg: str = "", **kw) -> Engine:
    root.mkdir(parents=True, exist_ok=True)
    make_engine(root, tools_dir, extra_cfg, **kw)
    (root / "spec" / "spec.md").write_text(SPEC)
    return Engine(Project.open(root))


def again(eng: Engine) -> Engine:
    return Engine(Project.open(eng.project.root))


def first_line(tc: dict) -> str:
    return f"// {tc['tc_id']} | {', '.join(tc['req_ids'])}"


@pytest.fixture
def source(tmp_path, tools_dir, llm):
    """Project x with its plain testbench built by the flow: two test cases, each file's first line as its plan entry says."""
    llm.vlsit_tb_plans = [[dict(c) for c in PLAN]]
    eng = project(tmp_path / "x", tools_dir)
    run_step(eng, "rtl")
    run_tb(eng)
    for c in PLAN:  # (the fake writer puts REQ-001 in every first line; the real one is told the plan entry's ids)
        f = tmp_path / "x" / "src" / "tb" / "tests" / f"tc_{c['tc_id'][3:]}_{c['name']}.sv"
        f.write_text("\n".join([first_line(c), *f.read_text().splitlines()[1:]]) + "\n")
    llm.calls.clear()
    llm.vlsit_tb_plan_calls = 0
    return tmp_path / "x"


@pytest.fixture
def target(tmp_path, tools_dir, llm, source):
    """Project y, with the same requirements and its RTL, no testbench yet."""
    eng = project(tmp_path / "y", tools_dir)
    run_step(eng, "rtl")
    llm.calls.clear()
    return eng


def tb_dir(eng: Engine) -> Path:
    return eng.project.root / "src" / "tb"


def imported(eng: Engine, source: Path, **kw) -> str:
    return Ops(eng).import_files("tb", str(source / "src" / "tb"), **kw)


def set_reqs(root: Path, reqs: dict[str, str], **kw) -> None:
    artifacts.write(Project.open(root), "structured_spec.json", spec_json(reqs=reqs, **kw), check=False)


def stages(llm) -> list[str]:
    return [c.name for c in llm.calls]


# -- the import itself (R1, R2) ---------------------------------------------------------------------------------------------------


def test_an_import_takes_the_testbench_and_the_plan_of_the_project_it_lies_in(target, source):
    text = imported(target, source)
    tb = tb_dir(target)
    assert (tb / "tb_top.sv").read_text() == (source / "src/tb/tb_top.sv").read_text()
    assert sorted(p.name for p in (tb / "tests").iterdir()) == [TC1, TC2]  # (the structure below the testbench folder is kept)
    assert not (tb / "run.sh").exists() and not (tb / "filelist.f").exists()  # (code writes those)
    rec = target.import_record("tb")
    assert "src/tb/tests/" + TC1 in rec["files"] and rec["project"] == str(source)
    assert [c["tc_id"] for c in rec["plan"]["test_cases"]] == ["TC-001", "TC-002"] and rec["plan"]["requirements"] == REQS
    assert "→ src/tb/" in text and "the tb step adopts" in text and "test_plan.json (2 test cases)" in text
    assert "run.sh" in text and "filelist.f" in text  # (named as left out)
    status = {v.name: v.status for v in target.status()}
    assert status["testplan"] == "pending" and status["tb"] in ("pending", "missing_input")


def test_the_plan_can_be_given_when_it_lies_elsewhere(target, source, tmp_path):
    shutil.move(source / "schemas" / "test_plan.json", tmp_path / "plan.json")
    (source / "q3tui.yaml").unlink()
    text = imported(target, source, plan=str(tmp_path / "plan.json"))
    assert "plan.json (2 test cases)" in text and len(target.import_record("tb")["plan"]["test_cases"]) == 2


def test_a_testbench_without_a_plan_says_what_will_happen(target, source):
    (source / "schemas" / "test_plan.json").unlink()
    text = imported(target, source)
    assert "no test plan" in text and "--plan" in text and target.import_record("tb")["plan"] is None


def test_the_plan_of_the_importing_project_is_not_taken_for_the_imported_testbench_s(target, source):
    run_tb(target)  # (y has a plan of its own)
    ref = target.project.root / "ref" / "bench" / "tb"
    shutil.copytree(source / "src" / "tb", ref)
    text = Ops(target).import_files("tb", str(ref))
    assert "no test plan" in text and target.import_record("tb")["plan"] is None


@pytest.mark.parametrize("content,why", [("{", "not JSON"), ('{"test_cases": []}', "no test cases"), ('[1, 2]', "not a test plan"),
                                         ('{"test_cases": [{"name": 3}]}', "not a test plan")])
def test_a_plan_file_that_is_none_is_refused_before_anything_is_copied(target, source, tmp_path, content, why):
    (tmp_path / "plan.json").write_text(content)
    with pytest.raises(EngineError, match=why):
        imported(target, source, plan=str(tmp_path / "plan.json"))
    assert not tb_dir(target).exists() and target.import_record("tb") is None


def test_the_options_of_a_testbench_import_are_refused_for_another_kind(target, source, tmp_path):
    (tmp_path / "plan.json").write_text("{}")
    with pytest.raises(EngineError, match="testbench"):
        Ops(target).import_files("rtl", str(source / "src" / "rtl"), plan=str(tmp_path / "plan.json"))
    with pytest.raises(EngineError, match="no such file"):
        imported(target, source, req_map=str(tmp_path / "nowhere.json"))


def test_a_plan_given_with_an_import_that_has_no_testbench_is_said_to_be_unused(target, source, tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "notes.md").write_text("# notes\n")
    text = Ops(target).import_files("all", str(tmp_path / "docs"), plan=str(source / "schemas" / "test_plan.json"))
    assert "1 spec documents" in text and "not used" in text


def test_files_that_are_no_plain_testbench_of_q3tui_are_not_taken(target, tmp_path):
    ref = tmp_path / "ref" / "sim"
    (ref / "env").mkdir(parents=True)
    (ref / "env" / "my_env.sv").write_text("class my_env extends uvm_env;\nendclass\n")
    (ref / "tb_top.sv").write_text("module tb_top;\n  initial run_test();\nendmodule\n")
    text = Ops(target).import_files("tb", str(ref))
    assert "not imported" in text and "tests/tc_" in text and not tb_dir(target).exists() and target.import_record("tb") is None


def test_a_testbench_folder_s_files_are_testbench_files_whatever_they_contain(tmp_path, source):
    """A helper with tasks only, and a tb_top with assertions and no `always`, are part of the testbench when the folder is the plain testbench's."""
    from q3tui.core import importer

    tb = source / "src" / "tb"
    (tb / "bfm.svh").write_text("task automatic wr(input int a);\nendtask\n")
    (tb / "tb_top.sv").write_text(TB_TOP.replace("  initial begin", "  a1: assert property (@(posedge clk) 1);\n  initial begin"))
    plan = importer.scan(tb)
    assert {"bfm.svh", "tb_top.sv", "tb_tests.svh", TC1} <= {f.name for f in plan.files["tb"]} and not plan.files["sva"]


def test_the_uvm_testbench_does_not_take_one_and_says_why(target, source):
    """R10 / T8."""
    target.project.save_config_values({"pipeline": {"step_options": {"tb": {"testbench": "uvm"}}}})
    eng = again(target)
    text = imported(eng, source)
    assert "not imported" in text and "UVM" in text and not tb_dir(eng).exists() and eng.import_record("tb") is None


def test_a_flow_without_a_dv_tb_step_says_which_flow_takes_a_testbench(tmp_path, source):
    from tests.fakes import use_test_flow

    (tmp_path / "z").mkdir()
    use_test_flow(tmp_path / "z")
    text = imported(Engine(Project.open(tmp_path / "z")), source)
    assert "not imported" in text and "--flow dv" in text


def test_the_folder_and_the_project_imported_from_are_denied_to_every_stage_inside_the_project(tmp_path, tools_dir, llm, source):
    """T11: a reference project inside this one — its RTL would leak into the testbench."""
    eng = project(tmp_path / "y", tools_dir)
    ref = tmp_path / "y" / "ref" / "x"
    shutil.copytree(source, ref, ignore=shutil.ignore_patterns(".q3tui", "build"))
    imported(eng, ref)
    assert set(eng.import_sources()) == {ref / "src" / "tb", ref}
    set_reqs(tmp_path / "y", {**REQS, "REQ-004": "c is registered"})
    llm.vlsit_tb_plans = [[*PLAN, {"tc_id": "", "name": "c_reg", "description": "c", "req_ids": ["REQ-004"]}]]
    run_tb(eng)
    assert stages(llm) == ["tb_plan", "tb_g1"]
    for c in llm.calls:
        assert ref in c.deny_dirs and tmp_path / "y" / "src" / "rtl" in c.deny_dirs


def test_importing_the_project_s_own_testbench_denies_nothing_the_stages_need(tmp_path, target, source, llm):
    """The folder imported from may be the project's own src/tb (a checkout without `.q3tui/`): its stages still write there."""
    imported(target, source)
    run_tb(target)
    root = tmp_path / "clone"
    shutil.copytree(target.project.root, root, ignore=shutil.ignore_patterns(".q3tui", "build"))
    eng = Engine(Project.open(root))
    Ops(eng).import_files("tb", "src/tb")
    assert eng.import_sources() == [] and eng.import_record("tb")["plan"]["test_cases"]
    assert (root / "src" / "tb" / "tb_top.sv").is_file()


# -- the commands (R2, R7, R9) ---------------------------------------------------------------------------------------------------------


def test_the_cli_command_takes_the_plan_and_the_map(target, source, tmp_path):
    from click.testing import CliRunner

    from q3tui.core.cli import main

    (tmp_path / "map.json").write_text(json.dumps({"REQ-001": "REQ-001"}))
    plan = source / "schemas" / "test_plan.json"
    res = CliRunner().invoke(main, ["-C", str(target.project.root), "import", str(source / "src" / "tb"), "--kind", "tb", "--plan", str(plan),
                                    "--req-map", str(tmp_path / "map.json")])
    assert res.exit_code == 0, res.output
    rec = read_json(target.project.root / ".q3tui" / "imports" / "tb.json")
    assert rec["plan"]["req_map"] == {"REQ-001": "REQ-001"} and "2 test cases" in res.output


def test_the_assistant_s_tool_takes_the_plan_and_the_map(target, source):
    from q3tui.llm.assistant import assistant_tools
    from tests.test_ops_assistant import Host, call

    tools = assistant_tools(Host(target))
    schema = next(t for t in tools if t.name == "import_file").input_schema
    assert {"plan", "req_map"} <= set(schema["properties"]) and set(schema["required"]) == {"kind", "path"}
    text, err = call(tools, "import_file", kind="tb", path=str(source / "src" / "tb"), plan=str(source / "schemas" / "test_plan.json"))
    assert not err and "2 test cases" in text


def test_the_tui_command_takes_the_plan_and_the_map():
    from q3tui.core.ops import import_args

    assert import_args(["ref"]) == {"path": "ref", "kind": "all"}
    assert import_args(["../x/src/tb", "tb", "--plan", "p.json", "--req-map", "m.json"]) == {
        "path": "../x/src/tb", "kind": "tb", "plan": "p.json", "req_map": "m.json"}
    for bad in ([], ["ref", "tb", "--plan"], ["ref", "tb", "--nope", "x"], ["ref", "tb", "more"]):
        with pytest.raises(EngineError, match="usage: /import"):
            import_args(bad)


# -- the test plan (R3, R7) ---------------------------------------------------------------------------------------------------------------


def plan_file(eng: Engine) -> dict:
    return read_json(eng.project.root / "schemas" / "test_plan.json")


def origins(eng: Engine) -> dict[str, str]:
    return {c["tc_id"]: c.get("origin") for c in plan_file(eng)["test_cases"]}


def log_of(eng: Engine, step: str) -> list[str]:
    """The log and warning lines of a step, filled while it runs."""
    out: list[str] = []
    eng.bus.subscribe(lambda e: out.append(e.data["message"]) if e.kind in ("log", "warning") and e.step == step else None)
    return out


def test_an_imported_plan_whose_requirements_are_known_and_covered_is_taken_without_an_llm(target, source, llm):
    """T2."""
    imported(target, source)
    eng = again(target)
    log = log_of(eng, "testplan")
    run_step(eng, "testplan")
    assert stages(llm) == []
    cases = plan_file(eng)["test_cases"]
    assert [(c["tc_id"], c["name"], c["req_ids"], c["description"]) for c in cases] == [
        ("TC-001", "a_reg", ["REQ-001", "REQ-003"], "a"), ("TC-002", "b_reg", ["REQ-002"], "b")]
    assert origins(eng) == {"TC-001": "imported-kept", "TC-002": "imported-kept"}
    assert any("2 imported test case(s): 2 kept" in x for x in log)
    meta = eng.state.step_meta["testplan"]["plan"]
    assert meta["hash"] and meta["snapshot"]["reqs"].keys() == REQS.keys()
    # taken once: the next run is up to date, and a requirement that changes afterwards is an update as ever
    eng = again(eng)
    assert eng.evaluate(eng.by_name["testplan"]).status == "done"
    set_reqs(eng.project.root, {**REQS, "REQ-002": "b is registered twice"})
    run_step(again(eng), "testplan")
    assert stages(llm) == ["tb_plan"] and "REQ-002 changed: b is registered twice (was: b is registered)" in llm.calls[0].prompt


def test_an_unknown_requirement_is_dropped_and_an_uncovered_one_is_the_only_thing_asked_for(target, source, llm):
    """T3."""
    set_reqs(target.project.root, {k: v for k, v in REQS.items() if k != "REQ-003"} | {"REQ-004": "c is registered"})
    llm.vlsit_tb_plans = [[{**PLAN[0], "req_ids": ["REQ-001"]}, PLAN[1], {"tc_id": "", "name": "c_reg", "description": "c", "req_ids": ["REQ-004"]}]]
    imported(target, source)
    eng = again(target)
    log = log_of(eng, "testplan")
    run_step(eng, "testplan")
    assert stages(llm) == ["tb_plan"]
    prompt = llm.calls[0].prompt
    assert "## Chưa có TC cover" in prompt and prompt.split("## Chưa có TC cover")[1].strip().splitlines()[1] == "- REQ-004"
    assert "Đầu vào đã thay đổi" not in prompt  # (nothing of the imported plan is asked again)
    cases = {c["tc_id"]: c for c in plan_file(eng)["test_cases"]}
    assert cases["TC-001"]["req_ids"] == ["REQ-001"] and cases["TC-003"]["name"] == "c_reg"  # (a new id after the highest)
    assert origins(eng) == {"TC-001": "imported-changed", "TC-002": "imported-kept", "TC-003": "new"}
    assert "REQ-003" in cases["TC-001"]["origin_note"]
    assert any("TC-001" in x and "REQ-003" in x and "dropped" in x for x in log)
    assert any("2 imported test case(s): 1 kept, 1 changed" in x and "1 new (TC-003)" in x for x in log)


def test_the_requirements_left_out_of_simulation_stay_left_out(target, source, llm):
    plan = source / "schemas" / "test_plan.json"
    data = read_json(plan)
    data["test_cases"][1]["req_ids"], data["excluded"] = ["REQ-001"], [{"req_id": "REQ-002", "reason": "a lint rule"}, {"req_id": "REQ-099", "reason": "x"}]
    plan.write_text(json.dumps(data))
    imported(target, source)
    run_step(again(target), "testplan")
    assert stages(llm) == [] and plan_file(target)["excluded"] == [{"req_id": "REQ-002", "reason": "a lint rule"}]


def test_requirements_numbered_otherwise_are_matched_by_their_text(target, source, llm):
    """The same spec parsed again: the same requirements under other ids. An id that means something else here is not taken for the old one."""
    set_reqs(target.project.root, {"REQ-001": "b is registered", "REQ-002": "a  is\nregistered.", "REQ-003": "top ties them"})
    text = imported(target, source)
    assert "REQ-001 → REQ-002" in text and "REQ-002 → REQ-001" in text
    eng = again(target)
    log = log_of(eng, "testplan")
    run_step(eng, "testplan")
    assert stages(llm) == []
    assert [c["req_ids"] for c in plan_file(eng)["test_cases"]] == [["REQ-002", "REQ-003"], ["REQ-001"]]
    assert origins(eng) == {"TC-001": "imported-kept", "TC-002": "imported-kept"}
    assert any("REQ-001 → REQ-002" in x for x in log)


def test_a_requirement_with_another_text_here_goes_to_the_planner_as_a_change(target, source, llm):
    """What the current spec changes is planned again: an update of the imported plan with the changed requirement only."""
    set_reqs(target.project.root, {**REQS, "REQ-002": "b is registered, and cleared by the flush"})
    text = imported(target, source)
    assert "another text here: REQ-002" in text
    run_step(again(target), "testplan")
    assert stages(llm) == ["tb_plan"]
    prompt = llm.calls[0].prompt
    assert "REQ-002 changed: b is registered, and cleared by the flush (was: b is registered)" in prompt and "REQ-001 changed" not in prompt
    assert "- TC-002 b_reg → REQ-002: b" in prompt  # (the imported plan is the plan to update)
    assert origins(target) == {"TC-001": "imported-kept", "TC-002": "imported-changed"}


def test_a_req_map_says_which_requirement_is_which_whatever_its_wording(target, source, llm, tmp_path):
    """R7 / T9, the plan."""
    set_reqs(target.project.root, {"REQ-010": "the A input is captured", "REQ-011": "the B input is captured", "REQ-012": "both are tied in the top"})
    (tmp_path / "map.json").write_text(json.dumps({"REQ-001": "REQ-010", "REQ-002": "REQ-011", "REQ-003": "REQ-012"}))
    text = imported(target, source, req_map=str(tmp_path / "map.json"))
    assert "REQ-001 → REQ-010" in text
    run_step(again(target), "testplan")
    assert stages(llm) == [] and [c["req_ids"] for c in plan_file(target)["test_cases"]] == [["REQ-010", "REQ-012"], ["REQ-011"]]
    assert origins(target) == {"TC-001": "imported-kept", "TC-002": "imported-kept"}


@pytest.mark.parametrize("content", ["[]", "{}", '{"REQ-001": 3}', "nope"])
def test_a_req_map_that_is_none_is_refused(target, source, tmp_path, content):
    (tmp_path / "map.json").write_text(content)
    with pytest.raises(EngineError, match="REQ map|not JSON"):
        imported(target, source, req_map=str(tmp_path / "map.json"))
    assert not tb_dir(target).exists()


def test_without_the_source_project_s_requirements_the_ids_are_taken_as_they_are_with_a_warning(target, source, llm):
    (source / "schemas" / "structured_spec.json").unlink()
    text = imported(target, source)
    assert "cannot be compared" in text
    eng = again(target)
    log = log_of(eng, "testplan")
    run_step(eng, "testplan")
    assert stages(llm) == [] and any("cannot be compared" in x for x in log)


def test_before_the_requirements_are_parsed_the_summary_says_how_to_keep_the_ids(tmp_path, tools_dir, source):
    eng = project(tmp_path / "y", tools_dir)
    (tmp_path / "y" / "schemas" / "structured_spec.json").unlink()
    text = imported(eng, source)
    assert "structured_spec.json" in text and "--req-map" in text


def test_a_change_request_for_the_plan_updates_the_imported_one(target, source, llm):
    imported(target, source)
    eng = again(target)
    eng.request_change("testplan", "also test the reset")
    run_step(eng, "testplan")
    assert stages(llm) == ["tb_plan"] and "also test the reset" in llm.calls[0].prompt and "- TC-002 b_reg" in llm.calls[0].prompt


def test_a_plan_made_anew_leaves_the_imported_one_aside(target, source, llm):
    imported(target, source)
    run_step(again(target), "testplan", regenerate=True)
    assert stages(llm) == ["tb_plan"] and "Test plan hiện tại" not in llm.calls[0].prompt and set(origins(target).values()) == {None}
    eng = again(target)
    run_step(eng, "testplan")
    assert stages(llm) == ["tb_plan"]  # (and it is not taken on the next run either)
    assert eng.by_name["tb"].missing_input(eng) is None


def test_the_same_plan_imported_again_keeps_the_plan_of_this_project(target, source, llm):
    """T7, the plan: only a plan that is another one replaces what this project made of the last one."""
    set_reqs(target.project.root, {**REQS, "REQ-004": "c is registered"})
    llm.vlsit_tb_plans = [[*PLAN, {"tc_id": "", "name": "c_reg", "description": "c", "req_ids": ["REQ-004"]}]]
    imported(target, source)
    run_step(again(target), "testplan")
    assert stages(llm) == ["tb_plan"]
    imported(again(target), source)
    run_step(again(target), "testplan")
    assert stages(llm) == ["tb_plan"] and len(plan_file(target)["test_cases"]) == 3
    data = read_json(source / "schemas" / "test_plan.json")
    data["test_cases"][1]["description"] = "b, out of reset too"
    (source / "schemas" / "test_plan.json").write_text(json.dumps(data))
    imported(again(target), source)
    run_step(again(target), "testplan")
    assert stages(llm) == ["tb_plan", "tb_plan"]  # (the imported plan again, so REQ-004 is asked for again)
    assert "- TC-002 b_reg → REQ-002: b, out of reset too" in llm.calls[1].prompt and "c_reg" not in llm.calls[1].prompt


def test_tb_waits_until_the_imported_plan_is_taken(target, source, llm):
    run_tb(target)  # (y has a testbench and a plan of its own)
    imported(target, source)
    eng = again(target)
    assert "testplan" in eng.by_name["tb"].missing_input(eng)
    run_step(eng, "testplan")
    assert eng.by_name["tb"].missing_input(eng) is None


# -- the files (R4, R5) -------------------------------------------------------------------------------------------------------------------


def run_dv(eng: Engine) -> list[str]:
    """testplan and tb in a process of their own; the log of tb."""
    eng = again(eng)
    log = log_of(eng, "tb")
    run_tb(eng)
    return log


def selected(eng: Engine) -> dict[str, dict]:
    return {c["tc_id"]: c for c in read_json(eng.project.root / "schemas" / "selected_testplan.json")["test_cases"]}


def written(llm) -> list[str]:
    return sorted(f.name for c in llm.calls if c.name.startswith("tb_g") for f in c.write_files)


def test_every_valid_imported_file_is_adopted_without_an_llm_and_the_next_run_is_up_to_date(target, source, llm):
    """T4."""
    imported(target, source)
    log = run_dv(target)
    assert stages(llm) == []
    tb = tb_dir(target)
    for f in ("tb_top.sv", f"tests/{TC1}", f"tests/{TC2}"):
        assert (tb / f).read_text() == (source / "src" / "tb" / f).read_text()
    assert (tb / "run.sh").is_file() and "src/rtl/leaf_a.sv" in (tb / "filelist.f").read_text()  # (code writes the framework files again)
    assert "tb_top.sv: imported — checked and kept" in log and "TC-001, TC-002: imported — checked and kept" in log
    eng = again(target)
    meta = eng.state.step_meta["tb"]
    assert set(meta["tc_inputs"]) == {"TC-001", "TC-002"} and meta["top_inputs"]["top"] == "top"
    assert {t: c["origin"] for t, c in selected(eng).items()} == {"TC-001": "imported-kept", "TC-002": "imported-kept"}
    assert read_json(eng.project.root / "schemas" / "selected_testplan.json")["compile_check"]["status"] == "pass"
    assert eng.evaluate(eng.by_name["tb"]).status == "done"
    log = run_dv(eng)
    assert stages(llm) == [] and "test cases: 0 to write, 2 kept" in log and not [x for x in log if "imported —" in x]


@pytest.mark.parametrize("break_it,why", [
    (lambda t: t.replace("  `TC_CHECK(1'b1, \"ok\")\n", ""), "no `TC_CHECK"),
    (lambda t: t.replace("| REQ-002", "| REQ-001"), "its first line names REQ-001, its test plan entry REQ-002"),
    (lambda t: "// a comment\n" + t, "the first line must be"),
    (lambda t: t.replace("task automatic tc_002_b_reg", "task automatic other"), "must define `task automatic tc_002_b_reg"),
])
def test_an_imported_file_that_fails_a_check_is_written_with_the_reason(target, source, llm, break_it, why):
    """T5."""
    f = source / "src" / "tb" / "tests" / TC2
    f.write_text(break_it(f.read_text()))
    imported(target, source)
    log = run_dv(target)
    assert stages(llm) == ["tb_g1"] and written(llm) == [TC2]
    assert any(x.startswith("TC-002: imported, does not pass the checks: ") and why in x for x in log)
    assert why in llm.calls[0].prompt  # (the writer is told what is wrong with the file it finds)
    assert "TC-001: imported — checked and kept" in log
    assert {t: c["origin"] for t, c in selected(target).items()} == {"TC-001": "imported-kept", "TC-002": "written"}


def test_an_imported_tb_top_that_breaks_the_framework_contract_is_written(target, source, llm):
    top = source / "src" / "tb" / "tb_top.sv"
    top.write_text(top.read_text().replace("    $finish;\n", ""))
    imported(target, source)
    log = run_dv(target)
    assert stages(llm)[0] == "tb_top" and any(x.startswith("writing tb_top.sv (imported, does not pass the checks: ") and "$finish" in x for x in log)


def test_after_the_adoption_a_changed_requirement_writes_its_test_cases_only(target, source, llm):
    """T6: everything goes on as if Q3TUI had written the files here."""
    imported(target, source)
    run_dv(target)
    set_reqs(target.project.root, {**REQS, "REQ-002": "b is registered, also out of reset"})
    log = run_dv(target)
    assert stages(llm) == ["tb_plan", "tb_g1"] and written(llm) == [TC2] and "TC-002: REQ-002 changed" in log
    assert {t: c["origin"] for t, c in selected(target).items()} == {"TC-001": "imported-kept", "TC-002": "written"}


def test_after_the_adoption_a_scoped_change_request_and_a_changed_declaration_go_where_they_go(target, source, llm, top_change):
    """T6."""
    (source / "src" / "tb" / "tb_top.sv").write_text(TOP_WITH_HELPER)
    f = source / "src" / "tb" / "tests" / TC1
    f.write_text(f.read_text().replace("endtask", "  helper();\nendtask"))
    imported(target, source)
    run_dv(target)
    assert stages(llm) == []
    eng = again(target)
    eng.request_change("tb", "[tb:TC-002] also check the reset value")
    run_dv(eng)
    assert stages(llm) == ["tb_g1"] and written(llm) == [TC2]
    llm.calls.clear()
    top_change["edit"] = lambda t: t.replace("task automatic helper();", "task automatic helper(input int n);")
    eng = again(target)
    eng.request_change("tb", "[tb:top] helper takes a count")
    log = run_dv(eng)
    assert stages(llm) == ["tb_top_change", "tb_g1"] and written(llm) == [TC1]
    assert "TC-001: uses `helper`, whose declaration in tb_top.sv changed or went" in log


def test_what_this_project_s_spec_changes_is_written_and_the_rest_is_adopted(target, source, llm):
    """A requirement with another text here: the test cases on it were made for the old one."""
    set_reqs(target.project.root, {**REQS, "REQ-002": "b is registered, and cleared by the flush"})
    imported(target, source)
    log = run_dv(target)
    assert stages(llm) == ["tb_plan", "tb_g1"] and written(llm) == [TC2]
    assert any(x.startswith("TC-002: imported; REQ-002 changed") for x in log) and "TC-001: imported — checked and kept" in log


def test_tb_top_follows_the_spec_sections_that_changed_in_a_small_session(target, source, llm, top_change):
    """tb_top.sv was built from the interface sections of the source project's spec: what changed in them goes to a session on the file."""
    spec = target.project.root / "spec" / "spec.md"
    spec.write_text(SPEC.replace("| i_a  | in  | 8     |", "| i_a  | in  | 16    |"))
    imported(target, source)
    log = run_dv(target)
    assert stages(llm) == ["tb_top_change"]
    assert any(x.startswith("updating tb_top.sv: imported; spec section «spec/spec.md § External Interfaces and Ports / Port list» changed") for x in log)
    # the same spec under another file name is the same spec
    llm.calls.clear()
    spec.unlink()
    (target.project.root / "spec" / "my_block.md").write_text(SPEC)
    imported(again(target), source)
    run_dv(target)
    assert stages(llm) == []


def test_another_configuration_goes_to_tb_top_and_the_test_cases_are_kept_with_a_warning(target, source, llm, top_change):
    from tests.test_dv_plain import config_json

    artifacts.write(target.project, "final_config.json", config_json(PR_W=16), check=False)
    imported(target, source)
    log = run_dv(target)
    assert stages(llm) == ["tb_top_change"] and "parameter PR_W = 16 (was 8)" in llm.calls[0].prompt
    assert any("PR_W = 16 (was 8)" in x and "its test cases are kept" in x for x in log)


def test_another_top_module_is_a_small_session_on_the_imported_tb_top(target, source, llm, top_change):
    spec = spec_json()
    spec["metadata"]["top_module"] = "m_new_top"
    artifacts.write(target.project, "structured_spec.json", spec, check=False)
    imported(target, source)
    run_dv(target)
    assert stages(llm) == ["tb_top_change"] and "`m_new_top` (was `top`)" in llm.calls[0].prompt


def test_the_first_lines_get_this_project_s_requirement_ids(target, source, llm, tmp_path):
    """R7 / T9, the files: by code, the first line only."""
    set_reqs(target.project.root, {"REQ-010": "the A input is captured", "REQ-011": "the B input is captured", "REQ-012": "both are tied in the top"})
    (tmp_path / "map.json").write_text(json.dumps({"REQ-001": "REQ-010", "REQ-002": "REQ-011", "REQ-003": "REQ-012"}))
    f = source / "src" / "tb" / "tests" / TC2
    f.write_text(f.read_text().replace("endtask", "  // REQ-002 in the text\nendtask"))
    imported(target, source, req_map=str(tmp_path / "map.json"))
    log = run_dv(target)
    assert stages(llm) == []
    tests = tb_dir(target) / "tests"
    assert (tests / TC1).read_text().splitlines()[0] == "// TC-001 | REQ-010, REQ-012"
    text = (tests / TC2).read_text()
    assert text.splitlines()[0] == "// TC-002 | REQ-011" and "// REQ-002 in the text" in text
    assert any("first line" in x and "REQ-001 → REQ-010" in x for x in log)
    assert {t: c["origin"] for t, c in selected(target).items()} == {"TC-001": "imported-kept", "TC-002": "imported-kept"}
    assert run_dv(target) and stages(llm) == []  # (up to date)


def test_a_first_line_that_names_the_same_requirements_stays_as_it_is(target, source, llm):
    f = source / "src" / "tb" / "tests" / TC1
    f.write_text(f.read_text().replace("| REQ-001, REQ-003", "| REQ-003: the top; REQ-001: a"))
    imported(target, source)
    log = run_dv(target)
    assert stages(llm) == [] and (tb_dir(target) / "tests" / TC1).read_text() == f.read_text()
    assert not any("first line" in x for x in log)


def test_a_requirement_that_is_not_here_goes_from_the_first_line_and_the_file_stays(target, source, llm):
    """The FR's example: a test case whose REQ id was dropped is kept."""
    set_reqs(target.project.root, {k: v for k, v in REQS.items() if k != "REQ-003"})
    imported(target, source)
    run_dv(target)
    assert stages(llm) == [] and (tb_dir(target) / "tests" / TC1).read_text().splitlines()[0] == "// TC-001 | REQ-001"


def test_a_test_case_the_planner_changed_is_written(target, source, llm):
    set_reqs(target.project.root, {**REQS, "REQ-004": "c is registered"})
    llm.vlsit_tb_plans = [[PLAN[0], {**PLAN[1], "req_ids": ["REQ-002", "REQ-004"]}]]
    imported(target, source)
    log = run_dv(target)
    assert stages(llm) == ["tb_plan", "tb_g1"] and written(llm) == [TC2]
    assert "TC-002: imported; its test plan entry changed" in log


def test_a_compile_error_in_an_adopted_file_goes_to_a_small_fix_session(target, source, llm):
    """R5."""
    f = source / "src" / "tb" / "tests" / TC2
    f.write_text(f.read_text().replace("endtask", "  SYNTAX_ERR\nendtask"))
    imported(target, source)
    log = run_dv(target)
    assert stages(llm) == ["tb_fix_tc_002_b_reg"] and "TC-001, TC-002: imported — checked and kept" in log
    assert selected(target)["TC-002"]["origin"] == "written" and selected(target)["TC-002"]["compile_status"] == "pass"


def test_importing_again_replaces_the_files_and_adopts_them_again(target, source, llm):
    """T7: what the import before brought and this one does not goes, backed up."""
    (source / "src" / "tb" / "bfm.svh").write_text("// helpers\n")
    imported(target, source)
    run_dv(target)
    (source / "src" / "tb" / "bfm.svh").unlink()
    f = source / "src" / "tb" / "tests" / TC1
    f.write_text(f.read_text().replace('"ok"', '"a is registered"'))
    eng = again(target)
    imported(eng, source)
    assert eng.evaluate(eng.by_name["tb"]).status in ("pending", "missing_input")
    log = run_dv(target)
    tb = tb_dir(target)
    assert stages(llm) == [] and "TC-001, TC-002: imported — checked and kept" in log
    assert '"a is registered"' in (tb / "tests" / TC1).read_text() and not (tb / "bfm.svh").exists()
    backups = [p for p in (target.project.root / ".q3tui" / "bkp").rglob("*") if p.is_file()]
    assert {"bfm.svh", TC1} <= {p.name for p in backups}


def test_an_adopted_testbench_opens_the_review_of_the_one_before(target, source, llm):
    run_dv(target)
    eng = again(target)
    eng.approve("tb")
    imported(eng, source)
    run_dv(eng)
    eng = again(eng)
    assert eng.state.gates["tb"].status == "open"
    eng.approve("tb")
    run_dv(eng)  # (nothing changed: the approval stays)
    assert again(eng).state.gates["tb"].status == "approved"


def test_the_project_s_own_testbench_is_adopted_again_in_a_checkout_without_its_records(target, source, llm, tmp_path):
    """`.q3tui/` is not under version control: without its records every file would be written again."""
    imported(target, source)
    run_dv(target)
    root = tmp_path / "clone"
    shutil.copytree(target.project.root, root, ignore=shutil.ignore_patterns(".q3tui", "build"))
    eng = Engine(Project.open(root))
    Ops(eng).import_files("tb", "src/tb")
    log = run_dv(eng)
    assert stages(llm) == [] and "TC-001, TC-002: imported — checked and kept" in log


# -- compile defines (R8) ------------------------------------------------------------------------------------------------------------------


def with_defines(eng: Engine, defines: dict) -> Engine:
    eng.project.save_config_values({"pipeline": {"step_options": {"tb": {"defines": defines}}}})
    return again(eng)


def test_the_defines_reach_the_compile_and_a_change_compiles_again_without_an_llm(target, source, llm):
    """T10."""
    imported(target, source)
    eng = with_defines(target, {"TB_W": "${PR_W}", "FAST": None, "MODE": 3})
    run_dv(eng)
    want = ["+define+TB_W=8", "+define+FAST", "+define+MODE=3"]
    for f in (tb_dir(eng) / "filelist.f", eng.project.root / "build" / "sim" / "tb" / "filelist_tb_abs.f"):
        lines = f.read_text().splitlines()
        assert [x for x in lines if x.startswith("+define+")] == want
        assert lines.index(want[-1]) < min(i for i, x in enumerate(lines) if x.endswith(".sv"))  # (before the sources they apply to)
    info = read_json(eng.project.root / "schemas" / "selected_testplan.json")["compile_check"]
    assert info["defines"] == {"TB_W": "8", "FAST": "", "MODE": "3"} and stages(llm) == []
    eng = with_defines(eng, {"MODE": 4})
    assert eng.evaluate(eng.by_name["tb"]).status == "stale"
    run_dv(eng)
    assert "+define+MODE=4" in (tb_dir(eng) / "filelist.f").read_text() and stages(llm) == []
    # `simulate` compiles with them too when it has to compile
    (eng.project.root / "src" / "rtl" / "leaf_a.sv").open("a").write("// changed\n")
    (tb_dir(eng) / "filelist.f").write_text("")
    run_step(again(eng), "simulate")
    assert "+define+MODE=4" in (tb_dir(eng) / "filelist.f").read_text()


@pytest.mark.parametrize("defines,why", [({"TB_W": "${PR_NOPE}"}, "PR_NOPE"), ({"2W": 1}, "2W"), ({"A": "1 2"}, "A"), (["A"], "defines")])
def test_a_define_that_cannot_be_is_said(target, source, defines, why):
    from q3tui.pipeline.base import StepFailed

    imported(target, source)
    eng = with_defines(target, defines)
    with pytest.raises(StepFailed, match="defines") as exc:
        run_tb(eng)
    assert why in str(exc.value)


def test_a_parameter_the_testbench_takes_by_a_define_is_no_reason_to_change_tb_top(target, source, llm):
    from tests.test_dv_plain import config_json

    artifacts.write(target.project, "final_config.json", config_json(PR_W=16), check=False)
    imported(target, source)
    log = run_dv(with_defines(target, {"TB_W": "${PR_W}"}))
    assert stages(llm) == [] and "+define+TB_W=16" in (tb_dir(target) / "filelist.f").read_text()
    assert not any("another configuration" in x for x in log)


# -- the black box (R6) -----------------------------------------------------------------------------------------------------------------------

DUT = TB_TOP.replace("  initial begin", "  top #(.PR_W(8)) u_dut (.i_clk_core(clk), .i_a(bus.a), .o_y(y));\n  initial begin")


def test_what_looks_into_the_dut_past_its_ports():
    from q3tui.flows.dv.plain import gen as tb_gen

    text = ("task automatic tc_001_x();\n  // u_dut.u_leaf.old\n  `TC_CHECK(u_dut.u_leaf.cnt_q[3] == 0, \"u_dut.in_a_string\")\n"
            "  `TC_CHECK(u_dut.o_y == u_dut.PR_W, \"ports and parameters\")\n  force u_dut.state_q = 1;\n"
            "`define W(p) $bits(u_dut.p)\n  x = u_dut.a;\nendtask\n")
    refs = tb_gen.dut_references({"tb_top.sv": DUT, "t.sv": text}, "top")
    assert [(r["file"], r["line"], r["ref"]) for r in refs] == [
        ("t.sv", 3, "u_dut.u_leaf.cnt_q[3]"), ("t.sv", 5, "u_dut.state_q"), ("t.sv", 7, "u_dut.a")]  # (`a` is a signal of the testbench, not a port)
    star = DUT.replace(".i_clk_core(clk), .i_a(bus.a), .o_y(y)", ".*")  # (the ports are not named: only what is below an instance is sure)
    assert [r["ref"] for r in tb_gen.dut_references({"tb_top.sv": star, "t.sv": text}, "top")] == ["u_dut.u_leaf.cnt_q[3]"]
    assert tb_gen.dut_references({"tb_top.sv": TB_TOP, "t.sv": text}, "top") == [] == tb_gen.dut_references({"tb_top.sv": DUT, "t.sv": text}, None)


def test_references_into_the_dut_of_an_imported_testbench_are_reported(target, source, llm):
    (source / "src" / "tb" / "tb_top.sv").write_text(DUT)
    f = source / "src" / "tb" / "tests" / TC1
    f.write_text(f.read_text().replace("endtask", "  `TC_CHECK(u_dut.u_leaf_a.reg_q == 0, \"x\")\nendtask"))
    imported(target, source)
    log = run_dv(target)
    refs = read_json(target.project.root / "schemas" / "selected_testplan.json")["dut_references"]
    assert [(r["file"], r["ref"]) for r in refs] == [(f"src/tb/tests/{TC1}", "u_dut.u_leaf_a.reg_q")]
    assert any("u_dut.u_leaf_a.reg_q" in x and "black box" in x for x in log)
    run_step(again(target), "simulate")
    report = (target.project.root / "reports" / "dv_test_results.md").read_text()
    assert "u_dut.u_leaf_a.reg_q" in report and TC1 in report


# -- the reports (R9) --------------------------------------------------------------------------------------------------------------------------


def test_the_results_say_where_each_test_case_comes_from(target, source, llm):
    set_reqs(target.project.root, {**REQS, "REQ-002": "b is registered twice", "REQ-004": "c is registered"})
    llm.vlsit_tb_plans = [[*PLAN, {"tc_id": "", "name": "c_reg", "description": "c", "req_ids": ["REQ-004"]}]]
    imported(target, source)
    run_dv(target)
    run_step(again(target), "simulate")
    report = (target.project.root / "reports" / "dv_test_results.md").read_text()
    rows = {r.split(" | ")[0].strip("| "): r.split(" | ") for r in report.splitlines() if r.startswith("| TC-")}
    assert "| Test | Name | Requirements | Origin | Status | Note |" in report
    assert {t: r[3] for t, r in rows.items()} == {"TC-001": "imported-kept", "TC-002": "written", "TC-003": "new"}


def test_a_project_without_an_import_has_the_reports_as_before(target, llm):
    run_tb(target)
    run_step(target, "simulate")
    root = target.project.root
    assert "Origin" not in (root / "reports" / "dv_test_results.md").read_text()
    assert "origin" not in (root / "schemas" / "test_plan.json").read_text() + (root / "schemas" / "selected_testplan.json").read_text()
    assert "import" not in plan_file(target)


async def test_the_panels_show_where_the_test_cases_come_from(tmp_path):
    from tests.test_dv_panels import _rows, _tabs

    from q3tui.tui.app import Q3TUIApp

    (tmp_path / "q3tui.yaml").write_text("pipeline: {flow: dv}\n")
    (tmp_path / "schemas").mkdir()
    case = {"tc_id": "TC-001", "name": "a_reg", "description": "a", "req_ids": ["REQ-001"], "selected": True}
    (tmp_path / "schemas" / "test_plan.json").write_text(json.dumps({"test_cases": [
        {**case, "origin": "imported-changed", "origin_note": "REQ-009: no requirement here, dropped"}, {**case, "tc_id": "TC-002", "origin": "new"}]}))
    (tmp_path / "schemas" / "selected_testplan.json").write_text(json.dumps({"test_cases": [
        {**case, "origin": "imported-kept", "compile_status": "pass", "file": "src/tb/tests/tc_001_a_reg.sv"}, {**case, "tc_id": "TC-002", "compile_status": "pass"}]}))
    app = Q3TUIApp(Project.open(tmp_path))
    async with app.run_test(size=(170, 50)) as pilot:
        await pilot.pause()
        plan = _tabs(app, "testplan")["tests"]
        await pilot.pause()
        assert [_rows(plan)[t][2] for t in ("TC-001", "TC-002")] == ["imported-changed", "new"]
        assert "REQ-009: no requirement here" in plan.tab.detail(app, "TC-001")
        cases = _tabs(app, "tb")["cases"]
        await pilot.pause()
        assert [_rows(cases)[t][5] for t in ("TC-001", "TC-002")] == ["imported-kept", "–"]


# -- corners --------------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("line,ids,want", [
    ("REQ-001, REQ-003 [A1]", {"REQ-001": "REQ-010", "REQ-003": "REQ-012"}, "REQ-010, REQ-012 [A1]"),
    ("REQ-001, REQ-003 [A1]", {"REQ-001": "REQ-010", "REQ-003": None}, "REQ-010 [A1]"),
    ("REQ-001", {"REQ-001": None}, ""),
    ("REQ-001: the reset", {"REQ-001": None}, ""),
    # (the writers often say what each requirement is)
    ("REQ-001: the reset; REQ-003: wraps", {"REQ-001": "REQ-003", "REQ-003": "REQ-001"}, "REQ-003: the reset; REQ-001: wraps"),
    ("REQ-001: the reset; REQ-003: wraps", {"REQ-001": None, "REQ-003": "REQ-012"}, "REQ-012: wraps"),
    ("REQ-001: the reset; REQ-003: wraps", {"REQ-001": "REQ-010", "REQ-003": None}, "REQ-010: the reset"),
])
def test_a_first_line_keeps_what_it_says_besides_its_requirement_ids(line, ids, want):
    from q3tui.flows.dv.plain import imported as tb_imp

    body = "\ntask automatic tc_001_a_reg();\n"
    assert tb_imp.first_line_ids(f"// TC-001 | {line}{body}") == list(ids)
    assert tb_imp.with_first_line(f"// TC-001 | {line}{body}", ids) == f"// TC-001 | {want}{body}"
    assert tb_imp.first_line_ids("module x;\n") is None


def test_matching_requirements_never_takes_one_for_two():
    from q3tui.flows.dv.plain import imported as tb_imp

    theirs = {"REQ-001": "a", "REQ-002": "b", "REQ-003": "c"}
    # REQ-002 here is their REQ-001: their REQ-002 is not REQ-002 here, whatever it was
    assert tb_imp.match(theirs, {"REQ-001": "x", "REQ-002": "a"}, {}, ["REQ-001", "REQ-002"]) == ({"REQ-001": "REQ-002", "REQ-002": None}, [])
    # the map decides first, also for a swap; an id it sends nowhere is none here
    assert tb_imp.match(theirs, {"REQ-001": "p", "REQ-002": "q"}, {"REQ-001": "REQ-002", "REQ-002": "REQ-001", "REQ-003": "REQ-009"}, list(theirs)) == (
        {"REQ-001": "REQ-002", "REQ-002": "REQ-001", "REQ-003": None}, [])
    # an id the plan names that its own project's requirements do not have: nothing says it is the one here
    assert tb_imp.match(theirs, {"REQ-007": "g"}, {}, ["REQ-007"]) == ({"REQ-007": None}, [])
    assert tb_imp.match(None, {"REQ-007": "g"}, {}, ["REQ-007"]) == ({"REQ-007": "REQ-007"}, [])


def test_a_changed_requirement_no_test_case_checks_asks_for_nothing(target, source, llm):
    set_reqs(source, {**REQS, "REQ-009": "the port names are fixed"}, hints={"REQ-009": "static"})
    set_reqs(target.project.root, {**REQS, "REQ-009": "the port names are fixed, with a prefix"}, hints={"REQ-009": "static"})
    imported(target, source)
    run_dv(target)
    assert stages(llm) == [] and origins(target) == {"TC-001": "imported-kept", "TC-002": "imported-kept"}


def test_a_requirement_left_out_for_another_text_is_asked_for_again(target, source, llm):
    plan = source / "schemas" / "test_plan.json"
    data = read_json(plan)
    data["test_cases"][1]["req_ids"], data["excluded"] = ["REQ-001"], [{"req_id": "REQ-002", "reason": "a lint rule"}]
    plan.write_text(json.dumps(data))
    set_reqs(target.project.root, {**REQS, "REQ-002": "b is registered one cycle later"})
    imported(target, source)
    run_step(again(target), "testplan")
    assert stages(llm) == ["tb_plan"] and "- REQ-002" in llm.calls[0].prompt.split("## Chưa có TC cover")[1]


def test_a_testbench_made_anew_after_an_import_is_not_told_to_keep_the_imported_files(target, source, llm):
    imported(target, source)
    run_step(again(target), "testplan")
    run_step(again(target), "tb", regenerate=True)
    assert stages(llm) == ["tb_top", "tb_g1"] and "import" not in llm.calls[1].prompt
    assert {c["origin"] for c in selected(target).values()} == {"written"}


def test_a_testbench_imported_without_a_plan_is_checked_against_the_plan_made_here(target, source, llm):
    (source / "schemas" / "test_plan.json").unlink()
    imported(target, source)
    log = run_dv(target)
    assert stages(llm) == ["tb_plan"] and "TC-001, TC-002: imported — checked and kept" in log  # (the planner made the same two here)
    assert origins(target) == {"TC-001": None, "TC-002": None}


def test_a_stage_that_fails_after_an_import_leaves_the_plan_to_be_taken_by_the_next_run(target, source, llm, monkeypatch):
    from q3tui.llm import runtime

    set_reqs(target.project.root, {**REQS, "REQ-004": "c is registered"})
    llm.vlsit_tb_plans = [[*PLAN, {"tc_id": "", "name": "c_reg", "description": "c", "req_ids": ["REQ-004"]}]]
    imported(target, source)

    async def down(stage, cfg, emit):
        raise runtime.StageError("no connection")

    monkeypatch.setattr(runtime, "run_stage", down)
    with pytest.raises(runtime.StageError):
        run_step(again(target), "testplan")
    monkeypatch.setattr(runtime, "run_stage", llm)
    run_step(again(target), "testplan")
    assert stages(llm) == ["tb_plan"] and "Đầu vào đã thay đổi" not in llm.calls[0].prompt
    assert origins(target) == {"TC-001": "imported-kept", "TC-002": "imported-kept", "TC-003": "new"}


# -- a planner that words everything anew (seen with real models: one changed requirement, every description reworded) ------------------------


def test_test_cases_the_planner_only_words_anew_stay_as_they_were(target, source, llm):
    set_reqs(target.project.root, {**REQS, "REQ-002": "b is registered, and cleared by the flush", "REQ-004": "c is registered"})
    new = {"tc_id": "", "name": "c_reg", "description": "c", "req_ids": ["REQ-004"]}
    llm.vlsit_tb_plans = [[{**PLAN[0], "description": "a, in other words"}, {**PLAN[1], "description": "b, and the flush"}],
                          [{**PLAN[0], "description": "a, in other words again"}, {**PLAN[1], "description": "b and the flush, again"}, new]]
    imported(target, source)
    eng = again(target)
    log = log_of(eng, "testplan")
    run_tb(eng)
    assert stages(llm)[:2] == ["tb_plan", "tb_plan"] and written(llm) == [TC2, "tc_003_c_reg.sv"]
    assert {c["tc_id"]: c["description"] for c in plan_file(eng)["test_cases"]} == {"TC-001": "a", "TC-002": "b, and the flush", "TC-003": "c"}
    assert origins(eng) == {"TC-001": "imported-kept", "TC-002": "imported-changed", "TC-003": "new"}
    assert any("TC-001" in x and "only worded anew" in x for x in log)


def test_the_planner_is_told_that_the_test_cases_of_an_imported_plan_are_there(target, source, llm):
    """A new requirement goes to a new test case, not into one whose file is there and passed: both calls say it, an update of a plan made here does not."""
    set_reqs(target.project.root, {**REQS, "REQ-002": "b is registered, and cleared by the flush", "REQ-004": "c is registered"})
    llm.vlsit_tb_plans = [[dict(c) for c in PLAN], [*PLAN, {"tc_id": "", "name": "c_reg", "description": "c", "req_ids": ["REQ-004"]}]]
    imported(target, source)
    run_step(again(target), "testplan")
    note = "requirement mới thì thêm TC mới"
    assert stages(llm) == ["tb_plan", "tb_plan"] and all(note in c.prompt for c in llm.calls)
    set_reqs(target.project.root, {**REQS, "REQ-002": "b is registered", "REQ-004": "c is registered"})
    run_step(again(target), "testplan")
    assert len(llm.calls) == 3 and note not in llm.calls[2].prompt


def test_the_same_holds_for_a_plan_made_here(target, llm):
    llm.vlsit_tb_plans = [[dict(c) for c in PLAN]]
    run_dv(target)
    llm.calls.clear()
    set_reqs(target.project.root, {**REQS, "REQ-002": "b is registered twice"})
    llm.vlsit_tb_plans = [[{**PLAN[0], "description": "a, in other words"}, {**PLAN[1], "description": "b, twice"}]]
    run_dv(target)
    assert written(llm) == [TC2] and plan_file(target)["test_cases"][0]["description"] == "a"
    # what you ask the planner for is taken as it answers
    llm.calls.clear()
    eng = again(target)
    eng.request_change("testplan", "say in TC-001 that the reset value is checked")
    llm.vlsit_tb_plans = [[{**PLAN[0], "description": "a and its reset value"}, {**PLAN[1], "description": "b, twice"}]]
    run_dv(eng)
    assert written(llm) == [TC1] and plan_file(target)["test_cases"][0]["description"] == "a and its reset value"


def test_which_entries_of_an_updated_plan_are_the_ones_before():
    from q3tui.flows.dv.plain.plan import keep_entries

    def case(**kw):
        return {"tc_id": "TC-001", "name": "n", "description": "d", "req_ids": ["REQ-001", "REQ-002"], "conditional_param": None, "conditional_value": None, **kw}

    was = [case()]
    assert keep_entries([case(description="other", req_ids=["REQ-002", "REQ-001"])], was, set()) == (was, ["TC-001"])
    for now in (case(description="other", name="m"), case(description="other", req_ids=["REQ-001"]), case(description="other", conditional_param="PR_X")):
        assert keep_entries([now], was, set()) == ([now], [])
    assert keep_entries([case(description="other")], was, {"REQ-002"}) == ([case(description="other")], [])
    assert keep_entries([case(tc_id="TC-002", description="other")], was, set()) == ([case(tc_id="TC-002", description="other")], [])
    assert keep_entries([case()], was, set()) == (was, [])  # (the same: nothing to say)
