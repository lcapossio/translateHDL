# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Find latches that Yosys turns into the wrong netlist.

`proc_dlatch` makes a latch by cutting the "keep the old value" arm out of the
multiplexers that drive it. If anything else reads one of them, as `y` does in
`always @* begin if (en) t = d; y = t; end`, it loses the held value too, and
a wrong translation can be proven. Newer versions also turn an arm that is a
constant into an asynchronous reset, and cut it out in the same way: with
`assign y = rst ? 0 : d; always @* if (en) q = y;`, y ignores the reset. This
reads the netlist as it is just before that pass and names such a latch, so
that the design is not compared at all.
"""

from __future__ import annotations

import re
from collections import Counter

# Everything `proc` does before proc_dlatch.
BEFORE_LATCHES = ("proc_clean", "proc_rmdead", "proc_prune", "proc_init", "proc_arst",
                  "proc_rom", "proc_mux")

_PUBLIC = ("\\", "$pub@")       # newer Yosys numbers names, see `twines` in its dump
_WITH_RESET = re.compile(r"\$(?:adlatch|dlatchsr)$")
_MUXES = {"$mux", "$pmux", "$bwmux"}
_TOKEN = re.compile(r"""\s*(?:(?P<open>\{)|(?P<close>\})|\[(?P<hi>\d+)(?::(?P<lo>\d+))?\]"""
                    r"""|(?P<const>\d+'s?[01xzm-]*)|(?P<int>-?\d+)(?=\s|$)"""
                    r"""|(?P<str>"(?:[^"\\]|\\.)*")|(?P<name>[\\$][^\s]+))""")


class _Module:
    def __init__(self, name: str):
        self.name = name
        self.widths: dict[str, int] = {}
        self.outputs: set[str] = set()
        self.connects: list[tuple[str, str]] = []
        self.cells: list[tuple[str, dict[str, str]]] = []
        self.updates: list[tuple[str, str]] = []        # of `sync always`
        self.reads: list[str] = []                      # by every other sync rule

    def bits(self, text: str) -> list:
        """Bits of a signal, least significant first: (wire, index), or None."""
        pos, stack = 0, [[]]
        text = text.rstrip()
        while pos < len(text):
            m = _TOKEN.match(text, pos)
            if not m:
                raise ValueError(f"cannot read the signal `{text}`")
            pos = m.end()
            if m["open"]:
                stack.append([])
            elif m["close"]:
                parts = stack.pop()
                stack[-1].append([b for part in reversed(parts) for b in part])
            elif m["hi"]:
                hi, lo = int(m["hi"]), int(m["lo"] or m["hi"])
                part = stack[-1][-1]
                if not lo <= hi < len(part):
                    raise ValueError(f"cannot read the signal `{text}`")
                stack[-1][-1] = part[lo:hi + 1]
            elif m["name"]:
                stack[-1].append([(m["name"], i) for i in range(self.widths[m["name"]])])
            elif m["const"]:
                stack[-1].append([None] * int(m["const"].split("'")[0]))
            elif m["str"]:
                stack[-1].append([None] * 8 * (len(m["str"]) - 2))
            else:
                stack[-1].append([None] * 32)
        if len(stack) != 1 or len(stack[0]) != 1:
            raise ValueError(f"cannot read the signal `{text}`")
        return stack[0][0]


def _parse(text: str) -> list[_Module]:
    # Newer Yosys appends the name of a numbered signal as a comment.
    text = re.sub(r'(?m)^([^"\n]*?) +# .*$', r"\1", text)
    mods: list[_Module] = []
    cell = sync = None
    for line in text.splitlines():
        indent = len(line) - len(line.lstrip())
        word, _, rest = line.strip().partition(" ")
        if word == "module":
            mods.append(_Module(rest))
        elif indent == 2 and word == "wire":
            *opts, name = rest.split()
            mod = mods[-1]
            mod.widths[name] = int(opts[opts.index("width") + 1]) if "width" in opts else 1
            if "output" in opts or "inout" in opts:
                mod.outputs.add(name)
        elif indent == 2 and word == "connect":
            mods[-1].connects.append(_split(rest))
        elif indent == 2 and word == "cell":
            cell = (rest.split()[0], {})
            mods[-1].cells.append(cell)
        elif indent == 4 and word == "connect":
            port, _, sig = rest.partition(" ")
            cell[1][port] = sig
        elif indent == 4 and word == "sync":
            sync = rest
            if rest.startswith(("posedge", "negedge", "edge", "low", "high")):
                mods[-1].reads.append(rest.split(" ", 1)[1])
        elif word == "update":
            left, right = _split(rest)
            if sync == "always":
                mods[-1].updates.append((left, right))
            else:
                mods[-1].reads.append(right)
        elif word == "memwr":
            mods[-1].reads += _signals(rest.split(" ", 1)[1])
        elif word == "assign" and re.sub(r"[{}\s]", "", rest):
            raise ValueError(f"a process Yosys did not reduce: `{line.strip()}`")
    return mods


def _signals(text: str) -> list[str]:
    """Split a line holding several signals."""
    out, pos, depth, start = [], 0, 0, 0
    text = text.rstrip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m:
            raise ValueError(f"cannot read the signals `{text}`")
        if depth == 0 and not m["hi"] and not m["close"]:
            if pos:
                out.append(text[start:pos])
            start = pos
        depth += bool(m["open"]) - bool(m["close"])
        pos = m.end()
    return [*out, text[start:]]


def _split(text: str) -> tuple[str, str]:
    left, right = _signals(text)
    return left, right


def _shared(mod: _Module, reset: set) -> set[str]:
    """Latched signals of `mod` that share a multiplexer which Yosys changes. `reset`:
    the bits that it gives an asynchronous set or reset."""
    alias = {}
    cells = []
    joins = [(mod.bits(a), mod.bits(b)) for a, b in mod.connects]
    for typ, ports in mod.cells:
        if typ == "$buf":
            joins.append((mod.bits(ports["\\Y"]), mod.bits(ports["\\A"])))
        else:
            cells.append((typ, {p: mod.bits(s) for p, s in ports.items()}))
    for left, right in joins:
        if len(left) != len(right):
            raise ValueError(f"a connection of unequal widths in {mod.name}")
        alias.update((a, b) for a, b in zip(left, right, strict=True) if a is not None)

    def net(bit):
        seen = set()
        while bit in alias and bit not in seen:
            seen.add(bit)
            bit = alias[bit]
        return bit

    readers: Counter = Counter()
    muxes: dict = {}        # output bit -> data inputs
    for typ, ports in cells:
        for port, sig in ports.items():
            if typ in _MUXES and port == "\\Y":
                size = len(sig)
                for i, bit in enumerate(sig):
                    muxes[net(bit)] = [net(b) for b in (ports["\\A"][i], *ports["\\B"][i::size])]
            else:
                readers.update(net(b) for b in sig)
    updates = [(net(q), net(d), q in reset) for left, right in mod.updates
               for q, d in zip(mod.bits(left), mod.bits(right), strict=True)]
    readers.update(d for _, d, _ in updates)
    for sig in mod.reads:
        readers.update(net(b) for b in mod.bits(sig))
    for name, width in mod.widths.items():
        # Another name in the design for the same net is a reader as well.
        if name.startswith(_PUBLIC) or name in mod.outputs:
            readers.update(net((name, i)) for i in range(width) if net((name, i)) != (name, i))

    found = set()
    for q, d, with_reset in updates:
        if q is None or d is None:
            continue
        uses, order, todo = Counter([d]), [], [d]       # reads made by the latch itself
        while todo:
            bit = todo.pop()
            if bit == q or bit not in muxes:
                continue
            order.append(bit)
            for src in muxes[bit]:
                uses[src] += 1
                if uses[src] == 1 and src is not None:
                    todo.append(src)
        if not uses[q]:
            continue            # it holds nothing: plain logic
        # What is cut out: the held value, and constants that become a reset.
        carries = {q, None} if with_reset else {q}
        while True:
            more = {b for b in order if b not in carries and carries & set(muxes[b])}
            if not more:
                break
            carries |= more
        if any(readers[b] != uses[b] for b in carries - {q, None}):
            found.add(q[0])
    return found


def misread_latches(rtlil: str, made: str) -> list[str]:
    """Latches in an RTLIL dump taken after BEFORE_LATCHES that Yosys gets wrong.
    `made`: the same design after proc_dlatch.

    Raises ValueError when the dump cannot be understood.
    """
    names = dict(re.findall(r'(?m)^ +(?:root|suffix) (\d+) (?:\d+ )?"(.*)"$', rtlil))

    def plain(name: str) -> str:
        return names.get(name.partition("@")[2], name.removeprefix("\\"))

    try:
        reset = {mod.name: {b for typ, ports in mod.cells if _WITH_RESET.match(typ)
                            for b in mod.bits(ports["\\Q"])} for mod in _parse(made)}
        return [f"{plain(sig)} in {plain(mod.name)}"
                for mod in _parse(rtlil) for sig in sorted(_shared(mod, reset[mod.name]))]
    except (KeyError, IndexError, TypeError) as exc:
        raise ValueError(f"unexpected netlist form: {exc!r}") from exc
