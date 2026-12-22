# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Read the parts of Yosys' RTLIL text that the netlist checks need."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[{}]|\[-?\d+(?::-?\d+)?\]|[^\s{}]+')
_CONST = re.compile(r"(\d+)'(?:s)?([01xzm-]*)$")


@dataclass
class Module:
    name: str
    widths: dict[str, int] = field(default_factory=dict)
    ports: dict[str, str] = field(default_factory=dict)         # wire -> input/output/inout
    source: dict[str, str] = field(default_factory=dict)        # wire -> name in the source
    connects: list[tuple[str, str]] = field(default_factory=list)
    cells: list[tuple[str, dict[str, str]]] = field(default_factory=list)   # type, port -> signal
    params: list[dict[str, str]] = field(default_factory=list)              # of each cell
    memories: dict[str, int] = field(default_factory=dict)                  # words
    processes: list[list[str]] = field(default_factory=list)

    def bits(self, sig: str) -> list[tuple[str, int] | str]:
        """Bits of a signal, most significant first: (wire, index) or a constant."""
        out: list[tuple[str, int] | str] = []
        last = ""
        for tok in _TOKEN.findall(sig):
            if tok in "{}":
                continue
            if tok[0] == "[" and last:
                hi, _, lo = tok[1:-1].partition(":")
                whole = self.widths.get(last, 1)
                del out[len(out) - whole:]
                out += [(last, i) for i in range(int(hi), int(lo or hi) - 1, -1)]
            elif tok[0] in "\\$":
                last = tok
                out += [(tok, i) for i in range(self.widths.get(tok, 1) - 1, -1, -1)]
            elif tok[0] == '"':
                out += [b for ch in tok[1:-1].encode() for b in f"{ch:08b}"]
            else:
                const = _CONST.match(tok)
                if const:
                    out += const.group(2).rjust(int(const.group(1)), "0") \
                        if const.group(2) else ["x"] * int(const.group(1))
                else:
                    out += f"{int(tok) & 0xffffffff:032b}"
        return out


def names(text: str) -> dict[str, str]:
    """Numbered names (`$pub@7`) of newer Yosys -> the name in their comment."""
    return dict(re.findall(r"(?m)^ *(?:wire|cell|module|memory|process) (?:[^\n]* )?"
                           r"(\$(?:pub|priv)@\d+)  # (\S+)$", text))


def uncomment(text: str) -> str:
    """Drop the comments newer Yosys appends to lines with a numbered name."""
    return re.sub(r'(?m)^([^"\n]*?) +# .*$', r"\1", text)


def _unquote(text: str) -> str:
    """The value of an RTLIL string."""
    codes = {"n": "\n", "t": "\t"}
    return re.sub(r"\\([0-7]{1,3}|.)", lambda m: chr(int(m[1], 8)) if m[1][0] in "01234567"
                  else codes.get(m[1], m[1]), text[1:-1])


def modules(text: str) -> list[Module]:
    """The modules of an RTLIL file; names are those of the file."""
    out: list[Module] = []
    mod, attrs, cell, proc = Module(""), {}, None, None
    for line in uncomment(text).splitlines():
        words = line.split()
        if not words or words[0].startswith("#"):
            continue
        if proc is not None:
            if line == "  end":
                proc = None
            else:
                proc.append(line)
            continue
        if words[0] == "attribute":
            attrs[words[1].lstrip("\\")] = line.split(None, 2)[2]
            continue
        if line.startswith("module "):
            mod = Module(words[1])
            out.append(mod)
        elif line.startswith("  wire "):
            name = words[-1]
            mod.widths[name] = int(words[words.index("width") + 1]) if "width" in words[:-1] else 1
            for way in ("input", "output", "inout"):
                if way in words[:-1]:
                    mod.ports[name] = way
            if "hdlname" in attrs:
                mod.source[name] = _unquote(attrs["hdlname"])
            elif name.startswith("\\"):
                mod.source[name] = name[1:]
        elif line.startswith("  cell "):
            cell = {}
            mod.cells.append((words[1], cell))
            mod.params.append({})
        elif line.startswith("    parameter ") and cell is not None:
            *_, name, value = line.split(None, 3 if words[1] in ("signed", "real") else 2)
            mod.params[-1][name.lstrip("\\")] = value
        elif line.startswith("  memory "):
            mod.memories[words[-1].lstrip("\\")] = (
                int(words[words.index("size") + 1]) if "size" in words else 1)
        elif line.startswith("    connect ") and cell is not None:
            _, port, sig = line.split(None, 2)
            cell[port.lstrip("\\")] = sig
        elif line.startswith("  connect "):
            left, right = _two_signals(line.split(None, 1)[1])
            mod.connects.append((left, right))
        elif line.startswith("  process "):
            proc = []
            mod.processes.append(proc)
        attrs = {}
    return out


def _two_signals(text: str) -> tuple[str, str]:
    """Split `SIG SIG`, where each is a name with selects, a constant or {...}."""
    m = re.match(r"(\{[^}]*\}|\S+)((?: \[[\d:]+\])*) ", text)
    if not m:
        raise ValueError(f"unreadable RTLIL: {text[:80]}")
    return text[:m.end() - 1], text[m.end():]


def assignment(line: str) -> tuple[str, str] | None:
    """(target, value) of an `assign` or `update` line in a process."""
    word, _, rest = line.strip().partition(" ")
    return _two_signals(rest) if word in ("assign", "update") and " " in rest else None
