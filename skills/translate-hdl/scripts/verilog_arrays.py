# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Array accesses that read_verilog aims at another word than simulation.

Simulation ignores a write outside an array and reads x there. read_verilog
cuts or reinterprets some of those indexes, so they hit a word that exists.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import rtlil

_WRITE = re.compile(r"\$memwr\$\\(.+)\$([^$]*:\d+)\$\d+_ADDR$")
# The data wire of a read, as 0.63 and as 0.72 name it.
_READ = re.compile(r"\$memrd\$\\.+\$([^$]*:\d+)\$\d+_DATA$|\$([^$]*:\d+)\$memrd\$\d+\$\\.+_DATA$")
_NODE = re.compile(r"^( *)(AST_\w+) <(.*?:\d+)\.\d+-[\d.]+>(.*)$")
_STR = re.compile(r" str='(.*?)'")
# The sign of these comes from their operands, that of a shift from the first one.
_ARITHMETIC = {"AST_ADD", "AST_SUB", "AST_MUL", "AST_DIV", "AST_MOD", "AST_BIT_AND",
               "AST_BIT_OR", "AST_BIT_XOR", "AST_BIT_XNOR", "AST_BIT_NOT", "AST_POS", "AST_NEG"}
_SHIFTS = {"AST_SHIFT_LEFT", "AST_SHIFT_RIGHT", "AST_SHIFT_SLEFT", "AST_SHIFT_SRIGHT", "AST_POW"}
_DECLARED = {"AST_WIRE", "AST_MEMORY", "AST_GENVAR", "AST_AUTOWIRE"}
_PARAMETERS = {"AST_PARAMETER", "AST_LOCALPARAM"}
_UNSIGNED = {"AST_CONCAT", "AST_REPLICATE", "AST_TO_UNSIGNED", "AST_LT", "AST_LE", "AST_EQ",
             "AST_NE", "AST_EQX", "AST_NEX", "AST_GE", "AST_GT", "AST_REDUCE_AND", "AST_REDUCE_OR",
             "AST_REDUCE_XOR", "AST_REDUCE_XNOR", "AST_REDUCE_BOOL", "AST_LOGIC_AND",
             "AST_LOGIC_OR", "AST_LOGIC_NOT"}


@dataclass
class _Node:
    kind: str
    line: str                   # file:line
    rest: str
    children: list[_Node] = field(default_factory=list)

    @property
    def name(self) -> str:
        found = _STR.search(self.rest)
        return found.group(1) if found else ""


def _tree(dump: str) -> list[_Node]:
    """The modules of a `read_verilog -dump_ast1` output."""
    out: list[_Node] = []
    above: list[tuple[int, _Node]] = []
    for text in dump.splitlines():
        found = _NODE.match(text)
        if not found:
            continue
        node = _Node(*found.group(2, 3, 4))
        depth = len(found.group(1))
        while above and above[-1][0] >= depth:
            above.pop()
        if above:
            above[-1][1].children.append(node)
        if node.kind == "AST_MODULE":
            out.append(node)
        above.append((depth, node))
    return out


