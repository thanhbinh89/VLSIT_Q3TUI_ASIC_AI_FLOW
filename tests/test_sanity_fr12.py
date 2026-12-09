"""FR-12 of the FX1B project: CDC waivers for violations that name their object only as `SeqElement` (INTEGRITY_* tags), with no
`SrcObject`, `DestObject` or `ConvergencePoint`.

The report blocks are FX1B's `csi2` (VC Static X-2025.06, `build/sanity/cdc_violations.rpt` of its sanity run 2: V9 and V10, two
`INTEGRITY_ASYNCRESET_COMBO_MUX` on the clear pins of its two reset synchronizers). The fake tool below selects the way that tool was measured
to (FR-12 §2.2, `ip/csi2/checks/vcst_combo_mux/` of FX1B): `-tag` alone every violation of the tag; `-filter {F == "v"}` the violations whose
field F is v; `-msg` the glob of the whole message; `-from` / `-to` nothing on a violation with no source or destination."""

import json
import re
import subprocess
import sys
from pathlib import Path

from q3tui.core.ops import Ops
from q3tui.core.project import Project
from q3tui.flows.sanity.lib import vcstatic, waivers
from q3tui.pipeline.engine import Engine
from tests.test_sanity import ReviewLLM, no_live_llm, proj  # noqa: F401  (fixtures)
from tests.test_sanity_fr03 import CLOCK_GROUP_MISSING

TAG = "INTEGRITY_ASYNCRESET_COMBO_MUX"
SEQ = "u_csi2_ctrl/u_csi2_rst_sync_{n}/reg_sync"
COMBO = """\
  -----------------------------------------------------------------------------
  Tag                 : INTEGRITY_ASYNCRESET_COMBO_MUX
  Description         : [PinType] pin of [ElemType] element [SeqElement] is driven by [ComboType]
  Violation           : CDC:{tool}
  PinType             : {pin}
  ElemType            : sequential
  SeqElement          : {seq}
  ComboType           : combinational logic
  ContainerInstance   : u_csi2_ctrl
  Module              : m_csi2_ctrl

"""
CONV = """\
  -----------------------------------------------------------------------------
  Tag                       : CDC_COHERENCY_RECONV_COMB
  Description               : Combinational convergence found at [ConvergencePoint]
  Violation                 : CDC:104
  ConvergencePoint          : u_csi2_afifo/w_wr_level_nxt[0]
  ContainerInstance         : u_csi2_afifo
  Module                    : m_csi2_afifo

"""


def _combo(n: int, tool: int, pin: str = "Clear", seq: str | None = None) -> str:
    return COMBO.format(tool=tool, pin=pin, seq=seq or SEQ.format(n=n))


def _msg(n: int, pin: str = "Clear") -> str:
    return f"{pin} pin of sequential element {SEQ.format(n=n)} is driven by combinational logic"


REPORT = f"  {TAG}  (2 warnings/0 waived)\n" + _combo(0, 49) + _combo(1, 50)  # (csi2's V9, V10: §1 of the request)
# what FR-12 §2.2 measured: each selects its violation alone
FILTER_0 = '-filter {SeqElement == "u_csi2_ctrl/u_csi2_rst_sync_0/reg_sync"}'
FILTER_1 = '-filter {SeqElement == "u_csi2_ctrl/u_csi2_rst_sync_1/reg_sync"}'
MSG_0 = "-msg {Clear pin of sequential element u_csi2_ctrl/u_csi2_rst_sync_0/reg_sync is driven by combinational logic}"
WHAT = "the tool's report names no object a waiver can select it by (SrcObject, DestObject, ConvergencePoint, SeqElement)"


def _read(text: str) -> list[dict]:
    found, _ = vcstatic.parse_report(text)
    return [{"id": f"V{i}", **v} for i, v in enumerate(found, 1)]


def _waive(reason: str = "the spec requires this reset composition (Table 4-2) and the gate is glitch-free") -> dict:
    return {"action": "waive", "rule": "", "reason": reason}


def _plan(vs: list[dict], items: list[dict]) -> list[tuple[str, list[str]]]:
    plan, _skipped = waivers.waiver_plan(vs, items, "cdc")
    return [(name, ids) for name, ids, _cmd in plan]


# -- the report --------------------------------------------------------------------------------------------------------------------------------------------


