# The Sanity flow (`sanity`) — CDC and RDC analysis with a waiver review

A built-in folder flow (`q3tui/flows/sanity/`, `pipeline.flow: sanity` or `q3tui --flow sanity`) that takes the RTL the rtl flow produced
(`src/rtl/`, read only) and the SDC the FPGA and ASIC flows share (`constraints/sdc/`), runs static clock-domain and reset-domain crossing analysis with
Synopsys VC Static, lists every violation in a table, and sorts each one into a waiver, an RTL fix, a spec question, an SDC request or a question
for you. Built like the ASIC flow: code runs the tool and reads its report, one read-only LLM stage reviews, the hand-off goes to the flow that
owns the RTL as change requests. The spec and rtl flows are untouched. GCA is not in this flow (no tool for it yet: it would be a third lane with its
own role).

```
sdc ─► setup [gate: human] ─► cdc ─► cdc_waivers [gate: human] ─► cdc_check          (the two lanes are independent)
                          └─► rdc ─► rdc_waivers [gate: human] ─► rdc_check
```

| Step | Kind | Does | Writes |
|---|---|---|---|
| `sdc` | `sanity.sdc` | the SDC both flows share (below) | `constraints/sdc/*.tcl` (or nothing: yours) |
| `setup` | `sanity.setup` | one read-only LLM stage decides the analysis environment both lanes use (below "The setup"); code checks the names and dry-runs the tool; the gate is your review | `schemas/sanity_setup.json`, `reports/sanity_setup.md` |
| `cdc` / `rdc` | `sanity.cdc` / `sanity.rdc` | tool role `cdc` / `rdc` (`vc_static_shell -f`) runs the script Q3TUI writes; every fatal, error, warning is a violation | `build/sanity/<role>_setup.tcl`, `schemas/<role>_report.json`, the table `reports/<role>_report.md` / `.csv` |
| `cdc_waivers` / `rdc_waivers` | `sanity.<role>_waivers` | one read-only LLM stage (`Read`, `Grep`, `Glob`; `tb/`, `sva/` denied) decides every violation; the gate is your review | `schemas/<role>_waivers.json`, the table again |
| `cdc_check` / `rdc_check` | `sanity.<role>_check` | code only: the tool again with the waivers sourced; fails unless the open violations are exactly the ones not waived | `build/sanity/<role>_waive.tcl`, `schemas/<role>_check.json` |

Top module: `options.top` or `schemas/structured_spec.json` `metadata.top_module`; file list `src/rtl/filelist.f`. A missing tool, or a run that wrote
no report, fails the step ("not run"); it never passes. No violation: the review makes no LLM call.

## The shared SDC

The analysis reads `constraints/sdc/sdc.tcl`, the same file the FPGA and ASIC flows use (`read_sdc`). The `sdc` step is their step:

- With `constraints/sdc/sdc.json` (or none and no `constraints/sdc/sdc.tcl`): the FPGA flow's rendering (`sdc_show`, `sdc_set`, `sdc_add`, … work here too).
- With your own `constraints/sdc/sdc.tcl` and **no** `constraints/sdc/sdc.json`: used as it is; nothing is generated or overwritten.

Resets: `create_reset` for the resets of sdc.json, else the reset inputs of the RTL's top (pyslang), `options.resets` wins. Clocks of an sdc.json without
clock groups become one asynchronous group each: the clocks of `clocks` and every clock its `extra_tcl` creates (`create_clock -name …`; a virtual clock
that times asynchronous inputs has no port, so it is no entry of `clocks`). A clock in no user-defined group is VC Static's `SETUP_CLOCK_GROUP_MISSING`,
which names no object, so no waiver can take it. A hand-written SDC is trusted for its own groups. `options.extra_tcl` adds lines after the SDC.
Every `constraints/sdc/*.tcl` is an input of the analysis, the review and the check: changing the SDC runs them again.

## The violation table

