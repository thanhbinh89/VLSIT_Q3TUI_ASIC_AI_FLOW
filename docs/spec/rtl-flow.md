# The RTL flow (`flows/rtl/`)

RTL from a spec, checked: generate, format, style-lint, smoke-test. It stands alone (pick it with `pipeline.flow: rtl`):
its front half reuses the [spec flow](spec-flow.md)'s steps (spec, parse, config: code in `flows/spec/`) and its `rtl` step has its own generator base
(`flows/rtl/rtl/`: `gen.py`, `plan.py`, `task.py`, `rules/`), so the flow does not need the removed VLSIT tb / sva / verify / doc steps.

```text
spec ─► rules ─► parse ─► config ─► csr ─► rtl ─► format ─► style_lint ─► smoke
 human  code+LLM   human     auto    LLM+tool  LLM+tool  code     code+LLM    code+LLM      (no gate from `rules` on)
(setup)          (spec flow code)
```

| Step | Kind | What it does |
|---|---|---|
| spec, parse, config | `spec`, `vlsit_parse`, `vlsit_config` | The spec flow's steps as they are (`rules` is setup: it needs none of their results, so it runs right after `spec` and fails fast on contradicting rules) ([spec-flow.md](spec-flow.md)): requirements `REQ-NNN`, parameters, module map, questions |
| rules | `rtl.rules` | Reads the rule stack, checks it for contradictions **before any RTL is written**, writes the Verible flags (`src/rtl/style_lint/verible.flags`, `format.flags`) |
| csr | `rtl.csr` | The software-visible registers from the CSR generator (see "CSR"): register map drafted from the spec, checked, generated, provided to `rtl` |
| rtl | `rtl.rtl` (generator base in `flows/rtl/rtl/gen.py`, rule files in `flows/rtl/rtl/rules/`: `rtl_rule.md`, `rtl_rule_default.md`) | RTL per module into `src/rtl/` (`project.rtl_dir`, `options.rtl_dir`), rule check by code, lint (role `lint`), synthesis, update-not-re-run. Follows the rule stack |
| format | `rtl.format` | `verible-verilog-format` with `format.flags`. Code only |
| style_lint | `rtl.style_lint` | Verible lint with `verible.flags`, judged by an LLM; fixes go back to their owners |
| smoke | `rtl.smoke` | A basic-function testbench written from the spec alone, compiled with the RTL and run |

The chain runs by itself: `rtl → format → style_lint`, and when `style_lint` finds something to fix it hands it back to `rtl` (scoped change request
`[rtl:<module>] …`), which updates that module only, then `format` and `style_lint` run again; then `smoke`, whose failures go back the same way. The
engine's fix loop does this (`meta["loop"]`, as `verify`), bounded by `options.max_rounds` of `style_lint` and of `smoke` (else
`pipeline.max_fix_iterations`). A bound reached fails the step: leftovers are never passed. The rounds of `smoke` are counted until the test passes (a pass, `--regenerate smoke` or new
answers to its questions start the count over), not per `q3tui run`: running again on the same failing RTL does not give it new rounds.

The `rtl` step updates a module when what it was built from changed (requirements, parameters, child files, answers, rules); a reworded module
description alone is not a change (the hash ignores it), so a spec update that makes the parser reword every description does not start an LLM update of every module.

## Layout