def test_the_block_names_its_object_only_as_seqelement():
    vs = _read(REPORT)
    assert [(v["tool_id"], v["tag"], v["severity"]) for v in vs] == [("CDC:49", TAG, "warning"), ("CDC:50", TAG, "warning")]
    v = vs[0]
    assert v["message"] == _msg(0)  # (the line `report_violations -list` printed: FR-12's result.log)
    assert v["fields"]["SeqElement"] == SEQ.format(n=0) and v["nested"] == {} and v["top"] == []
    assert not any(v["fields"].get(n) for n in ("SrcObject", "DestObject", "ConvergencePoint"))


# -- R1: -filter on SeqElement -----------------------------------------------------------------------------------------------------------------------------


def test_r1_each_violation_is_waived_by_a_filter_on_its_seqelement():
    vs = _read(REPORT)
    assert [waivers.selector(v, "cdc", vs) for v in vs] == [FILTER_0, FILTER_1]  # (byte for byte the forms measured: 49 alone, 50 alone)
    assert waivers.selector(vs[0], "cdc") == FILTER_0  # (the review's check, without the report)
    cmd = waivers.waive_command(vs[0], {"id": "V1", **_waive()}, "cdc", vs)
    assert cmd == (f"waive_cdc -add W_V1 -tag {TAG} {FILTER_0} -comment {{design: the spec requires this reset composition (Table 4-2) "
                   "and the gate is glitch-free}")


def test_r1_the_model_selects_each_alone_and_the_script_has_one_waiver_each():
    vs = _read(REPORT)
    for v in vs:
        sel = waivers._pick(v, "cdc", vs)
        assert sel == ("filter", "SeqElement", v["fields"]["SeqElement"])
        assert [w["id"] for w in vs if waivers._selects(sel, w)] == [v["id"]]
    assert waivers.shared(vs, "cdc") == {}
    tcl, skipped = waivers.waive_tcl(vs, [{"id": "V1", **_waive()}, {"id": "V2", **_waive()}], "r", "cdc")
    assert [line for line in tcl.splitlines() if line.startswith("waive_cdc")] == [
        f"waive_cdc -add W_V1 -tag {TAG} {FILTER_0} -comment {{design: {_waive()['reason']}}}",
        f"waive_cdc -add W_V2 -tag {TAG} {FILTER_1} -comment {{design: {_waive()['reason']}}}"] and skipped == []
    tcl, skipped = waivers.waive_tcl(vs, [{"id": "V1", **_waive()}, {"id": "V2", "action": "ask", "reason": "?"}], "r", "cdc")
    assert tcl.count("waive_cdc") == 1 and FILTER_0 in tcl and skipped == []  # (V1's filter does not select V2)


def test_r1_a_seqelement_another_violation_of_the_tag_has_too_is_named_by_the_message():
    """Two violations of the tag on one element (its clear and its preset pins): the filter would select both, so each is waived by its own
    message (R2's form, measured on V9), which selects it alone."""
    text = f"  {TAG}  (2 warnings/0 waived)\n" + _combo(0, 49) + _combo(0, 51, pin="Preset")
    vs = _read(text)
    assert [waivers.selector(v, "cdc", vs) for v in vs] == [MSG_0, MSG_0.replace("{Clear", "{Preset")]
    assert waivers.shared(vs, "cdc") == {}
    assert _plan(vs, [{"id": "V1", **_waive()}, {"id": "V2", "action": "fix_rtl", "module": "m", "reason": "x", "change": "y"}]) == [("W_V1", ["V1"])]


def test_r1_a_filter_that_cannot_select_it_alone_is_one_waiver_or_a_question():
    """Two violations with the same element and the same message (no form tells them apart): one waiver for both when both are waived; none,
    and a question for the waived one (`shared`), when one is not."""
    vs = _read(f"  {TAG}  (2 warnings/0 waived)\n" + _combo(0, 49) + _combo(0, 53))
    assert [waivers.selector(v, "cdc", vs) for v in vs] == [FILTER_0, FILTER_0]
    assert waivers.shared(vs, "cdc") == {"V1": ["V1", "V2"], "V2": ["V2", "V1"]}
    tcl, skipped = waivers.waive_tcl(vs, [{"id": "V1", **_waive()}, {"id": "V2", **_waive()}], "r", "cdc")
    assert tcl.count("waive_cdc -add") == 1 and "# W_V1 selects V1, V2" in tcl and skipped == []
    plan, skipped = waivers.waiver_plan(vs, [{"id": "V1", **_waive()}, {"id": "V2", "action": "ask", "reason": "?"}], "cdc")
    assert plan == [] and skipped == ["V1"]


