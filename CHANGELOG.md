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

## 0.1.0 — 2026-10 (Beta)

- Spec flow (spec → parse → config), rtl flow, dv flow, sanity, fpga and asic flows.
- TUI, CLI and assistant with the same actions; `q3tui auto` runs the whole chain unattended.
- Release notes of the DUT-DV UVM backend: [docs/RELEASE_NOTES_DUT_DV.md](docs/RELEASE_NOTES_DUT_DV.md).
