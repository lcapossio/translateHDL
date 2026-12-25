# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Array accesses that read_verilog aims at another word than simulation.

Simulation ignores a write outside an array and reads x there. read_verilog
cuts or reinterprets some of those indexes, so they hit a word that exists.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

import rtlil

_WRITE = re.compile(r"\$memwr\$\\(.+)\$\d+_ADDR$")
# The data wire of a read, as 0.63 and as 0.72 name it.
_READ = re.compile(r"\$memrd\$(\\.+)\$\d+_DATA$|\$(.+)\$memrd\$\d+\$\\.+_DATA$")
_NODE = re.compile(r"^( *)(AST_\w+) <((.*?:\d+)\.\d+-[\d.]+)>(.*)$")
# An escaped name may have a ' of its own, but no space.
_STR = re.compile(r" str='(\\\S+(?='(?:\s|$))|.*?)'")
# The sign of these comes from their operands, that of a shift from the first one.
_ARITHMETIC = {"AST_ADD", "AST_SUB", "AST_MUL", "AST_DIV", "AST_MOD", "AST_BIT_AND",
               "AST_BIT_OR", "AST_BIT_XOR", "AST_BIT_XNOR", "AST_BIT_NOT", "AST_POS", "AST_NEG"}
_SHIFTS = {"AST_SHIFT_LEFT", "AST_SHIFT_RIGHT", "AST_SHIFT_SLEFT", "AST_SHIFT_SRIGHT", "AST_POW"}
_DECLARED = {"AST_WIRE", "AST_MEMORY", "AST_GENVAR", "AST_AUTOWIRE", "AST_STRUCT_ITEM",
             "AST_STRUCT", "AST_UNION"}
_PARAMETERS = {"AST_PARAMETER", "AST_LOCALPARAM", "AST_ENUM_ITEM"}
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
    span: str = ""              # file:line.column-line.column

    @property
    def name(self) -> str:
        found = _STR.search(self.rest)
        return found.group(1) if found else ""


def parse_tree(dump: str) -> list[_Node]:
    """The modules of a `read_verilog -dump_ast1` output."""
    out: list[_Node] = []
    above: list[tuple[int, _Node]] = []
    for text in dump.splitlines():
        found = _NODE.match(text)
        if not found:
            continue
        node = _Node(*found.group(2, 4, 5), span=found.group(3))
        depth = len(found.group(1))
        while above and above[-1][0] >= depth:
            above.pop()
        if above:
            above[-1][1].children.append(node)
        if node.kind == "AST_MODULE":
            out.append(node)
        above.append((depth, node))
    return out


def _short(name: str) -> str:
    """A name without its scopes: before elaboration, `g.f` is declared as `f`."""
    return name.lstrip("\\").rpartition("::")[2].rpartition(".")[2]


def _parts(node: _Node) -> list[_Node]:
    """The ranges after a name, in order."""
    return [part for child in node.children if child.kind in ("AST_RANGE", "AST_MULTIRANGE")
            for part in (child.children if child.kind == "AST_MULTIRANGE" else [child])]


_ANY = (-math.inf, math.inf)