def test_r1_a_value_that_cannot_be_written_in_a_filter_falls_back_to_the_message():
    for seq, msg_cmd in (('u_a/q"x', '-msg {Clear pin of sequential element u_a/q"x is driven by combinational logic}'),
                         ("u_a/reg_q/Q{ [3:0] }", "-msg {Clear pin of sequential element u_a/reg_q/Q\\{ \\[3:0\\] \\} is driven by combinational logic}")):
        (v,) = _read(f"  {TAG}  (1 warning/0 waived)\n" + _combo(0, 49, seq=seq))
        assert waivers.selector(v, "cdc") == msg_cmd
    (v,) = _read(f"  {TAG}  (1 warning/0 waived)\n" + _combo(0, 49, seq="u_a/reg_q[3]"))
    assert waivers.selector(v, "cdc") == '-filter {SeqElement == "u_a/reg_q[3]"}'  # (as a ConvergencePoint `…/w_wr_level_nxt[0]`: not a glob)


# -- R2: -msg for a plain message without objects ----------------------------------------------------------------------------------------------------------


def test_r2_a_plain_message_without_any_object_is_the_waiver():
    (g,) = _read(CLOCK_GROUP_MISSING)  # (no object field at all: FR-03's SETUP_CLOCK_GROUP_MISSING)
    assert waivers.selector(g, "cdc") == "-msg {Primary Clock vclk_async is not specified in any user-defined clock group.}"
    (v,) = _read(f"  {TAG}  (1 warning/0 waived)\n" + _combo(0, 49).replace("SeqElement ", "SeqCell    "))  # (an object field not in FILTER_FIELDS)
    assert v["message"] == "Clear pin of sequential element [SeqElement] is driven by combinational logic"  # (its placeholder is left)
    assert waivers.selector(v, "cdc") is None
    (v,) = _read(f"  {TAG}  (1 warning/0 waived)\n" + _combo(0, 49).replace("[SeqElement]", "[SeqCell]").replace("SeqElement ", "SeqCell    "))
    assert waivers.selector(v, "cdc") == MSG_0  # (filled from its own field: the plain message, VC Static's form 4)


def test_r2_one_message_for_two_violations_is_one_waiver_or_a_question():
    text = CLOCK_GROUP_MISSING + CLOCK_GROUP_MISSING.split("\n", 1)[1].replace("CDC:65", "CDC:66")
    vs = _read(text)
    assert vs[0]["message"] == vs[1]["message"] and waivers.shared(vs, "cdc") == {"V1": ["V1", "V2"], "V2": ["V2", "V1"]}
    assert _plan(vs, [{"id": "V1", **_waive()}, {"id": "V2", **_waive()}]) == [("W_V1", ["V1", "V2"])]
    assert _plan(vs, [{"id": "V1", **_waive()}, {"id": "V2", "action": "sdc", "reason": "?"}]) == []


# -- R3: the reason, and what does not change --------------------------------------------------------------------------------------------------------------


def test_r3_the_reason_says_what_is_missing():
    base = f"  {TAG}  (1 warning/0 waived)\n" + _combo(0, 49).replace("SeqElement ", "SeqCell    ")
    (v,) = _read(base)
    assert waivers.no_selector_reason(v) == f"{WHAT} and Q3TUI cannot fill its message's [SeqElement]"
    (v,) = _read(base.replace("[SeqElement]", "u_a*"))
    assert waivers.selector(v, "cdc") is None and waivers.no_selector_reason(v) == f"{WHAT} and its message is no plain text to match"
    old = {k: x for k, x in _read(base.replace("[SeqElement]", "u_a"))[0].items() if k not in ("nested", "top")}  # (read by a Q3TUI before 101c379)
    assert waivers.selector(old, "cdc") is None and "read by an older Q3TUI" in waivers.no_selector_reason(old)
    (v,) = _read(REPORT.split(_combo(1, 50))[0])
    assert waivers.selector({**v, "nested": {}}, "cdc") == FILTER_0  # (and an older report's SeqElement is a field as well)


def test_what_does_not_change():
    vs = _read(f"  CDC_COHERENCY_RECONV_COMB  (1 error/0 waived)\n{CONV}")
    assert waivers.selector(vs[0], "cdc", vs) == '-filter {ConvergencePoint == "u_csi2_afifo/w_wr_level_nxt[0]"}'  # (csi2's V5: the same bytes)
    vs = _read(f"  CDC_SYNC_X  (1 error/0 waived)\n{CONV.replace('CDC_COHERENCY_RECONV_COMB', 'CDC_SYNC_X')}")
    assert waivers.selector(vs[0], "cdc") is None  # (a convergence point without a COHERENCY tag: no selector, as before)


# -- the steps, with a fake VC Static that selects as measured ----------------------------------------------------------------------------------------------

