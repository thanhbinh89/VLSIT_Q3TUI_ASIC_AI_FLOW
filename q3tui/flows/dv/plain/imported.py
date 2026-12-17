"""A plain testbench imported from another Q3TUI project (`q3tui import … --kind tb`, docs/spec/dv-flow.md "Importing a testbench"): code only.

What comes along (`bring`, at the import; `plan` of the import record `.q3tui/imports/tb.json`): the test plan of the project the testbench was made in, and, as
far as that project has them, the texts of the requirements it was made for, the DUT top, the parameters and the spec sections its tb_top.sv was built from.
`testplan` and `tb` go on from there as if they had written the testbench: what each file was built from there is the record the usual comparison starts with
(`inputs.py`), so only what this project's spec changes, or does not cover yet, goes to the LLM.

REQ ids are a project's own: `parse` numbers the requirements as it finds them, also when it reads the same spec again, so the same id in two projects is not
the same requirement by itself. `match` compares their texts; the REQ map of the import (`--req-map`) says what no comparison can.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from q3tui.core.config import CONFIG_FILENAME
from q3tui.core.project import SPEC_CONTROL_FILES, SPEC_DOC_EXTS, Project, sha256_file
from q3tui.flows.dv.plain import inputs as tb_in
from q3tui.flows.dv.plain.plan import TbCase, TbExcluded

PLAN, SPEC = "test_plan.json", "structured_spec.json"
_FIRST = re.compile(r"^//\s*(TC-\d+)\b[^|]*\|(.*)$")  # `// TC-001 | REQ-001, REQ-003`: the first line of a test case file
_REQ = re.compile(r"\bREQ-[A-Za-z0-9_-]*\d")
_CASE_FILE = re.compile(r"tc_\d+_\w+\.sv")


def few(items, n: int = 8) -> str:
    items = list(items)
    return ", ".join(items[:n]) + (f" (+{len(items) - n} more)" if len(items) > n else "")


def shown(path: Path, root: Path) -> str:
    """A path for a message: relative to the project when that is the shorter way to say it."""
    rel = os.path.relpath(path, root)
    return rel if len(rel) < len(str(path)) else str(path)


# -- at the import ------------------------------------------------------------------------------------------------------------------


def testbench_root(files: list[Path]) -> tuple[Path | None, str]:
    """(the folder of the plain testbench among the files, "") or (None, why there is none): the folder of its tb_top.sv, with the test cases
    (`tests/tc_<nnn>_<name>.sv`) or the test includes the flow writes next to it. A testbench of another kind is not one to adopt."""
    roots = [f.parent for f in files if f.name == "tb_top.sv" and (
        "tb_tests.svh" in f.read_text(errors="replace") or any(_CASE_FILE.fullmatch(g.name) for g in files if g.parent == f.parent / "tests"))]
    if len(roots) > 1:
        return None, f"more than one testbench ({few(map(str, roots), 3)}): import the folder of one"
    return (roots[0], "") if roots else (None, "not a plain testbench of Q3TUI (a folder with tb_top.sv and its test cases, tests/tc_<nnn>_<name>.sv)")


def source_project(folder: Path, project: Project, tb_dir: Path) -> Path | None:
    """The Q3TUI project the testbench folder belongs to: the nearest folder above with a q3tui.yaml or a test plan in schemas/. The importing project itself
    only for its own testbench folder (a reference folder inside it that is no project has none)."""
    own = project.root.resolve()
    folder = folder.resolve()
    for d in (folder, *folder.parents):
        if d == own:
            return d if folder == tb_dir.resolve() else None
        if (d / CONFIG_FILENAME).is_file() or (d / "schemas" / PLAN).is_file():
            return d
    return None


def _folders(root: Path) -> dict[str, str]:
    """That project's folder names (`project:` of its q3tui.yaml), the defaults for what it does not say."""
    import yaml

    names = {"schemas_dir": "schemas", "spec_dir": "spec"}
    try:
        mine = (yaml.safe_load((root / CONFIG_FILENAME).read_text()) or {}).get("project") or {}
        names.update({k: str(mine[k]) for k in names if mine.get(k)})
    except (OSError, AttributeError, TypeError, yaml.YAMLError):  # (no config file, or one this Q3TUI cannot read)
        pass
    return names


