# Q3TUI Architecture

## Layers

```text
 ┌───────────────────────────────────────────────────────────────────────────┐
 │ CLI (click): run · status · approve · answer · gate · sign …  │  TUI       │
 └──────────────┬──────────────────────────────────────────────────┬─────────┘
                │            event bus (typed events) ◄─────────────┘
 ┌──────────────▼────────────────────────────────────────────────────────────┐
 │ Pipeline engine: flow (step graph), staleness (hashes), gates, fix loop,  │
 │ pipeline.json                                                             │
 ├───────────────────────────────────────────────────────────────────────────┤
 │ Step kinds: spec · vlsit_parse · vlsit_config · the rtl flow's own        │
 │   (rtl.rules, rtl.csr, rtl.rtl, …)  (each = ordered stages:              │
 │   deterministic / LLM / tool)                                             │
 └──────┬──────────────────────┬──────────────────────────┬──────────────────┘
        │ LLM stages           │ deterministic            │ tool runs
 ┌──────▼─────────┐   ┌────────▼──────────┐   ┌───────────▼────────────────────┐
 │ LLM runtime    │   │ HDL layer         │   │ Tools by role (tools.json)     │
 │ Claude Agent   │   │ filelists, pyslang│   │ lint · synth · sim · run ·     │
 │ SDK: query(),  │   │ parse, rule checks│   │ mutate · pdf                   │
 │ in-proc tools, │   │ loops, log parse  │   │ via env modules / setup script │
 │ structured out │   │                   │   │ (vendor adapters: q3tui.eda)   │
 └────────────────┘   └───────────────────┘   └─────────────────────────────────┘
```

## LLM stage contract

Implemented in `q3tui.llm.runtime`.

| Aspect | Rule |
|---|---|
| Harness | `claude_agent_sdk.query()` per stage. Sessions: `fresh` (a session per stage; stages communicate only through files) or `flow` (one persistent session for the whole flow), see [flows.md](flows.md) "Sessions"; team mode routes tasks to role sessions ([team.md](team.md)) |
| Model | `llm.model` (default `claude-sonnet-5-5`), `llm.effort`; per step `llm.steps` |
| Working dir | project root |
| Tools | explicit allow-list per stage. Read-only stages: `Read`, `Grep`, `Glob`. Code-writing stages add `Write`/`Edit` |
| Visibility | enforced with a `PreToolUse` hook: `deny_dirs` (e.g. the TB stages are denied `src/rtl`), `write_dirs` / `write_files`; `.q3tui/` is always denied; `read_only_files` are files no stage may write, reading them stays allowed (the child projects' copies and their registry: filled in `StepContext.llm` for every stage of every step, and for the TUI assistant). The hook is the guarantee; the prompt instruction is backup |
| Q3TUI tools | in-process MCP server `q3tui` (`mcp__q3tui__*`): design facts, safe glob, step tools. Tools the LLM calls to close its own loop |
| Permissions | `permission_mode="dontAsk"`; nothing outside the allow-list runs; `Bash` only for an allow-listed tool-role command |
| Output | pydantic model → JSON schema → `output_format`; validated on return, re-asked in the same session |
| Budget | optional `max_budget_usd` per stage; `llm.stage_token_budget` flags runaway stages; cost recorded per run |
| Logging | every SDK message → `.q3tui/runs/<id>/events.jsonl` |

## Tools

Steps call a **role** (`q3tui.eda.tools.run_role(tools, "lint", …)`), never a binary. The
tools file maps each role to a command template and a log parser; diagnostics are
normalised to `{severity, code, file, line, message}` and raw logs are kept in the step's
work dir. Output is streamed to the log, never held whole in memory: an identical line is kept 20 times and then
only counted, and past 32 MB only the last 4 MB are kept. The log notes each omission. A timeout (`tools.timeout_s`)
kills the tool's whole process tree. A capability a role lacks (`supports: [sva]`) makes the check **N/A**, never
passed. Details: [flows.md](flows.md) "Tools by role".

The older vendor adapters (`q3tui.eda`: `slang`, VCS) remain underneath: `q3tui design
check` uses them, and `tools.syntax` / `simulator` / `lint` / `debug` in `q3tui.yaml`
bind them.

## Combinational loops (`q3tui design parse`)

`q3tui/hdl/loops.py` finds zero-delay loops statically on the elaborated design (pyslang); `design parse --json` lists them as
`comb_loops`: `{signals: [hierarchical path, …], where: [[file, line], …]}`, one entry per set of signals that feed each other (all
of them, none dropped), `where` the place of the logic closing each edge, in the order of `signals`. The graph is per signal over the
flattened hierarchy: continuous assigns, port connections, net initializers and combinational procedural blocks (`always_comb`,
`always @*`); registers break it, a signal feeding only itself is left out (the other bits of one vector).

Inside one procedural block the variables are followed in statement order (FR-13 A): every assignment gives its variable a new
value, made of the values from **before** the block that it reads (through the assignments before it on its path), merged over
`if` / `case`, iterated over a loop body until it stops growing, `break` / `continue` included; a struct written field by field
keeps one value per field. The block's outputs get edges only from those values before the block. So `a = reg; b = a; a = a & b;`,
a carry-save chain (`carry = {maj, 1'b0}` term after term) and a compressor tree (`lv = nx` level after level) close no loop. A
variable read **before** it is assigned in the block and fed back into itself through another variable (`y = a; a = c & y;`, or a
loop whose first round reads what only a later round assigns) is a loop, latch-like, reported through that variable; so are loops
through other blocks, assigns and instances. A loop's path shows the block's variable an edge passes through (`x → t → y`).
