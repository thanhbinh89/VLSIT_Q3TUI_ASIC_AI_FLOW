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


# -- the import itself (R1, R2) ------------------------------------------------------------------------------------------------------------


def test_an_import_takes_the_testbench_and_the_plan_of_the_project_it_lies_in(target, source):
    text = imported(target, source)
    assert "not up to date" not in text
    tb = tb_dir(target)
    assert (tb / "tb_top.sv").read_text() == (source / "src/tb/tb_top.sv").read_text()
    assert sorted(p.name for p in (tb / "tests").iterdir()) == [TC1, TC2]  # (the structure below the testbench folder is kept)
    assert not (tb / "run.sh").exists() and not (tb / "filelist.f").exists()  # (code writes those)
    rec = target.import_record("tb")
    assert "src/tb/tests/" + TC1 in rec["files"] and rec["project"] == "../x" and (target.project.root / rec["project"]).resolve() == source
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


# -- the commands (R2, R7, R9) -------------------------------------------------------------------------------------------------------------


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


# -- the test plan (R3, R7) ----------------------------------------------------------------------------------------------------------------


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
    assert "the same here" in imported(target, source)  # (its records still have the texts the plan was made for)
    shutil.rmtree(source / ".q3tui")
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
    """T7, the plan: what this project made of it stays; an entry that is another one there is taken."""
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
    assert stages(llm) == ["tb_plan"] and [c["description"] for c in plan_file(target)["test_cases"]] == ["a", "b, out of reset too", "c"]


def test_tb_waits_until_the_imported_plan_is_taken(target, source, llm):
    run_tb(target)  # (y has a testbench and a plan of its own)
    imported(target, source)
    eng = again(target)
    assert "testplan" in eng.by_name["tb"].missing_input(eng)
    run_step(eng, "testplan")
    assert eng.by_name["tb"].missing_input(eng) is None


# -- the files (R4, R5) --------------------------------------------------------------------------------------------------------------------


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


BY_DEFINE = TB_TOP.replace("  initial begin", "  localparam W = `TB_W;\n  top #(.PR_W(W)) u_dut (.i_clk_core(clk), .i_a(a), .o_y(y));\n  initial begin", 1)
BY_VALUE = BY_DEFINE.replace("`TB_W", "8")


def configure(eng: Engine, **params) -> None:
    from tests.test_dv_plain import config_json

    artifacts.write(eng.project, "final_config.json", config_json(**params), check=False)


def test_a_parameter_the_testbench_takes_by_a_define_is_no_reason_to_change_tb_top(target, source, llm):
    (source / "src" / "tb" / "tb_top.sv").write_text(BY_DEFINE)
    configure(target, PR_W=16)
    imported(target, source)
    log = run_dv(with_defines(target, {"TB_W": "${PR_W}"}))
    assert stages(llm) == [] and "+define+TB_W=16" in (tb_dir(target) / "filelist.f").read_text()
    assert not any("another configuration" in x for x in log)


@pytest.mark.parametrize("before", [False, True])
def test_another_value_of_a_parameter_the_testbench_takes_by_a_define_compiles_again_and_writes_nothing(target, source, llm, top_change, before):
    (source / "src" / "tb" / "tb_top.sv").write_text(BY_DEFINE)
    eng = with_defines(target, {"TB_W": "${PR_W}"}) if before else target
    imported(eng, source)
    run_dv(eng)
    eng = with_defines(target, {"TB_W": "${PR_W}"})  # (or the option comes with the new value)
    for width in (16, 32):
        configure(eng, PR_W=width)
        log = run_dv(eng)
        assert stages(llm) == [] and f"+define+TB_W={width}" in (tb_dir(eng) / "filelist.f").read_text() and "test cases: 0 to write, 2 kept" in log
        assert any(f"PR_W = {width} (was {width // 2})" in x and "compile define" in x and "TC-001, TC-002" in x for x in log)
        assert plan_file(eng)["params"] == {"PR_W": str(width)}
    # a parameter that does not come by one is a change as ever
    configure(eng, PR_W=32, PR_D=4)
    run_dv(eng)
    assert stages(llm)[0] == "tb_plan" and "parameter PR_D = 4" in llm.calls[0].prompt and "PR_W = 32 (was" not in llm.calls[0].prompt
    assert written(llm) == [TC1, TC2]


def test_a_testbench_that_does_not_use_the_define_follows_the_parameter_as_ever(target, source, llm, top_change):
    """The option alone does not bring the value into a tb_top.sv that has it as a number: it would test the old configuration and pass."""
    (source / "src" / "tb" / "tb_top.sv").write_text(BY_VALUE)
    imported(target, source)
    run_dv(target)
    eng = with_defines(target, {"TB_W": "${PR_W}"})
    configure(eng, PR_W=16)
    top_change["edit"] = lambda t: t.replace("localparam W = 8", "localparam W = `TB_W")
    log = run_dv(eng)
    assert stages(llm)[0] == "tb_plan" and any("updating tb_top.sv: parameter PR_W = 16 (was 8)" in x for x in log) and written(llm) == [TC1, TC2]
    top = next(c for c in llm.calls if c.name == "tb_top_change")
    assert "- PR_W = 16 (" in top.prompt and "`TB_W" in top.prompt  # (and it is told where to take it from)


def test_the_planner_and_the_writers_are_told_what_comes_by_a_define(target, llm):
    llm.vlsit_tb_plans = [[dict(c) for c in PLAN]]
    run_dv(with_defines(target, {"TB_W": "${PR_W}"}))
    assert stages(llm) == ["tb_plan", "tb_top", "tb_g1"]
    for c in llm.calls:
        (line,) = [x for x in c.prompt.splitlines() if x.startswith("- PR_W = 8")]
        assert "`TB_W" in line


def test_a_test_case_written_before_the_define_was_there_is_written_again_for_another_value(with_own, source, llm, planner):
    """The imported ones take the width from tb_top.sv. TC-003 was written here by someone who was told "PR_W = 8"."""
    (source / "src" / "tb" / "tb_top.sv").write_text(BY_DEFINE)
    imported(again(with_own), source)
    run_dv(with_own)
    llm.calls.clear()
    eng = with_defines(with_own, {"TB_W": "${PR_W}"})
    configure(eng, PR_W=16)
    log = run_dv(eng)
    assert stages(llm) == ["tb_g1"] and written(llm) == [OWN_FILE] and "TC-003: a parameter changed" in log
    llm.calls.clear()
    configure(eng, PR_W=32)  # (now its writer knew)
    run_dv(eng)
    assert stages(llm) == []


def test_a_run_that_fails_between_two_values_does_not_write_the_test_cases_again(target, source, llm, monkeypatch):
    (source / "src" / "tb" / "tb_top.sv").write_text(BY_DEFINE)
    eng = with_defines(target, {"TB_W": "${PR_W}"})
    imported(eng, source)
    run_dv(eng)
    configure(eng, PR_W=16)
    again(eng).request_change("tb", "[tb:TC-002] also check the reset value")
    stop_at(monkeypatch, llm, "tb_g1")
    with pytest.raises(Exception, match="no connection|TaskGroup"):
        run_dv(eng)
    go_on(monkeypatch, llm)
    configure(eng, PR_W=32)
    run_dv(eng)
    assert written(llm) == [TC2]


def test_a_test_case_that_does_not_apply_now_keeps_its_file(target, source, llm, planner, top_change):
    top_change["edit"] = lambda t: t
    configure(target, PR_W=8, PR_EN=1)
    set_reqs(target.project.root, {**REQS, "REQ-004": "c is registered"})
    planner.append({"test_cases": [*PLAN, {**OWN, "conditional_param": "PR_EN"}], "changed": []})
    imported(target, source)
    run_dv(target)
    f = tb_dir(target) / "tests" / OWN_FILE
    f.write_text(f.read_text().replace('"ok"', '"c, fixed here"'))
    llm.calls.clear()
    eng = with_defines(target, {"TB_EN": "${PR_EN}"})
    (tb_dir(eng) / "tb_top.sv").write_text(TB_TOP.replace("  initial begin", "  localparam EN = `TB_EN;\n  initial begin", 1))
    configure(eng, PR_W=8, PR_EN=0)
    log = run_dv(eng)
    assert "c, fixed here" in f.read_text() and OWN_FILE not in (tb_dir(eng) / "tb_tests.svh").read_text()
    assert any("TC-003 c_reg: left out — PR_EN is 0" in x for x in log) and not any("no longer in the test plan" in x for x in log)
    llm.calls.clear()
    configure(eng, PR_W=8, PR_EN=1)
    run_dv(eng)
    assert "c, fixed here" in f.read_text() and OWN_FILE in (tb_dir(eng) / "tb_tests.svh").read_text() and stages(llm) == []


# -- the black box (R6) --------------------------------------------------------------------------------------------------------------------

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


