"""Shared pieces for steps: open questions with stable ids, answers files."""

from __future__ import annotations

import json

import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from q3tui.core.project import read_json, write_json


# a question about an earlier step's output is handed back to that step ("→ spec"; a flow's `gap_targets` add its own)
GAP_TARGETS = {"spec_gap": "spec"}
KIND_HELP = {
    "spec_gap": "the spec is silent, ambiguous or contradictory about how the DESIGN behaves (the answer is written "
                "into the spec) — never about how this step does its own work",
    "req_gap": "the requirements miss or misstate something (the answer fixes the requirements)",
    "arch_gap": "the architecture's contract (blocks, ports, transactions) is wrong or makes this impossible "
                "(the answer changes the architecture; usually blocking)",
    "design_choice": "a decision this step makes itself; the earlier steps rightly leave it open (the answer stays "
                     "here) — including everything about how this step does its work: how a test is written or rebuilt, "
                     "how long it runs, which tool or technique it uses (rv32im / elastic_buffer: such testbench notes "
                     "were filed as spec gaps and rippled through spec → req → arch → model)",
}


IMPACT_HELP = ("How choosing it changes the design compared with the other options, on the axes it touches: area "
               "(gates / flops / memory), speed (fmax, throughput, latency in cycles), power, complexity / verification "
               "effort — concrete and short, e.g. \"area +1 16x8 FIFO (~1.2 Kgate); latency −1 cycle; more tests\" or "
               "\"no area / timing change; software must poll\". Always filled for a design decision")


class QuestionOption(BaseModel):
    label: str = Field(description="One possible answer, worded as the answer itself (the text that is recorded)")
    description: str = Field("", description="What choosing it means for the design (one short sentence)")
    impact: str = Field("", description=IMPACT_HELP)


class Question(BaseModel):
    id: str = Field(description='Keep the id of an unchanged question; use "" for new ones')
    question: str
    blocking: bool = Field(description="True ONLY if no reasonable default exists — you cannot write a "
                                       "default_assumption a competent engineer would accept. A question with a sound "
                                       "default is NOT blocking: the default is used and the user can still change it")
    default_assumption: str = Field(description="What was assumed in the meantime (empty if nothing)")
    kind: Literal["spec_gap", "req_gap", "arch_gap", "design_choice"] = Field(
        "spec_gap",
        description="Where the answer belongs. " + "; ".join(f"{k}: {v}" for k, v in KIND_HELP.items())
        + ". Only use a *_gap kind for a step that comes before the one asking.",
    )

    options: list[QuestionOption] = Field(
        default_factory=list,
        description="ALWAYS propose 2–4 answers (the TUI shows them as a pick list; the user can still type something "
                    "else): the alternatives for a choice, yes / no for a yes-no question, plausible values for an open "
                    "one. The default_assumption should be one of them. Each says its design impact (area, speed, "
                    "power, complexity) so the user can weigh them.")

    @field_validator("kind", mode="before")
    @classmethod
    def _renamed(cls, v):  # question files written before step 2 was renamed "req"
        return "req_gap" if v == "requirements_gap" else v


_YES_NO = re.compile(r"^\W*(does|do|is|are|was|were|should|shall|can|could|will|would|has|have|must|may)\b|\byes or no\b|\banswer yes\b",
                    re.I)
YES_NO_OPTIONS = [{"label": "yes", "description": "confirmed / agreed"},
                  {"label": "no", "description": "not so — use Other… to say what should change"}]
GENERIC_OPTIONS = [{"label": "Decide for me", "description": "use the most common / sensible choice and record it as the decision"},
                   {"label": "Not needed", "description": "leave it unspecified: it does not matter for this design"}]


def derive_options(question: str, default: str = "") -> list[dict]:
    """Suggested answers for a question that came without any (every question gets a pick list): yes / no for a yes-no
    question, else the assumed answer first, then two generic ways out. The user can always type their own."""
    if _YES_NO.search(question or ""):
        return [dict(o) for o in YES_NO_OPTIONS]
    out = [{"label": default.strip(), "description": "what is assumed now"}] if default and default.strip() else []
    return out + [dict(o) for o in GENERIC_OPTIONS]


def _norm(text: str) -> str:
    return " ".join((text or "").lower().split())


def same_question(a: str, b: str) -> bool:
    """Whether two question texts are the same question (FR-11 R1): the same text (case and blanks aside), or a rewording — most key words
    of the shorter one are in the other (`_cover` >= 0.75, the test `drop_settled` uses for repeats)."""
    return _norm(a) == _norm(b) or _cover(a, b) >= 0.75


