"""FR-07 (FX1B): a reply split by the output token limit keeps only its last part; the spec writer's layout retry after a checkpoint replay runs
without the intent. R1: the stage text is every part of the answer, joined (llm/runtime.py). R2: the retry of a replayed first answer sends the
whole request again (steps/spec/step.py `_layout_retry`). R3: the retry is kept for an interrupted run under the first answer (`Stage.checkpoint_as`,
pipeline/base.py)."""

from __future__ import annotations

import anyio
import pytest
from claude_agent_sdk import AssistantMessage, ResultMessage, TextBlock, ToolResultBlock, ToolUseBlock, UserMessage
from pydantic import BaseModel

from q3tui.core.config import Config
from q3tui.core.events import EventBus
from q3tui.core.project import Project
from q3tui.llm import runtime
from q3tui.llm.runtime import Stage, StageError, StageResult
from q3tui.pipeline.base import checkpoint_dir
from q3tui.pipeline.engine import Engine
from q3tui.steps.spec.document import render_reply
from tests.fakes import SPEC, use_test_flow

LIMIT = "Output token limit hit. Resume directly — no apology, no recap of what you were doing."


def _result(text: str, session: str = "s1", structured=None) -> ResultMessage:
    return ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=3, session_id=session,
                         total_cost_usd=0.1, result=text, structured_output=structured)


def _say(text: str) -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)], model="m")


def _query(*messages):
    seen = []

    async def query(prompt, options):
        seen.append(prompt)
        for m in messages:
            yield m

    query.seen = seen
    return query


def _run(stage):
    bus = EventBus()
    logs = []
    bus.subscribe(lambda e: logs.append(e.data.get("message", "")) if e.kind == "log" else None)
    return anyio.run(lambda: runtime.run_stage(stage, Config(), bus.scoped("spec"))), logs


# -- R1 ---------------------------------------------------------------------------------------------------------------------------------------------

def test_r1_an_answer_split_by_the_output_limit_is_every_part_joined(monkeypatch, tmp_path):
    a, b = "# Title\n\nTop module: `t`\n\n<!-- section: overview -->\n## 1. Ov", "erview\n\nThe rest of the spec.\n"
    monkeypatch.setattr(runtime, "query", _query(_say(a), UserMessage(content=LIMIT), _say(b), _result(b)))
    res, logs = _run(Stage(name="spec_write", system_prompt="s", prompt="go", cwd=tmp_path, builtin_tools=[]))
    assert res.text == a + b  # (no separator: the cut is mid-word)
    assert any("came in 2 parts" in m for m in logs)


def test_r1_three_parts_and_the_split_retry_too(monkeypatch, tmp_path):
    """venc_tq: the first answer came in three parts; isp_raw: the retry itself (in the same session) was split."""
    parts = ["# T\n", "Top module: `t`\n", "body\n"]
    monkeypatch.setattr(runtime, "query", _query(_say(parts[0]), UserMessage(content=LIMIT), _say(parts[1]), UserMessage(content=LIMIT),
                                                 _say(parts[2]), _result(parts[2])))
    res, _ = _run(Stage(name="spec_write", system_prompt="s", prompt="again", cwd=tmp_path, builtin_tools=[], resume="s1"))
    assert res.text == "".join(parts)


def test_r1_text_before_a_tool_call_is_not_part_of_the_answer(monkeypatch, tmp_path):
    """The answer is the text after the last tool result: "I'll read …" before a Read is not glued to it; an unsplit answer is as before."""
    call = AssistantMessage(content=[TextBlock(text="I'll read the intent."), ToolUseBlock(id="t1", name="Read", input={"file_path": "x"})],
                            model="m")
    done = UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="intent text")])
    monkeypatch.setattr(runtime, "query", _query(call, done, _say("# Doc"), _result("# Doc")))
    res, logs = _run(Stage(name="w", system_prompt="s", prompt="go", cwd=tmp_path, builtin_tools=["Read"]))
    assert res.text == "# Doc" and not any("parts" in m for m in logs)

    # a split after a tool call: only the parts after it
    monkeypatch.setattr(runtime, "query", _query(call, done, _say("# D"), UserMessage(content=LIMIT), _say("oc"), _result("oc")))
    res, _ = _run(Stage(name="w", system_prompt="s", prompt="go", cwd=tmp_path, builtin_tools=["Read"]))
    assert res.text == "# Doc"


class Out(BaseModel):
    title: str
    n: int


def test_r4_a_json_answer_split_by_the_limit_is_read_whole(monkeypatch, tmp_path):
    """R4: every stage that reads its answer as text — the JSON-block fallback of a structured stage too."""
    a, b = '```json\n{"title": "a lo', 'ng one", "n": 3}\n```'
    monkeypatch.setattr(runtime, "query", _query(_say(a), UserMessage(content=LIMIT), _say(b), _result(b)))
    res, _ = _run(Stage(name="t", system_prompt="s", prompt="go", cwd=tmp_path, builtin_tools=[], output_model=Out, text_json=True))
    assert res.output == Out(title="a long one", n=3)


# -- R2 / R3: the spec writer's layout retry ---------------------------------------------------------------------------------------------------------

GLOB_CALL = 'I\'ll look at the project\'s reference folders first.\n\n<function_calls>\n<invoke name="Glob">\n<parameter name="pattern">**/*</parameter>\n</invoke>\n'
INTENT = "A FIFO with a drop counter, 16 deep; the counter saturates."


