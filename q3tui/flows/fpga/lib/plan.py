"""The PPA plan: what the optimizer proposes (`schemas/ppa_plan.json`) and how a fix is handed back to the flow that owns it."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

PLAN_JSON = "ppa_plan.json"


class Fix(BaseModel):
    target: Literal["rtl", "spec"] = Field(description="rtl: change one RTL module (hand-off: change request for the RTL step); "
                                                       "spec: the target cannot be met by RTL changes alone, the requirement or the constraint has to change")
    module: str = Field("", description="target rtl: the module (file name without extension) to change; empty for spec")
    also: list[str] = Field(default_factory=list, description="target rtl: the other modules the change needs (a new port or signal on another "
                                                              "module, its connection in the parent), each by its file name; empty when it stays in `module`")
    change: str = Field(description="What to change, concretely (the structure to change and how), in one to four sentences. "
                                    "Behaviour, ports and requirements stay the same for an rtl fix.")
    why: str = Field(description="The evidence in the report: the path, the resource or the number it addresses")
    expected: str = Field("", description="The expected effect, e.g. 'removes 1-2 logic levels on the worst path'")
    risk: str = Field("", description="What could go wrong (area up, latency changes, …)")


class PpaPlan(BaseModel):
    analysis: str = Field(description="Where the target is missed and why, from the report only (2-6 sentences)")
    fixes: list[Fix] = Field(default_factory=list, description="Ordered by expected gain. Empty when nothing in the RTL or the spec can help")
    no_fix_reason: str = Field("", description="Why there is no fix, when `fixes` is empty")


def handoff_text(fix: dict, part: str, goal: str = "") -> tuple[str, str]:
    """(step of the owning flow, change-request text) for one fix of the plan."""
    why = f" Evidence: {fix['why']}." if fix.get("why") else ""
    risk = f" Watch: {fix['risk']}." if fix.get("risk") else ""
    if fix["target"] == "rtl":
        mods = modules_of(fix)
        span = (f" This change spans {', '.join(mods)}: make this module's part of it (each of them gets this request; the ports between them change "
                "as it says, the top's ports stay)." if len(mods) > 1 else "")
        return "rtl", ("".join(f"[rtl:{m}] " for m in mods) + f"PPA ({part}): {fix['change']}.{why}{risk}{span} "
                       "Keep the behaviour, the ports and every requirement tag unchanged; lint stays clean.")
    return "spec", (f"PPA ({part}): the target cannot be met by RTL changes alone. {fix['change']}.{why}"
                    f"{' Goal: ' + goal + '.' if goal else ''} Decide whether to relax or clarify the requirement / the clock target.")


def modules_of(fix: dict) -> list[str]:
    """The modules an RTL fix changes: its module, then the others it needs (FR-13 D2: one request scoped to each of them)."""
    return list(dict.fromkeys([m for m in [fix.get("module") or "", *(fix.get("also") or [])] if m]))


def owner_of(entry: dict) -> str:
    """The child project a registry record belongs to, as the messages name it (`../cha`)."""
    return str(entry.get("owner") or entry.get("child") or "?")


def split_fixes(fixes: list, modules: list[str], registry: dict[str, dict]) -> tuple[list[tuple[int, object]], list[str]]:
    """([(number, fix)] kept, [why dropped]) for the optimizer's proposals (R3: a child project's module is fixed in that project, so a
    fix aimed at it is dropped and reported, never handed off). The number is the fix's place in the proposal (1-based), the id's base."""
    kept, dropped = [], []
    for i, f in enumerate(fixes, 1):
        child = next((m for m in [f.module, *f.also] if m in registry), None) if f.target == "rtl" else None
        if child is not None:
            dropped.append(f"fix {i}: `{child}` is a module of the child project {owner_of(registry[child])} (read-only here)")
        elif f.target == "rtl" and f.module not in modules:
            dropped.append(f"fix {i}: unknown module '{f.module}'")
        elif f.target == "rtl" and (unknown := [m for m in f.also if m not in modules]):
            dropped.append(f"fix {i}: unknown module{'s' if len(unknown) > 1 else ''} {', '.join(repr(m) for m in unknown)} among the modules it needs")
        else:
            kept.append((i, f))
    return kept, dropped


def handoff_label(item: dict) -> tuple[str, str]:
    """(text, colour) of the hand-off column for a fix / finding: where it went, `refused → <owner>` (a child's module), or not yet."""
    sent = item.get("handed_off")
    if sent:
        return f"→ {sent['flow']}:{sent['step']}", "green"
    if item.get("refused"):
        return f"refused → {item['refused'].get('owner') or '?'}", "red"
    return "not yet", "yellow"
