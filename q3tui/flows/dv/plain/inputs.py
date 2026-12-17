"""What the plain testbench's files are built from (code only): the `tb` step records it for `tb_top.sv` and for each test case, compares it
with what they need now, and says why a file is written again.

- **tb_top.sv**: the DUT top module, the parameters, the answers that concern it, and the spec sections it is built from — the ones whose
  heading (or a parent heading) matches `tb.top_sections` (ports, interfaces, clocks / resets, parameters, registers, data formats, the
  testbench strategy …), each hashed on its normalised text. A spec changed elsewhere (a decision written into a behaviour section) does not
  touch it.
- **A test case**: its test plan entry, the text of its requirements, the parameters and the answers that concern it (`concerns`: the test
  cases a question names, tb_top, or all); all text normalised (`norm_text`), so re-flowed or re-spaced text is no change.

Records written by an older Q3TUI (one hash of everything: every spec document's text, every answer) are taken over when that hash still
matches (`legacy_*`), with the answers as they were at each earlier time: a project pinned to this version does not write its testbench again.
"""

from __future__ import annotations

import re
import unicodedata

from q3tui.core.project import sha256_json

# headings of the spec sections tb_top is built from (case-insensitive, matched against a section's heading and its parents')
TOP_SECTIONS = (r"\binterfaces?\b", r"\bports?\b", r"\bpins?\b", r"\bsignals?\b", r"\bclocks?\b", r"\bresets?\b", r"\bparameters?\b",
                r"\bconfigurations?\b", r"\bregisters?\b", r"\bcsrs?\b", r"\bprogramming\b", r"\b(?:memory|address) map\b", r"\bprotocols?\b",
                r"\bbus(?:es)?\b", r"\binterrupts?\b", r"\bdata (?:format|representation)\b", r"\bformats?\b", r"\bencodings?\b",
                r"\btest ?benche?s?\b", r"\bverification (?:environment|strategy|architecture)\b", r"\bstrategy\b")

ALL = "all"      # a question that concerns every test case (and tb_top)
TOP = "tb_top"   # one that concerns tb_top

_TC_ID = re.compile(r"\bTC-\d+\b")
_REQ_ID = re.compile(r"\bREQ-[A-Za-z0-9_-]*\d")


def short(data) -> str:
    return sha256_json(data)[:16]


_QUOTES = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"', "–": "-", "—": "-", "−": "-", " ": " "})


def norm_text(text: str | None) -> str:
    """Text as compared: Unicode-normalised, typographic quotes and dashes plain, markdown code and bold marks dropped, table cells and
    rules unpadded, white space collapsed, no closing full stop."""
    t = unicodedata.normalize("NFKC", str(text or "")).translate(_QUOTES)
    t = re.sub(r"`|\*\*", "", t)
    t = re.sub(r"\s*\|\s*", "|", t)
    t = re.sub(r":?-{3,}:?", "---", t)
    t = " ".join(t.split())
    return t.rstrip(". ")


# -- spec sections -------------------------------------------------------------------------------------------------------------

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_NUMBER = re.compile(r"^(?:[A-Z]\.|[A-Z]?\d+[.)]?)(?:\d+[.)]?)*\s+")


def _title(text: str) -> str:
    return _NUMBER.sub("", text.strip()).strip() or text.strip()  # (renumbered sections keep their key)