```text
<project>/
├── spec/                       spec.md (input)
├── config/rtl_rules.md         YOUR rules (optional; `q3tui act rtl_rules_init` writes a skeleton)
├── config/skills/<name>/SKILL.md   YOUR skills (optional): replace or add a playbook the LLM stages may read
├── src/rtl/                    RTL (+ filelist.f, synth scripts of the rtl step) and the generated CSR module (+ the tool's models)
│   ├── child/                  provided.json (the registry of the child projects' files copied into src/rtl; code writes it)
│   ├── csr/                    csr_map.json (the register map: yours after the first draft), csr.xlsx, debug.json, provided.json, csr_report.json
│   ├── style_lint/             verible.flags, format.flags, rules_resolved.md, rules_check.json, format.json, style_report.json
│   └── smoke/                  tb_smoke.sv, smoke_plan.md (+ .json), filelist.f, smoke_report.json
├── schemas/                    structured_spec.json, final_config.json, synth_report.json, questions/<step>.* (as in the spec flow)
├── reviews/                    parse_reviews.json, config_reviews.json (yours, as in the spec flow)
├── build/sim/                  lint / synthesis logs of the rtl step (disposable)
└── .q3tui/                     internal (work folders in .q3tui/rtl_flow/<step>/, backups in bkp/)
```

The generator's folder is `project.rtl_dir` (default `src/rtl/`; `options.rtl_dir` moves it for one step). The spec and rtl flows share the project's `pipeline.json` and `schemas/` by step name (`spec parse config`). The whole layout: [project-layout.md](project-layout.md).

## CSR (the registers are generated, not written)

