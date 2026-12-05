"""FR-10 of the FX1B project: CDC waivers for violations whose source or destination VC Static writes as a set of bit ranges
(`reg_storage/Q{ [0:7][138:137] ,[0:7][135:0] }`).

The report blocks are FX1B's `ddrc_fe` (VC Static X-2025.06, `build/sanity/cdc_violations.rpt` of its sanity loop 3: the four
`CDC_UNSYNC_DATA` of the R afifos, one per AXI port). The fake tool below matches waivers the way that tool was measured to
(FR-10 §2.2, `ip/ddrc_fe/checks/vcst_bitrange/` of FX1B): `-msg` is a glob of the whole message in which `\\x` is the character x;
`-from` / `-to` match an object by its name, and an object written as a set of bit ranges by its name before the braces only (its
exact text, or one of its ranges, selects nothing)."""

import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from q3tui.core.ops import Ops
from q3tui.core.project import Project
from q3tui.flows.sanity.lib import vcstatic, waivers
from q3tui.pipeline.engine import Engine
from tests.test_sanity import ReviewLLM, no_live_llm, proj  # noqa: F401  (fixtures)
from tests.test_sanity_fr03 import APPENDIX_A, _blocks

PORTS = (2, 0, 3, 1)  # (the order of ddrc_fe's report: V12 … V15)
SRC = "gen_afifo_r[{p}].u_ddrc_fe_afifo/reg_storage/Q{{ [0:7][138:137] ,[0:7][135:0] }}"
DST = "u_ddrc_fe_axi_port_{p}/reg_r_out_data/Q{{ [135:0] ,[138:137] }}"
UNSYNC = """\
  -----------------------------------------------------------------------------
  Tag                       : CDC_UNSYNC_DATA
  Description               : Partially matched data synchronization scheme found for CDC path from [SrcObject] to [DestObject], crossing from [SrcClockInfoList] to [DestClockInfoList]
  Violation                 : CDC:{n}
  ReasonInfoList
    ReasonInfo
      ReasonCode            : NO_DSTDOM_SIGNAL_ON_MUX_DATAPINS
      ReasonCodeMsg         : [ERROR] Only sources drive MUX data inputs; atleast one destination domain signal should drive a MUX data input
    ReasonInfo
      ReasonCode            : NFF_USED_AS_QUALIFIER
      ReasonCodeMsg         : [INFO] Tool detected multiflop synchronizer used as control path qualifier
  SrcObject                 : {src}
  DestObject                : {dst}
  SrcClockInfoList
    SrcClockInfo
      ClockName             : i_clk_ddrc
      ClockObject           : i_clk_ddrc
      ClockDomainId         : 1
  DestClockInfoList
    DestClockInfo
      ClockName             : i_clk_sys
      ClockObject           : i_clk_sys
      ClockDomainId         : 2
  SrcObjectType             : flop
  DestObjectType            : flop
  CtrlPathList
    CtrlPathInfo
      SrcObjectList
        SrcObject           : gen_afifo_r[{p}].u_ddrc_fe_afifo/reg_wr_ptr_gray/Q[0]
      DestObject            : gen_afifo_r[{p}].u_ddrc_fe_afifo/u_ddrc_fe_gray_sync_1/reg_stage_0/Q[0]
      SyncObject            : gen_afifo_r[{p}].u_ddrc_fe_afifo/u_ddrc_fe_gray_sync_1/reg_stage_1/Q[0]
      CtrlPathDepth         : 1
  ContainerInstance         : m_ddrc_fe_top
  Module                    : m_ddrc_fe_top

"""


def _src(p: int) -> str:
    return SRC.format(p=p)


def _dst(p: int) -> str:
    return DST.format(p=p)


def _msg(p: int) -> str:
    return (f"Partially matched data synchronization scheme found for CDC path from {_src(p)} to {_dst(p)}, "
            "crossing from i_clk_ddrc:1 to i_clk_sys:2")


def _unsync(p: int, n: int) -> str:
    return UNSYNC.format(p=p, n=n, src=_src(p), dst=_dst(p))


