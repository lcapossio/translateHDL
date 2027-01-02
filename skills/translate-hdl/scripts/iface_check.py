#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Layer 0 — interface equivalence.

A fast structural pre-check: before spending time on proofs, confirm the two
tops agree on ports (names, directions, and — where parseable — widths) and
parameters. This catches the cheap mistakes (a flipped direction, a dropped
port, a width typo) in seconds.

Scope honesty: Verilog ANSI port lists are parsed fully. VHDL entity ports are
parsed for name + direction; VHDL *record* ports (as used in spacewire_light)
cannot be width-resolved by regex, so for mixed VHDL/Verilog designs the
manifest supplies ``interface.port_map`` (golden -> candidate, with record
fields expanded). A port or field that the map leaves out must have a port of
its own name on the other side, or this layer FAILs: a wrapper that leaves it
open would hide it from every other layer. Where no map is given for a mixed design, this layer reports
what it can and defers the authoritative check to Layer 2 (formal SEC), which
fails outright if ports are wired wrong.

SystemVerilog ports are NOT parsed by regex: a port of a struct, enum or other
named type would be missed. They are read from the design as slang elaborates
it, so a packed struct is one port of its full width. Needs Yosys with
``read_slang``; without it this layer SKIPs. Verilog ports are read by Yosys too where
they depend on a macro, an `` `ifdef `` or an included file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import languages
from _common import (
    FAIL,
    PASS,
    SKIP,
    LayerResult,
    cli_main,
    elaboration_params,
    load_manifest,
    manifest_root,
    resolve_include_dirs,
    resolve_sources,
)
from manifest import number


@dataclass(frozen=True)
class Port:
    name: str
    direction: str          # in | out | inout
    width: int | None       # bit count if determinable, else None
    typ: str = ""


def _norm_dir(direction: str) -> str:
    # Reconcile VHDL (in/out/inout/buffer) and Verilog (input/output/inout) vocab.
    return {"in": "input", "out": "output", "buffer": "output"}.get(direction, direction)


def _strip_comments(text: str, line: str) -> str:
    """Without comments; what a string holds is none, and nothing of it is kept.
    `line`: how a comment up to the end of the line starts."""
    return re.sub(rf'{line}[^\n]*|/\*.*?\*/|"(?:[^"\\\n]|\\.)*"',
                  lambda m: '""' if m[0][0] == '"' else " ", text, flags=re.DOTALL)


def _verilog_width(rng: str) -> int | None:
    # rng like "[7:0]" or "[WIDTH-1:0]"; only resolve pure-integer ranges.
    m = re.search(r"\[\s*(\d+)\s*:\s*(\d+)\s*\]", rng)
    if not m:
        return None
    hi, lo = int(m.group(1)), int(m.group(2))
    return abs(hi - lo) + 1


def _group(text: str) -> tuple[str, str]:
    """What the parenthesis that `text` starts with holds, and what follows it."""
    depth = 0
    for i, c in enumerate(text):
        depth += (c == "(") - (c == ")")
        if depth == 0:
            return text[1:i], text[i + 1:]
    raise ValueError("a parenthesis is not closed")


def _items(text: str) -> list[str]:
    """A list, split at the commas that are in no bracket."""
    out, depth = [""], 0
    for c in text:
        depth += (c in "([{") - (c in ")]}")
        if c == "," and depth == 0:
            out.append("")
        else:
            out[-1] += c
    return [item.strip() for item in out if item.strip()]


_VERILOG_PORT = re.compile(
    r"(?:\b(input|output|inout)\b\s*)?((?:\b(?:wire|reg|logic|tri|integer|time|signed|unsigned)\b\s*)*)"
    r"(\[[^\]]*\])?\s*(\\\S+|[A-Za-z_][\w$]*)\s*(?:=.*)?", re.DOTALL)


def _verilog_ports(text: str) -> dict[str, Port]:
    """The ports of a list of declarations; one without a direction is like that before it."""
    ports: dict[str, Port] = {}
    direction, width = "", None
    for item in _items(text):
        m = _VERILOG_PORT.fullmatch(item)
        if not m:                       # such as a macro: Layer 2 sees what it stands for
            continue
        if m[1] or m[2] or m[3]:
            direction = m[1] or direction
            width = _verilog_width(m[3]) if m[3] else None if re.search("integer|time", m[2]) else 1
        if direction:
            name = re.sub(r"^\\(?=[A-Za-z_][\w$]*$)", "", m[4])     # `\clk ` is `clk`
            ports[name] = Port(name, direction, width)
    return ports


def needs_preprocessor(text: str, top: str) -> bool:
    """Whether the ports of this Verilog module depend on a directive, or have a name of
    their own beside what they connect (`.q(r)`)."""
    text = _strip_comments(text, "//")
    found = re.findall(rf"\b(?:macro)?module\s+{re.escape(top)}(?![\w$])(.*?)\bendmodule\b", text, re.DOTALL)
    if len(found) != 1:
        return "`" in text
    head = found[0].partition(";")[0]
    if re.search(r"\(\s*\.|,\s*\.", head) or "`" in head:
        return True
    return not re.search(r"\b(?:input|output|inout)\b", head) and "`" in found[0]


