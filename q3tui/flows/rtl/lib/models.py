"""The structured answers of the RTL flow's LLM stages (pydantic): in a module of their own (importable by name, so the steps, which are loaded
from their files, and the tests share the same classes)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

from q3tui.steps.common import Question, QuestionOption


# -- rules -----------------------------------------------------------------------------------------------------------

class RuleFinding(BaseModel):
    severity: Literal["error", "warning"]
    ids: list[str] = Field(default_factory=list, description="the rule ids involved")
    problem: str
    suggestion: str = Field("", description="the exact change to make in config/rtl_rules.md")


class RulesResult(BaseModel):
    summary: str = ""
    findings: list[RuleFinding] = Field(default_factory=list)
    verible_flags: list[str] = Field(description="lint flags, one per line of the flags file (`--rules=…`)")
    format_flags: list[str] = Field(default_factory=list, description="formatter flags (`--indentation_spaces=2`), only what the rules state")
    mapping: list[str] = Field(default_factory=list, description="`RULE-ID: verible-rule` for every rule you enabled")
    not_checkable: list[str] = Field(default_factory=list, description="rule ids Verible cannot check")


# -- style_lint ------------------------------------------------------------------------------------------------------

class Fix(BaseModel):
    module: str = Field(description="the RTL module (file name without .sv)")
    request: str = Field(description="what to change, line by line, in the words of the rule; behaviour must stay the same")


class FlagProblem(BaseModel):
    rule: str = Field(description="the Verible rule (or flag) that is wrong")
    problem: str
    suggestion: str = Field("", description="what the flags should say instead")


class Waiver(BaseModel):
    module: str
    rule: str = Field(description="the Verible rule of the findings you accept")
    line_text: str = Field("", description="the source line (stripped); empty: every finding of this rule in the module")
    why: str = Field(description="the rule id and text that allow it")


class StyleVerdict(BaseModel):
    summary: str = ""
    fixes: list[Fix] = Field(default_factory=list)
    flag_problems: list[FlagProblem] = Field(default_factory=list)
    waived: list[Waiver] = Field(default_factory=list)
    questions: list[Question] = Field(default_factory=list, description="only the user can decide (a rule that cannot be met without changing behaviour)")


# -- smoke -----------------------------------------------------------------------------------------------------------

class Behaviour(BaseModel):
    id: str = Field(description="short id used in the SMOKE_RESULT line (S1, S2, …)")
    description: str
    req_ids: list[str] = Field(default_factory=list)


class SmokePlan(BaseModel):
    behaviours: list[Behaviour]
    summary: str = ""
    questions: list[Question] = Field(default_factory=list, description="only for what the spec leaves open (kind spec_gap)")


class Verdict(BaseModel):
    id: str = Field(description="the failing behaviour (or 'compile')")
    verdict: Literal["rtl_bug", "tb_bug", "prepare_bug", "spec_issue", "unsure"]
    module: str = Field("", description="rtl_bug: the RTL module to change; tb_bug: `top` when the fix belongs in the testbench's shared top "
                                         "(tb_top.sv: its monitors, checkers, helper tasks every test uses), else empty (the test's own file)")
    also: list[str] = Field(default_factory=list, description="rtl_bug: the other RTL modules the fix needs (a new port or signal on another module, "
                                                              "its connection in the parent), each by its file name; empty when it stays in `module`")
    summary: str
    request: str = Field("", description="rtl_bug / tb_bug / prepare_bug: what to change, concretely")
    evidence: str = Field("", description="rtl_bug / tb_bug / prepare_bug: what a run showed (the debug dump's id when you have the debug tools, e.g. D2): the signals, "
                                          "the times and the values seen against the spec's, and the first point where they depart")
    decision: str = Field("", description="spec_issue / unsure: the open decision it waits for, the same short key for every failure that waits for it "
                                          "(an id the spec gives it, e.g. DEC-012, else a few words): they become one question")
    options: list[QuestionOption] = Field(default_factory=list, description=(
        "spec_issue / unsure: 2–4 ways to settle it, the one you recommend first. Each label is a complete decision worded as the answer itself "
        "(it is recorded as the user's decision and acted on: what changes, where), never \"the user must decide\" or a list of choices"))

    def spans(self, unit: str, modules) -> list[str]:
        """The modules an rtl_bug fix changes: `unit` (where it goes), then the others it needs (`also`) that are among `modules` (FR-13 D2)."""
        return [unit, *dict.fromkeys(m.strip() for m in self.also if m.strip() in modules and m.strip() != unit)]

    @staticmethod
    def span_note(mods: list[str], unit: str) -> str:
        """What a module's request says when the fix spans several (each of them gets the request)."""
        if len(mods) < 2:
            return ""
        return f" This fix spans {', '.join(mods)}: make {unit}'s part of it (each of them gets this request; the ports between them change as it says)."

    def question(self, what: str, ids: list[str] | None = None) -> Question:
        """The question for the user (`what`: "Test" / "Smoke test"; `ids`: every failure that waits for the same decision): the options as its pick
        list, the first one as the default."""
        ids = ids or [self.id]
        head = f"{what}{'s' if len(ids) > 1 else ''} {', '.join(ids)}" + (f" ({self.decision})" if self.decision and len(ids) > 1 else "")
        opts = self.options[:4]
        return Question(id="", question=f"{head}: {self.summary}", blocking=True, kind="spec_gap" if self.verdict == "spec_issue" else "design_choice",
                        default_assumption=opts[0].label if opts else (self.request or "Keep the spec as written and treat the failing side as the bug."),
                        options=opts)


