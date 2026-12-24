# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Find registers whose reader may see the old or the new value.

A `=` in a clocked block takes effect at once. Another block that runs at the
same clock edge then reads the old value or the new one, depending on which of
the two a simulator runs first, and the language leaves that open. A netlist
always has the old one, so a proof would cover one of the two behaviours.

The parsed text says what each block writes with `=`, the flat netlist who
reads it, also through an `assign` or a port.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

import rtlil
import sv_ast
import sv_feedback
import verilog_arrays

Bit = tuple[str, int]                   # of a memory: ("memory NAME", 0)

_EDGES = {"posedge": True, "negedge": False, "edge": None}
_INVERTS = {"$not", "$_NOT_", "$logic_not"}
_COPIES = {"$buf", "$pos", "$_BUF_"}
_BITWISE = _INVERTS - {"$logic_not"} | _COPIES | {"$and", "$or", "$xor", "$xnor", "$mux", "$bwmux"}
_OUTPUTS = ("Y", "Q", "DATA", "RD_DATA")
_NOT_READ = {*_OUTPUTS, "CLK", "WR_CLK", "RD_CLK"}


@dataclass
class _Block:
    """A clocked block, or one register of it."""

    place: str = ""                     # file:line.column of the block, if known
    clocks: list[tuple[Bit, bool | None]] = field(default_factory=list)
    reads: set[Bit] = field(default_factory=set)
    writes: set[Bit] = field(default_factory=set)


