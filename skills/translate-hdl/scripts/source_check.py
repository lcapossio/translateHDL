# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Does the netlist that a proof reads do what its source does?

A proof compares two netlists. If a front end builds the wrong logic, or the
clock model gives a register another order of events than simulation does, the
proof is about something else than the two designs. So each source is simulated
next to its own netlist, after the clock model, with the same random inputs.

A difference voids the verdict, whatever it is. No difference proves nothing:
this is a sample, and it never turns anything into a PASS. A source that no
simulator here can run is reported as not checked.

Icarus runs Verilog and SystemVerilog, and Verilator the SystemVerilog that Icarus
cannot compile. Verilator can only confirm: it departs from the language in places (a
write to a bit that is out of range goes to another one, `unique if` may take a wrong
branch or none), so a source that it shows to differ is not checked either. And it
confirms no Verilog: it runs an `always @*` that reads a signal before it sets it, or one
that a function reads out of sight, as Yosys builds it and not as it simulates. Of
SystemVerilog the proof refuses such code (sv_ast, sv_feedback).

The inputs that decide a clock, a reset or a latch change one at a time, since
which of two comes first is not part of a design. After a first part in which
everything changes often come long runs without a reset, for what only a counter
reaches. A value that either side does not know (x) agrees with anything.
"""

from __future__ import annotations

import contextlib
import random
import re
import tempfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import languages
import netlist_check
import rtlil
import sim_check
from _common import ToolMissing, have, run_for, tool

STEPS = 500
RUNS, RUN_STEPS = 4, 800        # after these; a simulation that is too slow may leave some out
TIMEOUT = 40            # seconds, for each program
BUILD_TIMEOUT = 150     # for Verilator, which runs a C++ compiler
_ROUNDS = 16
_WAIT = 10_000          # between two events; longer than any `#25` in a source
_MARK = "@translatehdl"
_BENCH = "translatehdl_bench"

# `$ff` with its start value, x if it has none: the proof takes a 0 for that. And `$pmux`,
# which `write_verilog` makes a `casez`: with an x as its select that takes the `default`, a
# value that neither the source nor the proof has.
_FF_MAP = r"""
module \$ff (D, Q);
  parameter WIDTH = 1; parameter _TECHMAP_WIREINIT_Q_ = 1'bx;
  input [WIDTH-1:0] D; output [WIDTH-1:0] Q;
  wire _TECHMAP_REMOVEINIT_Q_ = 1'b1;
  translatehdl_ff #(.WIDTH(WIDTH), .INIT(_TECHMAP_WIREINIT_Q_)) f (.D(D), .Q(Q));
endmodule
module \$initstate (Y);
  output Y;
  translatehdl_ff #(.WIDTH(1), .INIT(1'b1)) f (.D(1'b0), .Q(Y));
endmodule
module \$pmux (A, B, S, Y);
  parameter WIDTH = 1; parameter S_WIDTH = 1;
  input [WIDTH-1:0] A; input [WIDTH*S_WIDTH-1:0] B; input [S_WIDTH-1:0] S; output [WIDTH-1:0] Y;
  translatehdl_pmux #(.WIDTH(WIDTH), .S_WIDTH(S_WIDTH)) p (.A(A), .B(B), .S(S), .Y(Y));
endmodule
"""
_X_SELECT = "      if ((^s) === 1'bx) pick = {WIDTH{1'bx}};\n"
_FF = f"""
module translatehdl_ff #(parameter WIDTH = 1, parameter [WIDTH-1:0] INIT = 0)
  (input [WIDTH-1:0] D, output reg [WIDTH-1:0] Q);
  initial Q = INIT;
  always @(posedge {_BENCH}.step) Q <= D;
endmodule
module translatehdl_pmux #(parameter WIDTH = 1, parameter S_WIDTH = 1)
  (input [WIDTH-1:0] A, input [WIDTH*S_WIDTH-1:0] B, input [S_WIDTH-1:0] S, output [WIDTH-1:0] Y);
  function [WIDTH-1:0] pick(input [WIDTH-1:0] a, input [WIDTH*S_WIDTH-1:0] b, input [S_WIDTH-1:0] s);
    integer i;
    begin
      pick = a;
      for (i = 0; i < S_WIDTH; i = i + 1) if (s[i]) pick = b[i*WIDTH +: WIDTH];
{_X_SELECT}    end
  endfunction
  assign Y = pick(A, B, S);
