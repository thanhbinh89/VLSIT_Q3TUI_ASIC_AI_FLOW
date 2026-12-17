"""Task input of the plain testbench stages (adapted from md/tb_generator.md; Vietnamese as in the original)."""

from __future__ import annotations

from pathlib import Path

from q3tui.flows import skill_sections

# the stage system prompts are the named sections of md/prompts.md (this file only assembles the per-task input)
TEXT = skill_sections(Path(__file__).parent / "md" / "prompts.md")

PLAN_SYSTEM = TEXT["PLAN_SYSTEM"]

WRITE_SYSTEM = TEXT["WRITE_SYSTEM"]


def _params(params: dict[str, str], defines: dict[str, list[str]] | None) -> str:
    """The configuration. `defines`: the parameters that reach the testbench by a compile define (the tb option `defines`), each with its macros: what is
    written must follow them, since another value is compiled without writing anything again."""
    out = []
    for k, v in params.items():
        macros = ", ".join(f"`` `{m} ``" for m in (defines or {}).get(k, []))
        out.append(f"- {k} = {v}" + (f" (đến testbench qua compile define {macros}: lấy từ macro đó, hoặc từ tên mà tb_top gán bằng nó; "
                                     "giá trị này có thể đổi, không ghi cứng)" if macros else ""))
    return "\n".join(out) or "(không có)"


def plan_prompt(*, reqs: list[tuple[str, str, str]], params: dict[str, str], spec_files: list[str], top: str | None,
                previous: list[dict] | None, changes: list[str], answers: dict[str, str], settled: str, feedback: list[str],
                uncovered: list[str], imported: bool = False, excluded: list[dict] = (), update: bool = True, defines: dict[str, list[str]] | None = None) -> str:
    """`update`: the plan there is stays but for what the planner names as changed; else (it is made anew) it is a starting point."""
    parts = ["# Task: test plan" + (" (cập nhật)" if previous else "")]
    parts.append(f"\nSpec: {', '.join(spec_files) or 'spec/'}" + (f"\nModule top (DUT): `{top}`" if top else ""))
    parts.append("\n## Requirement\n" + "\n".join(f"- {rid} [{cat}]: {text}" for rid, cat, text in reqs))
    parts.append("\n## Tham số đã chốt (final_config.json)\n" + _params(params, defines))
    if previous:
        parts.append("\n## Test plan hiện tại (giữ nguyên id; chỉ thay đổi phần bị ảnh hưởng)\n"
                     + ("Các TC này được import từ project khác, file của chúng đã có và đã chạy: chỉ đổi TC có requirement đã thay đổi; requirement mới thì thêm TC mới, "
                        "không gắn vào TC có sẵn.\n" if imported else "")
                     + "\n".join(f"- {c['tc_id']} {c['name']} → {', '.join(c['req_ids'])}: {c.get('description', '')}{_condition(c)}" for c in previous))
        if excluded:
            parts.append("\n## Requirement đang để ngoài mô phỏng (`excluded` hiện tại; trả lại cả danh sách, trừ cái mà TC của bạn kiểm tra)\n"
                         + "\n".join(f"- {e['req_id']}: {e['reason']}" for e in excluded))
        if changes:
            parts.append("\n## Đầu vào đã thay đổi\n" + "\n".join(f"- {c}" for c in changes))
    if uncovered:
        parts.append("\n## Chưa có TC cover (thêm TC; nếu không thể kiểm tra bằng mô phỏng DUT thì đưa vào `excluded` kèm lý do — KHÔNG hỏi trong questions)\n"
                     + "\n".join(f"- {r}" for r in uncovered))
    if answers:
        parts.append("\n## Câu trả lời của người dùng\n" + "\n".join(f"- {k}: {v}" for k, v in answers.items()))
    if settled:
        parts.append(settled)
    if feedback:
        parts.append("\n## Yêu cầu thay đổi\n" + "\n".join(f"- {f}" for f in feedback))
    parts.append("\nTrả về danh sách đầy đủ `test_cases` (cả TC không đổi) và `questions`.")
    if previous and update:
        parts.append("Ghi vào `changed` id của những TC có sẵn mà bạn chủ ý sửa hoặc bỏ vì các mục trên (không có thì để danh sách rỗng); "
                     "id nào không có trong `changed` thì Q3TUI giữ nguyên mục cũ.")
    return "\n".join(parts)


def _condition(c: dict) -> str:
    if not c.get("conditional_param"):
        return ""
    value = c.get("conditional_value")
    return f" (conditional_param: {c['conditional_param']}, conditional_value: {'null' if value is None else value})"


def top_prompt(*, path: str, top: str | None, params: dict[str, str], spec_files: list[str], answers: dict[str, str],
               settled: str, feedback: list[str], problems: str, existing: bool, cases: list[dict], defines: dict[str, list[str]] | None = None) -> str:
    parts = [f"# Task: viết testbench top → `{path}`", f"\nDUT: module `{top or '(xem spec)'}`; interface (port, clock, reset, giao thức) lấy từ spec: "
             f"{', '.join(spec_files) or 'spec/'}.",
             "\n## Tham số (instantiate DUT với các giá trị này)\n" + _params(params, defines),
             "\n## Test case sẽ chạy (mỗi cái là một task `tc_<nnn>_<name>()` trong file riêng, do người khác viết; dùng tên tín hiệu/task của bạn)\n"
             + "\n".join(f"- tc_{int(c['tc_id'].split('-')[-1]):03d}_{c['name']}: {c.get('description', '')}" for c in cases),
             "\nChuẩn bị trong tb_top các tín hiệu và task trợ giúp cần cho các TC đó (ví dụ: reset_dut(), wait_cycles(n), bus read/write task) "
             "và GHI CHÚ ngắn đầu mỗi task trợ giúp (tên, tham số, hành vi) để người viết TC dùng."]
    if answers:
        parts.append("\nCâu trả lời của người dùng:\n" + "\n".join(f"- {k}: {v}" for k, v in answers.items()))
    if settled:
        parts.append(settled)
    if feedback:
        parts.append("\nYêu cầu thay đổi:\n" + "\n".join(f"- {f}" for f in feedback))
    if existing:
        parts.append(f"\n`{path}` đã tồn tại: đọc rồi chỉ sửa phần cần sửa. Các test case dùng task, function, macro và tín hiệu của nó: giữ nguyên tên và "
                     "khai báo của chúng nếu không cần đổi — test case dùng cái nào đổi khai báo sẽ được viết lại.")
    if problems:
        parts.append("\nVấn đề Q3TUI còn thấy (sửa hết):\n" + problems)
    return "\n".join(parts)


