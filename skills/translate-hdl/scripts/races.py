# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Find registers whose reader may see the old or the new value.

A `=` in a clocked block takes effect at once. Another block that runs at the
same clock edge then reads the old value or the new one, depending on which of
the two a simulator runs first, and the language leaves that open. A netlist
always has the old one, so a proof would cover one of the two behaviours.

The source says what each block writes with `=`, the flat netlist after `proc`
who reads it. For each two events that may come together, the names of what is
written at the one are carried forward through the logic to the registers that
load at the other. An event also tells a value: a block that runs at `posedge
rst` sees a 1 there, so what it then does not read is no race.

The same goes for a latch that opens at the reader's edge, for a memory that
two blocks write, and for a clock that a block gives more than one value.

A latch is compared if its enable has no pulse and closes it before what it
holds can change: the enable is a clock, a register or an input, or logic in
the block of the latch itself, which runs when all has changed. Logic elsewhere
must be as simple as that of a reset (see sim_check).
"""

from __future__ import annotations

import itertools
import re
from collections import defaultdict
from collections.abc import Callable, Hashable, Iterable, Iterator
from dataclasses import dataclass, field

import rtlil
import sv_ast
import sv_feedback
import verilog_arrays
from sim_check import LATCH, RESETS, Event, Netlist, Values, is_on

Bit = tuple[str, int]
Owner = Hashable                        # the block that writes something; None: not known


@dataclass(frozen=True)
class _Edge:
    """An event of a block: the edge behind it, and what it tells."""

    net: Bit | str
    level: bool
    known: frozenset[Event] = frozenset()

    def excludes(self, other: _Edge) -> bool:
        """Only opposite edges of one signal: two clocks, or a clock and a
        reset, may well change together."""
        return self.net == other.net and self.level != other.level


# A statement: ("set", name, value, whether with `=`), or ("either", the lists of
# statements of which one runs). A value is True, False or None: not known.
Statement = tuple


def passing_values(body: list[Statement], last: dict[str, set] | None = None,
                   out: dict[str, set] | None = None) -> dict[str, set]:
    """Name -> the values that a run of the body gives it and then replaces."""
    last, out = {} if last is None else last, {} if out is None else out
    for what, *rest in body:
        if what == "set":
            name, value, _ = rest
            if name in last:
                out.setdefault(name, set()).update(last[name])
            last[name] = {value}
        else:
            ends = []
            for arm in rest[0]:
                ends.append({name: set(vals) for name, vals in last.items()})
                passing_values(arm, ends[-1], out)
            for name in set().union(*ends):
                last[name] = set().union(*(e.get(name, ()) for e in ends))
    return out


def set_at_once(body: list[Statement]) -> set[str]:
    """The names that the body sets with `=`."""
    return {rest[0] for what, *rest in body if what == "set" and rest[2]}.union(
        *(set_at_once(arm) for what, *rest in body if what == "either" for arm in rest[0]))


@dataclass
class Source:
    """What the text of a design says about its blocks."""

    owner: Callable[[str, int], Owner]      # which block writes a bit of a register
    at_once: Callable[[str, int], bool]     # whether with `=`
    passing: dict[str, set]                 # values a block replaces in the same run
    writers: Callable[[str], int]           # how many blocks write a memory
    late: Callable[[str, int], bool] | None = None  # whether the enable of a latch is a wire
    delayed: frozenset[str] = frozenset()   # nets set with `<=` in a block without a clock,
                                            # or after a delay (names without scopes)
    instances: frozenset[str] = frozenset()     # without indexes, if the netlist lacks them
    inputs: frozenset[str] = frozenset()        # and their ports; an interface is an instance too
    outputs: frozenset[str] = frozenset()
    peeked: frozenset[str] = frozenset()        # read as `u.q` from outside
    # name without scopes -> the delays of the `<=` that set it, "" for none
    delays: dict[str, set[str]] = field(default_factory=dict)
    one_unit: bool = True               # whether `#1` is the same time in every module


_A_LATCH = re.compile(r"(?m)^ +cell \$(?:ad|d)latch")


class _Races:
    def __init__(self, netlist: str, source: Source | None = None):
        # Black boxes stay modules of their own.
        mod = next(m for m in rtlil.modules(netlist) if m.top)
        self.net, self.known, self.source = Netlist(mod), rtlil.names(netlist), source
        self.named: dict[Bit, list[Bit]] = defaultdict(list)
        for wire in mod.source:
            for at in range(mod.widths[wire]):
                self.named[self.net.root((wire, at))].append((wire, at))
        self._made_by: dict[Bit, Bit | str | int | None] | None = None
        self.memories: dict[str, list[int]] = defaultdict(list)     # name -> its read ports
        for i, kind in enumerate(self.net.kinds):
            if kind.startswith("$memrd"):
                self.memories[self.net.memory(i)].append(i)

    def name(self, wire: str) -> str:
        """Name with its scopes, as in the source if it is from there."""
        return self.net.mod.source.get(
            wire, self.known.get(wire, wire).lstrip("\\")).replace(" ", ".")

    def unit(self, wire: str) -> str:
        """The instance that a net is in."""
        if not self.source or not self.source.instances:
            return self.net.unit(wire)
        name = self.name(wire)
        while name and sv_ast.without_indexes(name) not in self.source.instances:
            name = name.rpartition(".")[0]
        return name

    def written(self, i: int) -> list[Bit]:
        """The bits that a register, a latch or a memory port changes."""
        if self.net.kinds[i].startswith("$memwr"):
            return [("memory " + self.net.memory(i), 0)]
        return [b for b in self.net.mod.bits(self.net.mod.cells[i][1].get("Q", ""))
                if not isinstance(b, str)]

    def _in_source(self, bit: Bit) -> tuple[str, int]:
        return self.name(bit[0].removeprefix("memory ")), bit[1]

    def _set_in_source(self, bit: Bit) -> tuple[str, int]:
        """Where the source sets it: a register of a submodule has the name of the wire
        at its port too, which no block sets."""
        i = self.net.driver.get(bit)
        own = self.written(i) if i in self.net.flops or i is not None and LATCH.match(self.net.kinds[i]) else ()
        return self._in_source(next((b for b in own if self.net.root(b) == bit), self.named.get(bit, [bit])[0]))

    # --- events ---------------------------------------------------------------
    def edge(self, bit, level: bool) -> _Edge:
        own = self.net.edge(bit, level)
        behind = self.net.event(bit, level) or own
        return _Edge(*behind, frozenset({own, behind}))

    def _level(self, i: int, port: str) -> bool:
        return is_on(self.net.mod.params[i].get(f"{port}_POLARITY", "1"))

    def events(self, i: int) -> list[_Edge]:
        """When a register, a memory port or an assertion runs."""
        pins = self.net.pins[i]
        if "TRG" in pins:
            ways = self.net.mod.params[i].get("TRG_POLARITY", "")[-len(pins["TRG"]):]
            return [self.edge(b, way == "1") for b, way in zip(pins["TRG"], ways, strict=False)]
        return [self.edge(b, self._level(i, p)) for p in ("CLK", *RESETS) for b in pins.get(p, ())
                if not isinstance(b, str)]

    def reads(self, i: int, values: Values) -> list:
        """What it reads, with these values, when it runs."""
        pins, level = self.net.pins[i], self.net.level
        if "TRG" in pins:
            return [b for p in ("A", "EN", "ARGS") for b in pins.get(p, ())]
        if LATCH.match(self.net.kinds[i]):
            return [] if level(pins["EN"][0], values) == self._level(i, "EN") else pins["D"]
        out = []
        for port, loads in (("ARST", ()), ("ALOAD", pins.get("AD", ()))):
            if port in pins:
                active = level(pins[port][0], values)
                if active == self._level(i, port):
                    return list(loads)
                if active is None:
                    out += [*pins[port], *loads]
        return out + [b for p in ("D", "EN", "SRST", "SET", "CLR", "ADDR", "DATA")
                      for b in pins.get(p, ())]

    # --- who writes and who reads ------------------------------------------------
    def writers(self) -> Iterator[tuple[_Edge, str, Owner, Bit]]:
        """(event, name, block, bit) of all that changes at once at an event."""
        net = self.net
        for i in net.flops:
            for bit in self.written(i):
                place = self._in_source(bit)
                if self.source.at_once(*place):
                    for edge in self.events(i):
                        yield edge, place[0], self.source.owner(*place), net.root(bit)
        for i in self._latches():           # when it opens
            for edge in self._turns(net.pins[i]["EN"][0], self._level(i, "EN")):
                for bit in self.written(i):
                    yield edge, self._in_source(bit)[0], None, net.root(bit)

    def readers(self) -> Iterator[tuple[_Edge, Owner, int]]:
        """(event, block, cell) of all that keeps what it reads at an event."""
        net = self.net
        for i in range(len(net.kinds)):
            if i in net.flops or "TRG" in net.pins[i]:
                owners = {self.source.owner(*self._in_source(b)) for b in self.written(i)}
                for edge in self.events(i):
                    yield edge, owners.pop() if len(owners) == 1 else None, i
        # A latch keeps what it has when it closes. If its enable is the clock
        # itself, that is before anything else can change.
        for i in self._latches():
            enable = net.pins[i]["EN"][0]
            for bit in sorted(net.cone([enable], through_latches=False)):
                if net.driver.get(bit) in net.flops:
                    place = self._set_in_source(bit)
                    # With `<=` the enable is later than what its block sets with `=`.
                    owner = self.source.owner(*place) if self.source.at_once(*place) else None
                    for edge in self.events(net.driver[bit]):
                        yield edge, owner, i
            if self.late(i):
                for edge in self._turns(enable, not self._level(i, "EN")):
                    yield edge, None, i

    def _turns(self, signal: Bit, level: bool) -> Iterator[_Edge]:
        """The edges of clocks and resets that may give this signal that level."""
        net = self.net
        for clock in sorted(net.cone([signal]) & net.clocks()):
            for rising in (False, True):
                before, after = (net.level(signal, net.settled({clock: at}))
                                 for at in (not rising, rising))
                if before != level and after in (level, None):
                    yield self.edge(clock, rising)

    def _latches(self) -> list[int]:
        return [i for i, kind in enumerate(self.net.kinds) if LATCH.match(kind)
                and not isinstance(self.net.pins[i]["EN"][0], str)]

    def late(self, latch: int) -> bool:
        """Whether something else than its own block computes the enable of a latch."""
        if self.source.late:
            return any(self.source.late(*self._in_source(b)) for b in self.written(latch))
        return self.over_a_wire(self.net.pins[latch]["EN"])

    def over_a_wire(self, enable: Iterable) -> bool:
        """Whether something else than the block itself computes its enable."""
        net = self.net

        def computed(bit) -> bool:
            i = net.driver.get(bit)
            if i is None or i in net.flops or LATCH.match(net.kinds[i]):
                return False
            if net.kinds[i] != "$buf":
                return True
            source = net.pins[i]["A"][-1 - net.place[bit]]      # slang's `assign w = e;`
            return bool(units(bit) & units(source)) or not self._is_port(bit, source) or computed(source)

        def units(bit) -> set[str]:
            return {self.unit(wire) for wire, _ in self.named.get(bit, ())}

        return any(self.renamed(bit) or bit in self.named and computed(bit)
                   for bit in net.cone(enable, through_latches=False))

    def renamed(self, bit: Bit) -> bool:
        """Whether a module has two names for it: one is a wire, set a little later."""
        names = self.named.get(bit, ())
        if len(names) > len({self.unit(wire) for wire, _ in names}):
            return True
        return bool(self.source and self.source.instances) and 1 < sum(
            sv_ast.without_indexes(self.name(wire)) not in self.source.inputs | self.source.outputs
            for wire, _ in names)

    def _is_port(self, bit: Bit, source: Bit | str) -> bool:
        """Whether `source` reaches `bit`, a net of another instance, through a port. If
        not, it is an assignment to a signal of an interface."""
        if not self.source or not self.source.instances or source not in self.named:
            return True
        if any(sv_ast.without_indexes(self.name(wire)) in self.source.inputs for wire, _ in self.named[bit]):
            return True
        above = {self.unit(wire).rpartition(".")[0] for wire, _ in self.named[source]
                 if self.name(wire) not in self.source.peeked and sv_ast.without_indexes(self.name(wire)) in self.source.outputs}
        return bool(above & {self.unit(wire) for wire, _ in self.named[bit]})

    def read_over_a_wire(self, start: Iterable, own: set[Bit]) -> bool:
        """The same in a netlist from before `proc`, for a block that decides on `start`
        and sets `own`: does it read a net that an `assign` or another block computes?
        The connection of a port does not count: simulators make one net of it."""
        if self._made_by is None:
            mod, self._made_by = self.net.mod, {}
            for n, (_, ports) in enumerate(mod.cells):
                for port in self.net._out_ports(n):
                    self._made_by.update((b, n) for b in mod.bits(ports.get(port, "")))
            for left, right in mod.connects:
                self._made_by.update(zip(mod.bits(left), mod.bits(right), strict=False))
            for lines in mod.processes:
                always = False
                for line in lines[sv_feedback.parse_process(lines)[1]:]:
                    if line.split()[:1] == ["sync"]:
                        always = line.split()[1:] == ["always"]     # not an `initial`
                    elif always and (pair := rtlil.assignment(line)):
                        self._made_by.update((b, None) for b in mod.bits(pair[0]))
        mod, seen, todo = self.net.mod, set(), list(start)
        while todo:
            bit = todo.pop()
            if bit in seen or isinstance(bit, str) or bit not in self._made_by:
                continue
            seen.add(bit)
            by, public = self._made_by[bit], bit[0] in mod.source
            if isinstance(by, tuple):
                if public and (by[0] not in mod.source or self.net.unit(bit[0]) == self.net.unit(by[0])):
                    return True
                todo.append(by)
            elif by is None or public and isinstance(by, int):
                if bit not in own:
                    return True
            elif isinstance(by, int):
                todo += [b for port, sig in mod.cells[by][1].items()
                         if port not in self.net._out_ports(by) for b in mod.bits(sig)]
        return False

    # --- the check ---------------------------------------------------------------
    def find(self) -> tuple[str, str]:
        """(a register that has a race, one that a block keeps while another may
        write it); "" if none."""
        writers, readers = defaultdict(list), defaultdict(list)
        kept = ""
        for edge, *what in self.writers():
            writers[edge].append(what)
        for edge, *what in self.readers() if writers else ():
            readers[edge].append(what)
        for (one, written), (two, reading) in itertools.product(writers.items(), readers.items()):
            if one.excludes(two):
                continue
            values = self.net.settled(dict(one.known | two.known))
            blocks = {}                     # (name, block) -> its mark
            marks: dict[Bit, int] = defaultdict(int)
            for name, owner, bit in written:
                marks[bit] |= 1 << blocks.setdefault((name, owner), len(blocks))
            self._carry(marks, values)
            for owner, i in reading:
                seen = 0
                for bit in self.reads(i, values):
                    if not isinstance(bit, str) and bit not in values:
                        seen |= marks.get(bit, 0)
                for (name, writer), mark in blocks.items() if seen else ():
                    if not seen >> mark & 1 or (owner is not None and writer == owner):
                        continue
                    if any(self._in_source(b)[0] == name for b in self.written(i)):
                        kept = name     # it may only hold it
                    else:
                        return name, ""
        return self._reset_pulse(writers), kept

    def _carry(self, marks: dict[Bit, int], values: Values) -> None:
        """Add to each bit the marks of all that it is computed from."""
        net = self.net
        todo: dict[int, None] = {}          # in order, each once

        def changed(bit: Bit) -> None:
            cells = self.memories[bit[0][7:]] if bit[0].startswith("memory ") else net.readers(bit)
            todo.update(dict.fromkeys(cells))

        for bit in list(marks):
            changed(bit)
        while todo:
            i = next(iter(todo))
            del todo[i]
            if i in net.flops or net.kinds[i].startswith("$memwr"):
                continue
            stored = marks.get(("memory " + net.memory(i), 0), 0) \
                if net.kinds[i].startswith("$memrd") else 0
            words: dict[tuple, int] = {}    # many outputs may have the same sources
            for bit in net.outputs(i):
                if isinstance(bit, str) or bit in values:
                    continue
                sources = tuple(net.sources(i, bit, values))
                if sources not in words:
                    words[sources] = stored
                    for b in sources:
                        if not isinstance(b, str) and b not in values:
                            words[sources] |= marks.get(b, 0)
                if words[sources] & ~marks.get(bit, 0):
                    marks[bit] |= words[sources]
                    changed(bit)

    def _resets(self) -> list[tuple[Bit, bool]]:
        """The asynchronous resets, with their active level."""
        net = self.net
        return sorted({net.edge(b, self._level(i, p)) for i in net.flops for p in RESETS
                       for b in net.pins[i].get(p, ()) if not isinstance(b, str)})

    def _reset_pulse(self, writers: dict[_Edge, list]) -> str:
        """A register that makes a reset together with something else that changes
        at the same instant: in between, the reset may have another value."""
        net = self.net
        for reset, _ in self._resets():
            if reset not in net.driver or not net.combinational(net.driver[reset]):
                continue
            for edge, written in writers.items():
                cone = net.cone([reset], net.settled(dict(edge.known)))
                others = {self.source.owner(*self._set_in_source(b))
                          for b in cone if net.driver.get(b) in net.flops}
                for name, owner, bit in written:
                    if bit in cone and (others != {owner} or edge.net in net.cone([reset])):
                        return name
        return ""

    def shared_memory(self) -> str:
        """A memory that several blocks write, perhaps in the same word."""
        for memory, ports in self.net.writes.items():
            if len(ports) > 1 and self.source.writers(self.name(memory)) > 1:
                for one, two in itertools.combinations(ports, 2):
                    words = [reversed(self.net.pins[i]["ADDR"]) for i in (one, two)]
                    if not any({a, b} == {"0", "1"} for a, b in zip(*words, strict=False)):
                        return self.name(memory)
        return ""

    def pulsing_clock(self) -> str:
        """A clock or reset to which a block may give several values in one run."""
        net = self.net
        for i, pins in enumerate(net.pins):
            for port in ("CLK", "TRG") if i in net.flops or "TRG" in pins else ():
                for bit in pins.get(port, ()):
                    # A gate's enable may do so: the clock is held then.
                    for on_way in sorted((net.behind(bit, True) or ((), ()))[1], key=str):
                        for wire, _ in self.named.get(on_way, ()):
                            if _plain(self.name(wire)) in self.source.passing:
                                return self.name(wire)
        for reset, active in self._resets():
            for bit in sorted(net.cone([reset], through_latches=False)):
                for wire, _ in self.named.get(bit, ()):
                    for value in self.source.passing.get(_plain(self.name(wire)), ()):
                        # No harm if the other value is the one that resets.
                        if value is None or net.mod.widths[wire] > 1 or net.level(
                                reset, net.settled({bit: not value})) != active:
                            return self.name(wire)
        return ""


    # --- latches and late clocks -----------------------------------------------------
    def _controls(self, latch: int) -> list[Bit]:
        return [b for p in ("EN", *RESETS) for b in self.net.pins[latch].get(p, ())
                if not isinstance(b, str)]

    def _is_delayed(self, bit: Bit, _source=None) -> bool:
        return _plain(self.name(bit[0])) in self.source.delayed

    def pulsing_latch(self) -> str:
        """A latch whose enable may have a pulse that the netlist lacks."""
        for i, kind in enumerate(self.net.kinds):
            if LATCH.match(kind):
                for bit in self._controls(i):
                    if not self._opens_cleanly(i, bit):
                        return self._latch_name(i)
        return ""

    def _latch_name(self, i: int) -> str:
        return next((self.name(b[0]) for b in self.written(i)), "an unnamed latch")

    def _opens_cleanly(self, latch: int, bit: Bit) -> bool:
        net = self.net
        cone = net.cone([bit], net.fixed, through_latches=False)
        if any(self._is_delayed(named) for b in cone for named in self.named.get(b, ())
               if net.driver.get(b) not in net.flops
               and not (b in net.driver and LATCH.match(net.kinds[net.driver[b]]))):
            return False
        if net.cleared_at_its_clock(bit):
            return False
        if net.event(bit, True):
            return True
        if self.late(latch):
            return net.is_pulse_free(bit)
        # Its own block runs once, after all that changes at one moment.
        made_of = {net.driver[b] for b in cone if b in net.driver and not net.combinational(net.driver[b])}
        return not cone & net.clock_nets() and made_of <= set(net.flops) \
            and not any(net.kinds[i].startswith("$memrd") for b in cone
                        for i in (net.driver.get(b),) if i is not None) \
            and len({net.domain(i) for i in made_of}) < 2 and net.sources_are_apart(bit)

    def late_gate(self) -> str:
        """A clock gate that reads a later copy of the clock than what makes its enable,
        so that the enable may change before the gate has closed. After a `<=` it does not."""
        net, out = self.net, ""
        for i in range(len(net.kinds)):
            for bit in net.pins[i].get("CLK", ()) if i in net.flops else self._controls(i) \
                    if LATCH.match(net.kinds[i]) else ():
                net.event(bit, True)
        for gate, clock in net._gated.items():
            i = net.driver[gate]
            here = net._delays([b for sig in net.mod.cells[i][1].values() for b in net.mod.bits(sig)
                                if net.root(b) == clock], self._is_later_copy)
            for bit in net.cone([b for b in net.inputs(i) if b != clock], net.fixed,
                                through_latches=False) if here else ():
                s = net.driver.get(bit)
                if s not in net._state():
                    continue
                latch = bool(LATCH.match(net.kinds[s]))
                place = self._set_in_source(bit)
                if _plain(place[0]) in self.source.delayed if latch else not self.source.at_once(*place):
                    continue
                pin = net.mod.bits(net.mod.cells[s][1].get("EN" if latch else "CLK", ""))
                if not here <= net._delays(pin, self._is_later_copy):
                    out = place[0]
        return out

    def _is_later_copy(self, bit: Bit, source: Bit | None) -> bool:
        """Whether this net is set by an `assign` or a block, and not by a port alone."""
        net = self.net
        if bit[0] not in net.mod.source:
            return False
        if source is None:
            i = net.driver.get(bit)
            if i is None or not net.combinational(i):
                return False
            if net.kinds[i] != "$buf":
                return True
            pins = net.mod.cells[i][1]
            source = dict(zip(net.mod.bits(pins["Y"]), net.mod.bits(pins["A"]), strict=False)).get(bit, "x")
        if isinstance(source, str):
            return False
        return source[0] not in net.mod.source or self.unit(bit[0]) == self.unit(source[0]) \
            or not self._is_port(net.root(bit), net.root(source))

    def uneven_latch(self) -> str:
        """A latch whose enable and resets come from registers that do not all change
        at one moment, or that change later than what the latch holds."""
        net = self.net
        for i, kind in enumerate(net.kinds):
            controls = [b for b in self._controls(i)] if LATCH.match(kind) else []
            by: dict[int, set] = defaultdict(set)
            for bit in controls:
                if net.driver.get(net.edge(bit, True)[0]) in net.flops or not net.event(bit, True):
                    for b in net.cone([bit], net.fixed, through_latches=False):
                        if net.driver.get(b) in net.flops:
                            by[net.driver[b]].add(b)
            if not by:
                continue
            places = {self._set_in_source(b) for bits in by.values() for b in bits}
            now = {self.source.owner(*p) if self.source.at_once(*p) else "<=" for p in places}
            if len({net.domain(f) for f in by}) > 1 or len(places) > 1 and (len(now) > 1 or None in now):
                return self._latch_name(i)
            if any(reset[0] in net.driver and not self._comes_free(reset) for f in by for reset in net._resets(f)):
                return self._latch_name(i)
            events = {net.domain(f)[0] for f in by} | {(net.event(*net.domain(f)) or net.domain(f))[0] for f in by}
            held = {b for b in net.cone(net.pins[i].get("D", ()), net.fixed) if net.driver.get(b) in net.flops
                    and {net.domain(net.driver[b])[0], (net.event(*net.domain(net.driver[b])) or ("",))[0]} & events}
            closes = self._delays_of(b for bits in by.values() for b in bits)
            if closes != {""} and len(closes | self._delays_of(held)) > 1:
                return self._latch_name(i)
            if self._closes_late(by, held):
                return self._latch_name(i)
            # `#D` may be another time in another instance, and `#1` with another `timescale.
            if any(re.search(r"[A-Za-z_]", d) or d and not self.source.one_unit for d in closes) and len({
                    self.unit(wire) for b in held.union(*by.values()) for wire in self._set_as(b)}) > 1:
                return self._latch_name(i)
        return ""

    def _closes_late(self, enables: Iterable[int], held: set[Bit]) -> bool:
        """Whether an edge gets to a register that makes the enable by a net with a delay,
        and to one that makes what the latch holds without it."""
        net = self.net

        def arrives(i: int) -> dict[Event, frozenset[Bit]]:
            """What changes a register -> the nets with a delay on its way there."""
            out = {}
            for port in ("CLK", *RESETS):
                # Not `pins`, which has the nets behind all that is only connected.
                for bit in net.mod.bits(net.mod.cells[i][1].get(port, "")):
                    root = net.edge(net.root(bit), self._level(i, port))
                    out[net.event(*root) or root] = net._delays([bit], self._is_delayed)
            return out

        if not self.source.delayed:
            return False
        data = [arrives(net.driver[b]) for b in held]
        return any(not late <= other[event] for i in enables for event, late in arrives(i).items()
                   for other in data if event in other)

    def _comes_free(self, reset: tuple[Bit, bool]) -> bool:
        """Whether the clock can only end this reset, so that nothing changes by it."""
        net, (bit, active) = self.net, reset
        flops = [b for b in net.cone([bit], net.fixed) if net.driver.get(b) in net.flops]
        return bool(flops) and all(net._only_released(b, bit, active) for b in flops)

    def _set_as(self, bit: Bit) -> list[str]:
        """The wires of a register by whose names a `<=` sets it; a port gives it others."""
        wires = [b[0] for b in self.named.get(bit, [bit])]
        return [w for w in wires if _plain(self.name(w)) in self.source.delays] or wires[:1]

    def _delays_of(self, bits: Iterable[Bit]) -> set[str]:
        names = {_plain(self.name(wire)) for b in bits for wire in self._set_as(b)}
        return set().union(*(self.source.delays.get(n) or {""} for n in names))

    def overtaken_latch(self) -> str:
        """A latch that something else reaches before its enable closes it."""
        net = self.net
        state = [i for i in net._state() if not LATCH.match(net.kinds[i])]
        events = {i: {net.domain(i), net.event(*net.domain(i)) or net.domain(i)} | net._resets(i)
                  for i in state}
        for i, kind in enumerate(net.kinds):
            controls = self._controls(i) if LATCH.match(kind) else ()
            if not controls or all(isinstance(b, str) for b in net.pins[i].get("D", ())):
                continue
            late, cone = self.late(i), set()
            for bit in controls:        # an accepted gate only closes it with its clock
                gate, behind = net.event(bit, True), net.cone([bit], net.fixed, through_latches=False)
                cone |= {gate[0], *(behind - set(net.driver))} if gate else behind
            by = {net.driver[b] for b in cone if net.driver.get(b) in net.flops}
            # What changes before a register of the enable does.
            above, own = set(), set().union(*(events[f] for f in by))
            for f in by:
                nets, resets = net._clocked_by(net.domain(f)[0])
                above |= nets | {n for n, _ in resets | net._resets(f)}
            clocks = {net.domain(f) for f in by}
            early = [s for s in state if any(
                event[0] in above and (late or event not in own)
                and (event[0], not event[1]) not in clocks for event in events[s])]
            start = above | ({b for b in cone if b not in net.driver} if late else set())
            if net.passed_on(i, late, self.renamed) & (start | set(net.changed_by(early))):
                return self._latch_name(i)
        return ""

    def late_clock(self) -> str:
        """A register whose clock is delayed, and that reads one whose clock is not."""
        found = self.net.overtaken(self._is_delayed, lambda one, two, _: one <= two) \
            if self.source.delayed else []
        return next((self.name(b[0]) for i in found for b in self.written(i)), "")


def _check(netlist: str, source: Source, raw: str) -> str:
    """Why this netlist (flat, after `proc`) is only one of several meanings, or "".
    `raw`: before Yosys took out logic such as `a & ~a`, which may give a pulse."""
    races = _Races(netlist, source)
    simplest = _Races(raw, source)
    if latch := simplest.pulsing_latch() if _A_LATCH.search(raw) else "":
        return (f"one meaning for '{latch}': logic makes the enable or reset of this latch, and may "
                "give it a pulse while its sources change (compute it in the block of the latch, from "
                "registers on one clock edge and inputs that are no clock")
    if enable := simplest.late_gate():
        return (f"one meaning for '{enable}': it enables a clock gate that reads a later copy of the "
                "clock, so it may change before the gate has closed (let both read the same signal, or "
                "set the enable with `<=`")
    if clock := races.late_clock():
        return (f"one meaning for '{clock}': its clock is set with `<=` or after a delay, so it "
                "samples what others changed at that edge (use `=` or `assign`, without a delay")
    register, kept = races.find()
    if register:
        return (f"one meaning for '{register}': a block writes it with `=` and another reads it at "
                "the same clock edge, so that one may see the old value or the new one (write it "
                "with `<=`")
    if kept:
        return (f"one meaning for '{kept}': several clocked blocks write it (give each of them a "
                "variable of its own")
    if memory := races.shared_memory():
        return (f"one meaning for '{memory}': two blocks write this memory at the same clock edge, "
                "and nothing says which of them is last (write it in one block")
    if clock := races.pulsing_clock():
        return (f"one meaning for '{clock}': a block may give this clock or reset two values in one "
                "run, and simulation takes the first for an edge (give it one value")
    # Last: most of these are races too, which the messages above explain better.
    if latch := races.overtaken_latch() or races.uneven_latch():
        return (f"one meaning for '{latch}': what this latch holds may change before its enable "
                "closes it (let both come from registers on one clock edge, and compute the enable in "
                "the block of the latch")
    return ""


# --- Verilog ------------------------------------------------------------------
def _plain(name: str) -> str:
    """A name without its scopes and the index of a word."""
    return re.sub(r"(?:\[[^\]]*\])+$", "", name.lstrip("\\").rpartition("::")[2]) \
        .rpartition(".")[2]


def _under(node, kinds: set[str]) -> Iterator:
    todo = [*reversed(node.children)]
    while todo:
        child = todo.pop()
        if child.kind in kinds:
            yield child
        todo += reversed(child.children)


def _targets(node):
    """The names an assignment writes; not those in an index. `s.p` may be a
    field of s or a register p of the block s."""
    if node.kind == "AST_IDENTIFIER":
        yield node.name.lstrip("\\")
        yield from (part for part in node.name.lstrip("\\").split(".")[:-1])
    else:
        for child in node.children:
            yield from _targets(child)


class _Text:
    """The statements of the blocks in a `read_verilog -dump_ast1` output."""

    def __init__(self, parsed: str):
        self.trees = verilog_arrays.parse_tree(parsed)
        # Which subroutine is called is not worth finding out: any of that name.
        self.subs: dict[str, list] = defaultdict(list)
        for sub in (s for t in self.trees for s in _under(t, {"AST_TASK", "AST_FUNCTION"})):
            self.subs[_plain(sub.name)].append(sub)
        self.bodies: dict[str, list[Statement]] = {}

    def statements(self, node, local: frozenset[str] | None = None) -> list[Statement]:
        """`local`: the variables of the subroutine around the node, which every call has
        for itself. Those of a named block are registers that others may read."""
        kind = node.kind
        if kind in ("AST_WIRE", "AST_MEMORY"):
            return []
        if local is not None:
            local |= {w.name.lstrip("\\") for w in node.children
                      if w.kind in ("AST_WIRE", "AST_MEMORY")}
        if kind in ("AST_ASSIGN_EQ", "AST_ASSIGN_LE"):
            target, value = node.children[:2]
            # `q = q` sets nothing; `q[1] = q[0]` does.
            if target.kind == value.kind == "AST_IDENTIFIER" and target.name == value.name \
                    and not target.children and not value.children:
                return self.statements(value, local)
            return self.statements(value, local) + self._sets(
                target, _constant(value), kind == "AST_ASSIGN_EQ", local)
        if kind == "AST_CASE":
            arms = [self.statements(arm, local) for arm in node.children[1:]]
            if not any(c.kind == "AST_DEFAULT" for arm in node.children for c in arm.children):
                arms.append([])
            return [*self.statements(node.children[0], local), ("either", arms)]
        out = [s for child in node.children for s in self.statements(child, local)]
        if kind in ("AST_FOR", "AST_WHILE", "AST_REPEAT"):
            return out + out
        name = _plain(node.name) if kind in ("AST_TCALL", "AST_FCALL") else ""
        # Of the system calls that set something, Yosys only accepts `$readmemh` and `$readmemb`.
        if name and (name in self.subs or not re.match(r"\\?\$(?!readmem)", node.name)):
            out += self.body(name)
            into = {at for sub in self.subs[name] for at, port in enumerate(
                c for c in sub.children if c.kind == "AST_WIRE" and " port=" in c.rest)
                if re.search(r" output\b", port.rest)}
            for at, arg in enumerate(node.children):
                if at in into or not self.subs[name]:
                    out += self._sets(arg, None, True, local)
        return out

    @staticmethod
    def _sets(target, value, at_once: bool, local: frozenset[str] | None) -> list[Statement]:
        return [("set", _plain(n), value, at_once) for n in dict.fromkeys(_targets(target))
                if n not in (local or ())]

    def body(self, name: str) -> list[Statement]:
        """What a call of this subroutine sets outside it."""
        if name not in self.bodies:
            self.bodies[name] = []          # it may call itself
            self.bodies[name] = [s for sub in self.subs[name] for s in self.statements(
                sub, frozenset({sub.name.lstrip("\\")}))]
        return self.bodies[name]

    def blocks(self) -> Iterator[tuple[str, bool, list[Statement]]]:
        """(place, whether it is clocked, statements) of each `always`."""
        for block in (b for t in self.trees for b in _under(t, {"AST_ALWAYS"})):
            clocked = any(c.kind in ("AST_POSEDGE", "AST_NEGEDGE") for c in block.children)
            yield block.span, clocked, self.statements(block)


def _constant(node) -> bool | None:
    bits = re.search(r"\bbits='0*([01]?)'", node.rest) if node.kind == "AST_CONSTANT" else None
    return bits and bits[1] == "1"


_DELAY = r"#\s*(?:\((?:[^()]|\([^()]*\))*\)|[\w.`']+)"
_DELAYED_NET = re.compile(rf"\b(?:assign|wire|tri|tri0|tri1|triand|trior|wand|wor|uwire)\b[^;#]*{_DELAY}"
                          r"([^;]*)")
_DELAYED_WIRE = re.compile(rf"\b(?:wire|tri|tri0|tri1|triand|trior|wand|wor|uwire)\b[^;#=]*{_DELAY}([^;]*)")
_DELAYED_GATE = re.compile(rf"\b(?:and|nand|or|nor|xor|xnor|buf|not)\b[^;#]*{_DELAY}([^;]*)")
_DELAYED_SET = re.compile(rf"([^;=<>!]*)(?<![<>=!])=\s*{_DELAY}|{_DELAY}([^;=<>!]*)=(?!=)")
# What a delay may follow; before a `#(` of parameters stands the name of a module.
_WITH_DELAY = frozenset(
    "assign wire tri tri0 tri1 triand trior trireg wand wor uwire supply0 supply1 signed scalared "
    "vectored and nand or nor xor xnor buf not bufif0 bufif1 notif0 notif1 begin end else fork join "
    "default endcase always initial forever strong0 strong1 pull0 pull1 weak0 weak1 highz0 highz1 cmos rcmos nmos "
    "pmos rnmos rpmos".split())
_INSTANCE = re.compile(r"\s*(?:\\\S+|[A-Za-z_][\w$]*)\s*(?:\[[^\]]*\]\s*)?\(")
_WAITING = re.compile(rf"{_DELAY}\s*;(.*?)(?=\b(?:always|initial|endmodule|assign)\b|\Z)", re.DOTALL)
_NAME = re.compile(r"[A-Za-z_][\w$]*")


def _without_parameters(text: str) -> str:
    """Verilog text without the parameters of a module or an instance: `module m #(...)`
    and `m #(...) name (`. A gate or a net has its delay in the same place."""
    out, at = "", 0
    for m in re.finditer(r"(:\s*|\b(?:macro)?module\s+)?(\\\S+|(?<![\w$\\])[A-Za-z_][\w$]*)\s*#\s*(?=\()", text):
        header = (m[1] or "").rstrip().endswith("module")
        if m.start() < at or m[2] in _WITH_DELAY or m[1] and not header:    # `begin: name #(3)`
            continue
        depth, end = 0, m.end()
        for end in range(m.end(), len(text)):
            depth += (text[end] == "(") - (text[end] == ")")
            if depth == 0:
                break
        if not header and not _INSTANCE.match(text, end + 1):
            continue
        out += text[at:m.end(2)] + " "
        at = end + 1
    return out + text[at:]


_BLOCK = re.compile(r"\balways\b(.*?)(?=\b(?:always|initial|endmodule|assign|generate|endgenerate|task|"
                    r"function|specify|wire|tri[01]?|triand|trior|wand|wor|uwire|and|nand|x?or|x?nor|buf|not|bufif[01]|notif[01]|trireg)\b"
                    r"|\Z)", re.DOTALL)
_TARGET = re.compile(r"(\{[^{}]*\}|[A-Za-z_][\w$]*)\s*(?:\[[^\]]*\]\s*)*<?=(?!=)")
_TOKEN = re.compile(rf"\\\S+|[A-Za-z_][\w$]*|<=|{_DELAY}|\S")


def _blocks_that_wait(text: str) -> Iterator[str]:
    """The `always` blocks with a delay that is not a part of an assignment."""
    yield from (m[1] for m in _BLOCK.finditer(text) if _waits(m[1]))


def _waits(statements: str) -> bool:
    return any(not statements[:d.start()].rstrip().endswith("=") for d in re.finditer(_DELAY, statements))


def _code(preprocessed: str) -> str:
    """Verilog text without comments, strings and parameters, with `,` for `or` in `@(a or b)`:
    elsewhere `or` is a gate."""
    text = _without_parameters(re.sub(r'//[^\n]*|/\*.*?\*/|"(?:[^"\\]|\\.)*"', " ", preprocessed,
                                      flags=re.DOTALL))
    return re.sub(r"@\s*\((?:[^()]|\([^()]*\))*\)", lambda m: re.sub(r"\bor\b", ",", m[0]), text)


def _tasks_that_wait(text: str) -> dict[str, str]:
    """Name -> text of the tasks with such a delay, also in a task that they call: see _late_text."""
    tasks = {m[1]: m[2] for m in re.finditer(
        r"\btask\b\s*(?:automatic\b\s*)?(\\\S+|[A-Za-z_][\w$]*)(.*?)\bendtask\b", text, re.DOTALL)}
    found = {name: body for name, body in tasks.items() if _waits(body)}
    while more := {name: late for name, body in tasks.items() if name not in found
                   and (late := _late_text(body, found))}:
        found |= more
    return found


def _late_text(text: str, tasks: dict[str, str]) -> str:
    """These statements with the tasks that they call, "" if none of those is in `tasks`."""
    called = {name: call for name in tasks if (call := _calls(text, name))}
    # An argument may be an output.
    return "\n".join([text, *(tasks[name] for name in called), *(
        f"; {arg} = 0;" for call in called.values() for arg in _NAME.findall(call)[1:])]) if called else ""


def _calls(text: str, task: str) -> str:
    """The call of a task with its arguments, "" if there is none."""
    call = re.search(rf"(?<![\w$\\]){re.escape(task)}(?![\w$])\s*(?:\([^;]*)?;", text)
    return call[0] if call else ""


def _late_blocks(text: str) -> Iterator[tuple[str, str]]:
    """The `always` blocks that wait, themselves or in a task, and the text of what they then set."""
    for block in _blocks_that_wait(text):
        yield block, block
    tasks = _tasks_that_wait(text)
    for m in _BLOCK.finditer(text) if tasks else ():
        if late := _late_text(m[1], tasks):
            yield m[1], late


def samples_late(preprocessed: str) -> str:
    """What a clocked block sets that waits before it reads: `@(posedge clk) #1 q <= d;`."""
    return next((_NAME.findall(t[1])[0] for block, late in _late_blocks(_code(preprocessed))
                 if re.search(r"@\s*\([^)]*\b(?:pos|neg)edge\b", block)
                 for t in _TARGET.finditer(late)), "")


def non_blocking_delays(preprocessed: str) -> dict[str, set[str]]:
    """Name -> the delays of the `<=` that set it, "" for none."""
    out: dict[str, set[str]] = defaultdict(set)
    tokens, depth = _TOKEN.findall(_code(preprocessed)), 0
    for at, token in enumerate(tokens):
        depth += (token == "(") - (token == ")")
        if token != "<=" or depth > 0:          # in parentheses it compares
            continue
        wait = tokens[at + 1] if tokens[at + 1:] and tokens[at + 1][0] == "#" else ""
        inside = braces = 0
        for back in reversed(tokens[:at]):      # `{a, b[i[0]]} <=`: the names in no index
            inside += (back == "]") - (back == "[")
            braces += (back == "}") - (back == "{")
            if inside == 0 and re.match(r"\\|[A-Za-z_]", back):
                out[_plain(back)].add(re.sub(r"\s", "", wait))
            if inside == 0 and braces == 0 and back != "[":
                break
    return out


def delayed_nets(preprocessed: str) -> set[str]:
    """Names that Verilog text, after the preprocessor, sets after a delay. Yosys
    ignores delays; that of a `<=` in a clocked block is left out (see uneven_latch)."""
    out: set[str] = set()
    text = _code(preprocessed)
    if "#" not in text:
        return out
    for _, late in _late_blocks(text):
        out |= {n for t in _TARGET.finditer(late) for n in _NAME.findall(t[1])}
    for m in _DELAYED_WIRE.finditer(text):      # `wire #1 a;` delays every `assign` to it
        out |= {n for part in m[1].split(",") for n in re.findall(r"^\s*([A-Za-z_][\w$]*)[^=]*$", part)}
    for m in _DELAYED_NET.finditer(text):
        for part in re.findall(r"([^=]*)=(?!=)", m[1]):
            out |= set(_NAME.findall(part.rpartition(",")[2] if "}" not in part else part))
    for m in _DELAYED_GATE.finditer(text):
        out |= set(_NAME.findall(m[1].partition("(")[2]))   # the inputs too: which is which varies
    for m in _WAITING.finditer(text):       # `#1;`, and all that the block sets after it
        out |= {n for part in re.findall(r"([^;=<>!]*)(?<![<>=!])=(?!=)", m[1]) for n in _NAME.findall(part)}
    for m in _DELAYED_SET.finditer(text):
        out |= set(_NAME.findall((m[1] or m[2] or "").rpartition(")")[2] or m[1] or m[2] or ""))
    return out


_DUMPED = re.compile(r"-- Verilog code after preprocessor --\n(.*?)-- END OF DUMP --", re.DOTALL)


def files_read(parsed: str) -> list[str]:
    """The files that `read_verilog -ppdump` read, also by an `include, in their order."""
    return [name for text in _DUMPED.findall(parsed) for name in re.findall(r'`file_push "([^"\n]*)"', text)]


