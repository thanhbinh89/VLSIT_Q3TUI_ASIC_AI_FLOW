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

## 0.1.0 — 2026-10 (Beta)

- Spec flow (spec → parse → config), rtl flow, dv flow, sanity, fpga and asic flows.
- TUI, CLI and assistant with the same actions; `q3tui auto` runs the whole chain unattended.
- Release notes of the DUT-DV UVM backend: [docs/RELEASE_NOTES_DUT_DV.md](docs/RELEASE_NOTES_DUT_DV.md).
