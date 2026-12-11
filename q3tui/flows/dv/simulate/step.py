"""dv step `simulate`: run the tests of the testbench against the released RTL (docs/spec/dv-flow.md). `uvm` kind (docs/spec/dut-dv.md):

The smoke test and, with `uvm_vip.semantic.scope: all`, every directed test whose body the agent implemented, run with the tool role `run_uvm` on the simv the
`tb` step built. The status of every run comes from the simulator log only (rules DUT-DV-012, 023): exit code 0, zero UVM_ERROR and UVM_FATAL, a PASS result line
for the test and no DV_TODO announced; a test that ran clean but made no check is INCOMPLETE, never a PASS. `schemas/dv_evidence.json` records every run that
happened, `reports/dv_test_results.md` lists the tests with the ones not run. No LLM stage; a failure is a finding about the DUT or the testbench, never a reason
to change the expected behavior. The options are the `tb` step's.
"""

from __future__ import annotations

from pathlib import Path

from q3tui.flows.spec.lib import artifacts
from q3tui.flows.spec.lib.base import VlsitStep
from q3tui.pipeline.base import StepContext


class SimulateStep(VlsitStep):
    name = "simulate"
    title = "Simulation"
    deps = ("tb",)  # (+ prepare in the dv flow: its skill.md)
    tool_roles = ("run", "run_uvm")  # run: the plain testbench's tests (+TC=<id>); run_uvm: the UVM tests (+UVM_TESTNAME)

    def _plain(self, engine) -> bool:
        from q3tui.flows.dv import uvm

        return uvm.testbench_kind(uvm.tb_options(engine)) == "plain"

    # -- files -------------------------------------------------------------------------------------

    def inputs(self, engine) -> list[Path]:
        # the DUT too (FR-13 C): the tests ran on the RTL as it was; a changed RTL with the same testbench is another design to simulate
        return [*self._testbench_inputs(engine), *self.dut_files(engine)]

    def _testbench_inputs(self, engine) -> list[Path]:
        from q3tui.flows.dv import uvm

        tb = engine.by_name["tb"]
        if self._plain(engine):
            prep = [artifacts.path(engine.project, "sw_manifest.json")] if "prepare" in engine.by_name else []
            return [*tb.outputs(engine), *prep]  # (the testbench and the plan with its compile result; the test programs prepare made)
        return [artifacts.path(engine.project, "verification_contract.json"), *uvm.tb_files(tb, engine)]  # (the testbench and what it was integrated with)

    def dut_files(self, engine) -> list[Path]:
        """The RTL the testbench is compiled with (the `tb` step's: plain, the files of src/rtl/filelist.f and that file; UVM, the RTL folder of
        its integration)."""
        tb = engine.by_name["tb"]
        if self._plain(engine):
            from q3tui.flows.dv.plain import gen as tb_gen

            rtl = tb.lay(engine).rtl
            return [*tb_gen.rtl_files(engine.project.root, rtl), rtl / "filelist.f"]
        return list(tb._rtl_files(engine)) if hasattr(tb, "_rtl_files") else []

    def inputs_before(self, engine) -> list[Path]:
        """Before FR-13 C a simulation was recorded with the testbench's files only."""
        return self._testbench_inputs(engine)

    def kept_on_upgrade(self, engine, rec) -> bool:
        """A simulation recorded before the RTL was its input holds when the DUT is the one it ran on (FR-13 C2: never a simulation older than the
        RTL). The evidence, the first one there is: `tb`, which takes the same RTL (by content), is up to date and the simulation ran after its last
        run (the tests ran on the RTL tb compiled, the RTL as it is now); else the DUT's content now is its content in the version of Q3TUI's
        history that was current when the simulation started (`started` of schemas/dv_test_results.json, plain; else when it was recorded); else,
        without a history, no DUT file was written after it started."""
        from datetime import datetime

        from q3tui.core import history

        def when(text) -> float | None:
            try:
                return datetime.fromisoformat(str(text)).timestamp()
            except (TypeError, ValueError):
                return None

        tb, tb_rec = engine.by_name.get("tb"), engine.state.steps.get("tb")
        if (tb is not None and tb_rec is not None and tb_rec.status == "done" and None not in (when(tb_rec.finished), when(rec.finished))
                and when(tb_rec.finished) <= when(rec.finished) and tb_rec.inputs_hash == engine.inputs_hash(tb)):
            return True
        times = {t: str(text) for text in (rec.finished, (artifacts.read(engine.project, "dv_test_results.json") or {}).get("started"))
                 if (t := when(text)) is not None}
        if not times:
            return False
        start = min(times)
        files = [p for p in self.dut_files(engine) if p.is_file()]
        try:
            rev = history.version_at(engine.project, times[start])
            if rev:
                return not history.changed_since(engine.project, rev, [engine._key(p) for p in files])
        except history.HistoryError:
            pass
        return all(p.stat().st_mtime <= start for p in files)

    def outputs(self, engine) -> list[Path]:
        from q3tui.flows.dv import uvm

        return uvm.simulate_files(self, engine)

    def reset_files(self, engine) -> list[Path]:
        return [*self.outputs(engine), *super().reset_files(engine)]

    def missing_input(self, engine) -> str | None:
        if self._plain(engine):
            from q3tui.flows.dv.plain import simulate as plain_sim

            return plain_sim.missing_input(engine)
        from q3tui.flows.dv import uvm

        problem = uvm.input_problem(uvm.tb_options(engine), engine.project.root)
        if problem:
            return problem
        contract, why = uvm.frozen_inputs(engine.project)
        if contract is None:
            return why
        if not artifacts.path(engine.project, "dut_integration.json").is_file():
            return "the testbench is not integrated with the RTL yet (step tb: schemas/dut_integration.json)"
        return None

    # -- run -------------------------------------------------------------------------------------------

    async def run(self, ctx: StepContext) -> None:
        from q3tui.flows.dv import uvm

        if self._plain(ctx.engine):
            from q3tui.flows.dv.plain import simulate as plain_sim

            return await plain_sim.run(self, ctx)
        await uvm.run_simulate(self, ctx)