REPORT = "  CDC_UNSYNC_DATA  (4 errors/0 waived)\n" + "".join(_unsync(p, 334 + 3 * i) for i, p in enumerate(PORTS))
# what FR-10 §2.2 measured on V12 (port 2): the whole message, `{ } [ ]` escaped
MSG_CMD_2 = ("-msg {Partially matched data synchronization scheme found for CDC path from gen_afifo_r\\[2\\].u_ddrc_fe_afifo/reg_storage/"
             "Q\\{ \\[0:7\\]\\[138:137\\] ,\\[0:7\\]\\[135:0\\] \\} to u_ddrc_fe_axi_port_2/reg_r_out_data/Q\\{ \\[135:0\\] ,\\[138:137\\] \\}, "
             "crossing from i_clk_ddrc:1 to i_clk_sys:2}")
OLD_REASON = ("no waiver can name its objects (given only inside the report's lists, or as a set of bit ranges) and its message is no plain "
              "text to match")  # (37eb6b3's text: R3 keeps it)


def _read(text: str) -> list[dict]:
    found, _ = vcstatic.parse_report(text)
    return [{"id": f"V{i}", **v} for i, v in enumerate(found, 1)]


def _waive(reason: str = "K1: the synchronized valid of the afifo gates the capture (spec CDC-002)") -> dict:
    return {"action": "waive", "rule": "K1", "reason": reason}


# -- the report and the selector (R1) ----------------------------------------------------------------------------------------------------------------------


def test_the_set_of_ranges_objects_are_fields_of_the_block():
    vs = _read(REPORT)
    assert [(v["tool_id"], v["tag"]) for v in vs] == [("CDC:334", "CDC_UNSYNC_DATA"), ("CDC:337", "CDC_UNSYNC_DATA"),
                                                      ("CDC:340", "CDC_UNSYNC_DATA"), ("CDC:343", "CDC_UNSYNC_DATA")]
    v = vs[0]
    assert v["message"] == _msg(2) and v["top"] == ["SrcObject", "DestObject"] and v["nested"] == {}
    assert (v["fields"]["SrcObject"], v["fields"]["DestObject"]) == (_src(2), _dst(2))


def test_r1_the_waiver_is_the_whole_message_escaped():
    vs = _read(REPORT)
    assert waivers.selector(vs[0], "cdc", vs) == MSG_CMD_2  # (byte for byte the form measured to select V12 alone)
    for v, p in zip(vs, PORTS):
        cmd = waivers.waive_command(v, {"id": v["id"], **_waive()}, "cdc", vs)
        assert cmd.startswith(f"waive_cdc -add W_{v['id']} -tag CDC_UNSYNC_DATA -msg {{")
        assert f"gen_afifo_r\\[{p}\\].u_ddrc_fe_afifo/reg_storage/Q\\{{ \\[0:7\\]\\[138:137\\]" in cmd and "-from" not in cmd
        assert cmd.endswith("-comment {K1: K1: the synchronized valid of the afifo gates the capture (spec CDC-002)}")


def test_r1_only_the_braces_of_a_set_of_bit_ranges_are_written():
    (v,) = _read("  CDC_UNSYNC_DATA  (1 error/0 waived)\n" + _unsync(2, 1))
    for text in ("a path from x/Q{ a, b } to y/Q", "a path from x/Q* to y/Q", "a path from x/Q? to y/Q", "a path from x/Q{ [3:0] to y/Q"):
        w = {**v, "message": text}
        assert waivers.selector(w, "cdc") is None and waivers.no_selector_reason(w) == OLD_REASON
    w = {**v, "message": "a path from x/Q{ [7] ,[5:3] } to y/Q{[2:0]}"}  # (single bits, no blanks: sets of bit ranges too)
    assert waivers.selector(w, "cdc") == "-msg {a path from x/Q\\{ \\[7\\] ,\\[5:3\\] \\} to y/Q\\{\\[2:0\\]\\}}"