class _Netlist:
    """What drives each bit of a flat netlist, back to its registers."""

    def __init__(self, text: str):
        # Black boxes stay modules of their own.
        self.mod = next(m for m in rtlil.modules(text) if m.top)
        self.numbered = rtlil.names(text)
        self.same: dict[Bit, tuple[Bit, bool]] = {}     # driver, and whether it inverts
        self.inputs: dict[Bit, set[Bit]] = {}
        self.made_in: dict[Bit, list] = {}              # bodies of combinational processes
        self.blocks: list[_Block] = []
        for left, right in self.mod.connects:
            self._copy(left, right)
        for (kind, ports), params in zip(self.mod.cells, self.mod.params, strict=True):
            self._cell(kind, ports, params)
        for lines, place in zip(self.mod.processes, self.mod.places, strict=True):
            self._process(lines, place)

    def _bits(self, sig: str) -> list[Bit]:
        return [b for b in self.mod.bits(sig) if not isinstance(b, str)]

    def _copy(self, left: str, right: str, inverts: bool = False) -> None:
        for a, b in zip(reversed(self.mod.bits(left)), reversed(self.mod.bits(right)),
                        strict=False):
            if not isinstance(a, str) and not isinstance(b, str):
                self.inputs.setdefault(a, set()).add(b)
                self.same[a] = b, inverts

    def _memory(self, name: str) -> Bit:
        return "memory " + self.numbered.get(name, name).strip('"').replace("\\", ""), 0

    def _cell(self, kind: str, ports: dict[str, str], params: dict[str, str]) -> None:
        read = {b for port, sig in ports.items() if port not in _NOT_READ
                for b in self._bits(sig)}
        if "MEMID" in params:
            memory = self._memory(params["MEMID"])
            read.add(memory)
            if "memwr" in kind:
                self.blocks.append(_Block("", self._clock(ports["CLK"], params, "CLK_POLARITY"),
                                          read - {memory}, {memory}))
                return
        elif "dff" in kind or kind == "$check":
            clock = "TRG" if kind == "$check" else "CLK"
            if clock in ports:
                self.blocks.append(_Block(
                    "", self._clock(ports[clock], params, f"{clock}_POLARITY"), read,
                    set(self._bits(ports.get("Q", "")))))
            return
        elif kind in _COPIES | _INVERTS and len(self.mod.bits(ports["Y"])) \
                == len(self.mod.bits(ports["A"])):
            self._copy(ports["Y"], ports["A"], kind in _INVERTS)
            return
        for port in _OUTPUTS:
            wide = self.mod.bits(ports.get(port, ""))
            args = {p: self.mod.bits(s) for p, s in ports.items() if p not in _OUTPUTS}
            apart = kind in _BITWISE and all(
                len(a) == len(wide) for p, a in args.items() if p != "S" or kind == "$bwmux")
            for at, bit in enumerate(wide):
                if not isinstance(bit, str):
                    self.inputs.setdefault(bit, set()).update(
                        read if not apart else
                        {b for a in args.values() for b in (a if len(a) != len(wide) else [a[at]])
                         if not isinstance(b, str)})

    def _clock(self, sig: str, params: dict[str, str], polarity: str) -> list:
        # Without the parameter, or with one per bit, it may be either edge.
        rising = {"1'1": True, "1": True, "1'0": False, "0": False}.get(params.get(polarity, ""))
        return [(b, rising) for b in self._bits(sig)]

    def _process(self, lines: list[str], place: str) -> None:
        body, at = sv_feedback.parse_process(lines)
        block, latest = _Block(place), {}
        sync = ""
        for line in lines[at:]:
            word, _, rest = line.strip().partition(" ")
            if word == "sync":
                sync, _, signal = rest.partition(" ")
                if sync in _EDGES:
                    block.clocks += [(b, _EDGES[sync]) for b in self._bits(signal)]
            elif word == "memwr":
                name, _, values = rest.partition(" ")
                block.writes.add(self._memory(name))
                block.reads |= set(self._bits(values))
            elif sync != "init" and (pair := rtlil.assignment(line)):
                for a, b in zip(self.mod.bits(pair[0]), self.mod.bits(pair[1]), strict=False):
                    if not isinstance(a, str):
                        latest[a] = b
        for line in lines[:at]:
            if pair := rtlil.assignment(line):
                for bit in self._bits(pair[0]):
                    self.made_in.setdefault(bit, []).append(body)
        if not block.clocks:
            for a, b in latest.items():
                if not isinstance(b, str):
                    self.inputs.setdefault(a, set()).add(b)
            return
        block.writes |= set(latest)
        for line in lines[:at]:
            word, _, rest = line.strip().partition(" ")
            if pair := rtlil.assignment(line):
                block.reads |= {b for a, b in zip(*map(self.mod.bits, pair), strict=False)
                                if not isinstance(b, str) and not self._keeps(a, b)}
            elif word in ("switch", "case"):
                block.reads |= set(self._bits(rest.replace(" , ", " ")))
        # What the block tests itself is its reset, not its clock.
        clocks = [c for c in block.clocks if c[0] not in block.reads]
        block.clocks = clocks or block.clocks
        self.blocks.append(block)

    def _keeps(self, target: Bit | str, value: Bit) -> bool:
        """Whether this only hands on a value of the same register, as in
        `$1\\q[3:0] = \\q`: that is how a block leaves q alone."""
        def register(bit: Bit) -> Bit:
            name = self.numbered.get(bit[0], bit[0])
            temp = re.fullmatch(r"\$\d+(\\.*)\[\d+:\d+\]", name)
            return temp[1] if temp else name, bit[1]

        return not isinstance(target, str) and register(target) == register(value)

    def _drivers(self, bit: Bit) -> set[Bit]:
        out = set(self.inputs.get(bit, ()))
        for body in self.made_in.get(bit, ()):
            values: list[str] = []
            sv_feedback.values_of(self.mod, body, {bit}, values)
            out |= {b for sig in values for b in self._bits(sig)}
        return out

    def stored(self, reads: Iterable[Bit], registers: set[Bit]) -> set[Bit]:
        """The registers and memories these bits are computed from."""
        out, seen, todo = set(), set(), list(reads)
        while todo:
            bit = todo.pop()
            if bit in seen:
                continue
            seen.add(bit)
            if bit in registers:
                out.add(bit)
            else:
                todo += self._drivers(bit)
        return out

    def _origin(self, clock: tuple[Bit, bool | None]) -> tuple[Bit, bool | None]:
        bit, rising = clock
        seen = set()
        while bit in self.same and bit not in seen:
            seen.add(bit)
            bit, inverts = self.same[bit]
            rising = rising if rising is None or not inverts else not rising
        return bit, rising

    def may_coincide(self, one: _Block, other: _Block) -> bool:
        """Whether both may run at the same instant: always, but for opposite
        edges of one signal. Two clocks may well change together."""
        for a in map(self._origin, one.clocks):
            for b in map(self._origin, other.clocks):
                if a[0] != b[0] or None in (a[1], b[1]) or a[1] == b[1]:
                    return True
        return not (one.clocks and other.clocks)

    def name(self, bit: Bit) -> str:
        """Name with its scopes, as in the source if it is from there."""
        wire = bit[0]
        return wire[7:] if wire.startswith("memory ") else self.mod.source.get(
            wire, self.numbered.get(wire, wire).lstrip("\\")).replace(" ", ".")


