"""FR-08 (FX1B isp_raw): several scopes in one change request (R1), a change queued while a run of the flow goes on in another process (R2),
tool processes left by a cancel (R3, R4), a tool-less spec writer that writes tool calls (R5), black-box pins inside generate blocks (R6)."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import anyio
import pytest
from click.testing import CliRunner

from q3tui import flows
from q3tui.core.cli import main
from q3tui.core.config import Config
from q3tui.core.project import Project
from q3tui.llm import runtime
from q3tui.llm.runtime import Stage
from q3tui.pipeline.base import StepDef, StepFailed
from q3tui.pipeline.engine import Engine, EngineError
from q3tui.steps.common import scope_parts, split_feedback
from tests.fakes import FakeLLM, use_test_flow

# -- R1: several scopes in one message ---------------------------------------------------------------------------------------------------------

CR_R4 = """[rtl:m_isp_raw_bpc] Register the defect flags before the median.

[rtl:m_isp_raw_blc] Pipeline the black level subtract (one stage).

[rtl:m_isp_raw_lsc] Split the gain multiply.
"""


def test_r1_each_paragraph_tag_is_a_unit_with_its_own_text():
    assert scope_parts(CR_R4, "rtl") == [("m_isp_raw_bpc", "Register the defect flags before the median."),
                                         ("m_isp_raw_blc", "Pipeline the black level subtract (one stage)."),
                                         ("m_isp_raw_lsc", "Split the gain multiply.")]
    assert scope_parts("[rtl:a] x\n[rtl:b] y", "rtl") == [("a", "x"), ("b", "y")]  # (§4 test 1)


def test_r1_a_leading_run_of_tags_gives_each_the_same_text():
    assert scope_parts("[rtl:a] [rtl:b] z", "rtl") == [("a", "z"), ("b", "z")]
    # CR-R3: five tags in a row, then the text
    assert [u for u, _ in scope_parts("[rtl:g] [rtl:b] [rtl:l] [rtl:m] [rtl:n] Retime.", "rtl")] == ["g", "b", "l", "m", "n"]
    assert scope_parts("[rtl:a]\n[rtl:b] same fix", "rtl") == [("a", "same fix"), ("b", "same fix")]  # (a tag alone on its line)


def test_r1_lists_headings_and_what_is_not_a_scope():
    text = "Timing fixes (DC, −0.47 ns):\n- [rtl:a] retime\n- [rtl:b] split\n"
    assert scope_parts(text, "rtl") == [("a", "Timing fixes (DC, −0.47 ns):\n\nretime"), ("b", "Timing fixes (DC, −0.47 ns):\n\nsplit")]
    assert scope_parts("Fix [rtl:a] and see [rtl:b] too", "rtl") == [(None, "Fix [rtl:a] and see [rtl:b] too")]  # (inside a line: text)
    assert scope_parts("[tb:TC-1] fix it", "rtl") == [(None, "[tb:TC-1] fix it")]  # (another step's tag: as before)
    assert scope_parts("[7:0] data_in becomes\n[15:0]", "rtl") == [(None, "[7:0] data_in becomes\n[15:0]")]  # (a bit range)
    assert scope_parts("[rtl:top] one fix", "rtl") == [("top", "one fix")]  # (the usual one-unit request: as before)


def test_r1_a_multi_tag_request_already_queued_is_split_too():
    by_unit, general = split_feedback([CR_R4, "[rtl:c] alone", "make it faster"], "rtl")
    assert set(by_unit) == {"m_isp_raw_bpc", "m_isp_raw_blc", "m_isp_raw_lsc", "c"} and general == ["make it faster"]


@pytest.fixture
def proj(tmp_path):
    use_test_flow(tmp_path)
    return Project.open(tmp_path)


def test_r1_change_queues_one_request_per_unit_and_the_cli_names_them(proj):
    res = CliRunner().invoke(main, ["-C", str(proj.root), "change", "rtl", "-m", "[rtl:a] x\n\n[rtl:b] y"])
    assert res.exit_code == 0, res.output
    assert "queued change for rtl (units a, b)" in res.output
    assert Engine(Project.open(proj.root)).state.feedback["rtl"] == ["[rtl:a] x", "[rtl:b] y"]
    said = Engine(Project.open(proj.root)).request_change("rtl", "make it faster")
    assert said == "queued change for rtl; it will re-run on the next `run`"  # (no tag: as before)


def test_r1_each_part_is_checked_by_the_step_on_its_own(proj, monkeypatch):
    """A part the step refuses (a child project's module) is refused alone; the others are queued."""
    engine = Engine(proj)
    monkeypatch.setattr(type(engine.by_name["rtl"]), "refuse_change",
                        lambda self, eng, text: "it belongs to ../cha" if text.startswith("[rtl:child]") else None, raising=False)
    said = engine.request_change("rtl", "[rtl:own] fix\n[rtl:child] fix too")
    assert said.startswith("queued change for rtl (unit own)") and "refused: [rtl:child] it belongs to ../cha" in said
    assert engine.state.feedback["rtl"] == ["[rtl:own] fix"]
    assert engine.request_change("rtl", "[rtl:child] only").startswith("refused: it belongs to ../cha")


# -- R2: a change queued while a run of the flow goes on in another process --------------------------------------------------------------------

@pytest.fixture
def live():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield p
    p.kill()
    p.wait()


def _lock(project, flow: str, pid: int, phase: str = "running") -> None:
    project.ensure_state_dir()
    (project.state_dir / f"run.{flow}.lock").write_text(json.dumps({"pid": pid, "started": "2026-12-01T18:48:00", "flow": flow, "phase": phase}))


def test_r2_a_change_during_a_run_is_handed_to_it_not_lost(proj, live):
    state = proj.state_dir / "pipeline.json"
    Engine(proj).save()
    before = state.read_text()
    _lock(proj, "t", live.pid)
    res = CliRunner().invoke(main, ["-C", str(proj.root), "change", "rtl", "-m", "[rtl:m_isp_raw_guard] CR-R7"])
    assert res.exit_code == 0, res.output
    assert f"a run of t is going on in process {live.pid}: it takes the change" in res.output
    assert state.read_text() == before  # (that run owns the state)
    status = CliRunner().invoke(main, ["-C", str(proj.root), "status"])
    assert f"queued for the run going on in process {live.pid}" in status.output and "CR-R7" in status.output

    # that run ends; the next run (here: this process) takes the change before its first step
    live.kill()
    live.wait()
    engine = Engine(Project.open(proj.root))
    assert engine.apply_queued() == 1
    assert engine.state.feedback["rtl"] == ["[rtl:m_isp_raw_guard] CR-R7"]
    assert "CR-R7" in state.read_text() and not engine.queue_path.exists()


def test_r2_the_running_process_takes_a_change_queued_by_another(tmp_path):
    """§4 test 2, second form: a live run in this process; `q3tui change` in another process; the run's next save holds it."""
    project = _tool_project(tmp_path)
    runner = Engine(project)
    runner._take_lock()
    try:
        cli = subprocess.run([sys.executable, "-c", "from q3tui.core.cli import run_cli; run_cli()", "-C", str(tmp_path),
                              "change", "tool", "-m", "t"], capture_output=True, text=True, timeout=120)
        assert cli.returncode == 0, cli.stdout + cli.stderr
        assert f"process {os.getpid()}" in cli.stdout
        assert "t" not in runner.state.feedback.get("tool", [])
        runner.apply_queued()  # (what `_run` does before each step)
        assert runner.state.feedback["tool"] == ["t"]
        assert json.loads((project.state_dir / "pipeline.json").read_text())["feedback"]["tool"] == ["t"]
    finally:
        runner._drop_lock()


def test_r2_an_answer_during_a_run_is_handed_to_it(proj, live, monkeypatch):
    monkeypatch.setattr(runtime, "run_stage", FakeLLM())
    engine = Engine(proj)
    engine.import_intent("fifo")
    assert anyio.run(lambda: engine.run(only="spec")) == "gate"
    qid = next(q["id"] for q in engine.questions() if q["status"] == "open")
    _lock(proj, "t", live.pid)
    watcher = Engine(Project.open(proj.root))
    said = watcher.answer(qid, "wrap")
    assert said.startswith(f"answer to {qid} queued") and str(live.pid) in said
    assert not (proj.schemas_dir / "questions" / "spec.answers.json").is_file()  # (nothing written while that run goes on)
    with pytest.raises(EngineError, match="unknown question"):
        watcher.answer("Q-S99", "x")
    live.kill()
    live.wait()
    taker = Engine(Project.open(proj.root))
    taker.apply_queued()
    assert next(q for q in taker.questions() if q["id"] == qid)["status"] != "open"


def test_r2_commands_that_would_not_be_saved_are_refused(proj, live):
    _lock(proj, "t", live.pid)
    for args in (["approve", "spec"], ["reset", "rtl", "-y"], ["answer", "all"], ["cost", "--reset"]):
        res = CliRunner().invoke(main, ["-C", str(proj.root), *args])
        assert isinstance(res.exception, EngineError), (args, res.output)
        assert f"a run of t is going on in process {live.pid}" in str(res.exception) and "would not be saved" in str(res.exception)


# -- R3 / R4: a cancel stops the tools ----------------------------------------------------------------------------------------------------------

STEP_PY = '''
from pathlib import Path

import anyio

from q3tui.eda.base import run_command
from q3tui.pipeline.base import StepDef


class Step(StepDef):
    title = "Tool"

    async def run(self, ctx):
        root = ctx.project.root
        cmd = (root / "cmd.txt").read_text() if (root / "cmd.txt").is_file() else "true"
        work = root / "build" / "t"
        await anyio.to_thread.run_sync(lambda: run_command(["sh", "-c", cmd], work, work / "tool.log", 3600))
        (root / "done.txt").write_text("done")
'''

# a tool that starts a child and waits for it (like dc_shell under common_shell_exec): both pids written once they run
HANG = "sleep 600 & echo $! > {root}/child.pid; echo $$ > {root}/tool.pid; wait"


def _tool_project(root: Path, cmd: str | None = None) -> Project:
    d = root / "flows" / "fr08"
    (d / "tool" / "md").mkdir(parents=True)
    (d / "FLOW.md").write_text("---\nname: fr08\nsteps: [tool]\n---\nOne step that runs a tool.\n")
    (d / "tool" / "md" / "skill.md").write_text("---\ntitle: Tool\n---\n")
    (d / "tool" / "step.py").write_text(STEP_PY)
    (root / "q3tui.yaml").write_text("pipeline: {flow: fr08}\n")
    if cmd:
        (root / "cmd.txt").write_text(cmd.format(root=root))
    return Project.open(root)


def _wait_for(path: Path, timeout: float = 30.0) -> int:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if path.is_file() and path.read_text().strip():
            return int(path.read_text())
        time.sleep(0.05)
    raise AssertionError(f"{path} never appeared")


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] == "Z"  # (a zombie waiting for init has ended)
    except OSError:
        return True


