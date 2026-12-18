# The DV flow (`flows/dv/`)

Design verification on its own: a testbench built from the spec, the requirements and the configuration, never from the RTL (the RTL is a black box DUT until the
testbench is compiled with it). Pick it with `pipeline.flow: dv`. Its front half reuses the [spec flow](spec-flow.md)'s steps (spec, parse, config: code in
`flows/spec/`); `testplan`, `tb`, `prepare` and `simulate` are the flow's own (`flows/dv/<step>/`). The DV work comes from the `tb_env_dev_taidao` branch (the UVM testbench
and the `axi4_sram_ctrl` example).

```text
spec ─► parse ─► config ─► testplan ─► tb ─► prepare ─► simulate
 human   human     auto      human     auto    auto       auto
```

## Two kinds of testbench

The kind is the `testbench` option of the `tb` step (Settings → tb; `auto` by default). The three steps are the same; what each does depends on the kind.

| | `plain` (any IP, no VIP) | `uvm` (an existing protocol VIP) |
|---|---|---|
| `auto` picks it | when no VIP location is set | when a VIP location is set |
| `testplan` | the **test plan**: test cases, each with the REQs it checks; a blocking question for a requirement no test covers (`schemas/test_plan.json`) | the **verification contract**: tests, objectives, scoreboard rules, coverage goals and the open issues you answer, frozen by hash |
| `tb` | `tb_top` and one file per test case in `src/tb/`, compiled with the tool role `sim` against the RTL (fix rounds); `schemas/selected_testplan.json` | architecture, VIP binding, scaffold, the agent's regions; then the RTL as the DUT: conformance, wrapper, compile (`sim_uvm`) |
| `simulate` | every test case runs on its own (`run`, `+TC=<id>`); status from its `TC_RESULT` line | the smoke test and the directed tests (`run_uvm`); status from the UVM report and result line |
| code | `flows/dv/plain/` | `flows/dv/uvm/` ([dut-dv.md](dut-dv.md)) |
| covers | any IP | AXI-style memory-mapped IPs (ID / ADDR / DATA width parameters) so far: another IP is refused with its parameters named |