The [CSR generator](https://github.com/nguyenquanicd/CSR-Generator) (CSR-Generator; APB-CSR-Generator before 3.0) turns an Excel register map into one
register block on a bus (address decode, the bus's handshake and error responses, `rw` / `ro` / `rwi` / `w1c` fields, `w0c` / `w2c` / `r2c` from 2.2, `wo`
from 3.1, an optional clock-domain-crossing bridge). The bus is APB4 up to 2.x; from 3.0 it is the map's `protocol`: APB4 completer, AXI4-Lite or AHB-Lite
subordinate (FR-02, below). Q3TUI drives it; it is not shipped:
`q3tui act csr_tool_install` clones it to `~/.q3tui/tools/CSR-Generator`; also found by `options.tool_dir`, `env.CSR_GEN_HOME` of the `csr_gen` role in `config/tools.json` (no shell export needed), `$CSR_GEN_HOME`, `~/.q3tui/tools/APB-CSR-Generator` (the clone's name before 3.0), `<project>/tools/…`. Role `csr_gen`
(`{python} {tool}/CSR_Generation.py {workbook} {sheet}`, Q3TUI's interpreter: it has `openpyxl`; 3.5 also takes `--vlsit-style`). Every version of the tool works. Version 2.0
(2026-10-28) renamed the bus, clock and reset ports (`i_clk_apb`, `i_apb_psel`, `o_apb_prdata`… instead of `i_bus_clk`, `i_psel`, `o_prdata`…), the
synchronizer model (`m_csr_sync` instead of `m_vlsi_synch`) and the header (` * Author :` / ` * Date :` lines). Q3TUI reads the ports from the generated
file, takes whichever synchronizer model the tool wrote and ignores either header's per-run lines. A module made by the older version keeps its names until
the map changes. The next generation then renames its ports, and the `rtl` step updates the parent that instantiates it.

**Version 3.x and the bus (FR-02).** Version 3.0 keeps no `models/` folder in the tool (it writes the models per run), so the tool is recognised by its
`CSR_Protocol_Generation.py`; its version is read from `VERSION` in `CSR_Generation.py` (`csr_report.json` `generator`). The map says the bus
(`protocol`: `APB4`, `AXI4-Lite`, `AHB-Lite`) and its options (`strobe_mode`; AXI4-Lite `outstanding`, `rd_depth`, `wr_depth`; AHB-Lite `ahb_endian`), which
go into the workbook's configuration block (`Protocol` stays `APB` for APB4, the value every version reads). The step option `protocol` fixes the bus for the
whole project: the prompt says so, and a map on another bus is a problem (back to the LLM; your edited map stops the step). A bus or a field type the installed
generator does not make (AXI4-Lite with a 2.x tool, `wo` before 3.1) is a problem too, before the tool runs: a 2.x tool would make an APB4 block silently.
Version 3.x lists what it wrote in `RTL/filelist.f`: the block, `m_csr_sync` and, for AXI4-Lite / AHB-Lite, the request / response queues `m_csr_sync_fifo`
and `m_csr_async_fifo`; the step installs and provides them all (one RTL source holds both clock architectures, chosen by `PARA_ASYNCHRONOUS`, so a model of
the other architecture is in the filelist but not elaborated). The port list is read with comments removed (3.x writes `);` inside a parameter comment).

`csr` (mode `auto`: only when the spec says register / CSR / SFR / memory-mapped, else no LLM and nothing generated; `on` always; `off` never):

1. **LLM, skills `csr-register-map` and `csr-tool`, tool `csr_check`**: drafts the register map from the spec (module name from the module map, the bus and
   its options, registers, offsets, fields, access types, resets, asynchronous or not, the REQs). `csr_check` validates a map and, with the generator installed, really generates it in
   a scratch folder and lists the ports it will have. Questions (`spec_gap`) for what the spec leaves open.
2. **Code**: `reserved` filler for uncovered bits, the checks the tool does not do (duplicate / misaligned offsets, overlapping or out-of-range fields, a reset
   too wide, identifiers, 32-bit data only, a bus or type the generator does not make, a bus other than the project's; a map with problems goes back to the
   LLM, 3 tries), the workbook in the layout the tool reads, running the tool, and installing `src/rtl/<module>.sv` and the tool's models (every file of its
   `filelist.f` from 3.0; before, the synchronizer when asynchronous) after `project.backup()`. The tool's header (user, time) is not a change.
   `src/rtl/csr/provided.json` declares them *provided*.
3. **`src/rtl/csr/csr_map.json` is yours after the first draft** (like `sdc.json`): edit it and the step generates again with no LLM; the LLM is asked only when the spec
   changed (it gets the current map and the changes, and keeps your edits).

Provided modules are in the `rtl` step's plan (the parent instantiates them and is updated when they change), in the filelist, the design lint and the synthesis;
the `rtl` step never writes them from the spec nor rule-checks them, and they are not its outputs, but it **fixes their lint findings in place**: a small
session gets the findings and the file and must keep the module name, the ports, the registers and the header (waivers such as `lint_off UNUSEDSIGNAL`
around protocol bits the design does not use are fine). The parent's snapshot follows a generated child's ports, not its text, so such a fix updates no
other module. The csr step remembers what the tool made (`step_meta.csr.generated`): while the tool makes the same module the fixed file stays; when the
map changes, the new module replaces it (backed up) with those changes applied again (below). A change request scoped to a generated module
(`[rtl:m_soc_csr] …`: the dv flow's simulation triage, or yours) is applied in place the same way (a small session that changes only the behaviour it names).
Option `keep_generated: true` (Settings → rtl): never edit them, lint findings and change requests are warnings only.

**Generated RTL: changes as patches** (`flows/rtl/lib/patches.py`). Every change to a generated module — the `rtl` step's lint fixes and change requests, an
edit by hand — is recorded: `src/rtl/csr/patches/<module>.patch` is a unified diff from what the tool made (kept in `.q3tui/csr/<module>.sv`) to the file in
`src/rtl`, `<module>.md` says why, change by change. When the tool makes the module again (the register map changed), the `csr` step applies the patch to
the new file by code: each hunk where its lines are now, with GNU patch's fuzz (up to 2 context lines dropped at each end) and the tool's date lines
matching any date. A hunk that fits nowhere goes to the `rtl` step as a change request with the reasons (`[rtl:<module>] …`). Delete the patch to drop the
changes. A module generated before patches were kept gets its base the first time it is changed (its earlier changes are then part of the base). The csr step ends the generated file with a newline (the tool does not: `EOFNEWLINE`).
`format` and `style_lint` leave them alone; `smoke` compiles the whole design but its writer cannot read them (`src/rtl/csr/` and every RTL file are denied).
Generated code is never rewritten by an LLM.

## Child projects (provided RTL)

An integration project (a parent) assembles sub-IPs that are Q3TUI projects themselves. `pipeline.step_options.rtl.child_projects: [../npu_ctl, /abs/npu_dma]` lists their roots
(relative to this project or absolute; `~` / `$VARS` expanded, duplicates dropped; Settings → rtl, one per line). A child has its own `q3tui.yaml` and a `filelist.f` in its RTL folder
(from ITS OWN config: `pipeline.step_options.rtl.rtl_dir`, else `project.rtl_dir`, else `src/rtl`). Else the `rtl` step waits (`missing_input`) and says what is missing ("run its rtl flow first");
so it does for a child that is this project or lists it (a cycle). The `parse` step of any flow reads the option too.

**The copy** (start of the `rtl` step, code): only the files the child's `filelist.f` lists, byte for byte, flat into this project's RTL folder. The parent's filelist lists files only: a line
starting with `+` or `-`, a missing file or a suffix other than `.sv` / `.v` stops the step. Each file must hold exactly the one unit (module / package / interface) it is named after. The same unit
with identical bytes in two children is copied once; different bytes stop the step naming both sources. A unit this project's csr step makes too (the CSR generator's models have the tool's
names, so a parent and a child with a CSR both have them) stays this project's file when the child's has the very same bytes: neither copied nor recorded (log "`m_csr_sync`: the same file as this
project's own (csr step): kept as this project's"); other bytes stop the step naming both files ("both projects must use the same CSR generator version, or rename one of them"), and the csr step never
overwrites a recorded copy with other content (it stops naming the child project). A file here named like a child unit that is not a recorded copy (and differs) stops it too: "`<file>` is not a recorded
copy of <child>: if it is an earlier copy, delete it (it is copied again); else rename one of them"; one with the child's very bytes is taken as the copy. A child that is itself a parent
contributes every file of its filelist; the owner of what it got from its own children comes from its registry (a middle project's copy that differs from the owner's file is a warning: run that project's rtl flow first).

**Registry** `<rtl>/child/provided.json` (code writes it), keyed by unit, in copy order: `kind: "child"`, `owner` (the project that owns the file), `child` (the listed project it came through),
`source`, `sha256`, `file`, `unit`, `instances`, `top: true` on each child's top. Paths are relative to this project (`../cha`, `../cha/src/rtl/m_cha_top.sv`). A damaged registry makes the rtl,
format, style_lint and smoke steps wait ("…/child/provided.json is damaged (…): delete it, then run again (copies that differ from their child are then reported: delete them too, they are copied again)").

**Read-only everywhere.** A hand edit of a copy is restored from the source with a warning naming the owner; units no longer provided (or the option removed) lose their copies and the registry (backed up).
Every LLM stage of every step, and the TUI assistant, gets the copies and the registry as read-only files (the file-access hook denies Edit / Write). `format`, `style_lint` skip them
(`style_report.json`: `provided: {unit: owner | "csr"}`, only with child projects), and `rtl_files` leaves them out.

**The `rtl` step.** Child units are in the plan as provided modules: never written, rule-checked, REQ-tagged or style-linted; in the filelist first (registry order), then the own modules in compile order;
in the design lint and the synthesis. The writer of an instantiating module gets the child's file path marked read-only; an own module follows the child's header (ports, parameters), so a change inside a child
re-checks the parent without an LLM update. A child top that no module instantiates goes under the plan top; a plan top that is a child unit stops the step. REQs the plan puts on a child unit move to
the own module that instantiates it, else the top (warning). Lint findings in a child file are one warning per unit ("U (child project O): n lint finding(s), not fixed here — fix it in O, then run this project again"):
never fixed, not counted against `lint_max_warnings`. A change request `[rtl:<child unit>] …` is refused (`StepDef.refuse_change`: "refused: `U` belongs to the child project O (read-only here): fix it in O,
then run this project again"), by `q3tui change`, the assistant and every hand-off alike; one already queued is dropped with a warning. `synth_report.json`: `modules` lists own modules only;
`child_modules: {unit: {file, owner, child, source, sha256, lint_findings}}`.

**Synthesis (deliberate).** A synthesis error attributed to a child unit is never sent to a fix session: the step fails naming the unit and the owner ("U is read-only here: … fix it in O, then run this project again"),
and the failure is not cached, so a re-run fails the same way until the child is fixed. FR-01 R4 asks for a warning; a design that does not synthesize never passes here. An error line naming an own module and
a child's (Yosys: ``Module `m_cha_top' referenced in module `m_par_top' …``) is the own module's: the own modules are matched first, so it goes to a fix round.

**Staleness.** The `rtl` step's inputs are each child's `q3tui.yaml`, filelist and listed files, the registry and the copies. A child change makes it stale; its run copies again, then every step that reads
the RTL is stale in turn (content hashes). `parse` also reads the children's filelists (a code-only re-fit, no LLM, when only children changed). A child's file is named in the hashes by the child as
`child_projects` writes it and its place in the child (`../cha/src/rtl/m_cha_top.sv`; FR-14), never by its absolute path: the project and its children copied or checked out elsewhere in the same layout
(another git worktree, the main checkout, a scratch copy whose children are links to them) are up to date there. Steps recorded before FR-14 (absolute names) stay up to date where they ran; `q3tui rekey`
(there, or `--from <that folder>` in a copy) records them under the new names ([pipeline.md](pipeline.md) "Child project files named by their absolute path").

**Child status.** Per child a warning when it has no history mark `passed/rtl` ("child project ../cha has not passed its own rtl flow (no history mark passed/rtl)"), when its listed files or filelist changed since that mark,
or when its history cannot be read. The child's history is only read, never written.

**Parse.** The spec's module map and `top_module` stay (no `fit_to_design`, also with an RTL import record). A requirement mapped to a child module moves to the own module that instantiates it (walking up), else the top
(warning); child modules in the module map get `provided_by: <owner>`; a child `top_module` is replaced by this project's own root (warning).

**Other steps and flows.** Smoke and dv simulation triage: an `rtl_bug` in a child module becomes a blocking question (decision `child:<owner>`; options: fix it in O, or the use of the module here is wrong), never
a change for `rtl`. A verdict whose module is none of the design's (an instance name) goes to one of this project's own modules, never a child's; a fix the rtl step refuses all the same is that question too,
never counted as handed over (no fix round spent, nothing in the history of what was tried). Sanity: the waiver review sees the child units and the child's reviewed waivers; a `fix_rtl` on a child unit becomes `ask` naming the owner, and `sanity_handoff` never sends one; `q3tui loop` keeps and
restores the best RTL without the copies and the top-level `child/` folder. FPGA / ASIC: `ppa_optimize` drops a fix on a child unit, `ppa_handoff` / `asic_handoff` refuse it ("ID not handed off (U belongs to the child project O: fix it there)"),
`fpga_port` drops the porter's orders on child units (`fpga_port.json` `refused`, only when there are some), `asic_port` findings carry the `owner`, and the panels show "refused → O". The dv, sanity, fpga and asic flows build from the RTL folder / `filelist.f`, so they use the assembled design as it is.
The history records the registry (each copy's sha256) like any project file.

## Rules

Markdown, one rule per bullet `- **ID** text`. The stack, **first file wins**: your `config/rtl_rules.md` (when it exists), then Q3TUI's default
`rtl_rule_default.md`. The same id in both is an override. The same stack goes to three readers: the RTL generator (the `rtl` step's prompt;
your file is also one of its inputs, so editing it updates the modules), the `rules` step (→ flags) and the style judge. Q3TUI's own naming check
(`rules_check.py`) is a profile by code; a rule that changes a name pattern is half applied unless `options.naming` of `rtl` says the same: the
`rules` step warns about it. The judge is not shown the raw profile flags: `rules_check.describe` gives it what each on/off check does exactly
(`forbid_wire_reg`: a declaration starting with `reg` / `wire` / `integer` is a violation, `wire` on a port is accepted; `forbid_two_state`: a signal
declared `int` / `bit` … is a violation, a for-header loop index is not), so it does not call the rule text a contradiction of the code.
Portability checks by code that no rule file states (always on, the generator's instructions say them): **ENM-06**, an enum member chosen by `? :`
without a cast (`w_st_nxt = c ? ENUM_ST_A : ENUM_ST_B`) — Verilator accepts it, Icarus (the smoke compile) does not ("requires an explicit cast"). Kept
out of `rtl_rule_default.md` on purpose: the rule text is part of every module's snapshot, and a new line there would re-check every module of every project.

`rules`: one LLM stage, skills `verible-flags` and `rule-consistency`, tools `verible_help` / `verible_check_flags`. It answers with findings,
the lint flags, the format flags, the rule→Verible mapping and the rules Verible cannot check. An `error` finding (a contradiction) fails the step
with the exact text to change in your file; `warning`s are logged. Code: the rule stack and its diff by rule id (nothing changed → no LLM; a change
→ the task names the changed rules and gives the flags as they are), the flags' shape check (`--rules` / `--ruleset` / `--rules_config` /
`--waiver_files` only, no rule both on and off) with up to two repair rounds, and writing the files.

## format

Whitespace only, enforced: each file is formatted as a copy, written back only when it is the same code once whitespace is dropped, after
`project.backup()`. A file with a syntax error is left to `rtl` and `style_lint`. A file you edited by hand (its hash is not what the `rtl` step
recorded) is never touched silently: a blocking question asks first. The formatted files are recorded as the `rtl` step's outputs again, so a format
is not mistaken for your edit (your edited files stay flagged as yours). `q3tui act format_now [files=a,b]` formats on request.

## style_lint

Code runs Verible (the findings are ground truth). No finding: no LLM. Otherwise one judge stage (skill `lint-triage`; Read / Grep / Glob, the tools
`verible_lint` to test a hunch) answers per module: `fixes`, `flag_problems`, `waived` (accepted, with the rule that allows it), `questions`. Code
dispatches: a fix → `rtl` as `[rtl:<module>] …`, a flag problem → `rules`, a waiver is remembered (the next run does not judge it again), a syntax
error goes to `rtl` without the LLM. The judge edits neither the RTL (the `rtl` step's) nor the flags (the `rules` step's).

## smoke

Independent of the RTL: the writer sees the spec, the requirements and the configuration; every RTL file and `style_lint/` are in its
`deny_dirs` (the folder `src/rtl/` itself cannot be: `src/rtl/smoke/` lives in it). It works with the skill `smoke-testbench` and the tools `smoke_compile` /
`smoke_run` (roles `sim` and `run`), so it iterates by itself; a compile error about a name means its reading of the spec's interface differs from the
design: it fixes its side or asks a `spec_gap` question, it never adapts to the RTL. Result lines: `SMOKE_RESULT <id> PASS|FAIL …`,
`SMOKE_SUMMARY total=<n> failed=<n>`; no line, a timeout or a mismatching summary is a failure. **Code decides the result**: it compiles and runs
again after the writer. On a failure a second LLM (skill `smoke-triage`, may read everything) gives a verdict per failing behaviour: `rtl_bug` →
`[rtl:<module>] …` to `rtl` (and to each other module the fix needs, `also`: a new port or signal on another module — FR-13 D2); `tb_bug` → a change request to `smoke`; `spec_issue` / `unsure` → a blocking question (kind `spec_gap` / `design_choice`).
Update, not re-run: the testbench is rewritten only when the spec, the requirements, the parameters or your answers changed (the task says what);
a changed RTL only compiles and runs again. While a fix handed to `rtl` / `rules` is pending the step waits (`missing_input`), so it never looks at
RTL that is about to change. **A failing smoke test is never "done"**: when the triage hands nothing over and only produces questions, the step fails and
names them (`needs your decision on SM1, …`); `auto_answer` does not approve them. The step ends done only when the test passes.

## Skills

A skill is `<name>/SKILL.md` (front matter `name`, `description`; the body is the playbook). The stage's prompt lists them with one line each; the LLM
reads the ones the task needs and decides how to use them. Q3TUI scripts nothing inside a skill: it gives tools, confines files and checks the
result by code. Search order, first wins per name: `<project>/config/skills/`, `~/.q3tui/skills/`, the flow folder's `skills/`, the built-in
`flows/rtl/skills/`: so a project replaces or adds a playbook by dropping a folder. Built-in: `csr-register-map`, `csr-tool`, `verible-flags`, `rule-consistency`,
`lint-triage`, `smoke-testbench`, `smoke-triage`. Skills are not part of a step's staleness (like prompts, they apply to the next LLM task).

## Tools (`config/tools.json`, by role)

| Role | Used by | Template (`q3tui tools init`) |
|---|---|---|
| `verible_lint` | rules, style_lint | `verible-verilog-lint {args} {files}`, parse `verible`, exit code 1 (findings) is a result |
| `verible_format` | format | `verible-verilog-format {args} {files}` (`--inplace` added by code) |
| `lint`, `synth` | rtl | your lint and synthesis commands (the reference set has examples) |
| `csr_gen` | csr | `{python} {tool}/CSR_Generation.py {workbook} {sheet}` |
| `sim`, `run` | smoke | your simulator's compile and run commands |

The flow brings no defaults: every role is read from your `config/tools.json` (`q3tui tools init` writes templates, `presets/flows/rtl.json` for the Verible and CSR roles). A missing tool makes its step wait (`missing_input`) with a message naming the
role: a check whose tool is missing is not passed. There is no fallback between tools; configure `sim` / `run` for the simulator you
have in your `config/tools.json`. In-process MCP tools for the stages: `verible_help`, `verible_check_flags`, `verible_lint`, `smoke_compile`, `smoke_run`
(they run the roles; the runtime caps their output).

## User actions (assistant tools, `q3tui act NAME key=value`, `/act`)

`rtl_rules_init` (skeleton of `config/rtl_rules.md`), `csr_tool_install`, `csr_show` (the register map and the generated ports), `style_show` (the rule stack, the flags, the last style and smoke results), `format_now [files]`.
Settings (Settings dialog → step tabs): `rtl.keep_generated`, `csr.mode`, `csr.tool_dir`, `style_lint.max_rounds`, `smoke.max_rounds`, `rtl.child_projects` (one project root per line).

## Known issues

- **KI-1: the generated CSR module is an exception to the VLSIT RTL Design Rules (REF-003).** The CSR generator's module (1.x shown here) has its own port names
  (`i_bus_clk`, `i_bus_rstn`, `i_reg_clk`, not `i_clk_<domain>` / `i_rst_n_<domain>`), untyped `input` / `output` declarations, `localparam PARA_*_OFFSET`
  and a placeholder CDC synchronizer (`m_vlsi_synch`). It is treated as *provided*: not rule-checked, its lint findings fixed in place (or only reported with `keep_generated`), `format` / `style_lint` skip it.
  Modules of child projects (below) are exempt in the same way; unlike the CSR module they are never edited, whatever `keep_generated` says.
  The spec's rule is "no project-local RTL exceptions": this one is accepted for now. Not decided yet: a thin wrapper that renames the ports, or recording
  it as a decision in section 20 of the spec.
- **KI-2 (resolved): the RTL goes to `src/rtl/`, the folder every flow reads.** The generator writes `project.rtl_dir` (default `src/rtl/`), the same folder `fpga`, `asic` and `sanity` read; the working folders `csr/`, `style_lint/` and `smoke/` still live inside it, so they are in the RTL folder, not in `build/`.
- **KI-3: pending change in the CSR source (decided, not implemented).** The `csr` step still drafts the register map from the spec text with an LLM. The decision
  is: **one source of truth, the CSR workbook** (the spec holds only a pointer to it, as the VLSIT spec template requires), in the **CSR generator's workbook
  layout**; no register is read from the spec text. The tool makes one module per sheet per run (the example workbook has two sheets, two modules): the spec says which
  sheets / modules there are and the step only generates (one run per sheet, in its own work folder); the module name of a sheet must match the module map of `parse`
  (a mismatch is handed back to `parse` as a non-blocking decision whose default is the workbook's name); the requirements of the CSR module come from `parse`'s module map; whoever may read the spec may read the workbook (the smoke writer included).
  **Where the workbook is, as the VLSIT spec template says** (section 11 of the spec): the fields *CSR workbook file* (name and location of the project copy), *Sheet used for
  this IP* (the sheet; several sheets = several modules, to be written as a list) and *Workbook revision*; the step reads them through the spec step's section / field parser (no
  `options` to point at the file, no scanning of `spec/`). A spec that has registers but leaves the file field empty (TBD) stops the step with that message.
- **KI-4: requirement ids.** The spec numbers requirements `REQ-<AREA>-<NNN>` (`REQ-REG-001`, `REQ-IF-003`, …: the VLSIT spec template), and that scheme is the one to keep.
  The VLSIT `parse` step renumbers them `REQ-NNN` (`REQ-001`, …) and links them to modules through its module map, losing the area; the pattern `REQ-NNN` is fixed in
  `structured_spec_schema.json`, `parse/step.py`, `rules_check.py` (the `// REQ-xxx` tags) and `tui/vlsit_panels.py`. Until `parse` keeps the
  spec's ids (a change of the spec flow, to agree with its owner), this flow works with `REQ-NNN`, and the requirements of the generated CSR module come from `parse`'s module map.
- **KI-5: rule policy versus REF-003.** The VLSIT spec template makes the VLSIT RTL Design Rules (REF-003) mandatory ("add no project-local RTL exceptions"). Here the project's
  `config/rtl_rules.md` wins over the default rules (same id = override) and `options.naming` can change the naming profile; the `rules` step only warns about an override. Not decided:
  add-only (an override becomes an error) or keep the override.
- **KI-6: the smoke test does not use the spec's test plan.** The spec has a requirement-based test plan (section 15.2, `TEST-xxx` with requirements and expected results). The smoke
  writer invents its own 3–6 behaviours (`S1…S6`) from the spec and the requirements, so they carry no `TEST-xxx` id. Better: pick the smoke subset of that plan and cite its ids.
- **KI-7: the generator's limits are not checked against the spec.** The CSR generator does 32-bit data; up to 2.x APB only, full-strobe writes, `PPROT[1]` only;
  from 3.0 AXI4-Lite (DECERR for an unmapped address, `AxPROT` ignored) and AHB-Lite (no `HPROT`), byte writes per `strobe_mode` (FR-02). The spec says what the
  template cannot express must be recorded as a decision in section 20; the flow does not compare the spec's requirements with these limits (a spec asking for byte-masked writes
  gets a module that rejects them with SLVERR, silently).
- **KI-8: the lint configuration is not in the spec.** The spec's RTL contract (section 14.3) lists the lint rule configuration; the Verible flags of this flow live in
  `src/rtl/style_lint/` and the spec neither knows nor reads them.
- **KI-9: questions made by code have no option `impact`.** The new question convention gives every option of a design decision its impact (area, speed, power, complexity); the
  questions this flow creates itself (format of a hand-edited file, a smoke failure that keeps coming back) have options without it.

## Not in this flow

There is no verification here (testbench per requirement, SVA, mutation testing, the RTM were removed with the VLSIT flow's verification steps); the
smoke test only says the design does its basic job at all.