class _Design:
    """What the parsed text says about the indexes in one module.

    A name declared more than once (in several scopes) has every property that
    one of its declarations has; one that is not declared here has the worst.
    """

    def __init__(self, module: _Node, types: dict[str, _Node]):
        self.types = types
        self.declared: dict[str, list[_Node]] = {}
        self.values: dict[str, set[int | None]] = {}
        self.loops: dict[str, tuple] = {}       # variables of the loops around a node
        self._declare(module)
        self.module = module

    def _declare(self, node: _Node) -> None:
        for child in node.children:
            if child.kind in _DECLARED | _PARAMETERS:
                self.declared.setdefault(_short(child.name), []).append(child)
            if child.kind != "AST_TYPEDEF":
                self._declare(child)
        for child in node.children:     # a value may use a parameter declared before it
            if child.kind in _PARAMETERS and child.children:
                self.values.setdefault(_short(child.name), set()).add(self.value(child.children[0]))

    # --- names ----------------------------------------------------------------
    def is_constant(self, name: str) -> bool:
        """Whether elaboration replaces this name by a number."""
        name = _short(name)
        found = self.declared.get(name, ())
        return name in self.loops or bool(found) and all(
            d.kind in _PARAMETERS | {"AST_GENVAR"} for d in found)

    def _signed_type(self, node: _Node, seen: frozenset = frozenset()) -> bool:
        if " signed" in node.rest:
            return True
        for child in node.children:
            if child.kind == "AST_WIRETYPE":
                known = self.types.get(_short(child.name))
                if known is None or child.name in seen or any(
                        self._signed_type(c, seen | {child.name}) for c in known.children):
                    return True
            elif child.kind in _DECLARED and self._signed_type(child, seen):
                return True
        return False

    def signed_name(self, name: str) -> bool:
        # A parameter may take the sign of its value.
        found = self.declared.get(_short(name), ())
        return not found or any(d.kind in _PARAMETERS or self._signed_type(d) for d in found)

    def dimensions(self, name: str) -> int:
        """How many indexes select one word of this array; 0 if it is none."""
        out = 0
        for node in self.declared.get(_short(name), ()):
            ranges = [c for c in node.children if "RANGE" in c.kind]
            if node.kind == "AST_MEMORY" or (node.kind == "AST_WIRE" and len(ranges) > 1):
                out = max(out, len(_parts(_Node("", "", "", ranges[-1:]))))
        return out

    def _size(self, rng: _Node) -> int | None:
        ends = [self.value(c) for c in rng.children]
        if None in ends or not ends:
            return None
        return abs(ends[0] - ends[-1]) + 1 if len(ends) > 1 else ends[0]

    def words(self, name: str) -> tuple[int, int] | None:
        """(lowest, highest) index of each dimension of an array, or None."""
        found = {tuple(self._ends(part) for part in _parts(_Node("", "", "", [
            c for c in node.children if "RANGE" in c.kind][-1:])))
            for node in self.declared.get(_short(name), ())}
        return found.pop() if len(found) == 1 else None

    def misses_bits(self, node: _Node) -> bool:
        """Whether Yosys may write other bits of a word of a memory than simulation
        does: it counts them from 0 up, whatever the range of the word is."""
        parts = _parts(node)[self.dimensions(node.name):]
        for decl in self.declared.get(_short(node.name), ()) if parts else ():
            ranges = [c for c in decl.children if "RANGE" in c.kind]
            if len(ranges) < 2:             # a word of one bit, or no array
                continue
            ends = [self.value(c) for c in ranges[0].children]
            if ranges[0].kind == "AST_MULTIRANGE" or len(ends) != 2 or None in ends \
                    or ends[0] < ends[1]:
                return True
            if ends[1] != 0 and not self.constant(parts[0]) and not (
                    min(self.bounds(c)[0] for c in parts[0].children) >= ends[1]
                    and max(self.bounds(c)[1] for c in parts[0].children) <= ends[0]):
                return True
        return False

    def _ends(self, rng: _Node) -> tuple[int, int] | None:
        ends = [self.value(c) for c in rng.children]
        if None in ends or not ends:
            return None
        return (min(ends), max(ends)) if len(ends) > 1 else (0, ends[0] - 1)

    # --- expressions ----------------------------------------------------------
    def is_signed(self, node: _Node) -> bool:
        if node.kind in _UNSIGNED:
            return False
        if node.kind == "AST_IDENTIFIER":
            return self.signed_name(node.name) \
                and len(_parts(node)) <= self.dimensions(node.name)
        if node.kind == "AST_CONSTANT":
            return " signed" in node.rest
        if node.kind == "AST_FCALL":
            return node.name.startswith("\\$") or self.signed_name(node.name)
        if node.kind in _SHIFTS | {"AST_SELFSZ"}:
            return self.is_signed(node.children[0])
        if node.kind == "AST_TERNARY":
            return all(self.is_signed(c) for c in node.children[1:])
        if node.kind in _ARITHMETIC:
            return all(self.is_signed(c) for c in node.children)
        return True                     # AST_TO_SIGNED, and what is not known here

    def constant(self, node: _Node) -> bool:
        """Whether elaboration turns this expression into a number."""
        if node.kind == "AST_IDENTIFIER" and not self.is_constant(node.name):
            return False
        if node.kind == "AST_FCALL" and not node.name.startswith("\\$"):
            return False
        return all(self.constant(c) for c in node.children)

    def value(self, node: _Node) -> int | None:
        low, high = self.bounds(node)
        return int(low) if low == high else None

    def width(self, node: _Node) -> int | None:
        """How many bits this expression has by itself; None if not known."""
        kind, args = node.kind, node.children
        if kind == "AST_CONSTANT":
            size = re.search(r"\((\d+)\)", node.rest)
            return int(size.group(1)) if size else None
        if kind == "AST_IDENTIFIER":
            parts = _parts(node)[self.dimensions(node.name):]
            if parts:
                return self._size(parts[0]) if len(parts[0].children) > 1 else 1
            if self.is_constant(node.name):
                return 32
            sizes = set()
            for decl in self.declared.get(_short(node.name), ()):
                ranges = [c for c in decl.children if "RANGE" in c.kind]
                if decl.kind not in ("AST_WIRE", "AST_MEMORY") \
                        or any(c.kind == "AST_WIRETYPE" for c in decl.children) \
                        or (ranges and ranges[0].kind == "AST_MULTIRANGE"):
                    return None
                sizes.add(self._size(ranges[0]) if ranges else 1)
            return sizes.pop() if len(sizes) == 1 else None
        if kind == "AST_SELFSZ" or kind in _SHIFTS:
            return self.width(args[0])
        if kind == "AST_TERNARY":
            args = args[1:]
        elif kind == "AST_CONCAT":
            sizes = [self.width(c) for c in args]
            return None if None in sizes else sum(sizes)
        elif kind in _UNSIGNED:
            return 1 if kind not in ("AST_REPLICATE", "AST_TO_UNSIGNED") else None
        elif kind not in _ARITHMETIC:
            return None
        sizes = [self.width(c) for c in args]
        return None if None in sizes else max(sizes)

    def bounds(self, node: _Node) -> tuple[float, float]:
        """The smallest and largest value; below 0 for an unsigned expression
        that may have wrapped around as a number of 32 bits or more."""
        kind, args = node.kind, node.children
        if kind == "AST_CONSTANT":
            bits = re.search(r"bits='([01xz]*)'", node.rest)
            if not bits or not re.fullmatch("[01]+", bits.group(1)):
                return _ANY
            text = bits.group(1)
            val = int(text, 2)
            if text[0] == "1" and " signed" in node.rest:
                val -= 1 << len(text)
            return val, val
        if kind == "AST_IDENTIFIER" and not _parts(node):
            name = _short(node.name)
            if name in self.loops:
                return self.loops[name]
            if self.is_constant(name):
                vals = self.values.get(name, {None})
                return _ANY if None in vals else (min(vals), max(vals))
        if kind == "AST_SELFSZ":
            return self.bounds(args[0])
        if kind == "AST_FCALL" and node.name == "\\$clog2" and args:
            low, high = self.bounds(args[0])
            return (max(0, int(low) - 1).bit_length(),) * 2 if low == high else (0, 64)
        size, signed = self.width(node), self.is_signed(node)
        top = math.inf if size is None else (1 << size) - 1
        natural = (-math.inf, math.inf) if signed and size is None else \
            (-(1 << size - 1), (1 << size - 1) - 1) if signed and size else (0, top)
        ends = [self.bounds(c) for c in args]
        out = None
        if kind == "AST_ADD":
            out = ends[0][0] + ends[1][0], ends[0][1] + ends[1][1]
        elif kind == "AST_SUB":
            out = ends[0][0] - ends[1][1], ends[0][1] - ends[1][0]
        elif kind == "AST_NEG":
            out = -ends[0][1], -ends[0][0]
        elif kind in ("AST_MUL", "AST_SHIFT_LEFT", "AST_SHIFT_SLEFT", "AST_POW") \
                and min(ends[0][0], ends[1][0]) >= 0 and (
                    kind == "AST_MUL" or ends[1][1] <= 64):
            if kind == "AST_MUL":
                out = tuple(0 if 0 in (a, b) else a * b for a, b in zip(*ends, strict=True))
            elif kind == "AST_POW":
                out = ends[0][0] ** ends[1][0], ends[0][1] ** ends[1][1]
            else:
                out = ends[0][0] * 2 ** ends[1][0], ends[0][1] * 2 ** ends[1][1]
        elif kind == "AST_MOD" and ends[0][0] >= 0 and ends[1][0] > 0:
            return 0, min(ends[0][1], ends[1][1] - 1)
        elif kind == "AST_DIV" and ends[0][0] >= 0 and ends[1][0] == ends[1][1] > 0:
            return ends[0][0] // ends[1][0], ends[0][1] // ends[1][0]
        elif kind == "AST_BIT_AND" and min(ends[0][0], ends[1][0]) >= 0:
            return 0, min(ends[0][1], ends[1][1])
        elif kind == "AST_CONCAT" and size is not None:
            low = high = at = 0         # the last part comes first
            for part, (least, most) in zip(args, ends, strict=True):
                bits = self.width(part)
                fits = least >= 0 and most < 1 << bits
                low += (least if fits else 0) << at
                high += (most if fits else (1 << bits) - 1) << at
                at += bits
            return low, high
        elif kind == "AST_TERNARY":
            return min(e[0] for e in ends[1:]), max(e[1] for e in ends[1:])
        if out is None:
            return natural
        if out[1] > natural[1] or (out[0] < natural[0] and size is not None and size < 32):
            # It may wrap. With few bits that leaves a large number; with 32
            # or more, one that a wider sum takes back to 0 and above.
            return min(natural[0], out[0] if size is None or size >= 32 else 0), natural[1]
        return out

    # --- walk -----------------------------------------------------------------
    def walk(self):
        """(name with ranges, is it written, file:line of it and its assignment)"""
        yield from self._walk(self.module, frozenset(), False)

    def _walk(self, node: _Node, lines: frozenset, target: bool):
        if node.kind == "AST_FOR" and len(node.children) > 2:
            yield from self._walk_loop(node, lines)
            return
        if node.kind == "AST_IDENTIFIER":
            yield node, target, lines | {node.line}
            target = False
        if "ASSIGN" in node.kind and node.kind != "AST_ASSIGN_PATTERN":
            lines = lines | {node.line}
            for i, child in enumerate(node.children):
                yield from self._walk(child, lines, i == 0)
            return
        for child in node.children:
            yield from self._walk(child, lines, target and node.kind == "AST_CONCAT")

    def _walk_loop(self, node: _Node, lines: frozenset):
        """Yosys unrolls a loop, so its variable is a number in the body."""
        start, stop, step, *_ = node.children
        name = _short(start.children[0].name) if start.children else ""
        first = self.value(start.children[1]) if len(start.children) > 1 else None
        low, high = _ANY
        moved = step.children[1] if len(step.children) > 1 else None
        by = self.value(moved.children[1]) if moved and len(moved.children) > 1 else None
        up = moved is not None and moved.kind == "AST_ADD" and by is not None and by > 0
        down = moved is not None and moved.kind == "AST_SUB" and by is not None and by > 0
        limit = self.value(stop.children[1]) if len(stop.children) > 1 else None
        if first is not None and up:
            low = first
            if limit is not None and stop.kind in ("AST_LT", "AST_LE"):
                high = max(first, limit - (stop.kind == "AST_LT"))
        elif first is not None and down:
            high = first
            if limit is not None and stop.kind in ("AST_GT", "AST_GE"):
                low = min(first, limit + (stop.kind == "AST_GT"))
        outer = dict(self.loops)
        self.loops[name] = low, high
        for child in node.children:
            yield from self._walk(child, lines, False)
        self.loops = outer