Both write `schemas/dv_evidence.json` (every run that happened) and `reports/dv_test_results.md`. A worked UVM example with its recorded results is
`examples/axi4_sram_ctrl/` (its own flow `flows/dut_tb.yaml`: the three steps, without the spec flow's).

```yaml
pipeline:
  flow: dv
  step_options:
    tb:      # the options of all three steps (they read them from the tb step)
      testbench: auto       # plain | uvm | auto
      uvm_vip: {vip: {path: $AXI_VIP_HOME, kind: axi4_avip}, integration: {rtl_dir: src/rtl, top: m_vlsi_axi4_sram}}
```

## The `testplan` step (`flows/dv/testplan/`, kind `dv_testplan`): the UVM kind

Builds `schemas/verification_contract.json` (the requirements with their status, the objectives, the scoreboard rules, the coverage goals, the **tests** with the
requirements each checks, the open issues) and `schemas/golden_manifest.json` (the sources the contract was built from), and `reports/dv_review_report.md`
(`schemas/dv_review.json`: who decided each open issue: you, a default you accepted, an automatic default, pending). Unspecified behavior stays an open issue and
a question for you (`questions/testplan.*`); nothing is invented. The gate is human: you review the contract and answer the issues before any testbench is built.
Each open issue has a **scope** (chosen by the stage, kept from run to run; a change request such as `[testplan] OI-004 is a spec gap` reclassifies it): `spec` — the specification is unclear or silent about what the DUT does, so the
answer is a decision about the specification (and the RTL follows it): the question is **→ spec** and the spec step takes the answer; `verification` — a choice of the
testbench alone (how many random vectors, what a check waits for, whether the testbench runs a proof that lives elsewhere, what is not checked in simulation): a design
choice that stays in `testplan` and changes neither the specification nor the RTL. A question the stage asked on its own that only repeats an open issue (the same words,
worded again) is dropped: the issue keeps its permanent ID and you are asked once. A contract frozen before issues had a scope keeps its hash (scope `spec` is the default).
A contract is frozen only when no issue is BLOCKED; the next steps wait for a frozen one. Changes propagate as updates: the contract is made again only when a
source, an answer, a change request or an input option changed. The stage sees the spec, the requirements and the configuration only. The approved standards and
the VIP are options (`uvm_vip.standards`, `uvm_vip.vip`), behavioral inputs of the contract; the integration inputs are not (DUT-DV-026).

## The `tb` step (`flows/dv/tb/`, kind `dv_tb`): the UVM kind

From the frozen contract and the VIP (read only, never generated): `schemas/tb_architecture.json` (`reports/tb_architecture.md`), `schemas/vip_integration.json`
(the probe of the VIP and its binding to the interface contract), the deterministic scaffold in `src/tb/` (`DV_REGION` markers; regeneration keeps the agent's and
your regions and never overwrites hand-edited files), the agent's implementation of the regions (`schemas/dv_worklist.json`, `schemas/dv_validation.json`), compiled
against an interface shell (tool role `sim_uvm`). None of these stages ever sees the RTL (deny_dirs). Then, as the last phase and for the first time, the released
RTL as the DUT (rule DUT-DV-026): read by code for structure and compilation, checked against the frozen interface contract (a difference is a conformance finding in
`schemas/dut_integration.json` and `reports/dut_conformance_report.md`, never adapted to), the wrapper `src/tb/integration/dut_wrapper.sv` and `filelist_dut.f`, and
the compile and elaboration with the RTL. Both compiles are recorded in `schemas/dv_tb_evidence.json`; the shell compile is "not a DUT result". The RTL is an input of
the step: a changed RTL re-runs `tb` and `simulate` and not `testplan`.

## The `simulate` step (`flows/dv/simulate/`, kind `dv_simulate`): the UVM kind

The smoke test (`uvm_vip.integration.smoke_test`) and, with `uvm_vip.semantic.scope: all`, every directed test whose body the agent implemented, run with the tool
role `run_uvm` on the simv `tb` built. A status is `PASS` only when the simulator returned 0, the log shows zero UVM_ERROR and UVM_FATAL, the result line says PASS
and no DV_TODO was announced; a test that ran clean but made no check is `INCOMPLETE`, never a PASS. `schemas/dv_evidence.json` records every run that happened;
`reports/dv_test_results.md` lists the tests, with the ones not run (`todo`). No LLM stage. A failure is a finding about the DUT or the testbench, never a reason to
change the expected behavior.

## The plain kind (`flows/dv/plain/`)

- **`testplan`**: an LLM stage (`tb_plan`, the spec, the requirements and the configuration only) plans the test cases; code numbers them (`TC-001` …), drops unknown REQ ids,
  applies conditional test cases by parameter, checks the REQ coverage and asks again for an uncovered requirement, then raises a blocking question (accept it as not
  simulated, or add a test case). Static / assumption requirements are not simulation coverage. A requirement no simulation of the DUT can check (a frequency goal, a lint or
  coding rule, an SDC / synthesis constraint, a document) is **left out by the planner with its reason** (`excluded` in `test_plan.json`, status `excluded` on the Requirements tab):
  it is not uncovered and nothing is asked about it: you review the list with the plan. The gate is human: you review the plan before any file is written; a change
  request or an answer updates it, and `tb` rewrites only the test cases that changed (a scoped change for one stays `[tb:TC-002] …`). The planner answers every update with the whole
  plan, words entries anew that nothing asked to change and may forget one, so it must say which test cases it changed or dropped (`changed`): **every other entry stays as it was**,
  under the id it had, also when the planner numbers the plan anew (`plan.normalize`, `plan.keep_entries`). An entry with a requirement that changed, went or is new in it is the
  planner's without being named; when it names nothing, so is a test case that the change request or the new answer names by its id. The log names the entries that were only worded
  anew and the ones that were dropped. A warning says when an entry was returned with another name, other requirements or another condition, or left out, without being named, and when
  a change request changed nothing: ask for the change by its id then (`[testplan:TC-002] …`). A requirement left out of simulation stays left out, with its reason, until its text
  changes or a test case checks it. `--regenerate` takes the plan as the planner returns it.
- **`tb`**: code writes the result macros, the test includes and the runner; the LLM writes `tb_top.sv` and, in groups, the test case files (only its own files); code checks them
  (`task automatic <name>()`, a `` `TC_CHECK ``, the `// TC-001 | REQ-…` first line) and compiles with the tool role `sim` against `src/rtl` (a missing RTL skips the compile, and
  `simulate` then waits). An error inside the RTL is not fixed by the testbench: it is a question. `run.sh` and `filelist.f` are generated.
  **What makes a file stale** (`plain/inputs.py`; recorded in the step's meta as `top_inputs`, `tc_inputs`, `q_scope`; text compared normalised —
  white space, table padding, typographic quotes, code / bold marks and a closing full stop do not count):
  - `tb_top.sv`: the DUT top module, the parameters, the answers that concern it, and the **spec sections it is built from** — those whose
    heading or a parent heading matches `tb.top_sections` (default: ports, interfaces, pins, signals, clocks, resets, parameters, configurations,
    registers / CSR / programming model, memory / address map, protocols, buses, interrupts, data formats / encodings, the testbench / verification
    strategy; numbering is not part of a section's name). A decision written into another section (behaviour, decisions, assumptions) keeps it.
    When its inputs changed, or for a change request on it alone (`[tb:top]`), it is a small session on the file (`tb_top_change`) with the
    list of what changed (the sections by name, the parameters, the answers); written in full only the first time, on `--regenerate`, for a change
    request on the whole step, when it breaks the framework contract, or for a new DUT top.
  - A test case: its plan entry, the text of its requirements, the parameters and the answers that concern it. After any write of `tb_top.sv`
    the test cases that use a task, function, signal or macro whose declaration changed or went are written too (`gen.interface_changes`;
    a body-only change touches none). A scoped change request `[tb:TC-002] …`, a missing file or a failed code check writes it as well.
    A test case that does not apply to this configuration keeps its file: it may apply to the next.
  - A parameter that the testbench takes by a compile define (the option `defines`, see "Importing a testbench") is no change of either: another value is compiled.
  - A run that is stopped (an error, Ctrl-C, a kill) is not forgotten: the files a session was at work on are looked at again by the next run, and so are the test cases that use a
    declaration of `tb_top.sv` that had changed (`writing`, `touched` in the step's meta). The step is out of date as long as one is left.
  - **What an answer concerns**: each tb question records it (`concerns` in `schemas/questions/tb.json`): the test cases the stage that asked
    names (`tc_ids`, `["all"]` for every one), else the test cases of that stage's group; a question of tb_top's stage concerns tb_top (and the
    test cases it names); a compile question everything. A question asked before Q3TUI recorded this concerns tb_top when tb_top's stage
    asked it, else the test cases its text names, else the test cases of the requirements its text names, else all.
  - The log says why each file is written (`TC-017: its test plan entry changed; REQ-052 changed`, ``TC-031: uses `axi_wait_aw`, whose
    declaration in tb_top.sv changed or went``, `TC-044: answer Q-TB19 applies`) and how many test cases are kept.
  - Records of a Q3TUI before FR-05 (one hash of every spec document's text and every answer: any decision round wrote `tb_top.sv` and every
    test case again) are taken over when they still match — tried with the answers as they were at each earlier time (`closed_questions`
    timestamps) — so pinning this version writes nothing by itself; a record that no longer matches is written once, saying so.
- **`simulate`**: each selected test case runs with `+TC=<id>`; `TC_RESULT <id> PASS|FAIL` (and `TC_DETAIL <id> FAIL: <msg>` for each failed check) is read from the log. No result line is a
  FAIL, never a guess. A failure is a finding about the DUT or the testbench, never a reason to change the expected behavior. A failed test whose log names an input file
  that exists nowhere in the project (a program list, a hex image, a golden-model export; `plain/simulate.missing_inputs`, by code) is **BLOCKED**: it is not triaged, nothing is
  handed back (the testbench cannot make those files), the step warns with the files and `reports/dv_test_results.md` lists it. Blocked tests alone do not fail the step; their
  other checks are judged once the inputs exist. Only the testbench's own failure lines (`TC_DETAIL`) name a missing file when the log has them: a file the
  testbench probes and goes on without (an optional `.xskip`, the simulator's "Cannot open file" warning) is not one. A test killed at the time limit of the
  `run` tool (`timeout_s` in config/tools.json) is **TIMEOUT**: not judged, not triaged, a warning to raise the limit; the other tests still run (a `run` tool
  that fails without a readable error still stops the step). The tests run in parallel, `tb.sim_parallel` at once (Settings → TB "Simulations at
  once"; empty = 80 % of the CPU cores); the results, the evidence and the report keep the plan's order.
  `schemas/dv_test_results.json` has every selected test while they run (PENDING, RUNNING, then its result; `last`: its result in the run before; `est_s`: its
  time then, the evidence's when there is no run before; `jobs`, `order`: the slots and the start order, for the time left), rewritten as each
  test starts and ends: the **Tests** tab is live. The evidence of the run before stays until the tests are over (the TUI shows it meanwhile). A run that is
  stopped marks its unfinished tests NOT_RUN (a killed one: the TUI does, once its process is gone).
  **After a fix, the tests that did not pass in the run before run first** (FAIL and BLOCKED in its `dv_test_results.json`; a test that run did not finish counts with its result before: `plain/simulate.bad_before`); the others take the
  slots that are left. When one of them that was FAIL fails again (its fix did not work), the tests that did not fail before stop (the running simulators are
  killed through `run_role(…, stop=)`, the others are not started: NOT_RUN, no evidence, in the report) while the ones that failed before finish, so the
  same triage gets all of them; the fix loop goes on. A cancelled run (Ctrl-C, `x` in the TUI) kills its simulators the same way instead of waiting for them.

## Importing a testbench (plain kind)

An IP that another Q3TUI project built is reused with its RTL (`q3tui import --kind rtl`, [spec-flow.md](spec-flow.md) "Importing your own project") and with its
plain testbench (FR-DDR-01). The testbench is **adopted**: `testplan` starts from the imported test plan, `tb` keeps every imported file that is still right here, and
only what this project's spec changes, or does not cover yet, is planned and written. Code decides all of it (`plain/imported.py`).

```bash
q3tui --flow dv import ../x/src/tb --kind tb     # files → src/tb/, ../x/schemas/test_plan.json found and taken
q3tui --flow dv run
```

**What is taken.** A folder with a `tb_top.sv` of the plain kind (it includes `tb_tests.svh`, or `tests/tc_<nnn>_<name>.sv` lie next to it), with everything below it;
`run.sh` and `filelist.f` are left out and the framework files are written again by code. The test plan is the `schemas/test_plan.json` of the project the folder lies in (the
nearest folder above with a `q3tui.yaml` or a `schemas/test_plan.json`), or `--plan FILE`. What is next to it comes along when it is there: the texts of the requirements and the DUT
top (`structured_spec.json`), the parameters (in the plan) and the spec sections `tb_top.sv` is built from (that project's `spec/`). All of it is in the import record
`.q3tui/imports/tb.json`. A testbench of another kind (a UVM environment, a bench of your own) is not taken, nor one for the UVM kind: the summary says why. Without
a plan the files are imported and this project's test plan stays (it is made when there is none): a test case file it does not name is removed (backed up), and the summary says so. A
test case file that the source project's plan does not name is left out. `tb_top.sv` and the test cases must be UTF-8 text; the copies here can be written, also when the files are
read-only where they come from.

**What the source project had not done yet.** Its records (`.q3tui/`) say what its plan and its files were made for, when they are there and fit its plan; without them,
`selected_testplan.json` says which plan entry each test case was last built with. A test case that is behind its plan or its requirements there is out of date here too: the import's
summary names it, before anything is spent. Answers and change requests its `tb` step has not taken yet are named as well; run it there first when you want them in the files. A
checkout without records whose spec changed after the testbench was built shows nothing of that: bring the source project up to date first (`q3tui --flow dv status` there).

**Importing again** brings what changed there and leaves what was made here:

- the files replace the ones of the import before (backed up); test case files made here stay, and one that uses a declaration that is another one in the new `tb_top.sv` is written again;
- an entry of the plan that is as it came the time before stays what this project made of it (changed, dropped); one that changed there is taken, with a warning when it was changed here
  too;
- a test case made here stays in the plan while its requirements have the texts they had. When the imported plan now has its number, it is planned again under another (a warning);
- after the requirements here were corrected (a `structured_spec.json` copied late, a REQ map), the entries that fit now are taken as they are.

To start over with the imported plan and files as they are there, reset the two steps first (`q3tui --flow dv reset testplan`), then import.

**Requirement ids.** `parse` numbers the requirements as it finds them, also when it reads the same spec again: the same id in two projects is not the same requirement by
itself. The texts are compared (normalised as in "What makes a file stale"):

| The imported plan's requirement | Here |
|---|---|
| same id, same text | the same requirement |
| same text under another id | that one: the ids of the plan and of the files' first lines are changed by code. Several with one text: each its own when there are as many here; two of theirs may be one here |
| same id, another text | a changed requirement: the planner updates the plan with it, its test cases are written again |
| none of these | no requirement here: dropped from its test cases, with a warning. A test case with no requirement left is left out of the plan (its id is not given again) |
| named in the REQ map | what the map says, whatever the wording |

`--req-map FILE` is a JSON file `{"its REQ id": "this project's REQ id", …}` for requirements that are the same but worded differently. To keep the ids in the first place, copy the source
project's `schemas/structured_spec.json` into this project's `schemas/` **before the first run of `parse`**: it then updates that list instead of numbering a new one. The import's
summary and the log of `testplan` say how the ids compare. Without the source project's requirements nothing can be compared: the ids are taken as they are, with a warning.

**`testplan`** goes on from the imported plan. Test cases keep their ids, names and descriptions, requirements left out of simulation stay left out when they exist here with the
same text. The LLM is called for a requirement of a test case that has another text here, for an answer given in this project (both an update of the plan: what the planner does not
name as changed stays as it was imported) and for requirements no test case covers (the usual "asking for more", new ids after the highest): for none of them, no LLM.
`schemas/test_plan.json` marks each test case for your review (`origin`): `imported-kept`, `imported-changed` (`origin_note` says what) or `new`; the Tests tab shows it. A change request
or an answer updates the plan as ever. `--regenerate testplan` before the plan is taken plans from scratch and leaves it aside; afterwards it is a plan of this project like any other.

**`tb`** compares an imported file with what its own project built it from, by the rules of "What makes a file stale", and runs the code checks on it:

- a test case is kept, and recorded as built from the inputs of now, when its plan entry and the texts of its requirements are the ones it was written for, its checks pass and its
  first line names the requirements of its plan entry there. Answers given here before the import were about the testbench there was: they count only for a file that replaces one of its
  name (the same test case, `tb_top.sv`), and not when they are about a compile. Else the stage gets the file with the reason (``TC-017: imported, does not
  pass the checks: … no `TC_CHECK …``, `TC-021: imported; REQ-050 changed`) and changes what it needs. Only the first line gets this project's REQ ids: the ones in its comments
  and messages stay as they were;
- `tb_top.sv` is kept when it meets the framework contract and nothing it is built from differs; a spec section, a parameter or the DUT top that does is a small session on the file
  (`tb_top_change`); one that breaks the contract is written;
- another configuration (a parameter with another value) is no reason to write the test cases again: `tb` warns, and `tb_top.sv` gets its small session, unless the testbench takes the
  parameter by a compile define (below);
- the compile check runs as ever: an error in an adopted file is a small fix session on it.

What is adopted is on record before anything is written or compiled: a run that is stopped goes on from there.

From then on the files are the project's own: scoped change requests, decision rounds and changed declarations of `tb_top.sv` go where they always go.
`selected_testplan.json` (`origin`), the Test cases tab and `reports/dv_test_results.md` say for each test case `imported-kept` (the file is the imported one), `written` (it came with the
import and was written or changed here) or `new`.

**Independence** holds: no stage gets the RTL, adopting is code, and an imported project that lies inside this one is denied to every stage (the folder imported from and the
project it belongs to; when nothing marks a project, the folder around `src/tb`). A testbench written elsewhere may look into the DUT past its ports
(`u_dut.<instance>.<signal>`): code reports each place (`dut_references` in `selected_testplan.json`, a warning, the test report).

**Compile defines.** A testbench may take its configuration from a compile define. The `tb` option `defines` gives them, with `${PARAM}` for a value of `final_config.json`; they go into the compile's
file lists as `+define+NAME=value` (`tb`, and `simulate` when it compiles) and are recorded with the compile result. The planner and the writers are told which parameter comes by which
macro. Another value of such a parameter is compiled, and nothing is planned or written again, when `tb_top.sv` uses the macro and the test case is an imported one or was written by
someone who was told. In a testbench that has the value as a number the parameter is a change as ever, whatever the option says:

```yaml
pipeline:
  step_options:
    tb:
      defines: {TB_DATA_W: "${PARA_DATA_W}", TB_FAST: null}   # null: defined without a value
```

**The project's own testbench, in place** (`q3tui --flow dv import src/tb --kind tb`): in a checkout without `.q3tui/` (its state can be kept in git: [project-layout.md](project-layout.md)
"A project in git"), whose records say what each file was built from, this takes the
committed testbench as it is instead of writing it again: it is right for the test plan, the requirements and the answers on file. Where each test case comes from is kept
(`test_plan.json`). In a project that has its records, they hold for the files this project wrote: what waits for the next run (a requirement, an answer) still does. A file that
another checkout brought up to date since (a pull) is taken as it is. Test programs (`src/sw/`) are not part of the import: `prepare` makes them.

## Test programs: the `prepare` step (`flows/dv/prepare/`, kind `dv_prepare`)

A test that loads software or data (an instruction / data memory image, a program list, the expected results of the ISA simulator, a model's golden export) needs
files the testbench cannot make. `prepare` makes them, after `tb` (it reads the testbench to learn what each test loads, from which folder, in which format) and
before `simulate`; the plain kind only (a UVM testbench loads no programs).

- **The LLM** (stage `prepare`, `md/skill.md` section SYSTEM) sees the spec, the requirements, the test plan and the testbench, never the RTL (`deny_dirs`: `src/rtl`,
  `src/sva`, `build/`). It writes `src/sw/` only: sources (assembly, C, start-up code, linker scripts), scripts, and a `Makefile`. It may read and reuse a riscv-tests
  checkout (`~/.q3tui/tools/riscv-tests`, given as an extra folder) or write anything from scratch. It builds with the in-process tool `build`: code runs the tool role
  `sw_build` (`make -C {src} PROG_DIR={out} RISCV_PREFIX={riscv_prefix} SPIKE={spike}`) and answers `clean` or the log's end. Its answer (`PrepareResult` in
  `flows/rtl/lib/models.py`): `prog_dir` (under `build/`, the testbench's default folder) and, per test, the files it reads; files only you can provide are `external`, with a question.
- **Code** builds once more and checks every file exists; a missing one gets a small fix session (`prepare_fix<n>`, the build log and the missing files, up to
  `rtl.max_fix_attempts`). `schemas/sw_manifest.json`: per test `ready` / `missing` / `external` / `not built`, the toolchain used, the problems. The TUI tab **Programs** shows it.
- **Tools** (`prepare/toolchain.py`): a RISC-V GCC (`riscv64-unknown-elf-gcc`, `riscv32-unknown-elf-gcc` or `riscv-none-elf-gcc`), Spike and the `dtc` it runs, and `make`.
  Configured roles win (`riscv_gcc`, `iss`, `sw_build` in `config/tools.json`); otherwise they are looked for in `$RISCV/bin`, on `PATH` and in `~/.q3tui/tools`
  (`$Q3TUI_HOME/tools`); dtc also next to Spike. Nothing is downloaded during a run: without the tools the LLM still writes the sources, the step warns and every
  test is `not built`. `q3tui act riscv_tools_setup` writes what it finds into `config/tools.json` (a role already there is kept); `install=yes` first puts what is
  missing into `~/.q3tui/tools` (the xPack GCC download; Spike and dtc built from source; riscv-tests cloned).
- **Update, not re-run**: the step records the hashes of its inputs; with sources already there it lists what changed and asks for only that. Change requests
  scoped to a test (`[prepare:TC-004] …`) come from `simulate`.

**Blocked tests** (`plain/simulate.py`): a failed test whose log names an input file that exists nowhere in the project is BLOCKED, by code, and never triaged.
When the flow has `prepare` and its tools, `simulate` hands the missing files to it (a change request scoped to the test, the fix loop runs prepare and simulate
again; the same test at most `pipeline.escalate_after_repeats` times, then a warning). Files prepare listed as only yours, or a prepare without tools: a warning only.

## A failing test is judged (`flows/dv/triage.py`)

`simulate` does not stop at a failing test. A second LLM stage (`dv_triage`, a fresh read-only session that may read the RTL, which the testbench stages may not) decides whose fault each failure is, against the
spec, by the playbook skill `sim-triage` (`flows/dv/skills/`; yours in `config/skills/` wins, as for the rtl flow's `smoke-triage` this is modelled on), and code dispatches the verdict, the way the rtl flow's smoke test does:

| Verdict | What happens |
|---|---|
| `tb_bug` | a change request for `tb`, scoped to that test (`[tb:TC-019] …`), or to the shared top when the fault is there (`module: top` → `[tb:top] …`: a small session on `tb_top.sv`; the test cases are rewritten only when they use a task, signal or macro whose declaration changed); the UVM kind: the whole step. `simulate` marks its loop: the engine updates `tb`, then runs `simulate` again |
| `rtl_bug` | a change request for the `rtl` step of the flow that owns the RTL (`handoff_flow`, default `rtl`), scoped to the module (`[rtl:<module>] …`), and to each other module the fix needs (`also`: a new port or signal on another module, its connection in the parent — FR-13 D2: each gets the request and is told the fix spans them). The triage's task lists the project's RTL rule files (the owner's rtl step's stack, the shipped one readable) to read before writing the fix, and a request that names a construct they forbid carries a note telling the rtl step to make the fix within them (FR-13 D1). In an unattended run (`pipeline.auto_approve` / `auto_answer`, or `--yes`) the fix loop runs that flow within the run (`engine.hand_to_flow`, same process, lock and event log), then `tb` and `simulate` on the new RTL; bounded by the fix rounds, a fix that keeps coming back (`escalate_after_repeats`, counted only once the RTL changed after it, and once per version of the RTL it was handed over against: FR-13 B2) becomes a question, and a round after which the RTL did not change or the failures did not go down stops with the hand-off for you. Otherwise `simulate` stays failed until you run that flow. The owner flow's fixes always come before the next simulation (FR-13 B1): a round that also fixes `tb` / `prepare` runs the owner flow first, then those steps, then `simulate` once; when this run does not apply the RTL fix (not unattended, or stalled as above), it does not simulate again for the `tb` / `prepare` fixes alone: they wait in their change requests and are taken in the run after the owner flow's, with the new RTL |
| `prepare_bug` | the program or data the test loads (`src/sw/`, the `prepare` step's: firmware, test programs, golden values) is wrong: a change request for `prepare`, scoped to the test (`[prepare:TC-050] …`); `simulate` marks its loop: the engine updates `prepare` (it changes the sources and builds them again), then runs `simulate` again. Bounded and escalated like `tb_bug` (the wider try: the shared startup code, linker script, Makefile and common routines). Plain testbench with a `prepare` step only, else a question |
| `spec_issue` / `unsure` | a blocking question for you (`spec_gap` / `design_choice`); nothing is changed |

**Evidence from a run before a hand-over** (`flows/dv/debug.py`, plain testbench). Reading the code is where the triage starts, not its proof: on rv32iv_sm it read
the whole path of an illegal flag, found "no wrong gate", and still named a module, which was handed a fix it could not find, round after round. With the tool role
`wave` configured, the triage has debug tools (in-process MCP):

| Tool | What it does |
|---|---|
| `sim_probe(test, scopes, depth, until_ns)` | runs one failing test again through the role `wave`, with a waveform dump of the instances named (paths from `tb_top`; depth 1: their signals, 0: all below); returns the result lines, the dump's id (`D1`, `D2`, …) and its signals |
| `wave_list(dump, pattern)` | the dump's signals matching a pattern |
| `wave_values(dump, signals, start_ns, end_ns)` | each signal's value at the start and its changes in the window (a signal: its full name or the end of it) |
| `wave_find(dump, signal, value, after_ns, nth)` | when a signal takes a value |

The VCD is read by code (`eda/vcd.py`, vendor-agnostic); the role's command makes it (the Synopsys preset: VCS UCLI dumps a VPD from the `script` the role gives, `vpd2vcd`
converts it; the simv must be compiled with `-debug_access+all`). Files: `build/sim/tb/debug/` (D*.log / .vcd). An `rtl_bug`, `tb_bug` or `prepare_bug` hands a fix over only when its
`evidence` names a dump of this triage (the signals, times and values against the spec's; an RTL change request carries it to the owner, a testbench / program one does not: it names the RTL's signals, which the testbench side never sees). One without is asked once more, in
the same session, to show it on a run (or change the verdict); what still has none becomes `unsure` (a question, nothing handed over). Every debug run is in
`dv_triage.json` (`debug_runs`). Without the `wave` role (and for the UVM kind) the triage judges from the files and logs as before, and says so in the log.

A failing test that **passed before** is judged with what changed since ([history.md](history.md)): `simulate` keeps the version of the project each
test last passed with, and the triage prompt gets the versions since that changed the RTL (which flow and step made them), the other files changed
since and the RTL diff; the module's change request carries its own diff since, so the rtl step fixes the change rather than starting over.

A module a generator made (the rtl flow's `csr` step: `src/rtl/csr/provided.json`) is named in the triage prompt ("Generated RTL"): a bug in it is an `rtl_bug`
like any other (the `rtl` step changes it in place, and the change is kept as a patch that the `csr` step applies again when it generates the module again:
[rtl-flow.md](rtl-flow.md) "Generated RTL: changes as patches"), unless your spec forbids editing it or the rtl option `keep_generated` is on: then it is a
`spec_issue` whose proposal names the choices (fix the generator, allow the change in place, revise the spec to the generated behaviour).

The rounds are bounded (`max_rounds`, else `pipeline.max_fix_iterations`) and counted until the tests pass, you regenerate, or you answer (an answer an unattended run
gave with the default does not count; a round that only asks counts as a round). A fix handed over and coming back again after
`pipeline.escalate_after_repeats` rounds becomes a question, not another round — in an unattended run after one wider try first (what was tried, and where else
to look: a testbench fix goes to `tb_top` and the test), so a run without you ends at the bound instead of asking the same question again and again. The testbench is never changed to agree with the RTL: the spec is the reference. Every verdict is in
`schemas/dv_triage.json` (the **Triage** tab). When the triage cannot run (no credentials), the failure is reported as it was.

## Inputs, outputs, folders

| Where | What |
|---|---|
| `spec/`, `schemas/structured_spec.json`, `schemas/final_config.json` | The inputs of `testplan`: the spec flow's results (the testbench sees only these). |
| `src/rtl/` | The released RTL, the DUT: read by code only, by the last phase of `tb` (top, ports, parameters, files). It comes from the [rtl flow](rtl-flow.md). |
| `src/tb/` (`project.tb_dir`) | The testbench: plain SystemVerilog files (`tb_top.sv`, `tests/`, `run.sh`), or the UVM scaffold, the integration (wrapper, `filelist_dut.f`) and the tests. |
| `schemas/` | plain: `test_plan.json` (`testplan`), `selected_testplan.json` (`tb`). UVM: `testplan`: `golden_manifest.json`, `verification_contract.json`, `dv_review.json`, `questions/testplan.*`. `tb`: `tb_architecture.json`, `vip_integration.json`, `dv_worklist.json`, `dv_validation.json`, `dut_integration.json`, `dv_tb_evidence.json`. `prepare`: `sw_manifest.json`. `simulate`: `dv_evidence.json`, `dv_triage.json`, `dv_test_results.json` (plain: every test's status, live). |
| `reports/` | Rendered by code: `dv_review_report.md` (`testplan`); `tb_architecture.md`, `dut_conformance_report.md` (`tb`); `dv_test_results.md` (`simulate`). |
| `src/sw/` | The test programs `prepare` writes (sources, scripts, Makefile); built into its `prog_dir` under `build/` (`build/sw/sw_build.log`). |
| `build/sim/` | Compile and simulation logs (`tb_uvm/*.log`) |

## Independence (enforced)

The testbench is built from the spec alone: the RTL is a black box. Every LLM stage of the flow runs with `deny_dirs` on the RTL (and on `sva/`, the old model and
architecture folders); the RTL stages of the rtl flow, in turn, never see `src/tb/` and `src/sva/`. The RTL is read by code after the verification contract is frozen,
in the last phase of `tb`; a spec / RTL difference is reported as a conformance finding, never adapted to (rules DUT-DV-001..031,
`flows/dv/tb/rules/vlsit_dut_dv_rule.md`). Run the flow with `session: fresh` (the default): no stage shares a session that has seen the RTL.

## Config and tools

- **Settings → `tb`** (the flow's add-on, `flows/dv/addon.py`; also the assistant): testbench kind, VIP location (optional), VIP kind, VIP revision, VIP environment variable, RTL folder,
  DUT top module, smoke test, semantic scope. They are saved flat to `pipeline.step_options.tb` in `q3tui.yaml` (`testbench`, `vip_path`, `vip_kind`, `vip_revision`, `vip_env`,
  `rtl_dir`, `top`, `smoke_test`, `scope`). **The VIP is optional**: a simple IP has no protocol interface to drive with one. `testplan` never waits for it (it only tells the contract stage whether a VIP is there: with none,
  no interface gets the stimulus agent `vip_master`). `tb` uses it when it is set (a VIP that is set must exist) and waits, naming the interfaces, only when the contract has an interface
  driven by a protocol VIP and none is set.
- `pipeline.step_options.tb.uvm_vip` (the nested group, for what the dialog does not have): `vip` (path, kind, revision, env, config), `standards`, `integration`
  (`rtl_dir`, `top`, `incdirs`, `defines`, `simulator`, `smoke_test`, `param_map`, `port_map`), `semantic.scope` (`smoke` | `all`). The flat options are laid over the
  group (a value set in the dialog wins).
- `pipeline.step_options.tb.defines` (plain kind): the testbench's compile defines (see "Importing a testbench").
- `tb:` section of `q3tui.yaml`: `max_fix_attempts` (3), `max_turns` (30), `parallel` (4); the TB tab of the settings dialog. `top_sections` (a list of
  regular expressions on the spec headings tb_top is built from; unset: the built-in list, see "What makes a file stale"). `project.tb_dir` (default `src/tb`).
- **The simv is the RTL as it is now** (plain). The RTL is an input of `tb` (its writers never see it — `deny_dirs` — and skip their LLM stages by their own hashes, which
  leave the RTL out): a changed RTL makes `tb` stale and compiles it again, without writing the testbench again. Each compile that passes stamps the sources it was built
  from (`build/sim/tb/compiled.json`: the hash of the RTL filelist's files and of `src/tb/`); `simulate` compiles again first when they changed since (an RTL changed by
  hand, or no stamp), and fails ("run step tb") when that compile fails. On rv32iv_sm `tb` stayed "up to date" after the rtl flow's fix, and ten rounds ran a simv older
  than the fix.
- **The tests ran on the RTL as it is now** (FR-13 C). The DUT is an input of `simulate` too (`SimulateStep.dut_files`: plain, the files of `src/rtl/filelist.f` and that
  file; UVM, the RTL folder of the integration): a changed RTL makes `simulate` stale even when `tb` keeps the testbench as it was, and the flow is not marked
  passed (`passed/dv`) until `simulate` ran on it (FX1B venc_tq: `--only tb` after a PPA change of the RTL marked the flow passed with the tests of the old RTL). A
  simulation recorded by a Q3TUI from before (its hash of the testbench's files only, `inputs_before`) is kept while the DUT is the one it ran on, by the first
  evidence there is: `tb`, which takes the same RTL (by content), is up to date and the simulation ran after its last run; else the DUT's files have the content
  they had in the version of the project's history ([history.md](history.md)) current when the simulation started (`started` of `schemas/dv_test_results.json`, at
  the latest when it was recorded: `history.version_at`, `changed_since`); else, without a history, no DUT file was written after it started. Otherwise it is
  stale (FX1B's dv_run7 pattern: `tb` ran on the changed RTL after the simulation). The upgrade makes nothing stale that ran on the RTL as it is — a checkout
  that only rewrote the files' times included (pipeline.md "Inputs added by a later Q3TUI").
- Tool roles (`config/tools.json`, see [flows.md](flows.md) "Tools"): plain: `sim` (compile `tb_top` with the RTL; its log is read by the `parse` of the role) and `run` (run the simv with `+TC={tc}`); UVM: `sim_uvm` (compile with the VIP and the RTL) and `run_uvm` (run one UVM test): VCS; `prepare`: `sw_build` (make), `riscv_gcc`, `iss` (Spike), see above. `q3tui tools init`
  writes templates. Tests that need real VCS are skipped unless it is set up (`Q3TUI_VCS_MODULE`).

## TUI (`flows/dv/panels.py`)

Read-only tables over what the steps wrote, before the usual Files / Questions tabs. The hint above a table turns into a warning when something needs you.

| Step | Tab | Rows (from) | Warns when |
|---|---|---|---|
| `testplan` | **Tests** | each test: id, name, kind (plain, with an imported plan: imported-kept / imported-changed / new), number of REQs, description (the contract's tests, or the plain test plan); the detail pane has the REQs |  – |
| `testplan` | **Requirements** | each requirement: category, status (planned / open / blocked / not_observable / …), the tests that check it (the contract's, or the spec's with the plan's coverage) | a requirement is open, blocked or draft (answer on the Questions tab) |
| `tb` | **Test cases** | plain: each test case: selected, compile ✔ / ✘, origin (with an imported testbench: imported-kept / written / new), file (`selected_testplan.json`) | a selected test case does not compile |
| `tb` | **Regions** | each region of the testbench the agent (or you) implement: kind, owner, done (`dv_worklist.json`) | regions are still open |
| `tb` | **Conformance** | where the released RTL differs from the contract, and the validation findings (`dut_integration.json`, `dv_validation.json`) | a finding has severity error |
| `prepare` | **Programs** | each test that loads files: ready / missing / external / not built, the files (`sw_manifest.json`) | a test's files are not ready |
| `simulate` | **Tests** | plain: every selected test: PENDING / RUNNING (with its time so far, yellow past 1.5× its estimate) / PASS / FAIL / TIMEOUT / BLOCKED / ERROR / NOT_RUN, the estimate (**Est.**: its time in the run before), the result of the run before, the note; a line with the counts and the time left (the estimates of the running and pending tests on the run's slots, in their start order; a test without an estimate counts as their median) (`dv_test_results.json`, rewritten as each test starts and ends; the plan's tests not run yet: `–`) | a test did not pass |
| `simulate` | **Evidence** | each run: status read from the log, UVM_ERROR / UVM_FATAL, log (`dv_evidence.json`) | a run is not PASS |
| `simulate` | **Triage** | each judged failure: verdict, where it goes, RTL module, summary (`dv_triage.json`) | an RTL bug, a spec issue or an unsure verdict waits for someone |

The tables are empty (with a note on what writes them) until the step has run.

## Gates

`parse` and `testplan` are human (gate 1, and the review of the contract); `config`, `tb`, `prepare` and `simulate` sign themselves when their checks pass (gate modes:
`pipeline.gate_modes`).

## Not in this flow

- Importing a testbench for the UVM kind, or one the plain kind did not make (see "Importing a testbench"): reported as not imported.
- Formal, functional coverage closure, `sva`, `verify` and `doc` of the former VLSIT flow: no assertions step, no RTM / mutation testing, no generated specification
  document.
