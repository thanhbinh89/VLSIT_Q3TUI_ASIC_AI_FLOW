# The Pipeline Engine

The engine (`pipeline/engine.py`) runs a **flow**: the steps of a flow file, by kind, in
dependency order ([flows.md](flows.md)). The default flow is `spec`
([spec-flow.md](spec-flow.md)); the `rtl` flow ([rtl-flow.md](rtl-flow.md)) reuses its steps:

```text
spec ─► parse ─► config
```

Everything below holds for every flow: the engine never hardcodes step names (it asks the
flow: `engine.pipeline_steps`, `engine.label`, `engine.gate_modes()`).

Each step is a **pipeline of stages**. A stage is either deterministic code (D), an LLM
stage (L: an Agent-SDK session with a restricted tool set and structured output), or a
tool run (T). File paths are relative to the project root (see
[project-layout.md](project-layout.md)).

## Changes propagate as updates, not re-runs

**Rule (every step, current and future):** when something upstream changes, each
downstream artifact is *updated* — only the parts the change affects are rewritten, and
everything else stays byte-identical. A step is regenerated from scratch only the first
time, after a reset, or with `--regenerate <step>`.

How every step follows it:

1. **Snapshot.** After each run a step records what it was built from (spec section
   hashes, the REQs, parameters, answers applied) in `pipeline.json` (`step_meta`).
2. **Diff by code.** On the next run the step compares its inputs with the snapshot:
   which sections, REQs, modules, answers, change requests are new or different.
3. **Nothing relevant changed → no LLM.** The step keeps its output as it is (e.g. the
   spec file changed outside its sections). It sets `ctx.unchanged`, reports
   *unchanged*, and **your approval is kept**.
4. **Otherwise a patch.** The LLM gets the current artifact plus exactly what changed,
   and returns only the parts that change (`spec_update`: sections; rtl: the affected
   modules). Code applies it.
5. **Decisions stay decisions.** Answers and accepted defaults of earlier steps are
   passed down as *settled decisions* (`engine.settled_questions`); later steps never ask
   them again (repeats are dropped by code, `drop_settled`). Only to steps allowed to see
   where they came from: the flow file's `sees:` (rtl flow: `rtl` gets decisions of
   spec, parse and config only). A decision that belongs to an earlier step is handed to
   that step, which updates; the step that raised it follows (see "Questions go to the
   step they belong to").
6. **Review.** An update whose result is unchanged keeps the approval; a real change
   reopens the review of that step (the changed parts are listed in the log).
7. **New checks re-check old results.** A step's `checks_version` (and what its `extra_hash` returns: settings outside its options, such as
   `project.memory_modules`) is part of its inputs
   hash; bumping it (when Q3TUI's checks on that step's result change) makes its done
   result stale. The re-run changes nothing by itself (no LLM); if the result now fails a
   check it is repaired, and only the repair propagates.
