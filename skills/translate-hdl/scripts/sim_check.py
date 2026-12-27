# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Find registers and comparisons that simulate differently from their netlist.

The clock model (`clk2fflogic`) gives every register the data from just before
its clock edge. Simulation does too, as long as the data does not change at
that very moment. It does when

* the clock comes from a register (a divider, a strobe): whatever changes
  together with that register has its new value by the time the edge arrives;
* the data depends on the clock itself.

An asynchronous reset gives a register, or a clock made by one, a second moment
to change. Which comes first is not worked out: on a clock made by a register,
only one reset is accepted, an input that resets the reading register too.

A clock made by logic may also give an edge in one of the two only: with
`clk & e`, simulation sees the clock rise before `e` changes at that edge. So
only a gate whose enable changes while the clock holds it is accepted.

An asynchronous load is transparent in the netlist, while simulation loads at
the edges in the sensitivity list only. A comparison with x is x in simulation,
so an `if` takes its `else`; the solver takes the x for a 0.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable

import rtlil

_FLOP = re.compile(r"\$(?:s|a|al)?dff(?:e|ce|sr|sre)?$")
LATCH = re.compile(r"\$(?:ad|d)latch(?:sr)?$")
_COMPARE = {"$eq", "$ne", "$eqx", "$nex", "$lt", "$le", "$gt", "$ge"}
_DIVIDE = {"$div", "$mod", "$divfloor", "$modfloor", "$pow"}
# Bit n of the output depends on bit n of these inputs only (and on S).
_BITWISE = {"$not", "$pos", "$buf", "$and", "$or", "$xor", "$xnor", "$mux"}
_OUTPUTS = ("Y", "Q", "X", "CO", "RD_DATA")
RESETS = ("ARST", "ALOAD", "SET", "CLR")

Bit = tuple[str, int]
Event = tuple["Bit | str", bool]        # a net and its new level
Values = dict[Bit, bool]


def is_on(value: str | None) -> bool:
    return str(value).endswith("1")


# --- three values: True, False, None (not known) -------------------------------
def _not(val: bool | None) -> bool | None:
    return None if val is None else not val


def _all(vals: Iterable) -> bool | None:
    vals = set(vals)
    return False if False in vals else None if None in vals else True


def _any(vals: Iterable) -> bool | None:
    return _not(_all(map(_not, vals)))


def _same(a: bool | None, b: bool | None) -> bool | None:
    return None if None in (a, b) else a == b


_BITS = {"$not": _not, "$pos": lambda a: a, "$buf": lambda a: a,
         "$and": lambda *ab: _all(ab), "$or": lambda *ab: _any(ab), "$xnor": _same,
         "$xor": lambda a, b: _not(_same(a, b))}
_WORDS = {"$reduce_and": _all, "$reduce_or": _any, "$reduce_bool": _any, "$logic_not": _not,
          "$logic_and": lambda *ab: _all(ab), "$logic_or": lambda *ab: _any(ab)}
_EQUAL = {"$eq", "$eqx", "$ne", "$nex"}


