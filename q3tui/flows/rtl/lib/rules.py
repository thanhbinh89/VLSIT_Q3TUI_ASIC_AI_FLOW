"""The rule stack of the RTL flow: your `config/rtl_rules.md` in front of Q3TUI's default rules (docs/spec/rtl-flow.md "Rules").

Both are markdown. The first file wins where rules conflict (the generator's prompt says so), so yours override the default ones.
The same stack goes to the RTL generator and to the style checker."""

from __future__ import annotations

from pathlib import Path  # noqa: F401

USER_RULES = "rtl_rules.md"  # in the project's config folder; a project path wins over a shipped file of the same name


def user_file(project) -> Path:
    return project.config_dir / USER_RULES


def stack(project, defaults: list[str]) -> list[str]:
    """Rule file names, first wins: the project's `config/rtl_rules.md` (when it exists; as a project-relative path), then
    `defaults` (`options.rules`)."""
    mine = [project.rel(user_file(project))] if project is not None and user_file(project).is_file() else []
    return [*mine, *[d for d in defaults if d not in mine]]


DEFAULT = "rtl_rule_default.md"  # the rtl step's own default (`rtl/md/skill.md` options.rules)


def owner_rules(project, flow_ref: str = "rtl") -> tuple[list[str], dict]:
    """(rule file names, first wins; the naming overrides) the RTL is written by: the `rules` / `naming` options of the `rtl` step of the flow
    that owns it (`flow_ref`, with `pipeline.step_options.rtl` on top), your `config/rtl_rules.md` in front — for the stages of other flows that
    propose RTL changes (FR-13 D1: the fpga flow's ppa_optimize, the dv flow's simulation triage)."""
    opts: dict = {}
    try:
        from q3tui import flows

        spec = flows.load_flow(flow_ref, project.root).spec("rtl")
        opts = dict(spec.options) if spec is not None else {}
    except Exception:  # noqa: BLE001 — a flow that cannot be read: the defaults
        opts = {}
    opts.update(project.cfg.pipeline.step_options.get("rtl") or {})
    return stack(project, list(opts.get("rules") or [DEFAULT])), dict(opts.get("naming") or {})


def files(project, names: list[str]) -> list[Path]:
    """The rule files on disk, first wins: a project path, else the shipped file of that name (as the rtl step reads them)."""
    from q3tui.flows.spec.lib.base import rule_dirs

    out = []
    for n in names:
        for cand in [project.root / n, *[d / n for d in rule_dirs()]]:
            if cand.is_file():
                out.append(cand)
                break
    return out