def parse_verilog(text: str, top: str) -> tuple[dict[str, Port], dict[str, str]]:
    text = re.sub(r"\(\*(?!\s*\)).*?\*\)", " ", _strip_comments(text, "//"), flags=re.DOTALL)
    # Both arms of an `ifdef count, as only the front ends know what is defined.
    text = re.sub(r"`(?:(?:ifn?def|elsif)\s+\w+|else\b|endif\b)", " ", text)
    m = re.search(rf"\b(?:macro)?module\s+{re.escape(top)}(?![\w$])(.*?)\bendmodule\b", text, re.DOTALL)
    if not m:
        raise ValueError(f"verilog module '{top}' not found")
    body = m.group(1).lstrip()

    params: dict[str, str] = {}
    if body.startswith("#"):
        head, body = _group(body[1:].lstrip())
        for item in _items(head):
            name, given, value = item.partition("=")
            if given and not re.match(r"localparam\b", name):
                params[re.findall(r"[\w$]+", name)[-1]] = value.strip()
        body = body.lstrip()
    head = ""
    if body.startswith("("):
        head, body = _group(body)
    if re.match(r"\s*(?:input|output|inout)\b", head):
        return _verilog_ports(head), params
    # Function/task arguments are declared with input/output too; drop those
    # bodies so they are not mistaken for module ports.
    body = re.sub(r"\b(function|task)\b.*?\bend\1\b", ";", body, flags=re.DOTALL)
    ports: dict[str, Port] = {}
    for d in re.finditer(r"\b(?:input|output|inout)\b[^;]*", body):
        ports |= _verilog_ports(d[0])
    return ports, params


_NAME = r"(?:\\(?:[^\\\n]|\\\\)+\\|\w+)"       # `\in\` is an extended identifier

# With one element for each bit. Of another type `x(3 downto 0)` has 4 elements of any size.
_VECTOR = r"(?:\w+\s*\.\s*)*(?:std_u?logic_vector|(?:u_|unresolved_)?(?:un)?signed|bit_vector)"


