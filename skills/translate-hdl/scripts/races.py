# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Find registers whose reader may see the old or the new value.

A `=` in a clocked block takes effect at once. Another block that runs at the
same clock edge then reads the old value or the new one, depending on which of
the two a simulator runs first, and the language leaves that open. A netlist
always has the old one, so a proof would cover one of the two behaviours.

The parsed text says what each block writes with `=`, the flat netlist who
reads it, also through an `assign` or a port. An event also tells a value: a
block that runs at `posedge rst` sees a 1 there, so what it then does not read
is no race.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field

import rtlil
import sv_ast
import sv_feedback
import verilog_arrays

Bit = tuple[str, int]                   # of a memory: ("memory NAME", 0)
Event = tuple[Bit, "bool | None"]       # a signal and its edge; None: either
Known = dict[Bit, bool]

_EDGES = {"posedge": True, "negedge": False, "edge": None}
_INVERTS = {"$not", "$_NOT_", "$logic_not"}
_COPIES = {"$buf", "$pos", "$_BUF_"}
_BITWISE = _INVERTS - {"$logic_not"} | _COPIES | {"$and", "$or", "$xor", "$xnor", "$mux", "$bwmux"}
_OUTPUTS = ("Y", "Q", "DATA", "RD_DATA")
_NOT_READ = {*_OUTPUTS, "CLK", "WR_CLK", "RD_CLK"}
_MOST_LEAVES = 12                       # of a gated clock, to try every value


@dataclass
class _Block:
    """A clocked block, or one register of it."""

    place: str = ""                     # file:line.column of the block, if known
    clocks: list[Event] = field(default_factory=list)   # and asynchronous resets
    reads: set[Bit] = field(default_factory=set)
    writes: set[Bit] = field(default_factory=set)
    reset: Event | None = None          # of a register: while this holds,
    loads: set[Bit] = field(default_factory=set)        # it reads only these
    body: list | None = None            # of a process, with what else it reads
    also: set[Bit] = field(default_factory=set)