def test_r1_a_plain_source_with_a_set_of_ranges_destination_is_waived_by_its_message():
    text = _unsync(2, 1).replace(_src(2), "u_a/reg_d/Q[7:0]")
    (v,) = _read("  CDC_UNSYNC_DATA  (1 error/0 waived)\n" + text)
    assert waivers.selector(v, "cdc") == ("-msg {Partially matched data synchronization scheme found for CDC path from u_a/reg_d/Q\\[7:0\\] to "
                                          "u_ddrc_fe_axi_port_2/reg_r_out_data/Q\\{ \\[135:0\\] ,\\[138:137\\] \\}, crossing from i_clk_ddrc:1 to i_clk_sys:2}")


# -- the model of the matching (R2) -------------------------------------------------------------------------------------------------------------------------


def test_r2_the_msg_pattern_is_matched_as_the_glob_it_is():
    m = waivers._glob_match
    assert m("a\\[2\\] \\{ \\[0:7\\] \\}", "a[2] { [0:7] }") and not m("a\\[2\\] \\{ \\[0:7\\] \\}", "a[3] { [0:7] }")
    assert m("a* b", "a{ [3:0] } b") and m("a?c", "abc") and not m("a?c", "ac") and not m("abc", "abcd")  # (the whole text)
    assert m("x\\*y", "x*y") and not m("x\\*y", "xzy") and m("p\\\\q", "p\\q")


def test_t1_four_waivers_each_selects_only_its_violation():
    vs = _read(REPORT)
    assert waivers.shared(vs, "cdc") == {}
    for v in vs:
        sel = waivers._pick(v, "cdc", vs)
        assert [w["id"] for w in vs if waivers._selects(sel, w)] == [v["id"]]
    tcl, skipped = waivers.waive_tcl(vs, [{"id": v["id"], **_waive()} for v in vs], "r", "cdc")
    assert tcl.count("waive_cdc -add") == 4 and "selects" not in tcl and skipped == []
    assert f"waive_cdc -add W_V1 -tag CDC_UNSYNC_DATA {MSG_CMD_2} -comment" in tcl


def test_t2_a_violation_left_open_keeps_its_own_and_the_waived_one_is_written():
    """The four ports: V1 (port 2) waived, V2 (port 0) left open. The escaped message of V1 does not select V2: V1's waiver is written."""
    vs = _read(REPORT)
    items = [{"id": "V1", **_waive()}, {"id": "V2", "action": "fix_rtl", "module": "m", "reason": "x", "change": "y"},
             {"id": "V3", **_waive()}, {"id": "V4", **_waive()}]
    plan, skipped = waivers.waiver_plan(vs, items, "cdc")
    assert [(name, ids) for name, ids, _c in plan] == [("W_V1", ["V1"]), ("W_V3", ["V3"]), ("W_V4", ["V4"])] and skipped == []


MULTI_RANGES = APPENDIX_A.replace("u_crg_rstctl/reg_grp_ip_n/Q[9]", "u_crg_rstctl/reg_grp_ip_n/Q{ [9:8] ,[3:0] }")
MULTI_MSG = "Multiple  synchronization of same source u_crg_rstctl/reg_grp_ip_n/Q{ [9:8] ,[3:0] }"
MULTI_CMD = "-msg {Multiple  synchronization of same source u_crg_rstctl/reg_grp_ip_n/Q\\{ \\[9:8\\] ,\\[3:0\\] \\}}"


def test_t2_a_pattern_that_selects_two_violations_is_one_waiver_or_a_question():
    """Two MULTI_SYNC of one source written as a set of bit ranges: one message, so one `-msg` selects both. 37eb6b3 asked for both (no
    selector); now one waiver when both are waived, none (V1 asked: `shared`) when V2 is not."""
    vs = _read(MULTI_RANGES)
    assert [v["message"] for v in vs] == [MULTI_MSG, MULTI_MSG]
    assert waivers.selector(vs[0], "cdc", vs) == MULTI_CMD and waivers.shared(vs, "cdc") == {"V1": ["V1", "V2"], "V2": ["V2", "V1"]}
    tcl, skipped = waivers.waive_tcl(vs, [{"id": "V1", **_waive()}, {"id": "V2", **_waive()}], "r", "cdc")
    assert tcl.count("waive_cdc -add") == 1 and "# W_V1 selects V1, V2" in tcl and skipped == []
    tcl, skipped = waivers.waive_tcl(vs, [{"id": "V1", **_waive()}, {"id": "V2", "action": "ask", "reason": "?"}], "r", "cdc")
    assert "waive_cdc" not in tcl and skipped == ["V1"]


