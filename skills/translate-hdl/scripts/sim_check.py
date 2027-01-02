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
only a gate whose enable changes while the clock holds it is accepted. A reset
made by logic may pulse while its sources change one after the other: it may
have one register bit, no clock, and each source once.

A clock may also arrive late: every VHDL signal on its way takes a delta cycle,
and so does `<=` or a delay in Verilog. A register on it then samples what a
register on the original clock has just changed.

An asynchronous load is transparent in the netlist, while simulation loads at
the edges in the sensitivity list only. A comparison with x is x in simulation,
so an `if` takes its `else`; the solver takes the x for a 0.
"""

from __future__ import annotations

import re
from collections import ChainMap, Counter, defaultdict
from collections.abc import Callable, Iterable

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

    def __init__(self, mod: rtlil.Module, words: frozenset[str] = frozenset()):
        """`words`: the names in the VHDL source, in lower case, that GHDL may give too."""
        self.mod, self.words = mod, words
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
        self._starts: dict[Bit, Bit | str] | None = None
        self._follows: dict[Bit, tuple[Bit, bool] | None] = {}
        self._waits: set | None = None
        self._passed: dict[tuple[int, bool], set] = {}
        self._clocks: set | None = None
        self._gated: dict[Bit, Bit] = {}        # a gate's output -> its input with the clock
        self._down: dict[tuple[int, Bit | str], bool] = {}
        self._above: dict[Bit | str, tuple[set, set]] = {}
        self._named = {self.root((wire, at)) for wire in mod.source for at in range(mod.widths[wire])}
        # The units that `flatten` dissolved, for a name's scope.
        self.units = {name.lstrip("\\") for name in mod.instances}

    def _start(self, bit: Bit) -> bool | None:
        """The start value of a register's bit, None if it has none."""
        if self._starts is None:
            self._starts = {self.root(b): value for wire, given in self.mod.init.items()
                            for b, value in zip(self.mod.bits(wire), self.mod.bits(given), strict=False)}
        return self.level(self._starts.get(bit, "x"), {})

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
            passed = self._passed_by(bit)
            if passed is None:
                break
            bit, inverted = passed
            rising ^= inverted
        return bit, rising

    def _passed_by(self, bit: Bit) -> tuple[Bit, bool] | None:
        """The one net that this output of a cell follows, and whether inverted:
        `~a`, `a ^ 1`, `a == 0`, `s ? 0 : 1`, `a & on` where `on` is always 1."""
        if bit not in self._follows:
            i, out = self.driver[bit], None
            if self.combinational(i) and "Y" in self.pins[i]:
                nets = {b for b in self.sources(i, bit, self.fixed)
                        if not isinstance(b, str) and b not in self.fixed}
                if len(nets) == 1:
                    net = nets.pop()
                    low, high = (self._evaluate(i, ChainMap({net: v}, self.fixed))[self.place[bit]]
                                 for v in (False, True))
                    out = (net, low) if None not in (low, high) and low != high else None
            self._follows[bit] = out
        return self._follows[bit]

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
        return self._settle({**self.fixed, **known}, [i for b in known for i in self.readers(b)])

    @property
    def fixed(self) -> Values:
        """The nets that are constant whatever the inputs and registers are."""
        if self._fixed is None:
            self._fixed = self._settle({}, range(len(self.kinds)))
        return self._fixed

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
                # An input that gates it in two places may give a pulse in between.
                twice = self.cone([net], self.fixed, through_latches=False) \
                    & self.cone(enable, self.fixed, through_latches=False) - set(self.driver)
                # `~clk | x` is not low whenever the clock is high.
                held = self.level(net, self.settled(dict([holds])))
                if not twice and held == (inverted == low) \
                        and self._changes_only_at(enable, holds, way | nets, (net, held)):
                    self._gated[bit] = net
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
        elif kind == "$mux" and any(self.level(pins[p][at], self.fixed) is not None for p in "AB"):
            constant, other = "AB" if self.level(pins["A"][at], self.fixed) is not None else "BA"
            low = not self.level(pins[constant][at], self.fixed)
            # `s ? x : 0` is `s & x`, `s ? 1 : x` is `s | x`.
            inverted = low == (constant == "B")
            return [((pins["S"][0], inverted), [pins[other][at]], low),
                    ((pins[other][at], False), pins["S"], low)]
        else:
            return []
        low = kind in ("$and", "$logic_and")
        return [((clock[0], False), enable, low) for clock, enable in ((one, two), (two, one))
                if len(clock) == 1]

    def _changes_only_at(self, bits: Iterable, edge: Event, way: frozenset,
                         clock: Event) -> bool:
        """Whether registers and latches change these bits at this edge only. An
        input that is no clock itself is taken to change while the clock is held, and
        it must be read once: `a & ~a` may give a pulse whenever it changes. `clock`:
        the net that the gate reads, and the level of it that holds the output."""
        cone = self.cone(bits, self.fixed, through_latches=False)
        reads = Counter(source for bit in cone if self.driver.get(bit) not in self._state()
                        and bit in self.driver
                        for source in dict.fromkeys(self.sources(self.driver[bit], bit, self.fixed)))
        again = self.cone([b for b, n in reads.items() if n > 1], self.fixed, through_latches=False)
        if not again <= set(self.driver):
            return False
        for bit in cone:
            i = self.driver.get(bit)
            if i is None:
                if edge[0] in self.driver or bit == edge[0] or bit in self._waited_for():
                    return False
            elif self.kinds[i] == "$dlatch" or i in self.flops:
                port = "EN" if self.kinds[i] == "$dlatch" else "CLK"
                level = is_on(self.mod.params[i].get(f"{port}_POLARITY"))
                own = self.behind(self.pins[i][port][0], level, way)
                if not own or own[0] != edge or any(p in self.pins[i] for p in RESETS):
                    return False
                # A latch that does not wait for the gate's own clock may open before it.
                if port == "EN" and clock[0] not in own[1]:
                    return False
                # `clk & x` low does not say that clk is. It need not, if that is what
                # the gate reads too.
                if port == "EN" and not {edge, self.edge(*clock)} & self._implied(
                        self.pins[i][port][0], level):
                    return False
            elif not self.combinational(i) or self.kinds[i].startswith("$memrd"):
                return False
        return True

    def _implied(self, bit, level: bool, way: frozenset = frozenset()) -> set[Event]:
        """The nets that have a known level whenever this one has that level."""
        bit, level = self.edge(bit, level)
        out, i = {(bit, level)}, self.driver.get(bit)
        if i is not None and self.combinational(i) and bit not in way:
            for (net, inverted), _, low in self._gate(i, bit):
                if level == low:
                    out |= self._implied(net, level != inverted, way | {bit})
        return out

    def _is_divided(self, net) -> bool:
        """Whether the edges of this clock come from a register."""
        source = self.event(net, True)
        return source is not None and self.driver.get(source[0]) in self.flops

    def _waited_for(self) -> set:
        """The nets whose edges a register waits for, through inverters only."""
        if self._waits is None:
            self._waits = {self.edge(b, True)[0] for i in self.flops
                           for p in ("CLK", *RESETS) for b in self.pins[i].get(p, ())}
        return self._waits

    def clock_nets(self) -> set:
        """The clocks, without the resets, and what is behind their gates."""
        if self._clocks is None:
            nets = {self.domain(i)[0] for i in self.flops}
            self._clocks = nets | {found[0] for found in (self.event(b, True) for b in nets) if found}
        return self._clocks

    def clocks(self) -> set:
        """The nets whose edges a register waits for, also behind a gate."""
        return self._waited_for() | self.clock_nets()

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
                            port in RESETS and self.domain(i)[0]
                        if key not in known:
                            known[key] = self.event(*key[:2]) is not None if port not in RESETS else \
                                self.is_pulse_free(bit) and not self._is_own_clock(bit, i)
                        if not known[key]:
                            out.append((i, bit))
        return out

    def _is_own_clock(self, reset, i: int) -> bool:
        """Whether this reset of a flop is also (part of) its clock."""
        own = self.domain(i)[0]
        if isinstance(own, str):
            return False
        nets = self._clocked_by(own)[0] | {(self.event(own, True) or (own,))[0]}
        return self.edge(reset, True)[0] in nets

    def is_pulse_free(self, bit) -> bool:
        """Whether this net, a reset or the enable of a latch, has no pulse in
        simulation that the netlist lacks. It may be an input, a register, or
        logic that reads each of its sources once: any inputs that are no clock,
        and one register bit. That must not change at an edge of a signal that the
        net itself also comes from, a little after its own edge (reset by a
        register), or a little after another one (on a divided clock)."""
        net = self.edge(bit, True)[0]
        if self.driver.get(net) is not None and self.driver[net] not in self.flops \
                and not self._is_simple(net):
            return False
        return self.sources_are_apart(net)

    def _is_simple(self, net) -> bool:
        seen, todo, flops = set(), [net], 0
        while todo:
            bit = todo.pop()
            if isinstance(bit, str) or bit in self.fixed:
                continue
            i = self.driver.get(bit)
            flops += i in self.flops
            if bit in seen or bit in self.clock_nets() or flops > 1 or (
                    i is not None and i not in self.flops
                    and (not self.combinational(i) or self.kinds[i].startswith("$memrd"))):
                return False
            seen.add(bit)
            if i is not None and i not in self.flops:
                todo += dict.fromkeys(self.sources(i, bit, self.fixed))
        return True

    def sources_are_apart(self, net) -> bool:
        """Whether the registers that make this net change at one moment only."""
        cone = self.cone([net], self.fixed)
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

    # --- clocks that arrive late ------------------------------------------------
    def delays(self, i: int, slow: Callable[[Bit, Bit | None], bool]) -> frozenset[Bit]:
        """The nets on the way of a flop's clock that `slow` calls late. It gets a net
        and what is connected to it, None for the output of a cell."""
        return self._delays(self.mod.bits(self.mod.cells[i][1].get("CLK", "")), slow)

    def _delays(self, todo: list, slow: Callable[[Bit, Bit | None], bool]) -> frozenset[Bit]:
        out, seen, todo = set(), set(), list(todo)
        while todo:
            bit = todo.pop()
            while not isinstance(bit, str) and bit not in seen:
                seen.add(bit)
                if slow(bit, self.alias.get(bit)):
                    out.add(bit)
                if bit not in self.alias:
                    todo += self._clock_side(bit)
                    break
                bit = self.alias[bit]
        return frozenset(out)

    def _clock_side(self, bit: Bit) -> list:
        """The inputs, as named in the netlist, through which a cell gets the clock."""
        i = self.driver.get(bit)
        if i is None or not self.combinational(i):
            return []
        before, _ = self.edge(bit, True)
        if before != bit:
            clocks = {self.edge(b, True)[0] for b in self.inputs(i)}
            clocks = set(self.inputs(i)) if before in clocks else set()
        else:
            clocks = {self._gated[bit]} if self.behind(bit, True) and bit in self._gated else set()
        out = self._out_ports(i)
        return [b for port, sig in self.mod.cells[i][1].items() if port not in out
                for b in self.mod.bits(sig) if self.root(b) in clocks]

    def overtaken(self, slow: Callable[[Bit, Bit | None], bool],
                  before: Callable[[frozenset, frozenset, int], bool]) -> list[int]:
        """Flops that sample what others change at the same edge of a clock, which
        reaches these earlier. `before`: whether a clock with the first delays is
        there no later than one with the second, and so many deltas."""
        flops = [i for i in self.flops if "CLK" in self.pins[i]]
        late = {i: self.delays(i, slow) for i in flops}
        if not any(late.values()):
            return []
        groups = defaultdict(list)
        for i in flops:
            net, rising = self.domain(i)
            groups[self.event(net, rising) or (net, rising)].append(i)
        found = []
        for together in groups.values():
            for delays in {late[i] for i in together} - {frozenset()}:
                moving = self.moved_by([i for i in together if not before(delays, late[i], 0)])
                found += [i for i in together if late[i] == delays
                          and any(b in moving for b in self.data(i) + self._async(i))]
        return found + self._opened_late(flops, late, slow, before)

    def _async(self, i: int) -> list:
        return [b for port in (*RESETS, "AD") for b in self.pins[i].get(port, ())]

    def _opened_late(self, flops: list[int], late: dict[int, frozenset],
                     slow: Callable[[Bit, Bit | None], bool],
                     before: Callable[[frozenset, frozenset, int], bool]) -> list[int]:
        """Flops on a gated clock that comes later to the gate than the edge at
        which its enable changes."""
        gates = {}
        for gate, clock in self._gated.items():
            i = self.driver[gate]
            here = self._delays([b for sig in self.mod.cells[i][1].values() for b in self.mod.bits(sig)
                                 if self.root(b) == clock], slow)
            made_of = {self.driver[b] for b in self.cone(
                [b for b in self.inputs(i) if b != clock], self.fixed, through_latches=False)
                if self.driver.get(b) in self._state()}
            gates[gate] = any(not before(here, self._delays(self.mod.bits(
                self.mod.cells[s][1].get("EN" if LATCH.match(self.kinds[s]) else "CLK", "")), slow), 1)
                for s in made_of)
        return [i for i in flops if late[i] and any(
            gates.get(b) for b in (self.behind(*self.domain(i)) or ((), ()))[1])]

    def moved_by(self, flops: Iterable[int]) -> set:
        """All that changes when these do, also by their use as an asynchronous reset."""
        out: set = set()
        more = self.changed_by(flops)
        while more:
            out |= self.spread(more, True)
            more = [b for i in self.flops if any(b in out for b in self._async(i))
                    for b in self.changed_by([i]) if not isinstance(b, str) and b not in out]
        return out

    def changed_by(self, flops: Iterable[int]) -> list:
        """What these flops drive, and what is read from the memories they write."""
        flops = list(flops)
        start = [b for i in flops for b in self.outputs(i)]
        written = {self.memory(i) for i in flops if self.kinds[i].startswith("$memwr")}
        return start + [b for i, k in enumerate(self.kinds) if k.startswith("$memrd")
                        and self.memory(i) in written and i not in self.flops for b in self.outputs(i)]

    def takes_a_delta(self, bit: Bit, source: Bit | None) -> bool:
        """Whether this net is a VHDL signal that an assignment gives its value, or a
        port that a port map connects to an expression, not to a signal."""
        if source is None or isinstance(source, str) or self._is_expression(bit):
            return False
        return self.unit(bit[0]) == self.unit(source[0]) or self._is_expression(source)

    def _is_expression(self, bit: Bit) -> bool:
        """Whether GHDL gave this net its name, `n12`; a signal may have such a name too."""
        name = self.mod.source.get(bit[0], "").rpartition(".")[2]
        return not name or bool(re.fullmatch(r"n\d+(?:_q)?", name)) and name not in self.words

    def unit(self, wire: str) -> str:
        """The instance that a net is in, by its name."""
        name = self.mod.source.get(wire, wire.lstrip("\\$")).replace(" ", ".")
        while name and name not in self.units:
            name = name.rpartition(".")[0]
        return name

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

    def spread(self, start, through_latches: bool | None = None) -> set:
        """Every bit that these bits can change without a clock edge.
        `through_latches`: by what they hold (None), also by their enables (True)."""
        out, todo = set(), [b for b in start if not isinstance(b, str)]
        first = set(todo)
        while todo:
            bit = todo.pop()
            if bit in out:
                continue
            out.add(bit)
            for i in self.readers(bit):
                if self.combinational(i) or (LATCH.match(self.kinds[i]) and (
                        through_latches or first & self.passed_on(i))):
                    todo += [b for b in self.outputs(i) if not isinstance(b, str)
                             and (self.kinds[i] not in _BITWISE or bit in self.sources(i, b))]
        return out

    def passed_on(self, latch: int, by_wire: bool = False,
                  renamed: Callable[[Bit], bool] = lambda _: False) -> set[Bit]:
        """All that the data of a latch depends on while it is open. `by_wire`: the data
        may still see another level of the enable than the latch does, also by another
        name of the same net (`renamed`)."""
        if (latch, by_wire) not in self._passed:
            pins = self.pins[latch]
            on = pins["EN"][0] if "EN" in pins else "1", is_on(self.mod.params[latch].get("EN_POLARITY", "1"))
            levels = dict([on])
            if not by_wire:
                levels = dict([self.edge(*on)])
            # Unnamed nets are of the block itself: it takes them all from one signal.
            while by_wire and on[0] in self.driver and on[0] not in self._named \
                    and (behind := self._passed_by(on[0])) and behind[0] not in levels:
                on = behind[0], on[1] != behind[1]
                levels[on[0]] = on[1]
            if by_wire:
                # An input or a register is what is behind the wire.
                levels = {b: v for b, v in levels.items() if b in self.driver
                          and self.combinational(self.driver[b]) and not renamed(b)}
            known = {} if isinstance(on[0], str) else self.settled(levels)
            self._passed[latch, by_wire] = self.cone(pins.get("D", ()), known)
        return self._passed[latch, by_wire]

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
                moving |= self.moved_by(together)
            found += [i for i in clocked if any(b in moving for b in self.data(i))]
        return found

    def _resets(self, i: int) -> set[Event]:
        return {self.edge(b, is_on(self.mod.params[i].get(f"{port}_POLARITY", "1")))
                for port in RESETS for b in self.pins[i].get(port, ()) if not isinstance(b, str)}

    def cleared_at_its_clock(self, bit) -> bool:
        """Whether a register behind this net may take a value at its clock edge and
        lose it at once, to an asynchronous reset that changes at that edge too."""
        def moment(i: int) -> Event:
            return self.event(*self.domain(i)) or self.domain(i)

        for i in self._registers([bit]):
            for reset, active in self._resets(i):
                for b in self.cone([reset], self.fixed) if reset in self.driver else ():
                    r = self.driver.get(b)
                    if r in self.flops and "CLK" in self.pins[r] and moment(r) == moment(i) \
                            and not self._only_released(b, reset, active):
                        return True
        return False

    def _registers(self, bits: Iterable) -> set[int]:
        return {self.driver[b] for b in self.cone(bits, self.fixed, through_latches=False)
                if self.driver.get(b) in self.flops and "CLK" in self.pins[self.driver[b]]}

    def _only_released(self, bit, reset, active: bool) -> bool:
        """Whether a clock edge can only end this reset, as in a synchronizer: registers
        in a row, which the same reset gives one value and a constant the other."""
        first, seen, given, starts = self.driver[bit], set(), set(), []
        while bit not in seen:
            seen.add(bit)
            i = self.driver.get(bit)
            if i not in self.flops or not {"ARST", "ALOAD"} & set(self.pins[i]) or "D" not in self.pins[i] \
                    or self.domain(i) != self.domain(first) or self._resets(i) != self._resets(first):
                return False
            at = -1 - self.place[bit]
            on = self.level(self.pins[i]["AD"][at], self.fixed) if "ALOAD" in self.pins[i] else \
                re.sub(r".*'", "", self.mod.params[i].get("ARST_VALUE", ""))[at:][:1] == "1"
            given.add(on)
            starts.append(self._start(bit))
            # A start value that differs would come through, and switch the reset on.
            if (starts[0] is None) != (starts[-1] is None) or len(starts) > 1 and starts[-2] != on == starts[-1]:
                return False
            if on is None or len(given) > 1 or len(seen) == 1 and self.level(reset, self.settled({bit: on})) != active:
                return False
            source = self.pins[i]["D"][at]
            level = self.level(source, self.fixed)
            if level is not None:
                return level != on
            bit = source
        return False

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
                highest = sum(1 << at for at, b in enumerate(reversed(pins["ADDR"])) if b != "0")
                if words <= highest:
                    start += self.outputs(i)
        moving = self.spread(start, True)
        for i in range(len(self.kinds)):
            if not self.combinational(i) and any(b in moving for b in self.inputs(i)):
                return True
        outs = [self.root((w, k)) for w, way in self.mod.ports.items() if way != "input"
                for k in range(self.mod.widths[w])]
        return any(b in moving or b == "x" for b in outs)


