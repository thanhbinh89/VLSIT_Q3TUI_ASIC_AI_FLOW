"""Combinational loops, found statically on the elaborated design (pyslang).

A zero-delay loop (a → b → … → a through continuous assigns, always_comb and port connections)
makes a simulation spin forever at one time step, so the RTL step must never hand one downstream.
The graph is per signal (not per bit), over the flattened hierarchy: an edge `x → y` means y is
computed combinationally from x (a read in the right-hand side, or in an enclosing if / case
condition). Registers (always_ff, edge-triggered always) break the loop. A signal feeding itself
(`v[1] = v[0]`) is ignored: that is almost always different bits of one vector.

What an assignment writes is the variables its left side names (`_lhs`), not the expressions that
only select where it writes: in `v[idx] = x` and `v[hi:lo] = x` the target is `v`; `idx`, `hi`, `lo`
are sources of the edge, like the right side (`_lhs_index_reads`), at any depth of a member access
or a concatenation. A register used as the index (`w_valid_nxt[reg_alloc_ptr] = 1'b1` under
`if (w_take)`) is no target, so no loop closes through it; an index computed combinationally from
the vector it selects into (`idx = f(v); v[idx] = x`) is still the loop `v → idx → v`.

Inside one procedural block (always_comb, always @*) the variables are followed in statement order (FR-13 A): a read that comes
after a blocking assignment to the same variable on its path reads the value just assigned in this evaluation, not the block's
output from the previous one, so it is no edge from that variable. Each variable's value is tracked as the set of values from
**before** the block (the block-entry values of the signals it reads, through every assignment on the path) — SSA-like, merged
over `if` / `case` branches, iterated over a loop body until it no longer grows, a `break` / `continue` taken into account. The
block's outputs get the edges `s → x` from those entry values only: `a = f(reg); b = g(a); a = h(a, b);` closes no loop, and the
carry-save and compressor-tree sequences (`lv = nx` level after level) neither. What stays a loop: a variable read before it is
assigned in the block and fed back into itself through another variable (`y = a; a = c & y;`: the loop `a → y → a`, latch-like),
and every loop through continuous assigns, port connections and other blocks. A variable feeding only itself (a partial write that
keeps its other bits, `b[i] = b[i + 1] ^ g[i]`) is still left out, as before.
"""

from __future__ import annotations

from dataclasses import dataclass

from pyslang import ast


@dataclass
class Loop:
    signals: list[str]  # hierarchical paths, in loop order
    where: list[tuple[str, int]]  # (file, line) of the logic closing each edge

    def describe(self, top: str) -> str:
        names = [s.removeprefix(top + ".") for s in self.signals]
        return " → ".join([*names, names[0]])


def _reads(expr) -> set:
    out: set = set()
    if expr is None:
        return out

    def visit(node):
        if getattr(node, "kind", None) in (ast.ExpressionKind.NamedValue, ast.ExpressionKind.HierarchicalValue):
            sym = node.symbol
            if sym is not None and sym.kind in (ast.SymbolKind.Variable, ast.SymbolKind.Net):
                out.add(sym)
        return True

    expr.visit(visit)
    return out


def _lhs(expr) -> set:
    """Signals written by an assignment's left side: the variables it names, through selects, member accesses and concatenations —
    not the index / range expressions of its selects (those only say where it writes: `_lhs_index_reads`)."""
    out: set = set()
    if expr is None:
        return out
    E = ast.ExpressionKind

    def walk(e) -> None:
        k = e.kind
        if k in (E.NamedValue, E.HierarchicalValue):
            sym = e.symbol
            if sym is not None and sym.kind in (ast.SymbolKind.Variable, ast.SymbolKind.Net):
                out.add(sym)
        elif k in (E.ElementSelect, E.RangeSelect, E.MemberAccess):
            walk(e.value)
        elif k == E.Concatenation:
            for op in e.operands:
                walk(op)
        elif k == E.Streaming:  # ({>>{a, b}} = …: the operands are written)
            streams = [s for s in getattr(e, "streams", None) or () if getattr(s, "operand", None) is not None]
            for s in streams:
                walk(s.operand)
            if not streams:
                out.update(_reads(e))
        elif k == E.Conversion:
            walk(e.operand)
        else:  # (anything else on a left side: what it names, conservatively)
            out.update(_reads(e))

    walk(expr)
    return out