def test_r3_ctrl_c_stops_the_tool_and_its_children_before_the_process_exits(tmp_path):
    project = _tool_project(tmp_path, HANG)
    p = subprocess.Popen([sys.executable, "-c", "from q3tui.core.cli import run_cli; run_cli()", "-C", str(tmp_path), "run"],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        tool, child = _wait_for(tmp_path / "tool.pid"), _wait_for(tmp_path / "child.pid")
        assert os.getpgid(tool) != os.getpgid(p.pid)  # (the tool runs in a group of its own: the terminal's Ctrl-C never reaches it)
        p.send_signal(signal.SIGINT)
        out, _ = p.communicate(timeout=30)
    finally:
        if p.poll() is None:
            p.kill()
    assert _gone(tool) and _gone(child), out
    assert "tool cancelled" in out and "its tools were stopped" in out
    state = json.loads((project.state_dir / "pipeline.json").read_text())
    assert state["steps"].get("tool", {}).get("status") != "running" and not (tmp_path / "done.txt").exists()
    assert not (project.state_dir / "run.fr08.lock").exists()  # (dropped when the process ended)


def test_r3_sigterm_is_a_cancel_too(tmp_path):
    _tool_project(tmp_path, HANG)
    p = subprocess.Popen([sys.executable, "-c", "from q3tui.core.cli import run_cli; run_cli()", "-C", str(tmp_path), "run"],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        tool, child = _wait_for(tmp_path / "tool.pid"), _wait_for(tmp_path / "child.pid")
        p.terminate()
        out, _ = p.communicate(timeout=30)
    finally:
        if p.poll() is None:
            p.kill()
    assert _gone(tool) and _gone(child) and "tool cancelled" in out, out


def test_r3_a_stop_in_the_tui_stops_the_tool_and_lets_the_next_run_start(tmp_path):
    """The TUI's stop cancels the run's task (Textual's worker.cancel: a native cancel); the process goes on."""
    project = _tool_project(tmp_path, HANG)
    engine = Engine(project)

    async def main_():
        task = asyncio.create_task(engine.run())
        while not ((tmp_path / "tool.pid").is_file() and (tmp_path / "child.pid").is_file()):
            await anyio.sleep(0.05)
        await anyio.sleep(0.2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    t0 = time.monotonic()
    anyio.run(main_)
    assert time.monotonic() - t0 < 20
    assert _gone(int((tmp_path / "tool.pid").read_text())) and _gone(int((tmp_path / "child.pid").read_text()))
    assert engine.state.steps["tool"].status != "running"
    assert not engine.lock_path.exists()  # (the TUI goes on: its lock goes at once)
    from q3tui.eda.base import live_tools

    assert live_tools() == []


def test_r4_a_run_waits_for_a_cancelled_run_that_is_still_ending(tmp_path, live, monkeypatch):
    project = _tool_project(tmp_path)
    _lock(project, "fr08", live.pid, phase="cancelled")
    monkeypatch.setattr(Engine, "WAIT_S", 0.05)
    monkeypatch.setattr(Engine, "CANCEL_WAIT_S", 0.5)
    errors = []
    engine = Engine(project)
    engine.bus.subscribe(lambda e: errors.append(e.data.get("message", "")) if e.kind == "error" else None)
    assert anyio.run(lambda: engine.run()) == "blocked"
    assert any(f"a cancelled run of fr08 (pid {live.pid}) has not ended" in m for m in errors)
    assert not (tmp_path / "done.txt").exists()

    # it ends while the next run waits: that run goes on
    monkeypatch.setattr(Engine, "CANCEL_WAIT_S", 20.0)
    threading.Timer(0.3, live.kill).start()
    logs = []
    engine = Engine(Project.open(tmp_path))
    engine.bus.subscribe(lambda e: logs.append(e.data.get("message", "")) if e.kind == "log" else None)
    assert anyio.run(lambda: engine.run()) == "complete"
    assert (tmp_path / "done.txt").exists() and any("is still ending: waiting for it" in m for m in logs)


def test_r4_a_cancelled_run_saves_nothing_and_does_not_hold_changes(proj, live):
    """While a cancelled run's process ends, it owns nothing: a change is saved at once (not queued for a run that will not take it)."""
    _lock(proj, "t", live.pid, phase="cancelled")
    engine = Engine(proj)
    assert engine.other_run() and engine.owner_run() is None
    assert engine.request_change("rtl", "x") == "queued change for rtl; it will re-run on the next `run`"
    assert json.loads((proj.state_dir / "pipeline.json").read_text())["feedback"]["rtl"] == ["x"]


class _FailsWhileItsToolRuns(StepDef):
    """A step whose check fails while another of its tasks waits for a tool (abandoned on cancel, as fpga_synth / asic_synth wait)."""

    name = kind = "fails"
    title = "Fails"

    async def run(self, ctx):
        from q3tui.eda.base import run_command

        root = ctx.project.root

        async def tool():
            await anyio.to_thread.run_sync(lambda: run_command(["sh", "-c", HANG.format(root=root)], root / "b", root / "b" / "t.log", 3600),
                                           abandon_on_cancel=True)

        async def check():
            while not (root / "child.pid").is_file():
                await anyio.sleep(0.05)
            raise StepFailed("the check failed")

        async with anyio.create_task_group() as tg:
            tg.start_soon(tool)
            tg.start_soon(check)


def test_r3_a_failed_step_leaves_no_tool_of_its_other_tasks(tmp_path):
    engine = Engine(Project.open(tmp_path), steps=[_FailsWhileItsToolRuns()])
    assert anyio.run(lambda: engine.run()) == "failed"
    assert _gone(int((tmp_path / "tool.pid").read_text())) and _gone(int((tmp_path / "child.pid").read_text()))
    assert engine.state.steps["fails"].status == "failed" and "the check failed" in engine.state.steps["fails"].error


def test_r3_stop_tools_stops_only_the_owner_s_tools(tmp_path):
    import contextvars

    from q3tui.eda.base import TOOL_OWNER, live_tools, run_command, stop_tools

    mine, theirs = object(), object()

    def start(owner, name):
        ctx = contextvars.copy_context()
        ctx.run(TOOL_OWNER.set, owner)
        th = threading.Thread(target=ctx.run, args=(run_command, ["sh", "-c", "exec sleep 600"], tmp_path, tmp_path / f"{name}.log", 3600))
        th.start()
        return th

    a, b = start(mine, "a"), start(theirs, "b")
    end = time.monotonic() + 10
    while (not live_tools(mine) or not live_tools(theirs)) and time.monotonic() < end:
        time.sleep(0.02)
    assert len(live_tools(mine)) == 1 and len(live_tools(theirs)) == 1
    assert stop_tools(mine, grace_s=2) == []
    a.join(timeout=10)
    assert not a.is_alive() and live_tools(mine) == [] and len(live_tools(theirs)) == 1
    assert stop_tools(grace_s=2) == []  # (all of them: what the CLI does before it exits)
    b.join(timeout=10)
    assert not b.is_alive() and live_tools() == []


# -- R5: a stage without tools is not invited to read -----------------------------------------------------------------------------------------

def test_r5_a_stage_without_file_tools_gets_no_search_note(tmp_path):
    (tmp_path / "spec").mkdir()
    (tmp_path / "src").mkdir()
    bare = Stage(name="spec_write", system_prompt="WRITER", prompt="p", cwd=tmp_path, builtin_tools=[], deny_dirs=[tmp_path / ".q3tui"])
    sp = runtime.build_options(bare, Config()).system_prompt
    assert "Search (Grep / Glob)" not in sp and "Do not read or search" not in sp
    assert "no file tools" in sp and "never write a tool call as text" in sp
    reader = Stage(name="r", system_prompt="R", prompt="p", cwd=tmp_path, builtin_tools=["Read", "Grep", "Glob"], deny_dirs=[tmp_path / ".q3tui"])
    sp = runtime.build_options(reader, Config()).system_prompt
    assert "Search (Grep / Glob) inside these folders only" in sp and "no file tools" not in sp


def test_r5_the_spec_writer_s_prompt_has_no_reading_instruction(proj, monkeypatch):
    """§4 test 5: spec_write with no reference documents: no tools, and nothing in its request asks it to read files."""
    fake = FakeLLM()
    fake.spec_replies = ['I\'ll look at the project\'s reference folders first.\n<invoke name="Glob">\n<parameter name="pattern">**/*</parameter>']
    monkeypatch.setattr(runtime, "run_stage", fake)
    engine = Engine(proj)
    engine.import_intent("fifo")
    warnings = []
    engine.bus.subscribe(lambda e: warnings.append(e.data.get("message", "")) if e.kind == "warning" else None)
    anyio.run(lambda: engine.run(only="spec"))
    first, retry = fake.calls[0], fake.calls[1]
    assert first.builtin_tools == [] and not first.sdk_tools
    for text in (first.prompt, first.system_prompt):
        assert "Read tool" not in text and "read every listed file" not in text and "Grep" not in text and "Glob" not in text
    assert retry.name == "spec_write" and retry.resume == "sess-1"
    assert "a call of Glob written as text" in retry.prompt and "You have no tools in this task" in retry.prompt
    assert any("a call of Glob written as text; this task has no tools" in w for w in warnings)


def test_r5_ported_documents_that_are_all_inline_ask_for_no_reading():
    from q3tui.steps.spec import prompts

    assert "read every listed file" not in prompts.port_intent("", "<spec file=\"a.md\">x</spec>", to_read=False)
    assert "read every listed file" in prompts.port_intent("", "Specification files to read fully:\n- a.pdf", to_read=True)


# -- R6: black-box pins inside generate blocks ---------------------------------------------------------------------------------------------------

GEN_SV = """\
module mem (input logic clk, input logic [3:0] a, output logic [7:0] q);
  always_ff @(posedge clk) q <= {4'b0, a};
endmodule
module ctx (input logic clk, input logic [3:0] a, output logic [7:0] q);
  mem u_mem (.clk, .a, .q);
endmodule
module top (input logic clk, input logic [3:0] a, output logic [31:0] q);
  for (genvar i = 0; i < 2; i++) begin : gen_rd
    ctx u_ctx (.clk, .a, .q(q[i*8 +: 8]));
  end
  if (1) begin : g_one
    mem u_m2 (.clk, .a, .q(q[23:16]));
  end
  mem u_plain (.clk, .a, .q(q[31:24]));
endmodule
"""


def test_r6_black_box_pins_keep_the_generate_scope(tmp_path):
    from q3tui.flows.sanity.lib import setup as setupmod

    (tmp_path / "top.sv").write_text(GEN_SV)
    (tmp_path / "rtl.f").write_text("top.sv\n")
    des = setupmod.design(tmp_path / "rtl.f", tmp_path, "top")
    assert des is not None
    pins = setupmod.blackbox_pins(des, "top", ["mem"])
    assert pins == [{"module": "mem", "instances": ["gen_rd[0].u_ctx/u_mem", "gen_rd[1].u_ctx/u_mem", "g_one.u_m2", "u_plain"],
                     "inputs": ["a"], "outputs": ["q"]}]
    tcl = setupmod.tcl({"clocks": ["clk"], "blackbox": [{"module": "mem", "clock": "clk"}], "blackbox_pins": pins}, "cdc")
    assert ("set_output_delay -clock {clk} 0 [get_pins {gen_rd[0].u_ctx/u_mem/a gen_rd[1].u_ctx/u_mem/a g_one.u_m2/a u_plain/a}]"
            in tcl)
    assert "set_input_delay -clock {clk} 0 [get_pins {gen_rd[0].u_ctx/u_mem/q gen_rd[1].u_ctx/u_mem/q g_one.u_m2/q u_plain/q}]" in tcl