# -- the reports (R9) ----------------------------------------------------------------------------------------------------------------------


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


# -- corners -------------------------------------------------------------------------------------------------------------------------------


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
    assert "- TC-001 a_reg → REQ-001, REQ-003: a" in llm.calls[0].prompt and "Chưa có TC cover" in llm.calls[0].prompt  # (it goes on from the imported plan)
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
    assert keep_entries([case(description="other", req_ids=["REQ-002", "REQ-001"])], was, set()) == (was, {"TC-001": ""})
    for now in (case(description="other", name="m"), case(description="other", req_ids=["REQ-001"]), case(description="other", conditional_param="PR_X")):
        assert keep_entries([now], was, set()) == ([now], {})
    assert keep_entries([case(description="other")], was, {"REQ-002"}) == ([case(description="other")], {})
    assert keep_entries([case(tc_id="TC-002", description="other")], was, set()) == ([case(tc_id="TC-002", description="other")], {})
    assert keep_entries([case()], was, set()) == (was, {})  # (the same: nothing to say)


# -- an import must not cost more than it saves: re-imports, interruptions, answers --------------------------------------------------------


@pytest.fixture
def planner():
    """The planner's answers in full, one per call, as the stage's own model takes them (an update says in `changed` which test cases it changed)."""
    from q3tui.llm.runtime import StageResult
    from tests import vlsit_fakes

    answers: list[dict] = []

    def handler(fake, stage, emit):
        return StageResult("", stage.output_model(**answers.pop(0)), 0.0, 1, "s") if stage.name == "tb_plan" and answers else None

    vlsit_fakes.HANDLERS.insert(0, handler)
    yield answers
    vlsit_fakes.HANDLERS.remove(handler)


def tb_question(eng: Engine, qid: str, concerns: list[str]) -> None:
    f = eng.project.root / "schemas" / "questions" / "tb.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps([{"id": qid, "question": "Does b hold while the FIFO is full?", "blocking": False, "default_assumption": "yes",
                              "kind": "design_choice", "options": [], "unit": "g1", "concerns": concerns}]))


def test_importing_again_leaves_the_test_cases_written_here_as_they_are(target, source, llm):
    set_reqs(target.project.root, {**REQS, "REQ-004": "c is registered"})
    llm.vlsit_tb_plans = [[*PLAN, {"tc_id": "", "name": "c_reg", "description": "c", "req_ids": ["REQ-004"]}]]
    imported(target, source)
    run_dv(target)
    own = tb_dir(target) / "tests" / "tc_003_c_reg.sv"
    own.write_text(own.read_text().replace('"ok"', '"c, fixed here"'))
    run_dv(target)
    llm.calls.clear()
    f = source / "src" / "tb" / "tests" / TC1
    f.write_text(f.read_text().replace('"ok"', '"a is registered"'))
    imported(again(target), source)
    log = run_dv(target)
    assert stages(llm) == [] and '"c, fixed here"' in own.read_text() and "TC-001, TC-002: imported — checked and kept" in log
    assert {t: c["origin"] for t, c in selected(target).items()} == {"TC-001": "imported-kept", "TC-002": "imported-kept", "TC-003": "new"}


def test_an_answer_given_here_is_not_in_a_file_that_is_imported_again(target, source, llm):
    imported(target, source)
    run_dv(target)
    eng = again(target)
    tb_question(eng, "Q-TB1", ["TC-002"])
    eng.answer("Q-TB1", "no, b is dropped")
    run_dv(eng)
    assert written(llm) == [TC2]
    llm.calls.clear()
    imported(again(target), source)
    log = run_dv(target)
    assert written(llm) == [TC2] and any(x.startswith("TC-002: imported; answer Q-TB1 applies") for x in log)


def test_the_answers_in_the_project_s_own_testbench_are_in_it_when_it_is_imported_in_place(target, source, llm, tmp_path):
    imported(target, source)
    run_dv(target)
    eng = again(target)
    tb_question(eng, "Q-TB1", ["TC-002"])
    eng.answer("Q-TB1", "no, b is dropped")
    run_dv(eng)
    root = tmp_path / "clone"
    shutil.copytree(target.project.root, root, ignore=shutil.ignore_patterns(".q3tui", "build"))
    f = root / "src" / "tb" / "tests" / TC2  # (the fake writer's first line is not its plan entry's)
    f.write_text("\n".join([first_line(PLAN[1]), *f.read_text().splitlines()[1:]]) + "\n")
    llm.calls.clear()
    eng = Engine(Project.open(root))
    Ops(eng).import_files("tb", "src/tb")
    run_dv(eng)
    assert stages(llm) == []


def test_an_answer_that_waits_for_the_next_run_is_not_lost_when_a_project_imports_its_own_testbench(target, source, llm, planner):
    """In a project that has its records an import in place changes nothing about them: they say what the files were built with."""
    imported(target, source)
    run_dv(target)
    eng = again(target)
    tb_question(eng, "Q-TB1", ["TC-002"])
    eng.answer("Q-TB1", "no, b is dropped")
    q = eng.project.root / "schemas" / "questions" / "testplan.json"
    q.write_text(json.dumps([{"id": "Q-TP1", "question": "Is one clock enough?", "blocking": False, "default_assumption": "yes", "kind": "design_choice", "options": []}]))
    again(eng).answer("Q-TP1", "yes, and TC-001 says so")
    llm.calls.clear()
    Ops(again(eng)).import_files("tb", "src/tb")
    planner.append({"test_cases": [{**PLAN[0], "description": "a, with one clock"}, PLAN[1]], "changed": ["TC-001"]})
    log = run_dv(eng)
    assert "Câu trả lời của người dùng" in llm.calls[0].prompt and written(llm) == [TC1, TC2]
    assert "TC-002: answer Q-TB1 applies" in log and "TC-001: its test plan entry changed" in log
    assert "tb_top.sv kept: the spec sections, parameters and answers it is built from did not change" in log


def test_a_session_on_the_imported_tb_top_that_was_stopped_goes_on_as_one(target, source, llm, top_change):
    """The file was edited, the session failed: the next run knows what the file was built from and what changed."""
    spec = spec_json()
    spec["metadata"]["top_module"] = "m_new_top"
    artifacts.write(target.project, "structured_spec.json", spec, check=False)
    wider_port(target.project.root)
    (source / "src/tb/tb_top.sv").write_text(TOP_WITH_HELPER)
    imported(target, source)

    def fails(text):
        (tb_dir(target) / "tb_top.sv").write_text(text + "// half done\n")
        raise RuntimeError("no connection")

    top_change["edit"] = fails
    with pytest.raises(RuntimeError):
        run_tb(again(target))
    top_change["edit"] = lambda t: t
    llm.calls.clear()
    run_dv(target)
    assert stages(llm) == ["tb_top_change"] and "Port list» changed" in llm.calls[0].prompt and "`m_new_top` (was `top`)" in llm.calls[0].prompt


def test_the_adoption_is_on_record_before_anything_long_runs(target, source, llm, monkeypatch, tmp_path):
    """A run that is killed while it compiles or writes must not find its adopted files without a record."""
    from q3tui.flows.dv.plain.tb import PlainTb

    set_reqs(target.project.root, {"REQ-001": "b is registered", "REQ-002": "a is registered", "REQ-003": "top ties them", "REQ-004": "c is registered"})
    llm.vlsit_tb_plans = [[{**PLAN[0], "req_ids": ["REQ-002", "REQ-003"]}, {**PLAN[1], "req_ids": ["REQ-001"]},
                           {"tc_id": "", "name": "c_reg", "description": "c", "req_ids": ["REQ-004"]}]]
    imported(target, source)
    on_disk = {}
    write_stage = PlainTb._write_stage

    def spy(self, run, *a, **kw):
        on_disk.update(read_json(target.project.root / ".q3tui" / "pipeline.json")["step_meta"]["tb"])
        return write_stage(self, run, *a, **kw)

    monkeypatch.setattr(PlainTb, "_write_stage", spy)
    run_dv(target)
    assert written(llm) == ["tc_003_c_reg.sv"] and set(on_disk["tc_inputs"]) == {"TC-001", "TC-002"} == set(on_disk["adopted"]) - {"top"}


def test_a_writer_that_was_stopped_on_an_imported_file_is_told_again_why(target, source, llm, monkeypatch):
    from q3tui.llm import runtime

    set_reqs(target.project.root, {**REQS, "REQ-002": "b is registered, and cleared by the flush"})
    imported(target, source)
    run_step(again(target), "testplan")

    async def stops(stage, cfg, emit):
        stage.write_files[0].write_text(stage.write_files[0].read_text() + "// half done\n")
        raise runtime.StageError("no connection")

    monkeypatch.setattr(runtime, "run_stage", stops)
    with pytest.raises(Exception, match="no connection|TaskGroup"):
        run_step(again(target), "tb")
    monkeypatch.setattr(runtime, "run_stage", llm)
    log = run_dv(target)
    assert written(llm) == [TC2] and "TC-002: REQ-002 changed; the session that wrote it was stopped" in log