FAKE = r'''
import json, re, sys
from pathlib import Path
text = Path(sys.argv[1]).read_text()
if "check_" not in text:  # (the setup's dry run)
    sys.exit(0)
out = re.search(r"-file (\S+_violations\.rpt)", text).group(1)
if "check_rdc" in text:
    Path(out).write_text("")
    sys.exit(0)
blocks = json.loads(Path(%r, "blocks.json").read_text())


def words(cmd):
    out, i = [], 0
    while i < len(cmd):
        if cmd[i].isspace():
            i += 1
        elif cmd[i] == "{":
            depth, j = 1, i + 1
            while depth:
                if cmd[j] == "\\":
                    j += 2
                    continue
                depth += {"{": 1, "}": -1}.get(cmd[j], 0)
                j += 1
            out.append(cmd[i + 1:j - 1])
            i = j
        else:
            j = i
            while j < len(cmd) and not cmd[j].isspace():
                j += 1
            out.append(cmd[i:j])
            i = j
    return out


def glob(pattern, s):
    rx, i = "", 0
    while i < len(pattern):
        if pattern[i] == "\\":
            rx += re.escape(pattern[i + 1])
            i += 2
            continue
        rx += ".*" if pattern[i] == "*" else "." if pattern[i] == "?" else re.escape(pattern[i])
        i += 1
    return re.fullmatch(rx, s, re.S) is not None


def selects(opt, b):
    if "filter" in opt:
        name, value = re.fullmatch(r'\s*(\w+)\s*==\s*"(.*)"\s*', opt["filter"]).groups()
        return b["fields"].get(name) == value
    if "msg" in opt:
        return glob(opt["msg"], b["msg"])
    if "from" in opt or "to" in opt:  # (no source, no destination: nothing to match, FR-12 §2.2 form 5)
        return False
    return True  # (-tag alone: every violation of the tag, form 1)


waived = set()
for m in re.finditer(r"^source (\S+)$", text, re.M):
    for cmd in Path(m.group(1)).read_text().splitlines():
        if cmd.startswith("waive_cdc"):
            w = words(cmd)
            opt = {w[k][1:]: w[k + 1] for k in range(1, len(w) - 1) if w[k] in ("-tag", "-msg", "-from", "-to", "-filter")}
            waived |= {i for i, b in enumerate(blocks) if b["tag"] == opt["tag"] and selects(opt, b)}
lines = []
for i, b in enumerate(blocks):
    if i not in waived:
        lines += [f"  {b['tag']}  (1 {b['severity']}/0 waived)", b["text"].rstrip("\n"), ""]
Path(out).write_text("\n".join(lines) + "\n")
print("VC Static ran")
'''


def _blocks(text: str) -> list[dict]:
    parts = re.split(r"(?m)^(?=  -{20,}\n  Tag )", text)
    out = []
    for part in parts[1:]:
        (v,) = _read(f"  X  (1 {'error' if 'COHERENCY' in part else 'warning'}/0 waived)\n{part}")
        out.append({"tag": v["tag"], "severity": v["severity"], "text": part, "msg": v["message"], "fields": v["fields"]})
    return out


def _tools(root: Path, blocks: list[dict]) -> None:
    (root / "blocks.json").write_text(json.dumps(blocks))
    (root / "fake_fr12.py").write_text(FAKE % str(root))
    cmd = f"{sys.executable} {root / 'fake_fr12.py'} {{script}}"
    (root / "q3tui.yaml").write_text(f"pipeline:\n  flow: sanity\ntools:\n  roles:\n    cdc: {{cmd: \"{cmd}\", parse: generic}}\n    rdc: {{cmd: \"{cmd}\", parse: generic}}\n")


def _csi2_blocks() -> list[dict]:
    return _blocks(f"{CONV}{_combo(0, 49)}{_combo(1, 50)}")  # (V1: a convergence waived as before; V2, V3: csi2's V9, V10)


def test_the_fake_tool_selects_as_measured(tmp_path):
    """FR-12 §2.2 on the fake: `-tag` alone selects both, each filter and the message one, `-to` on the element none."""
    blocks = _blocks(_combo(0, 49) + _combo(1, 50))
    _tools(tmp_path, blocks)
    pre = f"waive_cdc -add W -tag {TAG} "
    forms = {"tag": "", "filter_0": FILTER_0, "filter_1": FILTER_1, "msg_0": MSG_0, "to_0": "-to {u_csi2_ctrl/u_csi2_rst_sync_0/reg_sync}"}
    got = {}
    for label, form in forms.items():
        (tmp_path / "w.tcl").write_text(pre + form + "\n")
        (tmp_path / "s.tcl").write_text(f"check_cdc\nsource {tmp_path / 'w.tcl'}\nreport_violations -file {tmp_path / 'cdc_violations.rpt'}\n")
        subprocess.run([sys.executable, str(tmp_path / "fake_fr12.py"), str(tmp_path / "s.tcl")], check=True, capture_output=True)
        left = {v["tool_id"] for v in vcstatic.parse_report((tmp_path / "cdc_violations.rpt").read_text())[0]}
        got[label] = sorted({"CDC:49", "CDC:50"} - left)
    assert got == {"tag": ["CDC:49", "CDC:50"], "filter_0": ["CDC:49"], "filter_1": ["CDC:50"], "msg_0": ["CDC:49"], "to_0": []}