def assign_question_ids(new: list[Question], previous: list[Question], prefix: str,
                        taken: set[str] = frozenset()) -> list[Question]:
    """Keep the id of a question that already existed: the previous question with its very text, else the id the model gave when the
    previous question of that id is the same question (`same_question`: a model copies an id from its prompt onto another question,
    FR-11 R1); number the others. `taken`: every id the step used before (`used_question_ids`: answered, accepted, closed, gone from
    the list) — never given again, their records are still on file (FR-11 R2)."""
    prev_by_id = {q.id: q for q in previous}
    prev_by_text = {_norm(q.question): q.id for q in previous}
    used = {q.id for q in previous} | set(taken)
    counter = max((int(m.group(1)) for i in used if (m := re.search(r"(\d+)$", i))), default=0)
    out = []
    for q in new:
        prev = prev_by_id.get(q.id)
        qid = prev_by_text.get(_norm(q.question)) or (q.id if prev is not None and same_question(q.question, prev.question) else "")
        if not qid or qid in {o.id for o in out}:
            counter += 1
            qid = f"{prefix}{counter}"
        out.append(q.model_copy(update={"id": qid}))
    return out


def used_question_ids(engine, step, answers: dict | None = None) -> set[str]:
    """Every id `step` (a StepDef or its name) has used (FR-11 R2): its questions file, its answers file, and its accepted defaults and
    closed questions in pipeline.json. A new question is numbered above all of them (`assign_question_ids`' `taken`)."""
    name = step if isinstance(step, str) else step.name
    st = engine.by_name.get(name) if isinstance(step, str) else step
    ids = set(answers or ()) | set(engine.state.accepted_defaults.get(name, {})) | set(engine.state.closed_questions.get(name, {}))
    fn = getattr(st, "question_list", None)
    if fn is not None:
        ids |= {q["id"] for q in fn(engine) if q.get("id")}
    return ids


REUSED_NOTE = "id reused before FR-11: the record on file belongs to an older question"


def question_status(qid: str, question: str, answer: str | None, accepted: dict | None,
                    records: dict | None, compare: bool = True) -> tuple[str, str | None, dict | None]:
    """(status, answer, reused) of a question from what is on file for its id (FR-11 R3): the step's answers file (`answer`), the accepted
    defaults and the closed-question records of pipeline.json (each record keeps the text it was given to). A record of another question
    (`same_question` false: an id given to a new question before FR-11) closes nothing: the question is open, and `reused` is that record.
    status: open | answered | default; a default you confirmed (`Engine.confirm`) is answered. `compare` False: an id code gives from the
    question's subject (`StepDef.question_id_is_its_subject`): the record is the id's whatever the wording."""
    accepted = accepted or {}
    rec = (records or {}).get(qid)
    if compare and rec is not None and rec.get("question") and not same_question(rec["question"], question):
        return "open", None, rec
    how = (rec or {}).get("how")
    if how == "confirmed" and qid in accepted:
        return "answered", accepted[qid], None
    if answer and how in (None, "answered"):
        return "answered", answer, None
    if qid in accepted:
        return "default", accepted[qid], None
    if answer:
        return "answered", answer, None
    return "open", None, None


def settled_block(settled: list[dict]) -> str:
    """Prompt block: decisions the user already made in earlier steps."""
    if not settled:
        return ""
    items = "\n".join(f"- {q['id']}: {q['question']} → {q['answer']}" for q in settled)
    return ("\nDecisions the user already made in earlier steps (settled: apply them; never ask about "
            f"them again, not even reworded):\n{items}\n")


_STOP = set("a an the is it or and of to on in at for by be are was this that what shall should does do with as if "
             "i e when any from".split())


def _keywords(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9_]+", text.lower()) if w not in _STOP and len(w) > 1}


def _cover(a: str, b: str) -> float:
    """Share of the shorter text's key words that the other text contains (rewordings and
    added explanation don't hide a repeat)."""
    x, y = _keywords(a), _keywords(b)
    return len(x & y) / min(len(x), len(y)) if x and y else 0.0