def test_an_answer_to_the_planner_changes_the_test_cases_it_names(target, source, llm, planner):
    """Finding that cost a whole testbench: the answer to testplan's own question about a requirement no test covers, and a planner that words entries anew."""
    set_reqs(target.project.root, {**REQS, "REQ-004": "c is registered"})
    planner.append({"test_cases": PLAN, "changed": []})  # (asked for more: nothing)
    imported(target, source)
    run_step(again(target), "testplan")
    eng = again(target)
    (q,) = [q for q in eng.questions() if q["step"] == "testplan" and q["status"] == "open"]
    eng.answer(q["id"], "add a test case for it")
    planner.append({"test_cases": [{**PLAN[0], "description": "a, in other words"}, {**PLAN[1], "name": "b_reg", "description": "b, in other words"},
                                   {"tc_id": "", "name": "c_reg", "description": "c", "req_ids": ["REQ-004"]}], "changed": []})
    log = run_dv(eng)
    assert written(llm) == ["tc_003_c_reg.sv"] and "TC-001, TC-002: imported — checked and kept" in log
    assert origins(target) == {"TC-001": "imported-kept", "TC-002": "imported-kept", "TC-003": "new"}
    # a change request changes the one the planner names, nothing else it words anew
    llm.calls.clear()
    eng = again(target)
    eng.request_change("testplan", "TC-002 also checks the flush")
    planner.append({"test_cases": [{**PLAN[0], "description": "a, once more"}, {**PLAN[1], "description": "b and the flush"},
                                   {"tc_id": "TC-003", "name": "c_reg", "description": "c!", "req_ids": ["REQ-004"]}], "changed": ["TC-002"]})
    run_dv(eng)
    assert written(llm) == [TC2]
    assert "id nào không có trong `changed` thì Q3TUI giữ nguyên mục cũ" in next(c for c in llm.calls if c.name == "tb_plan").prompt


def test_a_change_request_that_changes_nothing_says_so(target, source, llm, planner):
    """Seen with a real model: the plan covered it already, the planner only worded that test case anew."""
    imported(target, source)
    run_dv(target)
    eng = again(target)
    eng.request_change("testplan", "also check that b follows its input")
    planner.append({"test_cases": [PLAN[0], {**PLAN[1], "description": "b follows its input"}], "changed": []})
    log = log_of(eng, "testplan")
    run_tb(eng)
    assert written(llm) == [] and any("changed no test case for the change request" in x for x in log)
    eng.request_change("testplan", "say in TC-002 that it follows its input")
    planner.append({"test_cases": [PLAN[0], {**PLAN[1], "description": "b follows its input"}], "changed": ["TC-002"]})
    del log[:]
    run_tb(eng)
    assert written(llm) == [TC2] and not any("changed no test case" in x for x in log)


def test_what_the_planner_does_not_name_stays_also_its_requirements_and_condition():
    from q3tui.flows.dv.plain.plan import keep_entries

    was = [{"tc_id": "TC-001", "name": "n", "description": "d", "req_ids": ["REQ-001"], "conditional_param": "PR_X", "conditional_value": "1"}]
    lost = [{**was[0], "conditional_param": None, "conditional_value": None, "req_ids": ["REQ-001", "REQ-002"]}]
    assert keep_entries(lost, was, set(), []) == (was, {"TC-001": "other requirements, another condition"})
    assert keep_entries(lost, was, set(), ["TC-001"]) == (lost, {})
    assert keep_entries([{**was[0], "description": "e"}], was, set(), []) == (was, {"TC-001": ""})
    assert keep_entries(lost, was, {"REQ-001"}, []) == (lost, {})  # (a requirement that changed or went: as the planner says)
    assert keep_entries(lost, was, {"REQ-002"}, []) == (lost, {})  # (it checks a new one now)
    new = {**was[0], "tc_id": "TC-002"}
    assert keep_entries([*was, new], was, set(), []) == ([*was, new], {})


def test_an_update_of_the_plan_must_say_what_it_changed_and_a_first_plan_need_not(target, source, llm):
    from pydantic import ValidationError

    llm.vlsit_tb_plans = [[dict(c) for c in PLAN]]
    run_step(again(target), "testplan")
    set_reqs(target.project.root, {**REQS, "REQ-002": "b is registered twice"})
    run_step(again(target), "testplan")
    first, update = (c.output_model for c in llm.calls if c.name == "tb_plan")
    assert first(test_cases=[]).test_cases == [] and "changed" not in first.model_fields
    with pytest.raises(ValidationError, match="changed"):
        update(test_cases=[])
    assert "`changed`" not in llm.calls[0].prompt and "`changed`" in llm.calls[1].prompt


def test_a_test_case_the_request_names_is_meant_also_when_the_planner_does_not_say_so(target, source, llm, planner):
    imported(target, source)
    run_dv(target)
    eng = again(target)
    eng.request_change("testplan", "TC-002 also checks the flush")
    planner.append({"test_cases": [{**PLAN[0], "name": "a_other", "description": "a, once more"}, {**PLAN[1], "description": "b and the flush"}], "changed": []})
    log = log_of(eng, "testplan")
    run_tb(eng)
    assert written(llm) == [TC2] and plan_file(eng)["test_cases"][0]["name"] == "a_reg"
    assert any("TC-001" in x and "another name" in x and "kept as it was" in x for x in log)


def test_the_planner_sees_the_conditions_and_what_is_left_out_of_simulation(target, source, llm, planner):
    plan = source / "schemas" / "test_plan.json"
    data = read_json(plan)
    data["test_cases"] = [{**PLAN[0], "req_ids": ["REQ-001"]}, {**PLAN[1], "conditional_param": "PR_EN", "conditional_value": "1"}]
    data["excluded"] = [{"req_id": "REQ-003", "reason": "wiring, seen at elaboration"}]
    plan.write_text(json.dumps(data))
    from tests.test_dv_plain import config_json

    artifacts.write(target.project, "final_config.json", config_json(PR_W=8, PR_EN=1), check=False)
    set_reqs(target.project.root, {**REQS, "REQ-001": "a is registered twice"})
    planner.append({"test_cases": [{**PLAN[0], "req_ids": ["REQ-001"], "description": "a, twice"}, {**PLAN[1], "conditional_param": "PR_EN", "conditional_value": "1"}],
                    "changed": ["TC-001"]})
    imported(target, source)
    run_step(again(target), "testplan")
    (stage,) = llm.calls or [None]  # (the fixture answers: the stage is on the fake's list too)
    assert "conditional_param: PR_EN, conditional_value: 1" in stage.prompt and "- REQ-003: wiring, seen at elaboration" in stage.prompt
    got = plan_file(target)
    assert got["excluded"] == [{"req_id": "REQ-003", "reason": "wiring, seen at elaboration"}]  # (the planner did not repeat it: it stays)
    assert got["coverage"]["uncovered_req_ids"] == [] and got["test_cases"][1]["conditional_param"] == "PR_EN"


# -- what the source project built its files from ------------------------------------------------------------------------------------------


def test_a_test_case_its_own_project_had_not_brought_up_to_date_is_written(target, source, llm):
    """x changed REQ-002 and its plan, and did not run tb again: its TC-002 is for the old text, whatever x's files say now."""
    new = {**REQS, "REQ-002": "b is registered, and cleared by the flush"}
    set_reqs(source, new)
    llm.vlsit_tb_plans = [[PLAN[0], {**PLAN[1], "description": "b and the flush"}]]
    run_step(Engine(Project.open(source)), "testplan")
    llm.calls.clear()
    set_reqs(target.project.root, new)
    text = imported(target, source)
    assert "not up to date in its own project, written again here: TC-002" in text  # (said before it costs anything)
    log = run_dv(target)
    assert written(llm) == [TC2] and any(x.startswith("TC-002: imported; its test plan entry changed; REQ-002 changed") for x in log)
    assert "TC-001: imported — checked and kept" in log


def test_a_stale_test_case_shows_also_without_the_records_of_its_project(target, source, llm):
    """A checkout has no records: the plan the testbench was last built with (selected_testplan.json) still says what its files were written for."""
    llm.vlsit_tb_plans = [[PLAN[0], {**PLAN[1], "description": "b and the flush"}]]
    eng = Engine(Project.open(source))
    eng.request_change("testplan", "check the flush in TC-002")
    run_step(eng, "testplan")
    shutil.rmtree(source / ".q3tui")
    llm.calls.clear()
    assert "not up to date in its own project, written again here: TC-002" in imported(target, source)
    log = run_dv(target)
    assert written(llm) == [TC2] and any(x.startswith("TC-002: imported; its test plan entry changed") for x in log)


