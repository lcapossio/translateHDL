# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Find SystemVerilog writes that the netlist puts in another place.

slang takes the index of a write as unsigned. A negative one is no word or bit
at all in simulation; in the netlist of a clocked block it is the highest
number of its width, and the part of a `[base +: n]` below bit 0 is lost
together with the part above it.
"""

from __future__ import annotations

import re

from sv_ast import Unsupported, _literal, _nodes
from sv_two_state import _BITS, _Flow


def _form(flow: _Flow, expr: dict) -> tuple[bool, int | None]:
    """(signed, width) of an expression; signed if that is not known."""
    text = flow.text(expr.get("type"))
    word = re.match(r"\w+", text)
    if word and word.group(0) in _BITS:
        return "unsigned" not in text and word.group(0) != "time", _BITS[word.group(0)]
    vector = re.fullmatch(r"(?:logic|reg|bit)( signed)?((?:\[-?\d+:-?\d+\])*)", text)
    if not vector:
        return True, None
    bits = 1
    for hi, lo in re.findall(r"\[(-?\d+):(-?\d+)\]", vector.group(2)):
        bits *= abs(int(hi) - int(lo)) + 1
    return bool(vector.group(1)), bits


def _constant(flow: _Flow, expr) -> bool:
    """Whether slang makes this a number: it unrolls loops."""
    if isinstance(expr, list):
        return all(_constant(flow, e) for e in expr)
    if not isinstance(expr, dict) or expr.get("constant") is not None:
        return True
    if expr.get("kind") in ("NamedValue", "HierarchicalValue"):
        return flow.loop_variable(expr)
    return expr.get("kind") != "Call" and _constant(flow, list(expr.values()))


def _wraps(flow: _Flow, expr) -> bool:
    """Whether an unsigned sum of 32 bits or more may be below 0."""
    for n in _nodes(expr):
        if n.get("constant") is not None:
            continue
        minus = n.get("kind") == "UnaryOp" and n.get("op") == "Minus"
        if minus or (n.get("kind") == "BinaryOp" and n.get("op") == "Subtract"):
            signed, width = _form(flow, n)
            least = _literal((n.get("left") or {}).get("constant"))
            if not signed and (width is None or width >= 32) and (
                    not isinstance(least, int) or flow.largest(n.get("right")) > least):
                return True
    return False


def _in_word(flow: _Flow, select: dict) -> bool:
    """Whether no negative index of this select is a word of the array."""
    value = flow.text((select.get("value") or {}).get("type"))
    if "$" not in value:
        return True                     # bits of a vector: these are right
    signed, width = _form(flow, select["selector"])
    dims = re.match(r"\[(-?\d+):(-?\d+)\]", value[value.index("$") + 1:])
    if not signed:
        return True
    if width is None or not dims:
        return False
    low, high = sorted(map(int, dims.groups()))
    return low >= 0 and high < 1 << width - 1


def check(root: dict) -> None:
    """Raise Unsupported if a write may land in the wrong place."""
    flow = _Flow(root)
    clocked = [n for n in _nodes(root) if n.get("kind") == "Subroutine" or (
        n.get("kind") == "ProceduralBlock" and any(
            e.get("edge") in ("PosEdge", "NegEdge", "BothEdges")
            for e in _nodes((n.get("body") or {}).get("timing"))))]
    for code, edge in [(root, False), *((c, True) for c in clocked)]:
        for n in _nodes(code):
            if n.get("kind") != "Assignment":
                continue
            for part in _nodes(n.get("left")):
                if part.get("kind") == "RangeSelect" and part.get("selectionKind") == "IndexedUp" \
                        and not _constant(flow, part.get("left")) and _wraps(flow, part.get("left")):
                    raise Unsupported("a write to `[base +: n]` whose unsigned base may be below 0 "
                                      "(use a signed base)")
                if edge and part.get("kind") == "ElementSelect" \
                        and not _constant(flow, part.get("selector")) and not _in_word(flow, part):
                    raise Unsupported("a clocked write to an array at an index that may be "
                                      "negative (use an unsigned index)")
