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
synth_resource_compare.py); Verilog is read natively. SystemVerilog goes
through ``read_slang`` (the yosys-slang front end): Yosys' own reader rejects
ordinary SystemVerilog such as interfaces and package imports in a header.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import latch_check
import netlist_check
import races
import rtlil
import sv_arrays
import sv_ast
import sv_feedback
import sv_two_state
import verilog_arrays
import vhdl_shared
import vhdl_starts
from _common import (
    ToolMissing,
    have,
    require,
    run,
    run_capture,
    run_output,
    scratch_path,
    tool,
)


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


def _yosys_source(path: str | Path, root: Path) -> str:
    """A source for read_verilog, which runs in `root`. Whitespace above that
    folder stays out: Yosys puts the path into names it cannot read back."""
    spaced = any(c.isspace() for c in str(path))
    return yosys_path(scratch_path(path, root) if spaced else path)


def _without_yosys(source: str, root: Path, out: Path, simulator: str = "") -> str:
    """A file that reads this source (see _yosys_source) without YOSYS, which read_verilog
    defines again for each file, whatever its options are. `simulator`: defined instead."""
    name = source.strip('"')
    own = "".join(f"`define {name} 1\n" for name in SIMULATORS.get(simulator, ()))
    out.write_text(f'`undef YOSYS\n{own}`include "{name}"\n', encoding="utf-8", newline="\n")
    return _yosys_source(out, root)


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
    if not (val.isascii() and val.isprintable()):
        # GHDL gets the value on its command line and Yosys in a script, in
        # whatever encodings the platform picks: only ASCII is the same on both.
        raise ValueError(f"parameter {key}={val!r}: string values must be printable ASCII")


# GHDL writes a file name into its XML as it is.
_BARE_AMPERSAND = re.compile(rb"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")


def vhdl_tree(root: Path, sources: list[str], std: str) -> ET.Element | None:
    """GHDL's analysed tree of `sources` (`ghdl --file-to-xml`), None without one.
    It names the files by their absolute path."""
    # A unit given twice (by a wrapper that is a source too) is an error here
    # only: elsewhere the last one counts.
    paths = vhdl_starts.not_replaced([(Path(root) / s).resolve() for s in sources])
    try:
        with tempfile.TemporaryDirectory(prefix=".thdl_xml_") as tmp:
            res = subprocess.run(
                [tool("ghdl"), "--file-to-xml", f"--std={std}", "-fsynopsys", *map(str, paths)],
                cwd=tmp, capture_output=True, check=False)
        return None if res.returncode else ET.fromstring(
            _BARE_AMPERSAND.sub(b"&amp;", res.stdout))
    except (OSError, ET.ParseError):
        return None


def ghdl_options(std: str, library: Path) -> list[str]:
    return [f"--std={std}", "-fsynopsys", f"--workdir={library}"]


def vhdl_generics(root: Path, sources: list[str], top: str, std: str) -> dict[str, str]:
    """Lower-case names of `top`'s generics -> string (exactly STD.STANDARD.STRING), boolean,
    bit (also std_logic), integer, array or other.

    Read from GHDL's own analysed tree (`ghdl --file-to-xml`), so the answer
    is the type GHDL resolved, not a reading of the source text. Anything
    uncertain (GHDL error, no or several `top` entities, no unique STRING)
    gives nothing, which only makes ghdl_generic stricter.
    """
    tree = vhdl_tree(root, sources, std)
    if tree is None:
        return {}
    units = list(tree.iter("library_unit"))
    string_ids = {d.get("id")
                  for u in units
                  if u.get("kind") == "package_declaration" and u.get("identifier") == "standard"
                  for t in u.iter("el")
                  if t.get("kind") == "type_declaration" and t.get("identifier") == "string"
                  for d in t.findall("type_definition")}
    # A basic identifier only: GHDL stores it lower-case, while an extended
    # top (\T\) is case-sensitive and could fold onto another entity.
    ents = [u for u in units
            if u.get("kind") == "entity_declaration"
            and (u.get("identifier") or "").lower() == top.lower()]
    if (top.startswith("\\") or len(string_ids) != 1 or None in string_ids
            or len(ents) != 1):
        return {}
    by_id = {e.get("id"): e for e in tree.iter() if e.get("id")}

    def kind_of(ref: str | None) -> str:
        if ref in string_ids:
            return "string"
        typ = by_id.get(ref)
        for _ in range(20):             # from a subtype to its type
            parent = typ.find("parent_type") if typ is not None else None
            if parent is None:
                break
            typ = by_id.get(parent.get("ref"))
        if typ is None:
            return "other"
        name = typ.find("type_declarator")
        name = by_id.get(name.get("ref"), name) if name is not None else None
        name, file = ("", "") if name is None else ((name.get("identifier") or "").lower(), name.get("file") or "")
        if (name, "*std_standard*" in file) in (("boolean", True), ("bit", True)):
            return name
        if name == "std_ulogic" and Path(file).stem.lower() == "std_logic_1164":
            return "bit"
        what = typ.get("kind") or ""
        return "integer" if what.startswith("integer_") else "array" if what.startswith("array_") else "other"

    # Extended identifiers (\MODE\ and \mode\ are two generics) never count,
    # nor does any name that lower-cases onto another generic's.
    gens = ents[0].findall("generic_chain/el")
    folded = [(g.get("identifier") or "").lower() for g in gens]
    kinds = {}
    for g, name in zip(gens, folded):
        types = g.findall("type")
        if (g.get("kind") == "interface_constant_declaration" and len(types) == 1 and name
                and not name.startswith("\\") and folded.count(name) == 1):
            kinds[name] = kind_of(types[0].get("ref"))
    return kinds


def _int_param(key: str, val) -> int:
    # bool is an int in Python (YAML true/false -> 1/0); anything else that is
    # not an integer (a float, a list) would be truncated or garbled.
    if not isinstance(val, int):
        raise TypeError(f"parameter {key}={val!r}: only integers and strings are supported")
    return int(val)


_PARENT = "translatehdl_sets_parameters"
def _check_strings(root: Path, cmds: list[str], top: str, params: dict | None) -> None:
    """Refuse a string for a Verilog parameter that is none: `W: 08` is one in YAML, and would
    set W to the code of its letters."""
    strings = {k: v for k, v in (params or {}).items() if is_string_param(v)}
    if not strings:
        return
    with tempfile.TemporaryDirectory(prefix=".thdl_par_", dir=root) as tmp:
        out = Path(tmp) / "params.json"
        rel = yosys_path(os.path.relpath(out, root))
        run_output([tool("yosys"), "-"], root,      # no JSON of a module that has processes
                   input_text="\n".join([*cmds, f"cd {top}", "delete p:*", f"write_json -selected {rel}"]) + "\n")
        found = json.loads(out.read_text(encoding="utf-8"))["modules"] if out.exists() else {}
    defaults = found.get(top, {}).get("parameter_default_values", {})
    for key, val in strings.items():
        # Yosys names one that is not there, and ends a text of such digits in a space.
        default = str(defaults.get(key, ""))
        if re.fullmatch("[01xz]+", default) and (_NUMBER.fullmatch(val) or not _is_padded_text(default)):
            raise ValueError(not_a_string(key, val))


_NUMBER = re.compile(r"[-+]?\s*(?:0[xX][\da-fA-F_]+|[\d_]+(?:\.\d+)?(?:[eE][-+]?\d+)?|[\d_]*'[sS]?[bodhBODH][\da-fA-FxXzZ?_]+)")


