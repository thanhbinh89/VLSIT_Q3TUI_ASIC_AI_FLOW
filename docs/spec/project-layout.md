# Project Layout, State and Entry Points

Q3TUI works inside a **project directory**, one per design block. Every folder has one role and one owner: **yours**
(you write it, Q3TUI never deletes it), **generated** (a step writes it; `reset` removes it) or **disposable** (tool output; delete
it any time). Internal state lives in `.q3tui/`. A step names no folder: it asks the project (`Project.spec_dir`, `sdc_dir`,
`fpga_dir`, …), and the names are the `project.*` settings ([config.md](config.md)).

```text
<project>/
├── q3tui.yaml              ← optional project config (overrides ~/.q3tui/q3tui.yaml)                        yours
├── .gitignore              ← written by `q3tui init`: build/ and .q3tui/ (to keep the state of the steps too: "A project in git")
├── config/                 ← what you configure                                                             yours
│   ├── tools.json              tools by role (docs/spec/flows.md): the one place every flow reads; `q3tui tools init` writes it
│   ├── pdks.json               your standard-cell libraries (the ASIC flow's catalog; same id replaces a built-in)
│   ├── fpgas.json              your FPGA parts (the project flow's FPGA step; the part in use is fpga_synth's option in q3tui.yaml)
│   ├── rtl_rules.md            your RTL rules (rtl flow; `q3tui act rtl_rules_init` writes a skeleton)
│   ├── skills/<name>/SKILL.md  your playbooks (replace or add one the LLM stages may read)
│   └── sanity/<role>_knowledge.md   your CDC / RDC waiver knowledge (cases U1…)
├── flows/                  ← optional project flows (win over built-in ones by name)                        yours
├── prompts/                ← optional system-prompt overrides per step / stage                              yours
├── spec/                   ← the inputs of the spec step                                                    yours
│   ├── intent.md               your idea (optional; `q3tui init` writes a skeleton)
│   ├── template.yaml           optional per-project spec template (sections / fields)
│   ├── spec.md                 the spec step's output, or your own spec (any .md / .pdf / … here)
│   └── ref/                    reference documents imported with `q3tui import` (only the spec step reads them)
├── constraints/
│   └── sdc/                ← sdc.json (source of truth) and the Tcl files rendered from it                  generated, you edit
├── src/
│   ├── rtl/                ← RTL (+ filelist.f); rtl flow: also csr/, style_lint/, smoke/ (below)           generated
│   ├── tb/                 ← the dv flow's UVM testbench (scaffold, integration, tests)      generated
│   ├── fpga/               ← the FPGA flow's own sources: memory initialization files (fpga_port)          generated, you edit
│   └── sva/                ← (reserved: no flow writes assertions now)
├── schemas/                ← JSON artifacts: structured_spec.json, final_config.json, synth_report.json,    generated
│                             fpga_synth / ppa / asic_* / cdc_* / rdc_* …; structured_spec.md;
│                             questions/<step>.{json,answers.json,md} for every step, the spec step included; NOTES.md (flow session)
├── reviews/                ← what you decided: parse_reviews.json, config_reviews.json,                     yours, kept on reset
│                             <role>_answers.json (sanity)
├── reports/                ← readable results rendered by code (sanity <role>_report.md / .csv; the dv flow's tb_architecture.md, dv_review_report.md, dut_conformance_report.md, dv_test_results.md)             generated
├── docs/                   ← the final specification only (specification.md / .pdf; no flow writes it now)  generated
├── build/                  ← tool output, safe to delete                                                    disposable
│   ├── syn/fpga/  syn/asic/    synth.tcl / synth.ys / lec.tcl, reports/*.rpt, netlist/ (.v, .ddc, .svf), sdc/ (the ASIC's own)
│   ├── sim/                    lint / synthesis / simulation logs of the rtl step
│   └── sanity/                 the CDC / RDC setup and waive scripts, the tool's raw reports
└── .q3tui/                 ← internal; never visible to LLM stages; safe to delete (loses history)
    ├── pipeline.json           ← step states, gates, input/output hashes, step_meta, answers, change requests
    ├── imports/<kind>.json     ← what the last import of a kind brought in ("Entry points")
    ├── cache/                  ← stage checkpoints (cache/stages/<step>/), parsed design
    ├── team/roles.json         ← persistent LLM sessions (flow / team roles)
    ├── prompts/<step>.md       ← the built-in prompt of each stage as last run
    ├── bkp/<timestamp>/        ← copies of files before any agent edit or reset
    ├── history/                ← the project's versions: one per finished step, one per flow that passed (passed/<flow>); a git
    │                             repository of Q3TUI's own, never pushed, apart from your git (docs/spec/history.md)
    ├── fpga/ asic/ sanity/     ← per-step work directories of the tools
    ├── stats.jsonl             ← usage per LLM stage and step
    ├── tui/                    ← layout.json, the assistant's session.json
    ├── run.<flow>.lock / design.lock   ← the run of each flow (pid, phase); the turn to change the design (pipeline.md "Runs of several flows")
    └── runs/<run_id>/events.jsonl   ← every LLM/tool event

```