class _Netlist:
    """What drives each bit of a flat netlist, back to its registers."""

    def __init__(self, text: str):
        # Black boxes stay modules of their own.
        self.mod = next(m for m in rtlil.modules(text) if m.top)
        self.numbered = rtlil.names(text)
        self.same: dict[Bit, tuple[Bit, bool]] = {}     # driver, and whether it inverts
        self.inputs: dict[Bit, set[Bit]] = {}
        self.made_in: dict[Bit, list] = {}              # bodies of processes
        self.gates: dict[Bit, tuple[str, dict[str, list], int]] = {}    # kind, inputs, bit of it
        self.updated: set[Bit] = set()                  # by a combinational process
        self.latches: dict[Bit, Event] = {}             # when they are open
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
            events = self._clock(ports.get(clock, ""), params, f"{clock}_POLARITY")
            # A $check without a trigger is an `always @*`: it has no instant of its own.
            if clock in ports and (events or kind != "$check"):
                resets = {p: self._clock(ports[p], params, f"{p}_POLARITY")
                          for p in ("ARST", "ALOAD", "SET", "CLR") if p in ports}
                reset = [*resets.get("ARST", ()), *resets.get("ALOAD", ())]
                self.blocks.append(_Block(
                    "", events + [e for some in resets.values() for e in some], read,
                    set(self._bits(ports.get("Q", ""))), reset[0] if reset else None,
                    set(self._bits(ports.get("AD", "")))))
            return
        elif kind in _COPIES | _INVERTS and len(self.mod.bits(ports["Y"])) \
                == len(self.mod.bits(ports["A"])):
            self._copy(ports["Y"], ports["A"], kind in _INVERTS)
            return
        for port in _OUTPUTS:
            wide = self.mod.bits(ports.get(port, ""))
            args = {p: self.mod.bits(s) for p, s in ports.items() if p not in _OUTPUTS}
            # Two signed operands are extended with their sign, which _gate does not do.
            extends = len({len(args[p]) for p in "AB" if p in args}) > 1 and all(
                params.get(f"{p}_SIGNED", "0")[-1] == "1" for p in "AB")
            for at, bit in enumerate(reversed(wide)):
                if isinstance(bit, str):
                    continue
                if kind == "$dlatch":
                    self.latches[bit] = next(iter(self._clock(ports["EN"], params, "EN_POLARITY")),
                                             (bit, None))
                elif not extends:
                    self.gates[bit] = kind, args, at
            apart = kind in _BITWISE and all(
                len(a) == len(wide) for p, a in args.items() if p != "S" or kind == "$bwmux")
            for at, bit in enumerate(wide):
                if not isinstance(bit, str):
                    self.inputs.setdefault(bit, set()).update(
                        read if not apart else
                        {b for a in args.values() for b in (a if len(a) != len(wide) else [a[at]])
                         if not isinstance(b, str)})

    def _clock(self, sig: str, params: dict[str, str], polarity: str) -> list[Event]:
        # Without the parameter, or with one per bit, it may be either edge.
        rising = {"1'1": True, "1": True, "1'0": False, "0": False}.get(params.get(polarity, ""))
        return [(b, rising) for b in self._bits(sig)]

    def _process(self, lines: list[str], place: str) -> None:
        body, at = sv_feedback.parse_process(lines)
        block, latest = _Block(place, body=body), {}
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
                block.also |= set(self._bits(values))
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
                    self.updated.add(a)
            return
        block.writes |= set(latest)
        block.reads = self.reads_at(block, {})
        self.blocks.append(block)

    # --- what is read while some signals have a known value ---
    def reads_at(self, block: _Block, known: Known) -> set[Bit]:
        if block.reset and self.value(block.reset[0], known) == block.reset[1] is not None:
            return block.loads
        if block.body is None:
            return block.reads
        return self._body_reads(block.body, known) | block.also

    def _body_reads(self, body: list, known: Known, kept: bool = False) -> set[Bit]:
        """What the statements read that may run, with `kept` also the values
        they only hand on."""
        out: set[Bit] = set()
        for target, value in body:
            if isinstance(value, str):
                out |= {b for a, b in zip(self.mod.bits(target), self.mod.bits(value), strict=False)
                        if not isinstance(b, str) and (kept or not self._keeps(a, b))}
                continue
            arms, sure = self._arms(target, value, known)
            if not sure:
                out |= {b for sig in (target, *(p.replace(" , ", " ") for p, _ in value))
                        for b in self._bits(sig)}
            for arm in arms:
                out |= self._body_reads(arm, known, kept)
        return out

    def _arms(self, signal: str, arms: list, known: Known) -> tuple[list[list], bool]:
        """The statements a `switch` may run, and whether it is known to run these."""
        have = [self.value(b, known) for b in self.mod.bits(signal)]
        out: list[list] = []
        for patterns, arm in arms:
            hits = [self._matches(have, self.mod.bits(p)) for p in patterns.split(" , ")] \
                if patterns else [True]
            if any(h is not False for h in hits):
                out.append(arm)
            if True in hits:
                return out, len(out) == 1
        return out, not out

    @staticmethod
    def _matches(have: list, pattern: list) -> bool | None:
        pairs = [(h, p) for h, p in zip(have, pattern, strict=False) if p != "-"]
        if any(h is not None and p in ("0", "1") and h != (p == "1") for h, p in pairs):
            return False
        return True if all(h is not None and p in ("0", "1") for h, p in pairs) else None

    def value(self, bit: Bit | str, known: Known, depth: int = 0) -> bool | None:
        """What this bit is, if the known ones decide it."""
        if isinstance(bit, str):
            return {"0": False, "1": True}.get(bit)
        if bit in known or not known or depth > 100:
            return known.get(bit)
        if bit in self.same:
            source, inverts = self.same[bit]
            val = self.value(source, known, depth + 1)
            return val if val is None or not inverts else not val
        if bit in self.gates:
            return _gate(*self.gates[bit], lambda b: self.value(b, known, depth + 1))
        bodies, plain = self.made_in.get(bit, ()), self.inputs.get(bit, ())
        if len(bodies) == 1 and not plain:
            return self._made(bodies[0], bit, known, depth + 1)
        return self.value(next(iter(plain)), known, depth + 1) \
            if len(plain) == 1 and not bodies and bit in self.updated else None

    def _made(self, body: list, bit: Bit, known: Known, depth: int) -> bool | None:
        """The value this body gives the bit."""
        out = None
        for target, value in body:
            if isinstance(value, str):
                for a, b in zip(self.mod.bits(target), self.mod.bits(value), strict=False):
                    if a == bit:
                        out = self.value(b, known, depth)
            elif any(bit in self._bits(a) for _, arm in value for a, _ in _assigned(arm)):
                arms, sure = self._arms(target, value, known)
                if not sure:
                    out = None
                elif arms and any(bit in self._bits(a) for a, _ in _assigned(arms[0])):
                    out = self._made(arms[0], bit, known, depth)
        return out

    def _keeps(self, target: Bit | str, value: Bit) -> bool:
        """Whether this only hands on a value of the same register, as in
        `$1\\q[3:0] = \\q`: that is how a block leaves q alone."""
        def register(bit: Bit) -> Bit:
            name = self.numbered.get(bit[0], bit[0])
            temp = re.fullmatch(r"\$\d+(\\.*)\[\d+:(\d+)\]", name)
            return (temp[1], int(temp[2]) + bit[1]) if temp else (name, bit[1])

        return not isinstance(target, str) and register(target) == register(value)

    def _drivers(self, bit: Bit, known: Known) -> set[Bit]:
        out = set(self.inputs.get(bit, ()))
        if known and bit in self.latches:
            enable, opens = self.latches[bit]
            if opens is not None and self.value(enable, known) == (not opens):
                return set()
        if known and self.gates.get(bit, ("",))[0] == "$mux":
            _, ports, at = self.gates[bit]
            chosen = self.value(ports["S"][-1], known)
            if chosen is not None:
                val = ports["B" if chosen else "A"][-1 - at]
                return set() if isinstance(val, str) else {val}
        for body in self.made_in.get(bit, ()):
            values: list[str] = []
            sv_feedback.values_of(self.mod, body, {bit}, values)
            found = {b for sig in values for b in self._bits(sig)}
            if known:
                found &= self._body_reads(body, known, kept=True)
            out |= found
        return out

    def cone(self, reads: Iterable[Bit], registers: set[Bit], known: Known) -> set[Bit]:
        """All that these bits are computed from, back to the registers."""
        seen, todo = set(), list(reads)
        while todo:
            bit = todo.pop()
            if bit in seen or self.value(bit, known) is not None:
                continue
            seen.add(bit)
            if bit not in registers:
                todo += self._drivers(bit, known)
        return seen

    def stored(self, reads: Iterable[Bit], registers: set[Bit],
               known: Known | None = None) -> set[Bit]:
        """The registers and memories these bits are computed from."""
        return self.cone(reads, registers, known or {}) & registers

    def origin(self, clock: Event) -> Event:
        bit, rising = clock
        seen = set()
        while bit in self.same and bit not in seen:
            seen.add(bit)
            bit, inverts = self.same[bit]
            rising = rising if rising is None or not inverts else not rising
        return bit, rising

    def reads_when_written(self, writer: _Block, reader: _Block, bit: Bit,
                           registers: set[Bit]) -> bool:
        """Whether both may run at the same instant and the reader then reads
        the bit. Only opposite edges of one signal exclude each other: two
        clocks, or a clock and a reset, may well change together."""
        for a, b in itertools.product(*(map(self.origin, x.clocks) for x in (writer, reader))):
            if a[0] == b[0] and None not in (a[1], b[1]) and a[1] != b[1]:
                continue
            known = {bit: edge for bit, edge in (a, b) if edge is not None}
            if a[0] == b[0] and None in (a[1], b[1]):
                known = {}
            if bit in self.stored(self.reads_at(reader, known), registers, known):
                return True
        return not (writer.clocks and reader.clocks)

    def pulses(self, clock: Event, writer: _Block, mine: set[Bit], others: set[Bit],
               registers: set[Bit]) -> bool:
        """Whether a gated clock gives an edge or not, depending on what runs
        first: this writer of the registers `mine`, or what else changes the
        clock (its own event, which comes before it, or `others`)."""
        cone = self.cone([clock[0]], registers, {})
        leaves = {b for b in cone if b in registers or not self._drivers(b, {})}
        mine = mine & leaves
        for event, edge in map(self.origin, writer.clocks):
            if edge is not None and not mine & self.stored([clock[0]], registers, {event: edge}):
                continue
            if event in cone - leaves:
                return True             # it is computed itself: not worth following
            movers = [(event, True)] if event in leaves else []
            movers += [(b, False) for b in sorted(others & leaves - {event} - mine)]
            static = sorted(leaves - mine)
            if movers and len(static) + 2 * len(mine) > _MOST_LEAVES:
                return True
            for mover, first in movers:
                for vals in itertools.product((False, True), repeat=len(static) + 2 * len(mine)):
                    before = dict(zip(static, vals, strict=False))
                    if first and edge is not None and before[mover] == edge:
                        continue
                    old, new = (dict(zip(sorted(mine), vals[len(static) + n * len(mine):],
                                         strict=False)) for n in (0, 1))
                    after = before | {mover: not before[mover]}
                    at = [self.value(clock[0], when) for when in
                          (before | old, after | old, before | new, after | new)]
                    if None in at:
                        return True
                    fires = {_fires(steps, clock[1]) for steps in (
                        (at[0], at[1], at[3]), (at[0], at[3]),
                        *([] if first else [(at[0], at[2], at[3])]))}
                    if len(fires) > 1:
                        return True
        return False

    def name(self, bit: Bit) -> str:
        """Name with its scopes, as in the source if it is from there."""
        wire = bit[0]
        return wire[7:] if wire.startswith("memory ") else self.mod.source.get(
            wire, self.numbered.get(wire, wire).lstrip("\\")).replace(" ", ".")