def test_records_of_another_kind_are_no_reason_to_write_everything_again(target, source, llm):
    """The hashes another version of Q3TUI wrote fit none of the entries: nothing is known from them, and the plan the files were last built with decides."""
    f = source / ".q3tui" / "pipeline.json"
    data = read_json(f)
    meta = data["step_meta"]["tb"]
    for rec in meta["tc_inputs"].values():
        rec.update(plan="0" * 16, reqs={r: "1" * 16 for r in rec["reqs"]})
    meta["top_inputs"]["sections"] = {k: "2" * 16 for k in meta["top_inputs"]["sections"]}
    f.write_text(json.dumps(data))
    imported(target, source)
    log = run_dv(target)
    assert stages(llm) == [] and "TC-001, TC-002: imported — checked and kept" in log and "tb_top.sv: imported — checked and kept" in log


def test_the_sections_of_the_spec_are_compared_as_this_project_names_them(target, source, llm):
    """x builds its tb_top.sv from other sections of the spec than this project does (`tb.top_sections`): no section is new or gone for that."""
    cfg = source / "q3tui.yaml"
    cfg.write_text(cfg.read_text() + "\ntb:\n  top_sections: ['\\boverview\\b']\n")
    f = source / ".q3tui" / "pipeline.json"
    data = read_json(f)
    data["step_meta"]["tb"]["top_inputs"]["sections"] = {"spec.md § Overview": "2" * 16}
    f.write_text(json.dumps(data))
    imported(target, source)
    log = run_dv(target)
    assert stages(llm) == [] and "tb_top.sv: imported — checked and kept" in log


def test_the_documents_of_the_spec_are_the_same_in_a_folder_of_another_name(tmp_path, tools_dir, llm, top_change):
    """x keeps its spec in doc/, two documents; here they are in spec/."""
    regs = "# regs\n\n## Registers\nCTRL at 0x0.\n"
    for name, folder in (("x", "doc"), ("y", "spec")):
        eng = project(tmp_path / name, tools_dir, f"project:\n  spec_dir: {folder}\n")
        if folder != "spec":
            (tmp_path / name / "spec").rename(tmp_path / name / folder)
        (tmp_path / name / folder / "regs.md").write_text(regs)
        run_step(again(eng), "rtl")
    x, y = (Engine(Project.open(tmp_path / n)) for n in ("x", "y"))
    llm.vlsit_tb_plans = [[dict(c) for c in PLAN]]
    run_dv(x)
    llm.calls.clear()
    (tmp_path / "y" / "spec" / "regs.md").write_text(regs.replace("0x0", "0x4"))
    shutil.rmtree(tmp_path / "x" / "src" / "tb" / "tests")  # (only tb_top.sv matters here)
    imported(y, tmp_path / "x")
    eng = again(y)
    run_step(eng, "testplan")
    log = log_of(eng, "tb")
    top_change["edit"] = lambda t: t
    run_step(eng, "tb")
    (said,) = [x for x in log if x.startswith("updating tb_top.sv")]
    assert said == "updating tb_top.sv: imported; spec section «spec/regs.md § Registers» changed"


def test_a_tb_top_its_own_project_had_not_brought_up_to_date_is_updated(target, source, llm, top_change):
    """x changed its port list and did not run tb again: its tb_top.sv is for the old one."""
    new = SPEC.replace("| i_a  | in  | 8     |", "| i_a  | in  | 16    |")
    assert new != SPEC
    (source / "spec" / "spec.md").write_text(new)
    (target.project.root / "spec" / "spec.md").write_text(new)
    top_change["edit"] = lambda t: t
    imported(target, source)
    log = run_dv(target)
    assert stages(llm) == ["tb_top_change"] and any(x.startswith("updating tb_top.sv: imported; spec section") for x in log)


def test_a_requirement_that_changes_before_the_first_tb_run_is_seen_with_a_req_map_too(target, source, llm, tmp_path):
    here = {"REQ-010": "the A input is captured", "REQ-011": "the B input is captured", "REQ-012": "both are tied in the top"}
    set_reqs(target.project.root, here)
    (tmp_path / "map.json").write_text(json.dumps({"REQ-001": "REQ-010", "REQ-002": "REQ-011", "REQ-003": "REQ-012"}))
    imported(target, source, req_map=str(tmp_path / "map.json"))
    run_step(again(target), "testplan")
    set_reqs(target.project.root, {**here, "REQ-011": "the B input is captured twice"})
    llm.vlsit_tb_plans = [[{**PLAN[0], "req_ids": ["REQ-010", "REQ-012"]}, {**PLAN[1], "req_ids": ["REQ-011"]}]]
    log = run_dv(target)
    assert written(llm) == [TC2] and any("REQ-011 changed" in x for x in log)


@pytest.mark.parametrize("how", ["a map", "no texts"])
def test_a_requirement_that_changes_after_the_import_is_a_change_also_when_no_texts_were_compared(target, source, llm, tmp_path, planner, how):
    """"The same requirement" was said of the text there was at the import, not of any later one."""
    if how == "a map":
        here = {"REQ-010": "the A input is captured", "REQ-011": "the B input is captured", "REQ-012": "both are tied in the top"}
        (tmp_path / "map.json").write_text(json.dumps({"REQ-001": "REQ-010", "REQ-002": "REQ-011", "REQ-003": "REQ-012"}))
        kw = {"req_map": str(tmp_path / "map.json")}
    else:
        here, kw = dict(REQS), {}
        (source / "schemas" / "structured_spec.json").unlink()
        shutil.rmtree(source / ".q3tui")
    set_reqs(target.project.root, here)
    imported(target, source, **kw)
    b = [r for r in here][1]
    set_reqs(target.project.root, {**here, b: f"{here[b]}, and cleared by the flush"})
    cases = [{**c, "req_ids": [list(here)[int(r[-1]) - 1] for r in c["req_ids"]]} for c in PLAN]
    planner.append({"test_cases": [cases[0], {**cases[1], "description": "b, and the flush"}], "changed": ["TC-002"]})
    log = run_dv(target)
    assert stages(llm) == ["tb_plan", "tb_g1"] and f"{b} changed: " in llm.calls[0].prompt and written(llm) == [TC2]
    assert any(x.startswith("TC-002: imported; ") and f"{b} changed" in x for x in log)


# -- requirements: several with one text, none left ----------------------------------------------------------------------------------------


def test_the_same_text_is_the_same_requirement_however_many_there_are():
    from q3tui.flows.dv.plain import imported as tb_imp

    two = {"REQ-001": "a resets to 0", "REQ-002": "a and b reset to 0"}
    # two of theirs folded into one here: the map names one, the other is here word for word
    assert tb_imp.match(two, {"REQ-002": "a and b reset to 0"}, {"REQ-001": "REQ-002"}, list(two)) == ({"REQ-001": "REQ-002", "REQ-002": "REQ-002"}, [])
    # one text twice: each its own when there are as many, else the same one
    same = {"REQ-005": "no X on an output", "REQ-006": "no X on an output"}
    assert tb_imp.match(same, {"REQ-010": "no X on an output", "REQ-011": "no x on an  output", "REQ-012": "no X on an output"}, {}, list(same)) == (
        {"REQ-005": "REQ-010", "REQ-006": "REQ-012"}, [])
    assert tb_imp.match(same, {"REQ-010": "no X on an output", "REQ-006": "other"}, {}, list(same)) == ({"REQ-005": "REQ-010", "REQ-006": "REQ-010"}, [])


def test_a_test_case_none_of_whose_requirements_is_here_is_left_out(target, source, llm):
    set_reqs(target.project.root, {"REQ-001": "a is registered", "REQ-003": "top ties them", "REQ-004": "c is registered"})
    llm.vlsit_tb_plans = [[PLAN[0], {"tc_id": "", "name": "c_reg", "description": "c", "req_ids": ["REQ-004"]}]]
    text = imported(target, source)
    assert "left out, none of its requirements is one here: TC-002" in text
    eng = again(target)
    log = log_of(eng, "testplan")
    run_tb(eng)
    assert [(c["tc_id"], c["name"]) for c in plan_file(eng)["test_cases"]] == [("TC-001", "a_reg"), ("TC-003", "c_reg")]  # (its id is not given again)
    assert any("TC-002" in x and "none of its requirements" in x for x in log) and any("1 left out (TC-002)" in x for x in log)
    assert not (tb_dir(eng) / "tests" / TC2).exists() and written(llm) == ["tc_003_c_reg.sv"]


# -- files as people have them -------------------------------------------------------------------------------------------------------------


def test_files_that_are_read_only_where_they_come_from_can_be_written_here(target, source, llm):
    files = [p for p in (source / "src" / "tb").rglob("*") if p.is_file()]
    for p in files:
        p.chmod(0o444)
    set_reqs(target.project.root, {"REQ-001": "b is registered", "REQ-002": "a is registered", "REQ-003": "top ties them"})
    imported(target, source)
    run_dv(target)
    imported(again(target), source)  # (and an import over them)
    run_dv(target)
    assert stages(llm) == [] and (tb_dir(target) / "tests" / TC1).read_text().startswith("// TC-001 | REQ-002, REQ-003")
    assert all(not p.stat().st_mode & 0o222 for p in files)