def _type_names(trees: list[_Node]) -> dict[str, _Node]:
    out: dict[str, _Node] = {}

    def collect(node):
        if node.kind == "AST_TYPEDEF":
            out[_short(node.name)] = node
        for child in node.children:
            collect(child)

    for tree in trees:
        collect(tree)
    return out


def _line_of(text: str, lines: dict[str, str]) -> tuple[str, str]:
    """(array, file:line) of a cell name `f$file:line`, or ("", "")."""
    at = text.find("$")
    while at >= 0:
        if text[at + 1:] in lines:
            return text[:at], lines[text[at + 1:]]
        at = text.find("$", at + 1)
    return "", ""


def _as_named(line: str) -> str:
    """How Yosys writes file:line inside the name of a cell."""
    return line.replace(" ", "$20")


def _accesses(mod: rtlil.Module, known: dict[str, str],
              lines: dict[str, str]) -> list[tuple[str, str, int]]:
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
            out.append((*_line_of(found.group(1) if found else "", lines), width))
    for (kind, pins), params in zip(mod.cells, mod.params, strict=True):
        if kind == "$memrd":
            bits = mod.bits(pins["ADDR"])
            found = _READ.match(known.get(pins["DATA"], pins["DATA"]))
            at = (found.group(1) or f"${found.group(2)}") if found else ""
            if any(not isinstance(b, str) for b in bits):
                out.append((params["MEMID"].strip('"').replace("\\", ""),
                            _line_of(at, lines)[1], len(bits)))
    return out