def _lhs_index_reads(expr) -> set:
    """Signals read to compute where the left side writes (v[idx] = …: idx)."""
    out: set = set()

    def walk(e):
        k = e.kind
        if k in (ast.ExpressionKind.ElementSelect, ast.ExpressionKind.RangeSelect):
            walk(e.value)
            for sel in ((e.selector,) if k == ast.ExpressionKind.ElementSelect else (e.left, e.right)):
                out.update(_reads(sel))
        elif k == ast.ExpressionKind.Concatenation:
            for op in e.operands:
                walk(op)
        elif k == ast.ExpressionKind.MemberAccess:
            walk(e.value)

    walk(expr)
    return out


def _chain(e) -> tuple[object, str] | None:
    """(variable, member path) of `v.a.b` (a member access down to a variable, no select on the way), else None."""
    names: list[str] = []
    while e.kind == ast.ExpressionKind.MemberAccess:
        names.append(e.member.name)
        e = e.value
    if e.kind in (ast.ExpressionKind.NamedValue, ast.ExpressionKind.HierarchicalValue):
        sym = e.symbol
        if sym is not None and sym.kind in (ast.SymbolKind.Variable, ast.SymbolKind.Net):
            return sym, ".".join(reversed(names))
    return None


def _places(expr) -> list[tuple[object, str]]:
    """What an expression reads: [(variable, member path)] — `s.f[i]` reads the field `f` of s (and i), `s` all of it (path "")."""
    out: list[tuple[object, str]] = []
    if expr is None:
        return out
    E = ast.ExpressionKind

    def visit(node):
        k = getattr(node, "kind", None)
        if k == E.MemberAccess:
            c = _chain(node)
            if c is not None:
                out.append(c)
                return ast.VisitAction.Skip
        elif k in (E.NamedValue, E.HierarchicalValue):
            sym = node.symbol
            if sym is not None and sym.kind in (ast.SymbolKind.Variable, ast.SymbolKind.Net):
                out.append((sym, ""))
        return ast.VisitAction.Advance

    expr.visit(visit)
    return out


def _index_places(expr) -> list[tuple[object, str]]:
    """What the left side reads to know where it writes (v[idx] = …: idx), as places."""
    out: list[tuple[object, str]] = []

    def walk(e):
        k = e.kind
        if k in (ast.ExpressionKind.ElementSelect, ast.ExpressionKind.RangeSelect):
            walk(e.value)
            for sel in ((e.selector,) if k == ast.ExpressionKind.ElementSelect else (e.left, e.right)):
                out.extend(_places(sel))
        elif k == ast.ExpressionKind.Concatenation:
            for op in e.operands:
                walk(op)
        elif k == ast.ExpressionKind.MemberAccess:
            walk(e.value)
        elif k == ast.ExpressionKind.Conversion:
            walk(e.operand)

    walk(expr)
    return out


def _targets(expr) -> list[tuple[object, str, bool]]:
    """What an assignment's left side writes: [(variable, member path, whole)] — `whole` False for a select (`v[i] = x`, `s.f[i] = x`
    keep the other bits); `s.f = x` writes the field f of s whole. The variables are the ones `_lhs` names."""
    out: list[tuple[object, str, bool]] = []
    if expr is None:
        return out
    E = ast.ExpressionKind

    def walk(e, whole: bool) -> None:
        k = e.kind
        if k in (E.NamedValue, E.HierarchicalValue, E.MemberAccess) and (c := _chain(e)) is not None:
            out.append((c[0], c[1], whole))
        elif k in (E.ElementSelect, E.RangeSelect, E.MemberAccess):
            walk(e.value, False)
        elif k == E.Concatenation:
            for op in e.operands:
                walk(op, whole)
        elif k == E.Conversion:
            walk(e.operand, whole)
        else:  # (a streaming target or anything else: what it names, written in part)
            out.extend((s, "", False) for s in _lhs(e))

    walk(expr, True)
    return out


# A value inside a procedural block: {entry signal: (location, via, via location)} — the signals whose values from before the
# block it is computed from. `location`: the assignment that took that signal in (the edge's place); `via`: the variable whose
# assignment first read the signal's entry value (None: not read yet — a variable that still holds its own value from before the
# block, or the bits a partial write left). A state: {variable: {member path ("" the whole): value}} for what was assigned so far on
# the path (a field written on its own has its own value); None is a path that does not go on (after a `break` / `continue`).
_HELD = (None, None, None)


