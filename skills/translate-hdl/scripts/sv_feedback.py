# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Find signals a combinational block reads before it sets them.

Simulation then uses the value from the previous run; the netlist has only
one value per signal and uses the final one. slang resolves every other read
inside a block to the value assigned so far, bit by bit and with loops
unrolled. So in its netlist (`read_slang --no-proc`) an early read is a block
that takes one of the bits it drives as an input.
"""

from __future__ import annotations

import rtlil
from sv_ast import CombBlock

_OUTPUTS = {"Y", "Q", "DATA", "RD_DATA"}


def _source(mod: rtlil.Module, wire: str) -> str:
    """Name of a wire in the source, without the scope."""
    return mod.source[wire].split()[-1]


def parse_process(proc: list[str], at: int = 0) -> tuple[list, int]:
    """(statements from line `at`, line where they stop) of a process.

    A statement is (target, value) or (switch signal, [(patterns, statements)]).
    """
    body: list = []
    while at < len(proc):
        word, _, rest = proc[at].strip().partition(" ")
        if word == "switch":
            arms: list = []
            at += 1
            while proc[at].strip() != "end":
                word, _, patterns = proc[at].strip().partition(" ")
                if word == "case":
                    arm, at = parse_process(proc, at + 1)
                    arms.append((patterns, arm))
                else:
                    at += 1         # an attribute
            body.append((rest, arms))
        elif word in ("case", "end", "sync"):
            break
        elif pair := rtlil.assignment(proc[at]):
            body.append(pair)
        at += 1
    return body, at


def _complete(mod: rtlil.Module, signal: str, arms: list) -> bool:
    """Whether some arm of this switch is always taken."""
    if any(not patterns for patterns, _ in arms):
        return True
    bits = mod.bits(signal)
    free = sorted({b for b in bits if not isinstance(b, str)})
    if len(free) > 12:
        return False
    left = set(range(1 << len(free)))
    for patterns, _ in arms:
        for pattern in patterns.split(" , "):
            want = mod.bits(pattern)
            if len(want) == len(bits) and all(isinstance(w, str) for w in want):
                left -= {n for n in left if all(
                    w == "-" or w == (b if isinstance(b, str) else str(n >> free.index(b) & 1))
                    for b, w in zip(bits, want, strict=True))}
    return not left


def values_of(mod: rtlil.Module, body: list, wanted: set, out: list[str]) -> set:
    """Collect what the `wanted` bits may end up as; return those not surely set."""
    for target, value in reversed(body):
        if not wanted:
            break
        if isinstance(value, str):
            bits = mod.bits(target)
            for bit, val in zip(bits, mod.bits(value), strict=False):
                if bit in wanted and not isinstance(val, str):
                    out.append(f"{val[0]} [{val[1]}]")
            wanted = wanted - set(bits)
            continue
        rest = [values_of(mod, arm, wanted, out) for _, arm in value]
        if any(r != wanted for r in rest):
            out += [target, *(p.replace(" , ", " ") for p, _ in value)]
        wanted = set().union(*rest, () if _complete(mod, target, value) else wanted)
    return wanted


def _sets(mod: rtlil.Module, body: list, reads: dict, decided_by: tuple = ()) -> None:
    """Add to `reads` what each bit that this code sets is computed from."""
    for target, value in body:
        if isinstance(value, str):
            for bit, val in zip(mod.bits(target), mod.bits(value), strict=False):
                reads.setdefault(bit, set()).update((val, *decided_by))
        else:
            for _, arm in value:
                _sets(mod, arm, reads, (*decided_by, *mod.bits(target)))


def stale_locals(netlist: str) -> list[str]:
    """Variables of Verilog functions and tasks, the result of a function among
    them, whose value of an earlier call something uses. Simulation keeps that
    value; Yosys gives the variable an x between two calls (`update t 1'x`), so
    in a netlist from before `proc` nothing should depend on its own name."""
    known, out = rtlil.names(netlist), set()
    for mod in rtlil.modules(netlist):
        reads: dict = {}
        kept, todo = set(), [b for _, right in mod.connects for b in mod.bits(right)]
        todo += [b for _, ports in mod.cells for port, sig in ports.items()
                 if port not in _OUTPUTS for b in mod.bits(sig)]
        for proc in mod.processes:
            body, at = parse_process(proc)
            _sets(mod, body, reads)
            for line in proc[at:]:
                pair = rtlil.assignment(line)
                if pair and set(mod.bits(pair[1])) == {"x"}:
                    kept |= set(mod.bits(pair[0]))
                elif pair:
                    todo += mod.bits(pair[1])
                elif line.split()[:1] in (["memwr"], ["sync"]):
                    todo += mod.bits(line.split(None, 2)[2] if len(line.split()) > 2 else "")
        seen: set = set()
        while todo:
            bit = todo.pop()
            if bit not in seen and not isinstance(bit, str):
                seen.add(bit)
                todo += reads.get(bit, ())
        out |= {known.get(b[0], b[0]).lstrip("\\") for b in seen & kept}
    return sorted(out)


def _inputs(mod: rtlil.Module) -> dict[str, list[str]]:
    """What each wire without a name in the source is computed from."""
    out: dict[str, list[str]] = {}

    def feeds(target: str, values: list[str]) -> None:
        for wire in {b[0] for b in mod.bits(target) if not isinstance(b, str)}:
            if wire not in mod.source:
                out.setdefault(wire, []).extend(values)

    for left, right in mod.connects:
        feeds(left, [right])
    for kind, ports in mod.cells:
        if "ff" not in kind:        # a register starts anew
            values = [sig for port, sig in ports.items() if port not in _OUTPUTS]
            for port in _OUTPUTS & set(ports):
                feeds(ports[port], values)
    for proc in mod.processes:
        body, at = parse_process(proc)
        targets = {b[0] for line in proc[:at] if (pair := rtlil.assignment(line))
                   for b in mod.bits(pair[0]) if not isinstance(b, str)}
        for wire in targets - set(mod.source):
            values: list[str] = []
            values_of(mod, body, {(wire, i) for i in range(mod.widths.get(wire, 1))}, values)
            out.setdefault(wire, []).extend(values)
        clocked = True
        for line in proc[at:]:
            if line.strip().startswith("sync "):
                clocked = line.strip() != "sync always"
            elif not clocked and (pair := rtlil.assignment(line)):
                feeds(pair[0], [pair[1]])
    return out


def early_reads(netlist: str, blocks: list[CombBlock]) -> list[str]:
    """Source names of the signals read early, over all modules."""
    found: set[str] = set()
    written = {name for block in blocks for name in block.names}
    for mod in rtlil.modules(netlist):
        inputs = _inputs(mod)

        def reads(values: list[str], mod=mod, inputs=inputs) -> set[tuple[str, int]]:
            """Bits of named signals these values depend on."""
            out, seen, todo = set(), set(), list(values)
            while todo:
                for bit in mod.bits(todo.pop()):
                    if isinstance(bit, str):
                        continue
                    if bit[0] in mod.source:
                        out.add(bit)
                    elif bit[0] not in seen:
                        seen.add(bit[0])
                        todo += inputs.get(bit[0], [])
            return out

        drivers = [(left, [right], False) for left, right in mod.connects]
        drivers += [(p["Y"], [p["A"]], False) for kind, p in mod.cells if kind == "$buf"]
        drivers += [(p["Q"], [p["D"], p["EN"]], True) for kind, p in mod.cells if kind == "$dlatch"]
        # One driver holds everything a block sets, except its latches.
        latched = {b for target, _, latch in drivers if latch for b in mod.bits(target)}
        for target, values, latch in drivers:
            sets = {b for b in mod.bits(target)
                    if not isinstance(b, str) and b[0] in mod.source}
            mine = {_source(mod, b[0]) for b in sets} & written
            if not mine:
                continue
            for bit in reads(values):
                name = _source(mod, bit[0])
                if bit in latched:
                    # A held value is the old one, so reading it is right
                    # unless the block changes it afterwards.
                    if any(name in block.names and mine & block.names
                           and name not in block.settled for block in blocks):
                        found.add(name)
                elif latch:
                    # What the block assigned before is resolved, so a signal
                    # it sets that is still read by name is set later.
                    if any(name in block.names and mine & block.names for block in blocks):
                        found.add(name)
                elif bit in sets and name in mine:
                    found.add(name)
    return sorted(found)


def latches(netlist: str) -> set[str]:
    """Source names of the signals that a latch holds, in a flat netlist."""
    out = set()
    for mod in rtlil.modules(netlist):
        held = {b for kind, pins in mod.cells if kind.endswith(("dlatch", "dlatchsr"))
                for b in mod.bits(pins["Q"]) if not isinstance(b, str)}
        wires = [*mod.connects, *((pins["Y"], pins["A"]) for kind, pins in mod.cells
                                  if kind in ("$buf", "$pos", "$_BUF_"))]
        grown = True
        while grown:
            grown = False
            for left, right in wires:
                for a, b in zip(mod.bits(left), mod.bits(right), strict=False):
                    if b in held and a not in held:
                        held.add(a)
                        grown = True
        out |= {_source(mod, wire) for wire, _ in held if wire in mod.source}
    return out
