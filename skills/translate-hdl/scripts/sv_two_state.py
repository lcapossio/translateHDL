# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Find an x that a 2-state type should turn into 0.

In simulation an `int` or `bit` never holds x: what is assigned to it, or read
from an array of them out of range, becomes 0. The netlist has no 2-state
types and keeps the x, which agrees with everything. An x comes from a literal,
a division, an index out of range or a local variable that is not set yet, and
travels through signals.
"""

from __future__ import annotations

import re

from sv_ast import (
    Unsupported,
    _addr,
    _literal,
    _nodes,
    _split_target,
    is_two_state,
    type_names,
    type_text,
    unset_locals,
)

_BITS = {"byte": 8, "shortint": 16, "int": 32, "integer": 32, "longint": 64, "time": 64}
_DIVIDE = {"Divide", "Mod", "Power"}
_ANY = 1 << 64


class _Flow:
    def __init__(self, root: dict):
        nodes = [n for n in _nodes(root) if "kind" in n]
        self.types = type_names(nodes)
        self.subs = {n["addr"]: n for n in nodes if n["kind"] == "Subroutine" and "addr" in n}
        self.top = self._loop_limits(nodes)
        self.may_be_x: set[int | None] = set(unset_locals(root))
        self.kinds = {n["addr"]: n.get("type") for n in nodes if "addr" in n and "type" in n}
        flows = self.flows = list(self._flows(root, nodes))
        grown = True
        while grown:
            grown = False
            for targets, source in flows:
                new = targets - self.may_be_x
                if new and self.x(source):
                    self.may_be_x |= new
                    grown = True

    def _flows(self, root, nodes):
        """(signals, what is assigned to them)"""
        for n in nodes:
            if n["kind"] == "Assignment":
                yield {a for a, _ in _split_target(n.get("left"))[0]}, n.get("right")
            elif n["kind"] in ("Variable", "Net") and n.get("initializer") is not None:
                yield {n.get("addr")}, n["initializer"]
            elif n["kind"] == "ModportPort":
                inner = {_addr(n.get("internalSymbol"))} | {
                    _addr(m.get("symbol")) for m in _nodes(n.get("explicitConnection"))} - {None}
                yield {n.get("addr")}, [{"kind": "NamedValue", "symbol": str(a)} for a in inner]
                yield inner, {"kind": "NamedValue", "symbol": str(n.get("addr"))}
            elif n["kind"] == "Subroutine":
                result = {v.get("addr") for v in _nodes(n.get("members"))
                          if v.get("kind") == "Variable" and v.get("name") == n.get("name")}
                for r in _nodes(n.get("body")):
                    if r.get("kind") == "Return":
                        yield result | {n.get("addr")}, r.get("expr")
                yield {n.get("addr")}, [{"kind": "NamedValue", "symbol": str(a)} for a in result]
            elif n["kind"] == "Call":
                sub = self.subs.get(_addr(n.get("subroutine")))
                for formal, given in zip((sub or {}).get("arguments", ()),
                                         n.get("arguments", ()), strict=False):
                    yield {formal.get("addr")}, given
                    if formal.get("direction") != "In":
                        yield (self._given(given),
                               {"kind": "NamedValue", "symbol": str(formal.get("addr"))})
        for n in _nodes(root):
            if isinstance(n.get("port"), dict) and "expr" in n:
                inner = _addr(n["port"].get("internalSymbol"))
                if n["port"].get("direction") == "In":
                    yield {inner}, n["expr"]
                else:
                    yield (self._given(n["expr"]),
                           {"kind": "NamedValue", "symbol": str(inner)})

    @staticmethod
    def _target(expr) -> object:
        """What an output is connected to; the dump may show an assignment to it."""
        return expr.get("left") if isinstance(expr, dict) and expr.get("kind") == "Assignment" \
            else expr

    def _given(self, expr) -> set[int | None]:
        return {a for a, _ in _split_target(self._target(expr))[0]}

    def outputs(self, root):
        """(what an output port or argument sets, the signal it comes from)"""
        for n in _nodes(root):
            sub = self.subs.get(_addr(n.get("subroutine"))) if n.get("kind") == "Call" else None
            for formal, given in zip((sub or {}).get("arguments", ()), n.get("arguments") or (),
                                     strict=False) if sub else ():
                if formal.get("direction") != "In":
                    yield self._target(given), formal.get("addr")
            if isinstance(n.get("port"), dict) and "expr" in n and n["port"].get("direction") != "In":
                yield self._target(n["expr"]), _addr(n["port"].get("internalSymbol"))

    # --- types and ranges -----------------------------------------------------
    def text(self, typ: object) -> str:
        return type_text(typ, self.types)

    def two_state(self, typ: object) -> bool:
        return is_two_state(self.text(typ))

    def holds_two_state(self, target) -> bool:
        """Whether what is set here, or a part of a concatenation, is 2-state."""
        while isinstance(target, dict) and target.get("kind") == "Conversion":
            target = target.get("operand")
        if isinstance(target, dict) and target.get("kind") == "Concatenation":
            return any(self.holds_two_state(op) for op in target.get("operands", ()))
        return isinstance(target, dict) and self.two_state(target.get("type"))

    def loop_variable(self, expr: dict) -> bool:
        return _addr(expr.get("symbol")) in self.loops

    def _loop_limits(self, nodes) -> dict[int, int]:
        """Loop variable -> the largest value the loop body sees."""
        self.loops = {_addr((n.get("stopExpr") or {}).get("left", {}).get("symbol"))
                      for n in nodes if n["kind"] == "ForLoop"} | {
            a.get("addr") for n in nodes if n["kind"] == "ForeachLoop"
            for a in _nodes(n.get("loopDims"))} - {None}
        out: dict[int, int] = {}
        start = {n["addr"]: _literal((n.get("initializer") or {}).get("constant")) for n in nodes
                 if n["kind"] in ("Variable", "Iterator") and "addr" in n}
        for n in nodes:
            stop = n.get("stopExpr") if n["kind"] == "ForLoop" else None
            if not isinstance(stop, dict):
                continue
            var = _addr((stop.get("left") or {}).get("symbol"))
            limit = _literal((stop.get("right") or {}).get("constant"))
            for first in n.get("initializers") or ():
                if first.get("kind") == "Assignment":
                    start[_addr(first.get("left", {}).get("symbol"))] = _literal(
                        first.get("right", {}).get("constant"))
            if not isinstance(limit, int):
                continue
            if stop.get("op") in ("LessThan", "Inequality"):
                out[var] = max(out.get(var, 0), limit - 1)
            elif stop.get("op") == "LessThanEqual":
                out[var] = max(out.get(var, 0), limit)
            elif stop.get("op") in ("GreaterThanEqual", "GreaterThan") and limit >= 0 \
                    and isinstance(start.get(var), int):
                out[var] = max(out.get(var, 0), start[var])
        for n in nodes:
            if n["kind"] == "ForeachLoop":      # stays inside the array by itself
                out |= {a["addr"]: 0 for a in _nodes(n.get("loopDims"))
                        if a.get("kind") in ("Iterator", "Variable") and "addr" in a}
        return out

    def largest(self, expr) -> int:
        """An upper bound of an index; _ANY if it could be negative or anything."""
        if not isinstance(expr, dict):
            return _ANY
        value = _literal(expr.get("constant"))
        if isinstance(value, int):
            return value if value >= 0 else _ANY
        kind = expr.get("kind")
        if kind == "NamedValue" and _addr(expr.get("symbol")) in self.top:
            return self.top[_addr(expr["symbol"])]
        if kind == "Conversion":
            return self.largest(expr.get("operand"))
        if kind == "BinaryOp" and expr.get("op") in ("Add", "Multiply"):
            a, b = self.largest(expr.get("left")), self.largest(expr.get("right"))
            return min(_ANY, a + b if expr["op"] == "Add" else a * b)
        text = self.text(expr.get("type"))
        dims = re.fullmatch(r"(?:logic|reg|bit)((?:\[\d+:\d+\])*)", text)
        if not dims:
            return _ANY
        bits = 1
        for hi, lo in re.findall(r"\[(\d+):(\d+)\]", dims.group(1)):
            bits *= abs(int(hi) - int(lo)) + 1
        return min(_ANY, (1 << bits) - 1)

    def outside(self, expr: dict) -> bool:
        """Whether a select may take bits or elements that do not exist."""
        if expr["kind"] == "RangeSelect" and expr.get("selectionKind") == "Simple":
            return False
        index = expr.get("selector", expr.get("left"))
        if _literal(index.get("constant") if isinstance(index, dict) else None) is not None:
            return False        # slang rejects or warns about these
        text = self.text((expr.get("value") or {}).get("type"))
        dims = re.search(r"\$?\[(-?\d+):(-?\d+)\]", text[text.index("$["):] if "$[" in text
                         else re.sub(r"\{.*\}", "", text))
        if not dims:
            return True
        low, high = sorted(map(int, dims.groups()))
        largest = self.largest(index)
        if expr["kind"] == "RangeSelect":
            if expr.get("selectionKind") != "IndexedUp":
                return True
            largest += self.largest(expr.get("right")) - 1
        return low > 0 or low < 0 or largest > high

    def divides(self, expr: dict) -> bool:
        divisor = _literal((expr.get("right") or {}).get("constant"))
        return expr.get("kind") == "BinaryOp" and expr.get("op") in _DIVIDE and (
            not isinstance(divisor, int) or divisor == 0)

    # --- values ---------------------------------------------------------------
    def x(self, expr) -> bool:
        """Whether this expression may be x (as a 4-state value)."""
        if isinstance(expr, list):
            return any(self.x(e) for e in expr)
        if not isinstance(expr, dict):
            return False
        kind, const = expr.get("kind"), expr.get("constant")
        if const is not None and kind != "StringLiteral":
            return not str(const).startswith('"') and bool(
                re.search(r"[xz?]", re.sub(r"'s?h", "", str(const)), re.IGNORECASE))
        if self.divides(expr) or (kind in ("ElementSelect", "RangeSelect") and self.outside(expr)):
            return True
        if kind == "Conversion" and self.two_state(expr.get("type")):
            return False
        if kind in ("NamedValue", "HierarchicalValue"):
            return _addr(expr.get("symbol")) in self.may_be_x
        if kind == "Call" and _addr(expr.get("subroutine")) in self.may_be_x:
            return True
        return any(self.x(val) for key, val in expr.items() if key != "type")


def check(root: dict) -> None:
    """Raise Unsupported if an x may reach a 2-state type."""
    flow = _Flow(root)
    why = "an x (from a literal, a division by zero, an index out of range or a variable that " \
          "is not always set) that becomes 0 in"
    for targets, source in flow.flows:
        if flow.x(source):
            for addr in targets:
                if flow.two_state(flow.kinds.get(addr)):
                    raise Unsupported(f"{why} the 2-state type `{flow.text(flow.kinds[addr])}`")
    if any(source in flow.may_be_x and flow.holds_two_state(target)
           for target, source in flow.outputs(root)):
        raise Unsupported(f"{why} the 2-state variable that an output is connected to")
    for n in _nodes(root):
        kind = n.get("kind")
        if n.get("constant") is not None or kind is None:
            continue
        if (kind == "Conversion" and flow.two_state(n.get("type")) and flow.x(n.get("operand"))) \
                or (flow.two_state(n.get("type")) and (flow.divides(n) or (
                    kind in ("ElementSelect", "RangeSelect") and flow.outside(n)))):
            raise Unsupported(f"{why} the 2-state type `{flow.text(n.get('type'))}`")