def _rank(s, via) -> int:
    """Which of two records of the same entry signal a merge keeps: one read through another variable (a feedback the report shows)
    over one read by the variable itself over one only held."""
    return 0 if via is None else 1 if via is s else 2


def _merge_value(a: dict, b: dict) -> dict:
    if a is b or not b:
        return a
    if not a:
        return b
    out = dict(a)
    for s, d in b.items():
        cur = out.get(s)
        if cur is None or _rank(s, d[1]) > _rank(s, cur[1]):
            out[s] = d
    return out


def _lookup(fields: dict | None, sym, path: str) -> dict:
    """The value of `sym` at member path `path` ("" the whole) given what was assigned to it on the path (`fields`, None: nothing)."""
    if not fields:
        return {sym: _HELD}
    p, base = path, None
    while True:  # (the nearest whole write that holds it: the field itself, an enclosing field, the variable)
        if p in fields:
            base = fields[p]
            break
        if not p:
            break
        p = p.rsplit(".", 1)[0] if "." in p else ""
    out = base if base is not None else {sym: _HELD}
    for q, v in fields.items():  # (fields inside it written after that)
        if q != p and (q.startswith(path + ".") if path else True) and (not p or q.startswith(p + ".")):
            out = _merge_value(out, v)
    return out


def _merge_fields(sym, a: dict | None, b: dict | None) -> dict:
    if a is b:
        return a
    out: dict = {}
    for path in {*(a or {}), *(b or {})}:
        out[path] = _merge_value(a[path] if a and path in a else _lookup(a, sym, path), b[path] if b and path in b else _lookup(b, sym, path))
    return out


def _merge_state(a: dict | None, b: dict | None) -> dict | None:
    if a is None or a is b:
        return b
    if b is None:
        return a
    out = dict(a)
    for x in {*a, *b}:
        fa, fb = a.get(x), b.get(x)
        if fa is not fb:
            out[x] = _merge_fields(x, fa, fb)  # (assigned on one path only: on the other it holds its value from before the block)
    return out


def _same(a: dict | None, b: dict | None) -> bool:
    if a is b:
        return True
    if a is None or b is None or a.keys() != b.keys():
        return False
    for x, fa in a.items():
        fb = b[x]
        if fa is fb:
            continue
        if fa.keys() != fb.keys():
            return False
        for path, u in fa.items():
            v = fb[path]
            if u is not v and (u.keys() != v.keys() or any(_rank(s, d[1]) != _rank(s, v[s][1]) for s, d in u.items())):
                return False
    return True


LOOP_ROUNDS = 16  # a loop body is gone through until the values no longer grow (they only grow: a few rounds), at most this often