def test_a_file_that_is_no_utf8_text_is_named_and_nothing_is_imported(target, source):
    f = source / "src" / "tb" / "tests" / TC2
    f.write_bytes(f.read_bytes() + "// 5 µs\n".encode("latin-1"))
    with pytest.raises(EngineError, match=TC2 + ".*UTF-8"):
        imported(target, source)
    assert not tb_dir(target).exists()


def test_test_case_ids_that_are_none_are_refused(target, source, tmp_path):
    (tmp_path / "plan.json").write_text(json.dumps({"test_cases": [{**PLAN[0], "tc_id": "TC_001"}]}))
    with pytest.raises(EngineError, match="TC_001"):
        imported(target, source, plan=str(tmp_path / "plan.json"))


def test_the_rtl_next_to_a_testbench_that_lies_in_no_project_is_denied_too(tmp_path, tools_dir, llm, source):
    eng = project(tmp_path / "y", tools_dir)
    ref = tmp_path / "y" / "ref" / "x"
    (ref / "src").mkdir(parents=True)
    shutil.copytree(source / "src" / "tb", ref / "src" / "tb")
    shutil.copytree(source / "src" / "rtl", ref / "src" / "rtl")
    shutil.copytree(source / "src" / "tb", tmp_path / "y" / "bench" / "b" / "tb")
    Ops(eng).import_files("tb", "ref/x/src/tb", plan=str(source / "schemas" / "test_plan.json"))
    assert set(eng.import_sources()) == {ref / "src" / "tb", ref}
    Ops(eng).import_files("tb", "bench/b/tb")
    assert set(eng.import_sources()) == {tmp_path / "y" / "bench" / "b" / "tb", tmp_path / "y" / "bench" / "b"}


# -- a project with a plan of its own; a parameter behind a define -------------------------------------------------------------------------


def test_without_a_plan_the_project_s_own_plan_and_test_cases_stay(target, source, llm):
    llm.vlsit_tb_plans = [[{**PLAN[0], "name": "mine_a"}, {**PLAN[1], "name": "mine_b"}]]
    run_dv(target)
    llm.calls.clear()
    (source / "schemas" / "test_plan.json").unlink()
    text = imported(again(target), source)
    assert "the test plan of this project stays" in text
    run_dv(target)
    assert not [c for c in llm.calls if c.name != "tb_top_change"] and sorted(p.name for p in (tb_dir(target) / "tests").iterdir()) == ["tc_001_mine_a.sv", "tc_002_mine_b.sv"]


# -- a run that is stopped -----------------------------------------------------------------------------------------------------------------


NEW_HELPER = ("task automatic helper();", "task automatic helper(input int n = 1, input bit cold = 1);")


def use_helper(root: Path, *files: str) -> None:
    for name in files:
        f = root / "src" / "tb" / "tests" / name
        f.write_text(f.read_text().replace("endtask", "  helper();\nendtask"))


def stop_at(monkeypatch, llm, name: str, edit=lambda t: t) -> None:
    """The next run stops in the stage `name`, after it wrote `edit` into its first file."""
    from q3tui.llm import runtime

    async def stage_fails(stage, cfg, emit):
        if stage.name == name:
            f = stage.write_files[0]
            f.write_text(edit(f.read_text()))
            raise runtime.StageError("no connection")
        return await llm(stage, cfg, emit)

    monkeypatch.setattr(runtime, "run_stage", stage_fails)


def go_on(monkeypatch, llm) -> None:
    from q3tui.llm import runtime

    monkeypatch.setattr(runtime, "run_stage", llm)
    llm.calls.clear()


def wider_port(root: Path) -> None:
    (root / "spec" / "spec.md").write_text(SPEC.replace("| i_a  | in  | 8     |", "| i_a  | in  | 16    |"))


@pytest.mark.parametrize("own", [False, True])
def test_a_changed_declaration_is_not_forgotten_when_the_run_stops(target, source, llm, top_change, monkeypatch, own):
    """tb_top.sv got another `helper`, the run stopped while TC-001, which uses it, was written: half a file, or none of it, TC-001 is written by the next run."""
    (source / "src/tb/tb_top.sv").write_text(TOP_WITH_HELPER)
    use_helper(source, TC1)
    imported(target, source)
    if own:
        run_dv(target)  # (adopted: from now on its own files)
    run_step(again(target), "testplan")
    wider_port(target.project.root)
    run_step(again(target), "testplan")
    top_change["edit"] = lambda t: t.replace(*NEW_HELPER)
    stop_at(monkeypatch, llm, "tb_g1", lambda t: t.replace('  `TC_CHECK(1\'b1, "ok")\n', ""))
    with pytest.raises(Exception, match="no connection|TaskGroup"):
        run_step(again(target), "tb")
    go_on(monkeypatch, llm)
    log = run_dv(target)
    assert written(llm) == [TC1] and any(x.startswith("TC-001: ") and "`helper`" in x for x in log)
    assert "TC_CHECK" in (tb_dir(target) / "tests" / TC1).read_text()
    llm.calls.clear()
    run_dv(target)
    assert stages(llm) == []  # (once)


def test_a_changed_declaration_is_not_forgotten_when_the_run_stops_before_any_test_case(target, source, llm, top_change, monkeypatch):
    from q3tui.flows.dv.plain.tb import PlainTb

    (source / "src/tb/tb_top.sv").write_text(TOP_WITH_HELPER)
    use_helper(source, TC1)
    wider_port(target.project.root)
    imported(target, source)
    run_step(again(target), "testplan")
    top_change["edit"] = lambda t: t.replace(*NEW_HELPER)
    write_cases = PlainTb._write_cases

    async def stops(self, run, selected):
        raise KeyboardInterrupt

    monkeypatch.setattr(PlainTb, "_write_cases", stops)
    with pytest.raises(BaseException):
        run_step(again(target), "tb")
    monkeypatch.setattr(PlainTb, "_write_cases", write_cases)
    llm.calls.clear()
    run_dv(target)
    assert stages(llm) == ["tb_g1"] and written(llm) == [TC1]


def test_a_declaration_a_stopped_session_changed_is_one_of_the_next(target, source, llm, top_change, monkeypatch):
    """The session wrote the new `helper` and stopped; the next one finds nothing left to do: TC-001 uses it all the same."""
    (source / "src/tb/tb_top.sv").write_text(TOP_WITH_HELPER)
    use_helper(source, TC1)
    wider_port(target.project.root)
    imported(target, source)
    stop_at(monkeypatch, llm, "tb_top_change", lambda t: t.replace(*NEW_HELPER))
    with pytest.raises(Exception, match="no connection"):
        run_tb(again(target))
    go_on(monkeypatch, llm)
    top_change["edit"] = lambda t: t
    log = run_dv(target)
    assert stages(llm) == ["tb_top_change", "tb_g1"] and written(llm) == [TC1]
    assert any(x.startswith("updating tb_top.sv: imported; ") and "was stopped" in x for x in log)


@pytest.mark.parametrize("stage,name", [("tb_top", "tb_top.sv"), ("tb_g1", "tests/" + TC1)])
@pytest.mark.parametrize("own", [False, True])
def test_a_file_that_was_being_made_anew_when_the_run_stopped_is_looked_at_again(target, source, llm, top_change, monkeypatch, own, stage, name):
    (source / "src/tb/tb_top.sv").write_text(TOP_WITH_HELPER)
    if own:
        llm.vlsit_tb_plans = [[dict(c) for c in PLAN]]
        run_dv(target)
        (tb_dir(target) / "tb_top.sv").write_text(TOP_WITH_HELPER)
    else:
        imported(target, source)
        run_step(again(target), "testplan")
    stop_at(monkeypatch, llm, stage, lambda t: t.replace('"ok"', '"half"') + "// half written\n")
    with pytest.raises(Exception, match="no connection|TaskGroup"):
        run_step(again(target), "tb", regenerate=True)
    go_on(monkeypatch, llm)
    log = run_dv(target)
    assert stages(llm) == (["tb_top_change"] if stage == "tb_top" else ["tb_g1"]) and any("was stopped" in x for x in log)
    llm.calls.clear()
    run_dv(target)
    assert stages(llm) == []