class Netlist:
    """One flat module as a graph of bits, after `proc`."""

    def __init__(self, mod: rtlil.Module):
        self.mod = mod
        self.alias: dict[Bit, Bit | str] = {}
        for left, right in mod.connects:
            for a, b in zip(mod.bits(left), mod.bits(right), strict=False):
                if not isinstance(a, str):
                    self.alias[a] = b
        self.pins = [{port: [self.root(b) for b in mod.bits(sig)] for port, sig in ports.items()}
                     for _, ports in mod.cells]
        self.kinds = [kind for kind, _ in mod.cells]
        self.driver: dict[Bit, int] = {}
        self.place: dict[Bit, int] = {}         # in that output, from its lowest bit
        self.writes: dict[str, list[int]] = defaultdict(list)   # memory -> its write ports
        for i, kind in enumerate(self.kinds):
            if kind.startswith("$memwr"):
                self.writes[self.memory(i)].append(i)
            for port in self._out_ports(i):
                for at, b in enumerate(reversed(self.pins[i].get(port, ()))):
                    if not isinstance(b, str):
                        self.driver[b], self.place[b] = i, at
        self.flops = [i for i, k in enumerate(self.kinds) if _FLOP.match(k) or (
            k.startswith(("$memwr", "$memrd")) and is_on(mod.params[i].get("CLK_ENABLE")))]
        self._readers: dict[Bit, set[int]] | None = None
        self._fixed: Values | None = None
        self._clocks: set | None = None
        self._down: dict[tuple[int, Bit | str], bool] = {}
        self._above: dict[Bit | str, tuple[set, set]] = {}

    def memory(self, i: int) -> str:
        return self.mod.params[i].get("MEMID", "").strip('"').lstrip("\\")

    def root(self, bit):
        seen = set()
        while bit in self.alias and bit not in seen:
            seen.add(bit)
            bit = self.alias[bit]
        return bit

    def _out_ports(self, i: int) -> tuple[str, ...]:
        return (*_OUTPUTS, "DATA") if self.kinds[i].startswith("$memrd") else _OUTPUTS

    def outputs(self, i: int) -> list:
        return [b for port in self._out_ports(i) for b in self.pins[i].get(port, ())]

    def inputs(self, i: int) -> list:
        out = self._out_ports(i)
        return [b for port, bits in self.pins[i].items() if port not in out for b in bits]

    def combinational(self, i: int) -> bool:
        return i not in self._state()

    def _state(self) -> set[int]:
        if not hasattr(self, "_stateful"):
            self._stateful = set(self.flops) | {
                i for i, k in enumerate(self.kinds) if LATCH.match(k) or k.startswith("$memwr")}
        return self._stateful

    # --- clocks -------------------------------------------------------------
    def domain(self, i: int) -> tuple[Bit | str, bool]:
        """(net, rising) of the edge that changes a flop, through inverters."""
        bit = (self.pins[i].get("CLK") or ["0"])[0]
        return self.edge(bit, is_on(self.mod.params[i].get("CLK_POLARITY")))

    def edge(self, bit, rising: bool, way: set | None = None) -> Event:
        """The edge behind this one through inverters; `way`: collects the nets."""
        seen = set() if way is None else way
        while bit in self.driver and bit not in seen:
            seen.add(bit)
            i = self.driver[bit]
            source = self.pins[i].get("A", [])
            if self.kinds[i] in ("$not", "$pos", "$buf") and len(source) == len(self.pins[i]["Y"]):
                bit = source[self.pins[i]["Y"].index(bit)]
            elif self.kinds[i] == "$logic_not" and len(source) == 1:
                bit = source[0]
            else:
                break
            rising ^= self.kinds[i] in ("$not", "$logic_not")
        return bit, rising

    def sources(self, i: int, bit, values: Values | None = None) -> list:
        """The inputs of a combinational cell or a latch that this output bit
        depends on, while these values hold."""
        pins, kind, at = self.pins[i], self.kinds[i], -1 - self.place[bit]
        if values and kind in ("$mux", "$pmux"):
            arms, sure = self._arms(pins, at, values)
            return arms + ([] if sure else pins["S"])
        if kind == "$dlatch":
            closed = values and self.level(pins["EN"][0], values) \
                == (not is_on(self.mod.params[i].get("EN_POLARITY")))
            return [] if closed else [pins["D"][at], *pins["EN"]]
        if kind in _BITWISE:
            data = [pins[p] for p in ("A", "B") if p in pins]
            if all(len(d) == len(pins["Y"]) for d in data):
                return [d[at] for d in data] + pins.get("S", [])
        return self.inputs(i)

    def _arms(self, pins: dict[str, list], at: int, values: Values) -> tuple[list, bool]:
        """What a (parallel) multiplexer may pass on, and whether it is known to."""
        width, arms = len(pins["A"]), []
        # The last select bit belongs to the last word of B.
        for n, select in enumerate(reversed(pins["S"])):
            level = self.level(select, values)
            if level is not False:
                arms.append(pins["B"][at - n * width])
            if level:
                return arms[-1:], True
        return [*arms, pins["A"][at]], not arms

    # --- values that some known ones decide -----------------------------------
    @staticmethod
    def level(bit, values: Values) -> bool | None:
        return {"0": False, "1": True}.get(bit) if isinstance(bit, str) else values.get(bit)

    def settled(self, known: Values) -> Values:
        """All that these values decide by themselves, forward through the logic."""
        if self._fixed is None:
            self._fixed = self._settle({}, range(len(self.kinds)))
        return self._settle({**self._fixed, **known}, [i for b in known for i in self.readers(b)])

    def _settle(self, values: Values, cells: Iterable[int]) -> Values:
        todo = list(cells)
        while todo:
            i = todo.pop()
            if self.combinational(i) and "Y" in self.pins[i]:
                for bit, level in zip(reversed(self.pins[i]["Y"]), self._evaluate(i, values),
                                      strict=False):
                    if level is not None and bit not in values and not isinstance(bit, str):
                        values[bit] = level
                        todo += self.readers(bit)
        return values

    def _evaluate(self, i: int, values: Values) -> list[bool | None]:
        """The output of a cell, lowest bit first; None where it is not decided."""
        kind, pins, par = self.kinds[i], self.pins[i], self.mod.params[i]
        width = len(pins["Y"])
        if kind in ("$mux", "$pmux"):
            out = []
            for at in range(width):
                levels = {self.level(b, values) for b in self._arms(pins, -1 - at, values)[0]}
                out.append(levels.pop() if len(levels) == 1 else None)
            return out
        ports = [p for p in "AB" if p in pins]
        data = [[self.level(b, values) for b in reversed(pins[p])] for p in ports]
        if kind in _WORDS:
            words = [_any(d) for d in data] if "logic" in kind else data
            return [_WORDS[kind](*words), *[False] * (width - 1)]
        if kind in _BITS or kind in _EQUAL:
            signed = all(is_on(par.get(f"{p}_SIGNED")) for p in ports)
            size = width if kind in _BITS else max(map(len, data))
            data = [d + [d[-1] if signed else False] * (size - len(d)) for d in data]
            if kind in _BITS:
                return [_BITS[kind](*pair) for pair in zip(*data, strict=False)][:width]
            same = _all([_same(*pair) for pair in zip(*data, strict=True)])
            return [same if kind in ("$eq", "$eqx") else _not(same), *[False] * (width - 1)]
        return [None] * width

    def cone(self, start: Iterable, values: Values | None = None, *,
             through_latches: bool = True) -> set[Bit]:
        """All that these bits are computed from, back to the registers and inputs."""
        out: set[Bit] = set()
        todo = list(start)
        while todo:
            bit = todo.pop()
            if isinstance(bit, str) or bit in out or (values and bit in values):
                continue
            out.add(bit)
            i = self.driver.get(bit)
            if i is not None and i not in self.flops and (
                    through_latches or not LATCH.match(self.kinds[i])):
                todo += self.sources(i, bit, values)
        return out

    # --- clocks made by logic -------------------------------------------------
    def event(self, bit, rising: bool, way: frozenset = frozenset()) -> Event | None:
        """The edge of an input or a register that gives this edge; None if the
        clock is made by logic that may add or lose one."""
        found = self.behind(bit, rising, way)
        return found and found[0]

    def behind(self, bit, rising: bool, way: frozenset = frozenset()) -> tuple[Event, set] | None:
        """The same, with the nets on the way (`way`: those before this one)."""
        nets: set = set()
        bit, rising = self.edge(bit, rising, nets)
        i = self.driver.get(bit)
        nets.add(bit)
        if i is None or i in self.flops:
            return (bit, rising), nets
        for clock, enable, low in self._gate(i, bit) if not nets & way else ():
            net, inverted = clock
            found = self.behind(net, rising != inverted, way | nets)
            if found:
                edge = found[0]
                # The gate holds its output while the clock is on this level.
                holds = edge if rising != low else (edge[0], not edge[1])
                if self._changes_only_at(enable, holds, way | nets):
                    return edge, nets | found[1]
        return None

    def _gate(self, i: int, bit) -> list[tuple[tuple[Bit, bool], list, bool]]:
        """How an AND or OR can gate a clock: (clock and whether it is inverted,
        the enable, whether a low clock holds the output low)."""
        pins, kind, at = self.pins[i], self.kinds[i], -1 - self.place[bit]
        if kind in ("$and", "$or") and all(len(pins[p]) == len(pins["Y"]) for p in "AB"):
            one, two = ([pins[p][at]] for p in "AB")
        elif kind in ("$logic_and", "$logic_or") and self.place[bit] == 0:
            one, two = pins["A"], pins["B"]
        elif kind == "$mux" and {pins["A"][at], pins["B"][at]} & {"0", "1"}:
            constant, other = ("A", "B") if isinstance(pins["A"][at], str) else ("B", "A")
            low = pins[constant][at] == "0"
            # `s ? x : 0` is `s & x`, `s ? 1 : x` is `s | x`.
            inverted = low == (constant == "B")
            return [((pins["S"][0], inverted), [pins[other][at]], low),
                    ((pins[other][at], False), pins["S"], low)]
        else:
            return []
        low = kind in ("$and", "$logic_and")
        return [((clock[0], False), enable, low) for clock, enable in ((one, two), (two, one))
                if len(clock) == 1]

    def _changes_only_at(self, bits: Iterable, edge: Event, way: frozenset) -> bool:
        """Whether registers and latches change these bits at this edge only. An
        input that is no clock itself is taken to change while the clock is held."""
        for bit in self.cone(bits, through_latches=False):
            i = self.driver.get(bit)
            if i is None:
                if edge[0] in self.driver or bit in self.clocks():
                    return False
            elif self.kinds[i] == "$dlatch" or i in self.flops:
                port = "EN" if self.kinds[i] == "$dlatch" else "CLK"
                own = self.event(self.pins[i][port][0],
                                 is_on(self.mod.params[i].get(f"{port}_POLARITY")), way)
                if own != edge or any(p in self.pins[i] for p in RESETS):
                    return False
            elif not self.combinational(i) or self.kinds[i].startswith("$memrd"):
                return False
        return True

    def _is_divided(self, net) -> bool:
        """Whether the edges of this clock come from a register."""
        source = self.event(net, True)
        return source is not None and self.driver.get(source[0]) in self.flops

    def clocks(self) -> set:
        """The nets whose edges a register waits for."""
        if self._clocks is None:
            self._clocks = {self.edge(b, True)[0] for i in self.flops
                            for p in ("CLK", *RESETS) for b in self.pins[i].get(p, ())}
        return self._clocks

    def unsafe_clocks(self) -> list[tuple[int, Bit]]:
        """(register, clock) where that clock or asynchronous reset is made by
        logic that may give another edge in simulation than in the netlist."""
        out, known = [], {}
        for i, pins in enumerate(self.pins):
            for port in ("CLK", "TRG", *RESETS):
                if port in pins and (i in self.flops or port == "TRG"):
                    for at, bit in enumerate(pins[port]):
                        way = self.mod.params[i].get(f"{port}_POLARITY", "1")
                        key = bit, is_on(way if port != "TRG" else way[at + len(way) - len(pins[port])]), \
                            port in RESETS
                        if key not in known:
                            known[key] = self._reset_is_safe(bit) if key[2] else \
                                self.event(*key[:2]) is not None
                        if not known[key]:
                            out.append((i, bit))
        return out

    def _reset_is_safe(self, bit) -> bool:
        """A reset may be made by logic, unless one of its registers changes at an
        edge of a signal that the reset itself also comes from, a little after its own
        edge (reset by a register), or a little after another one (on a divided clock)."""
        net = self.edge(bit, True)[0]
        cone = self.cone([net])
        made_of = {self.driver[b] for b in cone if self.driver.get(b) in self.flops}
        if any(b in self.driver for i in made_of for b, _ in self._resets(i)):
            return False
        clocks = {self.domain(i)[0] for i in made_of}
        if len(clocks) > 1 and any(map(self._is_divided, clocks)):
            return False
        for i in made_of:
            for port in ("CLK", *RESETS):
                for b in self.pins[i].get(port, ()):
                    source, level = self.edge(b, is_on(self.mod.params[i].get(f"{port}_POLARITY")))
                    if source in cone and source != net and \
                            self.level(net, self.settled({source: level})) is None:
                        return False
        return True

    def clock_cone(self, net) -> tuple[set, set, set]:
        """What moves a clock net: (free nets, flops, edges that open a latch)."""
        nets, flops, opened = set(), set(), set()
        seen, todo = set(), [(net, frozenset())]
        while todo:
            bit, held = todo.pop()          # held: latches on the way, as (net, level)
            if isinstance(bit, str) or (bit, held) in seen:
                continue
            seen.add((bit, held))
            i = self.driver.get(bit)
            if i is None:
                if not held:
                    nets.add(bit)
            elif i in self.flops:
                # A latch that is closed after this flop's edge does not pass it on.
                edge = self.domain(i)
                if (edge[0], not edge[1]) not in held:
                    flops.add(i)
            elif LATCH.match(self.kinds[i]):
                gate = self.edge((self.pins[i].get("EN") or ["1"])[0],
                                  is_on(self.mod.params[i].get("EN_POLARITY")))
                opened.add(gate)
                todo += [(b, held | {gate}) for b in self.pins[i].get("D", ())]
            elif self.kinds[i].startswith("$memrd"):
                flops |= set(self.writes[self.memory(i)])
                todo += [(b, held) for b in self.pins[i].get("ADDR", ())]
            else:
                todo += [(b, held) for b in self.sources(i, bit)]
        return nets, flops, opened

    def _after(self, flop: int, net, seen: frozenset = frozenset()) -> bool:
        """Whether a flop only changes as a result of edges on this net."""
        own = self.domain(flop)[0]
        if own == net:
            return True
        if own in seen:
            return False
        if (own, net) not in self._down:
            nets, flops, opened = self.clock_cone(own)
            self._down[own, net] = bool(flops) and not nets and not opened and all(
                self._after(f, net, seen | {own}) for f in flops)
        return self._down[own, net]

    def readers(self, bit) -> set[int]:
        if self._readers is None:
            self._readers = defaultdict(set)
            for i in range(len(self.kinds)):
                for b in self.inputs(i):
                    if not isinstance(b, str):
                        self._readers[b].add(i)
        return self._readers.get(bit, set())

    def spread(self, start, through_latches: bool = False) -> set:
        """Every bit that these bits can change without a clock edge."""
        out, todo = set(), [b for b in start if not isinstance(b, str)]
        while todo:
            bit = todo.pop()
            if bit in out:
                continue
            out.add(bit)
            for i in self.readers(bit):
                if self.combinational(i) or (through_latches and LATCH.match(self.kinds[i])):
                    todo += [b for b in self.outputs(i) if not isinstance(b, str)
                             and (self.kinds[i] not in _BITWISE or bit in self.sources(i, b))]
        return out

    def data(self, i: int) -> list:
        """What a flop samples at its clock edge."""
        pins = self.pins[i]
        if self.kinds[i].startswith("$memrd"):
            return pins.get("ADDR", []) + pins.get("EN", [])
        ports = ("D", "SRST", "EN", "ADDR", "DATA")
        return [b for port in ports for b in pins.get(port, ())]

    def late_data(self) -> list[int]:
        """Flops whose data changes at the moment their clock does."""
        by_clock = defaultdict(list)
        for i in self.flops:
            by_clock[self.domain(i)[0]].append(i)
        state = [i for i in self.flops if not self.kinds[i].startswith("$memrd")
                 or is_on(self.mod.params[i].get("CLK_ENABLE"))]
        found = []
        for net, clocked in by_clock.items():
            if isinstance(net, str):
                continue
            nets, flops, opened = self.clock_cone(net)
            moving = self.spread(nets)
            edges = {self.domain(f) for f in flops} | opened
            if flops:
                together = [s for s in state if not self._after(s, net) and any(
                    edge != (self.domain(s)[0], not self.domain(s)[1]) for edge in edges)]
                start = [b for s in together for b in self.outputs(s)]
                written = {self.memory(s) for s in together if self.kinds[s].startswith("$memwr")}
                start += [b for i, k in enumerate(self.kinds)
                          if k.startswith("$memrd") and self.memory(i) in written
                          and i not in self.flops for b in self.outputs(i)]
                moving |= self.spread(start, True)
            found += [i for i in clocked if any(b in moving for b in self.data(i))]
        return found

    def _resets(self, i: int) -> set[Event]:
        return {self.edge(b, is_on(self.mod.params[i].get(f"{port}_POLARITY", "1")))
                for port in RESETS for b in self.pins[i].get(port, ()) if not isinstance(b, str)}

    def _clocked_by(self, net) -> tuple[set, set]:
        """All that makes a clock, back to the inputs: (nets, resets of its registers)."""
        if net not in self._above:
            nets, flops, todo = set(), set(), [net]
            while todo:
                clock = todo.pop()
                if clock in nets or isinstance(clock, str):
                    continue
                nets.add(clock)
                more, made_by, _ = self.clock_cone(clock)
                nets |= more - {clock}
                todo += [self.domain(f)[0] for f in made_by - flops]
                flops |= made_by
            self._above[net] = nets, {r for f in flops for r in self._resets(f)}
        return self._above[net]

    def mixed_resets(self) -> list[int]:
        """Flops on a divided clock for which another moment than its edges matters:
        an asynchronous reset that is not one input, which resets the flop too, or
        a clock further up that it reads."""
        readers = defaultdict(list)
        for i in self.flops:
            readers[self.domain(i)[0], frozenset(self._resets(i))].append(i)
        state = [i for i, k in enumerate(self.kinds) if i in self._state()]
        resets = {i: self._resets(i) | (self._clocked_by(self.domain(i)[0])[1]
                                        if "CLK" in self.pins[i] else set()) for i in state}
        found = []
        for (net, own), flops in readers.items():
            if isinstance(net, str) or not self._is_divided(net):
                continue
            nets, above = self._clocked_by(net)
            if len(own) > 1 or above - own or any(b in self.driver or b in nets for b, _ in own):
                found += flops
                continue
            other = [i for i in state if resets[i] - own]
            start = [b for i in other for b in self.outputs(i)] + list(nets)
            written = {self.memory(i) for i in other if self.kinds[i].startswith("$memwr")}
            start += [b for i, k in enumerate(self.kinds) if k.startswith("$memrd")
                      and self.memory(i) in written for b in self.outputs(i)]
            moving = self.spread(start, True)
            found += [i for i in flops if any(b in moving for b in self.data(i))]
        return found

    # --- loads, memories, comparisons ----------------------------------------
    def transparent(self) -> list[int]:
        """Flops with an asynchronous load of something that can change, or with
        both a set and a reset (releasing one while the other is active)."""
        out = []
        for i, kind in enumerate(self.kinds):
            pins, par = self.pins[i], self.mod.params[i]
            if kind.startswith("$aldff") and any(not isinstance(b, str) for b in pins["AD"]):
                out.append(i)
            if kind.startswith("$dffsr"):
                off = [str(int(not is_on(par.get(f"{p}_POLARITY")))) for p in ("SET", "CLR")]
                if any(s != off[0] and c != off[1]
                       for s, c in zip(pins["SET"], pins["CLR"], strict=False)):
                    out.append(i)
        return out

    def shared_memories(self) -> list[str]:
        """Memories written on more than one clock edge; Yosys cannot map them."""
        return [mem for mem, ports in self.writes.items() if len({
            self.domain(i) for i in ports if i in self.flops}) > 1]

    def compares_x(self) -> bool:
        return any("x" in pins.get(port, ()) for kind, pins in zip(self.kinds, self.pins)
                   if kind in _COMPARE for port in "AB")

    def makes_x(self) -> bool:
        """Whether an x can arise inside the design and reach its state or outputs."""
        start: list = []
        for i, kind in enumerate(self.kinds):
            pins, par = self.pins[i], self.mod.params[i]
            if "x" in self.inputs(i):
                if self.combinational(i):
                    start += self.outputs(i)
                elif any("x" in pins.get(p, ()) for p in ("D", "EN", "AD", "SRST", "ADDR", "DATA")):
                    return True
            elif kind in _DIVIDE:
                if kind == "$pow" or any(not isinstance(b, str) for b in pins["B"]) \
                        or "1" not in pins["B"]:
                    start += self.outputs(i)
            elif kind == "$shiftx":
                reach = (1 << len(pins["B"])) - 1 + len(pins["Y"])
                if is_on(par.get("B_SIGNED")) or reach > len(pins["A"]):
                    start += self.outputs(i)
            elif kind.startswith("$memrd"):
                words = self.mod.memories.get(self.memory(i), 0)
                low = {b for b in pins["ADDR"] if not isinstance(b, str)}
                if words < 1 << len(low):
                    start += self.outputs(i)
        moving = self.spread(start, True)
        for i in range(len(self.kinds)):
            if not self.combinational(i) and any(b in moving for b in self.inputs(i)):
                return True
        outs = [self.root((w, k)) for w, way in self.mod.ports.items() if way != "input"
                for k in range(self.mod.widths[w])]
        return any(b in moving or b == "x" for b in outs)