_OF_UNITS = re.compile(r"""//[^\n]*|/\*.*?\*/|`include\s*"(?P<file>[^"\n]*)"|"(?:[^"\\\n]|\\.)*"|"""
                       r"`timescale(?P<unit>[^/\n]*)|(?P<reset>`resetall\b)|(?P<module>\b(?:macro)?module\b)", re.DOTALL)


def one_time_unit(files: Iterable[tuple[str, str]]) -> bool:
    """Whether all modules count their delays in one unit: Yosys drops each `timescale.
    `files`: the name and text of each, in the order in which they are read. A `timescale
    that an `ifdef may leave out counts too."""
    units, todo, now = set(), list(files), None

    def read(text: str) -> None:
        nonlocal now
        for m in _OF_UNITS.finditer(text):
            if m["unit"] is not None:
                now = "".join(m["unit"].split())
                units.add(now)
            elif m["reset"]:
                now = None
            elif m["module"]:
                units.add(now)
            elif m["file"] and todo and todo[0][0].replace("\\", "/").endswith(m["file"].rpartition("../")[2]):
                read(todo.pop(0)[1])

    while todo:
        read(todo.pop(0)[1])
    return len(units) < 2


def in_verilog(before: str, raw: str, after: str, parsed: str, one_unit: bool = True) -> str:
    """Why this design has several meanings, or "". The netlist is flat, `before`
    and `after` `proc` (`raw`: see _check); `parsed`: a `read_verilog -dump_ast1 -ppdump` output,
    with a text for each file; `one_unit`: see one_time_unit."""
    text = _Text(parsed)
    code = "\n".join(_DUMPED.findall(parsed))
    delayed = delayed_nets(code)
    if late := samples_late(code):
        return (f"one meaning for '{late}': a clocked block waits (`#`) before it reads, so it samples "
                "what others changed at that edge (delay only the assignment: `q <= #1 d`")
    at_once: dict[str, set[str]] = defaultdict(set)     # place of a block -> names
    passing: dict[str, set] = defaultdict(set)
    for place, clocked, body in text.blocks():
        if clocked:
            at_once[place] |= set_at_once(body)
        else:
            delayed |= sv_ast.set_later(body)
        for name, values in passing_values(body).items():
            passing[name] |= values
    anywhere = set().union(*at_once.values())

    # Only the netlist before `proc` still has the blocks.
    flat = _Races(before)
    owners: dict[tuple[str, int], set[int]] = defaultdict(set)
    places, late = [], set()
    for n, lines in enumerate(flat.net.mod.processes):
        body, at = sv_feedback.parse_process(lines)
        clocked = _is_clocked(lines)
        places.append(flat.net.mod.places[n])
        written = set()
        for line in lines[at:]:
            if line.split()[:1] == ["memwr"]:
                written.add((line.split()[1], 0))
            elif pair := rtlil.assignment(line):
                written |= {b for b in flat.net.mod.bits(pair[0]) if not isinstance(b, str)}
        named = {(flat.name(wire), at) for wire, at in written}
        if clocked:
            for bit in named:
                owners[bit].add(n)
        elif flat.read_over_a_wire([b for sig in _switches(body) for b in flat.net.mod.bits(sig)],
                                   written):
            late |= named

    def set_with_equals(name: str, at: int) -> bool:
        blocks = owners.get((name, at)) or ()
        return any(_plain(name) in at_once.get(places[n], anywhere) for n in blocks) \
            if blocks else _plain(name) in anywhere

    return _check(after, Source(
        owner=lambda *bit: next(iter(owners[bit])) if len(owners.get(bit, ())) == 1 else None,
        at_once=set_with_equals, passing=passing,
        writers=lambda name: len(owners.get((name, 0), ())),
        late=lambda *bit: bit in late, delayed=frozenset(delayed), delays=non_blocking_delays(code),
        one_unit=one_unit), raw)


