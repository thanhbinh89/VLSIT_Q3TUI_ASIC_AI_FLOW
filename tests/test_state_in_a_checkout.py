"""FR-DDR-02: a project checked out at another place with its state file and its import records (what to keep in git: docs/spec/project-layout.md
"A project in git") goes on from where it was: nothing that was done runs again, and the folder imported from stays denied. The records name that folder
relative to the project, so they read the same there. Fake LLM and fake tools only."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import anyio

from q3tui.core import history
from q3tui.core.ops import Ops
from q3tui.core.project import Project
from q3tui.llm import runtime
from q3tui.pipeline.engine import Engine
from tests.fakes import FakeLLM, use_test_flow
from tests.test_dv_plain import llm, tools_dir  # noqa: F401 - fixtures
from tests.test_dv_tb_import import PLAN, REQS, imported, project, run_dv, run_tb, set_reqs, source, stages, target  # noqa: F401 - fixtures
from tests.test_import import reference
from tests.test_rtl_gen import make_engine, run_step


def checkout(src: Path, dest: Path) -> Engine:
    """The project `src` as git has it, at another place: no build/, and of .q3tui/ the state file and the import records only."""
    shutil.copytree(src, dest, ignore=shutil.ignore_patterns(".q3tui", "build"))
    (dest / ".q3tui").mkdir()
    shutil.copy2(src / ".q3tui" / "pipeline.json", dest / ".q3tui")
    if (src / ".q3tui" / "imports").is_dir():
        shutil.copytree(src / ".q3tui" / "imports", dest / ".q3tui" / "imports")
    return Engine(Project.open(dest))


def statuses(eng: Engine) -> dict[str, str]:
    return {v.name: v.status for v in Engine(Project.open(eng.project.root)).status()}


def records(eng: Engine) -> str:
    return "\n".join(f.read_text() for f in sorted((eng.project.state_dir / "imports").iterdir()))


# -- the records ---------------------------------------------------------------------------------------------------------------------------


def test_a_testbench_s_record_names_the_project_it_came_from_relative_to_this_one(target, source, tmp_path):
    imported(target, source)
    rec = target.import_record("tb")
    assert (rec["source"], rec["project"], rec["plan"]["file"]) == ("../x/src/tb", "../x", "../x/schemas/test_plan.json")
    assert str(tmp_path) not in records(target)


def test_the_rtl_s_record_names_the_folder_relative_to_the_project(tmp_path, tools_dir, llm):
    (tmp_path / "y").mkdir()
    eng = make_engine(tmp_path / "y", tools_dir)
    reference(tmp_path / "y" / "ref" / "demo")
    Ops(eng).import_files("all", "ref/demo")
    assert eng.import_record("rtl")["source"] == "ref/demo" and str(tmp_path) not in records(eng)


# -- a checkout at another place -----------------------------------------------------------------------------------------------------------


def test_the_dv_flow_goes_on_in_a_checkout_without_the_llm(target, source, llm, tmp_path):
    imported(target, source)
    run_dv(target)
    here = statuses(target)
    assert here["testplan"] == here["tb"] == "done"
    there = checkout(target.project.root, tmp_path / "elsewhere" / "deeper" / "y")
    assert statuses(there) == here
    llm.calls.clear()
    log = run_dv(there)
    assert stages(llm) == [] and "test cases: 0 to write, 2 kept" in log


def test_the_rtl_flow_is_up_to_date_in_a_checkout(tmp_path, tools_dir, llm):
    (tmp_path / "y").mkdir()
    eng = make_engine(tmp_path / "y", tools_dir)
    reference(tmp_path / "x" / "demo")
    Ops(eng).import_files("rtl", str(tmp_path / "x" / "demo"))
    run_step(eng, "rtl")
    here = statuses(eng)
    assert here["rtl"] == "done"
    assert statuses(checkout(tmp_path / "y", tmp_path / "elsewhere" / "y")) == here


def test_a_folder_imported_from_inside_the_project_stays_denied_in_a_checkout(tmp_path, tools_dir, llm, source):
    """The reference project inside this one has the RTL: the testbench stages may read it in no checkout."""
    eng = project(tmp_path / "y", tools_dir)
    ref = tmp_path / "y" / "ref" / "x"
    shutil.copytree(source, ref, ignore=shutil.ignore_patterns(".q3tui", "build"))
    imported(eng, ref)
    there = checkout(tmp_path / "y", tmp_path / "elsewhere" / "y")
    ref = there.project.root / "ref" / "x"
    assert set(there.import_sources()) == {ref / "src" / "tb", ref}
    set_reqs(there.project.root, {**REQS, "REQ-004": "c is registered"})
    llm.vlsit_tb_plans = [[*PLAN, {"tc_id": "", "name": "c_reg", "description": "c", "req_ids": ["REQ-004"]}]]
    run_tb(there)
    assert stages(llm) == ["tb_plan", "tb_g1"] and all(ref in c.deny_dirs for c in llm.calls)


# -- records from before -------------------------------------------------------------------------------------------------------------------


def test_a_record_that_names_the_folder_by_its_absolute_path_still_denies_it(tmp_path, tools_dir, llm, source):
    eng = project(tmp_path / "y", tools_dir)
    ref = tmp_path / "y" / "ref" / "x"
    shutil.copytree(source, ref, ignore=shutil.ignore_patterns(".q3tui", "build"))
    imported(eng, ref)
    path = eng.import_record_path("tb")
    path.write_text(json.dumps({**eng.import_record("tb"), "source": str(ref / "src" / "tb"), "project": str(ref)}))
    assert set(eng.import_sources()) == {ref / "src" / "tb", ref}


# -- what the state is for -----------------------------------------------------------------------------------------------------------------


def test_a_run_in_the_checkout_marks_the_flow_passed_and_calls_no_llm_as_one_without_the_state_does(tmp_path, monkeypatch):
    """The spec was written from an intent, which is in git too: a checkout without the state cannot tell that nothing changed since."""
    fake = FakeLLM()
    monkeypatch.setattr(runtime, "run_stage", fake)
    here = tmp_path / "y"
    (here / "spec").mkdir(parents=True)
    use_test_flow(here)
    (here / "spec" / "intent.md").write_text("A small FIFO.\n")
    eng = Engine(Project.open(here))
    anyio.run(eng.run)
    eng.approve("spec")
    anyio.run(eng.run)
    assert history.mark(eng.project, "t")

    there = checkout(here, tmp_path / "elsewhere" / "y")
    fake.calls.clear()
    anyio.run(there.run)
    assert fake.calls == [] and history.mark(there.project, "t")
    assert (there.project.spec_dir / "spec.md").read_text() == (here / "spec" / "spec.md").read_text()

    shutil.copytree(here, tmp_path / "bare", ignore=shutil.ignore_patterns(".q3tui", "build"))
    anyio.run(Engine(Project.open(tmp_path / "bare")).run)
    assert fake.calls and fake.calls[0].name == "spec_write"