def problem(mod: rtlil.Module, known: dict[str, str]) -> str:
    """Why the netlist does not behave as the design simulates; "" if it does."""
    net = Netlist(mod)

    def names(cells: list[int]) -> str:
        found = set()
        for i in cells:
            bits = {b for b in net.outputs(i) if not isinstance(b, str)}
            named = [w for w in mod.source if any(
                net.root((w, k)) in bits for k in range(mod.widths[w]))]
            found.add(mod.source[min(named, key=len)] if named
                      else net.memory(i) or "an unnamed register")
        some = sorted(known.get(f, f).lstrip("\\") for f in found)
        some = [f if f.startswith("an unnamed") else f"'{f}'" for f in some]
        return ", ".join(some[:4]) + (f" and {len(some) - 4} more" if len(some) > 4 else "")

    unsafe = net.unsafe_clocks()
    if unsafe:
        made_of = {net.driver[b] for _, clock in unsafe for b in net.cone([clock])
                   if net.driver.get(b) in net.flops}
        return (f"the clock or reset of {names([i for i, _ in unsafe])} is made by logic"
                + (f" from {names(sorted(made_of))}" if made_of else "")
                + ": simulation may see an edge that the netlist lacks, or the reverse; only a gate "
                "whose enable changes while the clock is held is compared")
    late = net.late_data()
    if late:
        return (f"the clock of {names(late)} is made by a register, or is also used as data: "
                "simulation samples the new value, the netlist the old one")
    mixed = net.mixed_resets()
    if mixed:
        return (f"the clock of {names(mixed)} is made by a register, and an asynchronous reset or "
                "the original clock can change what it samples: simulation may sample another value "
                "than the netlist; compared is only one reset for all, straight from an input")
    loads = net.transparent()
    if loads:
        return (f"an asynchronous load of {names(loads)} (from a signal, or a set and a reset "
                "together): simulation loads only at the edges it waits for")
    shared = net.shared_memories()
    if shared:
        return f"a memory written on several clocks ({', '.join(sorted(shared)[:4])})"
    if net.compares_x():
        return "a comparison with x"
    return ""


def undriven(mod: rtlil.Module) -> list[str]:
    """Wires that no input, cell or connection drives, not even in part."""
    net = Netlist(mod)
    driven = {b[0] for i in range(len(net.kinds)) for port in _OUTPUTS + ("DATA",)
              for b in mod.bits(mod.cells[i][1].get(port, "")) if not isinstance(b, str)}
    driven |= {b[0] for left, _ in mod.connects for b in mod.bits(left) if not isinstance(b, str)}
    return [w for w in mod.widths if w not in driven and w not in mod.ports]


def makes_x(mod: rtlil.Module) -> bool:
    return Netlist(mod).makes_x()