def test_r5_an_rdc_message_with_braces_selects_what_its_star_matches():
    """RDC writes `{ }` as `*`, as before (the same bytes); the model now counts every violation of the tag the `*` matches."""
    text = ("  RDC_DATA_CORRUPT  (3 errors/0 waived)\n"
            "  1.  Reset i_rst_a corrupts u_x/reg_q/Q{ [7:4] ,[1:0] } in domain i_clk_b\n"
            "  2.  Reset i_rst_a corrupts u_x/reg_q/Q{ [3:2] } in domain i_clk_b\n"
            "  3.  Reset i_rst_a corrupts u_x/reg_r/Q[0] in domain i_clk_b\n")
    vs = _read(text)
    assert waivers.selector(vs[0], "rdc") == "-msg {Reset i_rst_a corrupts u_x/reg_q/Q* \\[7:4\\] ,\\[1:0\\] * in domain i_clk_b}"
    assert waivers.selector(vs[2], "rdc") == "-msg {Reset i_rst_a corrupts u_x/reg_r/Q\\[0\\] in domain i_clk_b}"
    assert waivers.shared(vs, "rdc") == {}  # (`Q* \[7:4\] ,\[1:0\] *` does not fit `Q{ [3:2] }`)
    wide = _read(text.replace("Q{ [3:2] }", "Q{ [7:4] ,[1:0] } and u_y/Q"))
    assert waivers.shared(wide, "rdc") == {"V1": ["V1", "V2"]}  # (V1's second `*` also fits `} and u_y/Q` of V2's message)
    plan, skipped = waivers.waiver_plan(wide, [{"id": "V1", **_waive()}, {"id": "V2", "action": "ask", "reason": "?"}], "rdc")
    assert plan == [] and skipped == ["V1"]
    plan, skipped = waivers.waiver_plan(wide, [{"id": "V1", "action": "ask", "reason": "?"}, {"id": "V2", **_waive()}], "rdc")
    assert [(name, ids) for name, ids, _c in plan] == [("W_V2", ["V2"])] and skipped == []  # (V2's pattern does not fit V1's message)


def test_r2_shared_is_the_model_applied_to_every_pair():
    """`shared` looks exact patterns up and tries a wildcard only on the messages that start like it: the same as `_selects` on every pair."""
    msgs = ["r a of u/Q{ [3:0] } in c", "r a of u/Q{ [7:4] } in c", "r a of u/Q[0] in c", "r a of u/Q[0] in c", "r a of u/Q{ [3:0] } in c and d",
            "r a of u/P in c", "r a of v/Q{ [1:0] } in c", "", "r a of u/Q*x in c", "r a of u/Q?x in c", "r b of u/Q{ [3:0] } in c"]
    vs = [{"id": f"V{n}", "tag": "RDC_X" if n % 4 else "RDC_Y", "message": m} for n, m in enumerate(msgs * 3, 1)]
    for role in ("rdc", "cdc"):
        ws = vs if role == "rdc" else [{**v, "fields": {"SrcObject": "s"}, "nested": {}, "top": []} for v in vs]
        brute = {}
        for v in ws:
            sel = waivers._pick(v, role, ws)
            also = [w["id"] for w in ws if sel and w["tag"] == v["tag"] and w["id"] != v["id"] and waivers._selects(sel, w)]
            if also:
                brute[v["id"]] = [v["id"], *also]
        assert waivers.shared(ws, role) == brute and brute


def test_r2_a_big_rdc_report_is_grouped_quickly():
    """npu_pe's RDC report has 9973 violations: the grouping stays well under a second per thousand, wildcards (`{ }` → `*`) included
    (0.8 s here; comparing every pair, as 37eb6b3 did, took 9 s)."""
    import time

    vs = [{"id": f"V{n}", "tag": "RDC_CORRUPT_OBSERVED",
           "message": f"Asynchronous reset assertion at u_a/gen_row[{n % 97}].u_c{n}/reg_q/Q{{ [7:4] ,[1:0] }} due to reset i_rst_n is observed"}
          for n in range(10000)]
    t = time.perf_counter()
    assert waivers.shared(vs, "rdc") == {}
    assert time.perf_counter() - t < 5