def parse_vhdl(text: str, top: str) -> tuple[dict[str, Port], dict[str, str]]:
    text = _strip_comments(text, "--")
    m = re.search(rf"\bentity\s+{re.escape(top)}\s+is\b(.*?)\bend\b", text, re.DOTALL | re.IGNORECASE)
    if not m:
        raise ValueError(f"vhdl entity '{top}' not found")
    body = m.group(1)

    params: dict[str, str] = {}
    gm = re.search(r"\bgeneric\s*\((.*?)\)\s*;", body, re.DOTALL | re.IGNORECASE)
    if gm:
        for line in gm.group(1).split(";"):
            gmatch = re.match(r"\s*(?:constant\s+)?(\w+(?:\s*,\s*\w+)*)\s*:[^:=]*(?::=(.*))?$", line, re.DOTALL | re.IGNORECASE)
            for name in gmatch.group(1).split(",") if gmatch else ():
                params[name.strip()] = (gmatch.group(2) or "").strip()

    ports: dict[str, Port] = {}
    pm = re.search(r"\bport\s*\((.*)\)\s*;", body, re.DOTALL | re.IGNORECASE)
    if pm:
        depth_text = pm.group(1)
        for decl in re.split(r";", depth_text):
            dmatch = re.match(rf"\s*(?:signal\s+)?({_NAME}(?:\s*,\s*{_NAME})*)\s*:\s*(?:(in|out|inout|buffer)\b)?\s*([^:]*)",
                              decl, re.DOTALL | re.IGNORECASE)
            if not dmatch:
                continue
            names, typ = dmatch.group(1), dmatch.group(3).strip()
            direction = (dmatch.group(2) or "in").lower()
            width = None
            wm = re.match(rf"{_VECTOR}\s*\(\s*(\d+)\s+downto\s+(\d+)\s*\)", typ, re.IGNORECASE)
            if wm:
                width = abs(int(wm.group(1)) - int(wm.group(2))) + 1
            elif re.search(r"\bstd_u?logic\b", typ, re.IGNORECASE) and "(" not in typ:
                width = 1
            for name in (n.strip("\\") for n in re.findall(_NAME, names)):
                if name:
                    ports[name] = Port(name, direction, width, typ.split("(")[0].strip())
    return ports, params


def _sources_text(root: Path, side: dict) -> str:
    return "\n".join(Path(s).read_text(encoding="utf-8", errors="ignore")
                     for s in resolve_sources(root, side["sources"]))


PARSERS = {"verilog": parse_verilog, "vhdl": parse_vhdl}


class _Unread(Exception):
    """Only a tool that is not here reads the ports of this module."""


def _read_top(root: Path, side: dict, params: dict) -> tuple[dict[str, Port], dict[str, str], str]:
    lang = side["language"].lower()
    top = side["top"]
    sources = resolve_sources(root, side["sources"])
    if lang == "systemverilog":
        elaborated = languages.get(lang).ports(
            root, top, sources, params=params, std=languages.side_std(side),
            include_dirs=resolve_include_dirs(root, side))
        return {n: Port(n, d, w) for n, (d, w) in elaborated.items()}, _parameters(root, side), lang
    text = _sources_text(root, side)
    if lang == "verilog" and needs_preprocessor(text, top):
        try:
            elaborated = languages.get(lang).ports(root, top, sources, params=params,
                                                   include_dirs=resolve_include_dirs(root, side))
        except RuntimeError as exc:     # Verilog that only other tools read: no fault of the design
            raise _Unread(f"the ports of '{top}' depend on a directive or a port expression, "
                          f"and Yosys could not read them: {exc}") from exc
        return {n: Port(n, d, w) for n, (d, w) in elaborated.items()}, _parameters(root, side), lang
    ports, params = PARSERS[lang](text, top)
    return ports, params, lang


def _parameters(root: Path, side: dict) -> dict[str, str]:
    """What the source says of the parameters of a design whose ports come from elsewhere."""
    try:
        return parse_verilog(_sources_text(root, side), side["top"])[1]
    except ValueError:
        return {}


def _other_parameters(gold: dict[str, str], cand: dict[str, str]) -> str:
    """How the parameters of the two sides differ, which a proof of some values does not show."""
    said = [f"only the {side} has {', '.join(sorted(own.keys() - other.keys()))}"
            for side, own, other in (("golden", gold, cand), ("candidate", cand, gold)) if own.keys() - other.keys()]
    for name in sorted(gold.keys() & cand.keys()):
        one, two = (number(text) if (text := side[name]) else None for side in (gold, cand))
        if None not in (one, two) and one != two:
            said.append(f"the default of {name} is {gold[name]} in the golden and {cand[name]} in the candidate")
    return "; ".join(said)