def _items(proj) -> dict[str, dict]:
    return {i["id"]: i for i in json.loads((proj.schemas_dir / "cdc_waivers.json").read_text())["items"]}


def _check(proj) -> tuple:
    chk = json.loads((proj.schemas_dir / "cdc_check.json").read_text())
    return chk["total"], chk["waived"], chk["open"], chk["expected_open"], chk["ok"], chk["not_applied"]


async def test_r3_csi2_both_waived_one_waiver_each_and_nothing_open(proj, monkeypatch):
    from q3tui.llm import runtime

    _tools(proj.root, _csi2_blocks())
    monkeypatch.setattr(runtime, "run_stage", ReviewLLM(lambda i: _waive()))
    eng = Engine(Project.open(proj.root))
    await eng.run(yes=True)
    assert [i["action"] for i in _items(proj).values()] == ["waive"] * 3 and eng.by_name["cdc_waivers"].question_list(eng) == []
    tcl = (proj.root / "build" / "sanity" / "cdc_waive.tcl").read_text()
    assert [line.split(" -comment")[0] for line in tcl.splitlines() if line.startswith("waive_cdc")] == [
        'waive_cdc -add W_V1 -tag CDC_COHERENCY_RECONV_COMB -filter {ConvergencePoint == "u_csi2_afifo/w_wr_level_nxt[0]"}',
        f"waive_cdc -add W_V2 -tag {TAG} {FILTER_0}", f"waive_cdc -add W_V3 -tag {TAG} {FILTER_1}"]
    assert _check(proj) == (3, 3, 0, 0, True, [])


async def test_r3_the_question_10c0eb4_stored_is_settled_by_its_answer(proj, monkeypatch):
    """What FX1B's csi2 has: the review waived V9 / V10 but 10c0eb4 had no selector, so each became a question. With this version the
    stored questions stay until answered (nothing is stale); an answer re-reviews those two only, and their waivers are written."""
    from q3tui.llm import runtime

    _tools(proj.root, _csi2_blocks())
    llm = ReviewLLM(lambda i: _waive())
    monkeypatch.setattr(runtime, "run_stage", llm)
    pick = waivers._pick
    with monkeypatch.context() as m:  # (10c0eb4: no selector for a violation without source, destination or convergence point)
        m.setattr(waivers, "_pick", lambda v, role, violations=None: None if v["tag"] == TAG else pick(v, role, violations))
        eng = Engine(Project.open(proj.root))
        await eng.run(yes=True)
    items = _items(proj)
    assert [i["action"] for i in items.values()] == ["waive", "ask", "ask"]
    assert items["V2"]["question"].startswith(f"{TAG} cannot be waived by command (") and _check(proj) == (3, 1, 2, 2, True, [])
    eng = Engine(Project.open(proj.root))
    assert {v.name: v.status for v in eng.status()}["cdc_waivers"] == "done"  # (not stale)
    n = len(llm.stages)
    await eng.run(yes=True)
    assert len(llm.stages) == n and _items(proj) == items  # (the pin alone changes nothing: the decisions stay)
    for i in ("V2", "V3"):
        assert Ops(eng).answer(items[i]["sig"], "Waive it: the review found it safe, and Q3TUI can now write its waiver (FR-12)")
    eng = Engine(Project.open(proj.root))
    await eng.run(yes=True)
    assert len(llm.stages) == n + 1 and re.findall(r"^- \*\*(V\d+)\*\*", llm.stages[-1].prompt, re.M) == ["V2", "V3"]
    assert [i["action"] for i in _items(proj).values()] == ["waive"] * 3
    tcl = (proj.root / "build" / "sanity" / "cdc_waive.tcl").read_text()
    assert f"-tag {TAG} {FILTER_0} -comment" in tcl and f"-tag {TAG} {FILTER_1} -comment" in tcl
    assert _check(proj) == (3, 3, 0, 0, True, [])
