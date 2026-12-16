"""FR-14: the files of child projects are named in the inputs hashes by the child as `child_projects` writes it, not by their absolute path:
a copy of an integration project and its children in the same layout (another checkout, the gate's scratch copy that links the children)
leaves every step as it is. Records from before: kept where the steps ran, `q3tui rekey [--from]` writes them anew."""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import anyio
from click.testing import CliRunner

from q3tui.core.cli import main
from q3tui.core.project import Project
from q3tui.flows.rtl.lib import children
from q3tui.pipeline.base import StepContext, StepDef
from q3tui.pipeline.engine import Engine
from tests.test_rtl_children import CHA, _cha_chb, _par_spec, _parse_project, make_parent, parse_llm  # noqa: F401 (fixture)
from tests.test_rtl_gen import llm, run_step, tools_dir  # noqa: F401 (fixtures)


def _rtl_par(root: Path, tools_dir: Path, llm) -> Engine:
    """FR-01 §8 under `root`: ../cha, ../chb and the parent par, its rtl step run."""
    _cha_chb(root)
    eng = make_parent(root, tools_dir, ["../cha", "../chb/"])
    llm.vlsit_modules = {"m_par_top": {"reqs": ["REQ-001"], "children": ["m_cha_top", "m_chb_top"]}}
    run_step(eng, "rtl")
    assert eng.evaluate(eng.by_name["rtl"]).status == "done"
    return eng


def _copy(src: Path, dest: Path, names=("par", "cha", "chb")) -> Path:
    """The parent and its children copied to `dest` (the same layout); the parent's copy."""
    for n in names:
        shutil.copytree(src / n, dest / n, symlinks=True)
    return dest / "par"


def _status(par: Path, step: str) -> str:
    eng = Engine(Project.open(par))
    return eng.evaluate(eng.by_name[step]).status


def _recorded(par: Path, step: str) -> str:
    return json.loads((par / ".q3tui/pipeline.json").read_text())["steps"][step]["inputs_hash"]


def _as_before_fr14(eng: Engine, step: str) -> str:
    """The step's record as Q3TUI recorded it before FR-14 (the child files by their absolute path), saved; that hash."""
    old = eng.inputs_hash(eng.by_name[step], names=[])
    assert old != eng.state.steps[step].inputs_hash
    eng.state.steps[step].inputs_hash = old
    eng.save()
    return old


def test_child_files_are_named_by_the_option(tmp_path, tools_dir, llm):
    eng = _rtl_par(tmp_path, tools_dir, llm)
    keys = set(eng._hash_files(eng.by_name["rtl"].inputs(eng)))
    assert {"../cha/q3tui.yaml", "../cha/src/rtl/filelist.f", "../cha/src/rtl/m_cha_top.sv", "../chb/src/rtl/m_chb_top.sv"} <= keys
    assert not [k for k in keys if k.startswith("/")]
    assert "src/rtl/m_cha_top.sv" in keys  # (the copy here: a file of this project, named as before)


def test_hash_names_follow_the_entries_as_written(tmp_path):
    for n in ("cha", "chb", "chc"):
        (tmp_path / n).mkdir()
    par = tmp_path / "par"
    par.mkdir()
    (par / "q3tui.yaml").write_text(f"pipeline: {{flow: spec, step_options: {{rtl: {{child_projects: [../cha/, './../chb', {tmp_path / 'chc'}]}}}}}}\n")
    eng = Engine(Project.open(par))
    names = {name for _, name in children.hash_names(eng)}
    assert names == {"../cha", "../chb", (tmp_path / "chc").as_posix()}
    then = {root.name: name for root, name in children.hash_names(eng, Path("/old/ws/par"))}
    assert then == {"cha": "/old/ws/cha", "chb": "/old/ws/chb", "chc": (tmp_path / "chc").as_posix()}
    nested = tmp_path / "par2"
    nested.mkdir()
    (tmp_path / "cha" / "sub").mkdir()
    (nested / "q3tui.yaml").write_text("pipeline: {flow: spec, step_options: {rtl: {child_projects: [../cha, ../cha/sub]}}}\n")
    e2 = Engine(Project.open(nested))
    assert e2._key(tmp_path / "cha" / "sub" / "f.sv") == "../cha/sub/f.sv"  # (the deepest child: its own name)
    assert [n for _, n in children.hash_names(e2)] == ["../cha/sub", "../cha"]


def test_a_copy_with_its_children_in_the_same_layout_is_up_to_date(tmp_path, tools_dir, llm):
    """FR-14 §4.1: the parent and its children copied elsewhere, deeper (another checkout): the rtl step is done there."""
    _rtl_par(tmp_path / "a", tools_dir, llm)
    par = _copy(tmp_path / "a", tmp_path / "b" / "deeper")
    assert _status(par, "rtl") == "done"


def test_a_gate_copy_with_links_to_the_children_is_up_to_date(tmp_path, tools_dir, llm):
    """The gate's scratch copy (FX1B CR-48): the parent alone copied, each child a link at its place beside it."""
    _rtl_par(tmp_path / "a", tools_dir, llm)
    work = _copy(tmp_path / "a", tmp_path / "work")  # (the checkout whose project is checked: not where the steps ran)
    gate = tmp_path / "gate"
    shutil.copytree(work, gate / "par", symlinks=True)
    for n in ("cha", "chb"):
        (gate / n).symlink_to(work.parent / n)
    assert _status(gate / "par", "rtl") == "done"


def test_a_changed_child_file_in_the_copy_makes_its_readers_stale(tmp_path, tools_dir, llm):
    """FR-14 §4.2."""
    _rtl_par(tmp_path / "a", tools_dir, llm)
    par = _copy(tmp_path / "a", tmp_path / "b")
    (par.parent / "cha/src/rtl/m_cha_top.sv").write_text(CHA + "// changed\n")
    assert _status(par, "rtl") == "stale"
    assert _status(tmp_path / "a" / "par", "rtl") == "done"  # (the original's children are as they were)