def _is_clocked(process: list[str]) -> bool:
    return any(re.match(r" *sync (?:posedge|negedge|edge) ", line) for line in process)


def _switches(body: list) -> Iterator[str]:
    """The signals a process decides on."""
    for target, value in body:
        if not isinstance(value, str):
            yield target
            for _, arm in value:
                yield from _switches(arm)


# --- SystemVerilog ------------------------------------------------------------
def in_systemverilog(raw: str, netlist: str, writes: sv_ast.Writes) -> str:
    """Why this design (flat, after `proc`) has several meanings, or "". `raw`: see _check."""

    def signals(name: str) -> set[int]:
        # A register of an array of instances is not in the front end's list.
        path = sv_ast.without_indexes(name)
        return writes.exact.get(name) or writes.exact.get(re.sub(r"(?:\[[^\]]*\])+$", "", name)) \
            or writes.paths.get(path) or writes.names.get(path.rpartition(".")[2], set())

    def blocks(name: str, at: int) -> list[set[int]]:
        """Of each signal it may be, the blocks that write this bit."""
        return [{block for block, bits in writes.blocks.get(s, {}).items()
                 if bits is None or at in bits} for s in signals(name)]

    def owner(name: str, at: int) -> Owner:
        by = blocks(name, at)
        if not by or any(len(b) != 1 for b in by):
            return None
        return frozenset().union(*by), "" if len(by) == 1 else name.rpartition(".")[0]

    def at_once(name: str, _at: int) -> bool:
        found = signals(name)
        if not found:       # not known: it may be, but for a register that $past makes
            return not name.rpartition(".")[2].startswith("$$past$")
        return bool(found & writes.at_once)

    passing: dict[str, set] = defaultdict(set)
    for body in writes.bodies:
        for name, values in passing_values(body).items():
            passing[name] |= values
    return _check(netlist, Source(
        owner=owner, at_once=at_once, passing=passing, delayed=frozenset(writes.delayed),
        instances=frozenset(writes.instances - {""}),
        inputs=frozenset(writes.inputs), outputs=frozenset(writes.outputs), delays=writes.delays,
        peeked=frozenset(n for n, found in writes.exact.items() if found & writes.peeked),
        writers=lambda name: max((len(writes.blocks.get(s, ())) for s in signals(name)), default=0)), raw)