def _record_fields(text: str, typ: str) -> dict[str, str] | None:
    """The fields of this VHDL record type and their types, in lower case; None if the
    sources do not declare one of that name, or several."""
    name = re.escape(typ.rpartition(".")[2].strip())
    found = re.findall(rf"(?is)\btype\s+{name}\s+is\s+record\b(.*?)\bend\s+record\b", _strip_comments(text, "--"))
    if not typ or len(found) != 1:
        return None
    fields = {}
    for names, kind in re.findall(r"([\w\s,]+?)\s*:\s*([^;]*);", found[0]):
        fields |= {n.strip().lower(): kind.split("(")[0].strip() for n in names.split(",")}
    return fields


def _unmapped(text: str, name: str, typ: str, keys: set[str]) -> list[str] | None:
    """The parts of a VHDL port that a `port_map` with these keys leaves out; None if only some
    of its fields are mapped and its type is not in the sources."""
    if name.lower() in keys:
        return []
    below = any(k.startswith(f"{name.lower()}.") for k in keys)
    fields = _record_fields(text, typ) if below else None
    if not below or fields is None:
        return None if below else [name]
    out = []
    for field, kind in fields.items():
        rest = _unmapped(text, f"{name}.{field}", kind, keys)
        if rest is None:
            return None
        out += rest
    return out


def _as_golden(golden: dict, candidate: dict) -> dict:
    """The candidate's names, spelled as in the golden: VHDL ignores the case of letters."""
    def alike(name: str, names: dict) -> list[str]:
        return [n for n in names if n.lower() == name.lower()]

    return {(alike(n, golden)[0] if n not in golden and len(alike(n, golden)) == 1
             and len(alike(n, candidate)) == 1 else n): what for n, what in candidate.items()}


def _find(ports: dict[str, Port], name: str, lang: str) -> tuple[Port | None, str]:
    """The port of this name in a `port_map`, and what to say of it: `rec.field` is a
    part of the port `rec`, which has one direction."""
    def one(wanted: str) -> Port | None:
        found = [p for n, p in ports.items() if n.lower() == wanted.lower()] if lang == "vhdl" else []
        return ports.get(wanted) or (found[0] if len(found) == 1 else None)

    if port := one(name):
        return port, ""
    record, dot, _ = name.partition(".")
    port = one(record) if dot and lang == "vhdl" else None
    if port and not re.match(rf"std_u?logic\b|{_VECTOR}", port.typ, re.IGNORECASE):
        return port, f" (a field of '{record}': only the direction is compared here)"
    return None, ""


