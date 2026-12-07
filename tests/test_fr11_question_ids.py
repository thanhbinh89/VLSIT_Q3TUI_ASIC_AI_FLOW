"""FR-11: a new question never inherits the id of an older, different question, and a record (an answer, an accepted default) closes
only the question it was given to; confirming an assumption makes no step run again. FakeLLM only, no live LLM and no EDA tool."""

from __future__ import annotations

import dataclasses
import json
from types import SimpleNamespace

import anyio
import pytest
from click.testing import CliRunner

from q3tui.core.cli import main
from q3tui.core.project import Project, read_json, write_json
from q3tui.llm import runtime
from q3tui.pipeline.engine import Engine, EngineError
from q3tui.steps.common import (REUSED_NOTE, Question, StepQuestions, assign_question_ids, load_answers, question_status, same_question,
                                used_question_ids)
from tests.fakes import FakeLLM, ReadsStep


def Q(text: str, qid: str = "", default: str = "yes", kind: str = "design_choice", blocking: bool = False) -> Question:
    return Question(id=qid, question=text, blocking=blocking, default_assumption=default, kind=kind)


# The old and new texts of FX1B's reused ids (FR-11 §2.1, ddrc_mnt)
REUSED = {
    "Q-R8": ("PHY update waiting for HOLD when the context becomes \"ack at once\": should the ack come at once, with no HOLD?",
             "Which ack fall does the T_RESP bound of the MD_BUS-exit RELEASE count from?"),
    "Q-TP1": ("mr_cmd.go is taken but its request is not yet up while start / SR / mode / pause arrives: what happens?",
              "Should TC-071 test the order 1 > 7 (CKE_ON of the skip path vs. a PHY update HOLD)?"),
    "Q-TP2": ("Does the MD_BUS exit CKE_SET value follow the 9-cycle window of a dram_cfg.ranks change?",
              "REQ-382 (REQ-FUNC-050) \"no exception\": two legal cases cannot meet it as written; change the spec or only the test plan?"),
    "Q-TB19": ("Is a mode-machine need written during the mode machine's own CKE_SET takeable from the write?",
               "TC-083 cannot see the arbiter's take cycle; take cycle = calibrated rise - 1?"),
    "Q-R1": ("No internal-port plan: is the sibling-block interface used as written?",
             "The PPA request names w_cand_nb[11:1] next to w_cand[0]; NAM-01 needs bit 0: declare w_cand_nb[LPARA_SRC_N-1:0]?"),
}


# -- R1 / R2: the ids --------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("qid", sorted(REUSED))
def test_r1_the_reused_ids_of_fx1b_are_different_questions(qid):
    old, new = REUSED[qid]
    assert not same_question(old, new) and not same_question(new, old)
    # and the model's copy of the id does not carry it over
    out = assign_question_ids([Q(new, qid)], [Q(old, qid)], qid.rstrip("0123456789"))
    assert out[0].id != qid


def test_r1_the_same_question_keeps_its_id_reworded_too():
    old = "Should drop_count saturate at its maximum value?"
    assert same_question(old, "  should DROP_COUNT saturate at its maximum   value? ")
    assert same_question(old, "Should drop_count saturate at its maximum value, or wrap around?")  # (an added explanation)
    prev = [Q(old, "Q-S1"), Q("Reset value of the status register?", "Q-S2")]
    out = assign_question_ids([Q(old, "Q-S1"), Q(old.upper()), Q("Should drop_count saturate at the maximum value?", "Q-S1"),
                               Q("Reset value of the status register?", "Q-S1")], prev, "Q-S")
    # the model's id with the same question, no id with the same text, a rewording under the model's id; the exact text wins over a
    # wrong id; a question given an id twice in one answer is numbered
    assert [q.id for q in out] == ["Q-S1", "Q-S3", "Q-S4", "Q-S2"]


def test_r1_without_the_fix_the_model_id_was_kept():
    """(The defect: an id the model gave was kept whenever the previous list had it.)"""
    out = assign_question_ids([Q("A different question about the FIFO depth?", "Q-S1")], [Q("Should drop_count saturate?", "Q-S1")], "Q-S")
    assert out[0].id == "Q-S2"