def _json(file: Path):
    try:
        return json.loads(file.read_text())
    except (OSError, ValueError) as exc:
        raise ValueError(f"{file}: not JSON ({exc})") from exc


def read_plan(file: Path) -> dict:
    """{test_cases, excluded, params} of a `test_plan.json`; ValueError when it is none."""
    data = _json(file)
    if not isinstance(data, dict) or not isinstance(data.get("test_cases"), list):
        raise ValueError(f"{file}: not a test plan (schemas/{PLAN} of a plain testbench)")
    if not data["test_cases"]:
        raise ValueError(f"{file}: a test plan with no test cases")
    try:
        cases = [TbCase.model_validate(c).model_dump() for c in data["test_cases"]]
        excluded = [TbExcluded.model_validate(e).model_dump() for e in data.get("excluded") or []]
    except ValidationError as exc:
        e = exc.errors()[0]
        raise ValueError(f"{file}: not a test plan ({'.'.join(map(str, e['loc']))}: {e['msg']})") from exc
    params = data.get("params")
    return {"test_cases": cases, "excluded": excluded, "params": {k: str(v) for k, v in params.items()} if isinstance(params, dict) else None}


def read_req_map(file: Path) -> dict[str, str]:
    data = _json(file)
    if not isinstance(data, dict) or not data or not all(isinstance(v, str) and v for v in data.values()):
        raise ValueError(f"{file}: not a REQ map ({{\"its REQ id\": \"this project's REQ id\", …}})")
    return data


def _requirements(file: Path) -> tuple[dict[str, str] | None, str | None]:
    """(REQ id → text, the DUT top) of a structured_spec.json; (None, None): there is none to read."""
    try:
        data = json.loads(file.read_text())
        return {r["req_id"]: r.get("text", "") for r in data["requirements"] if r.get("req_id")}, (data.get("metadata") or {}).get("top_module")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, None


def documents(files: list[Path], rel) -> list[tuple[str, str]]:
    """Spec documents as `inputs.top_sections` takes them: (name, text), one that is not text as a whole by its hash."""
    return [(rel(d), d.read_text(errors="replace") if d.suffix in (".md", ".txt") else sha256_file(d)) for d in files]


def bring(project: Project, tb_dir: Path, folder: Path, options: dict, patterns) -> tuple[dict, list[str]]:
    """(the import record's `project` and `plan`, the summary's lines) for a testbench folder. `options`: `plan` (a test plan file instead of the
    project's), `req_map` (a file). ValueError: a file that is not what it should be."""
    root = source_project(folder, project, tb_dir)
    names = _folders(root) if root else {}
    given = options.get("plan")
    req_map = read_req_map(Path(options["req_map"])) if options.get("req_map") else {}
    file = Path(given) if given else root / names["schemas_dir"] / PLAN if root else None
    if file is None or not file.is_file():
        if req_map:
            raise ValueError("a REQ map goes with a test plan, and no test plan was found: give it with --plan")
        return {"project": str(root) if root else None, "plan": None}, [
            "no test plan came with it (schemas/test_plan.json of its project): the testplan step plans the tests anew, and a test case file the new plan does "
            "not name is removed (backed up) — import it again with --plan FILE"]
    plan = read_plan(file)
    reqs, top = _requirements(file.parent / SPEC)
    if reqs is None and root:
        reqs, top = _requirements(root / names["schemas_dir"] / SPEC)
    sections = None
    if root and (root / names["spec_dir"]).is_dir():
        docs = sorted(p for p in (root / names["spec_dir"]).iterdir() if p.is_file() and p.suffix.lower() in SPEC_DOC_EXTS and p.name not in SPEC_CONTROL_FILES)
        sections = tb_in.top_sections(documents(docs, lambda d: os.path.relpath(d, root)), patterns) if docs else None
    plan.update(file=str(file), requirements=reqs, top=top, sections=sections, req_map=req_map)
    plan["id"] = tb_in.short({k: plan[k] for k in ("test_cases", "excluded", "requirements", "req_map")})  # (what `testplan` takes once)
    n, x = len(plan["test_cases"]), len(plan["excluded"])
    notes = [f"test plan {shown(file, project.root)} ({n} test case{'s' if n != 1 else ''}{f', {x} requirement(s) left out of simulation' if x else ''}): "
             "the testplan step starts from it"]
    mine, _ = _requirements(project.schemas_dir / SPEC)
    if mine is not None:
        notes += comparison(view(plan, mine))
    elif reqs is not None:
        notes.append("this project has no requirements yet, and the parse step numbers them anew, also from the same spec: to keep the REQ ids copy "
                     f"{shown(file.parent / SPEC, project.root)} to {project.rel(project.schemas_dir)}/ before its first run, or give --req-map")
    return {"project": str(root) if root else None, "plan": plan}, notes