endmodule
"""


class NotChecked(Exception):
    """Why a source could not be simulated next to its netlist."""


class NeverKnown(NotChecked):
    """These output bits were x on one side or the other at each step."""

    def __init__(self, why: str, bits: set[int]):
        super().__init__(why)
        self.bits = bits


class NotCompiled(NotChecked):
    """Icarus does not read the source; another simulator may."""


def _netlist_file(tmp: Path, tag: str) -> Path:
    return tmp / f"{tag}_simulated.v"


def commands(tmp: Path, tag: str) -> list[str]:
    """Yosys commands that write the netlist to simulate and leave the design as
    it is. Run them after `memory_map` and before the clock model."""
    out = _netlist_file(tmp, tag)
    out.unlink(missing_ok=True)
    cells = tmp / "simulated_cells.v"
    cells.write_text(_FF_MAP, encoding="utf-8", newline="\n")
    return ["design -push-copy", "clk2fflogic",
            # An instance without outputs, which `netlist_check` lets stay: no simulator knows it.
            "delete c:* t:$* %d t:$paramod* %u",
            "simplemap t:$bwmux", f"techmap -map {cells.as_posix()} t:$ff t:$initstate t:$pmux",
            "delete t:$print t:$check t:$assert t:$assume t:$cover",
            f"write_verilog -noattr {out.as_posix()}", "design -pop"]


@dataclass(frozen=True)
class Port:
    name: str
    is_input: bool
    width: int


@dataclass
class Plan:
    """The inputs to apply, one step after the other."""
    ports: list[Port]
    start: dict[str, int]
    steps: list[dict[str, int]] = field(default_factory=list)
    skipped: int = 0            # the first steps, after which nothing is compared
    needed: int = 0             # so many must have been simulated; 0: all
    set_first: dict[str, str] = field(default_factory=dict)     # register -> its start value

    @property
    def inputs(self) -> list[Port]:
        return [p for p in self.ports if p.is_input]

    @property
    def outputs(self) -> list[Port]:
        return [p for p in self.ports if not p.is_input]


def _constants(mod: rtlil.Module) -> list[int]:
    """The numbers that the design compares or computes with."""
    found = set()
    for _, pins in mod.cells:
        for sig in pins.values():
            word = re.fullmatch(r"\d+'([01]+)", sig)
            if word:
                found.add(int(word.group(1), 2))
    return sorted(found)[:200]


class _Inputs:
    """Which inputs decide when a register or a latch changes."""

    def __init__(self, mod: rtlil.Module, known: dict[str, str]):
        self.names = {w: known.get(w, w).lstrip("\\") for w, way in mod.ports.items()
                      if way == "input"}
        net = sim_check.Netlist(mod)
        self.clocks: set[tuple[str, int]] = set()
        self.resets: dict[tuple[str, int], bool] = {}       # and the level that is active
        timing: list = []
        for i, kind in enumerate(net.kinds):
            pins, par = net.pins[i], mod.params[i]
            latch = bool(sim_check.LATCH.match(kind))
            if i in net.flops:
                own = net.domain(i)
                self._add(self.clocks, (net.event(*own) or own)[0])     # also behind a gate
                timing += pins.get("CLK", [])
            elif latch or kind.startswith("$memwr"):
                timing += pins.get("EN", []) + pins.get("ADDR", [])
            else:
                continue
            for port in sim_check.RESETS:
                for bit in pins.get(port, ()):
                    timing.append(bit)
                    root, level = net.edge(bit, sim_check.is_on(par.get(f"{port}_POLARITY")))
                    if self._add(set(), root):
                        self.resets.setdefault(root, level)
        self.timing: set[tuple[str, int]] = set()
        for bit in net.cone(timing):
            self._add(self.timing, bit)
        self.timing |= self.clocks

    def _add(self, to: set, bit) -> bool:
        if isinstance(bit, str) or bit[0] not in self.names:
            return False
        to.add(bit)
        return True


_A_RESET = re.compile(      # and what tells that it is active when low
    r"(?i)(?:^|_)(?:(n)|[a-z])?(?:re?se?t|clr|clear)(n|_n|_ni|_l|b|_b)?(?:_|$)")


def plan(mod: rtlil.Module, known: dict[str, str], ports: list[Port],
         limits: dict[str, tuple[int, int]], steps: int = STEPS) -> Plan:
    """`limits`: the lowest and highest value of an input that is a number."""
    rng = random.Random(1)
    decide = _Inputs(mod, known)
    by_name = {p.name: p for p in ports}
    clocks, resets = sorted(decide.clocks), sorted(decide.resets)
    others = sorted(decide.timing - decide.clocks)
    # The bits of a port that change one at a time; its other bits are data.
    single: dict[str, int] = defaultdict(int)
    for wire, at in decide.timing:
        single[decide.names[wire]] |= 1 << at
    data = [p for p in ports if p.is_input and (
        not single[p.name] if p.name in limits else single[p.name] != (1 << p.width) - 1)]
    numbers = _constants(mod)
    now = {p.name: 0 for p in ports if p.is_input}
    for name, (low, high) in limits.items():
        now[name] = _encode(min(max(0, low), high), by_name[name].width)
    for wire, at in resets:
        if not decide.resets[wire, at]:
            now[decide.names[wire]] |= 1 << at
    result = Plan(ports, dict(now))

    def value(port: Port) -> int:
        return others_kept(port, any_value(port))

    def others_kept(port: Port, new: int) -> int:
        return new & ~single[port.name] | now[port.name] & single[port.name]

    def any_value(port: Port) -> int:
        if port.name in limits:
            low, high = limits[port.name]
            return _encode(rng.choice([low, high, rng.randint(low, high), rng.randint(low, high)]),
                           port.width)
        kind, mask = rng.random(), (1 << port.width) - 1
        if kind < .5:
            return rng.getrandbits(port.width)
        if kind < .65:
            return rng.randint(-4, 7) & mask
        if kind < .75:
            return ((1 << port.width - 1) + rng.randint(-2, 1)) & mask
        if kind < .9 and numbers:
            return rng.choice(numbers) + rng.randint(-1, 1) & mask
        same = [p.name for p in data if p.width == port.width and p.name not in limits]
        return now[rng.choice(same)] ^ (rng.random() < .5) << rng.randrange(port.width)

    def flip(bit: tuple[str, int]) -> dict[str, int]:
        name = decide.names[bit[0]]
        return {name: now[name] ^ 1 << bit[1]}

    def active(bit: tuple[str, int]) -> bool:
        return bool(now[decide.names[bit[0]]] >> bit[1] & 1) == decide.resets[bit]

    # An `always @*` has not run before one of its signals changes: change them, and back.
    first = {p.name: others_kept(p, now[p.name] ^ (1 << p.width) - 1) if p.name not in limits else _encode(
                 limits[p.name][_decode(now[p.name], p.width, limits[p.name]) == limits[p.name][0]],
                 p.width) for p in data}
    result.steps += [first, {name: now[name] for name in first}]
    # And a latch in front of a clock gate, before the first edge of that clock.
    for bit in others:
        if bit not in decide.resets:
            result.steps += [flip(bit), {decide.names[bit[0]]: now[decide.names[bit[0]]]}]
    result.skipped = len(result.steps)
    result.needed = result.skipped + steps

    def apply(change: dict[str, int]) -> None:
        # A number may only have the values of its range.
        change = {k: v for k, v in change.items() if v != now[k] and (
            k not in limits or limits[k][0] <= _decode(v, by_name[k].width, limits[k]) <= limits[k][1])}
        now.update(change)
        result.steps.append(change)

    for _ in range(steps):
        kind, on = rng.random(), [b for b in resets if active(b)]
        if on and kind < .3:
            change = flip(rng.choice(on))
        elif clocks and kind < .65:
            change = flip(rng.choice(clocks))
        elif others and (kind < .8 or not data):
            quiet = [b for b in others if b not in decide.resets]
            change = flip(rng.choice(quiet if quiet and rng.random() < .8 else others))
        elif data:
            some = data if rng.random() < .5 else [rng.choice(data)]
            change = {p.name: value(p) for p in some}
        elif clocks:
            change = flip(rng.choice(clocks))
        else:
            change = {}
        apply(change)

    # Long runs, in which most inputs keep their value: whether one is a synchronous
    # reset or an enable, and which level is active, only its name may tell.
    quiet = [b for b in others if b not in decide.resets]
    for _ in range(RUNS if clocks else 0):
        for bit in (b for b in resets if active(b)):
            apply(flip(bit))
        moving, held = [], {}
        for port in data:
            reset = port.width == 1 and _A_RESET.search(port.name)
            if reset and rng.random() < .9:
                held[port.name] = int(bool(reset[1] or reset[2]))
            elif port.width == 1 and rng.random() < .7:
                held[port.name] = rng.getrandbits(1)
            elif rng.random() < .5:
                held[port.name] = value(port)
            else:
                moving.append(port)
        apply(held)
        for _ in range(RUN_STEPS - len(resets) - 1):
            kind = rng.random()
            if quiet and kind < .02:
                apply(flip(rng.choice(quiet)))
            elif moving and kind < .15:
                port = rng.choice(moving)
                apply({port.name: value(port)})
            else:
                apply(flip(rng.choice(clocks)))
    return result


def _encode(number: int, width: int) -> int:
    return number & (1 << width) - 1


def _decode(bits: int, width: int, limit: tuple[int, int]) -> int:
    return bits - (1 << width) if limit[0] < 0 and bits >> width - 1 else bits


# --- benches ------------------------------------------------------------------
_TABLE = "inputs.txt"


def _table(todo: Plan) -> str:
    """The inputs after each step, as one line of bits. In the text of a bench they
    would take longer to compile than to simulate."""
    now, out = dict(todo.start), []
    for change in ({}, *todo.steps):
        now.update(change)
        out.append("".join(f"{now[p.name]:0{p.width}b}" for p in todo.inputs) or "0")
    return "\n".join([*out, ""])


def _verilog_bench(todo: Plan, top: str, params: dict | None, table: str, unit: str = "1s") -> str:
    def param(val) -> str:
        if isinstance(val, bool):
            return str(int(val))
        if languages.is_string_param(val):
            return f'"{val}"'
        return str(val) if -2**31 < val < 2**31 else f"{'-' * (val < 0)}{abs(val).bit_length() + 1}'sd{abs(val)}"

    wires = {p.name: f"{'i' if p.is_input else 'o'}{n}" for n, p in enumerate(todo.ports)}
    given = ", ".join(f".\\{k} ({param(v)})" for k, v in (params or {}).items())
    bits, last = max(1, sum(p.width for p in todo.inputs)), len(todo.steps)
    out = ["`resetall", f"`timescale {unit}/{unit}\nmodule {_BENCH};", "reg step = 0; integer n;",
           f"reg [{bits - 1}:0] table_ [0:{last}];"]
    out += [f"reg [{p.width - 1}:0] {wires[p.name]} = {p.width}'h{todo.start[p.name]:x};"
            for p in todo.inputs]
    out += [f"wire [{p.width - 1}:0] {wires[p.name]};" for p in todo.outputs]
    out.append(f"\\{top} {f'#({given}) ' if given else ''}dut ("
               + ", ".join(f".\\{p.name} ({wires[p.name]})" for p in todo.ports) + ");")
    # On a line of its own, whatever a `$write` of the design has left there.
    show = f'$display("\\n{_MARK} %0d %b", n, {{{", ".join(wires[p.name] for p in todo.outputs)}}});'
    # A change and back wakes each `always @*` that waits for a register: one that has its
    # start value from its declaration gives none. Then again and again, as setting a clock
    # back is an edge for the next one.
    again = "".join(f" dut.{name} = {value};" for name, value in todo.set_first.items())
    wake = "".join(f" dut.{name} = ~{value};" for name, value in todo.set_first.items())
    # But only where `initial` gave this value: the netlist may have a wrong one. After
    # `#0` it has run, and what an edge sets with `<=` has not changed yet.
    out += [f"initial #0 if (dut.{name} !== {value}) $finish(0);" for name, value in todo.set_first.items()]
    first = f" repeat (2) begin #1{wake}{again} end repeat ({_ROUNDS}) begin #1{again} end" if again else ""
    sets = f"{{{', '.join(wires[p.name] for p in todo.inputs)}}} = table_[n];" if todo.inputs else ""
    out += [f'initial $readmemb("{table}", table_);', f"initial begin n = 0;{first}",
            f"#{_WAIT} step = 1; #{_WAIT} step = 0; #{_WAIT} {show}",
            f"for (n = 1; n <= {last}; n = n + 1) begin",
            f"{sets} #{_WAIT} {show} step = 1; #{_WAIT} step = 0; #{_WAIT}; end"]
    return "\n".join([*out, "$finish(0); end", "endmodule", ""])


@dataclass(frozen=True)
class _VhdlType:
    """How a bench gives a port of this type its bits, and reads them."""
    kind: str                   # bit, bits, boolean or integer
    name: str = ""              # of the array type
    limits: tuple[int, int] = (0, 0)
    falling: bool = False       # limits given as `9 downto 0`

    def width(self) -> int:
        """The bits of a number of this type."""
        low, high = self.limits
        return high.bit_length() if low >= 0 else max((~low).bit_length(), max(0, high).bit_length()) + 1


_VECTORS = {"std_logic_vector", "std_ulogic_vector", "unsigned", "signed", "bit_vector",
            "unresolved_unsigned", "unresolved_signed"}
_NUMBERS = {"integer": (-2**31, 2**31 - 1), "natural": (0, 2**31 - 1), "positive": (1, 2**31 - 1)}


def _vhdl_type(port: ET.Element, ids: dict[str, ET.Element], given: dict[str, int]) -> _VhdlType | None:
    names = []
    ref = port.find("subtype_indication")
    ref = ids.get(ref.get("ref"), ref) if ref is not None else None
    limits, falling = None, False
    for _ in range(12):
        if ref is None:
            return None
        if ref.get("kind") == "integer_subtype_definition" and limits is None \
                and "range" in ref.find("range_constraint").attrib.get("kind", ""):
            limits = _range(ref.find("range_constraint"), ids, given)
            falling = ref.find("range_constraint").get("direction") == "downto"
            if limits is None:
                return None
        mark = ref if ref.get("kind") in ("simple_name", "selected_name") \
            else ref.find("subtype_type_mark")
        if mark is None:
            return None
        mark = ids.get(mark.get("ref"), mark)
        name = (mark.get("identifier") or "").lower()
        entity = mark.find("named_entity")
        entity = ids.get(entity.get("ref")) if entity is not None else None
        where = Path(entity.get("file", "")).stem.lower() if entity is not None else ""
        own = "*std" in (entity.get("file", "") if entity is not None else "")
        names.append(name)
        if own and name == "boolean":
            return _VhdlType("boolean")
        if own and name == "bit" or name in ("std_logic", "std_ulogic") and where == "std_logic_1164":
            return _VhdlType("one" if name == "bit" else "bit")
        if own and name in _NUMBERS:
            return _VhdlType("integer", limits=limits or _NUMBERS[name], falling=falling)
        if name in _VECTORS and (own or where in ("std_logic_1164", "numeric_std", "std_logic_arith")
                                 or where.startswith("numeric_std")):
            unit = "std.standard" if own else f"ieee.{'numeric_std' if where.startswith('numeric') else where}"
            return _VhdlType("bits", f"{unit}.{name}")
        # A subtype: what it was made from.
        ref = entity.find("subtype_indication") if entity is not None else None
        ref = ids.get(ref.get("ref"), ref) if ref is not None else None
    return None


def _range(node: ET.Element, ids: dict[str, ET.Element], given: dict[str, int]) -> tuple[int, int] | None:
    ends = [_value(node.find(side), ids, given) for side in ("left_limit_expr", "right_limit_expr")]
    return (min(ends), max(ends)) if None not in ends else None


def _rem(a: int, b: int) -> int:
    return abs(a) % abs(b) * (-1 if a < 0 else 1)


_SUMS: dict[str, Callable[..., int]] = {
    "addition_operator": lambda a, b: a + b, "substraction_operator": lambda a, b: a - b,
    "multiplication_operator": lambda a, b: a * b, "division_operator": lambda a, b: (a - _rem(a, b)) // b,
    "remainder_operator": _rem, "modulus_operator": lambda a, b: a % b,
    "exponentiation_operator": lambda a, b: a ** b if 0 <= b < 32 else 2**32,
    "negation_operator": lambda a: -a, "identity_operator": lambda a: a, "absolute_operator": abs,
}


def _value(node: ET.Element | None, ids: dict[str, ET.Element], given: dict[str, int], depth: int = 0) -> int | None:
    """What this expression of numbers, constants and generics is; None if it is more than that.
    `given`: the generics that are set."""
    node = ids.get(node.get("ref"), node) if node is not None else None
    if node is None or depth > 50:
        return None
    kind = node.get("kind", "")
    if kind == "integer_literal":
        text = node.get("value", "").strip().replace("_", "")
        return int(text) if re.fullmatch(r"-?\d+", text) else None
    if kind == "parenthesis_expression":
        return _value(node.find("expression"), ids, given, depth + 1)
    if kind in ("simple_name", "selected_name"):
        named = node.find("named_entity")
        named = ids.get(named.get("ref")) if named is not None else None
        if named is None or named.get("kind") not in ("interface_constant_declaration", "constant_declaration"):
            return None
        if named.get("kind") == "interface_constant_declaration" and named.get("identifier") in given:
            return given[named.get("identifier")]
        return _value(named.find("default_value"), ids, given, depth + 1)
    does = node.find("implementation")
    does = ids.get(does.get("ref")) if does is not None else None
    if kind not in _SUMS or does is None or "*std_standard*" not in does.get("file", ""):
        return None             # or an operator that the design declares
    parts = [_value(node.find(tag), ids, given, depth + 1) for tag in ("left", "right", "operand")
             if node.find(tag) is not None]
    try:
        out = _SUMS[kind](*parts) if None not in parts else None
    except (ArithmeticError, TypeError):
        return None
    return out if out is not None and -2**31 <= out < 2**31 else None


def _vhdl_ports(root: Path, sources: list[str], top: str, std: str, params: dict | None = None
                ) -> dict[str, tuple[str, _VhdlType | None]]:
    """Each port, in lower case unless it is an extended identifier -> its name for a
    bench, and its type."""
    tree = languages.vhdl_tree(root, sources, std)
    if tree is None:
        raise NotChecked("GHDL lists no ports for it")
    ids = {e.get("id"): e for e in tree.iter() if e.get("id")}
    entities = [u for u in tree.iter("library_unit") if u.get("kind") == "entity_declaration"
                and (u.get("identifier") or "").lower() == top.lower()]
    if len(entities) != 1:
        raise NotChecked(f"GHDL lists {len(entities)} entities '{top}'")
    given = {k.lower(): v for k, v in (params or {}).items()}
    return {p.get("identifier").strip("\\"): (p.get("identifier"), _vhdl_type(p, ids, given))
            for p in entities[0].findall("port_chain/el")}


def _vhdl_bench(todo: Plan, top: str, params: dict | None,
                types: dict[str, tuple[str, _VhdlType | None]], table: str, kinds: dict[str, str]) -> str:
    wires = {p.name: f"{'i' if p.is_input else 'o'}{n}" for n, p in enumerate(todo.ports)}
    slv = "ieee.std_logic_1164.std_logic_vector"
    width = {p.name: p.width for p in todo.ports}

    def declared(p: Port) -> str:
        typ = types[p.name][1]
        if typ.kind == "integer":
            low, high = (str(n) if n > -2**31 else "integer'low" for n in typ.limits)
            return f"integer range {high} downto {low}" if typ.falling else f"integer range {low} to {high}"
        vector = "bit_vector" if typ.name.endswith(".bit_vector") else slv
        return {"bit": "std_logic", "one": "bit", "boolean": "boolean"}.get(
            typ.kind, f"{vector}({p.width - 1} downto 0)")

    def literal(name: str, bits: int) -> str:
        typ = types[name][1]
        if typ.kind in ("bit", "one"):
            return f"'{bits}'"
        if typ.kind == "boolean":
            return "true" if bits else "false"
        if typ.kind == "integer":
            number = _decode(bits, width[name], typ.limits)
            return "integer'low" if number == -2**31 else str(number)
        return f'"{bits:0{width[name]}b}"'

    def read(p: Port, at: int) -> str:
        """What a line of the table, a string from 1, gives this input."""
        typ, part = types[p.name][1], f"a({at + 1} to {at + p.width})"
        if typ.kind in ("bit", "one", "boolean"):
            if p.width != 1:
                raise NotChecked(f"port {p.name} has {p.width} bits")
            level = {"bit": f"level(a({at + 1}))", "one": f"to_bit(level(a({at + 1})))"}
            return level.get(typ.kind, f"a({at + 1}) = '1'")
        if typ.kind == "integer":
            how = "signed" if typ.limits[0] < 0 else "unsigned"
            return f"ieee.numeric_std.to_integer(ieee.numeric_std.{how}(levels({part})))"
        return f"to_bitvector(levels({part}))" if declared(p).startswith("bit_vector") else f"levels({part})"

    def joined(p: Port) -> str:
        actual, typ = types[p.name]
        plain = typ.kind != "bits" or typ.name.endswith((".std_logic_vector", ".bit_vector"))
        if plain:
            return f"{actual} => {wires[p.name]}"
        if p.is_input:
            return f"{actual} => {typ.name}({wires[p.name]})"
        return f"{slv}({actual}) => {wires[p.name]}"

    def shown(p: Port) -> str:
        typ, wire = types[p.name][1], wires[p.name]
        if typ.kind == "integer":
            how = "signed" if typ.limits[0] < 0 else "unsigned"
            return f"bits({slv}(ieee.numeric_std.to_{how}({wire}, {p.width})))"
        if typ.kind == "bits" and declared(p).startswith("bit_vector"):
            return f"bits(to_stdlogicvector({wire}))"
        return {"bit": f"std_logic'image({wire})(2)", "one": f"bit'image({wire})(2)",
                "boolean": f"flag({wire})"}.get(typ.kind, f"bits({wire})")

    def given(key: str, val) -> str:
        text = languages.ghdl_generic(key, val, kinds)
        return f'"{text}"' if languages.is_string_param(val) else text

    generics = ", ".join(f"{k} => {given(k, v)}" for k, v in (params or {}).items())
    out = ["library ieee; use ieee.std_logic_1164.all;", f"entity {_BENCH} is end;", f"architecture run of {_BENCH} is"]
    out += [f"signal {wires[p.name]}: {declared(p)}"
            + (f" := {literal(p.name, todo.start[p.name])}" if p.is_input else "") + ";"
            for p in todo.ports]
    out += [f"function bits(v: {slv}) return string is",
            f"  alias a: {slv}(1 to v'length) is v; variable s: string(1 to v'length); begin",
            "  for i in s'range loop s(i) := std_logic'image(a(i))(2); end loop;",
            "  return s; end;",
            "function flag(b: boolean) return character is begin",
            "  if b then return '1'; end if; return '0'; end;",
            "function level(c: character) return std_logic is begin",
            "  if c = '1' then return '1'; end if; return '0'; end;",
            f"function levels(s: string) return {slv} is",
            f"  alias a: string(1 to s'length) is s; variable v: {slv}(1 to s'length); begin",
            "  for i in v'range loop v(i) := level(a(i)); end loop;",
            "  return v; end;",
            f"signal n: integer := 0; file inputs: std.textio.text open read_mode is \"{table}\";",
            "begin", f"dut: entity work.{top}" + (f" generic map ({generics})" if generics else "")
            + " port map (" + ", ".join(map(joined, todo.ports)) + ");",
            "process", "  procedure show is variable l: std.textio.line; begin",
            f'    std.textio.write(l, string\'("{_MARK} ") & integer\'image(n) & " ");']
    out += [f"    std.textio.write(l, {shown(p)});" for p in todo.outputs]
    bits, at = max(1, sum(p.width for p in todo.inputs)), 0
    out += ["    std.textio.writeline(std.textio.output, l); end;",
            f"variable l: std.textio.line; variable a: string(1 to {bits}); begin",
            "std.textio.readline(inputs, l); wait for 3 us; show;",
            f"for step in 1 to {len(todo.steps)} loop",
            "std.textio.readline(inputs, l); std.textio.read(l, a); n <= step;"]
    for p in todo.inputs:
        out.append(f"{wires[p.name]} <= {read(p, at)};")
        at += p.width
    return "\n".join([*out, "wait for 1 us; show; wait for 1 us; end loop; wait; end process; end;", ""])


# --- running them ---------------------------------------------------------------
def _run(cmd: list, cwd: Path, what: str, enough: int = 0, seconds: float = TIMEOUT) -> str:
    """Its output. `enough`: so many samples do, if it takes too long."""
    try:
        out, ended = run_for(cmd, cwd, seconds)
    except OSError as exc:
        raise NotChecked(f"{what} could not start") from exc
    if not ended:
        out = out[:out.rfind("\n") + 1]         # the last line may be a part of one
        if not enough or out.count(f"\n{_MARK} ") <= enough:
            raise NotChecked(f"{what} took more than {seconds} s")
    return out


def _first_error(out: str) -> str:
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    line = next((ln for ln in lines if re.search(r"error|sorry", ln, re.IGNORECASE)),
                lines[0] if lines else "no message")
    return line[:160]


def _shown(out: str) -> list[str]:
    """The bits of each sample."""
    known, found = str.maketrans("LlHh", "0011", ""), []
    for line in out.splitlines():
        if line.startswith(f"{_MARK} "):
            sample = re.fullmatch(r"\S+ (\d+) (\S+)\s*", line)
            if not sample or int(sample[1]) != len(found):
                raise NotChecked("the text that the design prints is mixed with the samples")
            found.append(re.sub("[^01]", "x", sample[2].translate(known)))
    return found


def _icarus(files: list[str], options: list[str], old_keywords: bool, bench: Callable[[str], str],
            todo: Plan, root: Path, what: str) -> list[str]:
    with tempfile.TemporaryDirectory(prefix="thdl_check_") as name:
        tmp = Path(name)
        # `logic` is a name in Verilog-2005. Yosys does not define what Icarus does, unless
        # the proof is about the design as Icarus reads it.
        before, after = ('`begin_keywords "1364-2005"\n', "`end_keywords\n") if old_keywords else ("", "")
        for file, text in ((_TABLE, _table(todo)), ("bench.v", bench((tmp / _TABLE).as_posix())),
                           ("before.v", f"{'' if '-D__ICARUS__=1' in options else '`undef __ICARUS__'}\n{before}"),
                           ("after.v", after)):
            (tmp / file).write_text(text, encoding="utf-8", newline="\n")
        files = [(tmp / "before.v").as_posix(), *files, (tmp / "after.v").as_posix()]
        program = tmp / "bench.vvp"
        said = _run([tool("iverilog"), *options, "-s", _BENCH, "-o", program, *files,
                     (tmp / "bench.v").as_posix()], root, f"compiling {what}")
        if not program.exists():
            raise NotCompiled(f"Icarus cannot compile {what}: {_first_error(said)}")
        # `$readmemh` finds its files from here, but `$dumpfile` must write none.
        out = _run([tool("vvp"), "-n", program, "-none"], root, f"simulating {what}", todo.needed)
        return _shown(out) or _nothing(what, out)


def _verilator(files: list[str], defines: list[str], include_dirs: list[str],
               bench: Callable[[str], str], todo: Plan, root: Path) -> list[str]:
    """The samples of the source. Verilator has no x: it runs with other values in place of
    each, and a bit that changes with them is one."""
    with tempfile.TemporaryDirectory(prefix="thdl_check_") as name:
        tmp = Path(name)
        for file, text in ((_TABLE, _table(todo)), ("bench.v", bench((tmp / _TABLE).as_posix())),
                           ("before.v", "".join(f"`undef {d}\n" for d in languages.SIMULATORS["VERILATOR"] if f"-D{d}=1" not in defines))):
            (tmp / file).write_text(text, encoding="utf-8", newline="\n")
        build = tmp / "build"
        said = _run([tool("verilator"), "--binary", "--timing", "--sched-zero-delay", "-j", "1",
                     "-Wno-lint", "-Wno-style", "-Wno-fatal", "-Wno-ENUMVALUE", "--no-assert", "--timescale", "1ns/1ps",
                     "--x-assign", "unique", "--x-initial", "unique",
                     "-MAKEFLAGS", "OPT_FAST=-O0 OPT_SLOW=-O0 OPT_GLOBAL=-O0",
                     *defines, "--relative-includes", *(f"-I{Path(d).as_posix()}" for d in include_dirs),
                     "--top-module", _BENCH, "--prefix", "simulated", "--Mdir", build.as_posix(),
                     (tmp / "before.v").as_posix(), *files, (tmp / "bench.v").as_posix()],
                    root, "building the source with Verilator", seconds=BUILD_TIMEOUT)
        program = next((p for p in (build / "simulated", build / "simulated.exe") if p.is_file()), None)
        if not program:
            old = " (this Verilator is too old)" if "Invalid option: --sched-zero-delay" in said else ""
            raise NotChecked(f"Verilator cannot build it: {_first_error(said)}{old}")
        runs = []
        for values, seed in ((0, 1), (1, 1), (2, 1), (2, 2)):       # each x is 0, 1, or random
            out = _run([program, f"+verilator+rand+reset+{values}", f"+verilator+seed+{seed}"], root,
                       "simulating the source with Verilator", todo.needed)
            runs.append(_shown(out) or _nothing("the source with Verilator", out))
    if len({len(word) for run in runs for word in run}) > 1:
        raise NotChecked("the simulations with Verilator show different widths")
    return ["".join(bits[0] if len(set(bits)) == 1 else "x" for bits in zip(*words, strict=True))
            for words in zip(*runs, strict=False)]


def _nothing(what: str, out: str) -> list[str]:
    raise NotChecked(f"simulating {what} stopped at once: {_first_error(out)}")


def _ghdl(files: list[str], std: str, bench: Callable[[str], str], todo: Plan, root: Path,
          what: str) -> list[str]:
    with tempfile.TemporaryDirectory(prefix="thdl_check_") as name:
        tmp = Path(name)
        for file, text in ((_TABLE, _table(todo)), ("bench.vhd", bench((tmp / _TABLE).as_posix()))):
            (tmp / file).write_text(text, encoding="utf-8", newline="\n")
        # GHDL makes no program from two files of one name, whatever their folders are.
        for n, file in enumerate(files := list(files)):
            if [Path(f).stem.lower() for f in files].count(Path(file).stem.lower()) > 1:
                files[n] = (tmp / f"source{n}_{Path(file).name}").as_posix()
                Path(files[n]).write_bytes((Path(root) / file).read_bytes())
        options = languages.ghdl_options(std, tmp)
        said = _run([tool("ghdl"), "-a", *options, *files, tmp / "bench.vhd"], root,
                    f"compiling {what}")
        program = tmp / f"{_BENCH}.exe"
        said += _run([tool("ghdl"), "-e", *options, "-o", program, _BENCH], root,
                     f"compiling {what}")
        start = [program] if program.exists() else [tool("ghdl"), "-r", *options, _BENCH]
        out = _run([*start, "--assert-level=none", "--ieee-asserts=disable"], root,
                   f"simulating {what}", todo.needed)
        return _shown(out) or _nothing(what, said + out)


def _netlist_ports(text: str, top: str, mod: rtlil.Module, known: dict[str, str]) -> list[Port]:
    """The ports of a module that `write_verilog` wrote, in their order there. They
    must be those of the netlist: one left out would be compared with nothing."""
    head = re.search(rf"(?ms)^module (?:\\{re.escape(top)} |{re.escape(top)}) *\(.*?^endmodule", text)
    ports = []
    for way, left, right, name in re.findall(
            r"(?m)^  (input|output|inout) (?:signed )?(?:\[(-?\d+):(-?\d+)\] )?(\\\S+|\w+) ?;",
            head.group(0) if head else ""):
        if way == "inout":
            raise NotChecked("it has an inout port")
        ports.append(Port(name.removeprefix("\\"), way == "input", abs(int(left or 0) - int(right or 0)) + 1))
    if sorted((p.name, p.is_input, p.width) for p in ports) != sorted(
            (known.get(w, w).removeprefix("\\"), way == "input", mod.widths[w]) for w, way in mod.ports.items()):
        raise NotChecked("the ports of its netlist could not be read")
    if not any(not p.is_input for p in ports):
        raise NotChecked("it has no outputs")
    return ports


@dataclass(frozen=True)
class Side:
    """What one side of a proof reads."""
    language: str
    top: str
    sources: list[str]
    std: str
    include_dirs: list[str]
    params: dict
    synthesis: bool = True
    yosys: bool = True
    simulator: str = ""         # what this one (of languages.SIMULATORS) defines is defined


def check(root: Path, side: Side, tmp: Path, tag: str) -> tuple[str, str]:
    """(how the source differs from its netlist in simulation, why that is not
    known); both "" if they agree."""
    try:
        return _compare(root, side, tmp, tag), ""
    except NotChecked as exc:
        return "", str(exc)
    except (ToolMissing, OSError, ValueError, KeyError) as exc:
        return "", f"{type(exc).__name__}: {exc}"


def _compare(root: Path, side: Side, tmp: Path, tag: str) -> str:
    vhdl = side.language == "vhdl"
    missing = [t for t in ("iverilog", "vvp", *(["ghdl"] if vhdl else [])) if not have(t)]
    if missing:
        raise NotChecked(f"no {', '.join(missing)}")
    file = _netlist_file(tmp, tag)
    if not file.exists():
        raise NotChecked("yosys wrote no netlist to simulate")
    # A signed port would make Verilog extend values that the netlist does not.
    text = re.sub(r"(?m)^(  (?:input|output|wire|reg)(?: reg)?) signed ", r"\1 ",
                  file.read_text(encoding="utf-8", errors="surrogateescape"))
    mod, known = netlist_check.top_module(tmp, tag, side.top)
    ports = _netlist_ports(text, side.top, mod, known)
    limits: dict[str, tuple[int, int]] = {}
    if vhdl:
        types = _vhdl_ports(root, side.sources, side.top, side.std, side.params)
        # GHDL lists `Clk` as `clk`; Yosys may keep the letters of the source.
        types.update({p.name: types[p.name.lower()] for p in ports if p.name not in types
                      and p.name.lower() in types and not types[p.name.lower()][0].startswith("\\")})
        for name in {p.name.lower() for p in ports} - {p.name for p in ports}:
            types.pop(name, None)
        unknown = [p.name for p in ports if (typ := types.get(p.name, ("", None))[1]) is None
                   or typ.kind == "integer" and typ.width() not in (p.width, 0)]
        if unknown or len(types) != len(ports):
            raise NotChecked("the type of port "
                             f"{(unknown or sorted(set(types) - {p.name for p in ports}))[0]}"
                             " (use a wrapper with std_logic ports)")
        kinds = languages.vhdl_generics(root, side.sources, side.top, side.std) if side.params else {}
        limits = {p.name: types[p.name][1].limits for p in ports
                  if p.is_input and types[p.name][1].kind == "integer"}
    todo, unread = plan(mod, known, ports, limits), []
    file.write_text(text + _FF, encoding="utf-8", errors="surrogateescape", newline="\n")
    if vhdl:
        def source() -> list[str]:
            return _ghdl(side.sources, side.std,
                         lambda table: _vhdl_bench(todo, side.top, side.params, types, table, kinds),
                         todo, root, "the source")
    else:
        # The same names as in the proof. Only SystemVerilog gives a variable its
        # start value without an edge at time 0, which the proof does not have either.
        defines = [f"-D{name}=1" for name, on in (
            ("YOSYS", side.yosys), ("SYNTHESIS", side.synthesis),
            *((name, True) for name in languages.SIMULATORS.get(side.simulator, ()))) if on]
        files, old = languages.icarus_sources(side.sources), side.language == "verilog"

        def source() -> list[str]:
            try:
                # An assertion that fails may stop it. One that does more is refused (sv_ast).
                return _icarus(files, ["-g2012", *([] if old else ["-gno-assertions"]), *defines,
                                       *languages.icarus_include_args(side.include_dirs)],
                               old, lambda table: _verilog_bench(todo, side.top, side.params, table),
                               todo, root, "the source")
            except NotCompiled as exc:
                if old:
                    raise       # Verilator would run it as Yosys builds it
                if not have("verilator"):
                    raise NotChecked(f"{exc} (Verilator, which reads more, is not installed)") from exc
                places = languages.verilator_include_dirs(root, side.sources, side.include_dirs)
                if places is None:
                    raise NotChecked(f"{exc}; Verilator would read another header of the same name") from exc
                unread.append(str(exc))
                try:
                    # Its time is a count of the smallest unit in any file, in 64 bits.
                    return _verilator(files, defines, places,
                                      lambda table: _verilog_bench(todo, side.top, side.params, table, "1us"),
                                      todo, root)
                except NotChecked as other:
                    raise NotChecked(f"{exc}; {other}") from exc

    def netlist(of: Path = file) -> list[str]:
        return _icarus([of.as_posix()], ["-g2012"], False,
                       lambda table: _verilog_bench(todo, side.top, None, table), todo, root, "the netlist")

    first, second = _both(source, netlist)
    try:
        found = _difference(todo, first, second)
    except NeverKnown as exc:
        # A `case` leaves an unknown state by its `default`, and the source is known from there on.
        # Let the netlist do so too, for these bits. It proves no difference: see _FF_MAP.
        if not any(a[i] != "x" for a in first[todo.skipped:] for i in exc.bits):
            raise
        chosen = file.with_name(f"{tag}_chosen.v")
        chosen.write_text(text + _FF.replace(_X_SELECT, ""), encoding="utf-8", errors="surrogateescape", newline="\n")
        if left := exc.bits - _agreed(todo, first, netlist(chosen), exc.bits):
            raise NeverKnown(str(exc).replace(_named_bits(todo.outputs, exc.bits), _named_bits(todo.outputs, left)),
                             left) from exc
        found = ""
    if found and not vhdl and (start := _start_values(mod)):
        # `initial q = 0;` is an edge of q at time 0, and so is what follows from it. With
        # `reg q = 0;` an `always @*` that reads only q does not run yet. The proof has neither,
        # so look again from the state that it starts with. That run stops at once if the
        # source does not start with these values.
        todo.set_first = start
        with contextlib.suppress(NotChecked):
            found = _difference(todo, source(), second)
    if found and unread:
        raise NotChecked(f"{unread[0]}; Verilator shows a difference, which may be its own: {found}")
    return found


def _start_values(mod: rtlil.Module) -> dict[str, str]:
    """The registers that have a start value, by their names in the source."""
    names = {mod.source[w].replace(" ", "."): value.replace("'", "'b") for w, value in mod.init.items()
             if w in mod.source and mod.ports.get(w) != "input"}
    return {name: value for name, value in names.items() if re.fullmatch(r"\d+'b[01x]+", value)
            and re.fullmatch(r"[A-Za-z_]\w*(?:\[\d+\])*(?:\.[A-Za-z_]\w*(?:\[\d+\])*)*", name)}


def _both(one: Callable[[], list[str]], two: Callable[[], list[str]]) -> tuple[list[str], list[str]]:
    with ThreadPoolExecutor(2) as pool:
        first, second = pool.submit(one), pool.submit(two)
        return first.result(), second.result()


def _difference(todo: Plan, source: list[str], netlist: list[str]) -> str:
    unknown = set(range(sum(p.width for p in todo.outputs)))       # the bits that no step has compared
    now = dict(todo.start)
    for n, (a, b) in enumerate(zip(source, netlist, strict=False)):
        change = todo.steps[n - 1] if n else {}
        now.update(change)
        if n < todo.skipped:
            continue
        if len(a) != len(b):
            raise NotChecked("the two simulations show different widths")
        at = 0
        for port in todo.outputs:
            one, two = (word[at:at + port.width] for word in (a, b))
            at += port.width
            if any({p, q} == {"0", "1"} for p, q in zip(one, two, strict=True)):
                values = {p.name: p.width for p in todo.inputs}
                shown = ", ".join(f"{k}={values[k]}'h{v:x}" for k, v in list(now.items())[:8])
                return (f"at step {n} of a random simulation the source has {port.name}="
                        f"{port.width}'b{one} and its netlist {port.width}'b{two}, "
                        f"with {shown or 'no inputs'}")
        unknown -= {i for i in unknown if a[i] != "x" and b[i] != "x"}
    if min(len(source), len(netlist)) <= (todo.needed or len(todo.steps)):
        raise NotChecked(f"the simulation stopped after {min(len(source), len(netlist))} of "
                         f"{len(todo.steps) + 1} steps")
    if unknown:
        raise NeverKnown(f"{_named_bits(todo.outputs, unknown)} always x in simulation, so nothing could be "
                         "compared there (a start value or a reset in the source helps)", unknown)
    return ""


def _agreed(todo: Plan, source: list[str], netlist: list[str], bits: set[int]) -> set[int]:
    """Those of these output bits that are known on both sides at some step, and never differ."""
    steps = list(zip(source, netlist, strict=False))[todo.skipped:]
    return {i for i in bits if any("x" not in (a[i], b[i]) for a, b in steps)
            and all(a[i] == b[i] or "x" in (a[i], b[i]) for a, b in steps)}


def _named_bits(ports: list[Port], bits: set[int]) -> str:
    """These bits of a sample, which has the highest bit of the first port first."""
    out, at = [], 0
    for port in ports:
        mine = sorted(port.width - 1 - (i - at) for i in bits if at <= i < at + port.width)
        at += port.width
        if mine:
            part = "" if len(mine) == port.width else f"[{mine[0]}]" if len(mine) == 1 \
                else f"[{mine[-1]}:{mine[0]}]" if mine[-1] - mine[0] == len(mine) - 1 \
                else f" (bits {', '.join(map(str, mine[:8]))}{', ...' if len(mine) > 8 else ''})"
            out.append(port.name + part)
    more = f" and {len(out) - 4} more outputs" if len(out) > 4 else ""
    return f"{', '.join(out[:4])}{more} {'is' if len(out) == 1 else 'are'}"