def test_r2_a_new_number_is_above_every_id_ever_used():
    out = assign_question_ids([Q("first?"), Q("second?")], [Q("kept?", "Q-R2")], "Q-R", {"Q-R7", "Q-R3", "SL1"})
    assert [q.id for q in out] == ["Q-R8", "Q-R9"]


# -- R3: a record closes only the question it was given to -----------------------------------------------------------------------------


def test_r3_question_status_compares_the_text_of_the_record():
    rec = {"Q-1": {"question": "Old question?", "answer": "yes", "how": "default"}}
    assert question_status("Q-1", "Old question?", None, {"Q-1": "yes"}, rec) == ("default", "yes", None)
    status, answer, reused = question_status("Q-1", "Something else entirely about clocks?", None, {"Q-1": "yes"}, rec)
    assert (status, answer, reused["question"]) == ("open", None, "Old question?")
    status, answer, reused = question_status("Q-1", "Something else entirely about clocks?", "an answer", {}, {
        "Q-1": {"question": "Old question?", "answer": "an answer", "how": "answered"}})
    assert (status, answer) == ("open", None) and reused["how"] == "answered"
    # no record (a project before records, an answers file written by hand): the id decides, as before
    assert question_status("Q-1", "Any?", "x", {}, {}) == ("answered", "x", None)
    assert question_status("Q-1", "Any?", None, {"Q-1": "d"}, None) == ("default", "d", None)
    # the record says how it was closed last: a default accepted after an older answer of another text is the default
    rec = {"Q-1": {"question": "New?", "answer": "d", "how": "default"}}
    assert question_status("Q-1", "New?", "old answer", {"Q-1": "d"}, rec) == ("default", "d", None)
    rec = {"Q-1": {"question": "New?", "answer": "d", "how": "confirmed"}}
    assert question_status("Q-1", "New?", "old answer", {"Q-1": "d"}, rec) == ("answered", "d", None)


# -- the engine: a step that asks (code only), after the spec ---------------------------------------------------------------------------


class AsksStep(StepQuestions, ReadsStep):
    """Reads the spec, asks what `self.asks` holds (one list per run), numbered the way the steps do; its answers file is an input."""

    title = "Asks"
    asks: list[list[Question]] = []

    def inputs(self, engine):
        return [*super().inputs(engine), self._q_paths(engine)[1]]

    async def run(self, ctx):
        await super().run(ctx)
        eng = ctx.engine
        asked = self.asks.pop(0) if self.asks else []
        answers = load_answers(self._q_paths(eng)[1])
        self.save_questions(eng, assign_question_ids(asked, self.questions_list(eng), "Q-A", used_question_ids(eng, self, answers)))
        self.write_questions_file(eng)


FLOW = """name: t
steps:
  - {id: spec, kind: spec, gate: human}
  - {id: asks, kind: fr11_asks, deps: [spec]}
"""