def low_write(parsed: str) -> str:
    """The first vector written by a `[base -: n]` or `[base +: n]` that may
    reach below bit 0. Yosys counts in unsigned numbers there, so the bits from
    0 up are lost with the others; simulation still writes them."""
    if "AST_SELFSZ" not in parsed:      # Yosys marks the base of these with it
        return ""
    trees = parse_tree(parsed)
    types = _type_names(trees)
    for tree in trees:
        design = _Design(tree, types)
        for node, written, _ in design.walk():
            for part in _parts(node) if written else ():
                if len(part.children) == 2 and not design.constant(part) \
                        and not all(design.is_signed(c) for c in part.children) \
                        and min(design.bounds(c)[0] for c in part.children) < 0:
                    return node.name.lstrip("\\")
    return ""


def misplaced(netlist: str, written: str, parsed: str) -> tuple[str, str]:
    """(array, what goes wrong with its index), or ("", "").

    `netlist`: as read; `written`: read with -nomem2reg, so with every array
    still a memory, or "" if Yosys cannot (an array of wires); `parsed`: the
    -dump_ast1 output of a read.

    Cut: a memory that became registers, as one with an async reset does, takes
    only the index bits it needs. Signed: the address is taken as unsigned, so
    -1 is the highest number of its width, a real word unless there are fewer.
    Inner: Yosys counts the words of an array with several dimensions through,
    so an inner index past its end is a word of the next row.
    Word: see _Design.misses_bits; only a memory that stays one has this.
    """
    now = rtlil.names(netlist)
    after = {now.get(m.name, m.name): {now.get(w, w).lstrip("\\") for w in m.memories}
             for m in rtlil.modules(netlist)}
    kept = {_short(m) for left in after.values() for m in left}
    signed, lines = set(), {}
    trees = parse_tree(parsed)
    types = _type_names(trees)
    for tree in trees:
        design = _Design(tree, types)
        for node, target, at in design.walk():
            name, count = _short(node.name), design.dimensions(node.name)
            if target and name in kept and design.misses_bits(node):
                return name, "word"
            lines |= {_as_named(line): line for line in at}
            indexes = [part.children[0] for part in _parts(node)[:count] if part.children]
            sizes = design.words(node.name) or [None] * count
            if len(sizes) != count:
                sizes = [None] * count
            inside = [ends is not None and ends[0] <= design.bounds(index)[0]
                      and design.bounds(index)[1] <= ends[1]
                      for index, ends in zip(indexes, sizes, strict=False)]
            open_ = [not ok and not design.constant(index)
                     for index, ok in zip(indexes, inside, strict=True)]
            if any(open_[1:]):
                return name, "inner"
            if open_[:1] == [True] and design.is_signed(indexes[0]):
                signed.update((name, line) for line in at)
            if written or not open_[:1] == [True]:
                continue
            # Without that netlist the text must do.
            width = design.width(indexes[0])
            if count > 1 or width is None or sizes[0] is None:
                return name, "unknown"
            size = sizes[0][1] - sizes[0][0] + 1
            if name not in kept and width > max(1, (size - 1).bit_length()):
                return name, "cut"
            if design.is_signed(indexes[0]) and 2 ** (width - 1) < size:
                return name, "signed"
    known = rtlil.names(written)
    for mod in rtlil.modules(written) if written else ():
        left = after.get(known.get(mod.name, mod.name), set())
        words = {known.get(m, m).lstrip("\\"): size for m, size in mod.memories.items()}
        for mem, line, width in _accesses(mod, known, lines):
            size = words.get(mem)
            if size is None:
                return mem or "an array", "unknown"
            if mem not in left and width > max(1, (size - 1).bit_length()):
                return mem, "cut"
            if (not line or (_short(mem), line) in signed) and 2 ** (width - 1) < size:
                return mem, "signed"
    return "", ""