def _assigned(body: list) -> Iterator[tuple[str, str]]:
    for target, value in body:
        if isinstance(value, str):
            yield target, value
        else:
            for _, arm in value:
                yield from _assigned(arm)


def _fires(steps: tuple[bool, ...], edge: bool | None) -> bool:
    return any(a != b and edge in (None, b) for a, b in itertools.pairwise(steps))


def _gate(kind: str, ports: dict[str, list], at: int, value: Callable) -> bool | None:
    """Bit `at` of a cell's output, if the known inputs decide it."""
    def all_of(vals: list) -> bool | None:
        return False if False in vals else None if None in vals else True

    def any_of(vals: list) -> bool | None:
        return True if True in vals else None if None in vals else False

    def inverse(val: bool | None) -> bool | None:
        return None if val is None else not val

    a, b = (ports.get(p, [])[::-1] for p in "AB")       # least significant first
    if kind in ("$and", "$or", "$xor", "$mux"):
        if at >= min(len(a), len(b)):
            return None
        one, two = value(a[at]), value(b[at])
        if kind == "$mux":
            chosen = value(ports["S"][-1])
            return (two if chosen else one) if chosen is not None else one if one == two else None
        return all_of([one, two]) if kind == "$and" else any_of([one, two]) if kind == "$or" \
            else None if None in (one, two) else one != two
    if kind not in ("$logic_not", "$logic_and", "$logic_or", "$reduce_and", "$reduce_or",
                    "$reduce_bool", "$eq", "$eqx", "$ne", "$nex"):
        return None
    if at:
        return False
    one, two = [value(x) for x in a], [value(x) for x in b]
    if kind in ("$eq", "$eqx", "$ne", "$nex"):
        pairs = itertools.zip_longest(one, two, fillvalue=False)
        equal = all_of([None if None in pair else pair[0] == pair[1] for pair in pairs])
        return equal if kind in ("$eq", "$eqx") else inverse(equal)
    if kind in ("$logic_and", "$logic_or"):
        return (all_of if kind == "$logic_and" else any_of)([any_of(one), any_of(two)])
    return all_of(one) if kind == "$reduce_and" else inverse(any_of(one)) \
        if kind == "$logic_not" else any_of(one)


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
    if not risky:
        return ""
    registers = set(writers)
    found = {net.name(bit) for reader in net.blocks
             for bit in net.stored(reader.reads, registers) & set(risky)
             for writer in risky[bit]
             if writer is not reader and not together(writer, reader, bit)
             and net.reads_when_written(writer, reader, bit, registers)}
    # The clock of a block may depend on a register too.
    events = {net.origin(c)[0] for b in net.blocks for c in b.clocks}
    for clock in {net.origin(c) for b in net.blocks for c in b.clocks} - {
            (bit, edge) for bit in registers for edge in _EDGES.values()}:
        used = net.stored([clock[0]], registers) & set(risky)
        for bit, writer in ((bit, w) for bit in used for w in risky[bit]):
            mine = {b for b in used if any(
                w is writer or together(w, writer, b) for w in risky[b])}
            if net.pulses(clock, writer, mine | {bit}, (events | used) - mine, registers):
                found.add(net.name(bit))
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
    """The names an assignment writes; not those in an index. `s.p` may be a
    field of s or a register p of the block s."""
    if node.kind == "AST_IDENTIFIER":
        yield _plain(node.name)
        yield from (_plain(part) for part in node.name.split(".")[:-1])
    else:
        for child in node.children:
            yield from _targets(child)


