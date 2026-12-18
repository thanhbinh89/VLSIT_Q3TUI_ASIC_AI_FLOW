# Changelog

## Unreleased

- Question ids (FR-11): a question keeps its id only when it is the same question (the same text, or a rewording); an id the
  model copies onto another question is not kept, and a new question is numbered above every id its step ever used (questions
  file, answers file, accepted defaults, closed questions). An answer or accepted default closes only the question it was given
  to: its record keeps the question text; a record of another text leaves the question open, marked "id reused before FR-11"
  in `q3tui questions` (projects from before: nothing goes stale, no file changes). `q3tui questions --all` shows every earlier
  text of an id. New: `q3tui answer ID --accept-default` (TUI picker "Confirm the assumption", `/answer ID --accept-default`,
  assistant `confirm_question`) confirms a question's assumption as its answer without handing it on: no step runs again.
  docs/spec/pipeline.md "Question ids and records", "Questions and approval".
- Questions Markdown rewritten outside a run (FR-11 R7): a confirmation (or an answer, accepted defaults) rewrites the step's
  questions file with the step's own writer (the plain testbench's `tb.md` keeps its title), and a step that takes that file as
  an input and was up to date stays so with its inputs hash unchanged: confirming a `tb` question of the plain testbench no
  longer makes `simulate` out of date. docs/spec/pipeline.md "Question ids and records".
- Sanity CDC waivers for a violation without source, destination or convergence point (FR-12): an INTEGRITY_* violation that names
  its object only as `SeqElement` (`INTEGRITY_ASYNCRESET_COMBO_MUX`) is waived with `-filter {SeqElement == "<element>"}`, else by
  its message when that is plain text (a `SETUP_*` without objects too), instead of becoming a question. Waiver scripts of other
  violations are unchanged. docs/spec/sanity-flow.md "How a waiver names its violations".
- Combinational loops (FR-13 A, `q3tui design parse`, `comb_loops`): inside one procedural block a read after an assignment reads the
  value just assigned, so `a = reg; b = a; a = a & b;`, carry-save chains and compressor trees written level by level, and a struct
  written field by field close no loop. A variable read before it is assigned and fed back through another variable is still a loop,
  as are loops through other blocks, assigns and instances; a loop's path keeps the block's variable it goes through.
  docs/spec/architecture.md "Combinational loops".
- dv fix loop (FR-13 B): the RTL fix a simulation hands over comes before the next simulation; a round whose RTL fix this run does not
  apply (not unattended, or stalled) no longer simulates again for its tb / prepare fixes alone: they wait and are taken with the new
  RTL. An RTL fix handed over again before it was applied counts as one try. docs/spec/dv-flow.md (the `rtl_bug` row).