def test_parse_reads_the_child_filelists_by_their_names(tmp_path, parse_llm):
    """parse (spec flow): the children's filelists, named by the child; a copy elsewhere is up to date, a changed filelist is not."""
    eng = _parse_project(tmp_path / "a")
    parse_llm.vf.parsed.append(_par_spec())
    anyio.run(lambda: eng.run_step(eng.by_name["parse"]))
    assert "../cha/src/rtl/filelist.f" in eng._hash_files(eng.by_name["parse"].inputs(eng))
    par = _copy(tmp_path / "a", tmp_path / "b" / "c", names=("par", "cha"))
    assert _status(par, "parse") == "done"
    fl = par.parent / "cha/src/rtl/filelist.f"
    fl.write_text(fl.read_text() + "// a comment\n")
    assert _status(par, "parse") == "stale"


def test_a_record_with_absolute_child_names_stays_done_where_it_was_made(tmp_path, tools_dir, llm):
    """FR-14 §4.3: a step recorded before FR-14, in its place: done, taken as read (pipeline.json is not written); a changed child file is
    still stale."""
    eng = _rtl_par(tmp_path, tools_dir, llm)
    par = eng.project.root
    old = _as_before_fr14(eng, "rtl")
    e2 = Engine(Project.open(par))
    assert e2.evaluate(e2.by_name["rtl"]).status == "done"
    e2.save()
    assert _recorded(par, "rtl") == old
    (tmp_path / "chb/src/rtl/m_chb_top.sv").write_text("// another chb\n" + (tmp_path / "chb/src/rtl/m_chb_top.sv").read_text())
    assert _status(par, "rtl") == "stale"


def test_rekey_writes_the_new_names_and_a_copy_is_then_up_to_date(tmp_path, tools_dir, llm):
    """`rekey` where the steps ran: the record gets the hash of now (only it), and the copy made afterwards is up to date; again: nothing."""
    eng = _rtl_par(tmp_path / "a", tools_dir, llm)
    par = eng.project.root
    before = json.loads((par / ".q3tui/pipeline.json").read_text())
    new = before["steps"]["rtl"]["inputs_hash"]
    _as_before_fr14(eng, "rtl")
    assert _status(_copy(tmp_path / "a", tmp_path / "early"), "rtl") == "stale"  # (copied with the old names: other paths there)
    assert Engine(Project.open(par)).rekey() == ["rtl"]
    after = json.loads((par / ".q3tui/pipeline.json").read_text())
    assert after == before  # (the hash of now, nothing else)
    assert _recorded(par, "rtl") == new and Engine(Project.open(par)).rekey() == []
    assert _status(_copy(tmp_path / "a", tmp_path / "later"), "rtl") == "done"


def test_rekey_from_the_place_the_steps_ran_in(tmp_path, tools_dir, llm):
    """A copy made before the upgrade (the main checkout): `q3tui rekey --from <where it ran>` takes its old names there; `rekey` alone finds
    nothing (other paths here); a record that is not up to date under the old names is left as it is."""
    eng = _rtl_par(tmp_path / "a", tools_dir, llm)
    _as_before_fr14(eng, "rtl")
    par = _copy(tmp_path / "a", tmp_path / "main")
    runner = CliRunner()
    r = runner.invoke(main, ["-C", str(par), "rekey"])
    assert r.exit_code == 0, r.output
    assert "nothing to re-record" in r.output and _status(par, "rtl") == "stale"
    stale = _copy(tmp_path / "a", tmp_path / "edited")
    (stale.parent / "cha/src/rtl/m_cha_top.sv").write_text(CHA + "// changed\n")
    r = runner.invoke(main, ["-C", str(stale), "rekey", "--from", str(tmp_path / "a" / "par")])
    assert "nothing to re-record" in r.output and _status(stale, "rtl") == "stale"
    r = runner.invoke(main, ["-C", str(par), "rekey", "--from", str(tmp_path / "a" / "par")])
    assert r.exit_code == 0, r.output
    assert "rtl: re-recorded rtl" in r.output and _status(par, "rtl") == "done"


class _Outside(StepDef):
    """A step that reads a file outside its project (not a child's, not Q3TUI's): `options.file`."""

    name = kind = "outside"

    def inputs(self, engine):
        return [Path(self.options["file"])]

    def outputs(self, engine):
        p = engine.project.root / "out.txt"
        return [p] if p.is_file() else []

    async def run(self, ctx: StepContext) -> None:
        (ctx.project.root / "out.txt").write_text(Path(self.options["file"]).read_text())


def test_status_names_the_inputs_hashed_by_their_absolute_path(tmp_path):
    """FR-14 R3: an input outside the project, Q3TUI and the child projects keeps its absolute path as its name; a step out of date says
    which of its inputs are named so (at another place, a copy of them is another input)."""
    lib = tmp_path / "lib" / "cells.lib"
    lib.parent.mkdir()
    lib.write_text("v1\n")
    root = tmp_path / "p"
    root.mkdir()
    (root / "q3tui.yaml").write_text("{}\n")
    step = _Outside()
    step.options = {"file": str(lib)}
    eng = Engine(Project.open(root), steps=[step])
    anyio.run(lambda: eng.run_step(step))
    assert eng.evaluate(step).status == "done" and eng.path_dependent_inputs(step) == [str(lib)]
    lib.write_text("v2\n")
    view = eng.evaluate(step)
    assert view.status == "stale" and view.detail == f"inputs hashed by absolute path: {lib}"