class _Block:
    """One procedural block, followed statement by statement (FR-13 A)."""

    def __init__(self, g: "_Graph"):
        self.g = g
        self.nba: dict = {}  # variable → value of its non-blocking assignments (`<=` in a combinational block: not seen by later reads)
        self.jumps: list[tuple[list, list]] = []  # per enclosing loop: (states at a break, states at a continue)

    def run(self, stmt) -> None:
        final = self.stmt(stmt, {}, {}) or {}
        outputs: dict = {}
        for x, fields in final.items():
            value: dict = {}
            for v in fields.values():
                value = _merge_value(value, v)
            outputs[x] = value
        for x, v in self.nba.items():
            outputs[x] = _merge_value(outputs.get(x) or {}, v)
        for t, value in outputs.items():
            for s, (loc, via, vloc) in value.items():
                if s is not t:
                    if self.g.edge(s, t, loc) and via is not None and via is not t and via is not s:
                        self.g.via[(s, t)] = (via, vloc)  # (through a variable of the block: shown in a loop's path)
                elif via is not None and via is not t:  # (read before it is assigned, fed back through another variable: latch-like)
                    self.g.edge(t, via, vloc)
                    self.g.edge(via, t, loc)

    # -- values ---------------------------------------------------------------------------------------------------------

    def raw(self, state: dict, places) -> dict:
        """{entry signal: (via, via location)} of what the places read hold at this point of the path."""
        out: dict = {}
        for sym, path in places:
            if sym in self.g.loop_vars:
                continue
            for s, d in _lookup(state.get(sym), sym, path).items():
                cur = out.get(s)
                if cur is None or _rank(s, d[1]) > _rank(s, cur[0]):
                    out[s] = (d[1], d[2])
        return out

    @staticmethod
    def _join(a: dict, b: dict) -> dict:
        if not b:
            return a
        if not a:
            return b
        out = dict(a)
        for s, d in b.items():
            cur = out.get(s)
            if cur is None or _rank(s, d[0]) > _rank(s, cur[0]):
                out[s] = d
        return out

    @staticmethod
    def _value(src: dict, x, location) -> dict:
        """The value an assignment to `x` at `location` gives it from `src` (an entry value read here is read by x)."""
        return {s: (location, via if via is not None else x, vloc if via is not None else location) for s, (via, vloc) in src.items()}

    def _write(self, state: dict, x, path: str, whole: bool, value: dict) -> dict:
        fields = dict(state.get(x) or {})
        if not whole:  # (v[i] = …, s.f[i] = …: the other bits keep what they held)
            value = _merge_value(_lookup(state.get(x), x, path), value)
        for q in [q for q in fields if (q.startswith(path + ".") if path else True)]:
            del fields[q]  # (written over, or part of the value now)
        fields[path] = value
        return {**state, x: fields}

    def assign(self, state: dict, expr, conds: dict, location, whole_ok: bool = True) -> dict:
        """`state` after the assignment `expr` (blocking: later reads see it; non-blocking: only the block's output does)."""
        src = self._join(self._join(self.raw(state, _places(expr.right)), self.raw(state, _index_places(expr.left))), conds)
        compound = bool(getattr(expr, "isCompound", False))
        nonblocking = bool(getattr(expr, "isNonBlocking", False))
        for x, path, whole in _targets(expr.left):
            if x in self.g.loop_vars:
                continue
            value = self._value(src, x, location)
            whole = whole and whole_ok and not compound  # (x += …: the value it had is part of the new one)
            if nonblocking:
                if not whole:
                    value = _merge_value(_lookup(state.get(x), x, path), value)
                self.nba[x] = _merge_value(self.nba.get(x) or {}, value)
            else:
                state = self._write(state, x, path, whole, value)
        return state

    def nested(self, state: dict, node, conds: dict, location) -> dict:
        """Assignments inside something this walk does not follow (a call's output arguments, an unknown statement): each one in
        the order the tree gives them, keeping what the variable held (as if written in part)."""
        found: list = []

        def visit(n):
            if getattr(n, "kind", None) == ast.ExpressionKind.Assignment:
                found.append(n)
                return ast.VisitAction.Skip
            return ast.VisitAction.Advance

        node.visit(visit)
        for a in found:
            state = self.assign(state, a, conds, a.sourceRange.start if location is None else location, whole_ok=False)
        return state

    # -- statements -----------------------------------------------------------------------------------------------------

    def stmt(self, stmt, state: dict | None, conds: dict) -> dict | None:
        if stmt is None or state is None:
            return state
        k = stmt.kind
        S = ast.StatementKind
        if k == S.List:
            for s in stmt.list:
                state = self.stmt(s, state, conds)
            return state
        if k == S.Block:
            return self.stmt(stmt.body, state, conds)
        if k == S.ExpressionStatement:
            e = stmt.expr
            if e.kind == ast.ExpressionKind.Assignment:
                return self.assign(state, e, conds, stmt.sourceRange.start)
            return self.nested(state, e, conds, stmt.sourceRange.start)
        if k == S.VariableDeclaration:  # (logic t = a & b; inside the block)
            sym, init = stmt.symbol, getattr(stmt.symbol, "initializer", None)
            if init is None:
                return state
            return self._write(state, sym, "", True, self._value(self._join(self.raw(state, _places(init)), conds), sym, stmt.sourceRange.start))
        if k == S.Conditional:
            c = conds
            for cond in stmt.conditions:
                c = self._join(c, self.raw(state, _places(cond.expr)))
            return _merge_state(self.stmt(stmt.ifTrue, state, c), self.stmt(stmt.ifFalse, state, c) if stmt.ifFalse is not None else state)
        if k in (S.Case, S.PatternCase):
            c = self._join(conds, self.raw(state, _places(stmt.expr)))
            for item in stmt.items:
                for e in getattr(item, "expressions", None) or ():
                    c = self._join(c, self.raw(state, _places(e)))
                if getattr(item, "filter", None) is not None:
                    c = self._join(c, self.raw(state, _places(item.filter)))
            out = None
            for item in stmt.items:
                out = _merge_state(out, self.stmt(item.stmt, state, c)) if out is not None else self.stmt(item.stmt, state, c)
            default = self.stmt(stmt.defaultCase, state, c) if stmt.defaultCase is not None else state
            return _merge_state(out, default) if out is not None else default
        if k in (S.ForLoop, S.ForeachLoop, S.WhileLoop, S.RepeatLoop, S.DoWhileLoop, S.ForeverLoop):
            return self.loop(stmt, state, conds)
        if k in (S.Break, S.Continue):
            if self.jumps:
                self.jumps[-1][0 if k == S.Break else 1].append(state)
            return None
        if k in (S.Timed, S.Empty, S.ImmediateAssertion, S.Return, S.Disable):  # (@(...) / #n inside: not combinational)
            return state
        return self.nested(state, stmt, conds, None)  # anything else: every assignment inside, conservatively

    def loop(self, stmt, state: dict, conds: dict) -> dict | None:
        S = ast.StatementKind
        k = stmt.kind
        if k == S.ForLoop:
            self.g.loop_vars.update(getattr(stmt, "loopVars", None) or ())
            for init in getattr(stmt, "initializers", None) or ():
                if init.kind == ast.ExpressionKind.Assignment:
                    self.g.loop_vars |= _lhs(init.left)
        elif k == S.ForeachLoop:
            for dim in getattr(stmt, "loopDims", None) or ():
                if getattr(dim, "loopVar", None) is not None:
                    self.g.loop_vars.add(dim.loopVar)
        head, exits = state, []
        for _ in range(LOOP_ROUNDS):
            c = conds
            for attr in ("stopExpr", "cond", "count"):
                c = self._join(c, self.raw(head, _places(getattr(stmt, attr, None))))
            self.jumps.append(([], []))
            end = self.stmt(stmt.body, head, c)
            breaks, continues = self.jumps.pop()
            for s in continues:
                end = _merge_state(end, s)
            exits = breaks
            again = _merge_state(state, end)  # (the loop's head: from before it, or from the end of the body)
            if _same(again, head):
                break
            head = again
        out = head
        for s in exits:
            out = _merge_state(out, s)
        return out


