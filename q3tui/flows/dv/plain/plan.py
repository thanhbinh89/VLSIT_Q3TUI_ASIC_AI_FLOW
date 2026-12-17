"""Test plan of the VLSIT testbench: models the LLM returns, normalisation and REQ coverage (code)."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable

from pydantic import BaseModel, Field

from q3tui.steps.common import Question


class TbCase(BaseModel):
    tc_id: str = Field("", description='Test case id "TC-001", "TC-002", … (keep the ids of unchanged test cases; "" for new ones)')
    name: str = Field(description="lower_snake_case name of the test, e.g. reset_boot_addr")
    description: str = Field("", description="One line: what is stimulated and what is checked")
    req_ids: list[str] = Field(default_factory=list, description="REQ ids this test case checks")
    conditional_param: str | None = Field(None, description="A top-level parameter that must be enabled for this test to apply (PR_… / PARA_…), else null")
    conditional_value: str | None = Field(None, description="The value it must have (null: any non-zero value)")


class TbExcluded(BaseModel):
    req_id: str = Field(description="A REQ id no simulation of the DUT can check")
    reason: str = Field("", description="Why (a goal, a lint / coding rule, a synthesis / SDC / timing constraint, a document, a tool flow): said once here, never asked as a question")


class TbPlan(BaseModel):
    test_cases: list[TbCase]
    excluded: list[TbExcluded] = Field(default_factory=list, description=(
        "Requirements that cannot be checked by simulating the DUT, each with its reason. They are not uncovered and are not asked about: the user reviews them with the plan"))
    questions: list[Question] = Field(default_factory=list, description=(
        "Questions found while planning (usually none): spec_gap / req_gap (the requirement is wrong or unclear), design_choice"))


class TbPlanUpdate(TbPlan):
    """The answer when there is a plan to go on from."""

    changed: list[str] = Field(description=(
        "The ids of the test cases of the plan there is that you changed or dropped on purpose (for a changed requirement, an answer, a change request); [] when "
        "there is none. Any other one keeps the entry it had, whatever you return for it"))


class TbQuestion(Question):
    tc_ids: list[str] = Field(default_factory=list, description=(
        'The test cases (TC ids) whose files must be written again once this is answered: those it applies to, of yours or others; empty: all of '
        'the test cases you were given (from tb_top\'s task: tb_top only); ["all"]: every test case of the testbench'))


class TbUnitResult(BaseModel):
    summary: str = Field("", description="What was written, briefly")
    questions: list[TbQuestion] = Field(default_factory=list, description="Questions found while writing (usually none)")


def tc_number(tc_id: str) -> int:
    m = re.search(r"(\d+)$", tc_id)
    return int(m.group(1)) if m else 0


def clean_name(name: str) -> str:
    """A test case name as its file and its task have it."""
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "test"


def normalize(cases: list[TbCase], known_reqs: set[str], previous: list[dict] | None = None, never: Iterable[str] = ()) -> tuple[list[TbCase], list[str]]:
    """Ids unique and numbered (new ones continue after the highest), names made file-safe, unknown REQ ids dropped. A test case of `previous` is known by
    its name, also when the planner numbered the plan anew; one of another name is the test case of its id when they share a requirement (it was renamed),
    else a new one. `never`: ids that are another test case's (one left out of the plan) and are not given again. Returns (the cases in the order they came,
    warnings)."""
    warnings: list[str] = []
    before = {p["tc_id"]: p for p in previous or []}
    by_name = {p["name"]: p["tc_id"] for p in previous or []}
    names = [clean_name(c.name) for c in cases]
    used: set[str] = set(never)
    top = max([tc_number(t) for t in (*(c.tc_id for c in cases), *before, *used)] + [0])
    ids = [""] * len(cases)

    def give(k: int, tid: str | None) -> None:
        if tid and not ids[k] and tid not in used:
            ids[k] = tid
            used.add(tid)

    for k, c in enumerate(cases):
        if c.tc_id in before and before[c.tc_id]["name"] == names[k]:
            give(k, c.tc_id)
    for k in range(len(cases)):
        give(k, by_name.get(names[k]))
    for k, c in enumerate(cases):
        if re.fullmatch(r"TC-\d+", c.tc_id or "") and (c.tc_id not in before or set(before[c.tc_id]["req_ids"]) & set(c.req_ids)):
            give(k, c.tc_id)
    out = []
    for k, c in enumerate(cases):
        if not ids[k]:
            top += 1
            ids[k] = f"TC-{top:03d}"
        ok = [r for r in c.req_ids if r in known_reqs]
        if len(ok) != len(c.req_ids):
            warnings.append(f"{ids[k]}: unknown requirement id(s) dropped: {', '.join(sorted(set(c.req_ids) - set(ok)))}")
        out.append(c.model_copy(update={"tc_id": ids[k], "name": names[k], "req_ids": ok}))
    return out, warnings


def named_by(changed: list[str], returned: dict[str, str], previous: list[dict]) -> tuple[set[str], list[str]]:
    """The test cases of the plan there is that the planner's `changed` means: by id, however it spells it, or by name. `returned`: the ids in the plan it
    returned → the ones here (it may have numbered the plan anew). Returns (their ids, what it names that is no test case)."""
    ids, names = {tc_number(p["tc_id"]): p["tc_id"] for p in previous}, {p["name"]: p["tc_id"] for p in previous}
    here = {tc_number(t): tid for t, tid in returned.items() if t}
    found, none = set(), []
    for x in changed:
        m = re.search(r"tc[-_ ]?0*(\d+)", x, re.I)
        means = {ids.get(int(m[1])), here.get(int(m[1]))} if m else {names.get(clean_name(x))}
        if not any(means):
            none.append(x)
        found |= means & set(ids.values())
    return found, none


def keep_entries(cases: list[dict], previous: list[dict], changed: set[str], named: Collection[str] | None = None) -> tuple[list[dict], dict[str, str]]:
    """The planner returns the whole plan for every update and words entries anew that nothing asked to change, which would write their test cases again.
    An entry with a requirement in `changed` (another text, gone, new), before or now, is the planner's. Of the others, `named` are the ones the planner says it
    changed or dropped; the rest stays as it was. None: it did not say, and an entry with the name, the requirements and the condition it had stays.
    Returns (the test cases, in the order they had, new ones last; {id: what else it said than another wording} of those that stay although the planner returned
    something else)."""
    before = {p["tc_id"]: p for p in previous}

    def differs(p: dict, c: dict | None) -> str:
        if c is None:
            return "left out"
        return ", ".join(what for what, a, b in (
            ("another name", p["name"], c["name"]), ("other requirements", sorted(p["req_ids"]), sorted(c["req_ids"])),
            ("another condition", (p["conditional_param"], p["conditional_value"]), (c["conditional_param"], c["conditional_value"]))) if a != b)

    def stays(p: dict, c: dict | None) -> bool:
        if changed & {*p["req_ids"], *(c["req_ids"] if c else [])}:
            return False
        return not differs(p, c) if named is None else p["tc_id"] not in named

    out, other = [], {}
    for c in cases:
        p = before.get(c["tc_id"])
        if p is not None and stays(p, c):
            if differs(p, c) or p["description"] != c["description"]:
                other[p["tc_id"]] = differs(p, c)
            c = p
        out.append(c)
    if left := [p for t, p in before.items() if t not in {c["tc_id"] for c in cases} and stays(p, None)]:
        other.update({p["tc_id"]: differs(p, None) for p in left})
        out += left
    order = {t: i for i, t in enumerate(before)}
    return sorted(out, key=lambda c: order.get(c["tc_id"], len(order))), other


def applies(c: TbCase | dict, params: dict[str, str]) -> bool:
    """A conditional test case applies when its parameter has the value (any non-zero value when none is named)."""
    param = c["conditional_param"] if isinstance(c, dict) else c.conditional_param
    value = c.get("conditional_value") if isinstance(c, dict) else c.conditional_value
    if not param:
        return True
    have = params.get(param)
    if have is None:
        return True  # an unknown parameter cannot switch a test off
    if value is not None:
        return _norm(have) == _norm(value)
    return _norm(have) not in ("0", "", "false", "1'b0", "0'b0")


def _norm(v: str) -> str:
    v = str(v).strip().lower().replace("_", "")
    m = re.fullmatch(r"\d*'[bdho]?0+", v)
    return "0" if m else v


def file_name(c: TbCase | dict) -> str:
    tid = c["tc_id"] if isinstance(c, dict) else c.tc_id
    name = c["name"] if isinstance(c, dict) else c.name
    return f"tc_{tc_number(tid):03d}_{name}.sv"


def task_name(c: TbCase | dict) -> str:
    tid = c["tc_id"] if isinstance(c, dict) else c.tc_id
    name = c["name"] if isinstance(c, dict) else c.name
    return f"tc_{tc_number(tid):03d}_{name}"


def required_reqs(spec: dict) -> dict[str, str]:
    """Requirements a simulation test case is expected to check (static / assumption requirements are SVA-only)."""
    return {r["req_id"]: r.get("text", "") for r in spec.get("requirements", [])
            if r.get("req_id") and r.get("sva_hint") not in ("static", "assume")}


def normalize_excluded(excluded: list[TbExcluded], known_reqs: set[str], covered: set[str]) -> tuple[list[dict], list[str]]:
    """The requirements the planner left out of simulation, as {req_id, reason}: one entry per REQ, unknown ids dropped, and one a test case covers is not excluded."""
    out: dict[str, dict] = {}
    warnings: list[str] = []
    for e in excluded:
        if e.req_id not in known_reqs:
            warnings.append(f"{e.req_id}: unknown requirement id dropped from the requirements left out of simulation")
        elif e.req_id in covered:
            warnings.append(f"{e.req_id}: a test case checks it, so it is not left out of simulation")
        else:
            out[e.req_id] = {"req_id": e.req_id, "reason": e.reason.strip()}
    return list(out.values()), warnings


def coverage(selected: list[TbCase | dict], spec: dict, excluded: set[str] | None = None) -> dict:
    """REQ coverage of the selected test cases. `excluded`: the requirements the planner decided no simulation can check (with a reason): not uncovered."""
    excluded = excluded or set()
    need = {r: t for r, t in required_reqs(spec).items() if r not in excluded}
    covered = sorted({r for c in selected for r in (c["req_ids"] if isinstance(c, dict) else c.req_ids) if r in need})
    uncovered = sorted(set(need) - set(covered))
    return {"total_req_ids": len(need), "covered_req_ids": covered, "uncovered_req_ids": uncovered, "excluded_req_ids": sorted(excluded & set(required_reqs(spec))),
            "coverage_pct": round(100.0 * len(covered) / len(need), 1) if need else 100.0}