def _find(net: _Netlist, at_once: Callable[[_Block, Bit], bool],
          together: Callable[[_Block, _Block, Bit], bool]) -> str:
    """Name of a register that has a race, or "". `at_once`: whether this block
    writes the bit with `=`; `together`: whether two blocks are really one."""
    writers: dict[Bit, list[_Block]] = {}
    for block in net.blocks:
        for bit in block.writes:
            writers.setdefault(bit, []).append(block)
    risky = {bit: some for bit, blocks in writers.items()
             if (some := [b for b in blocks if at_once(b, bit)])}
    found = {net.name(bit) for reader in net.blocks if risky
             for bit in net.stored(reader.reads, set(writers)) & set(risky)
             for writer in risky[bit]
             if writer is not reader and not together(writer, reader, bit)
             and net.may_coincide(writer, reader)}
    return min(found, default="")


# --- Verilog ------------------------------------------------------------------
def _plain(name: str) -> str:
    """A name without its scopes and the index of a word."""
    return re.sub(r"(?:\[[^\]]*\])+$", "", name.lstrip("\\").rpartition("::")[2]) \
        .rpartition(".")[2]


def _under(node, kinds: set[str]):
    for child in node.children:
        if child.kind in kinds:
            yield child
        yield from _under(child, kinds)


def _targets(node):
    """The names an assignment writes; not those in an index."""
    if node.kind == "AST_IDENTIFIER":
        yield _plain(node.name)
    else:
        for child in node.children:
            yield from _targets(child)


def verilog_writes(parsed: str) -> dict[str, set[str]]:
    """Place of each clocked block -> what it writes with `=`, from a
    `read_verilog -dump_ast1` output."""
    trees = verilog_arrays.parse_tree(parsed)

    def writes(node) -> set[str]:
        return {n for a in _under(node, {"AST_ASSIGN_EQ"}) for n in _targets(a.children[0])}

    # Which subroutine is called is not worth finding out.
    subs = {n for t in trees for s in _under(t, {"AST_TASK", "AST_FUNCTION"}) for n in writes(s)}
    out: dict[str, set[str]] = {}
    for block in (b for t in trees for b in _under(t, {"AST_ALWAYS"})):
        if any(c.kind in ("AST_POSEDGE", "AST_NEGEDGE") for c in block.children):
            calls = any(not c.name.startswith("\\$") for c in _under(block, {"AST_TCALL", "AST_FCALL"}))
            out.setdefault(block.span, set()).update(writes(block), subs if calls else ())
    return out


def in_verilog(netlist: str, writes: dict[str, set[str]]) -> str:
    """Name of a register that has a race, or "". `netlist`: flat, before `proc`."""
    net, anywhere = _Netlist(netlist), set().union(*writes.values())

    def at_once(block: _Block, bit: Bit) -> bool:
        return _plain(net.name(bit)) in writes.get(block.place, anywhere)

    return _find(net, at_once, lambda *_: False)


# --- SystemVerilog ------------------------------------------------------------
def _indexes(name: str) -> list[tuple[str, str]]:
    return [(part.partition("[")[0], part.partition("[")[2]) for part in name.split(".")]


def in_systemverilog(netlist: str, writes: sv_ast.ClockedWrites) -> str:
    """Name of a register that has a race, or "". `netlist`: flat, after `proc`.

    It has one cell per register here, so two of them may be of one block.
    """
    net = _Netlist(netlist)

    def signals(name: str) -> set[int]:
        path = sv_ast.without_indexes(name)
        return writes.paths.get(path) or writes.names.get(path.rpartition(".")[2], set())

    def at_once(_block: _Block, bit: Bit) -> bool:
        found = signals(net.name(bit))
        return not found or bool(found & writes.at_once)    # not known: it may be

    def together(writer: _Block, reader: _Block, bit: Bit) -> bool:
        if bit in reader.writes:
            return True                     # it keeps its value
        one = net.name(bit)
        for other in {net.name(b) for b in reader.writes} or {""}:
            blocks = []
            for name in (one, other):
                by = [writes.blocks.get(s, set()) for s in signals(name)]
                if not by or any(len(b) != 1 for b in by):
                    return False            # several blocks write parts of it
                blocks.append(set().union(*by))
            if not blocks[0] & blocks[1]:
                return False
            for a, b in zip(_indexes(one)[:-1], _indexes(other)[:-1], strict=False):
                if a[0] != b[0]:
                    break
                if a != b:
                    return False            # the same block, generated twice
        return True

    return _find(net, at_once, together)
