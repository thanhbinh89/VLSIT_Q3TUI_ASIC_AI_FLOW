"""A plain testbench imported from another Q3TUI project (`q3tui import … --kind tb`, docs/spec/dv-flow.md "Importing a testbench"): code only.

What comes along (`bring`, at the import; `plan` of the import record `.q3tui/imports/tb.json`): the test plan of the project the testbench was made in, and, as
far as that project has them, the texts of the requirements it was made for, the DUT top, the parameters and the spec sections its tb_top.sv was built from, and
what its `tb` step last built each file from (`_built`: a file that project had not brought up to date is out of date here too).
`testplan` and `tb` go on from there as if they had written the testbench: what each file was built from there is the record the usual comparison starts with
(`inputs.py`), so only what this project's spec changes, or does not cover yet, goes to the LLM.

A project's own testbench, imported in place, is taken as it lies there: its files are right for the test plan, the requirements and the answers on file, but for the ones
this project's records are about (`PlainTb.on_import`), which say what still waits.

REQ ids are a project's own: `parse` numbers the requirements as it finds them, also when it reads the same spec again, so the same id in two projects is not
the same requirement by itself. `match` compares their texts; the REQ map of the import (`--req-map`) says what no comparison can.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from pydantic import ValidationError

from q3tui.core.config import CONFIG_FILENAME
from q3tui.core.project import SPEC_CONTROL_FILES, SPEC_DOC_EXTS, Project, read_json, sha256_file
from q3tui.flows.dv.plain import inputs as tb_in
from q3tui.flows.dv.plain.plan import TbCase, TbExcluded, clean_name
from q3tui.steps.common import load_answers

PLAN, SPEC = "test_plan.json", "structured_spec.json"
_FIRST = re.compile(r"^//\s*(TC-\d+)\b[^|]*\|(.*)$")  # `// TC-001 | REQ-001, REQ-003`: the first line of a test case file
_REQ = re.compile(r"\bREQ-[A-Za-z0-9_-]*\d")
_CASE_FILE = re.compile(r"tc_\d+_\w+\.sv")
_TC = re.compile(r"TC-\d+")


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
        "tb_tests.svh" in f.read_text(errors="replace") or any(is_case(g.name) for g in files if g.parent == f.parent / "tests"))]
    if len(roots) > 1:
        return None, f"more than one testbench ({few(map(str, roots), 3)}): import the folder of one"
    return (roots[0], "") if roots else (None, "not a plain testbench of Q3TUI (a folder with tb_top.sv and its test cases, tests/tc_<nnn>_<name>.sv)")


def is_case(name: str) -> bool:
    return _CASE_FILE.fullmatch(name) is not None


def check_text(files: list[Path]) -> None:
    """ValueError naming the files the steps read (tb_top.sv, the test cases) that are no UTF-8 text."""
    bad = []
    for f in (f for f in files if f.name == "tb_top.sv" or is_case(f.name)):
        try:
            f.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            bad.append(f.name)
    if bad:
        raise ValueError(f"{few(bad)}: not UTF-8 text — convert it, then import again")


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


def around(folder: Path) -> Path:
    """Where the rest of a testbench's project most likely is when nothing marks it: above `src/tb`, else the folder it lies in (its RTL is next to it)."""
    return folder.parent.parent if folder.parent.name == "src" else folder.parent


def _settings(root: Path) -> tuple[dict[str, str], list[str]]:
    """(that project's folder names, the spec sections its tb_top.sv is built from: `tb.top_sections`) as its q3tui.yaml has them, the defaults for what it
    does not say."""
    import yaml

    names, patterns = {"schemas_dir": "schemas", "spec_dir": "spec", "state_dir": ".q3tui"}, list(tb_in.TOP_SECTIONS)
    try:
        cfg = yaml.safe_load((root / CONFIG_FILENAME).read_text()) or {}
        mine = cfg.get("project") or {}
        names.update({k: str(mine[k]) for k in names if mine.get(k)})
        patterns = list((cfg.get("tb") or {}).get("top_sections") or patterns)
    except (OSError, AttributeError, TypeError, yaml.YAMLError):  # (no config file, or one this Q3TUI cannot read)
        pass
    return names, patterns