def drop_settled(questions: list[Question], settled: list[dict]) -> tuple[list[Question], list[tuple[Question, str]]]:
    """Remove questions that repeat a settled one. A repeat: most key words of the shorter
    question are in the other (>= 75%), or many are (>= 60%) and the assumed answer matches.
    Returns (kept, [(dropped, settled id)])."""
    kept, dropped = [], []
    for q in questions:
        hit = None
        for s in settled:
            qc = _cover(q.question, s["question"])
            ac = max(_cover(q.default_assumption, s.get("default_assumption") or ""), _cover(q.default_assumption, s.get("answer") or ""))
            if qc >= 0.75 or (qc >= 0.6 and ac >= 0.6):
                hit = s["id"]
                break
        if hit:
            dropped.append((q, hit))
        else:
            kept.append(q)
    return kept, dropped


def load_answers(path: Path) -> dict[str, str]:
    return read_json(path, default={}) or {}


def save_answer(path: Path, question_id: str, text: str) -> None:
    answers = load_answers(path)
    answers[question_id] = text.strip()
    write_json(path, answers)


def render_questions(questions: list[Question], answers: dict[str, str], title: str, accepted: dict[str, str] | None = None,
                     records: dict[str, dict] | None = None, by_subject=None) -> str:
    """The step's questions Markdown. `records`: the step's closed questions of pipeline.json (`engine.state.closed_questions[step]`):
    an answer or default given to another text of the same id closes nothing (FR-11 R3). `by_subject`: the step's
    `question_id_is_its_subject` (ids code gives from the question's subject: no text compared)."""
    accepted = accepted or {}
    lines = [f"# {title}", ""]
    status = {q.id: question_status(q.id, q.question, answers.get(q.id), accepted, records, not (by_subject and by_subject(q.id)))
              for q in questions}
    open_q = [q for q in questions if status[q.id][0] == "open"]
    if not open_q:
        lines += ["_No open questions._", ""]
    for q in open_q:
        tag = " **(blocking)**" if q.blocking else ""
        lines += [f"## {q.id}{tag}", "", q.question, ""]
        if status[q.id][2]:
            lines += [f"_Note:_ {REUSED_NOTE} ({status[q.id][2].get('question', '')} → {status[q.id][2].get('answer', '')}).", ""]
        if q.default_assumption:
            lines += [f"_Assumed for now:_ {q.default_assumption}", ""]
        if q.options:
            lines += ["_Options:_"] + [f"- {o.label}" + (f" — {o.description}" if o.description else "")
                                        + (f" _(impact: {o.impact})_" if o.impact else "") for o in q.options] + [""]
    confirmed = {q for q, r in (records or {}).items() if r.get("how") == "confirmed"}
    closed = [(q, status[q.id][1], "confirmed" if q.id in confirmed else "answered") for q in questions if status[q.id][0] == "answered"]
    closed += [(q, status[q.id][1], "default accepted") for q in questions if status[q.id][0] == "default"]
    if closed:
        lines += ["# Closed", ""]
        lines += [f"- **{q.id}** {q.question} → {a} _({how})_" for q, a, how in closed]
        lines.append("")
    lines.append("_Answer with `q3tui answer <ID> \"...\"` or in the TUI (Questions tab)._")
    return "\n".join(lines) + "\n"


TEXT_SPEC_EXTS = (".md", ".txt", ".rst", ".adoc")


def spec_block(project, docs: list[Path] | None = None, limit: int = 150_000) -> tuple[str, bool]:
    """Spec documents for a prompt: text files inline (the model needs no Read turn), others
    listed to read. Returns (block, whether the stage still needs file tools)."""
    docs = project.spec_documents() if docs is None else docs
    parts, rest, size = [], [], 0
    for p in docs:
        if p.suffix.lower() in TEXT_SPEC_EXTS and size < limit:
            text = p.read_text(errors="replace")
            size += len(text)
            parts.append(f'<spec file="{project.rel(p)}">\n{text.strip()}\n</spec>')
        else:
            rest.append(project.rel(p))
    if rest:
        parts.append("Specification files to read fully (PDFs can be read with the Read tool):\n" + "\n".join("- " + r for r in rest))
    return "\n\n".join(parts) or "(no specification documents)", bool(rest)


def scoped(step: str, unit: str, text: str) -> str:
    """A change request for one unit of a step (a module, a block, the checker …): `[rtl:fifo] …`. The unit is made a
    single token: one with spaces or brackets (`apb_slave_checker.sv (REQ_001_pready_const)`) was no scope at all and
    reached every test of the testbench (apb_slave: a checker-only fix re-sent all 17 tests to 4 agents)."""
    unit = re.sub(r"[^\w.-]+", "_", unit or "").strip("_") or step
    return f"[{step}:{unit}] {text}"