8. **The hashes do not depend on where the project is** (`Engine._key`). An input file is
   named by its path relative to the project; a built-in one (a template, the default
   rules) relative to the q3tui package; a file of a child project
   (`pipeline.step_options.rtl.child_projects`, [rtl-flow.md](rtl-flow.md) "Child projects")
   by the child as the option writes it and its place in the child
   (`../isp_raw/src/rtl/filelist.f`, `children.hash_names`; FR-14). So another checkout or
   install of Q3TUI, another checkout of the project, or a copy of the project with its
   children in the same layout (a child may be a link to the real one) leaves every step
   as it is. Any other file outside the project keeps its absolute path as its name: it
   stays where it is when the project moves (the user's `~/.q3tui`, a library); a step out
   of date with such inputs says so in `q3tui status` ("inputs hashed by absolute path:
   …", `Engine.path_dependent_inputs`), since a copy of them elsewhere is another input.
   What a checkout needs to go on from there: [project-layout.md](project-layout.md) "A project in git".

| Step | Update unit | Full regeneration only when |
|---|---|---|
| spec | sections (template edits by code; answers, change requests, **intent changes** → `spec_update`) | first draft, `--regenerate spec` |
| spec-flow and rtl steps | parse: REQs of changed sections (stable ids); rtl: modules whose inputs changed ([spec-flow.md](spec-flow.md) "Update, not re-run") | first run, reset, `--regenerate` |

## An interrupted step resumes

Every LLM stage's answer is written down the moment it finishes
(`.q3tui/cache/stages/<step>/`, keyed by everything that went into it: stage, prompts,
model, effort, output schema). If the step does not finish — the TUI is closed, the
process is killed, a later stage dies or times out — the next run of that step reuses the
answers of the stages that did finish (no LLM call, no cost; logged as "reusing its result
from the interrupted run") and pays only for the rest. The checkpoints are removed when
the step finishes, when it fails its own checks (`StepFailed`: replaying the same answers
would fail the same way) and on `--regenerate`. Stages with side effects (file writes,
acting tools, resumed sessions) are not checkpointed — except a follow-up in a session that says what its answer depends on
(`Stage.checkpoint_as`): the spec writer's layout retry is keyed on the writer's request and its first answer, so a stop in a later stage
(`spec_review`) does not pay the retry again, whether the next run can continue the session or not. A stage that may read files
(`Read` / `Grep` / `Glob`) is keyed on those files too (path, size, mtime of everything it
may read): the same prompt over changed files is asked again, never answered from the
checkpoint. A step left `running` by a killed process is re-run.

A stage replayed from its checkpoint has no session: a step that follows it up in its session (the spec writer's layout retry) asks
again with the whole request instead — never the follow-up's text alone, which a fresh session cannot answer (FR-07 R2; `spec` below).

**An answer split by the output token limit** (the model goes on in a new response; the SDK's result holds only the last part) is the
stage's text joined from every part of that answer — the text since the last tool result, in order, without separators
(`runtime._query_once`; FR-07 R1). Every stage that reads its answer as text uses it: the plain-text stages and the JSON-block fallback.

## Who sees what

Independence is enforced with `Stage.deny_dirs` / `write_dirs` / `write_files` (hook-level,
not just by prompt), and settled decisions follow the flow's `sees:`. `Stage.read_only_files` are files no stage may write
(reading them stays allowed): the child projects' copies and their registry, filled in `StepContext.llm` for every stage of
every step and for the TUI assistant (rtl-flow.md "Child projects"). In the spec and rtl flows:

| Agent | Sees | Never sees |
|---|---|---|
| spec | intent, spec template, reference documents in `spec/` | — |
| parse, config | spec (+ parse) | — |
| rtl | spec, parse, config | `build/` (old tool output), the model folder |
| smoke (rtl flow) | spec, parse, config (writes the testbench) | the RTL and the style-lint results; the RTL it is compiled with is read by code |

In `session: flow` mode the one session may have seen what a later stage writes against;
the stages still cannot read what they are denied. `.q3tui/` is denied to every stage.

---

## spec — write the specification

Runs only when there is no spec document.

| | |
|---|---|
| Input | `spec/intent.md` (free text, or the skeleton from `q3tui init`) or `q3tui run --intent "..."`; the **spec template** |
| Stages | L draft (sectioned per template; replied as plain Markdown with section markers and a `- Q:` questions block — not JSON, where one bad escape costs a full rewrite; D parses it, one re-ask if the layout is off — in the writer's session, or, when its first answer was replayed from an interrupted run, the whole request with the reason appended; a reply that is a tool call written as text (`runtime.written_tool_call`) is asked again saying the task has no tools; file tools only when `spec/` has reference documents or an imported document is not text — a stage without them is told so and gets no note on where to search) → L self-review (returns only the sections it changes; `spec.self_review`, `--no-spec-review`, `/specreview off`) → D check against the template → L repair (once) → D normalise + render. Every table and diagram carries a caption line below it (`*Table <section>-<n>: …*` / `*Figure <section>-<n>: …*`; asked of the writer, the reviewer and the updater, and a miss is flagged as a warning, not repaired). Diagrams follow conventions that code checks (`steps/spec/diagrams.py`, see "Spec diagrams" below): the problems found in the draft go to the self-review with the sections they are in, and what is left (or found in an update's sections) is a warning, never a failed step. A regenerated draft and its review get the user's earlier answers (with their questions) as settled decisions; answered question ids are never reused. `spec_update` patches go through the same normalisation; a required section a patch or hand edit left out is written as a `TBD` placeholder with a warning, and TBD fields become questions |
| Output | `spec/spec.md` (the specification), `schemas/questions/spec.json` / `spec.md` (answers in `spec.answers.json`) |
| Gate | **spec review**: the user edits `spec.md` or answers the questions, then approves |

**Spec template** defines the document: an ordered list of sections, each with an `id`,
`title`, `required` flag, `guidance` for the writer, and optional **fields**. Fields are
key facts that must be stated explicitly, such as clock frequency, throughput, latency,
target technology, area and power. A template may also carry `instructions`: rules for the whole
document (requirement ids, naming, N/A / TBD policy) that the writer reads first. Lookup order: `<project>/spec/template.yaml` →
`$Q3TUI_HOME/spec_template.yaml` → the built-in template the flow names
(`options: {template: vlsit}` in the spec flow: the 21 sections of the VLSIT ASIC IP Design
Specification — purpose and scope, references, requirements, features and configurations,
architecture, interfaces and ports, clock/reset/power, parameters, data representation,
functional behavior, registers (a pointer to the CSR workbook), errors, PPA, RTL contract,
verification, DFT, physical design, security/safety, traceability, assumptions, glossary;
a section that does not apply is written "N/A — reason") or the built-in default (Overview, Features, Parameters, Clocks and
Resets, Interfaces, Functional Behaviour, Registers, Corner Cases, Performance,
Implementation Constraints, Verification Notes, …). Users add, remove, reorder and toggle
sections by editing the template, from the TUI's Sections view or with `q3tui init
--template`. The template is an input of the step, so changing it makes the spec stale.

The writer returns structured sections, not free Markdown. Deterministic checks enforce
the template: every required section is present and non-empty, and every required field
has a value. Optional sections are dropped when empty. Extra sections are allowed if
`allow_extra_sections`. Anything still missing after one repair pass becomes `TBD` with
an open question. `spec.md` is rendered with `<!-- section: id -->` markers, so the TUI
can map it back to the template (hand edits keep working).

**Updates are targeted.** Once a spec exists and the intent is unchanged, every update
touches only what changed. Nothing is rewritten wholesale and there is no review pass:

| Change | Handling |
|---|---|
| template: section removed, reordered, renamed | applied to `spec.md` by code, with no LLM (a backup is kept) |
| template: section added, or its guidance/fields/required changed | the LLM writes or revises only those sections |
| answers to questions, change requests | the LLM rewrites only the affected sections |

All of the LLM work above happens in one small stage (`spec_update`). It raises no new
questions, only a *conflict* if an answer contradicts the spec. Answers already applied
are not re-sent. A snapshot of the template is kept at each write so the next run knows
exactly which sections changed. The full draft + self-review (`spec_write` +
`spec_review`, no cap on the number of questions) runs only for the first draft or with
`--regenerate spec`. An intent change is an update too: the old and new intent go to
`spec_update`, which revises only the sections the change affects.

The agent describes observable behaviour and does **not** decide microarchitecture here.

### Spec diagrams

The figures stay in `spec.md` as fenced blocks: the document renders anywhere, and a hand edit stays the source of
truth (no second copy to keep in sync, nothing regenerated inside `spec.md`). The writer, reviewer and updater are given
the conventions (`prompts.DIAGRAM_RULES`; the VLSIT template's `instructions` repeat them, so an existing spec is not
revised for them); code reads the diagrams and checks them:

| Diagram | Form | Checked by code |
|---|---|---|
| timing / cycle behaviour | ` ```wavedrom ` (WaveJSON; JSON5 as models write it is accepted) | readable, known wave characters, one data label per data cycle, every signal named elsewhere in the spec |
| block diagram | Mermaid `flowchart LR` with the module boundary (`subgraph top["<top module>"]` holding the blocks, one `subgraph` per clock domain inside it, every IO a rounded node outside it); an external interface is one node named for it (`APB interface`), every connection labelled with what it carries | a diagram that draws IO has a module boundary and no IO inside it; no node or label lists an interface's signals (two or more port names); no connection without a label (`~~~` excepted); an edge between two domains carries a `CDC: …` / `sync` label or goes through a synchronizer node; every `i_…` / `o_…` name on it is named elsewhere in the spec (not every port has to be drawn) |
| state machine | Mermaid `stateDiagram-v2` directly below the table of its states; a transition every state takes (abort …) said once in the caption / table, not drawn from each state | an initial `[*] --> S`, every state reachable, every state with a way out (`--> [*]` for a final one), no labelled transition into one state drawn from three or more states, the same states as the table (top level only: a composite state counts as one, `<<choice>>` / `<<fork>>` / `<<join>>` are not states) |

The checks run when the step writes or updates sections; a hand edit of `spec.md` is not checked (the spec step does not
run for it). Drawn by code: the TUI draws WaveDrom as waveforms, a block diagram with its own schematic layout (`tui/blockdiagram.py`) and other Mermaid with `termaid` (a state machine without its start node: the reset state is drawn as `S (reset)`); the VLSIT `doc` step puts every spec
figure in its chapter 10 with its caption — WaveDrom as an SVG in `docs/figures/` (`wave_svg`; no Node.js needed),
Mermaid as its source (no Mermaid renderer is bundled).

## The other steps

The spec flow's steps (parse, config) are described in
[spec-flow.md](spec-flow.md) and the rtl flow's in [rtl-flow.md](rtl-flow.md); the `example` flow's parse step is the same kind
(`vlsit_parse`).

## The fix loop

A step that dispatched fixes to earlier steps (rtl flow `style_lint` / `smoke`: findings → scoped change
requests on `rtl`) sets `step_meta[<step>]["loop"]`. `run` then continues by
itself: the steps with change requests update (only the named units), and the step runs
again — until it passes, a review gate stops it, a blocking question waits for you,
`pipeline.max_fix_iterations` rounds are used (a step may set its own bound, e.g.
`options.max_fix_rounds`), or the same finding came back `pipeline.escalate_after_repeats`
times — then it becomes a question for you. A step whose loop is marked has nothing to approve
in that pass: its own review gate does not stop the run (the FPGA flow's `timing_util_report`, a human
gate, hands a result that is not the design to `fpga_port`; the loop reruns the port, the synthesis and
the report, whose gate then stops for you).

**Fixes owned by another flow** (`Engine.hand_to_flow(step, flow)`): a step that handed fixes to
another flow's step (the dv flow's `simulate`: an RTL bug → the rtl flow's `rtl`) and runs
unattended (`Engine.unattended_run`: `pipeline.auto_approve` / `auto_answer` or `--yes`) marks its
loop with that flow: the fix loop runs it within the same run (same process, lock and event log),
then this flow again, whose steps that read its outputs are stale by then. A flow that does not
finish stops the run with its outcome. The step itself decides when not to ask again (the dv
triage: the RTL did not change, or the failures did not go down); otherwise it fails with the
hand-off for you to run. While runs of other flows are going on, such a fix waits for its turn to change the design
("Runs of several flows" below).

**Scoped change requests** (`[step:unit] text`, `steps.common.scoped` / `split_feedback`):
a step with units (modules, test cases) re-runs only the units named (`[rtl:<module>]`,
`[tb:TC-002]`); an unscoped change request still goes to every unit of the
step. **Several units in one request** (`steps.common.scope_parts`): a tag at the start of the text or at the start of a line (a
paragraph, a list item `- [rtl:a] …`) starts that unit's part, which runs to the next such tag; a run of tags (`[rtl:a] [rtl:b] text`,
or a tag alone on its line) gives each the same text; text before the first tag (a heading) goes to every unit named. A tag inside a
line, another step's tag and a bit range (`[7:0]`) are text. `Engine.request_change` queues one request per unit, each checked by the
step on its own (a part it refuses — a child project's module — is refused alone), and says which units it queued
(`queued change for rtl (units a, b)`); `split_feedback` splits a multi-tag request queued before this the same way (FR-08 R1).

## Questions and approval

Every step that can ask questions writes the conventional default into its output
(marked *Assumption:*) and lists the question with that `default_assumption`.

- **Answer**: `q3tui answer ID "..."` (TUI: Questions tab). The answer is an input
  of the step, so the step becomes out of date and is updated on the next run.
- **Approve with open questions**: the non-blocking ones are closed as *default
  accepted*. The default is recorded as the answer in `pipeline.json`
  `accepted_defaults`. Nothing is regenerated, because the output already says the same
  thing.
- **Blocking questions** have no safe default, so approval is refused until they are
  answered (`approve --force` overrides; `run --yes` forces with a warning naming them).
- Answering an accepted question differently later works like any answer: the step
  becomes out of date.
- **Confirm the assumption** (`q3tui answer ID --accept-default`, alias `--confirm`;
  TUI: the picker's "Confirm the assumption (nothing runs again)", `/answer ID
  --accept-default`; assistant: `confirm_question`; `Engine.confirm`): for an open question,
  or one closed by its default, when the output already does what it assumes. The
  question becomes *answered* with its `default_assumption`, kept with the accepted
  defaults (`closed_questions` `how: confirmed`, shown as *confirmed*): the step's answers
  file (an input of the step) is not written, no decision is handed to the step the
  question belongs to, and no step becomes out of date. It is settled for the steps after
  it like any answer. Refused for an answered question (answer it again), a proposal
  (accept or reject it), a question with no assumption, and one whose default the output
  does not contain yet (`StepDef.default_to_apply`). An answer typed with the same text is
  still a real answer: the steps update with it (`answer all` relies on that) (FR-11 R4).
  The questions Markdown it rewrites leaves every step as it was, a step that takes that
  file included ("Question ids and records", FR-11 R7).
- **Steps without a review gate**: their non-blocking questions are closed as *default
  accepted* when the run passes the step (nothing stays open forever). A blocking question
  stops the run with a **one-off review** (the gate dialog, `GateRecord.for_questions`):
  answering the last blocking question ends it and the run continues by itself (the step
  then takes the answer in). A step that only proposes changes to your documents
  (`StepDef.proposes_only`) never has its proposals accepted on your behalf, not even by
  `run --yes` — unless you run unattended.
- **Unattended runs** (`pipeline.auto_answer`, `run --auto-answer`, `/autoanswer on`, the
  settings' General tab; the header shows AUTO-ANSWER): nothing stops for you. Every gate
  approves itself, every question — blocking too — takes its default, and proposals are
  accepted as suggested and the fix loop goes on. Bounded: after
  `pipeline.max_fix_iterations` rounds of accepted proposals, the step waits for you. Use
  it for a first full build or a benchmark; review the documents afterwards.
- **Reviewable items** (`StepDef.pending_reviews()`: flagged
  requirements, parameters) must be confirmed before a human gate approves;
  `pipeline.auto_confirm_reviews` confirms them for you.

## Question ids and records

A question's id stays with that question, and a record closes only the question it was
given to (FR-11).

- **Ids** (`steps.common.assign_question_ids`): the LLM returns the id of an unchanged
  question (and `""` for a new one), but models copy an id from their prompt onto a
  different question. A question keeps an id only when it is the same question: the
  previous question with its very text, or the previous question of the id the model gave
  when `same_question` holds (the same text, case and blanks aside, or a rewording: most
  key words of the shorter text in the other, `_cover` >= 0.75, the test `drop_settled`
  uses for repeats). Any other question is new, and a new question is numbered above
  every id the step ever used (`used_question_ids`: its questions file, its answers file,
  and its `accepted_defaults` and `closed_questions` in `pipeline.json`) — never an id
  whose answer or default is still on file, every step and caller alike.
- **Records** (`steps.common.question_status`, used by `Engine.questions` and every
  questions Markdown): `closed_questions[step][id]` keeps the question text an answer or
  default was given to (`Engine._close_question`), and a record closes the question only
  when that text is the same question. Otherwise the question is *open* (an answer or
  default given to another text closes nothing) and its default is taken like any new
  question's (under auto-approve, accepted and recorded for its own text). A project
  without records (answers files written before records, by hand) is read by id, as
  before. The record also says how the id was closed last (`answered` / `default` /
  `confirmed`), so a default accepted for a new text is not hidden by an older answer
  still in the answers file.
- **Projects from before FR-11:** a question whose record belongs to an older text is
  listed open, marked `reused` ("id reused before FR-11: the record on file belongs to an
  older question", with that question and how it was closed): `q3tui questions`, the
  step's questions Markdown when it is next written. Nothing is written when a project is
  opened: no step becomes out of date because of the update, and no file in `spec/` or
  `src/` changes. Answering it (or confirming it, or accepting its default) records it
  for its own text.
- **Every text an id had** (`q3tui questions --all`; `Engine.questions` `earlier`): when an
  id is closed for a text other than its record's, the older record moves to the record's
  `earlier` list (text, answer, how, when).
- **The questions Markdown rewritten outside a run** (an answer, a confirmation, accepted
  defaults: `Engine._refresh_questions_file`): written by the step's own writer, as the step
  writes it when it runs (the `tb` step: the testbench kind's, so the plain testbench's file
  keeps its title "Testbench (plain SystemVerilog)"). That rewrite is nobody's change: the
  step's recorded output hash follows the file, and a step that takes the file as an input
  and was up to date with it stays up to date with its recorded inputs hash unchanged (the
  plain testbench's `simulate` takes every output of `tb`, `schemas/questions/tb.md`
  among them). The engine remembers, for that step, the version it saw and the version
  written (`step_meta[step]["inputs_seen"]`, `Engine._as_seen`) and counts the file as
  seen while it is the version written; a run of the owner step that writes the same file
  leaves it so, and the step's own next run forgets it. Any other change of the file (an
  edit, a run that writes other questions) makes the step out of date as before (FR-11 R7).

- **Inputs added by a later Q3TUI** (`StepDef.inputs_before`, `kept_on_upgrade`; `Engine._upgrade_records`): a step whose
  inputs grew (FR-13 C: `simulate` and the RTL) says what they were; its done result, recorded with the hash of those, is
  taken as made from the inputs of now when it still holds for the files added (`simulate`: the RTL is the one it ran on —
  `tb`, which takes it too, up to date and run before it, else the history's version current when it started), else it is stale. Done on the state as read from pipeline.json, before this process changes
  anything, so it never writes over a newer record of another process; the step's next run records the new hash.
- **Child project files named by their absolute path** (before FR-14; `Engine._upgrade_records`): a done step that reads files of child
  projects (`parse`, `rtl`) and was recorded with them named by their absolute path is up to date when its hash under those names is the
  record's, so where its steps ran (elsewhere those paths were others). `q3tui rekey` writes the hash of now into pipeline.json for every
  such step of the flows of `pipeline.flow` and `pipeline.chain` (`Engine.rekey`: under the file lock, only that hash, only while the file
  still holds the one recorded); afterwards a copy of the project in another place is up to date. `q3tui rekey --from <folder>` does it in a
  copy made before the upgrade: `<folder>` is the project's absolute path where its steps ran (the children at the same places relative to
  it, as `child_projects` names them).

## Questions go to the step they belong to

Each artifact has one owner step, so a later step never works around a problem in an
earlier one, and never changes it silently. Every question says where its answer
belongs; the TUI tags it (`→ spec`, `→ parse`, …) and the answer goes there.

| Kind | Meaning | Owner step |
|---|---|---|
| `spec_gap` | the spec is silent, ambiguous or contradictory | `spec` (built in, `GAP_TARGETS`) |
| `req_gap` | a requirement is missing or wrong | the flow's `gap_targets` (spec flow: `parse`) |
| `arch_gap` | a structural / configuration decision is wrong or makes the task impossible | the flow's `gap_targets` (spec flow: `config`) |
| `design_choice` | a decision this step makes itself | stays in the asking step |

The answer becomes a `[decision]` change request on the owner step, which updates.

- A gap can only point **back** (a step never hands work to a later one); a gap toward
  the asking step itself or a later step, or toward a step whose output you provided, is
  treated as a design choice (code-checked, `engine.gap_target`). A testbench question
  without a kind is a design choice; any other step's is a spec gap.
- **Answering** a gap question queues the decision on the target step. The next run
  updates the target (targeted, as always) and everything after it follows — including
  the step that asked.
- **Accepting defaults** (approving with open gap questions) hands the defaults over as
  well. When the asking step already contains them, it is marked up to date once the
  target absorbs them instead of re-running (rebase; `StepDef.rebase_problems` can refuse).
  A default that is not in the documents yet is handed to its owner as a change request
  (`StepDef.default_to_apply`).
- **At once, in every mode** (you, `--yes`, auto-approve, auto-answer, a step without a
  review): a decision is a change request on its target the moment it is made, and the run
  goes back to update that step (an LLM patch of only the affected sections) before it
  continues — the documents always say what was decided. Unchanged steps in between are
  skipped; the asking step is rebased, not rebuilt.
- **The cost of a round.** A step after the target whose inputs the decision changed still
  runs, and updates only what the decision touched. The dv flow's `tb` after a tb → spec
  round: `tb_top.sv` is kept unless a spec section it is built from, a parameter or an
  answer about it changed (then a small session on it), and only the test cases whose plan
  entry, requirements or answers changed, or that use a declaration of `tb_top.sv` that
  changed, are written ([dv-flow.md](dv-flow.md) "What makes a file stale"). On FX1B's `dma`
  (63–69 test cases) that is 18, 24 and 37 test cases plus those using what a small
  session changes, where every round wrote 42–54 of them before (FR-05).
- **Blocking** gap questions cannot be approved away with a default: answer them, or
  approve with force.
- **Review kept.** When a run of the target step is caused only by such decisions, its
  review stays approved: the decision was yours. The changed parts show as not reviewed.
- **No silent gap-filling.** Values a repair pass had to invent (e.g. a reset value the
  spec never gave) are raised as spec-gap questions, with the invented value as default.
- **Every question has options** in the picker: the ones its step proposed, else derived
  (`steps/common.py: derive_options`; [flows.md](flows.md)).

## Runs of several flows

`r` in the dv flow, then in the fpga flow, then in the sanity flow: the three run at the same time in the project folder, each as its own
process (the TUI's background runs, one per flow; `q3tui --flow X run` the same). What makes that safe:

- **One run per flow**, not per project: a lock per flow (`.q3tui/run.<flow>.lock`: pid, flow, when). A second run of the same flow is refused;
  a TUI on a flow another process runs only watches it (it saves nothing meanwhile), as before. `Engine.other_run()` is the run of this
  flow, `other_runs()` every other live run; a lock left by a killed process (or one that ended and was not reaped yet) counts for nothing.
- **One state file, merged per step.** `pipeline.json` is written under a file lock (`.q3tui/pipeline.lock`): a save reads what is on disk
  and writes over it only what this process changed since it last synced (`merge_states`: per step for records, gates, questions, step
  meta; item by item for change requests — one run consumes its own, another adds; the cost adds up). Between steps a run reads the
  others' changes in (`Engine.sync`).
- **A step runs in one process at a time.** A running step records its process (`StepRecord.pid`); a run that reaches a step another run is
  executing (a step two flows share) waits for it, then goes on (`WAIT_S`); if that process died, the step is interrupted and runs here.
- **What a step read is what counts.** When another run was going on while a step ran, an input that changed meanwhile and is not one of
  the step's own outputs keeps its hash from before the step: the result is for what it read, so it stays out of date (a warning says
  which file).
- **The design never changes under a step of another run.** The steps of the design flows (`pipeline.design_flows`, default `[rtl]`: spec …
  RTL) change the design; every other step reads it. A design step — the dv triage's RTL bug, the PPA hand-off, a decision for the spec —
  waits until no other run is in a step, then has the design to itself; a reading step waits while another run is changing the design
  (a design step that waits goes first). Each run's lock says its phase (`running`, `step`, `fix_wait`, `fixing`); the turn is taken
  under a file lock (`.q3tui/design.lock`, `Engine._take_design`). A run that changed the design keeps it until its next reading step,
  so its own check sees the fix first. After waiting, a step that another run brought up to date meanwhile is not run again.
- **A change while a run of the same flow goes on** (in another process: that run owns the state and this process saves nothing) is
  handed to that run (FR-08 R2): `q3tui change` and `q3tui answer` (the TUI's and the assistant's too: `Engine.request_change`,
  `Engine.answer`) write it to `.q3tui/queue.<flow>.json` under the state's file lock and say so (`… a run of rtl is going on in process
  <pid>: it takes the change before its next step`); the run takes the queue when it starts, before each step and when it ends
  (`Engine.apply_queued`), as if it were given there; a queue left by a run that ended is taken by the next run. `q3tui status` lists
  what waits. The commands whose change would not be saved — `approve`, `reset`, `answer all`, `import`, `run --intent/--spec/--import`,
  `cost --reset` — are refused (exit 2) while that run goes on.
- **A cancelled run leaves no tool behind** (FR-08 R3). A tool runs in a process group of its own (the terminal's Ctrl-C never reaches
  it), and a cancelled step stops waiting for the thread that runs it. So every tool a step starts is recorded with that run of the step
  (`eda.base.TOOL_OWNER`, `live_tools`); when the step is cancelled (Ctrl-C, `kill <pid>` — SIGTERM is taken as Ctrl-C by `run`, `loop`
  and `auto` —, the TUI's stop) or fails, its tools get SIGTERM, SIGKILL after `eda.base.STOP_GRACE_S` (5 s), with everything they
  started, and only then is the step recorded cancelled / failed. The CLI stops any tool still running before the process exits.
- **A cancelled run's process that is still ending** keeps its lock with the phase `cancelled` until it exits (the CLI; the TUI goes on
  and drops it at once): it owns nothing any more (`Engine.owner_run` leaves it out: a change is saved, not queued), but a new run of
  the flow waits for it, at most `Engine.CANCEL_WAIT_S` (120 s), then refuses saying which process to stop (FR-08 R4).

## Full unattended runs

`q3tui auto` (TUI `/auto`, `/auto stop`; assistant `start_unattended`, confirmed) runs every flow of `pipeline.chain` (default
`[spec, rtl, dv, sanity, fpga]`) in order without you: gates approved, questions answered with their defaults (`core/chain.py`). It ends when each
flow has passed with the RTL as it is at the end:

- A flow passes when its run completes with every step done. Sanity runs through its fix loop (`q3tui loop`: analysis → hand-off → rtl →
  analysis) and passes when nothing is left open.
- A flow that changed the RTL (`src/rtl/`, hashed before and after each flow: the fixes Sanity's loop or fpga's `ppa_optimize` had the rtl flow
  make, a dv fix) makes the flows that check the RTL — those after the design flows (`pipeline.design_flows`) in the chain: dv, sanity, fpga —
  and passed with the old RTL run again, in the chain's order. A Sanity fix → dv again; an fpga PPA fix → dv and Sanity again. spec and rtl run
  once: the fixes went through rtl already.
- A flow whose run completes with only **stale** steps left (a late step changed what earlier ones were built from) runs once more at once
  (`chain.STALE_RERUNS`); a step that failed or waits still stops the chain.
- Bounded: a flow runs at most `pipeline.chain_max_runs` times (default 3); a flow that does not pass stops the run (yours to look at). It
  prints a table: each flow run, whether it changed the RTL, its cost.
- A **tool failure** (a step's tool crashed, timed out, was missing or called wrongly: the step's `failure.kind == "tool"`, not the design) goes at
  once to the LLM stage `tool_fix`, as it goes to the TUI's assistant (tui/failures.py), with the same facts: the error, the log's end, the tool's role,
  the step's options, the machine's memory, the memory the same tool reported in its earlier runs (`Peak Memory…` of the logs Q3TUI kept), and the
  options the flow's steps offer for a tool failure (`StepDef.tool_fix_options`, e.g. Sanity's `blackbox`). It may change the tool's role
  (`timeout_s`, `env`, `modules`), a setting or such an option (`Ops.set_step_option`, saved to q3tui.yaml), or nothing (a crash on a busy machine);
  it may read the RTL (e.g. to find the big memories), never change it, the spec or the tool's command. Then the flow runs again — at most two
  tool fixes per flow run. What it cannot fix (a tool install, a bigger machine, a change to Q3TUI) it says, and the run stops with that.
- A tool's leftovers: every tool runs in a process group of its own, and what it left running when it exits is stopped (`eda/base.run_command`; a
  crashed VC Static shell left its 25 GB server running on rv32iv_sm).

In the TUI it is a process of its own (`tui/runner.py`, log `.q3tui/tui/run.auto.log`); its flow runs are followed like any other run.

## The project's versions

Each step that finishes (done or failed) records a version of the project when something changed, and each flow that passes (every step of it
done and up to date at the end of a run, also a flow the fix loop ran) records `<flow> passed`, marked `passed/<flow>`
(`Engine.record_version`, `core/history.py`; Q3TUI's own history in `.q3tui/history/`, never pushed, apart from your git). Steps read it by code:
the dv triage is told what changed since a failing test last passed ([history.md](history.md)).

## Pipeline controls

```bash
q3tui run [--intent TEXT | --intent-file F] [--spec F ...] [--import DIR ...]
              [--from STEP] [--to STEP] [--only STEP] [--regenerate STEP] [--yes]   # --yes: approve all gates
              [--auto-approve] [--auto-answer] [--spec-review/--no-spec-review]
q3tui import PATH [--kind all|spec|rtl|tb|sva] [--plan FILE] [--req-map FILE]   # your own project folder / files (spec-flow.md "Importing"; a testbench: dv-flow.md)
q3tui status                     # step states, staleness, open gates
q3tui approve STEP|all [--force] # open questions → default accepted; blocking ones must be answered
q3tui change STEP -m "..."       # request a change; the step re-runs with it ("[rtl:a] …" paragraphs: one per unit)
q3tui reset STEP|all [--only] [-y]   # delete generated outputs (+ downstream) to start over; backed up first
q3tui questions [--all]          # open questions from all steps (--all: answered too, every earlier text of an id)
q3tui answer [ID TEXT | all]     # answer one, all interactively, or `all`: every default
q3tui answer ID --accept-default # confirm the question's assumption: answered, nothing runs again (alias --confirm)
q3tui gate STEP MODE             # human | auto | auto_answer | none
q3tui flow list | check [FLOW]   # flows; validate one
q3tui tools init | check         # tools by role
q3tui team [status | reset [ROLE]]   # persistent LLM sessions
q3tui stats | cost | config show | design parse|check
q3tui [tui] [--read-only]        # TUI (same engine)
```

`--flow`, `--model`, `--effort`, `--config`, `-C` are global options.