def _json(file: Path):
    try:
        return json.loads(file.read_text())
    except (OSError, ValueError) as exc:
        raise ValueError(f"{file}: not JSON ({exc})") from exc


def read_plan(file: Path) -> dict:
    """{test_cases, excluded, params, origin: where its test cases came from in its project (`PlainPlan._origin`)} of a `test_plan.json`; ValueError when it is none."""
    data = _json(file)
    if not isinstance(data, dict) or not isinstance(data.get("test_cases"), list):
        raise ValueError(f"{file}: not a test plan (schemas/{PLAN} of a plain testbench)")
    if not data["test_cases"]:
        raise ValueError(f"{file}: a test plan with no test cases")
    try:
        cases = [{**(m := TbCase.model_validate(c).model_dump()), "name": clean_name(m["name"])} for c in data["test_cases"]]
        excluded = [TbExcluded.model_validate(e).model_dump() for e in data.get("excluded") or []]
    except ValidationError as exc:
        e = exc.errors()[0]
        raise ValueError(f"{file}: not a test plan ({'.'.join(map(str, e['loc']))}: {e['msg']})") from exc
    if odd := [c["tc_id"] for c in cases if c["tc_id"] and not _TC.fullmatch(c["tc_id"])]:
        raise ValueError(f"{file}: not a test plan (the test case id {odd[0]} is no TC-<number>)")
    params = data.get("params")
    origin = data.get("import")
    return {"test_cases": cases, "excluded": excluded, "params": {k: str(v) for k, v in params.items()} if isinstance(params, dict) else None,
            "origin": origin if isinstance(origin, dict) else {}}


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


def same_entries(a: list[dict], b: list[dict]) -> bool:
    """Two test plans with the same test cases."""
    return {c["tc_id"]: tb_in.entry_hash(c) for c in a} == {c["tc_id"]: tb_in.entry_hash(c) for c in b}


def _records(root: Path, names: dict[str, str]) -> dict:
    """What a project's steps have on record (`.q3tui/pipeline.json`); {}: nothing to read (a checkout, another kind of file)."""
    try:
        state = json.loads((root / names["state_dir"] / "pipeline.json").read_text())
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _planned_for(state: dict, cases: list[dict]) -> dict[str, str] | None:
    """The texts of the requirements a plan was made for, by the records of its project (its requirements may have changed since); None: they do not say, or
    are about another plan."""
    try:
        plan = state["step_meta"]["testplan"]["plan"]
        return {r: v[2] or "" for r, v in plan["snapshot"]["reqs"].items()} if same_entries(plan["cases"], cases) else None
    except (KeyError, TypeError, IndexError, AttributeError):
        return None


def _built(state: dict, schemas: Path, cases: list[dict]) -> tuple[dict, dict]:
    """What the source project's `tb` step last built its files from, as far as it says: ({TC id: {stale: written for another plan entry than the one it has now,
    reqs: the hashes of its requirements' texts}}, {top, params, sections} of tb_top.sv). Its own records when they are there and fit an entry (the
    ones of another version of Q3TUI may be made another way: nothing is known from them). Else the plan the testbench was last built with
    (selected_testplan.json next to the plan)."""
    try:
        meta = state["step_meta"]["tb"]
        entries = {c["tc_id"]: tb_in.entry_hash(c) for c in cases}
        tcs = {t: {"stale": entries[t] != r["plan"], "reqs": dict(r["reqs"])} for t, r in meta["tc_inputs"].items() if t in entries}
        if not all(r["stale"] for r in tcs.values()):
            return tcs, {k: v for k, v in (meta.get("top_inputs") or {}).items() if k in ("top", "params", "sections")}
    except (KeyError, TypeError, ValueError, AttributeError):
        pass

    return {c["tc_id"]: {"stale": True, "reqs": {}} for c in cases if built_for(schemas, c) is False}, {}