def test_a_cancelled_run_that_left_a_file_half_written_is_not_up_to_date(target, llm, monkeypatch):
    """Ctrl-C puts the step back to where it was; a file it was writing is not where it was."""
    from q3tui.llm import runtime

    llm.vlsit_tb_plans = [[dict(c) for c in PLAN]]
    run_dv(target)
    eng = again(target)
    assert eng.evaluate(eng.by_name["tb"]).status == "done"

    async def ctrl_c(stage, cfg, emit):
        if stage.name == "tb_g1":
            stage.write_files[0].write_text("// half written\n")
            raise KeyboardInterrupt
        return await llm(stage, cfg, emit)

    monkeypatch.setattr(runtime, "run_stage", ctrl_c)
    with pytest.raises(BaseException):
        run_step(eng, "tb", regenerate=True)
    go_on(monkeypatch, llm)
    eng = again(target)
    assert eng.evaluate(eng.by_name["tb"]).status == "stale"
    run_step(eng, "tb")
    assert stages(llm) == ["tb_g1"] and eng.evaluate(eng.by_name["tb"]).status == "done"


def test_a_compile_fix_that_was_stopped_is_looked_at_again(target, source, llm, monkeypatch):
    f = source / "src" / "tb" / "tests" / TC1
    f.write_text(f.read_text() + "SYNTAX_ERROR\n")
    imported(target, source)
    stop_at(monkeypatch, llm, "tb_fix_tc_001_a_reg", lambda t: t.replace("SYNTAX_ERROR\n", "").replace('"ok"', '"half"'))
    with pytest.raises(Exception, match="no connection|TaskGroup"):
        run_tb(again(target))
    go_on(monkeypatch, llm)
    log = run_dv(target)
    assert written(llm) == [TC1] and any(x.startswith("TC-001: ") and "was stopped" in x for x in log)


# -- importing again -----------------------------------------------------------------------------------------------------------------------


OWN = {"tc_id": "", "name": "c_reg", "description": "c", "req_ids": ["REQ-004"]}
OWN_FILE = "tc_003_c_reg.sv"


@pytest.fixture
def with_own(target, source, llm, planner):
    """y imported x and wrote a test case of its own for REQ-004, fixed since until it passed."""
    set_reqs(target.project.root, {**REQS, "REQ-004": "c is registered"})
    planner.append({"test_cases": [*PLAN, OWN], "changed": []})
    imported(target, source)
    run_dv(target)
    own = tb_dir(target) / "tests" / OWN_FILE
    own.write_text(own.read_text().replace('"ok"', '"c, fixed here"'))
    run_dv(target)
    llm.calls.clear()
    return target


def own_is_there(eng: Engine) -> bool:
    f = tb_dir(eng) / "tests" / OWN_FILE
    return f.is_file() and "c, fixed here" in f.read_text() and "TC-003" in {c["tc_id"] for c in plan_file(eng)["test_cases"]}


@pytest.mark.parametrize("change", ["nothing", "a requirement no test case names", "an entry", "a test case more"])
def test_importing_again_takes_what_changed_there_and_leaves_what_was_made_here(with_own, source, llm, change):
    plan = source / "schemas" / "test_plan.json"
    data = read_json(plan)
    if change == "a requirement no test case names":
        set_reqs(source, {**REQS, "REQ-009": "d is registered"})
    elif change == "an entry":
        data["test_cases"][1]["description"] = "b and its reset"
    elif change == "a test case more":
        data["test_cases"].append({**data["test_cases"][0], "tc_id": "TC-005", "name": "a_again"})
        f = source / "src" / "tb" / "tests" / TC1
        f.with_name("tc_005_a_again.sv").write_text(f.read_text().replace("tc_001_a_reg", "tc_005_a_again").replace("TC-001", "TC-005"))
    plan.write_text(json.dumps(data))
    imported(again(with_own), source)
    run_dv(with_own)
    assert own_is_there(with_own) and not [c for c in llm.calls if c.name == "tb_plan"]
    assert written(llm) == ([TC2] if change == "an entry" else [])  # (x had changed the entry and not its file)
    assert {t: c["origin"] for t, c in selected(with_own).items()} == {
        "TC-001": "imported-kept", "TC-002": "written" if change == "an entry" else "imported-kept", "TC-003": "new",
        **({"TC-005": "imported-kept"} if change == "a test case more" else {})}


def test_a_test_case_changed_in_the_source_and_here_is_the_source_s_and_the_log_says_so(with_own, source, llm, planner):
    again(with_own).request_change("testplan", "TC-002 also checks the flush")
    planner.append({"test_cases": [PLAN[0], {**PLAN[1], "description": "b and the flush"}, {**OWN, "tc_id": "TC-003"}], "changed": ["TC-002"]})
    run_dv(with_own)
    plan = source / "schemas" / "test_plan.json"
    data = read_json(plan)
    data["test_cases"][1]["description"] = "b and its reset"
    plan.write_text(json.dumps(data))
    imported(again(with_own), source)
    eng = again(with_own)
    log = log_of(eng, "testplan")
    run_step(eng, "testplan")
    assert {c["tc_id"]: c["description"] for c in plan_file(eng)["test_cases"]}["TC-002"] == "b and its reset"
    assert any("TC-002" in x and "changed here too" in x for x in log)


def test_after_a_reset_an_import_is_the_first_one(with_own, source, llm, planner):
    again(with_own).request_change("testplan", "TC-002 also checks the flush")
    planner.append({"test_cases": [PLAN[0], {**PLAN[1], "description": "b and the flush"}, {**OWN, "tc_id": "TC-003"}], "changed": ["TC-002"]})
    run_dv(with_own)
    set_reqs(with_own.project.root, REQS)
    llm.calls.clear()
    again(with_own).reset("testplan")
    imported(again(with_own), source)
    run_dv(with_own)
    assert stages(llm) == [] and [c["description"] for c in plan_file(with_own)["test_cases"]] == ["a", "b"]
    assert sorted(p.name for p in (tb_dir(with_own) / "tests").iterdir()) == [TC1, TC2]


def test_a_new_test_case_of_the_source_with_the_number_of_one_made_here(with_own, source, llm, planner):
    plan = source / "schemas" / "test_plan.json"
    data = read_json(plan)
    data["test_cases"].append({**data["test_cases"][0], "tc_id": "TC-003", "name": "a_again"})
    plan.write_text(json.dumps(data))
    f = source / "src" / "tb" / "tests" / TC1
    f.with_name("tc_003_a_again.sv").write_text(f.read_text().replace("tc_001_a_reg", "tc_003_a_again").replace("TC-001", "TC-003"))
    imported(again(with_own), source)
    planner.append({"test_cases": [*data["test_cases"], OWN], "changed": []})
    eng = again(with_own)
    log = log_of(eng, "testplan")
    run_step(eng, "testplan")
    assert {c["tc_id"]: c["name"] for c in plan_file(eng)["test_cases"]} == {"TC-001": "a_reg", "TC-002": "b_reg", "TC-003": "a_again", "TC-004": "c_reg"}
    assert any("TC-003 c_reg" in x and "number" in x for x in log)


def test_a_corrected_requirement_list_and_the_same_import_again_take_the_plan_as_it_is(target, source, llm, planner):
    """y parsed the same spec by itself: other ids, other words. The import says so; the user copies x's list and imports again, after testplan ran."""
    set_reqs(target.project.root, {"REQ-101": "the A input is captured", "REQ-102": "the B input is captured", "REQ-103": "both are tied in the top"})
    assert "most of them are other requirements here" in imported(target, source)
    planner.append({"test_cases": [{**PLAN[0], "tc_id": "", "req_ids": ["REQ-101", "REQ-103"]}, {**PLAN[1], "tc_id": "", "req_ids": ["REQ-102"]}]})
    run_step(again(target), "testplan")
    llm.calls.clear()
    shutil.copy(source / "schemas" / "structured_spec.json", target.project.root / "schemas" / "structured_spec.json")
    assert "the same here" in imported(again(target), source)
    log = run_dv(target)
    assert stages(llm) == [] and "TC-001, TC-002: imported — checked and kept" in log and "test cases: 0 to write, 2 kept" in log
    assert origins(target) == {"TC-001": "imported-kept", "TC-002": "imported-kept"}


def test_requirements_that_read_as_in_the_source_again_take_its_entries_again(target, source, llm, planner):
    """The same ids, other words: the planner made the entries anew for them. With the source's words back, its entries are right as they are."""
    set_reqs(target.project.root, {k: f"{v}, says this project" for k, v in REQS.items()})
    imported(target, source)
    planner.append({"test_cases": [{**c, "description": c["description"] + ", as this project says"} for c in PLAN], "changed": ["TC-001", "TC-002"]})
    run_step(again(target), "testplan")
    llm.calls.clear()
    set_reqs(target.project.root, REQS)
    imported(again(target), source)
    run_dv(target)
    assert stages(llm) == [] and [c["description"] for c in plan_file(target)["test_cases"]] == ["a", "b"]