# -- in this project -------------------------------------------------------------------------------------------------------------------


def plan_of(record: dict | None) -> dict | None:
    """The test plan an import brought (None: no import, or one without a plan)."""
    return (record or {}).get("plan") or None


def match(theirs: dict[str, str] | None, ours: dict[str, str], given: dict[str, str], used: list[str]) -> tuple[dict[str, str | None], list[str]]:
    """({their REQ id: ours, None: no requirement here}, our ids whose text was another there). The REQ map (`given`) decides for the ids it names,
    whatever the wording. Else the texts do (normalised): the same id with the same text, then the same text under another id (a spec parsed again
    numbers its requirements anew); what is left keeps its id, with another text, when no other requirement of theirs is that one. Without their
    texts (`theirs` None) an id is the one it is here; one their own requirements do not have is none here."""
    ids: dict[str, str | None] = {r: (given[r] if given[r] in ours else None) for r in used if r in given}
    taken = {r for r in ids.values() if r}
    left = [r for r in used if r not in ids]
    norm = tb_in.norm_text
    if theirs is not None:
        for r in left:
            if r in ours and r not in taken and r in theirs and norm(theirs[r]) == norm(ours[r]):
                ids[r] = r
                taken.add(r)
        by_text: dict[str, str] = {}
        for o, text in ours.items():
            if o not in taken:
                by_text.setdefault(norm(text), o)
        for r in left:
            o = by_text.get(norm(theirs[r])) if r not in ids and theirs.get(r) else None
            if o and o not in taken:
                ids[r] = o
                taken.add(o)
    changed = []
    for r in left:
        if r not in ids:
            ids[r] = r if r in ours and r not in taken and (theirs is None or r in theirs) else None
            if ids[r] and theirs is not None:
                changed.append(r)
    return ids, changed


@dataclass
class View:
    """An imported test plan in this project's requirement ids."""

    cases: list[dict]  # the test cases: ids, names and descriptions as they were, the REQ ids this project's (the others dropped)
    excluded: list[dict]
    first: dict[str, list[str]]  # TC id -> the REQ ids of its plan entry there: those of its file's first line
    ids: dict[str, str | None]  # its REQ ids -> this project's (None: no requirement here)
    texts: dict[str, str]  # this project's REQ id -> its text there, for the ones compared by their text
    changed: list[str]  # this project's REQ ids the plan names that have another text here
    compared: bool  # (the texts of its requirements came along)
    notes: dict[str, str] = field(default_factory=dict)  # TC id -> what is different about its requirements here


def view(plan: dict, reqs: dict[str, str]) -> View:
    """The imported plan for a project with these requirements (id → text)."""
    theirs, given = plan.get("requirements"), plan.get("req_map") or {}
    used = list(dict.fromkeys([r for c in plan["test_cases"] for r in c["req_ids"]] + [e["req_id"] for e in plan["excluded"]]))
    ids, changed = match(theirs, reqs, given, list(dict.fromkeys([*used, *(theirs or {})])))
    cases, notes = [], {}
    for c in plan["test_cases"]:
        mine = list(dict.fromkeys(ids[r] for r in c["req_ids"] if ids[r]))
        gone = [r for r in c["req_ids"] if not ids[r]]
        other = [r for r in mine if r in changed]
        cases.append({**c, "req_ids": mine})
        if gone or other:
            notes[c["tc_id"]] = "; ".join(([f"{', '.join(gone)}: no requirement here, dropped"] if gone else [])
                                          + ([f"{', '.join(other)}: another text here"] if other else []))
    excluded = [{**e, "req_id": ids[e["req_id"]]} for e in plan["excluded"] if ids[e["req_id"]] and ids[e["req_id"]] not in changed]
    return View(cases, excluded, {c["tc_id"]: list(c["req_ids"]) for c in plan["test_cases"]}, {r: ids[r] for r in used},
                {o: theirs[r] for r, o in ids.items() if o and r not in given and r in (theirs or {})},
                [ids[r] for r in used if ids[r] in changed], theirs is not None, notes)


