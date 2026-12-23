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

An asynchronous load is transparent in the netlist, while simulation loads at
the edges in the sensitivity list only. A comparison with x is x in simulation,
so an `if` takes its `else`; the solver takes the x for a 0.
"""

from __future__ import annotations

import re
from collections import defaultdict

import rtlil

_FLOP = re.compile(r"\$(?:s|a|al)?dff(?:e|ce|sr|sre)?$")
_LATCH = re.compile(r"\$(?:ad|d)latch(?:sr)?$")
_COMPARE = {"$eq", "$ne", "$eqx", "$nex", "$lt", "$le", "$gt", "$ge"}
_DIVIDE = {"$div", "$mod", "$divfloor", "$modfloor", "$pow"}
# Bit n of the output depends on bit n of these inputs only (and on S).
_BITWISE = {"$not", "$pos", "$buf", "$and", "$or", "$xor", "$xnor", "$mux"}
_OUTPUTS = ("Y", "Q", "X", "CO", "RD_DATA")

Bit = tuple[str, int]


def _on(value: str | None) -> bool:
    return str(value).endswith("1")


class _Netlist:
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
        self.writes: dict[str, list[int]] = defaultdict(list)   # memory -> its write ports
        for i, kind in enumerate(self.kinds):
            if kind.startswith("$memwr"):
                self.writes[self._memory(i)].append(i)
            for b in self.outputs(i):
                if not isinstance(b, str):
                    self.driver[b] = i
        self.flops = [i for i, k in enumerate(self.kinds) if _FLOP.match(k) or (
            k.startswith(("$memwr", "$memrd")) and _on(mod.params[i].get("CLK_ENABLE")))]
        self._readers: dict[Bit, set[int]] | None = None
        self._down: dict[tuple[int, Bit | str], bool] = {}

    def _memory(self, i: int) -> str:
        return self.mod.params[i].get("MEMID", "").strip('"').lstrip("\\")

    def root(self, bit):
        seen = set()
        while bit in self.alias and bit not in seen:
            seen.add(bit)
            bit = self.alias[bit]
        return bit

    def outputs(self, i: int) -> list:
        pins, kind = self.pins[i], self.kinds[i]
        return [b for port in _OUTPUTS for b in pins.get(port, ())] \
            + (pins.get("DATA", []) if kind.startswith("$memrd") else [])

    def inputs(self, i: int) -> list:
        out = (*_OUTPUTS, *(["DATA"] if self.kinds[i].startswith("$memrd") else []))
        return [b for port, bits in self.pins[i].items() if port not in out for b in bits]

    def combinational(self, i: int) -> bool:
        return i not in self._state()

    def _state(self) -> set[int]:
        if not hasattr(self, "_stateful"):
            self._stateful = set(self.flops) | {
                i for i, k in enumerate(self.kinds) if _LATCH.match(k) or k.startswith("$memwr")}
        return self._stateful

    # --- clocks -------------------------------------------------------------
    def domain(self, i: int) -> tuple[Bit | str, bool]:
        """(net, rising) of the edge that changes a flop, through inverters."""
        bit = (self.pins[i].get("CLK") or ["0"])[0]
        return self._edge(bit, _on(self.mod.params[i].get("CLK_POLARITY")))

    def _edge(self, bit, rising: bool) -> tuple[Bit | str, bool]:
        seen = set()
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

    def _sources(self, i: int, bit) -> list:
        """The inputs of a combinational cell that this output bit depends on."""
        pins = self.pins[i]
        if self.kinds[i] in _BITWISE:
            at = len(pins["Y"]) - pins["Y"].index(bit)
            data = [pins[p] for p in ("A", "B") if p in pins]
            if all(len(d) == len(pins["Y"]) for d in data):
                return [d[-at] for d in data] + pins.get("S", [])
        return self.inputs(i)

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
            elif _LATCH.match(self.kinds[i]):
                gate = self._edge((self.pins[i].get("EN") or ["1"])[0],
                                  _on(self.mod.params[i].get("EN_POLARITY")))
                opened.add(gate)
                todo += [(b, held | {gate}) for b in self.pins[i].get("D", ())]
            elif self.kinds[i].startswith("$memrd"):
                flops |= set(self.writes[self._memory(i)])
                todo += [(b, held) for b in self.pins[i].get("ADDR", ())]
            else:
                todo += [(b, held) for b in self._sources(i, bit)]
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
                if self.combinational(i) or (through_latches and _LATCH.match(self.kinds[i])):
                    todo += [b for b in self.outputs(i) if not isinstance(b, str)
                             and (self.kinds[i] not in _BITWISE or bit in self._sources(i, b))]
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
                 or _on(self.mod.params[i].get("CLK_ENABLE"))]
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
                written = {self._memory(s) for s in together if self.kinds[s].startswith("$memwr")}
                start += [b for i, k in enumerate(self.kinds)
                          if k.startswith("$memrd") and self._memory(i) in written
                          and i not in self.flops for b in self.outputs(i)]
                moving |= self.spread(start, True)
            found += [i for i in clocked if any(b in moving for b in self.data(i))]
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
                off = [str(int(not _on(par.get(f"{p}_POLARITY")))) for p in ("SET", "CLR")]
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
                if _on(par.get("B_SIGNED")) or reach > len(pins["A"]):
                    start += self.outputs(i)
            elif kind.startswith("$memrd"):
                words = self.mod.memories.get(self._memory(i), 0)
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
    net = _Netlist(mod)

    def names(cells: list[int]) -> str:
        found = set()
        for i in cells:
            bits = {b for b in net.outputs(i) if not isinstance(b, str)}
            named = [w for w in mod.source if any(
                net.root((w, k)) in bits for k in range(mod.widths[w]))]
            found.add(mod.source[min(named, key=len)] if named
                      else net._memory(i) or "an unnamed register")
        some = sorted(known.get(f, f).lstrip("\\") for f in found)
        return ", ".join(some[:4]) + (f" and {len(some) - 4} more" if len(some) > 4 else "")

    late = net.late_data()
    if late:
        return (f"the clock of {names(late)} is made by a register, or is also used as data: "
                "simulation samples the new value, the netlist the old one")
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
    net = _Netlist(mod)
    driven = {b[0] for i in range(len(net.kinds)) for port in _OUTPUTS + ("DATA",)
              for b in mod.bits(mod.cells[i][1].get(port, "")) if not isinstance(b, str)}
    driven |= {b[0] for left, _ in mod.connects for b in mod.bits(left) if not isinstance(b, str)}
    return [w for w in mod.widths if w not in driven and w not in mod.ports]


def makes_x(mod: rtlil.Module) -> bool:
    return _Netlist(mod).makes_x()