def test_a_test_case_that_was_left_out_comes_back_with_its_requirement(target, source, llm):
    set_reqs(target.project.root, {k: v for k, v in REQS.items() if k != "REQ-002"})
    imported(target, source)
    run_dv(target)
    assert not (tb_dir(target) / "tests" / TC2).exists()
    set_reqs(target.project.root, REQS)
    imported(again(target), source)
    run_dv(target)
    assert stages(llm) == [] and origins(target) == {"TC-001": "imported-kept", "TC-002": "imported-kept"}


def test_importing_again_a_tb_top_with_other_declarations_writes_the_test_cases_made_here_that_use_them(with_own, source, llm):
    (source / "src/tb/tb_top.sv").write_text(TOP_WITH_HELPER)
    imported(again(with_own), source)
    run_dv(with_own)
    use_helper(with_own.project.root, OWN_FILE)
    run_dv(with_own)
    llm.calls.clear()
    (source / "src/tb/tb_top.sv").write_text(TOP_WITH_HELPER.replace(*NEW_HELPER))
    use_helper(source, TC1)  # (x's own test cases go with its tb_top.sv)
    imported(again(with_own), source)
    log = run_dv(with_own)
    assert written(llm) == [OWN_FILE] and any(x.startswith("TC-003: uses `helper`") for x in log) and "TC-001, TC-002: imported — checked and kept" in log


def test_what_is_known_about_a_file_made_here_is_not_about_the_imported_one_of_its_number(target, source, llm, monkeypatch):
    """y made its own TC-001 and TC-002, which use its `helper`; the session on TC-002 was stopped. x's test cases have the same numbers, its tb_top.sv another `helper`."""
    llm.vlsit_tb_plans = [[{**PLAN[0], "name": "mine_a"}, {**PLAN[1], "name": "mine_b"}]]
    run_dv(target)
    (tb_dir(target) / "tb_top.sv").write_text(TOP_WITH_HELPER)
    use_helper(target.project.root, "tc_001_mine_a.sv", "tc_002_mine_b.sv")
    run_dv(target)
    again(target).request_change("tb", "[tb:TC-002] also the reset value")
    stop_at(monkeypatch, llm, "tb_g1")
    with pytest.raises(Exception, match="no connection|TaskGroup"):
        run_dv(target)
    target_engine = again(target)
    target_engine.state.feedback.pop("tb", None)
    target_engine.save()
    go_on(monkeypatch, llm)
    (source / "src/tb/tb_top.sv").write_text(TOP_WITH_HELPER.replace(*NEW_HELPER))
    use_helper(source, TC1, TC2)
    imported(again(target), source)
    log = run_dv(target)
    assert stages(llm) == [] and "TC-001, TC-002: imported — checked and kept" in log


def test_an_import_after_one_in_place_leaves_the_files_made_here(with_own, source, llm, tmp_path, planner):
    """A checkout adopts its own testbench, then x is imported again: what came with the first of the two was this project's own."""
    root = tmp_path / "clone"
    shutil.copytree(with_own.project.root, root, ignore=shutil.ignore_patterns(".q3tui", "build"))
    f = root / "src" / "tb" / "tests" / OWN_FILE
    f.write_text("// TC-003 | REQ-004\n" + f.read_text().split("\n", 1)[1])
    eng = Engine(Project.open(root))
    Ops(eng).import_files("tb", "src/tb")
    run_dv(eng)
    assert stages(llm) == []
    imported(again(eng), source)
    assert f.is_file()


# -- answers of this project and imported files --------------------------------------------------------------------------------------------


def test_an_answered_compile_question_is_not_about_the_files_that_come_after_it(target, source, llm, top_change):
    """"The RTL was wrong, its port is fixed" concerns every file there was, none of the ones an import brings."""
    imported(target, source)
    run_dv(target)
    f = target.project.root / "schemas" / "questions" / "tb.json"
    f.write_text(json.dumps([{"id": "Q-TB1", "question": "The testbench does not compile against the RTL …", "blocking": True, "default_assumption": "…", "kind": "design_choice",
                              "options": [], "unit": "", "concerns": ["all"], "code": "compile"}]))
    again(target).answer("Q-TB1", "the RTL was wrong, its port is fixed")
    top_change["edit"] = lambda t: t
    run_dv(target)
    llm.calls.clear()
    for _ in range(2):
        imported(again(target), source)
        run_dv(target)
    assert stages(llm) == []


def test_an_answer_about_a_test_case_of_the_plan_before_is_not_about_the_imported_one_of_its_number(target, source, llm):
    llm.vlsit_tb_plans = [[{**PLAN[0], "name": "mine_a"}, {**PLAN[1], "name": "mine_b"}]]
    run_dv(target)
    eng = again(target)
    tb_question(eng, "Q-TB1", ["TC-002"])
    eng.answer("Q-TB1", "no, b is dropped")
    run_dv(eng)
    llm.calls.clear()
    imported(again(target), source)
    log = run_dv(target)
    assert stages(llm) == [] and "TC-001, TC-002: imported — checked and kept" in log


def test_an_answer_about_a_test_case_that_is_replaced_by_one_of_its_name_is_about_that_one_too(target, source, llm, top_change):
    """y planned the same two tests itself: the answer about its TC-002 is not in x's file of that name. The one about tb_top.sv costs a small session."""
    llm.vlsit_tb_plans = [[dict(c) for c in PLAN]]
    run_dv(target)
    for q, concerns in (("Q-TB1", ["TC-002"]), ("Q-TB2", ["tb_top"])):
        tb_question(again(target), q, concerns)
        again(target).answer(q, "no, b is dropped")
        top_change["edit"] = lambda t: t
        run_dv(target)
    llm.calls.clear()
    imported(again(target), source)
    log = run_dv(target)
    assert stages(llm) == ["tb_top_change", "tb_g1"] and written(llm) == [TC2]
    assert any(x.startswith("updating tb_top.sv: imported; answer Q-TB2 applies") for x in log)
    assert any(x.startswith("TC-002: imported; answer Q-TB1 applies") for x in log)


# -- this project's own testbench, imported in place ---------------------------------------------------------------------------------------


def pulled(target, llm, tmp_path, planner, reqs: dict[str, str]) -> None:
    """Another checkout of y changes its requirements, plans and writes; y pulls its files. y's `.q3tui/` is not part of that."""
    mate = tmp_path / "mate"
    shutil.copytree(target.project.root, mate)
    set_reqs(mate, reqs)
    planner.append({"test_cases": [{**c, "description": f"{c['description']}, later"} for c in PLAN], "changed": ["TC-001", "TC-002"]})
    run_dv(Engine(Project.open(mate)))
    for c in PLAN:  # (the fake writer puts REQ-001 in every first line)
        f = mate / "src" / "tb" / "tests" / f"tc_{c['tc_id'][3:]}_{c['name']}.sv"
        f.write_text("\n".join([first_line(c), *f.read_text().splitlines()[1:], "// later"]) + "\n")
    for d in ("schemas", "src"):
        shutil.rmtree(target.project.root / d)
        shutil.copytree(mate / d, target.project.root / d)
    llm.calls.clear()


def test_files_another_checkout_brought_up_to_date_are_taken_in_place_whatever_the_records_here_say(target, source, llm, tmp_path, planner):
    imported(target, source)
    run_dv(target)
    pulled(target, llm, tmp_path, planner, {k: f"{v}, one cycle later" for k, v in REQS.items()})
    Ops(again(target)).import_files("tb", "src/tb")
    log = run_dv(target)
    assert stages(llm) == [] and "TC-001, TC-002: imported — checked and kept" in log


def test_a_file_another_checkout_left_as_it_was_for_a_new_plan_entry_is_not_written_again(target, source, llm, tmp_path, planner):
    """Its tb ran for the plan there is now (selected_testplan.json) and had nothing to change in TC-002: the record here is the one that is old."""
    imported(target, source)
    run_dv(target)
    pulled(target, llm, tmp_path, planner, {**REQS, "REQ-002": "b is registered, and cleared by the flush"})
    f = tb_dir(target) / "tests" / TC2
    f.write_text(f.read_text().replace("// later\n", ""))
    Ops(again(target)).import_files("tb", "src/tb")
    run_dv(target)
    assert stages(llm) == []