def comparison(v: View) -> list[str]:
    """How the requirements the imported plan names compare with this project's, in lines (the import's summary, the testplan step's log)."""
    moved = [f"{r} → {o}" for r, o in v.ids.items() if o and o != r]
    other = [o for o in v.ids.values() if o in v.changed]
    gone = [r for r, o in v.ids.items() if not o]
    parts = ([f"under another id here: {few(moved)}"] if moved else []) + ([f"another text here: {few(other)}"] if other else []) \
        + ([f"no requirement here: {few(gone)}"] if gone else [])
    out = [f"requirements the plan names: {len(v.ids)}" + ("; " + "; ".join(parts) if parts else ", the same here" if v.compared else "")]
    if not v.compared:
        out.append("their texts cannot be compared with this project's (no structured_spec.json with the plan): the REQ ids are taken as they are — check that "
                   "they mean the same here")
    elif len(other) + len(gone) > len(v.ids) / 2:
        out.append("most of them are other requirements here: when they are the same ones, numbered or worded anew, import again with --req-map, or this plan and "
                   "its test cases are made again")
    return out


# -- the files ---------------------------------------------------------------------------------------------------------------------------


def first_line_ids(text: str) -> list[str] | None:
    """The REQ ids of a test case file's first line (`// TC-001 | REQ-001, REQ-003`); None: it has another first line."""
    m = _FIRST.match(text.split("\n", 1)[0].rstrip())
    return _REQ.findall(m.group(2)) if m else None


def with_first_line(text: str, ids: dict[str, str | None]) -> str:
    """The file with its first line in this project's REQ ids (`ids`: the old id → the one here, None: it goes). What the line says besides stays: after a
    list of ids (`REQ-001, REQ-003 [A1]`), or about each (`REQ-001: the reset; REQ-003: wraps`: an id goes with what is said about it)."""
    line, nl, rest = text.partition("\n")
    m = _FIRST.match(line.rstrip())
    found = list(_REQ.finditer(m.group(2))) if m else []
    if not found:
        return text
    said, ends = m.group(2), [*(f.start() for f in found[1:]), len(m.group(2))]
    here = [ids.get(f.group(0), f.group(0)) for f in found]
    about = [said[f.end():end] for f, end in zip(found, ends)]
    if any(x.strip(" ,;") for x in about[:-1]) or about[-1].lstrip().startswith(":"):
        new = "".join(r + x for r, x in zip(here, about) if r).rstrip(" ,;")
    else:
        new = ", ".join(dict.fromkeys(r for r in here if r)) + about[-1]
    return f"{line[:m.start(2)]}{said[:found[0].start()]}{new}{nl}{rest}"


def made_from(plan: dict, now: dict, fixed: set[str]) -> dict:
    """What the imported tb_top.sv was built from in the project it was made in, as `inputs.top_inputs` records it, as far as it came along; what did
    not is taken as it is here. `fixed`: parameters that reach the testbench another way (a compile define): no reason to change it."""
    sections = plan.get("sections")
    params = now["params"] if plan.get("params") is None else {**plan["params"], **{k: now["params"][k] for k in fixed if k in now["params"]}}
    if sections is None:
        sections = now["sections"]
    else:  # (one document each: its file name does not matter)
        theirs, ours = ({k.split(" § ", 1)[0] for k in s} for s in (sections, now["sections"]))
        if len(theirs) == len(ours) == 1:
            doc = next(iter(ours))
            sections = {f"{doc} § {k.split(' § ', 1)[1]}": h for k, h in sections.items()}
    return {"top": plan.get("top") or now["top"], "params": params, "answers": now["answers"], "sections": sections}


def ranges(ids: list[str]) -> str:
    """Test case ids for a message: `TC-001 … TC-016, TC-018`."""
    runs: list[list[str]] = []
    for t in ids:
        n = int(t.rsplit("-", 1)[1])
        if runs and int(runs[-1][-1].rsplit("-", 1)[1]) == n - 1:
            runs[-1].append(t)
        else:
            runs.append([t])
    return ", ".join(f"{r[0]} … {r[-1]}" if len(r) > 2 else ", ".join(r) for r in runs)