def _tag_runs(step: str) -> re.Pattern:
    """A run of `[<step>:<unit>]` tags at the start of a line (after blanks or a list mark): where one unit's part of a request starts."""
    tag = rf"\[{re.escape(step)}:[\w.-]+\]"
    return re.compile(rf"^[ \t]*(?:(?:[-*•]|\d+[.)])[ \t]+)?((?:{tag}[ \t]*)+)", re.M)


def scope_parts(text: str, step: str) -> list[tuple[str | None, str]]:
    """A change request for `step` as [(unit, its text)], unit None: the whole step (FR-08 R1). Tags `[<step>:<unit>]` at the start of
    the text, or at the start of a line (a paragraph, a list item), each start a unit's part, which runs to the next such tag; a run of
    tags (`[rtl:a] [rtl:b] text`, or a tag alone on its line before the next) gives the same text to each of them; the text before the
    first tag (a heading) is given to every unit named. A tag inside a line is text. No tag: [(None, text)], as before."""
    runs = list(_tag_runs(step).finditer(text))
    if not runs:
        return [(None, text)]
    unit_re = re.compile(rf"\[{re.escape(step)}:([\w.-]+)\]")
    preamble = text[:runs[0].start()].strip()
    parts: list[tuple[str | None, str]] = []
    pending: list[str] = []
    for i, m in enumerate(runs):
        pending += unit_re.findall(m.group(1))
        body = text[m.end():runs[i + 1].start() if i + 1 < len(runs) else len(text)].strip()
        if not body and i + 1 < len(runs):
            continue  # (a tag alone on its line: the next part's text is its text too)
        if preamble:
            body = f"{preamble}\n\n{body}" if body else preamble
        parts += [(u, body) for u in dict.fromkeys(pending)]
        pending = []
    return parts


def split_feedback(feedback: list[str], step: str) -> tuple[dict[str, list[str]], list[str]]:
    """({unit: its change requests}, change requests for the whole step). Only the named units re-run. A request naming several units
    (`scope_parts`: one queued before the requests were split, or written into pipeline.json) gives each its own part."""
    by_unit: dict[str, list[str]] = {}
    general: list[str] = []
    for f in feedback:
        for unit, text in scope_parts(f, step):
            if unit is None:
                general.append(text)
            else:
                by_unit.setdefault(unit, []).append(text)
    return by_unit, general


class StepQuestions:
    """Questions of a step that is not a VLSIT step (their scheme: schemas/questions/<step>.json, .answers.json, .md): mix it into a
    StepDef and the engine, the TUI and the assistant list, answer and render them."""

    def _q_paths(self, engine) -> tuple[Path, Path, Path]:
        d = engine.project.schemas_dir / "questions"
        return d / f"{self.name}.json", d / f"{self.name}.answers.json", d / f"{self.name}.md"

    def questions_list(self, engine) -> list[Question]:
        import json

        f = self._q_paths(engine)[0]
        return [Question.model_validate(q) for q in (json.loads(f.read_text()) if f.is_file() else [])]

    def save_questions(self, engine, questions: list[Question]) -> None:
        f = self._q_paths(engine)[0]
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps([q.model_dump() for q in questions], indent=2) + "\n")

    def question_list(self, engine) -> list[dict]:
        answers = load_answers(self._q_paths(engine)[1])
        return [dict(q.model_dump(), answer=answers.get(q.id)) for q in self.questions_list(engine)]

    def open_questions(self, engine) -> int:
        answers = load_answers(self._q_paths(engine)[1])
        return sum(q.id not in answers for q in self.questions_list(engine))

    def answer(self, engine, question_id: str, text: str) -> bool:
        if question_id not in {q.id for q in self.questions_list(engine)}:
            return False
        save_answer(self._q_paths(engine)[1], question_id, text)
        return True

    def questions_file(self, engine) -> Path:
        """The questions Markdown `write_questions_file` writes (the engine keeps the hashes of the steps that take it as they were: FR-11 R7)."""
        return self._q_paths(engine)[2]

    def write_questions_file(self, engine) -> Path | None:
        qs = self.questions_list(engine)
        if not qs:
            return None
        _, answers, q_md = self._q_paths(engine)
        q_md.parent.mkdir(parents=True, exist_ok=True)
        q_md.write_text(render_questions(qs, load_answers(answers), f"Open questions — {self.title}", engine.state.accepted_defaults.get(self.name, {}),
                                         engine.state.closed_questions.get(self.name, {}), getattr(self, "question_id_is_its_subject", None)))
        return q_md