def built_for(schemas: Path, c: dict) -> bool | None:
    """Was the testbench last built with this plan entry (selected_testplan.json of its `tb` step, next to the plan)? None: it does not say."""
    def entry(c: dict) -> tuple:
        return c["name"], tb_in.norm_text(c.get("description")), sorted(c.get("req_ids") or []), c.get("conditional_param")

    try:
        last = next((e for e in json.loads((schemas / "selected_testplan.json").read_text())["test_cases"] if e["tc_id"] == c["tc_id"] and e.get("selected")), None)
        return None if last is None else entry(last) == entry(c)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def behind(plan: dict) -> list[str]:
    """The test cases whose files the source project had not written again for the plan and the requirements it has now."""
    texts = plan.get("requirements") or {}
    return [t for t, b in plan["built"].items() if b["stale"] or any(h != tb_in.short(tb_in.norm_text(texts[r])) for r, h in b["reqs"].items() if r in texts)]


def _waiting(state: dict, schemas: Path) -> list[str]:
    """The answers and change requests the source project's `tb` step has not taken yet: in no file that comes from there."""
    try:
        meta = state["step_meta"]["tb"]
        scopes = {**{q["id"]: q.get("concerns") for q in read_json(schemas / "questions" / "tb.json", default=[]) or []}, **(meta.get("q_scope") or {})}
        units = {**{t: r["answers"] for t, r in meta["tc_inputs"].items()}, tb_in.TOP: meta["top_inputs"]["answers"]}
        out = []
        for q, a in load_answers(schemas / "questions" / "tb.answers.json").items():
            if any(tb_in.concerned(scopes.get(q), u) and had.get(q) != tb_in.short(tb_in.norm_text(a)) for u, had in units.items()):
                out.append(f"answer {q}")
        return out + [f"the change request “{' '.join(str(f).split())[:80]}”" for f in (state.get("feedback") or {}).get("tb") or []]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []


def bring(project: Project, tb_dir: Path, folder: Path, options: dict, patterns) -> tuple[dict, list[str]]:
    """(the import record's `project`, `own` and `plan`, the summary's lines) for a testbench folder. `options`: `plan` (a test plan file instead of
    the project's), `req_map` (a file). ValueError: a file that is not what it should be."""
    root = source_project(folder, project, tb_dir)
    names, theirs = _settings(root) if root else ({}, [])
    own = root is not None and root == project.root.resolve()
    more = {"project": project.ref(root or around(folder)), "own": own}
    given = options.get("plan")
    req_map = read_req_map(Path(options["req_map"])) if options.get("req_map") else {}
    file = Path(given) if given else root / names["schemas_dir"] / PLAN if root else None
    if file is None or not file.is_file():
        if req_map:
            raise ValueError("a REQ map goes with a test plan, and no test plan was found: give it with --plan")
        return {**more, "plan": None}, [
            "no test plan came with it (schemas/test_plan.json of its project): the test plan of this project stays (made anew when there is none), and a test case "
            "file it does not name is removed (backed up) — import it again with --plan FILE"]
    plan = read_plan(file)
    reqs, top = _requirements(file.parent / SPEC)
    if reqs is None and root:
        reqs, top = _requirements(root / names["schemas_dir"] / SPEC)
    state = _records(root, names) if root and not own else {}  # (its own: see `PlainTb.on_import`)
    reqs = _planned_for(state, plan["test_cases"]) or reqs
    sections = None
    if root and (root / names["spec_dir"]).is_dir():
        docs = sorted(p for p in (root / names["spec_dir"]).iterdir() if p.is_file() and p.suffix.lower() in SPEC_DOC_EXTS and p.name not in SPEC_CONTROL_FILES)
        sections = tb_in.top_sections(documents(docs, lambda d: os.path.relpath(d, root)), patterns) if docs else None
    plan.update(file=project.ref(file), requirements=reqs, top=top, sections=sections, req_map=req_map)
    plan["built"], tb_top = _built(state, file.parent, plan["test_cases"])
    if theirs != list(patterns):  # (it builds its tb_top.sv from other sections than this project would)
        tb_top.pop("sections", None)
    plan.update(tb_top)
    plan["id"] = uuid4().hex[:16]  # (each import is one for `testplan` to look at: `PlainPlan._imported`)
    n, x = len(plan["test_cases"]), len(plan["excluded"])
    notes = [f"test plan {shown(file, project.root)} ({n} test case{'s' if n != 1 else ''}{f', {x} requirement(s) left out of simulation' if x else ''}): "
             "the testplan step starts from it"]
    if late := behind(plan):
        notes.append(f"not up to date in its own project, written again here: {few(late)} — or bring that project up to date first (its tb step), then import again")
    if waits := _waiting(state, root / names["schemas_dir"]) if state else []:
        notes.append(f"waits for the next run of its tb step, so it is not in these files: {few(waits, 4)} — run it there first, then import again, to have it")
    mine, _ = _requirements(project.schemas_dir / SPEC)
    # (the texts here that “the same requirement” is said of when the two are not compared: by the REQ map, or by the id alone)
    plan["here"] = mine if mine and (req_map or reqs is None) else {}
    if mine is not None:
        notes += comparison(view(plan, mine))
    elif reqs is not None:
        notes.append("this project has no requirements yet, and the parse step numbers them anew, also from the same spec: to keep the REQ ids copy "
                     f"{shown(file.parent / SPEC, project.root)} to {project.rel(project.schemas_dir)}/ before its first run, or give --req-map")
    return {**more, "plan": plan}, notes