class SmokeTriage(BaseModel):
    verdicts: list[Verdict]


# -- csr (the CSR generator's register map) ---------------------------------------------------------------------------

def _bus(v):
    """A register-block bus as people write it (`APB`, `axi4-lite`, `AXIL`, `AHB`) in the map's spelling."""
    if isinstance(v, str):
        t = v.strip().upper().replace("_", "-").replace(" ", "-")
        if t in ("APB", "APB4", "AMBA-APB", "AMBA-APB4"):
            return "APB4"
        if t in ("AXI", "AXIL", "AXI-LITE", "AXI4-LITE", "AXI4L", "AMBA-AXI4-LITE"):
            return "AXI4-Lite"
        if t in ("AHB", "AHBL", "AHB-LITE", "AHB3-LITE", "AMBA-AHB-LITE"):
            return "AHB-Lite"
    return v


def _upper(v):
    return v.strip().upper().replace("-", "_").replace(" ", "_") if isinstance(v, str) else v


def _num(v):
    """An int, or a string like `0x10` / `16'h10` / `8` (what a spec or a model writes)."""
    if isinstance(v, str):
        t = v.strip().lower().replace("_", "")
        if "'h" in t:
            t = "0x" + t.split("'h", 1)[1]
        elif "'d" in t:
            t = t.split("'d", 1)[1]
        elif "'b" in t:
            return int(t.split("'b", 1)[1], 2)
        return int(t, 0)
    return v


class CsrField(BaseModel):
    name: str = Field(description="field name (identifier); `reserved` for bits that do nothing")
    msb: int
    lsb: int
    type: Literal["rw", "ro", "rwi", "w1c", "w0c", "w2c", "r2c", "wo"] = Field(description=(
        "rw: software read/write. ro: read-only, driven by hardware through a port (`reserved` reads 0). rwi: software read/write, hardware may "
        "also write (software wins a same-cycle write). w1c: software writes 1 to clear, hardware may set. Generator 2.2 or later: w0c (a written "
        "0 clears the bit), w2c (any write to the register clears the field), r2c (a read returns the value and clears it); hardware loads win. "
        "Generator 3.1 or later: wo (write-only: stored and seen by hardware, reads 0; hardware may clear it)"))
    reset: int = 0
    description: str = ""

    _n = field_validator("msb", "lsb", "reset", mode="before")(_num)