def check(manifest_path: str) -> LayerResult:
    man = load_manifest(manifest_path)
    root = manifest_root(manifest_path)
    res = LayerResult("L0 interface", PASS)

    try:
        gp, gpar, glang = _read_top(root, man["golden"], elaboration_params(man, "golden"))
        cp, cpar, clang = _read_top(root, man["candidate"],
                                    elaboration_params(man, "candidate"))
    except _Unread as exc:
        res.status, res.detail = SKIP, str(exc)
        return res

    iface = man.get("interface") or {}
    # golden -> candidate; a name may be written as in its source (`\in\`)
    port_map = {str(g).replace("\\", "").strip(): str(c).replace("\\", "").strip()
                for g, c in (iface.get("port_map") or {}).items()}

    if not port_map:
        # Direct name-based comparison.
        if "vhdl" in (glang, clang):
            cp = _as_golden(gp, cp)
        missing = sorted(set(gp) - set(cp))
        extra = sorted(set(cp) - set(gp))
        if glang != clang and (missing or extra):
            # Mixed languages w/o a map and names diverge: defer to Layer 2.
            res.status = SKIP
            res.detail = (f"mixed-language ports differ and no interface.port_map given; "
                          f"deferring to Layer 2 formal SEC "
                          f"({len(missing)} golden-only, {len(extra)} candidate-only)")
            return res
        for name in missing:
            res.add(name, FAIL, "present in golden, missing in candidate")
        for name in extra:
            res.add(name, FAIL, "present in candidate, missing in golden")
        for name in sorted(set(gp) & set(cp)):
            g, c = gp[name], cp[name]
            if _norm_dir(g.direction) != _norm_dir(c.direction):
                res.add(name, FAIL, f"direction {g.direction} vs {c.direction}")
            elif g.width is not None and c.width is not None and g.width != c.width:
                res.add(name, FAIL, f"width {g.width} vs {c.width}")
            else:
                res.add(name, PASS, f"{_norm_dir(g.direction)} [{g.width}]")
    else:
        # An explicit map (records expanded on candidate). A port that it does not name keeps its name.
        vhdl = "vhdl" in (glang, clang)
        keys = {str(k).lower() if glang == "vhdl" else str(k) for k in port_map}
        text = _sources_text(root, man["golden"]) if glang == "vhdl" else ""
        taken = {port.name for c in port_map.values() if (port := _find(cp, str(c), clang)[0])}
        full = dict(port_map)
        for name, port in gp.items():
            left = _unmapped(text, name, port.typ, keys) if glang == "vhdl" else [name] * (name not in keys)
            if left is None:
                res.add(name, SKIP, f"some fields are mapped, and its type '{port.typ}' is not in the sources: "
                                    "port_map may leave others out")
            for part in left or []:
                same = [c for c in cp if c == part or vhdl and c.lower() == part.lower()] if "." not in part else []
                if len(same) == 1 and same[0] not in taken:
                    full[name] = same[0]
                    taken.add(same[0])
                else:
                    res.add(part, FAIL, "golden port that interface.port_map does not name, and the candidate has "
                                        "none of that name")
        for name in sorted(cp.keys() - taken):
            res.add(name, FAIL, "candidate port that interface.port_map does not name, and the golden has none of "
                                "that name")
        used: dict[str, str] = {}
        for gname, cname in full.items():
            if (key := cname.lower() if clang == "vhdl" else cname) in used:
                res.add(f"{gname}->{cname}", FAIL, f"'{used[key]}' is mapped to this candidate port too")
            used.setdefault(key, gname)
        for gname, cname in full.items():
            (g, field), (c, other) = _find(gp, gname, glang), _find(cp, cname, clang)
            if g is None:
                res.add(gname, FAIL, "mapped golden port not found")
            elif c is None:
                res.add(f"{gname}->{cname}", FAIL, "mapped candidate port not found")
            elif _norm_dir(g.direction) != _norm_dir(c.direction):
                res.add(f"{gname}->{cname}", FAIL, f"direction {g.direction}/{c.direction}")
            elif not (field or other) and None not in (g.width, c.width) and g.width != c.width:
                res.add(f"{gname}->{cname}", FAIL, f"width {g.width} vs {c.width}")
            else:
                res.add(f"{gname}->{cname}", PASS, _norm_dir(c.direction) + (field or other))

    # Parameters: names should correspond (values/types may legitimately differ,
    # e.g. VHDL real generics -> precomputed Verilog integers).
    cpar = _as_golden(gpar, cpar) if "vhdl" in (glang, clang) else cpar
    gset, cset = set(gpar), set(cpar)
    if (glang == clang or port_map) and "systemverilog" not in (glang, clang) and gset and cset and gset != cset:
        res.add("parameters", SKIP,
                f"golden={sorted(gset)} candidate={sorted(cset)} (review: may be intentional)")
    elif other := _other_parameters(gpar, cpar):
        res.add("parameters", PASS, f"NOTE: {other}. That may be intended, but Layer 2 proves only the values in the "
                                    "manifest: whoever instantiates the candidate with other ones should know")

    res.status = res.rollup()
    res.detail = f"{glang}:{man['golden']['top']} vs {clang}:{man['candidate']['top']}"
    return res


if __name__ == "__main__":
    cli_main(check)
