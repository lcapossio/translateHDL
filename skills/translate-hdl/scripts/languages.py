# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Per-language toolchain registry.

Adding a new source/target language means adding one :class:`Language`
implementation here and a ``rules/<from>_to_<to>.md`` guide — the parity
ladder scripts stay language-neutral by going through this interface.

Each Language knows how to:

* ``simulate``       — build+run a testbench, return its stdout (Layer 3 trace)
* ``simulate_vcd``   — same, but also emit a VCD at a chosen path (Layer 3 wave)
* ``lint``           — analyze/elaborate the sources clean (Layer 1)
* ``yosys_read``     — yield Yosys commands that leave ``top`` loaded as the
                       current/whole design, applying integer or string parameters
                       (Layers 2 & 4: formal SEC and synth-stat)
* ``yosys_read_formal`` — same, but preserving assertions and assumptions as
                       ``$assert``/``$assume`` cells (Layer 2b: property
                       checking). Distinct from ``yosys_read`` because the plain
                       read path deliberately *drops* properties. Each language
                       preserves only the subset its reader supports, so the
                       caller must verify the cell count rather than assume
                       every written property survived.

VHDL is brought into Yosys by emitting a Verilog netlist with
``ghdl --synth --out=verilog`` (the approach proven in spacewire_light's
synth_resource_compare.py); Verilog is read natively.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from _common import require, run, run_capture, tool


@dataclass
class SimResult:
    stdout: str


def yosys_path(path: str | Path) -> str:
    """Render a filesystem path for a Yosys command line.

    as_posix: Yosys reads a backslash as an escape, so a Windows path must be
    forward-slashed. Quoted when it contains whitespace, which Yosys' command
    parser would otherwise split into two filenames.
    """
    text = Path(path).as_posix()
    return f'"{text}"' if any(c.isspace() for c in text) else text


def is_string_param(val) -> bool:
    """A manifest parameter value that is a string (YAML quoted or bare word).

    Never coerced: a string is set as a string on both sides, an integer as an
    integer, so the two sides elaborate the same configuration.
    """
    return isinstance(val, str)


def _check_string_param(key: str, val: str) -> None:
    if '"' in val or "\\" in val or any(c.isspace() for c in val):
        raise ValueError(f"parameter {key}={val!r}: string values may not contain "
                         "quotes, backslashes or whitespace")


_VHDL_RESERVED = frozenset("""
abs access after alias all and architecture array assert assume assume_guarantee
attribute begin block body buffer bus case component configuration constant
context cover default disconnect downto else elsif end entity exit fairness file
for force function generate generic group guarded if impure in inertial inout is
label library linkage literal loop map mod nand new next nor not null of on open
or others out package parameter port postponed procedure process property
protected pure range record register reject release rem report restrict
restrict_guarantee return rol ror select sequence severity signal shared sla sll
sra srl strong subtype then to transport type unaffected units until use
variable vmode vprop vunit wait when while with xnor xor
""".split())


def _last_word(out: list[str]) -> str | None:
    # The identifier (or number) that `out` ends with, blanks skipped; None
    # if it runs past the look-back limit.
    k = len(out) - 1
    while k >= 0 and out[k].isspace():
        k -= 1
    chars: list[str] = []
    while k >= 0 and len(out[k]) == 1 and (out[k].isalnum() or out[k] == "_"):
        chars.append(out[k])
        k -= 1
        if len(chars) > 256:
            return None
    return "".join(reversed(chars))