class Script:
    """run_stage stand-in: spec_write answers from `writes` in order (a string, or an exception to raise), spec_review from `reviews`."""

    def __init__(self, writes, reviews):
        self.writes, self.reviews, self.calls = list(writes), list(reviews), []

    async def __call__(self, stage, cfg, emit):
        self.calls.append(stage)
        queue = self.writes if stage.name == "spec_write" else self.reviews
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        if stage.name == "spec_write":
            return StageResult(item, None, 0.5, 2, f"sess-{len(self.calls)}")
        return StageResult("ok", item, 0.1, 1, "sess-r")

    def names(self):
        return [c.name for c in self.calls]


def _project(tmp_path, review: bool) -> Project:
    use_test_flow(tmp_path, "" if review else "spec: {self_review: false}\n")
    project = Project.open(tmp_path)
    Engine(project).import_intent(INTENT)
    return project


def _review():
    from q3tui.steps.spec.document import ReviewPatch

    return ReviewPatch(sections=[], questions=list(SPEC.questions), summary="fine")


def test_r2_a_replayed_first_answer_is_asked_again_with_the_whole_request(monkeypatch, tmp_path):
    """isp_dma: the usage limit stopped the retry; the next run replayed the first answer (no session) and asked again with the reformat
    instruction alone ("I don't have the earlier request"). Now: the whole request — the intent and the template — with the reason."""
    project = _project(tmp_path, review=False)
    first = Script([GLOB_CALL, StageError("spec_write: You've hit your usage limit", 0.06)], [])
    monkeypatch.setattr(runtime, "run_stage", first)
    assert anyio.run(lambda: Engine(project).run(only="spec")) == "failed"
    assert first.names() == ["spec_write", "spec_write"] and first.calls[1].resume == "sess-1"
    assert any(checkpoint_dir(project, "spec").glob("*.json"))  # (a StageError keeps the first answer for the next run)

    again = Script([render_reply(SPEC)], [])
    monkeypatch.setattr(runtime, "run_stage", again)
    assert anyio.run(lambda: Engine(project).run(only="spec")) == "gate"
    assert again.names() == ["spec_write"]  # the first answer came from its checkpoint: only the retry ran
    retry = again.calls[0]
    assert retry.resume is None
    assert INTENT in retry.prompt and "<spec_template>" in retry.prompt  # the intent and the template are in it
    assert "was a call of Glob written as text" in retry.prompt and "no tools" in retry.prompt
    assert (tmp_path / "spec" / "spec.md").is_file()


def test_r3_an_interruption_in_the_review_after_a_good_retry_replays_the_retry(monkeypatch, tmp_path):
    project = _project(tmp_path, review=True)
    first = Script([GLOB_CALL, render_reply(SPEC)], [StageError("spec_review: You've hit your usage limit", 0.2)])
    monkeypatch.setattr(runtime, "run_stage", first)
    assert anyio.run(lambda: Engine(project).run(only="spec")) == "failed"
    assert first.names() == ["spec_write", "spec_write", "spec_review"]
    assert first.calls[1].resume == "sess-1" and first.calls[1].checkpoint_as  # the retry, in the writer's session, is kept

    again = Script([], [_review()])
    monkeypatch.setattr(runtime, "run_stage", again)
    assert anyio.run(lambda: Engine(project).run(only="spec")) == "gate"
    assert again.names() == ["spec_review"]  # the first answer and the retry from their checkpoints: no LLM for them
    assert (tmp_path / "spec" / "spec.md").is_file()
    assert not any(checkpoint_dir(project, "spec").glob("*.json"))  # (finished: nothing to resume)


def test_r3_a_retry_is_kept_only_for_the_answer_it_followed(monkeypatch, tmp_path):
    """The retry's key is the first answer (and the request): a different first answer is a new retry, never the old one."""
    project = _project(tmp_path, review=True)
    first = Script([GLOB_CALL, render_reply(SPEC)], [StageError("spec_review: usage limit", 0.2)])
    monkeypatch.setattr(runtime, "run_stage", first)
    anyio.run(lambda: Engine(project).run(only="spec"))
    keys = {p.name for p in checkpoint_dir(project, "spec").glob("*.json")}
    assert len(keys) == 2  # the first answer and the retry (the review that failed: nothing)
    import json

    for p in checkpoint_dir(project, "spec").glob("*.json"):  # the first answer replays as another bad answer
        data = json.loads(p.read_text())
        if data["text"] == GLOB_CALL:
            p.write_text(json.dumps({**data, "text": "Sure, here it is."}))
    again = Script([render_reply(SPEC)], [_review()])
    monkeypatch.setattr(runtime, "run_stage", again)
    assert anyio.run(lambda: Engine(project).run(only="spec")) == "gate"
    assert again.names() == ["spec_write", "spec_review"] and INTENT in again.calls[0].prompt


def test_a_retry_in_the_session_is_still_the_short_instruction(monkeypatch, tmp_path):
    """The usual case (a live session) is unchanged: the reformat instruction in the writer's session."""
    project = _project(tmp_path, review=False)
    s = Script(["Sure! The block is a FIFO.", render_reply(SPEC)], [])
    monkeypatch.setattr(runtime, "run_stage", s)
    assert anyio.run(lambda: Engine(project).run(only="spec")) == "gate"
    assert s.calls[1].resume == "sess-1" and "could not be used" in s.calls[1].prompt and INTENT not in s.calls[1].prompt


@pytest.mark.parametrize("text,tool", [(GLOB_CALL, "Glob"), ("Let me check.\n<tool_use><invoke name=\"Bash\">", "Bash"),
                                       ("<invoke name=\"Read\">", "Read"), ("<function_calls>\n</function_calls>", "a tool"),
                                       ("# Spec\n\nTop module: `t`", None)])
def test_a_tool_call_written_as_text_is_recognised(text, tool):
    assert runtime.written_tool_call(text) == tool