# -- in this project -------------------------------------------------------------------------------------------------------------------


def plan_of(record: dict | None) -> dict | None:
    """The test plan an import brought (None: no import, or one without a plan)."""
    return (record or {}).get("plan") or None


def match(theirs: dict[str, str] | None, ours: dict[str, str], given: dict[str, str], used: list[str]) -> tuple[dict[str, str | None], list[str]]:
    """({their REQ id: ours, None: no requirement here}, our ids whose text was another there). The REQ map (`given`) decides for the ids it names,
    whatever the wording. Else the texts do (normalised): the same id with the same text, then the same text under another id (a spec parsed again
    numbers its requirements anew), each its own when several have one text and there are as many; two of theirs may be one here. What is left keeps its
    id, with another text, when no other requirement of theirs is that one. Without their texts (`theirs` None) an id is the one it is here; one their own
    requirements do not have is none here."""
    ids: dict[str, str | None] = {r: (given[r] if given[r] in ours else None) for r in used if r in given}
    taken = {r for r in ids.values() if r}
    left = [r for r in used if r not in ids]
    norm = tb_in.norm_text
    if theirs is not None:
        for r in left:
            if r in ours and r in theirs and norm(theirs[r]) == norm(ours[r]):
                ids[r] = r
                taken.add(r)
        by_text: dict[str, list[str]] = {}
        for o, text in ours.items():
            by_text.setdefault(norm(text), []).append(o)
        for r in left:
            same = by_text.get(norm(theirs[r]), []) if r not in ids and theirs.get(r) else []
            if same:
                ids[r] = next((o for o in same if o not in taken), same[0])
                taken.add(ids[r])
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
    texts: dict[str, str]  # this project's REQ id -> the text it has for the plan: the one there; one that was not compared: the one here at the import
    changed: list[str]  # this project's REQ ids the plan names that have another text here
    compared: bool  # (the texts of its requirements came along)
    left_out: list[dict]  # its test cases none of whose requirements is one here, as they were
    notes: dict[str, str] = field(default_factory=dict)  # TC id -> what is different about its requirements here