class CsrRegister(BaseModel):
    name: str = Field(description="register name (identifier, lowercase)")
    offset: int = Field(description="byte offset, a multiple of 4")
    description: str = ""
    fields: list[CsrField]

    _n = field_validator("offset", mode="before")(_num)


class CsrMap(BaseModel):
    has_registers: bool = Field(True, description="false when the spec has no software-visible register map (nothing to generate)")
    module_name: str = Field("", description="name of the generated CSR module: the one the module map gives the register block, else <top>_csr")
    parent: str = Field("", description="the module that instantiates it (empty: the top)")
    protocol: Literal["APB4", "AXI4-Lite", "AHB-Lite"] = Field("APB4", description=(
        "the bus of the register block as the spec gives it: APB4 completer, AXI4-Lite subordinate or AHB-Lite subordinate (the last two need "
        "the generator 3.0 or later)"))
    addr_width: int = 16
    data_width: int = 32
    asynchronous: bool = Field(False, description="the registers live on a clock of their own, asynchronous to the bus clock")
    strobe_mode: Literal["HONOR", "REJECT"] = Field("HONOR", description=(
        "AXI4-Lite / AHB-Lite writes narrower than the word (WSTRB not all ones, HSIZE byte / halfword): HONOR updates only the bytes written, "
        "REJECT answers an error (SLVERR / ERROR) and changes nothing"))
    outstanding: Literal["SINGLE", "READ_WRITE", "QUEUED"] = Field("SINGLE", description=(
        "AXI4-Lite: requests accepted before their response: one in all (SINGLE), one read and one write (READ_WRITE), or up to rd_depth reads "
        "and wr_depth writes (QUEUED)"))
    rd_depth: int = Field(2, description="AXI4-Lite, QUEUED: outstanding reads, 1..8")
    wr_depth: int = Field(2, description="AXI4-Lite, QUEUED: outstanding writes, 1..8")
    ahb_endian: Literal["LITTLE", "BE8", "BE32"] = Field("LITTLE", description="AHB-Lite: byte-lane mapping of the bus")
    event_sideband: bool = Field(False, description=(
        "APB4 only (generator 3.x, workbook option 'Register Event Sideband'): the block also gives one-cycle pulses o_reg_rd_en / o_reg_wr_en "
        "with the register offset o_reg_rd_addr / o_reg_wr_addr for every read / accepted write, for registers whose access itself has an effect "
        "the spec states (a FIFO pop on read, a push on write, a latch on read)"))
    registers: list[CsrRegister] = Field(default_factory=list)
    req_ids: list[str] = Field(default_factory=list, description="the requirement ids the register map implements")
    summary: str = ""
    questions: list[Question] = Field(default_factory=list, description="only for what the spec leaves open about the registers")

    _p = field_validator("protocol", mode="before")(_bus)
    _u = field_validator("strobe_mode", "outstanding", "ahb_endian", mode="before")(_upper)
    _d = field_validator("addr_width", "data_width", "rd_depth", "wr_depth", mode="before")(_num)


# -- dv flow: the test programs of the `prepare` step ------------------------------------------------------------------

class TestInputs(BaseModel):
    tc_id: str = Field(description="the test case (TC-004)")
    files: list[str] = Field(default_factory=list, description="the files this test reads, relative to prog_dir, that `make` builds (lists, images, references)")
    external: list[str] = Field(default_factory=list, description="files it reads that only the user can provide (a trained model's export, a firmware "
                                                                    "image from elsewhere), relative to prog_dir")
    note: str = ""


class PrepareResult(BaseModel):
    summary: str = ""
    prog_dir: str = Field(description="the folder the testbench reads the programs from, relative to the project (as the testbench's default), "
                                      "e.g. build/tb/programs")
    tests: list[TestInputs] = Field(default_factory=list, description="every test case that reads input files, with what it reads")
    questions: list[Question] = Field(default_factory=list)