class _Graph:
    def __init__(self, sm):
        self.sm = sm
        self.edges: dict = {}  # symbol -> {symbol: location}
        self.via: dict = {}  # (s, t) -> (variable, location): t is computed in a block from s's value before it through that variable
        self.loop_vars: set = set()  # for-loop iteration variables: unrolled, not signals

    def edge(self, s, t, location) -> bool:
        """Add `s → t` at `location` (the first place given is kept). True: it is new."""
        out = self.edges.setdefault(s, {})
        if t in out:
            return False
        out[t] = location
        return True

    def add(self, sources, targets, location) -> None:
        for t in targets:
            for s in sources:
                if s is not t:
                    self.edge(s, t, location)

    def block(self, stmt) -> None:
        """A combinational procedural block: its outputs from the values before it (FR-13 A)."""
        _Block(self).run(stmt)

    def expression(self, expr, conds, location) -> None:
        if expr.kind == ast.ExpressionKind.Assignment:
            self.add(_reads(expr.right) | _lhs_index_reads(expr.left) | conds, _lhs(expr.left), location)
        else:  # a call with output arguments, etc.: nested assignments
            expr.visit(lambda n: self._fallback(n, conds))

    def _fallback(self, node, conds) -> bool:
        if getattr(node, "kind", None) == ast.ExpressionKind.Assignment:
            self.expression(node, conds, node.sourceRange.start)
            return False
        return True


def _combinational(block) -> bool:
    PK = ast.ProceduralBlockKind
    kind = block.procedureKind
    if kind == PK.AlwaysComb:
        return True
    if kind != PK.Always:
        return False
    body = block.body
    if body.kind != ast.StatementKind.Timed:
        return False
    timing = body.timing
    if timing.kind == ast.TimingControlKind.ImplicitEvent:  # @*
        return True
    text = str(timing.syntax) if timing.syntax is not None else ""
    return "posedge" not in text and "negedge" not in text and timing.kind in (
        ast.TimingControlKind.SignalEvent, ast.TimingControlKind.EventList)


def _scope(g: _Graph, scope, instances: list) -> None:
    for m in scope:
        k = m.kind
        if k == ast.SymbolKind.ContinuousAssign:
            g.expression(m.assignment, frozenset(), m.location)
        elif k == ast.SymbolKind.ProceduralBlock and _combinational(m):
            body = m.body.stmt if m.body.kind == ast.StatementKind.Timed else m.body
            g.block(body)
        elif k == ast.SymbolKind.Net and getattr(m, "initializer", None) is not None:  # wire x = …;
            g.add(_reads(m.initializer), {m}, m.location)
        elif k == ast.SymbolKind.Instance:
            instances.append(m)
        elif k in (ast.SymbolKind.GenerateBlock, ast.SymbolKind.GenerateBlockArray):
            if k == ast.SymbolKind.GenerateBlock and getattr(m, "isUninstantiated", False):
                continue
            _scope(g, m, instances)