def test_an_import_in_place_keeps_where_each_test_case_comes_from(with_own, source, llm, planner, tmp_path):
    """A checkout knows from test_plan.json which test cases came with x: x imported there again leaves the one made here, and the entry changed here."""
    again(with_own).request_change("testplan", "TC-002 also checks the flush")
    planner.append({"test_cases": [PLAN[0], {**PLAN[1], "description": "b and the flush"}, {**OWN, "tc_id": "TC-003"}], "changed": ["TC-002"]})
    run_dv(with_own)
    want = {"TC-001": "imported-kept", "TC-002": "imported-changed", "TC-003": "new"}
    files = {"TC-001": "imported-kept", "TC-002": "written", "TC-003": "new"}

    def file_origins(eng):
        return {t: c.get("origin") for t, c in selected(eng).items()}

    assert origins(with_own) == want and file_origins(with_own) == files
    root = tmp_path / "clone"
    shutil.copytree(with_own.project.root, root, ignore=shutil.ignore_patterns(".q3tui", "build"))
    for name, line in ((TC2, "// TC-002 | REQ-002"), (OWN_FILE, "// TC-003 | REQ-004")):  # (the fake writer puts REQ-001 in every first line)
        f = root / "src" / "tb" / "tests" / name
        f.write_text(line + "\n" + f.read_text().split("\n", 1)[1])
    llm.calls.clear()
    eng = Engine(Project.open(root))
    Ops(eng).import_files("tb", "src/tb")
    run_dv(eng)
    assert stages(llm) == [] and origins(eng) == want and file_origins(eng) == files
    imported(again(eng), source)
    run_dv(eng)
    assert origins(eng) == want and own_is_there(eng) and not [c for c in llm.calls if c.name == "tb_plan"]
    assert file_origins(eng) == files and written(llm) == [TC2]  # (x's TC-002 is not for the entry here: written again)


def test_a_project_s_own_testbench_taken_in_place_comes_from_nowhere_else(target, llm, tmp_path):
    llm.vlsit_tb_plans = [[dict(c) for c in PLAN]]
    run_dv(target)
    root = tmp_path / "clone"
    shutil.copytree(target.project.root, root, ignore=shutil.ignore_patterns(".q3tui", "build"))
    for c in PLAN:
        f = root / "src" / "tb" / "tests" / f"tc_{c['tc_id'][3:]}_{c['name']}.sv"
        f.write_text("\n".join([first_line(c), *f.read_text().splitlines()[1:]]) + "\n")
    llm.calls.clear()
    eng = Engine(Project.open(root))
    Ops(eng).import_files("tb", "src/tb")
    run_dv(eng)
    assert stages(llm) == [] and not any("origin" in c for c in [*plan_file(eng)["test_cases"], *selected(eng).values()])


def test_a_changed_requirement_that_waits_is_not_lost_when_a_project_imports_its_own_testbench(target, source, llm, planner):
    imported(target, source)
    run_dv(target)
    set_reqs(target.project.root, {**REQS, "REQ-002": "b is registered, and cleared by the flush"})
    for _ in range(2):
        Ops(again(target)).import_files("tb", "src/tb")
    planner.append({"test_cases": [PLAN[0], {**PLAN[1], "description": "b, and the flush"}], "changed": ["TC-002"]})
    log = run_dv(target)
    assert "REQ-002 changed: b is registered, and cleared by the flush" in llm.calls[0].prompt and written(llm) == [TC2]
    assert any(x.startswith("TC-002: ") and "REQ-002 changed" in x for x in log)


def test_what_waits_is_not_lost_either_when_no_run_had_ended_before_the_import_in_place(target, llm, monkeypatch):
    """The first run wrote TC-001 and stopped at TC-002; an answer about TC-001 came, then the project imported its own testbench."""
    target.project.save_config_values({"tb": {"tests_per_agent": 1, "parallel": 1}})
    llm.vlsit_tb_plans = [[dict(c) for c in PLAN]]
    from q3tui.llm import runtime

    async def second_fails(stage, cfg, emit):
        if stage.name == "tb_g2":
            raise runtime.StageError("no connection")
        return await llm(stage, cfg, emit)

    monkeypatch.setattr(runtime, "run_stage", second_fails)
    with pytest.raises(Exception, match="no connection|TaskGroup"):
        run_dv(target)
    go_on(monkeypatch, llm)
    tb_question(again(target), "Q-TB1", ["TC-001"])
    again(target).answer("Q-TB1", "yes, also then")
    Ops(again(target)).import_files("tb", "src/tb")
    log = run_dv(target)
    assert written(llm) == [TC1, TC2] and "TC-001: answer Q-TB1 applies" in log


def test_importing_in_place_a_second_time_takes_nothing_for_done_that_came_since(target, source, llm, tmp_path, planner):
    """A checkout takes its testbench, gets an answer and another requirement text, and imports once more before anything ran."""
    imported(target, source)
    run_dv(target)
    root = tmp_path / "clone"
    shutil.copytree(target.project.root, root, ignore=shutil.ignore_patterns(".q3tui", "build"))
    llm.calls.clear()
    eng = Engine(Project.open(root))
    Ops(eng).import_files("tb", "src/tb")
    tb_question(again(eng), "Q-TB1", ["TC-001"])
    again(eng).answer("Q-TB1", "yes, also then")
    set_reqs(root, {**REQS, "REQ-002": "b is registered, and cleared by the flush"})
    Ops(again(eng)).import_files("tb", "src/tb")
    planner.append({"test_cases": [PLAN[0], {**PLAN[1], "description": "b, and the flush"}], "changed": ["TC-002"]})
    log = run_dv(eng)
    assert stages(llm) == ["tb_plan", "tb_g1"] and written(llm) == [TC1, TC2]
    assert any(x.startswith("TC-001: imported; answer Q-TB1 applies") for x in log) and any(x.startswith("TC-002: imported; ") and "REQ-002 changed" in x for x in log)


# -- what the source project had not done yet ----------------------------------------------------------------------------------------------


def test_a_file_the_plan_of_the_source_does_not_name_is_left_out(target, source, llm, planner):
    """x dropped TC-003 from its plan and did not run tb again: the file lies there still. y has a test case of that name for another requirement."""
    f = source / "src" / "tb" / "tests" / TC1
    f.with_name(OWN_FILE).write_text(f.read_text().replace("tc_001_a_reg", "tc_003_c_reg").replace("TC-001 | REQ-001, REQ-003", "TC-003 | REQ-004"))
    set_reqs(target.project.root, {**REQS, "REQ-004": "c is registered twice"})
    assert f"tests/{OWN_FILE}" in imported(target, source).split("left out (")[1]
    assert not (tb_dir(target) / "tests" / OWN_FILE).exists()
    planner.append({"test_cases": [*PLAN, OWN], "changed": []})
    run_dv(target)
    assert written(llm) == [OWN_FILE]


def test_a_test_case_behind_its_requirement_is_written_also_when_a_req_map_names_it(target, source, llm, tmp_path, planner):
    set_reqs(source, {**REQS, "REQ-002": "b is registered, and cleared by the flush"})
    planner.append({"test_cases": PLAN, "changed": []})
    run_step(Engine(Project.open(source)), "testplan")
    llm.calls.clear()
    set_reqs(target.project.root, {"REQ-010": "the A input is captured", "REQ-011": "the B input is captured, and cleared by the flush",
                                   "REQ-012": "both are tied in the top"})
    (tmp_path / "map.json").write_text(json.dumps({"REQ-001": "REQ-010", "REQ-002": "REQ-011", "REQ-003": "REQ-012"}))
    assert "not up to date in its own project, written again here: TC-002" in imported(target, source, req_map=str(tmp_path / "map.json"))
    log = run_dv(target)
    assert written(llm) == [TC2] and any("TC-002: imported; REQ-011 changed" in x for x in log)


def test_a_plan_behind_the_requirements_of_its_project_is_updated_here(target, source, llm, planner):
    """x changed REQ-002 and ran nothing since: its plan is for the old text, which its records still have."""
    new = {**REQS, "REQ-002": "b is registered, and cleared by the flush"}
    set_reqs(source, new)
    set_reqs(target.project.root, new)
    assert "another text here: REQ-002" in imported(target, source)
    planner.append({"test_cases": [PLAN[0], {**PLAN[1], "description": "b, and the flush"}], "changed": ["TC-002"]})
    run_dv(target)
    assert stages(llm) == ["tb_plan", "tb_g1"] and written(llm) == [TC2]


def test_what_waits_for_the_next_run_of_the_source_is_said(target, source, llm):
    eng = Engine(Project.open(source))
    tb_question(eng, "Q-TB1", ["TC-002"])
    eng.answer("Q-TB1", "no, b is dropped")
    again(eng).request_change("tb", "[tb:TC-001] also check the reset value")
    text = imported(target, source)
    assert "waits for the next run of its tb step" in text and "Q-TB1" in text and "also check the reset value" in text
    run_dv(target)
    assert stages(llm) == []  # (what it would say is not known to the writers here)


# -- files that are no text ----------------------------------------------------------------------------------------------------------------


def test_a_document_next_to_the_test_cases_does_not_stand_in_the_way(target, source, llm):
    for name in ("protocol.pdf", "notes.docx"):
        (source / "src" / "tb" / "tests" / name).write_bytes(b"%PDF-1.4\n\xe2\xe3\xcf\xd3\x00")
    (source / "src" / "tb" / "old_bfm.svh").write_bytes("// 5 µs\n".encode("latin-1"))  # (a helper nobody reads as text here)
    imported(target, source)
    run_dv(target)
    assert stages(llm) == [] and origins(target) == {"TC-001": "imported-kept", "TC-002": "imported-kept"}