def sections(text: str) -> list[tuple[list[str], str]]:
    """The document's sections in order: (heading path without numbers, own text up to the next heading). A single top-level heading is the
    document's title, not a parent of everything; text before the first heading is the path []."""
    lines = text.splitlines()
    heads: list[tuple[int, int, str]] = []
    fence = False
    for i, ln in enumerate(lines):
        if _FENCE.match(ln):
            fence = not fence
            continue
        m = None if fence else _HEADING.match(ln)
        if m:
            heads.append((i, len(m.group(1)), m.group(2)))
    if not heads:
        return [([], text)]
    top = min(h[1] for h in heads)
    title_line = heads[0][0] if sum(h[1] == top for h in heads) == 1 and heads[0][1] == top else None
    out: list[tuple[list[str], str]] = [([], "\n".join(lines[:heads[0][0]]))]
    stack: list[tuple[int, str]] = []
    for k, (i, level, title) in enumerate(heads):
        end = heads[k + 1][0] if k + 1 < len(heads) else len(lines)
        body = "\n".join(lines[i + 1:end])
        if i == title_line:
            out[0] = ([], out[0][1] + "\n" + body)
            continue
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, _title(title)))
        out.append(([t for _, t in stack], body))
    return out


def top_sections(docs: list[tuple[str, str]], patterns: list[str] | tuple[str, ...] = TOP_SECTIONS) -> dict[str, str]:
    """{"<document> § <heading path>": hash of its normalised text} for the sections tb_top is built from. A document without headings counts
    as a whole (nothing tells its parts apart)."""
    rx = [re.compile(p, re.I) for p in patterns]
    out: dict[str, str] = {}
    for name, text in docs:
        secs = sections(text)
        if len(secs) == 1 and not secs[0][0]:
            out[f"{name} § (whole document)"] = short(norm_text(text))
            continue
        for path, body in secs:
            if path and any(r.search(t) for t in path for r in rx):
                key = f"{name} § {' / '.join(path)}"
                while key in out:
                    key += " (again)"
                out[key] = short(norm_text(body))
    return out


# -- what a file is built from --------------------------------------------------------------------------------------------------

def plan_entry(c: dict) -> dict:
    """A test plan entry as compared: text normalised, the REQ ids as a set, what is not the planner's left out (`selected` follows the
    parameters, `origin` says where an entry of a project with an imported testbench comes from)."""
    out = {}
    for k, v in c.items():
        if k in ("selected", "origin", "origin_note"):
            continue
        if k == "req_ids":
            v = sorted(v or [])
        elif isinstance(v, str):
            v = norm_text(v)
        out[k] = v
    return out


def entry_hash(c: dict) -> str:
    return short(plan_entry(c))


def concerned(scope: list[str] | None, unit: str) -> bool:
    """Does an answer with this scope apply to `unit` (a TC id, or TOP)?"""
    return not scope or ALL in scope or unit in scope


def scoped_answers(answers: dict[str, str], scopes: dict[str, list[str]], unit: str) -> dict[str, str]:
    return {q: short(norm_text(t)) for q, t in answers.items() if concerned(scopes.get(q), unit)}


def tc_inputs(c: dict, reqs: dict[str, str], params: dict[str, str], answers: dict[str, str], scopes: dict[str, list[str]]) -> dict:
    return {"plan": entry_hash(c), "reqs": {r: short(norm_text(reqs.get(r, ""))) for r in c.get("req_ids") or []},
            "params": short(params), "answers": scoped_answers(answers, scopes, c["tc_id"])}


def top_inputs(top: str | None, params: dict[str, str], answers: dict[str, str], scopes: dict[str, list[str]], secs: dict[str, str]) -> dict:
    return {"top": top, "params": dict(params), "answers": scoped_answers(answers, scopes, TOP), "sections": dict(secs)}


def with_taken(was: dict[str, str], now: dict[str, str], taken: set[str]) -> dict[str, str]:
    """The parameters `was`, with the values of now for those a file takes by a compile define (`gen.taken_params`): another value of one is no change of what the file is
    built from, it is compiled again with it."""
    return {**{k: v for k, v in was.items() if k not in taken}, **{k: v for k, v in now.items() if k in taken}}


def _answer_changes(old: dict, new: dict) -> list[str]:
    out = [f"answer {q} applies" for q in sorted(set(new) - set(old))]
    out += [f"answer {q} changed" for q in sorted(set(new) & set(old)) if new[q] != old[q]]
    out += [f"answer {q} no longer applies" for q in sorted(set(old) - set(new))]
    return out