`reports/<role>_report.md` (and `.csv`), rewritten by every step of the lane: **No.** (V1…), **Name** (the tool's tag), **Severity**, **Description**,
**Waived** (Yes / No), **Comment**. Right after the analysis nothing is waived and the Comment is empty; after the review the Comment says why a
violation is waived (the rule and the cited evidence), or what happens to it (the RTL fix and whether it was handed off, the spec question, the SDC
request, the question for you and your answer).

## The waiver review

Every violation gets exactly one decision:

| Action | Meaning | Then |
|---|---|---|
| `waive` | safe, under a knowledge rule whose conditions were all verified and cited (`rule`: K3, U1, …) or by a design reason with its evidence | a `waive_cdc` / `waive_rdc` command in `build/sanity/<role>_waive.tcl`, applied by `<role>_check`. A waiver the report cannot express (no object a waiver selects by and a message that is no plain text, e.g. with a placeholder Q3TUI cannot fill), or one that would also waive a violation the review did not waive, becomes an `ask`, never an assumption (see "How a waiver names its violations") |
| `fix_rtl` | the RTL is unprotected (the usual answer for a structural problem): one module, the smallest structural change, reusing the synchronizers the design already has; the review checks that it removes the violation and creates no new crossing | scoped change request `[rtl:<module>] …` for the owner flow's `rtl` step |
| `spec` | only when the spec text is missing, ambiguous or contradicts what the design must do (not to restate what the RTL should already do); `change` is the exact new requirement text | change request for the owner flow's `spec` step, asking to change only the affected requirements |
| `sdc` | a constraint is missing or wrong in the SDC (e.g. a `set_max_delay` on a data path, a clock group, a reset input delay) | the exact SDC command(s) in `sdc_request` and a question; `sanity_handoff` adds plain constraint commands to `constraints/sdc/extra.tcl` (see Hand-off); anything else stays yours |
| `ask` | a condition cannot be verified, no rule covers it | one question for you with 2–4 suggested answers |

`sdc` and `ask` are engine questions (the Questions tab, the picker, `Ops.answer`); open ones hold the gate (`pending_reviews`; `--yes` or auto-approve passes
it and the items stay open). Your answer is saved in `reviews/<role>_answers.json` (by a stable id of the violation: its tag and objects, the same in
every run of the same RTL and SDC whatever order the tool lists its paths in), makes the review
stale, and is given to the LLM as settled. To satisfy an SDC request, change the SDC (`sdc_add what=exception text='max_delay from=A to=B value=15'` when the
SDC is sdc.json's, or edit your file): the analysis runs again on the new SDC.

Changes propagate as updates: a decision stays while the RTL, the SDC and the knowledge it was made on are unchanged; only new violations and the ones
waiting for you go to the LLM again (`options.batch`, default 40 violations per call).

### Knowledge

| File | Holds | Owner |
|---|---|---|
| `q3tui/flows/sanity/cdc_waivers/md/knowledge.md` | built-in CDC rules `K1`…`K5` (valid / data, quasi-static, Gray counter, convergence of error flags, compare-before / after): pattern, conditions, evidence, when to ask | the flow |
| `<project>/config/sanity/<role>_knowledge.md` | the project's cases `U1`…; they win over the built-in ones (there are no built-in RDC rules) | you |

A rule applies only when **all** its conditions are verified in the RTL, the SDC and the spec and cited. Both files are inputs of the review.

## The TUI panels

`flows/sanity/panels.py` gives each step kind its own tab before Files / Questions / Log (the default panel of a flow without one), over the JSON the steps write:

| Step | Tab | Shows |
|---|---|---|
| `cdc` / `rdc` | **Violations** | every violation (No., Name, Severity, Description, Waived, Review); the detail has the tool's fields and the review's reason |
| `cdc_waivers` / `rdc_waivers` | **Review** | the decision per violation (waive / RTL fix / spec / SDC / ask you), its rule or module, what it asks, your answer, where it was handed off. `h` hands every RTL / spec fix (and plain SDC lines) to the owner flow, `H` the highlighted one: the same `sanity_handoff` action, then the TUI switches to the owner flow. The hint turns urgent while fixes are not handed off |
| `cdc_check` / `rdc_check` | **Check** | the run with the waivers: found / waived / open against expected, the mismatches, the `*_waive.tcl` it sourced |
| `sdc` | **SDC** | the FPGA flow's SDC editor (the same files) |

## Hand-off

`sanity_handoff` (`q3tui act sanity_handoff [ids=V1,cdc:V2]`, the assistant, the gate's offer after you approve) sends every `fix_rtl` and `spec` decision
to `options.handoff_flow` (default `rtl`, per review) as change requests, the way `asic_handoff` does; that flow updates the RTL and this flow's analysis
is stale and runs again. An `sdc` decision whose `sdc_request` is only allowed SDC constraint commands (`EXTRA_COMMANDS`, docs/spec/fpga-flow.md) is applied here: the
lines are added to `sdc.json: extra_tcl` and rendered to `constraints/sdc/extra.tcl`, the decision is marked handed off to `sdc`, and the analysis runs again on the changed SDC. It needs `sdc.json`:
with a hand-written SDC (no `sdc.json`) the request stays yours, and so does anything that is not a plain constraint command. Questions (`ask`) are never handed off. The hand-off is recorded in the decision and in the table, not as an edit of the step.

## Memory

What was tried is kept by code, not in a chat session (`lib/memory.py`, `.q3tui/sanity/handoffs.json`, keyed by the violation's stable id).

- Every RTL, spec or SDC request handed off is recorded.
- The waiver review is told, per violation that is still open, what was already tried and what it decided before the RTL or SDC changed
  ("Already tried for this violation …", "Your earlier decision for it …"). An unchanged violation keeps its decision unless the review cites a reason.
- A request that was already sent (same text), or a third RTL / spec request for the same violation, is not sent again: the decision becomes a
  question for you (`ask`, with the earlier attempts and three options).
- A `fix_rtl` whose own reason cites a requirement it would go against (`REQ-…` with "conflicts / contradicts / forbids / violates") becomes a
  `spec` decision: the requirement is decided first.

## The fix loop

`q3tui --flow sanity loop [--owner FLOW] [--max-rounds N] [--max-cost USD] [--restore-best]` (`core/loop.py`; unattended, `auto_answer`) repeats:
the analysis flow (analysis + review), `sanity_handoff`, the owner flow (`options.handoff_flow`, default `rtl`: it updates the RTL), the analysis again.
A round is measured by the violations still open after the waivers (`open` in `schemas/<lane>_check.json`, all lanes). It stops when nothing is open
(`clean`), when a round is not better than the best one (`no improvement`: a regression is never followed), when nothing can be handed off, when a flow
ends in a failure, at `--max-cost` dollars spent by the loop, or after `--max-rounds` (default `pipeline.max_fix_iterations`). The RTL of the best round is kept
in `.q3tui/loop/best_rtl/`; `--restore-best` puts it back (what it replaces is backed up; the restored files count as your own edits). The table printed at the end shows the
open and found counts and the cost of each round.

## Tools

Roles `cdc` and `rdc` (`config/tools.json`; the template (`presets/flows/sanity.json`) runs `vc_static_shell` from PATH; a given install is the role's `cmd` (full path) and `env` (`VC_STATIC_HOME`): docs/user_guide.md#setting-up-the-eda-tools-for-your-site. Do not load a VCS module for these roles when its own `vc_static_shell` needs libraries your machine lacks, or overrides `VC_STATIC_HOME`), used only when the
project defines no such role. `build/sanity/<role>_setup.tcl` (after the examples of `doc/vcst/examples/CDC`, `RDC`):

```tcl
cd <project root>
set_app_var enable_cdc true                  ;# enable_rdc for rdc
analyze -format sverilog -vcs "-f src/rtl/filelist.f"
elaborate <top>
read_sdc constraints/sdc/sdc.tcl                         ;# the shared SDC
create_reset -sense low i_rst_n              ;# (resets: above)
configure_rdc_corrupt -report_rdc_on_cdc true   ;# rdc only
check_cdc                                    ;# check_rdc
source build/sanity/cdc_waive.tcl                  ;# only in the check step's run, and after it:
catch {redirect -file <work>/cdc_not_applied.rpt {waive_cdc -not_applied}}   ;# the waivers that matched no violation
report_violations -app CDC -verbose -file <work>/cdc_violations.rpt    ;# rdc: report_rdc -list -limit 0 -include_compressed -no_summary -hide_id -file … (compressed items too: the tool folds similar ones)
```

The violations are read from that report (`lib/vcstatic.py`, both report formats), not from the log; infos are counted and dropped. A waiver names a
violation by what it is (below), never by `-id`: VC Static numbers violations per run, so a waiver by `-id` would hit the wrong ones. `<role>_check` counts
and compares by the violation's signature: 111 violations with 110 waived end with 1 open, a different count, a waived violation still reported, an open
one that disappeared, or a waiver that cannot be written fails the step (`schemas/<role>_check.json`). A waiver that matched no violation is named in the
step's summary and in `not_applied` of `schemas/<role>_check.json`: the waiver, the violations it was written for, what the tool said about it (its
`CDC_WAIVE_OPTION_INVALID` warning at the waiver's line of `<role>_waive.tcl`) and what it selected (`waive_<role> -not_applied`). It fails the step only
through what it leaves open.

## How a waiver names its violations

**The report.** A block of `report_violations -app CDC -verbose` nests: a name alone on a line opens a container (`SrcInfo`, `DestInfoList`,
`ConvControlPathList`, …) for the lines indented under it. Each violation keeps `fields` (the first value of each name, nested or not), `top` (the objects,
`SrcObject` / `DestObject`, that are fields of the block itself) and `nested` (the objects the report gives only inside lists, the `…List` containers of
its paths: all their values, sorted). Its `message` is the line `report_violations -list` prints: each `[Field]` of the description is the field's value;
a top-level container is what the tool prints for it (`[SrcInfo]` → its `SrcObject`; a clock list with one clock → `ClockName:ClockDomainId`, as
`i_clk_sys:9`); anything else stays a placeholder (checked on FX1B's `crg`: 166 of 166 filled messages equal the tool's lines; the 19 left are infos).

**The identity** (`waivers.signature`, the `sig` of the decisions and the key of your answers): the tag; the convergence point, else the source, else the
message; the destination. An object the report gives only inside lists counts with all its values, sorted: VC Static lists the paths of a violation in
any order (crg: the `cdc` and `cdc_check` runs of one RTL gave the two destinations of a `CDC_COHERENCY_MULTI_SYNC` in the other order). Q3TUI before
this (101c379) took the first value of each object: decisions and answers stored with that id are found again (when no other violation of the report had
it), and a report read then (no `nested`) keeps that identity in the check, which, when it fails, says to run the analysis again.

**The waiver** (`waivers.selector`, after `-tag <tag>`):

| The report gives | Waiver | Tags (examples) |
|---|---|---|
| a convergence point | `-filter {ConvergencePoint == "<point>"}` | `CDC_COHERENCY_RECONV_*`, `…_ASYNCSRCS_RECONV_*` |
| a source and a destination outside its lists | `-from {<source>} -to {<destination>}` (names escaped as globs: `Q\[9\]`) | `CDC_UNSYNC_*`, `CDC_SYNC_*` (objects as fields of the block), `CDC_COHERENCY_BUS_NOCONV` (the sources of its paths) |
| objects, its destinations only inside lists | `-msg {<message>}` | `CDC_COHERENCY_MULTI_SYNC` |
| objects, its source or destination a set of bit ranges (`Q{ [0:7][138:137] ,[0:7][135:0] }`) | `-msg {<message>}`, its `{ } [ ]` escaped (`Q\{ \[0:7\]\[138:137\] ,\[0:7\]\[135:0\] \}`) | `CDC_UNSYNC_DATA` of a register read from a FIFO's storage |
| no source, destination or convergence point; its object in a field of `waivers.FILTER_FIELDS` (`SeqElement`) | `-filter {SeqElement == "<element>"}`; the message (next row) when another violation of the tag has the same element | `INTEGRITY_ASYNCRESET_COMBO_MUX` |
| no source, destination or convergence point, no such field; its message plain text | `-msg {<message>}` (as above) | `SETUP_*` without objects |
| no object it can be selected by, and a message with a placeholder left, with `* ?` or with braces that are not a set of bit ranges | none: the `waive` becomes `ask` | |
| RDC (`report_rdc -list`: the message only) | `-msg {<message>}` (`{ }` → `*`) | `RDC_*` |

What VC Static X-2025.06 matches (`waive_cdc -preview` on crg, uart, timer and plic; `tests/test_sanity_fr03.py` fakes the same): `-from` the source
that is a field of the block, or a source of its paths; `-to` only a destination that is a field of the block. An object in a container is neither (the
`SrcInfo` of a `CDC_COHERENCY_MULTI_SYNC`: `CDC_WAIVE_OPTION_INVALID: waive_cdc Option 'from' doesn't exist in Violations`), and where a violation has no
to point `-to` is ignored: a `CDC_COHERENCY_BUS_NOCONV` is selected by `-from` alone. A source written as a set of bit ranges (`Q{ [13:10] ,[8:0] }`) is
never matched. `-msg` matches the whole message. So `-from` names the first source of the violation, unless it is a set of bit ranges or another violation
of the tag has it too: then another of its sources that selects it alone.

A violation whose source or destination VC Static writes as a set of bit ranges, with no other source to name (`CDC_UNSYNC_DATA` from
`gen_afifo_r[2].u_ddrc_fe_afifo/reg_storage/Q{ [0:7][138:137] ,[0:7][135:0] }` to `u_ddrc_fe_axi_port_2/reg_r_out_data/Q{ [135:0] ,[138:137] }`),
is waived by its whole message, with the braces of its sets of bit ranges escaped as `\{ \}` like the `\[ \]`: `-msg` matches the message as a glob
in which `\x` is the character x, so the pattern is that message and nothing else. Measured on FX1B's `ddrc_fe` (FR-10, `waive_cdc -preview` on one of
four such violations): the exact set-of-ranges string given to `-from`, or one of its ranges (`Q\[0:7\]\[135:0\]`), selects nothing; the escaped whole
message selects that violation alone, as do the object up to its `{` with a `*` (`-from {…/reg_storage*}`, `-to {…/reg_r_out_data*}`) and the
message with `{ }` → `*`. Q3TUI writes the escaped message: it names the violation's bit ranges too, so it selects no other violation of the same
registers, and what it selects is plain text equality. The model of the matching (`waivers._selects`) reads every `-msg` as the pattern written: a
CDC message matches itself only; an RDC message's `*` (its `{ }`) matches every violation of the tag whose message fits, and the grouping below
counts those too.

A violation that names no source, destination or convergence point names its object, if at all, in a field of its own description: an
`INTEGRITY_ASYNCRESET_COMBO_MUX` is `[PinType] pin of [ElemType] element [SeqElement] is driven by [ComboType]`, its object the `SeqElement`
(`u_csi2_ctrl/u_csi2_rst_sync_0/reg_sync`, the clear pin of a reset synchronizer driven by the gate the spec prescribes). Measured on FX1B's `csi2`
(FR-12, `waive_cdc -preview` on its two such violations): `-tag` alone selects both; `-filter {SeqElement == "<element>"}` selects that one alone, and so
does the whole message (`-msg {Clear pin of sequential element u_csi2_ctrl/u_csi2_rst_sync_0/reg_sync is driven by combinational logic}`); `-to` with the
element selects nothing. Q3TUI writes the filter for the fields it was measured for (`waivers.FILTER_FIELDS`: `SeqElement` only; its value without
`" { } \`), else the message when it is plain text, as for a `SETUP_*` without objects; of the two, the first that selects no other violation of the tag
(two violations of one element on different pins: each by its message). The model (`_selects`) reads a filter as "the field equals the value". A
violation with neither is a question ("the tool's report names no object a waiver can select it by (SrcObject, DestObject, ConvergencePoint, SeqElement)
and Q3TUI cannot fill its message's [Field]" / "… and its message is no plain text to match"). `tests/test_sanity_fr12.py` fakes the tool as
measured. A question an earlier Q3TUI stored for such a violation ("… cannot be waived by command (the tool's report does not say which objects it
is about). Accept it as open?") stays while the RTL, the SDC and the knowledge are unchanged (nothing is stale): answer it (e.g. "Waive it: …") and
the next run reviews that violation again, alone, and writes its waiver.

**One waiver per selector.** A waiver applies to every violation of its tag it matches (`waivers.shared`: the same convergence point or filter field, a
message its `-msg` pattern matches, a source another violation has too). It is written once, named after its first violation (`# W_V5 selects V5, V6, …`), and only when the review waived every
violation it selects. Otherwise the waived ones become `ask` ("V1 can be waived only together with V2, which stays open. Accept V1 as open?") and no
waiver is written: their own decision is kept with them (`shared`) and taken up again by the next review, so once the others are waived too, one waiver
covers them all.

## A VC Static lock a crashed run left

VC Static keeps `vcst_rtdb/session.lock` in the step's working folder while it runs and refuses to start while one names a session ("Another session
is already running…"). A run that crashed leaves it (rv32iv_sm: the RDC check after a segfault, and every later run stopped there). Before the analysis
and the check run the tool, the lock is read (`lib/vcstatic.clear_stale_lock`): when the process it names is not running on this host it is removed and
the step's log says so; a live session, another host's, or a lock that cannot be read is left as it is.

## Black boxes (`options.blackbox`)

`options.blackbox` of the `cdc` / `rdc` step (module names) writes `set_blackbox -designs {…}` before `analyze`: those modules are black boxes, only
their ports take part. For big memories (an array of flops with no reset, a RAM model): rv32iv_sm's 2 Mbit DMEM took RDC to a 48 GB peak on a 47 GB
machine and crashed it. It is part of the step's staleness (the analysis, the waiver review and the check run again), and it is an option the tool
fix may set (`tool_fix_options`: an unattended run's `tool_fix` and the TUI's assistant are told, with the memory the tool needed before).

The project's memory modules (`project.memory_modules`, names or patterns, never the top: the list the fpga and asic flows read, docs/spec/fpga-flow.md
"Memories") are black boxes of both analyses too, besides the setup's and yours: the setup's prompt names them, their pins are constrained
like the setup's black boxes (`blackbox_pins`: the clock the setup gives, or the design's only one), and the list is part of the staleness of
the setup and of both analyses when it is set.

## The setup (`setup`)

The quality of the setup decides the quality of the analysis: a missing reset or quasi-static signal gives false violations, a wrong one hides a
real bug, and a memory analysed flop by flop can take the tool past the machine (rv32iv_sm: RDC peaked at 48 GB on its 2 Mbit DMEM). One read-only
LLM stage (`sanity_setup`, the step's `md/skill.md`; `tb/`, `sva/` denied) decides, each with its evidence (a spec section, file:line of the RTL), from
the facts code gives it — the top's ports (pyslang), the modules' unpacked arrays, the SDC's clocks and resets, the memory the tool needed in earlier
runs (`tui/failures.memory_peaks`):

| Decision | VC Static command (code writes it, lib/setup.py) | Where |
|---|---|---|
| resets: port, active low / high, async / sync | `create_reset -async\|-sync -sense low\|high <port>` (replaces the resets guessed from the SDC / RTL; `options.resets` wins) | after the SDC |
| black boxes: memories with no reset, models | `set_blackbox -designs {…}` (with `options.blackbox`) | before `analyze` |
| … and the clock of their pins (empty: the only clock) | `set_output_delay` / `set_input_delay -clock {…} 0 [get_pins {…}]` on every instance's data pins (code finds the instances and the pins, not the clocks / resets, with pyslang: `blackbox_pins`; an instance inside a generate block is named with its scope, as VC Static names it: `gen_rd_ctx[0].u_ctx/u_sram/i_wr_en` — FR-08 R6; a setup written before keeps its old names until the setup step runs again) — else every pin is `SETUP_BBOXPIN_UNCONSTRAINED` | after the SDC |
| quasi-static signals: configuration written before start, then held | `create_static -name {u_inst/signal}` (`u_inst.signal` written with `/`) | after the SDC |
| constants: test / mode inputs tied in operation | `set_case_analysis 0\|1 [get_ports {…}]` | after the SDC |
| reset synchronizers of the design | `set_rdc_synchronizer -sync_cell {…} -min_depth n -max_depth n` | RDC only |

Code checks every name (the RTL's modules, the top's inputs), then elaborates once with the commands, no check (`setup_dry.tcl`, the `cdc` role):
the tool's own errors (`TCL_COMMAND_INVALID … design object not found`) go back to the same session, two fix rounds; what stays wrong is left out,
never passed to the analysis. The setup is an input of `cdc` and `rdc` (a change runs both again), the starting point of its next run (it changes
only what the RTL, spec or SDC changes since make wrong), and the waiver review is shown the lines it adds after the SDC. Reset ordering
(`create_reset_scenario`) and CDC synchronizer cells (`set_sync_attribute`) are not in it yet.