def verilog_writes(parsed: str) -> dict[str, set[str]]:
    """Place of each clocked block -> what it writes with `=`, from a
    `read_verilog -dump_ast1` output."""
    trees = verilog_arrays.parse_tree(parsed)

    # Which subroutine is called is not worth finding out: any of that name.
    bodies = [s for t in trees for s in _under(t, {"AST_TASK", "AST_FUNCTION"})]
    returned: dict[str, set[int]] = {}
    for sub in bodies:
        places = [c.rest for c in sub.children if c.kind == "AST_WIRE" and " port=" in c.rest]
        returned.setdefault(_plain(sub.name), set()).update(
            at for at, rest in enumerate(places) if re.search(r" output\b", rest))

    def writes(node) -> set[str]:
        out = {n for a in _under(node, {"AST_ASSIGN_EQ"}) for n in _targets(a.children[0])}
        for call in _under(node, {"AST_TCALL", "AST_FCALL"}):
            if not call.name.startswith("\\$"):
                into = returned.get(_plain(call.name))
                out |= {n for at, arg in enumerate(call.children) if into is None or at in into
                        for n in _targets(arg)}
        return out

    # A variable of the subroutine may have the name of a register.
    subs = {n for s in bodies
            for n in writes(s) - {_plain(w.name) for w in _under(s, {"AST_WIRE"})}}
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

    def blocks(name: str) -> set[int]:
        """The blocks that write it; several only for elements of an array of
        instances, whose names in the netlist the front end's list lacks."""
        by = [writes.blocks.get(s, set())
              for s in writes.exact.get(re.sub(r"(?:\[[^\]]*\])+$", "", name)) or signals(name)]
        # Several blocks may write parts of one signal.
        return set().union(*by) if all(len(b) == 1 for b in by) else set()

    def together(_writer: _Block, reader: _Block, bit: Bit) -> bool:
        if bit in reader.writes:
            return True                     # it keeps its value
        one = net.name(bit)
        mine = blocks(one)
        return bool(mine) and all(
            blocks(other) == mine and (
                len(mine) == 1 or one.rpartition(".")[0] == other.rpartition(".")[0])
            for other in {net.name(b) for b in reader.writes} or {""})

    return _find(net, at_once, together)