@pytest.fixture
def llm(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr(runtime, "run_stage", fake)
    return fake


@pytest.fixture
def eng(tmp_path, llm):
    from q3tui.steps import KINDS, register_kind

    register_kind("fr11_asks", "tests.test_fr11_question_ids:AsksStep")
    (tmp_path / "flows").mkdir()
    (tmp_path / "flows" / "t.yaml").write_text(FLOW)
    (tmp_path / "q3tui.yaml").write_text("pipeline: {flow: t}\n")
    e = Engine(Project.open(tmp_path))
    e.project.cfg.spec.self_review = False
    e.import_intent("fifo")
    anyio.run(lambda: e.run_step(e.by_name["spec"]))
    e.approve("spec")  # (Q-S1's default accepted)
    yield e
    KINDS.pop("fr11_asks", None)


def ask(e, *questions: Question) -> None:
    e.by_name["asks"].asks = [list(questions)]
    anyio.run(lambda: e.run_step(e.by_name["asks"]))


def accept(e, step="asks"):
    e._accept_defaults(e.by_name[step], [q for q in e.questions() if q["step"] == step and q["status"] == "open"])
    e.save()


def qmap(e, step="asks"):
    return {q["id"]: q for q in e.questions() if q["step"] == step}


def status(e, step):
    return e.evaluate(e.by_name[step]).status


def cli(e, *args) -> str:
    """The CLI's output as one line (Rich wraps it at the terminal width)."""
    res = CliRunner().invoke(main, ["-C", str(e.project.root), *args])
    assert res.exit_code == 0, res.output
    return " ".join(res.output.split())


OLD = "Should the read pointer wrap at the end of the buffer?"
NEW = "Which clock domain drives the almost_full flag of the FIFO?"


def test_t1_a_different_question_under_an_old_id_gets_a_new_id_and_is_open(eng):
    ask(eng, Q(OLD, default="wrap"))
    accept(eng)
    assert qmap(eng)["Q-A1"]["status"] == "default"
    record = dict(eng.state.closed_questions["asks"]["Q-A1"])
    ask(eng, Q(NEW, "Q-A1", default="the write clock", kind="spec_gap"))  # (the model copied the old id)
    qs = qmap(eng)
    assert qs["Q-A2"]["question"] == NEW and qs["Q-A2"]["status"] == "open" and qs["Q-A2"]["answer"] is None
    assert qs["Q-A1"]["history"] and qs["Q-A1"]["question"] == OLD and qs["Q-A1"]["status"] == "default"  # the old record, unchanged
    assert eng.state.closed_questions["asks"]["Q-A1"] == record and eng.state.accepted_defaults["asks"] == {"Q-A1": "wrap"}
    md = (eng.project.root / "schemas" / "questions" / "asks.md").read_text()
    assert "## Q-A2" in md and NEW in md and "_No open questions._" not in md
    # under auto-approve its own default is accepted and recorded, for its own text
    accept(eng)
    assert qmap(eng)["Q-A2"]["status"] == "default" and eng.state.closed_questions["asks"]["Q-A2"]["question"] == NEW


def test_t2_an_id_only_on_file_in_the_state_is_never_given_again(eng):
    ask(eng, Q(OLD, default="wrap"))
    accept(eng)
    ask(eng)  # the unit runs again and asks nothing: Q-A1 left the questions file, its default is in the state
    assert eng.by_name["asks"].question_list(eng) == [] and "Q-A1" in eng.state.accepted_defaults["asks"]
    ask(eng, Q(NEW))
    assert [q["id"] for q in eng.by_name["asks"].question_list(eng)] == ["Q-A2"]
    assert qmap(eng)["Q-A2"]["status"] == "open"
    # an id kept only in an answers file is not given again either
    write_json(eng.project.root / "schemas" / "questions" / "asks.answers.json", {"Q-A7": "an old answer"})
    ask(eng, Q("Is the FIFO depth a power of two?"))
    assert [q["id"] for q in eng.by_name["asks"].question_list(eng)] == ["Q-A8"]


def test_t3_the_same_question_keeps_its_id_and_its_record(eng):
    ask(eng, Q(OLD, default="wrap"))
    accept(eng)
    ask(eng, Q(OLD, "Q-A1", default="wrap"))   # the model's id
    assert qmap(eng)["Q-A1"]["status"] == "default" and not qmap(eng)["Q-A1"].get("history")
    ask(eng, Q(OLD, default="wrap"))           # no id, the same text
    assert qmap(eng)["Q-A1"]["status"] == "default"
    ask(eng, Q("Should the read pointer wrap around at the end of the buffer?", "Q-A1", default="wrap"))  # reworded
    assert qmap(eng)["Q-A1"]["status"] == "default" and set(qmap(eng)) == {"Q-A1"}
    assert "reused" not in qmap(eng)["Q-A1"]


def test_t4_confirming_an_assumption_runs_nothing_again(eng):
    ask(eng, Q(OLD, default="wrap", kind="spec_gap"), Q(NEW, default="the write clock", kind="spec_gap"))
    accept(eng)
    eng.state.feedback.clear()  # (accepting hands the defaults to the spec: settled for this test)
    for s in ("spec", "asks"):
        rec = eng.state.steps[s]
        rec.inputs_hash = eng.inputs_hash(eng.by_name[s])
    eng.save()
    before = {s: (status(eng, s), eng.state.steps[s].inputs_hash) for s in ("spec", "asks")}
    gates = {k: v.model_dump() for k, v in eng.state.gates.items()}
    answers_file = eng.project.root / "schemas" / "questions" / "asks.answers.json"

    msg = eng.confirm("Q-A1")  # closed by its default
    assert "confirmed Q-A1" in msg and "no step runs again" in msg
    q = qmap(eng)["Q-A1"]
    assert q["status"] == "answered" and q["answer"] == "wrap" and q["confirmed"]
    assert {s: (status(eng, s), eng.state.steps[s].inputs_hash) for s in ("spec", "asks")} == before  # nothing stale
    assert eng.state.feedback.get("spec") in (None, []) and not answers_file.exists()  # nothing handed on; the step's input untouched
    assert {k: v.model_dump() for k, v in eng.state.gates.items()} == gates
    assert eng.state.closed_questions["asks"]["Q-A1"]["how"] == "confirmed"
    md = (eng.project.root / "schemas" / "questions" / "asks.md").read_text()
    assert f"**Q-A1** {OLD} → wrap _(confirmed)_" in md
    assert eng.confirm("Q-A1").startswith("Q-A1 is already confirmed")
    # settled for the steps after it, like any answer
    assert eng.evaluate(eng.by_name["asks"]).status == "done"

    # an open question: the same, from the CLI
    ask(eng, Q(OLD, default="wrap", kind="spec_gap"), Q(NEW, default="the write clock", kind="spec_gap"),
        Q("Is the FIFO depth a power of two?", default="yes", blocking=True, kind="spec_gap"))
    eng.state.steps["asks"].inputs_hash = eng.inputs_hash(eng.by_name["asks"])
    eng.save()
    assert qmap(eng)["Q-A3"]["status"] == "open"
    assert "confirmed Q-A3" in cli(eng, "answer", "Q-A3", "--accept-default")
    e2 = Engine(Project.open(eng.project.root))
    assert qmap(e2)["Q-A3"]["status"] == "answered" and qmap(e2)["Q-A3"]["confirmed"] and status(e2, "asks") == "done"
    assert e2.state.feedback.get("spec") in (None, [])
    out = cli(eng, "questions", "--all")
    assert "Q-A3" in out and "(confirmed assumption)" in out

    # a plain answer with the same text still updates the steps (answer all relies on it)
    e2.answer("Q-A2", "the write clock")
    assert status(e2, "asks") == "stale" and e2.state.feedback.get("spec")
    # refused: an answered question, a question no longer asked, an unknown id, a question with no assumption
    with pytest.raises(EngineError, match="is answered"):
        e2.confirm("Q-A2")
    ask(e2, Q("What is the reset value of the count?", default=""))
    with pytest.raises(EngineError, match="no longer asked"):
        e2.confirm("Q-A1")
    with pytest.raises(EngineError, match="unknown question"):
        e2.confirm("Q-Z9")
    with pytest.raises(EngineError, match="assumes nothing"):
        e2.confirm(next(q["id"] for q in e2.questions() if q["step"] == "asks" and not q.get("history")))


def test_t4_confirm_from_the_ops_the_assistant_and_a_queued_run(eng):
    from q3tui.core.ops import Ops

    ask(eng, Q(OLD, default="wrap"), Q(NEW, default="the write clock"))
    assert "confirmed Q-A1" in Ops(eng).confirm_question("Q-A1")
    # a run of the flow owns the state in another process: the confirmation is queued and that run applies it
    eng._queue_op({"op": "confirm", "step": "asks", "id": "Q-A2"})
    assert eng.apply_queued() == 1
    assert qmap(eng)["Q-A2"]["status"] == "answered" and qmap(eng)["Q-A2"]["confirmed"]


def test_t5_a_record_of_an_older_question_leaves_the_new_one_open_and_nothing_stale(eng):
    """A project of before FR-11: the questions file has a new question under an id whose record belongs to an older one."""
    ask(eng, Q(OLD, default="wrap", kind="spec_gap"))
    accept(eng)
    eng.state.feedback.clear()
    eng.state.steps["asks"].inputs_hash = eng.inputs_hash(eng.by_name["asks"])
    eng.save()
    q_json = eng.project.root / "schemas" / "questions" / "asks.json"
    data = read_json(q_json)
    data[0]["question"], data[0]["default_assumption"] = NEW, "the write clock"  # (what the old numbering wrote)
    write_json(q_json, data)
    md_before = (eng.project.root / "schemas" / "questions" / "asks.md").read_text()
    eng.state.steps["asks"].outputs = eng._hash_files(eng.by_name["asks"].outputs(eng))
    eng.save()
    files_before = {p: p.read_bytes() for d in ("spec", "src") if (eng.project.root / d).is_dir()
                    for p in (eng.project.root / d).rglob("*") if p.is_file()}

    e = Engine(Project.open(eng.project.root))  # (the update)
    q = qmap(e)["Q-A1"]
    assert q["status"] == "open" and q["answer"] is None and q["question"] == NEW
    assert q["reused"]["question"] == OLD and q["reused"]["answer"] == "wrap" and q["reused"]["how"] == "default"
    assert status(e, "asks") == "done" and status(e, "spec") == "done"  # nothing stale because of the update
    assert e.open_question_count("asks") == 1
    out = cli(e, "questions")
    assert "Q-A1" in out and REUSED_NOTE in out and OLD in out and "(default accepted)" in out
    assert (e.project.root / "schemas" / "questions" / "asks.md").read_text() == md_before  # no file written by the update
    assert {p: p.read_bytes() for p in files_before} == files_before

    # answered now, for its own text: the older record is kept as the id's earlier text (R6)
    e.confirm("Q-A1")
    q = qmap(e)["Q-A1"]
    assert q["status"] == "answered" and "reused" not in q and q["earlier"][0]["question"] == OLD
    assert e.state.closed_questions["asks"]["Q-A1"]["question"] == NEW
    out = cli(e, "questions", "--all")
    assert f"earlier text of Q-A1: {OLD} → wrap (default accepted" in out and REUSED_NOTE not in out
    md = (e.project.root / "schemas" / "questions" / "asks.md").read_text()
    assert "_No open questions._" in md and "(confirmed)" in md


def test_r5_a_reused_answer_is_open_and_answering_it_closes_it_for_its_text(eng):
    ask(eng, Q(OLD, default="wrap"))
    eng.answer("Q-A1", "saturate")
    q_json = eng.project.root / "schemas" / "questions" / "asks.json"
    data = read_json(q_json)
    data[0]["question"], data[0]["default_assumption"] = NEW, "the write clock"
    write_json(q_json, data)
    q = qmap(eng)["Q-A1"]
    assert q["status"] == "open" and q["reused"]["answer"] == "saturate" and q["reused"]["how"] == "answered"
    md = eng.by_name["asks"].write_questions_file(eng).read_text()
    assert "## Q-A1" in md and REUSED_NOTE in md
    # its own default accepted: closed by the default, not by the older answer still in the answers file
    accept(eng)
    q = qmap(eng)["Q-A1"]
    assert q["status"] == "default" and q["answer"] == "the write clock" and q["earlier"][0]["answer"] == "saturate"
    assert load_answers(eng.project.root / "schemas" / "questions" / "asks.answers.json") == {"Q-A1": "saturate"}  # (an input: untouched)


def test_tui_picker_offers_confirm_and_the_slash_command_takes_it(eng):
    from q3tui.tui.app import CONFIRM, Q3TUIApp

    ask(eng, Q(OLD, default="wrap"))
    app = Q3TUIApp.__new__(Q3TUIApp)
    app.engine = eng
    screen = app.question_picker(qmap(eng)["Q-A1"])
    assert any(c.value == CONFIRM for c in screen.choices)
    accept(eng)
    assert any(c.value == CONFIRM for c in app.question_picker(qmap(eng)["Q-A1"]).choices)  # closed by its default: still offered
    eng.confirm("Q-A1")
    assert not any(c.value == CONFIRM for c in app.question_picker(qmap(eng)["Q-A1"]).choices)


# -- the steps of FR-11 §2.2: rtl, testplan, tb ------------------------------------------------------------------------------------------


def test_t1_t2_rtl_generator(tmp_path, monkeypatch):
    from tests import test_rtl_gen as rg

    fake = FakeLLM()
    fake.vlsit_modules = {k: dict(v) for k, v in rg.MODULES.items()}
    fake.vlsit_bad, fake.vlsit_always_bad, fake.vlsit_questions, fake.vlsit_plan_calls = {}, {}, {}, 0
    monkeypatch.setattr(runtime, "run_stage", fake)
    tools = tmp_path / "faketools"
    tools.mkdir()
    for name, text in (("lint.py", rg.LINT), ("sim.py", rg.SIM), ("synth.py", rg.SYNTH)):
        (tools / name).write_text(text)
    e = rg.make_engine(tmp_path, tools)
    old, new = REUSED["Q-R1"]
    fake.vlsit_questions = {"leaf_a": [Q(old, default="as written", kind="spec_gap")]}
    rg.run_step(e, "rtl")
    accept(e, "rtl")
    assert qmap(e, "rtl")["Q-R1"]["status"] == "default"
    # run 8: a PPA hand-off reruns leaf_a, the model copies the id onto another question
    fake.vlsit_questions = {"leaf_a": [Q(new, "Q-R1", default="declare it", kind="spec_gap")]}
    e.request_change("rtl", "[rtl:leaf_a] PPA hand-off F6")
    rg.run_step(e, "rtl")
    qs = qmap(e, "rtl")
    assert qs["Q-R2"]["question"] == new and qs["Q-R2"]["status"] == "open"
    assert qs["Q-R1"]["history"] and qs["Q-R1"]["question"] == old and qs["Q-R1"]["answer"] == "as written"
    # T2: leaf_a runs again and asks nothing, then a new question with no id: never Q-R1 or Q-R2 again
    accept(e, "rtl")
    fake.vlsit_questions = {}
    e.request_change("rtl", "[rtl:leaf_a] again")
    rg.run_step(e, "rtl")
    fake.vlsit_questions = {"leaf_a": [Q("Is the reset of reg_q synchronous?", default="no")]}
    e.request_change("rtl", "[rtl:leaf_a] once more")
    rg.run_step(e, "rtl")
    assert [q["id"] for q in e.by_name["rtl"].question_list(e)] == ["Q-R3"] and qmap(e, "rtl")["Q-R3"]["status"] == "open"


def _dv_engine(tmp_path, monkeypatch, asks: dict | None = None):
    """The dv flow of tests/test_dv_plain.py (rtl, testplan, tb with the plain testbench, simulate) on fake stages and tools; `asks`: {test case
    stage: [TbQuestion]}, the questions that stage raises (once)."""
    from q3tui.flows.dv.plain.plan import TbUnitResult
    from tests import test_dv_plain as dp

    fake = FakeLLM()
    fake.vlsit_modules = {k: dict(v) for k, v in dp.MODULES.items()}
    fake.vlsit_bad, fake.vlsit_always_bad, fake.vlsit_questions, fake.vlsit_tc_bad, fake.vlsit_tc_always_bad = {}, {}, {}, {}, {}
    fake.vlsit_plan_calls = fake.vlsit_tb_plan_calls = fake.vlsit_triage_calls = fake.vlsit_top_bad = 0
    fake.vlsit_triage_verdicts = None
    fake.vlsit_tb_plans = [[{"tc_id": "TC-001", "name": "a_reg", "description": "a", "req_ids": ["REQ-001", "REQ-003"]},
                            {"tc_id": "TC-002", "name": "b_reg", "description": "b", "req_ids": ["REQ-002"]}]]
    asks = dict(asks or {})

    async def run_stage(stage, cfg, emit):
        res = await fake(stage, cfg, emit)
        if stage.name in asks and isinstance(res.output, TbUnitResult):
            res = dataclasses.replace(res, output=res.output.model_copy(update={"questions": asks.pop(stage.name)}))
        return res

    monkeypatch.setattr(runtime, "run_stage", run_stage)
    tools = tmp_path / "faketools"
    tools.mkdir()
    for name, text in (("lint.py", dp.LINT), ("sim.py", dp.SIM), ("synth.py", dp.SYNTH), ("run.py", dp.RUN)):
        (tools / name).write_text(text)
    return dp.make_engine(tmp_path, tools)


def test_t1_testplan(tmp_path, monkeypatch):
    from q3tui.flows.dv.plain.planning import PlainPlan

    e = _dv_engine(tmp_path, monkeypatch)
    plan = PlainPlan()
    ctx = SimpleNamespace(engine=e, emit=lambda *a, **k: None)
    paths = plan._q_paths(e)
    old, new = REUSED["Q-TP2"]

    def write(asked):
        plan._write_questions(ctx, *paths, load_answers(paths[1]), asked, {"uncovered_req_ids": []}, True)

    write([Q(REUSED["Q-TP1"][0], default="left unspecified"), Q(old, default="yes")])
    accept(e, "testplan")
    write([Q(new, "Q-TP2", default="only the test plan", kind="spec_gap")])  # the last dv round
    qs = qmap(e, "testplan")
    assert qs["Q-TP3"]["question"] == new and qs["Q-TP3"]["status"] == "open"
    assert qs["Q-TP2"]["history"] and qs["Q-TP2"]["question"] == old and qs["Q-TP2"]["answer"] == "yes"
    md = paths[2].read_text()
    assert "## Q-TP3" in md and "**Q-TP2**" not in md


def test_t1_tb(tmp_path, monkeypatch):
    from q3tui.flows.dv.plain.tb import PlainTb

    e = _dv_engine(tmp_path, monkeypatch)
    tb = PlainTb()
    paths = tb._q_paths(e)
    old, new = REUSED["Q-TB19"]

    def write(unit, asked):
        run = SimpleNamespace(ctx=SimpleNamespace(engine=e, emit=lambda *a, **k: None), asked={unit: asked}, asked_tcs={unit: ["TC-083"]},
                              known={"TC-083"}, answers=load_answers(paths[1]), scopes={}, meta={})
        tb._write_questions(run, *paths, [])

    write("g1", [Q(old, default="yes")])
    accept(e, "tb")
    write("g1", [Q(new, "Q-TB1", default="calibrated rise - 1")])
    qs = qmap(e, "tb")
    assert qs["Q-TB2"]["question"] == new and qs["Q-TB2"]["status"] == "open" and qs["Q-TB1"]["history"]
    assert json.loads(paths[0].read_text())[0]["id"] == "Q-TB2"


def test_t4_r8_confirming_a_tb_question_of_the_plain_testbench_leaves_simulate_as_it_was(tmp_path, monkeypatch):
    """FR-11 R7 / R8 (FX1B §10, ddrc_mnt Q-TB19): the plain testbench's `simulate` takes every output of `tb`, schemas/questions/tb.md among
    them. Confirming a `tb` question rewrites that file outside a run: every step keeps its status and its inputs hash, recorded and computed;
    the file is written as `tb` writes it when it runs (its title)."""
    from q3tui.flows.dv.plain.plan import TbQuestion
    from tests.test_dv_plain import run_step, run_tb

    new = REUSED["Q-TB19"][1]
    e = _dv_engine(tmp_path, monkeypatch, {"tb_g1": [
        TbQuestion(id="Q-TB1", question=new, blocking=False, default_assumption="calibrated rise - 1", tc_ids=["TC-001"]),
        TbQuestion(id="Q-TB2", question="Does TC-002 check b one cycle after i_b or two?", blocking=False, default_assumption="one cycle", tc_ids=["TC-002"])]})
    run_step(e, "rtl")
    run_tb(e)
    run_step(e, "simulate")
    tb, sim = e.by_name["tb"], e.by_name["simulate"]
    md = tmp_path / "schemas" / "questions" / "tb.md"
    title = "# Open questions — Testbench (plain SystemVerilog)\n"
    assert md in sim.inputs(e) and md.read_text().startswith(title)
    assert [(q["id"], q["status"]) for q in e.questions() if q["step"] == "tb"] == [("Q-TB1", "open"), ("Q-TB2", "open")]

    def snapshot(eng):
        return {s.name: (eng.evaluate(s).status, eng.state.steps[s.name].inputs_hash, eng.inputs_hash(s)) for s in eng.steps}

    before = snapshot(e)
    assert before["simulate"][0] == "done" and before["tb"][0] == "done"
    assert "no step runs again" in e.confirm("Q-TB1")
    text = md.read_text()
    assert text.startswith(title) and f"**Q-TB1** {new} → calibrated rise - 1 _(confirmed)_" in text  # (the writer of the plain testbench)
    assert snapshot(Engine(Project.open(tmp_path))) == before
    # from the CLI too
    assert "confirmed Q-TB2" in cli(e, "answer", "Q-TB2", "--accept-default")
    e = Engine(Project.open(tmp_path))
    assert snapshot(e) == before and e.evaluate(tb).edited == [] and not e.state.feedback.get("tb")
    text_now = md.read_text()
    # tb runs again with nothing changed: it writes the same file, simulate is still up to date
    run_step(e, "tb")
    assert md.read_text() == text_now and e.evaluate(sim).status == "done"
    # an edit of the file by anyone else is a change, as before: simulate is out of date until the file is back
    md.write_text(md.read_text() + "a note\n")
    assert e.evaluate(sim).status == "stale"
    md.write_text(md.read_text()[:-len("a note\n")])
    assert e.evaluate(sim).status == "done"
    run_step(e, "simulate")  # (it reads the file as it is now)
    assert "inputs_seen" not in e.state.step_meta.get("simulate", {}) and e.evaluate(sim).status == "done"


def test_r7_the_uvm_testbench_writes_its_questions_file_as_it_runs_and_simulate_does_not_take_it(tmp_path, monkeypatch):
    from q3tui.flows.dv import uvm

    e = _dv_engine(tmp_path, monkeypatch)
    tb, sim = e.by_name["tb"], e.by_name["simulate"]
    tb.options["testbench"] = "uvm"
    assert uvm.testbench_kind(uvm.tb_options(e)) == "uvm"
    tb.save_questions(e, [Q("Which agent of the VIP drives the AXI port?", "Q-TB-1")])
    md = tb.write_questions_file(e)
    assert md == tb.questions_file(e) and md.read_text().startswith(f"# Open questions — {tb.title}\n")  # (the title uvm._write_questions gives)
    assert md not in sim.inputs(e)


def test_an_id_code_gives_from_the_subject_keeps_its_record_whatever_the_wording(eng, monkeypatch):
    """The sanity review's ids are the violation's signature, the UVM testbench's open issues their permanent id: the review may word the
    question anew, the answer is still the id's (StepDef.question_id_is_its_subject)."""
    from q3tui.flows.dv.tb.step import TbStep
    from q3tui.flows.sanity.lib.review import WaiverStep

    assert WaiverStep.question_id_is_its_subject(None, "cdc:abc123") and TbStep.question_id_is_its_subject(None, "Q-TB-OI-007")
    assert not TbStep.question_id_is_its_subject(None, "Q-TB3")
    ask(eng, Q(OLD, default="wrap"))
    accept(eng)
    q_json = eng.project.root / "schemas" / "questions" / "asks.json"
    data = read_json(q_json)
    data[0]["question"] = NEW
    write_json(q_json, data)
    assert qmap(eng)["Q-A1"]["status"] == "open"
    monkeypatch.setattr(AsksStep, "question_id_is_its_subject", lambda self, qid: True)
    assert qmap(eng)["Q-A1"]["status"] == "default" and "reused" not in qmap(eng)["Q-A1"]
    md = eng.by_name["asks"].write_questions_file(eng).read_text()
    assert "_No open questions._" in md and REUSED_NOTE not in md
    assert question_status("x", "new words", None, {"x": "d"}, {"x": {"question": "old", "how": "default"}}, compare=False)[0] == "default"