def _is_padded_text(bits: str) -> bool:
    """Whether these bits are a text with zeros before it, as in `parameter [95:0] P = "7SERIES"`,
    of which Yosys keeps only the bits. One letter is not enough: 65 is an `A` too."""
    bits = bits.lstrip("0")
    bits = bits.zfill(-(-len(bits) // 8) * 8)
    return len(bits) >= 16 and set(bits) <= {"0", "1"} and all(
        32 <= int(bits[i:i + 8], 2) < 127 for i in range(0, len(bits), 8))


def not_a_string(key: str, val: str) -> str:
    return (f"parameter {key}={val!r}: the manifest gives a string, and the default of this parameter is a number "
            "(write the number without quotes and without a 0 before it, and not as 8'hFF)")


def verilog_param_cmds(top: str, params: dict | None) -> list[str]:
    """What sets the parameters of the top that was read, before `hierarchy`.

    A module that instantiates the top does, as in any design: `-chparam` and `chparam -set`
    have no negative numbers, and take the others for unsigned (`a < K` then differs). What
    Yosys makes of the top gets its name.
    """
    if not params:
        return []
    given = []
    for key, val in params.items():
        if is_string_param(val):
            _check_string_param(key, val)
        given.append(f'.{key}("{val}")' if is_string_param(val) else f".{key}({_int_param(key, val)})")
    return [f"read_verilog <<EOT\nmodule {_PARENT}; {top} #({', '.join(given)}) dut (); endmodule\nEOT",
            f"hierarchy -check -top {_PARENT}", f"delete {_PARENT}", "hierarchy -check -auto-top",
            f"rename -top {top}"]


def ghdl_generic(key: str, val, kinds: dict[str, str]) -> str:
    """The value of a generic as VHDL writes it, a string without its quotes. `kinds`: see
    vhdl_generics.

    GHDL reads -gK=V by the generic's type ("1", "+1", "16#a#" become numbers,
    "true" a boolean, "LF" a character, "Run" the enum literal RUN) while
    Verilog always gets the string, so the two sides could elaborate
    different configurations. A string is accepted only for a generic
    declared unconstrained `string`.
    """
    kind = kinds.get(key.lower())
    if is_string_param(val):
        _check_string_param(key, val)
        if kind != "string":
            raise ValueError(f"parameter {key}={val!r}: a string needs a VHDL generic "
                             "declared `string` (GHDL reads -g values by the generic's "
                             "type); write numbers and booleans unquoted")
        return val
    num = _int_param(key, val)
    if kind in ("boolean", "bit"):
        if num not in (0, 1):
            raise ValueError(f"parameter {key}={val!r}: this VHDL generic takes only 0 and 1, or false and true")
        return ("false", "true")[num] if kind == "boolean" else f"'{num}'"
    if kind == "array":
        # GHDL would read 1010 as four bits, and Verilog as a thousand and ten.
        raise ValueError(f"parameter {key}={val!r}: a number cannot set a VHDL generic that is an array "
                         "(set it in a wrapper)")
    return str(num)


def ghdl_generic_args(params: dict | None, kinds: dict[str, str] | None = None) -> list[str]:
    """`-g` overrides for ghdl; strings pass through unquoted (ghdl -gK=V)."""
    return [f"-g{key}={ghdl_generic(key, val, kinds or {})}" for key, val in (params or {}).items()]


_CASE_ATTRIBUTES = re.compile(r"(?m)^\s*attribute \\(?:full|parallel)_case\b.*\n")
_REDUCED = "THDL_PROCESSES_REDUCED"
# `proc`, but an inverted clock keeps the name of its own.
_PROC = ("proc -noopt", "opt_expr -keepdc -noclkinv")


def _check_latches(root: Path, cmds: list[str], top: str, *then: str) -> str:
    """Refuse a design whose latches Yosys would get wrong (see latch_check).

    `cmds` load the design; `then` runs after the check. Returns the log.
    """
    with tempfile.TemporaryDirectory(prefix=".thdl_latch_", dir=root) as tmp:
        dumps = [Path(tmp) / name for name in ("muxed.il", "latched.il")]
        muxed, latched = (Path(os.path.relpath(f, root)).as_posix() for f in dumps)
        _, out = run_output([tool("yosys"), "-"], root, input_text="\n".join(
            [*cmds, *latch_check.BEFORE_LATCHES, f"log {_REDUCED}",
             f"write_rtlil {muxed}", "proc_dlatch", f"write_rtlil {latched}", *then]) + "\n")
        if not re.search(rf"(?m)^{_REDUCED}$", out):
            return out      # the design has an error: the caller's own run reports it
        if dumps[0].exists() and not dumps[1].exists():
            why = re.findall(r"(?m)^ERROR: .*", out)
            raise ToolMissing([f"a Yosys that can build '{top}': {why[-1] if why else out[-300:]}"])
        if not dumps[0].exists():
            raise RuntimeError(f"yosys wrote no netlist for '{top}': {out[-300:]}")
        try:
            found = latch_check.misread_latches(*(f.read_text(encoding="utf-8", errors="replace")
                                                  for f in dumps))
        except ValueError as exc:
            raise ToolMissing([f"a way to check the latches of '{top}': {exc}"]) from exc
    if found:
        raise ToolMissing([f"a Yosys that models a latch whose multiplexers something else reads: "
                           f"{', '.join(found)} (see rules/proof_discipline.md)"])
    return out


def _has_invented_default(netlist: str) -> bool:
    """Whether a full_case switch in this netlist has the default it adds.

    read_verilog gives every value such a `case` does not cover an x. Unlike a
    default from the source, that arm has no source location.
    """
    known = rtlil.names(netlist)
    switches: list[list[bool]] = []     # per open switch: full_case, in the invented arm
    attrs = ""
    for line in rtlil.uncomment(netlist).splitlines():
        words = line.split()
        if words[:1] == ["attribute"]:
            attrs += f" {words[1]} "
            continue
        if words[:1] == ["switch"]:
            switches.append([" \\full_case " in attrs, False])
        elif words[:1] == ["end"] and switches:
            switches.pop()
        elif words[:1] == ["case"] and switches:
            switches[-1][1] = switches[-1][0] and len(words) == 1 and " \\src " not in attrs
        elif words[:1] == ["assign"] and switches and switches[-1][1]:
            target, value = rtlil.assignment(line) or ("", "")
            # Of a memory write that does not happen, all but the enable may be x.
            unused = re.search(r"\$memwr\$.*_(?:ADDR|DATA)\b", known.get(target, target))
            if not unused and re.search(r"'[01-]*x", value):
                return True
        attrs = ""
    return False


# In simulation an x in a `case` item never matches a 0 or 1.
_X_ITEM = re.compile(r"(?m)^ +case (?:.*[ ,])?\d+'[01-]*x")
_X_ITEM_PROBE = """module probe (input [1:0] a, output reg y);
  always @* case (a) 2'b0x: y = 1; 2'b1x: y = 1; default: y = 0; endcase
endmodule
"""


@lru_cache(maxsize=None)
def _x_items_are_sound(yosys: str) -> bool:
    """Whether this Yosys knows that; 0.63 takes the x for a wildcard."""
    with tempfile.TemporaryDirectory(prefix="thdl_xitem_") as tmp:
        (Path(tmp) / "probe.v").write_text(_X_ITEM_PROBE, encoding="utf-8")
        _, out = run_output([yosys, "-"], Path(tmp), input_text="\n".join([
            "read_verilog probe.v", "hierarchy -top probe", "proc",
            "sat -prove y 0 -enable_undef -set-def-inputs probe"]) + "\n")
    return bool(re.search(r"(?m)^SAT proof finished - no model found: SUCCESS!$", out))


_ARRAY_INDEX = {
    "cut": "ignores a write past the end of '{}', which it turns into registers (index it with "
           "just the bits it needs",
    "signed": "ignores a write to '{}' at a negative index (its index is signed; use an unsigned "
              "one",
    "inner": "ignores an index of '{}' past the end of its second or later dimension, which it takes "
             "for a word of the next row (use an index that cannot get there",
    "low": "keeps the bits from 0 up of a write to '{}' that reaches below bit 0 (its `[i -: n]` or "
           "`[i +: n]` may; use a signed index, or one that cannot",
    "word": "writes the right bits of a word of '{}', which does not end at bit 0 (declare the "
            "word as `[n:0]`, or write it whole",
    "unknown": "reads '{}' as an array (this one was not recognised",
}


# A name with a dot that is no net of the module: Yosys does not look for it in
# the instance, but declares a wire that nothing drives.
_INTO_INSTANCE = re.compile(r"Warning: Identifier `\\([^\s']*\.[^\s']*)' is implicitly declared")


def _refuse_race(why: str) -> None:
    if why:
        raise ToolMissing([f"{why}; see rules/proof_discipline.md)"])


def _case_as_simulated(root: Path, cmds: list[str], top: str, workdir: Path | None) -> list[str]:
    """Commands that load a Verilog design without full_case and parallel_case.

    Yosys takes both as a licence to treat uncovered or overlapping values as
    don't-cares. Simulation knows neither: it holds the old value and takes
    the first match. Overlaps are put right here; an uncovered value is already
    x when the netlist appears, so that design is refused. Also checks the
    latches (see _check_latches) and where arrays and slices are written.
    """
    names = [Path(workdir or root) / f"_v_{kind}_{top}.il"
             for kind in ("netlist", "reachable", "blocks", "raw", "flat")]
    for f in names:
        f.unlink(missing_ok=True)       # never a previous configuration's
    rel, reach, blocks, raw, flat = (yosys_path(os.path.relpath(f, root)) for f in names)
    refused, parsed = None, ""
    # The parsed text: what the netlist no longer says about an index.
    cmds_seen = [cmds[0].replace("read_verilog", "read_verilog -dump_ast1 -ppdump", 1), *cmds[1:]]
    try:
        # proc_rmdead drops a default that no value can reach. The last three are for races.
        parsed = _check_latches(root, [*cmds_seen, f"write_rtlil {rel}", "proc_rmdead",
                                       f"write_rtlil {reach}"], top, "design -reset", *cmds,
                                *netlist_check.FLATTEN_ALL, "flatten", f"write_rtlil {blocks}",
                                _PROC[0], f"write_rtlil {raw}", _PROC[1], f"write_rtlil {flat}")
    except ToolMissing as exc:
        refused = exc                   # it may stand only with the attributes
        _, parsed = run_output([tool("yosys"), "-"], root,
                               input_text="\n".join(cmds_seen) + "\n")
    inside = _INTO_INSTANCE.search(parsed)
    if inside:
        for f in names:
            f.unlink(missing_ok=True)
        raise ToolMissing([f"a Yosys that looks for '{inside.group(1)}' outside this module, or in "
                           "a task; it makes a wire of its own of that name (use a port; see "
                           "rules/proof_discipline.md)"])
    if all(f.exists() for f in names[:2]):
        text, live = (f.read_text(encoding="utf-8", errors="surrogateescape") for f in names[:2])
        array, wrong = verilog_arrays.low_write(parsed), "low"
        if " AST_MODULE " not in parsed:
            array, wrong = "a signal", "unknown"
        if not array and ("$mem2reg_" in text or re.search(r"(?m)^  memory ", text)):
            names[1].unlink()
            run_output([tool("yosys"), "-"], root, input_text="\n".join(
                [cmds[0].replace("read_verilog", "read_verilog -nomem2reg", 1),
                 *cmds[1:], f"write_rtlil {reach}"]) + "\n")
            array, wrong = verilog_arrays.misplaced(
                text, names[1].read_text(encoding="utf-8", errors="surrogateescape")
                if names[1].exists() else "", parsed)
        if array:
            for f in names:
                f.unlink(missing_ok=True)
            raise ToolMissing([f"a Yosys that {_ARRAY_INDEX[wrong].format(array)}; see "
                               "rules/proof_discipline.md)"])
        if not all(f.exists() for f in names[2:]):
            if refused:
                raise refused
            why = re.findall(r"(?m)^ERROR: .*", parsed)
            raise ToolMissing([f"a Yosys that can build '{top}': "
                               f"{why[-1] if why else parsed[-300:]}"])
        one_unit = races.one_time_unit((f, (Path(root) / f).read_text(encoding="utf-8", errors="replace"))
                                       for f in races.files_read(parsed))
        _refuse_race(races.in_verilog(*(f.read_text(encoding="utf-8", errors="surrogateescape")
                                        for f in names[2:]), parsed, one_unit))
        if stale := sv_feedback.stale_locals(live):
            name = re.sub(r"\$(?:func|task)\$.*?\$\d+\.", ".", stale[0]).replace(".$result", "")
            raise ToolMissing([f"a Yosys that keeps what an earlier call left in '{name}': this "
                               "function or task does not always set it before use, and simulation "
                               "then takes the old value (set it first; see rules/proof_discipline.md)"])
        if _X_ITEM.search(live) and not _x_items_are_sound(tool("yosys")):
            raise ToolMissing(["a Yosys that never matches an x in a `case` item "
                               "(0.63 does; see rules/proof_discipline.md)"])
        if _CASE_ATTRIBUTES.search(text):
            if _has_invented_default(live):
                raise ToolMissing(["a Yosys that holds the old value where a `full_case` case has "
                                   "no match, as simulation does (see rules/proof_discipline.md)"])
        settled = rtlil.settle_unwritten(_CASE_ATTRIBUTES.sub("", text))
        if settled != text:
            # newline: the RTLIL reader refuses CRLF.
            names[0].write_text(settled, encoding="utf-8", errors="surrogateescape", newline="\n")
            cmds = [f"read_rtlil {rel}", f"hierarchy -check -top {top}"]
            _check_latches(root, cmds, top)
            return cmds
    for f in names:
        f.unlink(missing_ok=True)
    if refused:
        raise refused
    return cmds


_COMMENT = re.compile(r'"(?:[^"\\\n]|\\.)*"|//[^\n]*|/\*.*?\*/', re.DOTALL)
_INCLUDE = re.compile(r'`include\s+(?:"([^"]+)"|<([^>]+)>|(\S+))')
# What each simulator that runs here defines. A source may ask for any of them.
SIMULATORS = {"__ICARUS__": ("__ICARUS__",),
              "VERILATOR": ("VERILATOR", "VERILATOR_TIMING", "verilator", "verilator3", "SYSTEMVERILOG")}
_CASEX = re.compile(r"\bcasex\b")


def asks_for(name: str, root: Path, sources: list[str], include_dirs: list[str] | None) -> bool:
    """Whether these Verilog sources may differ where `name` is defined. Yosys defines YOSYS,
    which no other tool does, and SYNTHESIS, which simulators do not. A simulator stands for
    all that it defines."""
    names = "|".join(SIMULATORS.get(name, (name,)))
    return _mentions(re.compile(rf"`(?:ifdef|ifndef|elsif|undef|define)\s+(?:{names})\b|`(?:{names})\b"),
                     root, sources, include_dirs)


def uses_casex(root: Path, sources: list[str], include_dirs: list[str] | None) -> bool:
    """Whether these Verilog sources may hold a `casex`. In simulation an x in its
    selector matches anything; the netlist cannot tell it from a `case`."""
    return _mentions(_CASEX, root, sources, include_dirs)


# A comment, or a character or string literal; `'(` starts a qualified expression.
_VHDL_WORD = re.compile(r"""--[^\n]*|/\*.*?\*/|'[^(\n]'|"[^"\n]*"|"""
                        r"(?i:\b(?:std_u?logic|u?x01z?)\s*'\s*(?:val|left|low|high|right|succ|pred)\w*)",
                        re.DOTALL)
_VHDL_X = re.compile(r"['\"][0-9A-FHLUWXZ_-]*[UWXZ-][0-9A-FHLUWXZ_-]*['\"]|\w.*", re.IGNORECASE)


def vhdl_writes_x(root: Path, sources: list[str]) -> bool:
    """Whether VHDL sources name a value that is neither 0 nor 1. If none does, an
    x in GHDL's netlist stands for what simulation never sees, such as an unused
    code of an enum."""
    return any(_VHDL_X.fullmatch(word) for s in sources for word in _VHDL_WORD.findall(
        (Path(root) / s).read_text(encoding="utf-8", errors="replace")))


def vhdl_net_names(root: Path, sources: list[str]) -> frozenset[str]:
    """The names in VHDL sources that look like those GHDL gives to an expression."""
    return frozenset(name.lower() for s in sources for name in re.findall(
        r"(?i)\bn\d+(?:_q)?\b", (Path(root) / s).read_text(encoding="utf-8", errors="replace")))


_NETLIST_X = re.compile(r"'b[01]*x", re.IGNORECASE)


def vhdl_leaves_unset(workdir: Path, top: str) -> bool:
    """Whether GHDL's netlist has an x that is not for an unused code of a `case`.
    In sources that write none, it is a signal or variable that nothing sets."""
    text = vhdl_netlist_text(workdir, top)
    # The start of a register that has none is x too, and taken for 0 later.
    text = re.sub(r"(?m)^.*\binitial\n[^\n]*\n", "", re.sub(r'"[^"\n]*"', "", text))
    return any(_NETLIST_X.search(line) for line in text.splitlines()
               if not line.lstrip().startswith("default:"))


def vhdl_netlist_text(workdir: Path, top: str) -> str:
    return _vhdl_netlist(workdir, top).read_text(encoding="utf-8", errors="replace")


def _vhdl_netlist(workdir: Path, top: str) -> Path:
    return Path(workdir) / f"_vhdl_netlist_{top}.v"


def _files_read(root: Path, sources: list[str], include_dirs: list[str] | None
                ) -> Iterator[tuple[Path, str | None, list[tuple[str, list[Path]]]]]:
    """Each file that Yosys may read: its path, its text without comments (None if there is no
    such file), and the name of each file it includes with the files of that name, the one
    that Yosys takes first. The name is "" if a macro gives it."""
    todo, seen = [Path(root) / s for s in sources], set()
    while todo:
        path = todo.pop()
        if path in seen:
            continue
        seen.add(path)
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            yield path, None, []
            continue
        text = _COMMENT.sub(lambda m: m.group(0) if m.group(0)[0] == '"' else " ", text)
        places = [Path(root), path.parent, *(Path(root) / d for d in include_dirs or [])]
        includes = []
        for quoted, angled, _ in _INCLUDE.findall(text):
            name = quoted or angled
            includes.append((name, [p / name for p in places if (p / name).is_file()] if name else []))
            todo += includes[-1][1]
        yield path, text, includes


def included_files(root: Path, source: str, include_dirs: list[str] | None) -> set[Path]:
    """The files that this Verilog source reads, itself among them."""
    return {path.resolve() for path, _, _ in _files_read(root, [source], include_dirs)}


def _mentions(what: re.Pattern, root: Path, sources: list[str],
              include_dirs: list[str] | None) -> bool:
    """Whether the code has `what`; a file that cannot be found counts as one."""
    return any(text is None or what.search(text) or not all(found for _, found in includes)
               for _, text, includes in _files_read(root, sources, include_dirs))


def hidden_header(root: Path, sources: list[str], include_dirs: list[str] | None) -> str:
    """Why it depends on the tool which header these Verilog sources get, or "".

    Yosys looks in the folder it runs in, that of the manifest, before the folder of the
    including file and the `include_dirs`. The other tools look there last, or not at all."""
    for path, _, includes in _files_read(root, sources, include_dirs):
        for name, found in includes:
            here = Path(root) / name
            others = [p / name for p in (path.parent, *(Path(root) / d for d in include_dirs or []))]
            other = next((p for p in others if p in found), None)
            if here in found and other and here.read_bytes() != other.read_bytes():
                return (f"{path.name} includes '{name}', and the one in the folder of the manifest differs "
                        f"from {other.as_posix()}: Yosys would take the first, other tools the second "
                        "(rename one, or move the manifest)")
    return ""


def verilator_include_dirs(root: Path, sources: list[str], include_dirs: list[str] | None) -> list[str] | None:
    """The `-I` folders with which Verilator, which looks there before it looks beside the
    including file, reads the same headers as Yosys; None if there are none."""
    files = [(path, includes) for path, _, includes in _files_read(root, sources, include_dirs)]
    places = list(dict.fromkeys([Path(root), *(p.parent for p, includes in files if includes),
                                 *(Path(root) / d for d in include_dirs or [])]))
    for _, includes in files:
        for name, found in includes:
            first = next((p / name for p in places if (p / name).is_file()), None)
            if found and first != found[0] and first.read_bytes() != found[0].read_bytes():
                return None
    return [p.as_posix() for p in places]


class CombinationalLoop(ToolMissing):
    """A loop in a SystemVerilog side: a lint error, and nothing L2 can prove."""

    def __init__(self, what: str):
        super().__init__([what])
        self.args = (what,)


class Rejected(RuntimeError):
    """slang reported errors."""


class Language:
    name: str = ""
    default_std: str = ""
    cocotb_sim: str = ""        # simulator _cocotb_run.py drives this language with
    yosys_lint: bool = False    # L1 also runs the Yosys structural check

    def missing_tools(self, root: Path) -> list[str]:
        """What reading this language into Yosys needs and the machine lacks."""
        return [] if have("yosys") else ["yosys"]

    def ports(self, root: Path, top: str, sources: list[str], *, params: dict | None = None,
              std: str | None = None,
              include_dirs: list[str] | None = None) -> dict[str, tuple[str, int]]:
        """Ports of `top` as elaborated: name -> (direction, width in bits)."""
        with tempfile.TemporaryDirectory(prefix=".thdl_sv_", dir=root) as tmp:
            cmds = self.yosys_read(root, top, sources, params=params, std=std or self.default_std,
                                   workdir=Path(tmp), include_dirs=include_dirs)
            out_json = Path(tmp) / "ports.json"
            rel = Path(os.path.relpath(out_json, root)).as_posix()
            _, out = run_output([tool("yosys"), "-"], root,
                                input_text="\n".join([*cmds, "proc", f"write_json {rel}"]) + "\n")
            if not out_json.exists():
                raise RuntimeError(f"yosys wrote no port list for '{top}': {out[-300:]}")
            data = json.loads(out_json.read_text(encoding="utf-8"))
        return {name: (p["direction"], len(p["bits"]))
                for name, p in data["modules"][top]["ports"].items()}

    # include_dirs: a side's resolved `include_dirs` (Verilog only; the
    # manifest check refuses them on a VHDL side).

    def simulate(self, root: Path, top: str, sources: list[str], *,
                 std: str = "08", plusargs: list[str] | None = None,
                 include_dirs: list[str] | None = None) -> str:
        raise NotImplementedError

    def simulate_vcd(self, root: Path, top: str, sources: list[str], vcd: Path, *,
                     std: str = "08", include_dirs: list[str] | None = None) -> str:
        raise NotImplementedError

    def lint(self, root: Path, sources: list[str], *, std: str = "08",
             include_dirs: list[str] | None = None, top: str | None = None,
             params: dict | None = None) -> None:
        raise NotImplementedError

    def yosys_read(self, root: Path, top: str, sources: list[str], *,
                   params: dict[str, int] | None = None, std: str = "08",
                   workdir: Path | None = None,
                   include_dirs: list[str] | None = None,
                   synthesis: bool = True, yosys: bool = True, simulator: str = "") -> list[str]:
        # synthesis, yosys: whether SYNTHESIS and YOSYS are defined (Verilog only).
        # simulator: what this one defines is defined too (one of SIMULATORS).
        raise NotImplementedError

    def yosys_read_formal(self, root: Path, top: str, sources: list[str], *,
                          props: list[str] | None = None,
                          params: dict[str, int] | None = None, std: str = "08",
                          workdir: Path | None = None,
                          include_dirs: list[str] | None = None) -> list[str]:
        raise NotImplementedError


def icarus_include_args(include_dirs: list[str] | None = None) -> list[str]:
    """Icarus `` `include `` search arguments matching what Yosys reads.

    Yosys looks for an include file in the working directory, then beside
    the including file, then in each `-I` directory. Icarus searches only
    its working directory and `-I` unless told otherwise:
    `-grelative-include` makes it look beside the including file first,
    then fall back to its usual search. Listing every source's directory as
    `-I` instead would be wrong: with two same-named headers in two source
    directories, Icarus would take the first for every file while Yosys
    takes each file's own. Where the two tools still disagree, the manifest
    is refused (see hidden_header).
    """
    return ["-grelative-include", *(f"-I{Path(d).as_posix()}" for d in include_dirs or [])]


def icarus_sources(sources: list[str]) -> list[str]:
    """Source paths for Icarus, forward-slashed.

    `-grelative-include` takes the including file's directory from its
    path, and Icarus splits that path only at `/`: given a Windows path
    with backslashes it finds no directory and looks beside nothing.
    """
    return [Path(s).as_posix() for s in sources]


def _yosys_incdirs(root: Path, include_dirs: list[str] | None) -> str:
    """`-I` options for read_verilog, relative to the manifest directory.

    Yosys runs in the manifest directory and splits an `-I` value at
    whitespace even when it is quoted, so each directory goes in relative
    to it: whitespace in the path above the manifest stays out of the
    command. resolve_include_dirs refuses a directory written with
    whitespace in the manifest.
    """
    out = ""
    for d in include_dirs or []:
        try:
            rel = os.path.relpath(d, root)
        except ValueError:      # another Windows drive: no relative path
            rel = d
        rel = Path(rel).as_posix()
        if any(c.isspace() for c in rel):
            raise ValueError(f"Yosys cannot take an include directory with whitespace: {rel}")
        out += f" -I{rel}"
    return out


SIM_TIMEOUT = 3600      # seconds for a testbench: one without a `$finish` never ends


class Verilog(Language):
    name = "verilog"
    default_std = "2001"
    cocotb_sim = "icarus"
    yosys_lint = True
    icarus_gen = "-g2001"

    def _compile(self, root: Path, top: str, sources: list[str], out: Path,
                 include_dirs: list[str] | None = None, std: str = "2001") -> None:
        require("iverilog")
        run([tool("iverilog"), self.icarus_gen, *icarus_include_args(include_dirs),
             "-s", top, "-o", str(out), *icarus_sources(sources)], root)

    def simulate(self, root, top, sources, *, std=None, plusargs=None,
                 include_dirs=None) -> str:
        require("iverilog", "vvp")
        # A folder of its own: another run in this one may have a bench of that name.
        with tempfile.TemporaryDirectory(prefix=".sim_", dir=root) as tmp:
            out = Path(tmp) / "bench.vvp"
            self._compile(root, top, sources, out, include_dirs, std or self.default_std)
            # -n: `$stop` would wait for a command.
            return run_capture([tool("vvp"), "-n", str(out), *(plusargs or [])], root, timeout=SIM_TIMEOUT,
                               errors="surrogateescape")

    def simulate_vcd(self, root, top, sources, vcd, *, std=None, include_dirs=None) -> str:
        # The bench must honour +WAVE=<path>. Give the receiving reg room
        # for a real path - at least `reg [4095:0]` (512 chars); a
        # `reg [1023:0]` holds 128 and $value$plusargs front-truncates
        # silently past that. Worked bench:
        # tests/fixtures/counter/counter_trace_tb.v
        return self.simulate(root, top, sources, std=std, plusargs=[f"+WAVE={scratch_path(vcd, root)}"],
                             include_dirs=include_dirs)

    def lint(self, root, sources, *, std="2001", include_dirs=None, top=None,
             params=None) -> None:
        require("iverilog")
        run([tool("iverilog"), "-g2001", "-Wall", "-tnull",
             *icarus_include_args(include_dirs), *icarus_sources(sources)], root)

    def yosys_read(self, root, top, sources, *, params=None, std="2001", workdir=None,
                   include_dirs=None, synthesis=True, yosys=True, simulator="") -> list[str]:
        require("yosys")
        files = [_yosys_source(s, root) for s in sources]
        if not yosys:
            files = [_without_yosys(f, root, Path(workdir or root) / f"_not_yosys_{top}_{i}.v")
                     for i, f in enumerate(files)]
        cmds = [f"read_verilog{'' if synthesis else ' -nosynthesis'}{''.join(f' -D{d}=1' for d in SIMULATORS.get(simulator, ()))}"
                f"{_yosys_incdirs(root, include_dirs)} " + " ".join(files)]
        _check_strings(root, cmds, top, params)
        cmds += [*verilog_param_cmds(top, params), f"hierarchy -check -top {top}"]
        return _case_as_simulated(root, cmds, top, workdir)

    def yosys_read_formal(self, root, top, sources, *, props=None, params=None,
                          std="2001", workdir=None, include_dirs=None) -> list[str]:
        # -formal keeps assert/assume as $assert/$assume cells instead of
        # discarding them; -sv accepts the SystemVerilog assertion forms native
        # Yosys supports - immediate `assert`, `$past` in clocked blocks - NOT
        # full concurrent SVA or `bind`, which need the Verific frontend. A
        # Verilog-2001 RTL file stays legal under the SV reader, so this is safe
        # to use for both the RTL and the property harness.
        require("yosys")
        files = " ".join(_yosys_source(s, root) for s in [*sources, *(props or [])])
        cmds = [f"read_verilog -sv -formal{_yosys_incdirs(root, include_dirs)} {files}"]
        _check_strings(root, cmds, top, params)
        cmds += [*verilog_param_cmds(top, params), f"hierarchy -check -top {top}"]
        return _case_as_simulated(root, cmds, top, workdir)


@lru_cache(maxsize=None)
def _slang_setup(yosys: str) -> tuple[str, ...] | None:
    """Yosys commands that make `read_slang` available, or None if it is not.

    Some builds (YoWASP) compile the front end in and cannot load plugins;
    others (OSS CAD Suite) ship it as a plugin. Decided on output: only the
    front end's own help text counts, never an exit code.
    """
    for setup in ((), ("plugin -i slang",)):
        _, out = run_output([yosys, "-"], Path.cwd(),
                            input_text="\n".join([*setup, "help read_slang"]) + "\n")
        if "--ignore-assertions" in out and "--ignore-timing" in out:
            return setup
    return None


# Both readers must agree on this. The slang in Yosys 0.63 does not: it inverts
# a comparison of a narrow value with a constant it cannot reach, and drops a
# register that only its async reset sets.
_SLANG_PROBE = """module probe (input clk, input rst, input [3:0] a, output [8:0] y);
  reg s; reg [1:0] p; reg [1:0] q;
  initial begin s = 0; p = 0; q = 0; end
  always @(posedge clk or posedge rst)
    if (rst) begin s <= 1; p <= 2; q <= 0; end
    else begin p[0] <= a[0]; q <= a[1:0]; end
  assign y = {s, p, q, a[1:0] < 4'd12, 4'd12 > a[1:0], a[1:0] >= 4'd4, a[0] <= 3'd5};
endmodule
"""


@lru_cache(maxsize=None)
def _slang_is_sound(yosys: str, setup: tuple[str, ...]) -> bool:
    """Whether read_slang and read_verilog give _SLANG_PROBE the same meaning."""
    prep = ["hierarchy -top probe", "proc", "clk2fflogic", "zinit -all", "opt_clean"]
    with tempfile.TemporaryDirectory(prefix="thdl_slang_") as tmp:
        (Path(tmp) / "probe.v").write_text(_SLANG_PROBE, encoding="utf-8")
        _, out = run_output([yosys, "-"], Path(tmp), input_text="\n".join([
            *setup, "read_slang --threads 1 --top probe --no-proc probe.v", *prep,
            "rename probe one", "design -stash one",
            "read_verilog probe.v", *prep, "rename probe two", "design -stash two",
            "design -copy-from one one", "design -copy-from two two",
            "miter -equiv -make_assert -flatten one two both", "hierarchy -top both",
            "sat -seq 8 -prove-asserts -set-init-zero -enable_undef -set-def-inputs both"]) + "\n")
    return bool(re.search(r"(?m)^SAT proof finished - no model found: SUCCESS!$", out))


# Manifest `std` -> slang's --std. slang has no older SystemVerilog mode; 2017
# is the clean-up revision of 2012 and reads the earlier ones.
_SLANG_STD = {"2005": "1800-2017", "2009": "1800-2017", "2012": "1800-2017",
              "2017": "1800-2017", "2023": "1800-2023"}


class SystemVerilog(Verilog):
    """SystemVerilog, elaborated by slang inside Yosys (`read_slang`).

    slang is part of what a proof trusts here, as `ghdl --synth` is for VHDL.
    Simulation (L3) still uses Icarus, whose -g2012 mode covers only part of
    the language: a design only slang can read SKIPs L3, it is never compared.
    """

    name = "systemverilog"
    default_std = "2017"
    icarus_gen = "-g2012"

    def missing_tools(self, root: Path) -> list[str]:
        if not have("yosys"):
            return ["yosys"]
        if _slang_setup(tool("yosys")) is None:
            return ["yosys with `read_slang` (yosys-slang)"]
        return []

    def _compile(self, root, top, sources, out, include_dirs=None, std="2017") -> None:
        try:
            super()._compile(root, top, sources, out, include_dirs)
        except subprocess.CalledProcessError as exc:
            # Raises if slang rejects this top too: that is a real error.
            self.lint(root, sources, std=std, include_dirs=include_dirs, top=top)
            # Legal SystemVerilog that Icarus cannot read: a missing
            # capability (SKIP), neither agreement nor a divergence.
            raise ToolMissing(["an Icarus that can compile these SystemVerilog sources "
                               "(slang accepts them; see the Icarus messages above)"]) from exc

    @staticmethod
    def _path(root: Path, path: str | Path) -> str:
        # read_slang keeps the quotes of a quoted argument, so whitespace
        # cannot be passed: fall back to a path relative to the manifest
        # directory, where Yosys runs.
        text = Path(path).as_posix()
        if any(c.isspace() for c in text):
            try:
                text = Path(os.path.relpath(path, root)).as_posix()
            except ValueError:      # another Windows drive
                pass
        if any(c.isspace() for c in text):
            raise ToolMissing([f"a `read_slang` that takes a path with whitespace ({text}); "
                               "rename the folder or the file"])
        return text

    @staticmethod
    def _param_values(params: dict | None) -> dict[str, str]:
        vals = {}
        for key, val in (params or {}).items():
            if is_string_param(val):
                _check_string_param(key, val)
                if not re.fullmatch(r"[\w.+:/=,-]*", val):
                    raise ValueError(f"parameter {key}={val!r}: a SystemVerilog string value may "
                                     "only contain letters, digits and _ . + : / = , -")
                vals[key] = f'"{val}"'
            else:
                num = _int_param(key, val)
                if not -2**31 <= num < 2**31:
                    # slang cuts a wider -G to 32 bits without a word.
                    raise ValueError(f"parameter {key}={num}: slang takes only signed 32-bit "
                                     "values here; set a wider one in a wrapper module")
                vals[key] = str(num)
        return vals

    def _base(self, root: Path, std: str, include_dirs: list[str] | None) -> str:
        if std not in _SLANG_STD:
            raise ValueError(f"unknown SystemVerilog std {std!r}; known: "
                             f"{', '.join(sorted(_SLANG_STD))}")
        # --ignore-timing: read_verilog drops `#` delays too.
        # --single-unit: a `define carries into the files after it, as it does
        # in read_verilog and Icarus; otherwise L2 and L3 read different RTL.
        # --threads 1: YoWASP builds have no threads, and newer slang needs telling.
        # YOSYS: read_verilog predefines it, so `ifdef YOSYS must agree.
        return (f"read_slang --std {_SLANG_STD[std]} --single-unit --ignore-timing --threads 1 -D YOSYS=1"
                f"{_yosys_incdirs(root, include_dirs)}")

    def _check_params(self, root: Path, top: str, files: str, params: dict, vals: dict[str, str],
                      base: str, setup: tuple[str, ...]) -> bool:
        """Fail unless `top` takes every override, exactly; True if one is an enum.

        slang silently ignores a -G whose name is misspelt or is a localparam,
        and cuts a value that does not fit; the proof would then cover another
        configuration under the requested one's label. Overriding through an
        instance is an error for the former, and the AST shows the latter.
        """
        what = f"parameters {vals} of '{top}'"

        def dump(over: dict[str, str], relax: str = "") -> dict | None:
            text = ", ".join(f".{k}({v})" for k, v in over.items())
            with tempfile.TemporaryDirectory(prefix=".thdl_sv_", dir=root) as tmp:
                src = Path(tmp) / "param_probe.sv"
                src.write_text(f"module translatehdl_param_probe;\n"
                               f"  {top} #({text}) translatehdl_dut ();\nendmodule\n",
                               encoding="utf-8")
                out = _run_slang(root, [*setup, f"{base} --ast-compilation-only --dump-ast{relax} "
                                                f"--top translatehdl_param_probe {files} "
                                                f"{self._path(root, src)}"], what)
            return sv_ast.split_dump(out)[0]

        def probe(over: dict[str, str], relax: str = "") -> dict[str, str | None]:
            return sv_ast.check_params(dump(over, relax), "translatehdl_dut", params)

        if strings := [k for k, v in params.items() if is_string_param(v)]:
            try:
                numbers = sv_ast.number_params(
                    dump({k: v for k, v in vals.items() if k not in strings}), "translatehdl_dut", strings)
            except RuntimeError:
                numbers = []            # such as one without a default, which is no number either
            if numbers:
                raise ValueError(not_a_string(numbers[0], params[numbers[0]]))
        try:
            return bool(probe(vals))
        except RuntimeError as exc:
            strict = exc
        # A manifest sets an enum parameter by its integer value, which only
        # the relaxed rules accept. Find the member's name and use that: the
        # relaxed rules must not hide an illegal assignment in the design.
        try:
            enums = probe(vals, " --relax-enum-conversions")
        except RuntimeError:
            raise strict from None
        if not enums:
            raise strict
        for key, member in enums.items():
            if member is None:
                raise ToolMissing([f"a way to set {key}: its enum type is local to '{top}'"])
        probe({**vals, **enums})
        return True

    def _prepare(self, root: Path, top: str | None, sources: list[str], params: dict | None,
                 std: str, include_dirs: list[str] | None,
                 options: str) -> tuple[tuple[str, ...], str]:
        """(setup commands, read_slang command), with the overrides checked."""
        missing = self.missing_tools(root)
        if missing:
            raise ToolMissing(missing)
        setup = _slang_setup(tool("yosys"))
        base = self._base(root, std, include_dirs) + options
        files = " ".join(self._path(root, s) for s in sources)
        vals = self._param_values(params)
        if vals:
            if self._check_params(root, top, files, params, vals, base, setup):
                base += " --relax-enum-conversions"
        gen = "".join(f" -G {k}={v}" for k, v in vals.items())
        return setup, base + (f" --top {top}{gen}" if top else "") + f" {files}"

    def _read(self, root: Path, top: str, sources: list[str], params: dict | None, std: str,
              include_dirs: list[str] | None, workdir: Path | None, options: str) -> list[str]:
        """Elaborate to an RTLIL file and return the commands that load it.

        Two steps, because the netlist must be corrected before `proc`: slang
        turns `unique`/`priority` into full_case/parallel_case, and `proc`
        then treats uncovered or overlapping values as don't-cares. Simulation
        holds the old value and takes the first match, so with the attributes
        a design that behaves differently could be proven equivalent.
        """
        setup, read = self._prepare(root, top, sources, params, std, include_dirs, options)
        if not _slang_is_sound(tool("yosys"), setup):
            raise ToolMissing(["a Yosys whose SystemVerilog reader is right about comparisons and "
                               "async resets (0.63 is not; see rules/systemverilog.md, section 4)"])
        netlist = Path(workdir or root) / f"_sv_netlist_{top}.il"
        netlist.unlink(missing_ok=True)     # never a previous configuration's
        rel = yosys_path(os.path.relpath(netlist, root))
        try:
            out = _run_slang(root, [*setup, f"{read} --no-proc --dump-ast", f"write_rtlil {rel}"],
                             f"elaboration of '{top}'", supported_only=True)
        except Rejected as exc:
            # Raises if the design itself is wrong. What is left is legal code
            # that has no netlist here (a register with async set and reset).
            _run_slang(root, [*setup, f"{read} --ast-compilation-only"], f"elaboration of '{top}'")
            raise ToolMissing([f"a SystemVerilog reader that can build this: {exc}"]) from exc
        if params:
            sv_ast.check_params(sv_ast.split_dump(out)[0], top, params)
        ast = out
        text = netlist.read_text(encoding="utf-8")
        text = _CASE_ATTRIBUTES.sub("", text)
        text = _latch_held_values(text)
        early = sv_feedback.early_reads(text, sv_ast.comb_blocks(sv_ast.split_dump(out)[0]))
        if early:
            raise ToolMissing([f"a front end known to handle '{early[0]}' read before it is "
                               "assigned in a combinational block (see "
                               "rules/systemverilog.md, section 4)"])
        # newline: the RTLIL reader refuses CRLF.
        netlist.write_text(text, encoding="utf-8", newline="\n")
        cmds = [f"read_rtlil {rel}", f"hierarchy -check -top {top}"]
        # A loop left over is a held value the rewrite missed, or one in the
        # design; the solver may settle it at any value.
        files = [netlist.with_name(f"_sv_{kind}_{top}.il") for kind in ("raw", "flat")]
        for f in files:
            f.unlink(missing_ok=True)
        raw, flat = (yosys_path(os.path.relpath(f, root)) for f in files)
        flatten = (*netlist_check.FLATTEN_ALL, "flatten")
        out = _check_latches(root, cmds, top, _PROC[0], "design -push-copy", *flatten,
                             f"write_rtlil {raw}", "design -pop", _PROC[1], *flatten,
                             "check", f"write_rtlil {flat}")
        if not re.search(r"(?m)^Found and reported \d+ problems", out):
            raise RuntimeError(f"yosys could not check the netlist of '{top}' for loops: "
                               f"{out[-300:]}")
        loop = re.search(r"found logic loop in module .*", out)
        if loop:
            raise CombinationalLoop(f"combinational loop in '{top}': {loop.group(0)}")
        texts = [f.read_text(encoding="utf-8") for f in files]
        lost = sv_feedback.latches(texts[1]) \
            & sv_ast.lost_initials(sv_ast.split_dump(ast)[0])
        race = races.in_systemverilog(*texts, sv_ast.block_writes(sv_ast.split_dump(ast)[0]))
        for f in files:
            f.unlink()
        _refuse_race(race)
        if lost:
            raise ToolMissing([f"a SystemVerilog reader that keeps the start value of "
                               f"'{min(lost)}', a latch in an `always_comb` (`always_latch` "
                               "keeps it; see rules/systemverilog.md, section 4)"])
        return cmds

    def lint(self, root, sources, *, std="2017", include_dirs=None, top=None,
             params=None) -> None:
        # Not --lint-only: newer yosys-slang releases reject it.
        setup, read = self._prepare(root, top, sources, params, std, include_dirs, "")
        _run_slang(root, [*setup, f"{read} --ast-compilation-only"], "lint")

    def yosys_read(self, root, top, sources, *, params=None, std="2017", workdir=None,
                   include_dirs=None, synthesis=True, yosys=True, simulator="") -> list[str]:
        # Assertions are L2b's business; read_verilog drops them here too.
        return self._read(root, top, sources, params, std, include_dirs, workdir,
                          " --ignore-assertions" + ("" if synthesis else " --no-synthesis-define")
                          + ("" if yosys else " -U YOSYS") + "".join(f" -D {d}=1" for d in SIMULATORS.get(simulator, ())))

    def yosys_read_formal(self, root, top, sources, *, props=None, params=None,
                          std="2017", workdir=None, include_dirs=None) -> list[str]:
        # Same defines as `read_verilog -formal`: FORMAL, and not SYNTHESIS.
        return self._read(root, top, [*sources, *(props or [])], params, std, include_dirs,
                          workdir, " --no-synthesis-define -D FORMAL")


def _rtlil_parts(sig: str) -> list[str]:
    """Elements of an RTLIL signal: `{ \\a [1:0] \\b }` -> [`\\a [1:0]`, `\\b`]."""
    return re.findall(r"[^\s{}\[\]]+(?: \[[\d:]+\])*", sig)


def _latch_held_values(text: str) -> str:
    """Turn values held by combinational processes into latches.

    With --no-proc, slang writes "not assigned here" as the signal feeding
    back into its own process: a combinational loop, which `check` rejects and
    the solver may settle at any value. Holding the value in a `sync always`
    target instead is what read_verilog does, and `proc` makes a latch of it,
    or nothing where the value is never held.
    """
    # Newer Yosys appends the name of a numbered signal as a comment.
    text = re.sub(r'(?m)^([^"\n]*?) +# .*$', r"\1", text)
    return "".join(_latch_module(m, i)
                   for i, m in enumerate(re.split(r"(?m)^(?=module )", text)))


def _latch_module(module: str, index: int) -> str:
    drivers = set()     # (signal, process result driving it)
    for sig, val in re.findall(r"(?m)^  connect (\{.*?\}|\S+(?: \[[\d:]+\])?) (.+)$", module):
        drivers.update(zip(_rtlil_parts(sig), _rtlil_parts(val), strict=False))
    for val, sig in re.findall(r"(?m)^  cell \$buf .*\n(?:    parameter .*\n)*"
                               r"    connect \\A (.+)\n    connect \\Y (.+)$", module):
        drivers.update(zip(_rtlil_parts(sig), _rtlil_parts(val), strict=False))
    widths = {name: width or "1" for width, name in
              re.findall(r"(?m)^  wire (?:width (\d+) )?(\S+)$", module)}
    held: dict[str, str] = {}       # process result -> wire holding it

    def bits_of(part: str) -> tuple[str, int, int]:
        """(wire, lowest bit, width) of a signal with at most one select."""
        name, _, sel = part.partition(" ")
        hi, _, lo = sel.strip("[]").partition(":")
        if not sel:
            return name, 0, int(widths.get(name, 1))
        return name, int(lo or hi), int(hi) - int(lo or hi) + 1

    def inner_holds(body: str, mine: list[str]) -> str:
        """The same for a nested `if` or `case`: slang gives each its own
        result, which starts as the old value and ends in the outer one."""
        home = {res: (res, 0) for res in mine}      # result -> its place in a held one
        moves = [(bits_of(to), bits_of(what)) for to, what in re.findall(
            r"(?m)^ +assign (\S+(?: \[[\d:]+\])?) (\S+(?: \[[\d:]+\])?)$", body)]
        clash, seen, grown = set(), set(), True
        while grown:
            grown = False
            for (to, low, width), (what, at, size) in moves:
                if to in home and to not in clash and what[0] == "$" and at == 0 \
                        and size == width == int(widths.get(what, 0)) and what not in mine:
                    place = (home[to][0], home[to][1] + low)
                    if home.setdefault(what, place) != place:
                        clash.add(what)
                    else:
                        grown |= what not in seen
                    seen.add(what)
        olds = {}
        for sig, res in drivers:
            if res in mine:
                olds.setdefault(res, []).append(bits_of(sig))

        def swap(m: re.Match) -> str:
            to, low, width = bits_of(m.group(2))
            what, at, size = bits_of(m.group(3))
            if to in mine or to not in home or to in clash or size != width:
                return m.group(0)
            res, base = home[to]
            if not any(what == name and at == first + base + low for name, first, _ in olds[res]):
                return m.group(0)
            return f"{m.group(1)}{held[res]} [{base + low + width - 1}:{base + low}]"

        return re.sub(r"(?m)^( +assign (\S+(?: \[[\d:]+\])?) )(\S+(?: \[[\d:]+\])?)$", swap, body)

    def hold(proc: re.Match) -> str:
        mine = []
        for res, sig in re.findall(r"(?m)^ +assign (\S+) (.+)$", proc.group(1)):
            if (sig, res) in drivers and res in widths and res not in held:
                held[res] = f"$translatehdl_held${index}${len(held)}"
                mine.append(res)
        if not mine:
            return proc.group(0)
        body = proc.group(1)
        for res in mine:
            sigs = "|".join(re.escape(sig) for sig, val in drivers if val == res)
            body = re.sub(rf"(?m)^( +assign {re.escape(res)}) (?:{sigs})$",
                          lambda m, wire=held[res]: f"{m.group(1)} {wire}", body)
        body = inner_holds(body, mine)
        return (body + "    sync always\n"
                + "".join(f"      update {held[res]} {res}\n" for res in mine) + "  end\n")

    module = re.sub(r"(?ms)^(  process .*?)^  end\n", hold, module)
    if not held:
        return module
    # Everything else must read the latch, never the process result: making
    # the latch, `proc` replaces the result's held arm by a constant.
    names = re.compile(r"(?<![^\s{}])(?:" + "|".join(re.escape(r) for r in held) + r")(?![^\s{}])")
    lines = []
    own = {f"      update {wire} {res}" for res, wire in held.items()}
    for line in module.split("\n"):
        m = re.match(r" +(?:assign|update) (?:\{.*?\}|\S+)(?: \[[\d:]+\])? ", line)
        keep = m.end() if m else 0
        if line in own or line.startswith("  wire "):
            keep = len(line)
        lines.append(line[:keep] + names.sub(lambda r: held[r.group(0)], line[keep:]))
    head, *rest = lines
    wires = [f"  wire width {widths[res]} {wire}" for res, wire in held.items()]
    _check_held(rest, held)
    return "\n".join([head, *wires, *rest])


def _check_held(lines: list[str], held: dict[str, str]) -> None:
    """Raise unless each held result is only declared, assigned by one process
    and stored in its latch. A reader left on it would see a constant."""
    for res, wire in held.items():
        writers, proc = set(), None
        for line in lines:
            if line.startswith("  process "):
                proc = line
            words = re.sub(r"[{}]", " ", line).split()
            if res not in words:
                continue
            if words[0] == "wire" or words == ["update", wire, res]:
                continue
            target = re.match(r" +assign (\{[^}]*\}|\S+)(.*)$", line)
            if not target or res in re.sub(r"[{}]", " ", target.group(2)).split():
                raise RuntimeError(f"cannot model a held value: {line.strip()}")
            writers.add(proc)
        if len(writers) != 1:
            raise RuntimeError(f"cannot model a held value: {res} has {len(writers)} writers")


def _run_slang(root: Path, cmds: list[str], what: str, *, supported_only: bool = False) -> str:
    """Run a script holding a read_slang command; its output, or raise.

    Decided on output, not exit code: slang must report 0 errors and the
    script must reach its last line, a one-off marker. Lines that merely
    start with ERROR prove nothing, since slang echoes source lines and a
    design may well have a state of that name.

    ``supported_only`` also requires that the AST in the output holds only
    constructs the netlist represents (see sv_ast). That verdict comes first:
    slang versions differ in whether they reject the others or drop them.
    """
    marker = f"translatehdl-{uuid.uuid4().hex}"
    _, out = run_output([tool("yosys"), "-"], root,
                        input_text="\n".join([*cmds, f"log {marker}"]) + "\n")
    ast, log = sv_ast.split_dump(out)
    lines = [ln.strip() for ln in log.splitlines()]
    built = any(re.match(r"Build succeeded: 0 errors\b", ln) for ln in lines) and marker in lines
    if supported_only:
        try:
            sv_ast.check(ast)
            sv_two_state.check(ast)
            sv_arrays.check(ast)
        except sv_ast.Unsupported as exc:
            raise ToolMissing([f"a front end known to handle {exc} "
                               "(see rules/systemverilog.md, section 4)"]) from exc
        except sv_ast.BadDump as exc:
            if built:
                raise RuntimeError(f"{what} cannot be checked: {exc}") from exc
    if built:
        return out
    diags = [ln for ln in lines
             if re.search(r"\berror:", ln, re.IGNORECASE) and not ln.startswith(('"', "{"))]
    if not any(re.search(r":\d+: *error:", ln, re.IGNORECASE) for ln in diags):
        diags = [ln for ln in lines if ln and ln[0] not in '"{}[]'][-8:]     # the reason is not on an error line
    raise Rejected(f"slang rejected {what}: " + ("; ".join(diags[:8]) or "no output"))


def _named_as(netlist: str, top: str) -> str:
    """GHDL's netlist with its top module spelled as the manifest does: GHDL takes `counter`
    for an entity `Counter`, and names the module `Counter`."""
    alike = [n for n in re.findall(r"(?m)^module (\w+)", netlist) if n.lower() == top.lower()]
    if top in alike or len(alike) != 1:
        return netlist
    return re.sub(rf"(?m)^module {alike[0]}\b", f"module {top}", netlist)


class Vhdl(Language):
    name = "vhdl"
    default_std = "08"
    cocotb_sim = "ghdl"

    def missing_tools(self, root: Path) -> list[str]:
        return [t for t in ("ghdl", "yosys") if not have(t)]

    def _analyze(self, root: Path, sources: list[str], std: str, library: Path) -> None:
        """Analyse into `library`, a folder of this run alone: one in the manifest's
        folder would be shared with any other run there."""
        require("ghdl")
        for cf in library.glob("work-obj*.cf"):
            cf.unlink()
        run([tool("ghdl"), "-a", *ghdl_options(std, library), *sources], root)

    def _run_bench(self, root: Path, top: str, sources: list[str], std: str, *args: str) -> str:
        with tempfile.TemporaryDirectory(prefix=".ghdl_", dir=root) as tmp:
            library = Path(tmp)
            self._analyze(root, sources, std, library)
            options, program = ghdl_options(std, library), library / f"{top}.exe"
            run([tool("ghdl"), "-e", *options, "-o", str(program), top], root)
            # A GHDL that compiles makes a program, the others run the library.
            start = [str(program)] if program.exists() else [tool("ghdl"), "-r", *options, top]
            return run_capture([*start, "--assert-level=error", *args], root, timeout=SIM_TIMEOUT,
                               errors="surrogateescape")

    def simulate(self, root, top, sources, *, std="08", plusargs=None,
                 include_dirs=None) -> str:
        require("ghdl")
        return self._run_bench(root, top, sources, std)

    def simulate_vcd(self, root, top, sources, vcd, *, std="08", include_dirs=None) -> str:
        require("ghdl")
        return self._run_bench(root, top, sources, std, f"--vcd={scratch_path(vcd, root)}")

    def lint(self, root, sources, *, std="08", include_dirs=None, top=None,
             params=None) -> None:
        require("ghdl")
        with tempfile.TemporaryDirectory(prefix=".ghdl_", dir=root) as library:
            self._analyze(root, sources, std, Path(library))

    def _with_starts(self, root: Path, sources: list[str], std: str, workdir: Path,
                     library: Path) -> list[str]:
        """`sources`, analysed, with the start values `ghdl --synth` leaves out written
        into copies in `workdir` (see vhdl_starts)."""
        self._analyze(root, sources, std, library)
        tree = vhdl_tree(root, sources, std)
        if tree is None:
            raise ToolMissing(["a GHDL that can list the declarations of these VHDL sources "
                               "(`ghdl --file-to-xml`), for their start values"])
        shared = vhdl_shared.race(tree)
        if shared:
            raise ToolMissing([f"one meaning for '{shared}': a process sets this shared variable "
                               "and another uses it at the same instant, so it may see the old "
                               "value or the new one (use a signal; see rules/proof_discipline.md)"])
        paths = [(Path(root) / s).resolve() for s in sources]
        try:
            copies, names = vhdl_starts.explicit(tree, {str(p): p for p in paths}, Path(workdir))
        except vhdl_starts.Unsupported as exc:
            raise ToolMissing([f"a way to give {exc} the start value it has in simulation, the "
                               "leftmost of its type (write it on a copy)"]) from exc
        if not copies:
            return sources
        listed = ", ".join(sorted(set(names)))
        print(f"+ start value taken from the type: {listed}", flush=True)
        changed = [str(copies.get(str(p), s)) for p, s in zip(paths, sources)]
        try:
            self._analyze(root, changed, std, library)
        except subprocess.CalledProcessError as exc:
            raise ToolMissing([f"a way to give {listed} the start value of simulation, the "
                               "leftmost of the type (write it on a copy)"]) from exc
        return changed

    def netlist(self, root: Path, top: str, sources: list[str], out: Path, *,
                std: str = "08", params: dict[str, int] | None = None) -> None:
        """Emit a Verilog netlist for `top` via ghdl --synth (VHDL->Yosys bridge)."""
        require("ghdl")
        with tempfile.TemporaryDirectory(prefix=".ghdl_", dir=root) as tmp:
            library = Path(tmp)
            self._with_starts(root, sources, std, out.parent, library)
            gen = ghdl_generic_args(params, vhdl_generics(root, sources, top, std) if params else {})

            def synth(kind: str) -> str:
                res = subprocess.run(
                    [tool("ghdl"), "--synth", *ghdl_options(std, library), f"--out={kind}",
                     *gen, top], cwd=str(root), capture_output=True, check=False)
                said = res.stderr.decode("utf-8", "replace")
                print(said, end="", file=sys.stderr)
                if res.returncode:
                    lines = [ln.strip() for ln in said.splitlines() if ln.strip()]
                    if unknown := next((ln for ln in lines if "no generic " in ln), None):
                        raise RuntimeError(f"'{top}' cannot be configured so: {unknown}")
                    # Legal VHDL as far as analysis goes: no difference between the designs.
                    why = next((ln for ln in lines if "error" in ln), lines[0] if lines else
                               f"exit code {res.returncode}")
                    raise ToolMissing([f"a GHDL that can synthesise '{top}' as configured: {why} "
                                       "(a limit of `ghdl --synth`, or an error in the design that "
                                       "simulation finds when it gets there)"])
                return res.stdout.decode("utf-8", "surrogateescape").replace("\r\n", "\n")

            print(f"+ ghdl --synth --out=verilog {top} > {out}", flush=True)
            text = synth("verilog")
            if vhdl_starts.async_registers(text):
                try:
                    text = vhdl_starts.with_async_starts(text, synth("raw-vhdl"))
                except vhdl_starts.Unsupported as exc:
                    raise ToolMissing(["a GHDL whose netlist tells the start value of a register "
                                       f"with an asynchronous reset ({exc})"]) from exc
        out.write_text(_named_as(text, top), encoding="utf-8", errors="surrogateescape", newline="\n")

    def yosys_read(self, root, top, sources, *, params=None, std="08", workdir=None,
                   include_dirs=None, synthesis=True, yosys=True, simulator="") -> list[str]:
        require("ghdl", "yosys")
        workdir = workdir or root
        net = _vhdl_netlist(workdir, top)
        self.netlist(root, top, sources, net, std=std, params=params)
        cmds = [f"read_verilog {scratch_path(net, root)}", f"hierarchy -check -top {top}"]
        _check_latches(root, cmds, top)
        return cmds

    def yosys_read_formal(self, root, top, sources, *, props=None, params=None,
                          std="08", workdir=None, include_dirs=None) -> list[str]:
        # PSL cannot survive the `ghdl --synth --out=verilog` netlist bridge used
        # by yosys_read, so property checking goes through the ghdl-yosys-plugin
        # instead: yosys' `ghdl` command elaborates in-process with -fpsl, keeping
        # PSL asserts/assumes as $assert/$assume cells. GHDL supports a SUBSET of
        # PSL, and its synthesis path is upstream-documented as experimental -
        # which is exactly why properties.py verifies the resulting cell count
        # instead of trusting that everything written was read.
        # Availability of that plugin is the caller's check (see properties.py).
        require("ghdl", "yosys")
        workdir = workdir or root
        with tempfile.TemporaryDirectory(prefix=".ghdl_", dir=root) as library:
            read = self._with_starts(root, [*sources, *(props or [])], std, workdir, Path(library))
        # The plugin keeps the quotes of a quoted argument.
        files = [scratch_path(s, root) for s in read]
        if spaced := [f for f in files if any(c.isspace() for c in f)]:
            raise ToolMissing([f"a GHDL plugin that takes a path with whitespace: {spaced[0]}"])
        # An empty library: it would otherwise look at one beside the manifest.
        library = Path(workdir) / "ghdl_library"
        library.mkdir(exist_ok=True)
        # Generic overrides are plain options and must precede the source files:
        # everything after `-e` is read as a unit name. This mirrors the option
        # order of the `ghdl --synth` call in netlist() above, which is the one
        # shape proven to work against the pinned toolchain.
        gen = "".join(" " + g for g in ghdl_generic_args(
            params, vhdl_generics(root, sources, top, std) if params else {}))
        return [f"ghdl --std={std} -fsynopsys --workdir={scratch_path(library, root)} "
                f"-fpsl{gen} {' '.join(files)} -e {top}",
                f"hierarchy -check -top {top}"]


REGISTRY: dict[str, Language] = {
    "verilog": Verilog(),
    "systemverilog": SystemVerilog(),
    "vhdl": Vhdl(),
}


def get(language: str) -> Language:
    try:
        return REGISTRY[language.lower()]
    except KeyError:
        raise SystemExit(f"ERROR: unsupported language '{language}'. "
                         f"Known: {', '.join(sorted(REGISTRY))}")


def side_std(side: dict) -> str:
    """A side's `std`, or its language's default."""
    return str(side.get("std", get(side["language"]).default_std))