@pytest.mark.skipif(shutil.which("tclsh") is None, reason="tclsh not installed")
def test_the_command_is_one_tcl_word_and_tcl_matches_it_to_that_message_only(tmp_path):
    """An independent check of the quoting and the escapes: Tcl reads the `-msg` word of the command, and `string match` (the glob in which
    `\\x` is x) matches it to its own message and not to another port's."""
    vs = _read(REPORT)
    cmd = waivers.waive_command(vs[0], {"id": "V1", **_waive()}, "cdc", vs)
    script = tmp_path / "t.tcl"
    script.write_text("proc waive_cdc {args} {\n  set i [lsearch -exact $args -msg]\n  set p [lindex $args [expr {$i + 1}]]\n"
                      "  foreach m $::msgs { puts [string match $p $m] }\n}\n"
                      f"set msgs [list {{{_msg(2)}}} {{{_msg(0)}}}]\n{cmd}\n")
    out = subprocess.run(["tclsh", str(script)], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and out.stdout.split() == ["1", "0"], out.stderr


# -- what does not change (R3, R4) --------------------------------------------------------------------------------------------------------------------------


def test_r4_a_message_without_braces_is_written_as_before():
    from tests.test_sanity_fr03 import MSG_CMD

    vs = _read(APPENDIX_A)
    assert waivers.selector(vs[0], "cdc", vs) == MSG_CMD  # (FR-03's MULTI_SYNC: the same bytes)
    rdc = _read("  RDC_X  (1 error/0 waived)\n  1.  reset a of u/Q{ [3:0] } [b] c*\n")
    assert waivers.selector(rdc[0], "rdc") == "-msg {reset a of u/Q* \\[3:0\\] * \\[b\\] c*}"  # (RDC: `{ }` → `*`, as before)


def test_t4_r3_an_object_only_inside_lists_with_no_usable_message_keeps_the_reason():
    vs = _read(APPENDIX_A.replace("Multiple  synchronization", "Multiple {a, b} synchronization"))
    assert waivers.selector(vs[0], "cdc", vs) is None and waivers.no_selector_reason(vs[0]) == OLD_REASON
    vs = _read(MULTI_RANGES.replace("[SrcInfo]", "[SrcInfo] *"))
    assert waivers.selector(vs[0], "cdc", vs) is None and waivers.no_selector_reason(vs[0]) == OLD_REASON
    (v,) = _read("  CDC_UNSYNC_DATA  (1 error/0 waived)\n" + _unsync(2, 1).replace("[DestClockInfoList]", "[DestClockInfoList] [SyncInfo]"))
    assert waivers.selector(v, "cdc") is None and "cannot fill the message's [SyncInfo]" in waivers.no_selector_reason(v)


# -- the steps, with a fake VC Static that matches waivers as measured (T1, T2) -----------------------------------------------------------------------------

FAKE_BITRANGE = r'''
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
    """Tcl's words: a braced word runs to its matching brace (an escaped brace does not count) and is taken as it is."""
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


def name(point):  # (a set of bit ranges is matched by the name before its braces only: FR-10 §2.2)
    return point.split("{")[0].rstrip()


waived = set()
for m in re.finditer(r"^source (\S+)$", text, re.M):
    for cmd in Path(m.group(1)).read_text().splitlines():
        if not cmd.startswith("waive_cdc"):
            continue
        w = words(cmd)
        opt = {w[k][1:]: w[k + 1] for k in range(1, len(w) - 1) if w[k] in ("-tag", "-msg", "-from", "-to", "-filter")}
        for i, b in enumerate(blocks):
            if b["tag"] != opt["tag"]:
                continue
            if "msg" in opt:
                ok = glob(opt["msg"], b["msg"])
            elif "from" in opt or "to" in opt:  # (either alone selects too; `-to` is ignored where the violation has no to point)
                ok = (("from" not in opt or any(glob(opt["from"], name(p)) for p in b["from"]))
                      and ("to" not in opt or not b["to"] or any(glob(opt["to"], name(p)) for p in b["to"])))
            else:
                ok = False
            if ok:
                waived.add(i)
lines = []
for i, b in enumerate(blocks):
    if i not in waived:
        lines += [f"  {b['tag']}  (1 {b['severity']}/0 waived)", b["text"].rstrip("\n"), ""]
Path(out).write_text("\n".join(lines) + "\n")
print("VC Static ran")
'''


def _tools(root: Path, blocks: list[dict]) -> None:
    (root / "blocks.json").write_text(json.dumps(blocks))
    (root / "fake_bitrange.py").write_text(FAKE_BITRANGE % str(root))
    cmd = f"{sys.executable} {root / 'fake_bitrange.py'} {{script}}"
    (root / "q3tui.yaml").write_text(f"pipeline:\n  flow: sanity\ntools:\n  roles:\n    cdc: {{cmd: \"{cmd}\", parse: generic}}\n    rdc: {{cmd: \"{cmd}\", parse: generic}}\n")


def _ddrc_fe_blocks() -> list[dict]:
    return [{"tag": "CDC_UNSYNC_DATA", "severity": "error", "text": _unsync(p, 334 + 3 * i), "msg": _msg(p), "from": [_src(p)], "to": [_dst(p)]}
            for i, p in enumerate(PORTS)]


def test_the_fake_tool_selects_as_measured(tmp_path):
    """FR-10 §2.2 on the fake: the exact set-of-ranges `-from` and one range select nothing; the name up to the brace, `-to`, the message
    with `{ }` → `*` and the escaped message select V12 alone."""
    _tools(tmp_path, _ddrc_fe_blocks())
    pre = "waive_cdc -add W -tag CDC_UNSYNC_DATA "
    forms = {"from_exact": "-from {gen_afifo_r\\[2\\].u_ddrc_fe_afifo/reg_storage/Q\\{ \\[0:7\\]\\[138:137\\] ,\\[0:7\\]\\[135:0\\] \\}}",
             "from_range1": "-from {gen_afifo_r\\[2\\].u_ddrc_fe_afifo/reg_storage/Q\\[0:7\\]\\[135:0\\]}",
             "from_glob": "-from {gen_afifo_r\\[2\\].u_ddrc_fe_afifo/reg_storage/Q*}",
             "to_glob": "-to {u_ddrc_fe_axi_port_2/reg_r_out_data*}",
             "from_to": "-from {gen_afifo_r\\[2\\].u_ddrc_fe_afifo/reg_storage*} -to {u_ddrc_fe_axi_port_2/reg_r_out_data*}",
             "msg_star": "-msg {" + _glob_star(_msg(2)) + "}", "msg_exact": MSG_CMD_2}
    got = {}
    for label, form in forms.items():
        (tmp_path / "w.tcl").write_text(pre + form + "\n")
        (tmp_path / "s.tcl").write_text(f"check_cdc\nsource {tmp_path / 'w.tcl'}\nreport_violations -file {tmp_path / 'cdc_violations.rpt'}\n")
        subprocess.run([sys.executable, str(tmp_path / "fake_bitrange.py"), str(tmp_path / "s.tcl")], check=True, capture_output=True)
        left = {v["tool_id"] for v in vcstatic.parse_report((tmp_path / "cdc_violations.rpt").read_text())[0]}
        got[label] = sorted({"CDC:334", "CDC:337", "CDC:340", "CDC:343"} - left)
    assert got == {"from_exact": [], "from_range1": [], "from_glob": ["CDC:334"], "to_glob": ["CDC:334"], "from_to": ["CDC:334"],
                   "msg_star": ["CDC:334"], "msg_exact": ["CDC:334"]}


def _glob_star(msg: str) -> str:
    return waivers._glob(msg.replace("{", "*").replace("}", "*"))


async def test_t1_the_four_afifo_reads_of_ddrc_fe_end_waived(proj, monkeypatch):
    from q3tui.llm import runtime

    _tools(proj.root, _ddrc_fe_blocks())
    monkeypatch.setattr(runtime, "run_stage", ReviewLLM(lambda i: _waive()))
    eng = Engine(Project.open(proj.root))
    await eng.run(yes=True)
    items = json.loads((proj.schemas_dir / "cdc_waivers.json").read_text())["items"]
    assert [i["action"] for i in items] == ["waive"] * 4 and eng.by_name["cdc_waivers"].question_list(eng) == []
    tcl = (proj.root / "build" / "sanity" / "cdc_waive.tcl").read_text()
    assert tcl.count("waive_cdc -add") == 4 and f"waive_cdc -add W_V1 -tag CDC_UNSYNC_DATA {MSG_CMD_2} -comment" in tcl
    chk = json.loads((proj.schemas_dir / "cdc_check.json").read_text())
    assert (chk["total"], chk["waived"], chk["open"], chk["expected_open"], chk["ok"], chk["not_applied"]) == (4, 4, 0, 0, True, [])


async def test_t2_one_port_left_open_stays_open_and_the_others_are_waived(proj, monkeypatch):
    from q3tui.llm import runtime

    _tools(proj.root, _ddrc_fe_blocks())
    asked = dict(action="ask", reason="not sure port 0's valid gates the capture", question="Is port 0 gated?", options=["Yes", "No"])
    monkeypatch.setattr(runtime, "run_stage", ReviewLLM(lambda i: asked if i == "V2" else _waive()))
    eng = Engine(Project.open(proj.root))
    await eng.run(yes=True, stop="cdc_waivers")
    await eng.run(yes=True, only="cdc_check")
    tcl = (proj.root / "build" / "sanity" / "cdc_waive.tcl").read_text()
    assert [re.search(r"-add (\S+)", line).group(1) for line in tcl.splitlines() if line.startswith("waive_cdc")] == ["W_V1", "W_V3", "W_V4"]
    chk = json.loads((proj.schemas_dir / "cdc_check.json").read_text())
    assert (chk["waived"], chk["open"], chk["expected_open"], chk["ok"]) == (3, 1, 1, True)


async def test_t2_a_waive_whose_message_selects_one_not_waived_is_asked(proj, monkeypatch):
    """The MULTI_SYNC pair of one set-of-ranges source: V1 waived, V2 asked → V1 is asked (`shared`, its `-msg` in the reason), nothing
    written; your answer waives V2 → one waiver for both, the check passes."""
    from q3tui.llm import runtime

    blocks = [{"tag": "CDC_COHERENCY_MULTI_SYNC", "severity": "error", "text": b, "msg": MULTI_MSG, "from": [], "to": []} for b in _blocks(MULTI_RANGES)]
    _tools(proj.root, blocks)
    decisions = {"V1": _waive(), "V2": dict(action="ask", reason="not sure", question="Late release fine?", options=["Yes, waive it", "No"])}
    llm = ReviewLLM(lambda i: decisions[i])
    monkeypatch.setattr(runtime, "run_stage", llm)
    eng = Engine(Project.open(proj.root))
    await eng.run(yes=True, stop="cdc_waivers")
    items = {i["id"]: i for i in json.loads((proj.schemas_dir / "cdc_waivers.json").read_text())["items"]}
    v1 = items["V1"]
    assert v1["action"] == "ask" and v1["shared"]["with"] == ["V2"] and MULTI_CMD in v1["reason"]
    assert v1["question"] == "CDC_COHERENCY_MULTI_SYNC V1 can be waived only together with V2, which stay open. Accept V1 as open?"
    await eng.run(yes=True, only="cdc_check")
    assert "waive_cdc" not in (proj.root / "build" / "sanity" / "cdc_waive.tcl").read_text()
    decisions["V2"] = _waive()
    Ops(eng).answer(items["V2"]["sig"], "Yes, waive it")
    eng = Engine(Project.open(proj.root))
    await eng.run(yes=True)
    tcl = (proj.root / "build" / "sanity" / "cdc_waive.tcl").read_text()
    assert tcl.count("waive_cdc -add") == 1 and f"waive_cdc -add W_V1 -tag CDC_COHERENCY_MULTI_SYNC {MULTI_CMD}" in tcl
    chk = json.loads((proj.schemas_dir / "cdc_check.json").read_text())
    assert (chk["waived"], chk["open"], chk["ok"]) == (2, 0, True)