def problem(mod: rtlil.Module, known: dict[str, str], before: rtlil.Module | None = None,
            vhdl: frozenset[str] | None = None) -> str:
    """Why the netlist does not behave as the design simulates; "" if it does.
    `before`: the same netlist before Yosys simplified anything. `vhdl`: the
    names in the source, if it is VHDL (see Netlist)."""
    net = Netlist(mod)

    def names(cells: list[int], net: Netlist = net) -> str:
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

    # Yosys takes out logic such as `a & ~a`, which may give a pulse in simulation.
    old = Netlist(before, vhdl or frozenset()) if before else net
    for one in (net, old):
        unsafe = one.unsafe_clocks()
        if not unsafe:
            continue
        made_of = {one.driver[b] for _, clock in unsafe for b in one.cone([clock])
                   if one.driver.get(b) in one.flops}
        return (f"the clock or reset of {names([i for i, _ in unsafe], one)} is made by logic"
                + (f" from {names(sorted(made_of), one)}" if made_of else "")
                + ": simulation may see an edge that the netlist lacks, or the reverse; compared are "
                "only a gate whose enable changes while the clock is held, and a reset from inputs "
                "and one register bit without the clock")
    if vhdl is not None:
        # Yosys takes an inverter out of a clock, and the name of the signal with it.
        late = old.overtaken(old.takes_a_delta, lambda one, two, more: len(one) <= len(two) + more)
        if late:
            return (f"the clock of {names(late, old)} goes through a signal assignment, so it comes a "
                    "delta cycle late and simulation samples the new value of a register on the "
                    "original clock; the netlist samples the old one (use one clock signal)")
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