def _instance(g: _Graph, inst, depth: int = 0) -> None:
    children: list = []
    _scope(g, inst.body, children)
    for child in children:
        for pc in child.portConnections:
            port, expr = pc.port, pc.expression
            inner = getattr(port, "internalSymbol", None)
            if expr is None or inner is None:
                continue
            d = str(port.direction).split(".")[-1]
            if d == "In":
                g.add(_reads(expr), {inner}, child.location)
            elif d == "Out":
                left = expr.left if expr.kind == ast.ExpressionKind.Assignment else expr
                g.add({inner} | _lhs_index_reads(left), _lhs(left), child.location)  # (.o(v[idx]): v is written, idx says where)
        if depth < 64:
            _instance(g, child, depth + 1)


def _cycles(edges: dict) -> list[list]:
    """Strongly connected components with more than one signal (Tarjan, iterative)."""
    index: dict = {}
    low: dict = {}
    on: set = set()
    stack: list = []
    out: list[list] = []
    counter = 0
    for root in list(edges):
        if root in index:
            continue
        work = [(root, iter(edges.get(root, ())))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on.add(root)
        while work:
            v, it = work[-1]
            advanced = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on.add(w)
                    work.append((w, iter(edges.get(w, ()))))
                    advanced = True
                    break
                if w in on:
                    low[v] = min(low[v], index[w])
            if advanced:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on.discard(w)
                    comp.append(w)
                    if w is v:
                        break
                if len(comp) > 1:
                    out.append(comp)
    return out


def _one_cycle(edges: dict, comp: list) -> list:
    """A shortest simple cycle through the component (for a readable report)."""
    members = set(comp)
    start = comp[0]
    prev = {start: None}
    queue = [start]
    for v in queue:
        for w in edges.get(v, ()):
            if w is start:
                path = [v]
                while prev[path[-1]] is not None:
                    path.append(prev[path[-1]])
                return path[::-1]
            if w in members and w not in prev:
                prev[w] = v
                queue.append(w)
    return comp


def _graph(comp, sm) -> "_Graph":
    g = _Graph(sm)
    for top in comp.getRoot().topInstances:
        _instance(g, top)
    for v in g.loop_vars:
        g.edges.pop(v, None)
    for targets in g.edges.values():
        for v in g.loop_vars:
            targets.pop(v, None)
    return g


def comb_edges(comp, sm) -> dict[str, list[str]]:
    """The combinational graph by hierarchical path: signal → the signals computed from it in the same cycle."""
    g = _graph(comp, sm)
    return {a.hierarchicalPath: [b.hierarchicalPath for b in bs] for a, bs in g.edges.items()}


def comb_path(edges: dict[str, list[str]], src: str, dst: str) -> list[str] | None:
    """A combinational path src → … → dst (by hierarchical path), or None."""
    prev: dict[str, str | None] = {src: None}
    queue = [src]
    for v in queue:
        for w in edges.get(v, ()):
            if w in prev:
                continue
            prev[w] = v
            if w == dst:
                path = [w]
                while prev[path[-1]] is not None:
                    path.append(prev[path[-1]])
                return path[::-1]
            queue.append(w)
    return None


def find_loops(comp, sm) -> list[Loop]:
    """Combinational loops in the elaborated compilation `comp`."""
    g = _graph(comp, sm)

    def place(loc) -> tuple[str, int]:
        try:
            return sm.getFileName(loc), sm.getLineNumber(loc)
        except Exception:  # noqa: BLE001
            return "?", 0

    loops = []
    for c in _cycles(g.edges):
        cyc = _one_cycle(g.edges, c)
        signals, where = [], []
        for a, b in zip(cyc, [*cyc[1:], cyc[0]]):
            signals.append(a)
            through = g.via.get((a, b))
            if through is not None and through[0] not in c:  # (a → the block's variable that read it → b)
                signals.append(through[0])
                where.append(place(through[1]))
            where.append(place(g.edges[a][b]))
        loops.append(Loop([s.hierarchicalPath for s in signals], where))
    return loops