The rtl flow keeps its own working files inside the RTL folder: `src/rtl/csr/` (register map, report, provided modules; `patches/`: the changes made
to the generated modules since the tool made them, applied again when it makes them again),
`src/rtl/child/provided.json` (the registry of the child projects' files copied read-only into `src/rtl/`; code writes it),
`src/rtl/style_lint/` (Verible flags, findings) and `src/rtl/smoke/` (the smoke testbench and its report); see
[rtl-flow.md](rtl-flow.md) "Layout". The dv flow ([dv-flow.md](dv-flow.md)) writes `src/tb/` (`project.tb_dir`) and the UVM artifacts
(`golden_manifest.json`, `verification_contract.json`, `tb_architecture.json`, `vip_integration.json`, `dut_integration.json`, `dv_*.json`) and the
`reports/dv_*` / conformance reports. The sva, verify and doc steps were removed with their outputs (`src/sva`, `rtm.json`, `verification_report.json`,
`docs/specification.md`). `reviews/` holds only what is listed above, and `docs/` is reserved for a final specification that no built-in flow writes now.

`build/` is the one place where tool output is meant to be read (by you and by the stages that ask for a report); the
per-step scratch of a run stays in `.q3tui/`. Folder names are configurable (`project.*` in config); these are the defaults.

## Step state and staleness

`.q3tui/pipeline.json` records, for each step: status (`pending` / `running` /
`done` / `failed` / `waiting_gate`), the content hashes of its inputs and outputs, the
run id and a timestamp. A step left `running` by a killed process is re-run.

A step is **stale** when any input hash differs from the one recorded when it last ran
(inputs include its options, flow notes and pass conditions, and its `checks_version`).
For example, you edit `spec.md`, so *parse* becomes stale, and then everything after it.
Staleness follows the flow's dependency graph (spec flow):

```text
spec ─► parse ─► config          (the rtl flow continues: config ─► csr ─► rtl ─► format ─► style_lint ─► smoke)
```

`q3tui run` runs every step that is pending or stale, in dependency order, and stops
at open gates. One process runs a flow at a time (`.q3tui/run.<flow>.lock`; the TUI opened
while another process runs that flow follows it read-only); runs of different flows go on at the
same time (pipeline.md "Runs of several flows").

## A project in git

Commit what is yours and what is generated; `build/` is disposable. Of `.q3tui/`, two entries say what was done. Keep them in git as well when the
project is worked on in more than one checkout (git worktrees, another person's clone):

```text
build/
.q3tui/*
!.q3tui/pipeline.json
!.q3tui/imports/
```

A checkout that has them goes on from where the project was. Its files are the ones the records were made for, and the hashes do not depend on where the
project is ([pipeline.md](pipeline.md) "Changes propagate…", 8), so a finished step is up to date and does not run again. Run a flow there once to mark it
`passed/<flow>` in that checkout's own history: it finds its steps up to date and calls no LLM (an integration project asks each child for the mark of its
rtl flow). The import records name the folder imported from relative to the project (`Project.ref`; FR-DDR-02), so it stays denied to the LLM stages
there too.

Without them (`q3tui init` ignores all of `.q3tui/`) every step is pending in another checkout: `spec` revises the whole spec when there is an intent,
`parse` reads the spec again, and `tb` writes the testbench again unless it is imported in place ([dv-flow.md](dv-flow.md) "Importing a testbench").

Commit them after a run, not during one, with the files that run wrote, and when its steps are done: the record of a failed step has its error message,
which can name paths of the machine. Nobody edits them: when both sides of a merge changed `pipeline.json`, take one
side's and run the flow; a step whose files are not the ones of that record runs again (as an update). The rest of `.q3tui/` stays on its machine: history, caches, run logs, backups,
sessions, work directories.

## Entry points: bring your own artifacts

A file you provide counts as the output of its step. That step is marked
`done (user-provided)` and is not regenerated unless you pass `--regenerate <step>`.

| You have | Put it / pass it | Pipeline starts at |
|---|---|---|
| an idea | `--intent "..."`, `--intent-file F` or `spec/intent.md` | spec |
| a spec | `--spec my_spec.pdf` (copied into `spec/`) | parse |
| a project (spec documents, RTL) | `q3tui import DIR` / `run --import DIR` | spec: the documents (in `spec/ref/`) are ported into the template's sections; RTL is checked and conformed by the rtl flow; SVA and scripts are left out ([spec-flow.md](spec-flow.md) "Importing") |
| a plain testbench Q3TUI made in another project | `q3tui --flow dv import X/src/tb --kind tb` | testplan: the project's test plan is the starting plan, the files that still apply are kept ([dv-flow.md](dv-flow.md) "Importing a testbench") |

The assistant's `import_file` does the same (a file or a folder; kind `all | spec | rtl | tb`). What each import
brought in is recorded in `.q3tui/imports/<kind>.json` (the folder it came from, relative to the project; files and hashes; for RTL the module hierarchy; for a testbench its project and, under `plan`, the test plan with the
requirements, parameters and spec sections it was made for): steps
list it as an input, so a re-import makes them stale.

## Protecting user edits

- Every generated file's hash is recorded. If a file changed since Q3TUI wrote it,
  it was edited by hand. Q3TUI never overwrites a hand-edited file silently: it asks
  first, or with `--yes` it backs the file up to `.q3tui/bkp/` before overwriting.
- `q3tui status` shows hand-edited files and which steps are stale.
- `q3tui reset STEP` (TUI: `R` or `/reset STEP`) deletes a step's *generated*
  outputs, questions/answers and review state, and by default those of every downstream
  step. Never deleted: what you wrote (`intent.md`, `template.yaml`, `config/`, `flows/`), user-provided
  artifacts, and `reviews/` (your reviews / sign-offs / answers). `build/` holds no state: delete it whenever you like, the
  next run rebuilds it. Everything removed is backed up to
  `.q3tui/bkp/<timestamp>/`. Resetting every step of a `session: flow` flow also restarts
  the flow's session.
- LLM stages cannot read or search `.q3tui/` (hook denial + `.ignore`), so backups
  and run logs never leak into a regenerated result.