def view(plan: dict, reqs: dict[str, str]) -> View:
    """The imported plan for a project with these requirements (id → text)."""
    theirs, given, here = plan.get("requirements"), plan.get("req_map") or {}, plan.get("here") or {}
    used = list(dict.fromkeys([r for c in plan["test_cases"] for r in c["req_ids"]] + [e["req_id"] for e in plan["excluded"]]))
    ids, changed = match(theirs, reqs, given, list(dict.fromkeys([*used, *(theirs or {})])))
    texts = {o: theirs[r] if r not in given and r in (theirs or {}) else here[o] for r, o in ids.items() if o and (r not in given and r in (theirs or {}) or o in here)}
    changed += [o for o in texts if o not in changed and o in here and tb_in.norm_text(texts[o]) != tb_in.norm_text(reqs[o])]
    cases, notes, left_out = [], {}, []
    for c in plan["test_cases"]:
        mine = list(dict.fromkeys(ids[r] for r in c["req_ids"] if ids[r]))
        if c["req_ids"] and not mine:
            left_out.append(c)
            continue
        gone = [r for r in c["req_ids"] if not ids[r]]
        other = [r for r in mine if r in changed]
        cases.append({**c, "req_ids": mine})
        if gone or other:
            notes[c["tc_id"]] = "; ".join(([f"{', '.join(gone)}: no requirement here, dropped"] if gone else [])
                                          + ([f"{', '.join(other)}: another text here"] if other else []))
    excluded = [{**e, "req_id": ids[e["req_id"]]} for e in plan["excluded"] if ids[e["req_id"]] and ids[e["req_id"]] not in changed]
    return View(cases, excluded, {c["tc_id"]: list(c["req_ids"]) for c in plan["test_cases"]}, {r: ids[r] for r in used},
                texts,
                [ids[r] for r in used if ids[r] in changed], theirs is not None, left_out, notes)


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
    if v.left_out:
        out.append(f"left out, none of its requirements is one here: {few(c['tc_id'] for c in v.left_out)}")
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


def case_made_from(plan: dict, v: View, c: dict, now: dict, taken: dict[str, str]) -> dict:
    """What the project an imported test case was made in built it from, as `inputs.tc_inputs` records it, in this project's REQ ids: its plan entry there and the
    texts of its requirements. `taken`: the hash of a text as it was here when `testplan` took the plan, for a requirement that was not compared by its text.
    Another configuration is no reason to write a test case again (`PlainTb._adopt_cases` warns; it goes to tb_top.sv)."""
    theirs = next((e for e in plan["test_cases"] if e["tc_id"] == c["tc_id"]), None)
    mine = next((e for e in v.cases if e["tc_id"] == c["tc_id"]), None)
    if theirs is None or mine is None:  # (its plan does not name it, or none of its requirements is one here: the file is another test case's)
        return {**now, "plan": "", "reqs": {}}
    built, texts, given = (plan.get("built") or {}).get(c["tc_id"]) or {}, plan.get("requirements") or {}, plan.get("req_map") or {}
    reqs: dict[str, str] = {}
    for r in theirs["req_ids"]:
        o = v.ids[r]
        if o is None:
            continue
        there, wrote = tb_in.short(tb_in.norm_text(texts[r])) if r in texts else None, (built.get("reqs") or {}).get(r)
        if wrote and there and wrote != there:  # (written for an older text there)
            there = wrote
        elif r in given or r not in texts:
            there = tb_in.short(tb_in.norm_text(v.texts[o])) if o in v.texts else taken.get(o)
        there = there or now["reqs"].get(o)
        if o not in reqs or there != now["reqs"].get(o):  # (two of theirs that are one here: one with another text is enough)
            reqs[o] = there
    return {**now, "plan": "" if built.get("stale") else tb_in.entry_hash(mine), "reqs": reqs}


def made_from(plan: dict, now: dict) -> dict:
    """What the imported tb_top.sv was built from in the project it was made in, as `inputs.top_inputs` records it, as far as it came along; what did
    not is taken as it is here."""
    sections = plan.get("sections")
    params = now["params"] if plan.get("params") is None else plan["params"]
    if sections is None:
        sections = now["sections"]
    else:  # (a document is the one of the same file name here, whatever its folder; one document each: its name does not matter either)
        theirs, ours = ({k.split(" § ", 1)[0] for k in s} for s in (sections, now["sections"]))
        here = {Path(d).name: d for d in ours}
        docs = {d: next(iter(ours)) if len(theirs) == len(ours) == 1 else here.get(Path(d).name, d) for d in theirs}
        sections = {f"{docs[doc]} § {heading}": h for (doc, heading), h in ((k.split(" § ", 1), h) for k, h in sections.items())}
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
