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
    top: bool = False
    widths: dict[str, int] = field(default_factory=dict)
    ports: dict[str, str] = field(default_factory=dict)         # wire -> input/output/inout
    source: dict[str, str] = field(default_factory=dict)        # wire -> name in the source
    init: dict[str, str] = field(default_factory=dict)          # wire -> start value, as 2'0x
    connects: list[tuple[str, str]] = field(default_factory=list)
    cells: list[tuple[str, dict[str, str]]] = field(default_factory=list)   # type, port -> signal
    params: list[dict[str, str]] = field(default_factory=list)              # of each cell
    memories: dict[str, int] = field(default_factory=dict)                  # words
    processes: list[list[str]] = field(default_factory=list)
    places: list[str] = field(default_factory=list)     # of each process in the source
    instances: list[str] = field(default_factory=list)  # that `flatten` dissolved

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
                    # `8'x` is short for eight of them.
                    fill = const.group(2)[:1] if const.group(2)[:1] in ("x", "z") else "0"
                    out += const.group(2).rjust(int(const.group(1)), fill) \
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
    known = names(text)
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
            mod = Module(words[1], top="top" in attrs)
            out.append(mod)
        elif line.startswith("  wire "):
            name = words[-1]
            mod.widths[name] = int(words[words.index("width") + 1]) if "width" in words[:-1] else 1
            for way in ("input", "output", "inout"):
                if way in words[:-1]:
                    mod.ports[name] = way
            if "init" in attrs:
                mod.init[name] = attrs["init"]
            if "hdlname" in attrs:
                mod.source[name] = _unquote(attrs["hdlname"])
            elif known.get(name, name).startswith("\\"):
                mod.source[name] = known.get(name, name)[1:]
        elif line.startswith("  cell "):
            cell = {}
            if words[1] == "$scopeinfo":
                mod.instances.append(known.get(words[2], words[2]))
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
            mod.places.append(_unquote(attrs.get("src", '""')))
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


_WRITE_PART = re.compile(r"\$memwr\$(.*)_(ADDR|DATA|EN)\b")
_ALL_X = re.compile(r"(\d+)'x+$")


def settle_unwritten(text: str) -> str:
    """Give the address and data of a memory write that does not happen a value.

    read_verilog makes both x where it sets no enable. Nothing is written then,
    whatever they are, but the x would count as one the design can make.
    """
    known, lines = names(text), text.split("\n")
    blocks: list[dict[str, dict[str, tuple[int, str]]]] = []     # write -> part -> line, value
    open_: list[int] = []
    inside = False
    for at, line in enumerate(lines):
        words = line.split()
        if line.startswith("  process "):
            inside, open_ = True, [len(blocks)]
            blocks.append({})
        elif line == "  end":
            inside = False
        elif not inside:
            continue
        elif words[:1] == ["case"]:
            open_.append(len(blocks))
            blocks.append({})
        elif words[:1] == ["switch"]:
            open_.append(-1)            # the arms of it replace one another
        elif words[:1] == ["end"]:
            while open_.pop() != -1:
                pass
        elif words[:1] == ["assign"]:
            target, value = assignment(uncomment(line)) or ("", "")
            part = _WRITE_PART.search(known.get(target.split(" ")[0], target))
            if part:
                blocks[open_[-1]].setdefault(part.group(1), {})[part.group(2)] = at, value
    # Only where the three are always set together does one enable tell.
    apart = {write for block in blocks for write, parts in block.items() if len(parts) < 3}
    for block in blocks:
        for write, parts in block.items():
            if write not in apart and re.fullmatch(r"\d+'0+", parts["EN"][1]):
                for at, value in (parts["ADDR"], parts["DATA"]):
                    size = _ALL_X.fullmatch(value)
                    if size:
                        zero = f"{size.group(1)}'{'0' * int(size.group(1))}"
                        lines[at] = lines[at].replace(f" {value}", f" {zero}", 1)
    return "\n".join(lines)