def _signed_accesses(module: _Node) -> set[tuple[str, str]]:
    """(array, file:line) of every access with a signed index."""
    signed, arrays, out = set(), set(), set()

    def declare(node):
        if node.kind in _PARAMETERS or (node.kind in _DECLARED and " signed" in node.rest):
            signed.add(node.name)       # a parameter may take the sign of its value
        if node.kind == "AST_MEMORY" or (
                node.kind == "AST_WIRE" and sum("RANGE" in c.kind for c in node.children) > 1):
            arrays.add(node.name)
        for child in node.children:
            declare(child)

    def is_signed(node):
        if node.kind in _UNSIGNED:
            return False
        if node.kind == "AST_IDENTIFIER":
            bits = bool(node.children) and (
                node.name not in arrays or node.children[0].kind == "AST_MULTIRANGE")
            return node.name in signed and not bits
        if node.kind == "AST_CONSTANT":
            return " signed" in node.rest
        if node.kind == "AST_FCALL":
            return node.name in signed or node.name.startswith("\\$")
        if node.kind in _SHIFTS:
            return is_signed(node.children[0])
        if node.kind == "AST_TERNARY":
            return all(is_signed(c) for c in node.children[1:])
        if node.kind in _ARITHMETIC:
            return all(is_signed(c) for c in node.children)
        return True                     # AST_TO_SIGNED, and what is not known here

    def visit(node, lines):
        if "ASSIGN" in node.kind:
            lines = lines | {node.line}
        if node.kind == "AST_IDENTIFIER" and node.name in arrays and any(
                is_signed(index) for rng in node.children
                for part in (rng.children if rng.kind == "AST_MULTIRANGE" else [rng])
                for index in part.children[:1]):
            out.update((node.name.lstrip("\\"), at) for at in lines | {node.line})
        for child in node.children:
            visit(child, lines)

    declare(module)
    visit(module, frozenset())
    return out


def _accesses(mod: rtlil.Module, known: dict[str, str]) -> list[tuple[str, str, int]]:
    """(array, file:line, address width) of every access whose index can change."""
    out, fixed = [], set()
    values: dict[str, list[str]] = {}
    for line in (text for proc in mod.processes for text in proc):
        pair = rtlil.assignment(line)
        if pair:
            target = known.get(pair[0], pair[0])
            if "_ADDR[" in target:
                values.setdefault(re.sub(r"^\$\d+(\$memwr\$.*_ADDR)\[.*$", r"\1", target),
                                  []).append(pair[1])
    for wire, assigned in values.items():
        real = [v for v in assigned if not known.get(v, v).startswith("$")
                or "$memwr$" not in known.get(v, v)]
        if real and all(isinstance(b, str) for v in real for b in mod.bits(v)):
            fixed.add(wire)
    for wire, width in mod.widths.items():
        name = known.get(wire, wire)
        if name.startswith("$memwr$") and name.endswith("_ADDR") and name not in fixed:
            found = _WRITE.match(name)
            out.append((found.group(1), found.group(2), width) if found else ("", "", width))
    for (kind, pins), params in zip(mod.cells, mod.params, strict=True):
        if kind == "$memrd":
            bits = mod.bits(pins["ADDR"])
            found = _READ.match(known.get(pins["DATA"], pins["DATA"]))
            if any(not isinstance(b, str) for b in bits):
                out.append((params["MEMID"].strip('"').replace("\\", ""),
                            found.group(1) or found.group(2) if found else "", len(bits)))
    return out


def misplaced(netlist: str, written: str, parsed: str) -> tuple[str, str]:
    """(array, what goes wrong with its index), or ("", "").

    `netlist`: as read; `written`: read with -nomem2reg, so with every array
    still a memory; `parsed`: the -dump_ast1 output of that read.

    Cut: a memory that became registers, as one with an async reset does, takes
    only the index bits it needs. Signed: the address is taken as unsigned, so
    -1 is the highest number of its width, a real word unless there are fewer.
    """
    now = rtlil.names(netlist)
    after = {now.get(m.name, m.name): {now.get(w, w).lstrip("\\") for w in m.memories}
             for m in rtlil.modules(netlist)}
    signed = {access for module in _tree(parsed) for access in _signed_accesses(module)}
    known = rtlil.names(written)
    for mod in rtlil.modules(written):
        left = after.get(known.get(mod.name, mod.name), set())
        words = {known.get(m, m).lstrip("\\"): size for m, size in mod.memories.items()}
        for mem, line, width in _accesses(mod, known):
            size = words.get(mem)
            if size is None:
                return mem or "an array", "unknown"
            if mem not in left and width > max(1, (size - 1).bit_length()):
                return mem, "cut"
            if (not line or (mem.split(".")[-1], line) in signed) and 2 ** (width - 1) < size:
                return mem, "signed"
    return "", ""