- `simulate` and the RTL (FR-13 C): the DUT's files are inputs of `simulate`, so an RTL change makes it out of date and the dv flow is
  not marked passed until it ran on the new RTL. A simulation recorded before (testbench files only) is kept while the RTL is the one it
  ran on (`tb` up to date and run before it, else the history's version at its start): the upgrade makes nothing stale that ran on the
  RTL as it is. docs/spec/dv-flow.md, pipeline.md.
- RTL rules and multi-module fixes (FR-13 D): `ppa_optimize` gets the owner rtl step's rule files, and a fix naming a construct they
  forbid (`$signed` under TYP-01, …) is asked once more to be written within them, else dropped; the dv triage reads the rule files
  before an RTL fix. A PPA fix and a triage verdict (dv, smoke) name every module the change needs (`also`): each gets the request.
  docs/spec/fpga-flow.md "PPA optimization", dv-flow.md, rtl-flow.md.
- Child project files in the inputs hashes (FR-14): a file of a child project is named by the child as `child_projects` writes it
  and its place in the child (`../isp_raw/src/rtl/filelist.f`), not by its absolute path, so an integration project and its
  children checked out or copied elsewhere in the same layout (another worktree, the main checkout, a scratch copy whose children
  are links) find `parse`, `rtl` and the steps after them up to date. Steps recorded before stay up to date where they ran; new
  `q3tui rekey` (there) or `q3tui rekey --from <where they ran>` (in a copy) re-records them, changing only their inputs hash. Any
  other input outside the project keeps its absolute path; `q3tui status` names it on a step that is out of date ("inputs hashed
  by absolute path: …"). docs/spec/pipeline.md "Changes propagate…" (8), rtl-flow.md "Child projects".
- Importing a plain testbench (FR-DDR-01): `q3tui --flow dv import X/src/tb --kind tb` takes a testbench the dv flow made in another
  project, with its test plan (`schemas/test_plan.json` of X, or `--plan FILE`). `testplan` goes on from the plan, without the LLM when
  every requirement is the same here and covered; `tb` keeps each test case and `tb_top.sv` that were made for the same inputs and pass its
  checks, and writes the others with the reason in the log. Requirements are compared by their texts, since `parse` numbers them per
  project: the same text under another id is renumbered by code, another text is a change, `--req-map FILE` says which is which. What X
  had not brought up to date itself is out of date here too, and the import says so. Importing again brings what changed in X and leaves
  what was made here. Each test case is marked imported-kept / imported-changed / written / new (test plan, Test cases tab, test report);
  references from the imported testbench into the DUT are reported. The TUI (`/import`) and the assistant (`import_file`) take the same
  options. The project's own `src/tb` can be imported in place (a checkout without `.q3tui/`). The UVM kind takes no testbench, and says
  so. docs/spec/dv-flow.md "Importing a testbench".
- Test plan updates of the plain testbench (FR-DDR-01): the planner is shown what the plan leaves out of simulation and the conditions of
  its test cases, and says which test cases it changed; every other entry stays as it was, under its id, and so does what is left out of
  simulation. An answer, a change request or one changed requirement no longer has `tb` write test cases again that the planner only
  worded anew. A dropped test case is in the log, a change request without effect is a warning. A change request for one test case
  (`[testplan:TC-002] …`) reaches the planner. docs/spec/dv-flow.md "The plain kind".
- Stopped runs of `tb` (FR-DDR-01): a file that a session was writing when the run stopped (an error, Ctrl-C, a kill) is looked at again by
  the next run, and a test case that uses a declaration of `tb_top.sv` that had changed is still written. A test case that does not apply
  to a configuration keeps its file. docs/spec/dv-flow.md "What makes a file stale".
- Compile defines for the plain testbench (FR-DDR-01): the `tb` option `defines` (`{NAME: value or "${PARAM}"}`, values from
  `final_config.json`) goes into the compile's file lists. Another value of a parameter that the testbench takes by one is compiled again
  without the LLM. docs/spec/dv-flow.md.
- A project in git (FR-DDR-02): a checkout at another place that has `.q3tui/pipeline.json` and `.q3tui/imports/` goes on from where the
  project was, without running a finished step again. The import records (`.q3tui/imports/<kind>.json`) name the folder imported from, its
  project and the test plan's file relative to the project, no longer by their absolute path: they hold no path of the machine, and a
  folder inside the project that was imported from (a reference project with its RTL) is denied to the LLM stages in a copy or another
  checkout too, where the absolute path pointed at the first one. Records from before are read as they are; nothing goes out of date.
  What to commit: docs/spec/project-layout.md "A project in git".

## 0.1.0 — 2026-10 (Beta)

- Spec flow (spec → parse → config), rtl flow, dv flow, sanity, fpga and asic flows.
- TUI, CLI and assistant with the same actions; `q3tui auto` runs the whole chain unattended.
- Release notes of the DUT-DV UVM backend: [docs/RELEASE_NOTES_DUT_DV.md](docs/RELEASE_NOTES_DUT_DV.md).