def group_prompt(*, cases: list[dict], paths: dict[str, str], reqs: dict[str, str], params: dict[str, str], spec_files: list[str],
                 top_path: str, answers: dict[str, str], settled: str, feedback: list[str], problems: str,
                 existing: set[str], reasons: dict[str, str] | None = None, defines: dict[str, list[str]] | None = None) -> str:
    """`reasons`: test cases whose file is there and may be right but for what is said here (imported, or left by a session that was stopped)."""
    parts = ["# Task: viết các test case sau (mỗi TC một file, chỉ ghi các file này)"]
    for c in cases:
        parts.append(f"\n### {c['tc_id']} {c['name']} → `{paths[c['tc_id']]}`" + (" (đã tồn tại: đọc rồi sửa)" if c["tc_id"] in existing else "")
                     + f"\n{c.get('description', '')}\nREQ: " + "; ".join(f"{r}: {reqs.get(r, '')}" for r in c["req_ids"]))
    if reasons:
        parts.append("\n## TC có sẵn file để đi tiếp (giữ mọi phần còn đúng, chỉ sửa theo lý do ghi ở đây; `imported`: file lấy từ project khác)\n"
                     + "\n".join(f"- {tc}: {why}" for tc, why in reasons.items()))
    parts.append("\n## Tham số đã chốt\n" + _params(params, defines))
    parts.append(f"\nĐọc `{top_path}` để biết tín hiệu và task trợ giúp có sẵn trong tb_top (task TC được include vào bên trong module đó). "
                 f"Spec: {', '.join(spec_files) or 'spec/'}.")
    if answers:
        parts.append("\nCâu trả lời của người dùng:\n" + "\n".join(f"- {k}: {v}" for k, v in answers.items()))
    if settled:
        parts.append(settled)
    if feedback:
        parts.append("\nYêu cầu thay đổi:\n" + "\n".join(f"- {f}" for f in feedback))
    if problems:
        parts.append("\nVấn đề Q3TUI còn thấy (kết quả công cụ là sự thật; sửa nguyên nhân):\n" + problems)
    return "\n".join(parts)


def fix_prompt(*, label: str, problems: str, files: dict[str, str]) -> str:
    """A fresh small session: the problems and the current files."""
    body = "\n\n".join(f"`{p}`:\n```systemverilog\n{t}\n```" for p, t in files.items())
    return (f"# Task: sửa testbench ({label})\nTrình biên dịch/Q3TUI báo các lỗi sau (sự thật, sửa nguyên nhân):\n{problems}\n\n"
            f"Nội dung hiện tại:\n{body}\n\nSửa bằng Edit/Write rồi trả về tóm tắt.")


def top_change_prompt(*, path: str, requests: list[str], text: str, changes: list[str] = (), spec_files: list[str] = (),
                      answers: dict[str, str] | None = None, params: dict[str, str] | None = None, defines: dict[str, list[str]] | None = None) -> str:
    """A small session on tb_top only: its change requests (`[tb:top] …`) and what changed in the inputs it is built from (spec sections, parameters,
    answers that concern it), with the current file. The test cases are rewritten only when a task, macro or signal they use changes its
    declaration, so the session keeps those unless a request needs them changed."""
    parts = [f"# Task: sửa `{path}` (chỉ file này)"]
    if changes:
        parts.append(f"\nĐầu vào của tb_top đã thay đổi kể từ lần viết trước (mục spec: đọc trong {', '.join(spec_files) or 'spec/'}). Chỉ sửa phần của "
                     "tb_top phụ thuộc vào chúng; không có gì phụ thuộc thì không sửa gì:\n" + "\n".join(f"- {c}" for c in changes))
    if defines:
        parts.append("\nTham số đến testbench qua compile define:\n" + _params({k: v for k, v in (params or {}).items() if k in defines}, defines))
    if answers:
        parts.append("\nCâu trả lời của người dùng (cho tb_top):\n" + "\n".join(f"- {k}: {v}" for k, v in answers.items()))
    if requests:
        parts.append("\nYêu cầu thay đổi:\n" + "\n".join(f"- {r}" for r in requests))
    parts.append("\nCác test case (tests/*.sv, được include vào bên trong tb_top) dùng task, function, macro và tín hiệu của tb_top: giữ nguyên tên và "
                 "khai báo (tham số) của chúng, trừ khi thay đổi bắt buộc phải đổi — đổi thì các test case dùng chúng sẽ được viết lại. Chỉ sửa phần cần sửa.")
    parts.append(f"\nNội dung hiện tại:\n```systemverilog\n{text}\n```\n\nSửa bằng Edit rồi trả về tóm tắt.")
    return "\n".join(parts)