def _mask_prefix(text: str) -> tuple[str, bool]:
    # Lex `text` from a point known to be plain code: drop comments, replace
    # each string literal with "_" and each character literal with '_', so a
    # ";" or "(" inside one is never read as syntax. Stops at the first thing
    # it does not lex with certainty (an unterminated literal, an extended
    # identifier, a % delimiter, a ` tool directive): (masked text so far,
    # whether the whole text was lexed).
    out: list[str] = []
    prev = ""  # last non-blank character emitted
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        tok = c
        if text.startswith("--", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
            continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                return "".join(out), False
            tok, i = " ", j + 2
        elif c == '"':
            j = i + 1
            while True:
                if j >= n or text[j] == "\n":
                    return "".join(out), False
                if text[j] == '"':
                    if text.startswith('""', j):
                        j += 2
                        continue
                    break
                j += 1
            tok, i = '"_"', j + 1
        elif c == "'":
            # A tick after a name, ")", "]" or a literal is an attribute or a
            # qualifier; after a reserved word ("to", "else") or an operator
            # it opens a character literal.
            if prev.isalnum() or prev == "_":
                word = _last_word(out)
                if word is None:
                    return "".join(out), False
                name = word.lower() not in _VHDL_RESERVED
            else:
                name = prev in ')]"'
            if not name and i + 2 < n and text[i + 2] == "'":
                tok, i = "'_'", i + 3
            elif not name:
                return "".join(out), False  # neither a tick nor a character literal
            else:
                i += 1
        elif c in "\\%`":
            return "".join(out), False
        else:
            i += 1
        out.append(tok)
        if not tok.isspace():
            prev = tok[-1]
    return "".join(out), True


def _mask_vhdl(text: str) -> str | None:
    masked, whole = _mask_prefix(text)
    return masked if whole else None


_VHDL_GAP = r"(?:\s|--[^\n]*|/\*.*?\*/)*"


def vhdl_string_generics(sources: list[str], top: str) -> set[str]:
    """Lower-case names of `top`'s generics declared plainly as `string`.

    Anything this cannot read with certainty is left out, which only makes
    ghdl_generic_args stricter.
    """
    # VHDL source is ISO 8859-1: decode every byte, never drop one (a dropped
    # letter could turn another identifier into this generic's name).
    text = "\n".join(Path(s).read_bytes().decode("latin-1") for s in sources)
    # A source that declares its own `string` could change what the name means.
    if re.search(r"\b(?:subtype|type|alias)\s+string\b", text, re.IGNORECASE):
        return set()
    # The header is searched in the raw text, so a copy inside a comment, a
    # string or a skipped region also counts: anything but exactly one match
    # gives up. The one match is then the real header, and lexing starts
    # there in plain code, whatever comes before it (PSL, directives).
    ents = list(re.finditer(rf"\bentity\b{_VHDL_GAP}{re.escape(top)}(?!\w){_VHDL_GAP}is\b",
                            text, re.IGNORECASE | re.DOTALL))
    if len(ents) != 1:
        return set()
    masked, _ = _mask_prefix(text[ents[0].end():])
    gm = re.match(r"\s*generic\s*\(", masked, re.IGNORECASE)
    if not gm:
        return set()
    depth, i, cuts = 1, gm.end(), [gm.end() - 1]
    while i < len(masked) and depth:
        ch = masked[i]
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if ch == ";":
            if depth != 1:
                return set()  # a ";" inside parentheses: a subprogram generic
            cuts.append(i)
        i += 1
    # The clause must close, end with ");" and be followed by the port clause
    # or the end of the header, all within what was lexed.
    if depth or not re.match(r"\s*;\s*(?:port|begin|end)\b", masked[i:], re.IGNORECASE):
        return set()
    clause = masked[gm.end():i - 1]
    if re.search(r"\b(?:function|procedure|impure|pure|package|type)\b", clause, re.IGNORECASE):
        return set()  # VHDL-2008 subprogram, package or type generics
    names: set[str] = set()
    for lo, hi in zip(cuts, [*cuts[1:], i - 1]):
        m = re.fullmatch(r'\s*(?:constant\s+)?([\w\s,]+?)\s*:\s*(?:in\s+)?string\s*'
                         r'(?::=\s*"_"\s*)?', masked[lo + 1:hi], re.IGNORECASE)
        if m:
            names.update(n.strip().lower() for n in m.group(1).split(","))
    return names


def _int_param(key: str, val) -> int:
    # bool is an int in Python (YAML true/false -> 1/0); anything else that is
    # not an integer (a float, a list) would be truncated or garbled.
    if not isinstance(val, int):
        raise TypeError(f"parameter {key}={val!r}: only integers and strings are supported")
    return int(val)


def verilog_param_cmds(top: str, params: dict | None) -> tuple[list[str], str]:
    """(commands before `hierarchy`, `-chparam` suffix for `hierarchy`).

    `hierarchy -chparam` only decodes numbers, so when any value is a string
    every parameter is set with `chparam -set` on the already-read top instead
    (setting them all in one place keeps a later re-derive from dropping one).
    """
    params = params or {}
    if not any(is_string_param(v) for v in params.values()):
        return [], "".join(f" -chparam {k} {_int_param(k, v)}" for k, v in params.items())
    cmds = []
    for key, val in params.items():
        if is_string_param(val):
            _check_string_param(key, val)
            cmds.append(f'chparam -set {key} "{val}" {top}')
        else:
            cmds.append(f"chparam -set {key} {_int_param(key, val)} {top}")
    return cmds, ""


def ghdl_generic_args(params: dict | None,
                      string_generics: set[str] | None = None) -> list[str]:
    """`-g` overrides for ghdl; strings pass through unquoted (ghdl -gK=V).

    GHDL reads -gK=V by the generic's type ("1", "+1", "16#a#" become numbers,
    "true" a boolean, "LF" a character, "Run" the enum literal RUN) while
    Verilog always gets the string, so the two sides could elaborate
    different configurations. A string is accepted only for a generic
    declared unconstrained `string` (`string_generics`, lower-case names).
    """
    args = []
    for key, val in (params or {}).items():
        if is_string_param(val):
            _check_string_param(key, val)
            if key.lower() not in (string_generics or set()):
                raise ValueError(f"parameter {key}={val!r}: a string needs a VHDL generic "
                                 "declared `string` (GHDL reads -g values by the generic's "
                                 "type); write numbers and booleans unquoted")
            args.append(f"-g{key}={val}")
        else:
            args.append(f"-g{key}={_int_param(key, val)}")
    return args


class Language:
    name: str = ""

    def simulate(self, root: Path, top: str, sources: list[str], *,
                 std: str = "08", plusargs: list[str] | None = None) -> str:
        raise NotImplementedError

    def simulate_vcd(self, root: Path, top: str, sources: list[str], vcd: Path, *,
                     std: str = "08") -> str:
        raise NotImplementedError

    def lint(self, root: Path, sources: list[str], *, std: str = "08") -> None:
        raise NotImplementedError

    def yosys_read(self, root: Path, top: str, sources: list[str], *,
                   params: dict[str, int] | None = None, std: str = "08",
                   workdir: Path | None = None) -> list[str]:
        raise NotImplementedError

    def yosys_read_formal(self, root: Path, top: str, sources: list[str], *,
                          props: list[str] | None = None,
                          params: dict[str, int] | None = None, std: str = "08",
                          workdir: Path | None = None) -> list[str]:
        raise NotImplementedError


class Verilog(Language):
    name = "verilog"

    def _compile(self, root: Path, top: str, sources: list[str], out: Path) -> None:
        require("iverilog")
        run([tool("iverilog"), "-g2001", "-s", top, "-o", str(out), *sources], root)

    def simulate(self, root, top, sources, *, std="2001", plusargs=None) -> str:
        require("iverilog", "vvp")
        out = root / f".{top}.vvp"
        self._compile(root, top, sources, out)
        try:
            return run_capture([tool("vvp"), str(out), *(plusargs or [])], root)
        finally:
            out.unlink(missing_ok=True)

    def simulate_vcd(self, root, top, sources, vcd, *, std="2001") -> str:
        # The bench must honour +WAVE=<path>. Give the receiving reg room
        # for a real path - at least `reg [4095:0]` (512 chars); a
        # `reg [1023:0]` holds 128 and $value$plusargs front-truncates
        # silently past that. Worked bench:
        # tests/fixtures/counter/counter_trace_tb.v
        return self.simulate(root, top, sources, plusargs=[f"+WAVE={vcd}"])

    def lint(self, root, sources, *, std="2001") -> None:
        require("iverilog")
        run([tool("iverilog"), "-g2001", "-Wall", "-tnull", *sources], root)

    def yosys_read(self, root, top, sources, *, params=None, std="2001", workdir=None) -> list[str]:
        require("yosys")
        cmds = ["read_verilog " + " ".join(yosys_path(s) for s in sources)]
        pre, chparam = verilog_param_cmds(top, params)
        cmds += [*pre, f"hierarchy -check -top {top}{chparam}"]
        return cmds

    def yosys_read_formal(self, root, top, sources, *, props=None, params=None,
                          std="2001", workdir=None) -> list[str]:
        # -formal keeps assert/assume as $assert/$assume cells instead of
        # discarding them; -sv accepts the SystemVerilog assertion forms native
        # Yosys supports - immediate `assert`, `$past` in clocked blocks - NOT
        # full concurrent SVA or `bind`, which need the Verific frontend. A
        # Verilog-2001 RTL file stays legal under the SV reader, so this is safe
        # to use for both the RTL and the property harness.
        require("yosys")
        files = " ".join(yosys_path(s) for s in [*sources, *(props or [])])
        pre, chparam = verilog_param_cmds(top, params)
        return [f"read_verilog -sv -formal {files}", *pre,
                f"hierarchy -check -top {top}{chparam}"]


class Vhdl(Language):
    name = "vhdl"

    def _analyze(self, root: Path, sources: list[str], std: str) -> None:
        require("ghdl")
        run([tool("ghdl"), "--remove"], root, check=False)
        for cf in root.glob("work-obj*.cf"):
            cf.unlink()
        run([tool("ghdl"), "-a", f"--std={std}", "-fsynopsys", *sources], root)

    def simulate(self, root, top, sources, *, std="08", plusargs=None) -> str:
        require("ghdl")
        self._analyze(root, sources, std)
        run([tool("ghdl"), "-e", f"--std={std}", "-fsynopsys", top], root)
        try:
            return run_capture(
                [tool("ghdl"), "-r", f"--std={std}", "-fsynopsys", top, "--assert-level=error"],
                root,
            )
        finally:
            for cf in root.glob("work-obj*.cf"):
                cf.unlink()

    def simulate_vcd(self, root, top, sources, vcd, *, std="08") -> str:
        require("ghdl")
        self._analyze(root, sources, std)
        run([tool("ghdl"), "-e", f"--std={std}", "-fsynopsys", top], root)
        try:
            return run_capture(
                [tool("ghdl"), "-r", f"--std={std}", "-fsynopsys", top,
                 "--assert-level=error", f"--vcd={vcd}"],
                root,
            )
        finally:
            for cf in root.glob("work-obj*.cf"):
                cf.unlink()

    def lint(self, root, sources, *, std="08") -> None:
        require("ghdl")
        self._analyze(root, sources, std)

    def netlist(self, root: Path, top: str, sources: list[str], out: Path, *,
                std: str = "08", params: dict[str, int] | None = None) -> None:
        """Emit a Verilog netlist for `top` via ghdl --synth (VHDL->Yosys bridge)."""
        require("ghdl")
        self._analyze(root, sources, std)
        gen = ghdl_generic_args(params, vhdl_string_generics(sources, top))
        with out.open("w", encoding="utf-8") as handle:
            print(f"+ ghdl --synth --out=verilog {top} > {out}", flush=True)
            subprocess.run(
                [tool("ghdl"), "--synth", f"--std={std}", "-fsynopsys", "--out=verilog", *gen, top],
                cwd=str(root), stdout=handle, check=True, text=True,
            )
        for cf in root.glob("work-obj*.cf"):
            cf.unlink()

    def yosys_read(self, root, top, sources, *, params=None, std="08", workdir=None) -> list[str]:
        require("ghdl", "yosys")
        workdir = workdir or root
        net = workdir / f"_vhdl_netlist_{top}.v"
        self.netlist(root, top, sources, net, std=std, params=params)
        return [f"read_verilog {net.as_posix()}", f"hierarchy -check -top {top}"]

    def yosys_read_formal(self, root, top, sources, *, props=None, params=None,
                          std="08", workdir=None) -> list[str]:
        # PSL cannot survive the `ghdl --synth --out=verilog` netlist bridge used
        # by yosys_read, so property checking goes through the ghdl-yosys-plugin
        # instead: yosys' `ghdl` command elaborates in-process with -fpsl, keeping
        # PSL asserts/assumes as $assert/$assume cells. GHDL supports a SUBSET of
        # PSL, and its synthesis path is upstream-documented as experimental -
        # which is exactly why properties.py verifies the resulting cell count
        # instead of trusting that everything written was read.
        # Availability of that plugin is the caller's check (see properties.py).
        require("ghdl", "yosys")
        files = " ".join(yosys_path(s) for s in [*sources, *(props or [])])
        # Generic overrides are plain options and must precede the source files:
        # everything after `-e` is read as a unit name. This mirrors the option
        # order of the `ghdl --synth` call in netlist() above, which is the one
        # shape proven to work against the pinned toolchain.
        gen = "".join(" " + g for g in ghdl_generic_args(
            params, vhdl_string_generics(sources, top)))
        return [f"ghdl --std={std} -fsynopsys -fpsl{gen} {files} -e {top}",
                f"hierarchy -check -top {top}"]


REGISTRY: dict[str, Language] = {
    "verilog": Verilog(),
    "vhdl": Vhdl(),
}


def get(language: str) -> Language:
    try:
        return REGISTRY[language.lower()]
    except KeyError:
        raise SystemExit(f"ERROR: unsupported language '{language}'. "
                         f"Known: {', '.join(sorted(REGISTRY))}")
