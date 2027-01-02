# SPDX-License-Identifier: MIT
# Copyright (C) 2027 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""What a wrapper around the golden hides from the proof.

Layer 2 sees the ports of the wrapper only. An output of the golden that the wrapper leaves open
is compared with nothing, and two inputs that it swaps hide the same swap in the candidate. Both
show in the netlist before it is made flat: there the golden is still an instance.
"""

from __future__ import annotations

import re

import rtlil


def plain(name: str) -> str:
    """A port name without what differs between `rec.field`, `\\rec[field]` and `rec_field`."""
    return re.sub(r"[^A-Za-z0-9_]+", "_", name.lstrip("\\")).strip("_")


def _modules(text: str) -> tuple[dict[str, rtlil.Module], dict[str, str]]:
    known = rtlil.names(text)
    return {known.get(m.name, m.name).lstrip("\\"): m for m in rtlil.modules(text)}, known


def _is_called(kind: str, name: str, vhdl: bool) -> bool:
    """Whether `kind` is what Yosys or GHDL makes of the module `name`. Parameters make it
    `$paramod\\m\\N=...` or `$paramod$<hash>\\m`, and generics `m_8`."""
    return (kind == name or kind.startswith("$paramod") and name in kind.split("\\")
            or vhdl and (kind.lower() == name.lower() or kind.lower().startswith(f"{name.lower()}_")))


def has_module(text: str, name: str, vhdl: bool) -> bool:
    """Whether the design in this netlist (not flat) has the module `name`."""
    return any(_is_called(kind, name, vhdl) for kind in _modules(text)[0])


class _Wrapper:
    """The module `top` of a netlist: what its bits are made of."""

    def __init__(self, mod: rtlil.Module, known: dict[str, str]):
        self.mod, self.known = mod, known
        self.source: dict = {}          # bit -> the bit or constant that it is only a name for
        for left, right in mod.connects:
            for to, what in zip(mod.bits(left)[::-1], mod.bits(right)[::-1], strict=False):
                if not isinstance(to, str):
                    self.source[to] = what
        self.ports: dict = {}           # what a port bit is made of -> names of such ports
        for wire in mod.ports:
            for bit in mod.bits(wire):
                self.ports.setdefault(self.root(bit), set()).add(plain(known.get(wire, wire)))

    def root(self, bit):
        for _ in range(len(self.source) + 1):
            if isinstance(bit, str) or bit not in self.source:
                break
            bit = self.source[bit]
        return bit

    def read(self, apart_from: int) -> set:
        """What the ports and the cells read, without the cell of this number."""
        seen = {self.root(b) for w, way in self.mod.ports.items() if way != "input" for b in self.mod.bits(w)}
        for n, (_, pins) in enumerate(self.mod.cells):
            if n != apart_from:
                seen |= {self.root(b) for sig in pins.values() for b in self.mod.bits(sig)}
        return seen


def problem(text: str, top: str, inner: list[str], port_map: dict[str, str] | None, vhdl: bool,
            sure: bool = True) -> str:
    """Why the wrapper `top` in this netlist (not flat) hides something; "" if it does not.
    `inner`: what the golden may be called. `port_map`: golden name -> candidate name, None if
    the manifest gives none for this module. `vhdl`: names match in any letters. Unless `sure`,
    `top` is a wrapper only if it has an instance of one of `inner`."""
    mods, known = _modules(text)
    if top not in mods:
        raise ValueError(f"the netlist has no module '{top}'")
    wrapper = _Wrapper(mods[top], known)

    def same(name: str) -> str:
        return plain(name).lower() if vhdl else plain(name)

    found = [(n, known.get(kind, kind).lstrip("\\"), pins) for n, (kind, pins) in enumerate(wrapper.mod.cells)
             if known.get(kind, kind).lstrip("\\") in mods]
    for name in inner:
        own = [cell for cell in found if cell[1] == name] or [
            cell for cell in found if _is_called(cell[1], name, vhdl)]
        if own:
            found = own
            break
    else:
        if not sure:
            return ""
    open_, paired = [], {same(g): (g, same(c)) for g, c in (port_map or {}).items()}
    for number, kind, pins in found:
        read, mod = wrapper.read(number), mods[kind]
        connected = {known.get(pin, pin).lstrip("\\"): wrapper.mod.bits(sig)[::-1] for pin, sig in pins.items()}
        unread = set()
        for wire, way in mod.ports.items():
            name, width = known.get(wire, wire).lstrip("\\"), mod.widths[wire]
            bits = [wrapper.root(b) for b in connected.get(name, [])[:width]]
            if way == "output" and (len(bits) < width or any(b not in read for b in bits)):
                unread.add(name)
            at = [{same(p) for p in wrapper.ports.get(b, ())} for b in bits]
            if not at or not all(at):
                continue                # through logic, or open: no one port stands for it
            given, wanted = paired.get(same(name), (name, same(name)))
            exists = any(wanted == same(known.get(w, w)) for w in wrapper.mod.ports)
            if (same(name) in paired or exists) and not any(wanted in names for names in at):
                return (f"the wrapper '{top}' connects '{given}' of the golden to "
                        f"{' and '.join(sorted(repr(p) for p in set().union(*at)))}, and "
                        + ("interface.port_map says" if same(name) in paired else "it has a port of the name")
                        + f" '{wanted}': a candidate with the same ports swapped would pass")
        open_.append(unread)
    hidden = sorted(set.intersection(*open_)) if open_ else []
    if hidden:
        return (f"the wrapper '{top}' leaves {', '.join(repr(h) for h in hidden[:4])}"
                + (f" and {len(hidden) - 4} more outputs" if len(hidden) > 4 else "")
                + " of the golden open, at least in part, so nothing would compare it: a candidate without it, or "
                "with a wrong one, would pass (give the wrapper a port for it)")
    return ""