def tc_changes(old: dict, new: dict) -> list[str]:
    """Why a test case built from `old` is out of date for `new` ([]: it is not)."""
    out = []
    if old.get("plan") != new["plan"]:
        out.append("its test plan entry changed")
    a, b = old.get("reqs") or {}, new["reqs"]
    out += [f"{r} changed" for r in sorted(set(a) & set(b)) if a[r] != b[r]]  # (a changed REQ list is a changed plan entry)
    if old.get("params") != new["params"]:
        out.append("a parameter changed")
    return out + _answer_changes(old.get("answers") or {}, new["answers"])


def top_changes(old: dict, new: dict) -> list[str]:
    """What changed in tb_top's inputs, one line each, as a change request for it ([]: nothing)."""
    out = []
    if old.get("top") != new["top"]:
        out.append(f"the DUT top module is `{new['top']}` (was `{old.get('top')}`)")
    a, b = old.get("params") or {}, new["params"]
    out += [f"parameter {k} = {b.get(k)} (was {a.get(k)})" for k in sorted(set(a) | set(b)) if a.get(k) != b.get(k)]
    s, t = old.get("sections") or {}, new["sections"]
    out += [f"spec section «{k}» changed" for k in sorted(set(s) & set(t)) if s[k] != t[k]]
    out += [f"spec section «{k}» is new" for k in sorted(set(t) - set(s))]
    out += [f"spec section «{k}» was removed" for k in sorted(set(s) - set(t))]
    return out + _answer_changes(old.get("answers") or {}, new["answers"])


# -- what a question concerns -------------------------------------------------------------------------------------------------------

def concerns(unit: str, named: list[str] | None, group: list[str], known: set[str]) -> list[str]:
    """The units an answer to this question makes stale: a compile question (unit "code") every one; a question of tb_top's stage tb_top
    (and the test cases it names); a test case group's question the test cases it names, else the group's."""
    named = [str(t).strip() for t in named or []]
    if unit == "code" or any(t.lower() == ALL for t in named):
        return [ALL]
    ids = sorted({t for t in named if t in known})
    if unit == "top":
        return [TOP, *ids]
    return ids or sorted(group) or [ALL]


def legacy_concerns(unit: str | None, question: str, known: set[str], req_tcs: dict[str, list[str]] | None = None) -> list[str]:
    """A question asked before Q3TUI recorded what it concerns: tb_top's stage → tb_top; else the test cases its text names, else the test
    cases of the requirements its text names (`req_tcs`: REQ id → the test cases checking it), else all."""
    if unit == "top":
        return [TOP]
    if unit == "":
        return [ALL]
    ids = sorted(set(_TC_ID.findall(question or "")) & known)
    if not ids and req_tcs:
        ids = sorted({t for r in _REQ_ID.findall(question or "") for t in req_tcs.get(r, [])})
    return ids or [ALL]


# -- records of an older Q3TUI -----------------------------------------------------------------------------------------------------

def legacy_tc_hash(c: dict, reqs: dict[str, str], params: dict[str, str], answers: dict[str, str]) -> str:
    return sha256_json({"tc": c, "reqs": {r: reqs.get(r, "") for r in c["req_ids"]}, "params": params, "answers": answers})


def legacy_top_hash(top: str | None, params: dict[str, str], answers: dict[str, str], spec: list[str]) -> str:
    return sha256_json({"top": top, "params": params, "answers": answers, "spec": spec})


def answer_history(answers: dict[str, str], given_at: dict[str, str]) -> list[dict[str, str]]:
    """The answers as they were at each earlier time, newest first (all of them, then without the last one given, …, none): what a record of
    an older Q3TUI may have been written with. An answer with no time on record counts as the oldest."""
    order = sorted(answers, key=lambda q: given_at.get(q) or "")
    return [{q: answers[q] for q in order[:n]} for n in range(len(order), -1, -1)]
