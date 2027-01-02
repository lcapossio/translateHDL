#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Layer 2 — formal sequential equivalence checking (the primary proof).

For each synthesizable module listed under ``formal.modules`` (per parameter
set), prove that the golden and candidate implementations are sequentially
equivalent. A PASS here is a *proof* (within the engine's induction bound), not
a sample of behavior — this is what turns "strong parity" into "certainty".

Engines
-------
* ``yosys`` (default): built-in flow — read both sides into one session as
  modules ``gold``/``gate``, ``equiv_make``, then ``equiv_simple`` +
  ``equiv_induct``, then ``equiv_status``, then the base case (below). No
  extra dependency beyond Yosys (+ GHDL when a side is VHDL).
* ``eqy``: disabled, every proof SKIPs. The old flow elaborated both sides
  with the golden's parameters and had no base-case handling (BUG-046).

Bringing each side into Yosys goes through the language registry: Verilog reads
natively; VHDL is converted to a Verilog netlist via ``ghdl --synth``.

Clock model
-----------
``formal.clock_model`` (default ``clk2fflogic``) controls how clocks reach the
solver. ``clk2fflogic`` turns every clock and async reset into an ordinary
input sampled on one global step, so the proof covers every interleaving of
every clock and a register moved to the wrong clock, edge, or reset domain is
a divergence. One clock edge then costs two solver steps, so ``induct_depth``
and ``bounded_depth`` count half as many clock cycles. ``global`` (the old
behaviour: ``async2sync`` and all flops on one implicit clock) is cheaper but
does NOT check clock-domain or edge assignment; its verdicts say so.

Base case
---------
``equiv_induct`` proves a weak equivalence: once every ``$equiv`` point has
agreed for ``-seq`` steps, the sides cannot diverge. It never looks at the
initial state, so two counters paired by name but starting at 0 and 1 "prove"
equivalent. After induction closes, the same ``$equiv`` cells (saved before
any was proven) are therefore checked with ``sat`` for ``induct_depth + 1``
steps from the initial state. Declared initial values are used as they are; a
flop with none starts at 0 on both sides (FPGA power-up), made explicit with
``zinit -all`` before any ``opt`` can fold such a flop into a constant. GHDL
optimises its own netlist first and may already have folded an uninitialised
VHDL signal (``'U'`` is a don't-care for synthesis); that signal then has no
zero start. A base-case counterexample is a FAIL, and no SAT verdict is a
SKIP, never a PASS. Every verdict is read from a ``tee -o`` file holding only
the deciding command's output, never from the whole log.

Both sides are also ``rename -unescape``d after flattening, so hierarchical
names (``gen_x.mem`` from Yosys' Verilog front end, ``gen_x_mem`` from GHDL)
pair up in ``equiv_make``. Without that, state inside generate blocks stays
unpaired and gets independent free initial values on each side. Pairing more
state lets induction close more often, which is only sound together with the
base case: a wrong pairing either fails to prove or disagrees from the
initial state.

Unescaping can make two wires want the same name. GHDL declares a parent-level
net ``<inst>_<port>`` for every instance output, and leaves it undriven when
the parent never reads that output. After ``flatten`` it collides with the
flattened port wire ``<inst>.<port>``. Yosys keeps the plain name for the
parent net and gives the flattened wire a ``_1`` suffix, so a register behind
an unread output pairs against an undriven net. When both colliding names need
unescaping (one hierarchy level further down), Yosys 0.63 asserts instead. A
pre-pass therefore resolves every collision before ``rename -unescape``: the
deepest name (most ``.`` separators, i.e. the wire inside the module that owns
the port) keeps it, top-level ports are never renamed, and the losers get
private ``$`` names that ``equiv_make`` ignores. The same rule runs on both
sides. Demoting a name only drops a pairing point. Outputs are compared by
port name, so the two sides must have the same port names after unescaping;
otherwise ``equiv_make`` could pair a port with an internal wire of the same
name, and L2 FAILs instead.

Generate scopes differ too. For ``if (A) begin : gen_a ... end else if (B)
begin : gen_b ... end else begin : gen_c ... end``, Yosys 0.63 names the first
branch ``gen_a.*`` but wraps every later branch in an implicit ``genblk<N>``
scope (``genblk1.gen_b.*``, ``genblk1.gen_c.*``; one wrapper per nesting
level), although IEEE 1364/1800 makes such an ``else if`` chain one scope.
GHDL names the matching VHDL generates ``gen_b_*``. Before the collision
pre-pass, a ``genblk<N>`` component directly followed by a named scope is
therefore stripped: ``genblk1.gen_b.genblk1.gen_y.r`` becomes
``gen_b.gen_y.r``. By name alone this cannot be told apart from a real unnamed
block that holds a named one (``if (A) begin if (B) begin : g ...``), so a
level is only stripped when the other side has names under the stripped scope
and none under the original one. It is also never stripped when another scope
maps to the same name or that name is already used on this side. So two scopes
are never merged. Like the collision rule it only changes pairing points, and
it is defined the same way for both sides.

Interface note: ``equiv_make`` matches ports by name. When the two sides share
port names (faithful leaf translations, and Verilog<->VHDL without records) this
is automatic. For record-flattened interfaces whose names differ, supply a
per-module ``wrapper`` source (a tiny Verilog module that adapts names) in the
golden side. translateHDL deliberately favors faithful, name-preserving translation
precisely so this layer stays push-button.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import cache, partial
from pathlib import Path

import languages
import netlist_check
import rtlil
import source_check
import wrapper_check
from _common import (
    BOUNDED,
    COULD_NOT_RUN,
    FAIL,
    N_A,
    PASS,
    SKIP,
    LayerResult,
    ToolMissing,
    Unchecked,
    cli_main,
    formal_configs,
    have,
    load_manifest,
    manifest_root,
    resolve_include_dirs,
    resolve_sources,
    run_output,
    scratch_script,
    tool,
)


@dataclass(frozen=True)
class View:
    """What a Verilog or SystemVerilog source finds defined. Yosys defines both, another
    synthesis tool only SYNTHESIS, and a simulator none but a name of its own."""
    synthesis: bool = True
    yosys: bool = True
    simulator: str = ""         # one of languages.SIMULATORS

    def text(self, asked: list[str]) -> str:
        """`asked`: the names that the sources ask for."""
        defined = {"SYNTHESIS": self.synthesis, "YOSYS": self.yosys, self.simulator: True}
        on, off = ([n for n in asked if defined.get(n, False) is is_on] for is_on in (True, False))
        return (f"with {' and '.join(on)}" + (f" but not {' and '.join(off)}" if off else "")
                if on else f"without {' and '.join(off)}") + " defined"


def _read_cmds(root: Path, side: dict, top: str, params: dict, tmp: Path,
               wrapper: str | None, tag: str, view: View) -> list[str]:
    lang = languages.get(side["language"])
    sources = resolve_sources(root, side["sources"])
    if wrapper:
        # Append, not prepend: a VHDL wrapper depends on the entities/packages
        # before it, and GHDL analyzes in order.
        sources = sources + resolve_sources(root, [wrapper])
    std = languages.side_std(side)
    # One directory per side: two VHDL sides with the same top would otherwise
    # write the same netlist file, and the golden would be the candidate.
    workdir = tmp / tag
    workdir.mkdir(exist_ok=True)
    return lang.yosys_read(root, top, sources, params=params, std=std, workdir=workdir,
                           include_dirs=resolve_include_dirs(root, side),
                           synthesis=view.synthesis, yosys=view.yosys, simulator=view.simulator)


CLOCK_MODELS = ("clk2fflogic", "global")


# What an x does to an `if` or `case` is lost in a netlist: a multiplexer with an
# x as its select gives x, which agrees with everything, while simulation takes
# the `else` or `default` branch. The proofs that know x therefore replace the
# multiplexers made from those statements. The other ones (`?:`) are right in
# Verilog; GHDL writes an `if` of VHDL that way.
_CHOICES = "c:*$procmux$* t:$mux t:$pmux %u %i"
_VHDL_CHOICES = "t:$mux t:$pmux %u"
_X_CELLS = r"""
module \__choose (A, B, S, Y);
  parameter WIDTH = 1; parameter S_WIDTH = 1;
  input [WIDTH-1:0] A; input [WIDTH*S_WIDTH-1:0] B; input [S_WIDTH-1:0] S;
  output [WIDTH-1:0] Y;
  wire [S_WIDTH-1:0] T; genvar i;
  generate
    for (i = 0; i < S_WIDTH; i = i + 1) begin : g assign T[i] = S[i] === 1'b1; end
    if (S_WIDTH == 1) \$mux #(.WIDTH(WIDTH)) m (.A(A), .B(B), .S(T), .Y(Y));
    else \$pmux #(.WIDTH(WIDTH), .S_WIDTH(S_WIDTH)) m (.A(A), .B(B), .S(T), .Y(Y));
  endgenerate
endmodule
module \__x (Y);
  parameter WIDTH = 1;
  output [WIDTH-1:0] Y;
  assign Y = {WIDTH{1'bx}};
endmodule
module \__shift (A, B, Y);
  parameter A_WIDTH = 1; parameter B_WIDTH = 1; parameter Y_WIDTH = 1;
  parameter A_SIGNED = 0; parameter B_SIGNED = 0;
  input [A_WIDTH-1:0] A; input [B_WIDTH-1:0] B; output [Y_WIDTH-1:0] Y;
  wire [Y_WIDTH-1:0] T;
  \$shift #(.A_WIDTH(A_WIDTH), .B_WIDTH(B_WIDTH), .Y_WIDTH(Y_WIDTH), .A_SIGNED(A_SIGNED),
            .B_SIGNED(B_SIGNED)) s (.A(A), .B(B), .Y(T));
  assign Y = (^B) === 1'bx ? {Y_WIDTH{1'b0}} : T;
endmodule
module \__demux (A, S, Y);
  parameter WIDTH = 1; parameter S_WIDTH = 1;
  input [WIDTH-1:0] A; input [S_WIDTH-1:0] S; output [(WIDTH<<S_WIDTH)-1:0] Y;
  wire [(WIDTH<<S_WIDTH)-1:0] T;
  \$demux #(.WIDTH(WIDTH), .S_WIDTH(S_WIDTH)) d (.A(A), .S(S), .Y(T));
  assign Y = (^S) === 1'bx ? {(WIDTH<<S_WIDTH){1'b0}} : T;
endmodule
module \__known_shift (A, B, Y);
  parameter A_WIDTH = 1; parameter B_WIDTH = 1; parameter Y_WIDTH = 1;
  parameter A_SIGNED = 0; parameter B_SIGNED = 0;
  input [A_WIDTH-1:0] A; input [B_WIDTH-1:0] B; output [Y_WIDTH-1:0] Y;
  \__known #(.WIDTH(B_WIDTH)) k (.I(B));
  \$shift #(.A_WIDTH(A_WIDTH), .B_WIDTH(B_WIDTH), .Y_WIDTH(Y_WIDTH), .A_SIGNED(A_SIGNED),
            .B_SIGNED(B_SIGNED)) s (.A(A), .B(B), .Y(Y));
endmodule
module \__known_demux (A, S, Y);
  parameter WIDTH = 1; parameter S_WIDTH = 1;
  input [WIDTH-1:0] A; input [S_WIDTH-1:0] S; output [(WIDTH<<S_WIDTH)-1:0] Y;
  \__known #(.WIDTH(S_WIDTH)) k (.I(S));
  \$demux #(.WIDTH(WIDTH), .S_WIDTH(S_WIDTH)) d (.A(A), .S(S), .Y(Y));
endmodule
module \__bmux (A, S, Y);
  parameter WIDTH = 1; parameter S_WIDTH = 1;
  input [(WIDTH<<S_WIDTH)-1:0] A; input [S_WIDTH-1:0] S; output [WIDTH-1:0] Y;
  wire [WIDTH-1:0] T;
  \$bmux #(.WIDTH(WIDTH), .S_WIDTH(S_WIDTH)) b (.A(A), .S(S), .Y(T));
  assign Y = (^S) === 1'bx ? {WIDTH{1'bx}} : T;
endmodule
module \__known_latch (EN, D, Q);
  parameter WIDTH = 1; parameter EN_POLARITY = 1;
  input EN; input [WIDTH-1:0] D; output [WIDTH-1:0] Q;
  \__known k (.I(EN));
  \$dlatch #(.WIDTH(WIDTH), .EN_POLARITY(EN_POLARITY)) l (.EN(EN), .D(D), .Q(Q));
endmodule
module \__same_or_x (A, B, Y);
  parameter A_WIDTH = 1; parameter B_WIDTH = 1; parameter Y_WIDTH = 1;
  parameter A_SIGNED = 0; parameter B_SIGNED = 0;
  parameter _TECHMAP_CONSTMSK_B_ = 0; parameter _TECHMAP_CONSTVAL_B_ = 0;
  // `miter` compares the golden with a constant x to find what to ignore.
  localparam FINDS_X = &_TECHMAP_CONSTMSK_B_ && _TECHMAP_CONSTVAL_B_ === {B_WIDTH{1'bx}};
  input [A_WIDTH-1:0] A; input [B_WIDTH-1:0] B; output [Y_WIDTH-1:0] Y;
  wire [A_WIDTH-1:0] T; genvar i;
  generate for (i = 0; i < A_WIDTH; i = i + 1) begin : g
    assign T[i] = FINDS_X ? A[i] === 1'bx : (A[i] === B[i]) | (B[i] === 1'bx);
  end endgenerate
  assign Y = &T;
endmodule
module \__known (I);
  parameter WIDTH = 1;
  input [WIDTH-1:0] I; genvar i;
  generate for (i = 0; i < WIDTH; i = i + 1) begin : g
    \$assert a (.A((I[i] === 1'b0) | (I[i] === 1'b1)), .EN(1'b1));
  end endgenerate
endmodule
module \__known_choose (A, B, S, Y);
  parameter WIDTH = 1; parameter S_WIDTH = 1;
  input [WIDTH-1:0] A; input [WIDTH*S_WIDTH-1:0] B; input [S_WIDTH-1:0] S;
  output [WIDTH-1:0] Y;
  \__known #(.WIDTH(S_WIDTH)) k (.I(S));
  generate
    if (S_WIDTH == 1) \$mux #(.WIDTH(WIDTH)) m (.A(A), .B(B), .S(S), .Y(Y));
    else \$pmux #(.WIDTH(WIDTH), .S_WIDTH(S_WIDTH)) m (.A(A), .B(B), .S(S), .Y(Y));
  endgenerate
endmodule
module \__x_choose (A, B, S, Y);
  parameter WIDTH = 1; parameter S_WIDTH = 1;
  input [WIDTH-1:0] A; input [WIDTH*S_WIDTH-1:0] B; input [S_WIDTH-1:0] S;
  output [WIDTH-1:0] Y;
  wire [WIDTH-1:0] M;
  generate
    if (S_WIDTH == 1) \$mux #(.WIDTH(WIDTH)) m (.A(A), .B(B), .S(S), .Y(M));
    else \$pmux #(.WIDTH(WIDTH), .S_WIDTH(S_WIDTH)) m (.A(A), .B(B), .S(S), .Y(M));
  endgenerate
  \$mux #(.WIDTH(WIDTH)) k (.A({WIDTH{1'bx}}), .B(M), .S((^S) === 1'b0 | (^S) === 1'b1), .Y(Y));
endmodule
module \__known_ff (D, Q);
  parameter WIDTH = 1;
  input [WIDTH-1:0] D; output [WIDTH-1:0] Q;
  \__known #(.WIDTH(WIDTH)) k (.I(Q));
  \$ff #(.WIDTH(WIDTH)) f (.D(D), .Q(Q));
endmodule
module \__known_out (I, O);
  parameter WIDTH = 1;
  input [WIDTH-1:0] I; output [WIDTH-1:0] O;
  \__known #(.WIDTH(WIDTH)) k (.I(I));
  assign O = I;
endmodule
"""


def _write_cells(folder: Path) -> Path:
    cells = folder / "l2_xcells.v"
    cells.write_text(_X_CELLS, encoding="utf-8", newline="\n")
    return cells


def _proc_keeping_x(cells: Path, before_latches: list[str] = (), after_latches: list[str] = (),
                    lossy: tuple[str, ...] = ()) -> list[str]:
    """`proc`, without the steps that lose an x. proc_dlatch takes the other
    input of a multiplexer for a constant x, so it must not see any. `lossy`:
    those to keep of proc_rmdead, which drops the default of a full `case` that
    only an x reaches, and proc_rom, which makes a `case` a read at an address."""
    hidden = (("$meminit", "__init"), ("$meminit_v2", "__init_v2"))     # setundef refuses these
    return ["proc_clean", *(s for s in lossy if s == "proc_rmdead"), "proc_prune", "proc_init",
            "proc_arst", *(s for s in lossy if s == "proc_rom"), "proc_mux", *before_latches,
            *(f"chtype -set {to} t:{was}" for was, to in hidden), "setundef -anyseq",
            *(f"chtype -set {was} t:{to}" for was, to in hidden),
            "proc_dlatch", "chtype -set __x t:$anyseq", *after_latches,
            "proc_dff", "proc_memwr", "proc_clean", f"techmap -map {cells.as_posix()} t:__x"]


def _choices_as_simulated(cells: Path, choices: str = _CHOICES,
                          lossy: tuple[str, ...] = ()) -> list[str]:
    """`proc`, with every x doing what it does in simulation: one in a condition
    matches nothing, one in the index of a write writes nothing, and one in the
    address of a memory reads x. This comes before anything is optimised: that
    may swap the branches of an `if (!x)`."""
    file = cells.as_posix()
    return [*_proc_keeping_x(cells, [
                "chtype -set $eqx c:*$procmux$* t:$eq %i",
                f"chtype -set __choose {choices}", f"techmap -map {file} t:__choose"], [],
                lossy),
            # The front ends make these for an index on the left side only.
            "chtype -set __shift t:$shift", "chtype -set __demux t:$demux",
            # And this for one on the right, where equal bits would hide an x.
            "chtype -set __bmux t:$bmux",
            f"techmap -map {file} t:__shift t:__demux t:__bmux", "opt_expr -keepdc", "memory_memx"]


def _normalize(cmds: list[str], top: str, clock_model: str, record: tuple[str, ...] = (),
               proc: tuple[str, ...] = ("proc",), model: tuple[str, ...] = ()) -> list[str]:
    # Everything _side_prep does before renaming. Shared with the name pre-pass
    # so the names it lists are exactly the ones `rename -unescape` will see.
    # zinit -all, before any opt: a flop with no initial value starts at 0
    # (the base-case semantics) and opt may no longer fold it into a constant
    # (`reg y; always @(posedge c) y <= 1;` is 0 for the first clock).
    # Declared initial values become an inverter around a zero-init flop.
    # `record`, `model`: commands that look at the netlist before anything alters
    # it, and before the clock model.
    clocks = "clk2fflogic" if clock_model == "clk2fflogic" else "async2sync"
    return ["design -reset", *cmds, f"hierarchy -top {top}",
            *netlist_check.FLATTEN_ALL, *proc, "flatten", *record, "memory_map", *model, clocks, "zinit -all"]


def _unescaped(name: str) -> str:
    # What `rename -unescape` (Yosys 0.63) turns a public name into: every
    # character outside [A-Za-z0-9_] becomes `_`, and a leading digit gets `_`.
    out = re.sub(r"[^A-Za-z0-9_]", "_", name)
    return "_" + out if out[:1].isdigit() else out


# Names a yosys script cannot pass to `rename` verbatim.
_UNSAFE_NAME = re.compile(r'[\s;#"\\]')


def _collision_renames(wires: list[str], ports: set[str]) -> list[tuple[str, str]]:
    """Renames that leave no two public wires with the same unescaped name.

    Per group of wires that unescape to one name, the winner is a top-level port
    if there is one, else the deepest name (most `.`), ties broken by name. The
    others are renamed to private `$` names, which `equiv_make` does not pair.
    A group with two ports, or a loser whose name cannot be passed to `rename`,
    is left to Yosys as before.
    """
    groups: dict[str, list[str]] = {}
    for w in sorted(set(wires)):
        groups.setdefault(_unescaped(w), []).append(w)
    renames: list[tuple[str, str]] = []
    for target in sorted(groups):
        names = groups[target]
        if len(names) < 2 or sum(n in ports for n in names) > 1:
            continue
        winner = max(names, key=lambda n: (n in ports, n.count(".")))
        losers = [n for n in names if n != winner]
        if any(_UNSAFE_NAME.search(n) for n in losers):
            continue
        renames += [(n, f"$translatehdl$alias${len(renames) + i}")
                    for i, n in enumerate(losers)]
    return renames


_GENBLK = re.compile(r"genblk\d+")


def _strip_plan(name: str) -> tuple[str, list[tuple[str, str]]]:
    """Name with Yosys's else-if wrapper scopes removed, and one (src, dst) per level.

    A `genblk<N>` component is a wrapper when the next component is a named
    scope (not another `genblk<N>`, and not the wire itself). `src` is the
    scope prefix as Yosys named it, `dst` the same scope with every wrapper up
    to that level removed:
    `genblk1.gen_b.genblk1.gen_y.r` -> `gen_b.gen_y.r`, levels
    (`genblk1.gen_b`, `gen_b`) and (`genblk1.gen_b.genblk1.gen_y`, `gen_b.gen_y`).
    `genblk1.r` and the outer `genblk1` of `genblk1.genblk1.g2.r` (a real
    unnamed scope) stay.
    """
    parts = name.split(".")
    kept: list[str] = []
    levels: list[tuple[str, str]] = []
    for k, p in enumerate(parts):
        nxt_is_scope = k + 1 < len(parts) - 1
        if _GENBLK.fullmatch(p) and nxt_is_scope and not _GENBLK.fullmatch(parts[k + 1]):
            levels.append((".".join(parts[:k + 2]), ".".join(kept + [parts[k + 1]])))
            continue
        kept.append(p)
    return ".".join(kept), levels


def _scope_renames(wires: list[str], other: list[str],
                   ports: set[str] = frozenset()) -> list[tuple[str, str]]:
    """Renames that drop Yosys's else-if wrapper scopes (see the module docstring).

    A top-level port is never renamed: it cannot live in a generate scope, so a
    `genblk<N>.` in its name is part of an escaped identifier, and it is what
    `equiv_make` pairs the outputs by.

    A level `src -> dst` is applied only if all of these hold:
      * no other scope maps to the same `dst` (two scopes are never merged);
      * no wire of this side already is `dst` or lives under `dst.`;
      * the other side has names under `dst` and none under `src` (compared
        unescaped), i.e. the strip is what lets the two sides pair.
    A wire is renamed only if every level on its path is applied, and only if
    its new name is unique on this side.
    """
    plans = {w: _strip_plan(w) for w in sorted(set(wires))}
    srcs_of: dict[str, set[str]] = {}
    for _, levels in plans.values():
        for src, dst in levels:
            srcs_of.setdefault(dst, set()).add(src)
    if not srcs_of:
        return []
    orig = set(plans)
    other_u = [_unescaped(o) for o in other]

    def under(prefix: str, names) -> bool:
        return any(n == prefix or n.startswith(prefix + ".") for n in names)

    def seen_other(scope: str) -> bool:
        u = _unescaped(scope) + "_"
        return any(o.startswith(u) for o in other_u)

    ok = {(src, dst): (len(srcs_of[dst]) == 1 and not under(dst, orig)
                       and seen_other(dst) and not seen_other(src))
          for dst, srcs in srcs_of.items() for src in srcs}
    ren = {w: new for w, (new, levels) in plans.items()
           if levels and w not in ports and all(ok[lv] for lv in levels)
           and not _UNSAFE_NAME.search(w) and not _UNSAFE_NAME.search(new)}
    # A new name must not meet another new name or a wire left as it is.
    while True:
        final: dict[str, list[str]] = {}
        for w in orig:
            final.setdefault(ren.get(w, w), []).append(w)
        clash = {w for ws in final.values() if len(ws) > 1 for w in ws if w in ren}
        if not clash:
            break
        for w in clash:
            del ren[w]
    return sorted(ren.items())


def _select_names(path: Path, top: str) -> list[str]:
    # Public names from a `tee -o <path> select -list ...` file.
    return _select_names_text(path.read_text(encoding="utf-8"), top)


def _select_names_text(text: str, top: str) -> list[str]:
    out = []
    for line in text.splitlines():
        mod, _, name = line.strip().partition("/")
        # Private names start with `$`; `select -list` strips the `\` of
        # public ones.
        if mod == top and name and not name.startswith("$"):
            out.append(name)
    return out


def _port_dirs(inputs: list[str], outputs: list[str]) -> dict[str, str]:
    # Port name -> "i", "o" or "io".
    return {p: ("i" if p in inputs else "") + ("o" if p in outputs else "")
            for p in {*inputs, *outputs}}


def _list_names(root: Path, cmds: list[str], top: str, clock_model: str,
                tmp: Path, tag: str) -> tuple[list[str], dict[str, str]] | str:
    # The public wires of the normalized side and its ports (name ->
    # direction), or why yosys could not list them.
    files = [tmp / f"{tag}_{kind}.txt" for kind in ("wires", "inputs", "outputs")]
    # tmp is shared by every config of a run: never read a previous config's list.
    for f in files:
        f.unlink(missing_ok=True)
    cells = _write_cells(tmp)
    record = netlist_check.commands(tmp, tag, netlist_check.rtlil_path(tmp, tag).as_posix())
    script = "\n".join([*_normalize(cmds, top, clock_model, tuple(record), tuple([
                            *_proc_keeping_x(cells, lossy=("proc_rmdead", "proc_rom")),
                            *netlist_check.simplify_commands(tmp, tag)]),
                            tuple(source_check.commands(tmp, tag))),
                        *(f"tee -q -o {f.as_posix()} select -list {sel}"
                          for f, sel in zip(files, ("w:*", "i:*", "o:*"))),
                        *netlist_check.loop_commands(tmp, tag)]) + "\n"
    _, log = run_output([tool("yosys"), "-q", "-"], root,
                        input_text=scratch_script(script, root))
    if not all(f.exists() for f in files):
        return _error_tail(log)
    wires, inputs, outputs = (_select_names(f, top) for f in files)
    return wires, _port_dirs(inputs, outputs)


def _prepass_renames(own: tuple[list[str], set[str] | dict[str, str]] | None,
                     other: tuple[list[str], set[str] | dict[str, str]] | None
                     ) -> list[tuple[str, str]]:
    # Scope strips first, then collisions on the post-strip names. The rename
    # commands run in this order, so each one names the wire as it is then.
    if own is None:
        return []
    wires, ports = own
    strip = _scope_renames(wires, other[0] if other else [], ports)
    new = dict(strip)
    renames = strip + _collision_renames([new.get(w, w) for w in wires], ports)
    # Both rules already keep every port as it is; never let one be renamed.
    return [(old, n) for old, n in renames if old not in ports]


def _port_mismatch(gold: tuple[list[str], dict[str, str]],
                   gate: tuple[list[str], dict[str, str]]) -> str:
    # equiv_make pairs ports by their (unescaped) name, and a gate port with no
    # gold port of that name can pair with a gold internal wire instead. Refuse
    # unless the unescaped names are one-to-one on each side and both sides
    # have the same names with the same directions; "" when they match.
    sides = []
    for label, (_, ports) in (("golden", gold), ("candidate", gate)):
        by_name: dict[str, list[str]] = {}
        for p in ports:
            by_name.setdefault(_unescaped(p), []).append(p)
        clash = sorted(sorted(ns) for ns in by_name.values() if len(ns) > 1)
        if clash:
            return f"{label} ports collide after unescaping: {clash}"
        sides.append({_unescaped(p): d for p, d in ports.items()})
    gp, cp = sides
    if gp == cp:
        return ""
    if gp.keys() != cp.keys():
        return (f"port names differ after unescaping: golden only "
                f"{sorted(gp.keys() - cp.keys())}, candidate only {sorted(cp.keys() - gp.keys())}")
    return "port directions differ: " + ", ".join(
        f"{p} (golden {gp[p]}, candidate {cp[p]})" for p in sorted(gp) if gp[p] != cp[p])


def _case_renames(own: dict[str, str], other: dict[str, str]) -> list[tuple[str, str]]:
    """How to name the ports of a VHDL side, for which `Clk` is `clk`, as the other side does."""
    names, wanted = {_unescaped(p): p for p in own}, {_unescaped(p): p for p in other}
    out = []
    for name in sorted(names.keys() - wanted.keys()):
        alike = [[n for n in side if n.lower() == name.lower()] for side in (names, wanted)]
        if [len(a) for a in alike] == [1, 1]:
            out.append((names[name], wanted[alike[1][0]]))
    return out


def _after(wires: list[str], renames: list[tuple[str, str]]) -> list[str]:
    """What these wires are called after the renames, which run in their order."""
    now = {w: w for w in wires}
    for old, new in renames:
        for w in [w for w, name in now.items() if name == old]:
            now[w] = new
    return list(now.values())


def _renamed(names: tuple[list[str], dict[str, str]], renames: list[tuple[str, str]]) -> dict[str, str]:
    """The public names of a side after these renames, without the ports, by what they unescape to."""
    return {_unescaped(new): new for w, new in zip(names[0], _after(names[0], renames), strict=True)
            if w not in names[1] and not new.startswith("$")}


def _inner_case_renames(own: dict[str, str], other: dict[str, str]) -> list[tuple[str, str]]:
    """The same as _case_renames for what is inside: GHDL writes `Cnt` as `cnt`. A pair by name
    is only a hint for the proof, which has to show it."""
    return [(old, new) for old, new in _case_renames({n: "" for n in own.values()}, {n: "" for n in other.values()})
            if not _UNSAFE_NAME.search(old + new)]


_OWN_SUFFIX = "_translatehdl"


def _suffix_renames(names: tuple[list[str], dict[str, str]], renames: list[tuple[str, str]],
                    stems: set[str]) -> list[tuple[str, str]]:
    """Renames for `x_gold` and `x_gate` beside an `x` (in `stems`, the names of both sides):
    equiv_make gives these names to the two sides of `x`, and stops if there are such already.
    They depend on the name alone, so a name that both sides have stays the same on both."""
    return [(name, _unescaped(name) + _OWN_SUFFIX) for name in sorted(set(_after(names[0], renames)))
            if not name.startswith("$") and not _UNSAFE_NAME.search(name)
            and re.sub(r"_(?:gold|gate)$", "", _unescaped(name)) in stems - {_unescaped(name)}]


def _side_prep(cmds: list[str], top: str, name: str, clock_model: str,
               renames: list[tuple[str, str]] | None = None, opt: str = "opt -full",
               proc: tuple[str, ...] = ("proc",)) -> list[str]:
    # Read one side and normalize it for SAT-based equivalence:
    #   memory_map       -> turn ROM/RAM ($mem) into logic the solver can reason about
    #   clk2fflogic      -> clocks/async resets become plain inputs on one global
    #                       step, so clock-domain and edge assignment is compared
    #   async2sync       -> (clock_model: global) async resets made synchronous;
    #                       every flop then steps together and clocks are ignored
    #   renames          -> from _prepass_renames: drop Yosys's else-if wrapper
    #                       scopes, then demote collision losers so no two
    #                       wires unescape to the same name
    #   rename -unescape -> `gen.mem` (Verilog front end) and `gen_mem` (GHDL)
    #                       become the same name, so equiv_make pairs that state
    # All transforms are applied identically to gold and gate, so the comparison
    # stays faithful; each is a no-op when its feature is absent.
    demote = ([f"cd {top}", *(f"rename {old} {new}" for old, new in renames), "cd .."]
              if renames else [])
    return [
        *_normalize(cmds, top, clock_model, proc=proc), *demote,
        # equiv_make calls them `x_gold` and `x_gate`: an instance `clk_gate` would meet `clk`.
        "rename -hide c:*", "rename -unescape", opt,
        f"rename {top} {name}", f"design -stash {name}",
    ]


def _combine() -> list[str]:
    return [
        "design -reset",
        "design -copy-from gold -as gold gold",
        "design -copy-from gate -as gate gate",
    ]


# Every verdict is read from a file that holds only the output of the command
# that decides it (`tee -q -o`), never from the whole log: a source file name
# or an elaboration-time $display can print any text there.
_LOGS = ("loops", "induct", "status", "gold_i", "gold_o", "gate_i", "gate_o")
# `opt -full` gives an x whatever value makes the logic smallest, even with
# -keepdc (it includes -mux_undef).
_KEEP_X = "opt -fine -keepdc"


# Where several names on one side are one signal, equiv_make lets whatever reads
# one of them on the other side read another one's $equiv. Nothing may then read
# the first $equiv, and `clean` would drop it with the only check of that name.
# One whose candidate side (B) is no signal, but a constant or undriven, may go.
_MAKE = ("equiv_make gold gate equiv", "hierarchy -top equiv", "setattr -set keep 1 t:$equiv",
         "opt_clean", "setattr -unset keep t:$equiv t:$equiv w:* %co1:+[B] %i %d", "clean -purge")


def _tee(path: Path, cmd: str) -> str:
    return f"tee -q -o {path.as_posix()} {cmd}"


def _yosys_equiv_script(gold_cmds: list[str], gate_cmds: list[str], gold_top: str,
                        gate_top: str, induct_depth: int, clock_model: str,
                        gold_renames: list | None, gate_renames: list | None,
                        logs: dict[str, Path], base_miter: Path) -> str:
    return "\n".join([
        *_side_prep(gold_cmds, gold_top, "gold", clock_model, gold_renames),
        *_side_prep(gate_cmds, gate_top, "gate", clock_model, gate_renames),
        *_combine(),
        # The ports equiv_make will pair, as they really are after every rename.
        *(_tee(logs[f"{m}_{d}"], f"select -list {m}/{d}:*")
          for m in ("gold", "gate") for d in ("i", "o")),
        *_MAKE,
        "opt -full",
        # equiv_struct merges structurally-equivalent points; it is what lets
        # induction close designs whose state is encoded differently (e.g. a VHDL
        # enum FSM vs Verilog binary localparams) by relating the re-encoded state.
        "equiv_struct",
        "design -save base",
        # `check` does not look through a $equiv.
        "chtype -set $_OR_ t:$equiv", _tee(logs["loops"], "check"), "design -load base",
        "equiv_simple",
        _tee(logs["induct"], f"equiv_induct -seq {induct_depth}"),
        _tee(logs["status"], "equiv_status"),
        # Base case (checked by _base_script). equiv_induct only proves the
        # sides cannot diverge once every $equiv point has agreed for k steps;
        # it never looks at the initial state. Save a miter over the same
        # $equiv cells the induction used (saved before any was proven).
        "design -load base",
        *_point_miter(base_miter),
    ]) + "\n"


def _point_miter(path: Path) -> list[str]:
    # Every flop is zero-initialised by now (zinit -all in _normalize; run
    # again in case opt left any): equiv_miter drops init attributes, and
    # -set-init-zero restores exactly those values.
    return ["zinit -all", "equiv_miter -assert -undef basemiter equiv",
            "hierarchy -top basemiter", "flatten", "opt_clean",
            f"write_rtlil {path.as_posix()}"]


# Seconds for a search that knows x, which is far slower than one that does not.
# A limit on the process: YoWASP ignores `sat -timeout`.
_X_TIMEOUT = 60
# For a search without x, if `formal.search_timeout_s` does not say. With many memories it may
# never end.
_SEARCH_TIMEOUT = 600
# Solver steps to try when the full depth takes too long.
_X_DEPTH = 20


# With a loop, the solver may find no value for it at all, which proves anything.
_NO_LOOP = "scc -expect 0"
_LOOP_RE = re.compile(r"^ERROR: Found \d+ SCCs but expected 0", re.MULTILINE)


def _apart_script(sides: list[str], steps: int, logs: dict[str, Path]) -> str:
    """Prove, by an induction from the initial state, that every name both sides have is
    equal. It knows no x, as equiv_induct, but no $equiv cell ties the sides."""
    return "\n".join([
        *sides, *_combine(), "expose -shared gold gate",
        "miter -equiv -make_assert -flatten gold gate miter", "hierarchy -top miter", "opt -full",
        _tee(logs["apart_loops"], "check"),
        _tee(logs["apart"], f"sat -tempinduct -maxsteps {steps} -prove-asserts -set-init-zero miter"),
    ]) + "\n"


def _no_new_x_script(preps: list[str], steps: int, log: Path) -> str:
    """Prove that the candidate is x only where the golden is.

    equiv_induct knows no x, and the base case only covers its few steps. This
    is an induction of its own that knows it, over every name both sides have.
    The sides stay apart: with the $equiv cells of equiv_make, what reads such
    a name reads one value for both, which hides that only the golden is x.
    """
    return "\n".join([
        *preps, *_combine(), "expose -shared gold gate",
        "miter -equiv -ignore_gold_x -make_assert -flatten gold gate miter",
        "hierarchy -top miter", _KEEP_X, _NO_LOOP,
        _tee(log, f"sat -tempinduct -maxsteps {steps} -prove-asserts "
                  "-enable_undef -set-def-inputs -set-init-zero miter"),
    ]) + "\n"


def _never_x_script(cmds: list[str], top: str, clock_model: str, outputs: bool, steps: int,
                    cells: Path, log: Path, choices: str = _CHOICES) -> str:
    """Prove that no register is ever x, and either no output (`outputs`) or no
    condition and no index of a write. The netlist of this side then does what
    it does in simulation.

    With `outputs`, whatever a condition that is x decides counts as x: what is
    still known does not depend on it, such as a condition in a branch that is
    not taken. `===` would make that x a 0, so it is taken as `==` here.
    """
    choose = "__x_choose" if outputs else "__known_choose"
    file = cells.as_posix()
    # A latch that is not open keeps its value, whatever an x would have done.
    # `memory_memx` tells an x address by a `!==`, so this makes it an x too.
    proc = _proc_keeping_x(cells, [], [
        "chtype -set __known_latch t:$dlatch", f"techmap -map {file} t:__known_latch",
        f"chtype -set {choose} {choices}", "chtype -set __bmux t:$bmux",
        *([] if outputs else ["chtype -set __known_shift t:$shift",
                              "chtype -set __known_demux t:$demux"]),
    ], ("proc_rmdead",)) + ["opt_expr -keepdc", "memory_memx"]      # its `case` never sees an x
    return "\n".join([
        *_normalize(cmds, top, clock_model, proc=tuple(proc)),
        "chtype -set $eq t:$eqx", "chtype -set $ne t:$nex",
        # The front end makes registers that nothing reads, which may well be x,
        # and marks them `keep`. opt_clean finds them only once no cell is of a
        # type it does not know.
        f"techmap -map {file}", "setattr -unset keep w:*", "opt_clean",
        *(["iopadmap -outpad __known_out I:O -widthparam WIDTH"] if outputs else []),
        "chtype -set __known_ff t:$ff", f"techmap -map {file}", _KEEP_X, _NO_LOOP,
        _tee(log, f"sat -tempinduct -maxsteps {steps} -prove-asserts "
                  f"-enable_undef -set-def-inputs -set-init-zero {top}"),
    ]) + "\n"


def _base_script(base_miter: Path, depth: int, log: Path) -> str:
    # Every $equiv point agrees for `depth` steps from the initial state.
    return "\n".join([
        f"read_rtlil {base_miter.as_posix()}",
        _tee(log, f"sat -prove-asserts -seq {depth} -set-init-zero -enable_undef "
                  "-set-def-inputs basemiter"),
    ]) + "\n"


_INDUCT_STEP_RE = re.compile(r"^\s*Proving induction step (\d+)\.", re.MULTILINE)
_INDUCT_DONE_RE = re.compile(
    r"^\s*Proof for induction step holds\. Entire workset of \d+ cells proven!\s*$",
    re.MULTILINE)
_INDUCT_NONE_RE = re.compile(r"^No selected unproven \$equiv cells found in ", re.MULTILINE)


def _induct_steps(text: str | None, induct_depth: int) -> int:
    """Time steps equiv_induct assumed agreeing (Yosys 0.63 equiv_induct.cc).

    Closing at step k means steps 1..k were assumed equal and k+1 proven. The
    per-cell fallback after a failed last step assumes all `induct_depth`
    steps, and anything unrecognised is taken as that too. With no unproven
    cell left for it (equiv_simple proved them all, one step) it is 1.
    """
    if text is None:
        return induct_depth
    done = _INDUCT_DONE_RE.search(text)
    if done:
        steps = [int(m.group(1)) for m in _INDUCT_STEP_RE.finditer(text, 0, done.start())]
        return steps[-1] if steps else induct_depth
    if _INDUCT_NONE_RE.search(text) and not _INDUCT_STEP_RE.search(text):
        return 1
    return induct_depth


def _bounded_miter_script(preps: list[str], depth: int, log: Path, with_x: bool = False,
                          values_only: Path | None = None) -> str:
    # Bounded equivalence: prove no input sequence makes the designs differ within
    # `depth` cycles of reset. Not a full proof, but it tells "proof limitation"
    # (induction can't close, but no divergence exists) apart from a real bug
    # (a concrete counterexample trace). -show-inputs/-show-public expose the
    # per-cycle stimulus + the `trigger` wire so a counterexample is parseable.
    # `with_x`: an x in the candidate alone is a difference, one in the golden none.
    # `values_only` (the cells for it): neither is one, only 0 against 1.
    before = ["chtype -set __eqx t:$eqx"] if values_only else []
    after = ["chtype -set __same_or_x t:$eqx", "chtype -set $eqx t:__eqx",
             f"techmap -map {values_only.as_posix()} t:__same_or_x"] if values_only else []
    return "\n".join([
        *preps, *_combine(), *before,
        f"miter -equiv{' -ignore_gold_x' if with_x else ''} -make_assert -flatten gold gate miter",
        *after, "hierarchy -top miter",
        *([_KEEP_X, _NO_LOOP] if with_x else ["opt -full"]),
        _tee(log, f"sat -seq {depth} -prove-asserts -show-inputs -show-public"
                  + (" -enable_undef -set-def-inputs" if with_x else "")),
    ]) + "\n"


# Default depth for the automatic counterexample probe when the manifest does
# not set formal.bounded_depth. Small + fast; long enough to catch shallow bugs.
# Solver steps, not clock cycles: under clk2fflogic one clock edge is two steps.
_CE_PROBE_DEPTH = 40


def _steps_note(steps: int, clock_model: str) -> str:
    # Under clk2fflogic each clock edge is a low step plus a high step.
    if clock_model == "clk2fflogic":
        return f"= {steps // 2} clock edges under clk2fflogic"
    return f"= {steps} cycles of the single global clock"


def _extract_ce(out: str) -> dict | None:
    """Extract a counterexample trace from `sat -prove-asserts` output, or None.

    Yosys prints a per-cycle table (cycle, escaped-name, ..., value) followed by
    "SAT proof finished - model found: FAIL!" when a divergence exists. We
    locate the first cycle where the miter's `\\trigger` wire is 1 and return
    the input (`\\in_*`) stimulus up to and including that cycle. `only_x`: no
    output bit differs in value; the candidate is just x where the golden is not.
    """
    if "model found" not in out or "FAIL" not in out:
        return None
    cycles: dict[int, dict[str, str]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].isdigit() and parts[1].startswith("\\"):
            cyc = int(parts[0])
            sig = parts[1].lstrip("\\")
            val = parts[-1]
            cycles.setdefault(cyc, {})[sig] = val
    if not cycles:
        return None
    div = next((c for c in sorted(cycles) if cycles[c].get("trigger") == "1"), None)
    if div is None:
        return None
    trace = []
    for c in sorted(cycles):
        if c > div:
            break
        inputs = {k: v for k, v in cycles[c].items() if k.startswith("in_")}
        trace.append((c, inputs))
    at = cycles[div]
    pairs = [(v, at[f"gate_{k[5:]}"]) for k, v in at.items()
             if k.startswith("gold_") and f"gate_{k[5:]}" in at]
    differ = any({a, b} == {"0", "1"} for gold, gate in pairs for a, b in zip(gold, gate, strict=False))
    return {"cycle": div, "trace": trace,
            "only_x": not differ and any("x" in gate for _, gate in pairs)}


def _format_ce(ce: dict) -> str:
    # Compact one-line summary: per-input vector across cycles 1..div.
    by_sig: dict[str, list[str]] = {}
    for _, inputs in ce["trace"]:
        for k, v in inputs.items():
            by_sig.setdefault(k, []).append(v)
    cols = ", ".join(f"{k}=[{','.join(vs)}]" for k, vs in sorted(by_sig.items()))
    return f"counterexample at cycle {ce['cycle']}: {cols}"


def _error_tail(out: str) -> str:
    # The last ERROR line, else the last few non-blank lines (a crash or trap
    # may print no ERROR line at all).
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    err = next((ln for ln in reversed(lines) if "ERROR" in ln), None)
    return err or (" | ".join(lines[-3:]) if lines else "no output")


# Verdict lines, matched as whole lines of a `tee -o` file (see _LOGS).
_STATUS_RE = re.compile(r"^\s*Of those cells (\d+) are proven and (\d+) are unproven\.\s*$", re.MULTILINE)
_PROVEN_RE = re.compile(r"^\s*Equivalence successfully proven!\s*$", re.MULTILINE)
_INDUCT_OK_RE = re.compile(r"^\s*Induction step proven: SUCCESS!\s*$", re.MULTILINE)
_SAT_OK_RE = re.compile(r"^\s*SAT proof finished - no model found: SUCCESS!\s*$", re.MULTILINE)
_SAT_FAIL_RE = re.compile(r"^\s*SAT proof finished - model found: FAIL!\s*$", re.MULTILINE)


_STOPPED = "stopped after"


def _run_logged(root: Path, script: str, logs: dict[str, Path],
                timeout: float | None = None) -> tuple[str, dict[str, str | None]]:
    # Run one yosys script; return its whole log (for error messages only) and
    # the text of each `tee -o` file, None for one the run never reached.
    for f in logs.values():
        f.unlink(missing_ok=True)
    try:
        _, log = run_output([tool("yosys"), "-"], root,
                            input_text=scratch_script(script, root), timeout=timeout)
    except subprocess.TimeoutExpired:
        return f"{_STOPPED} {timeout:g} s", dict.fromkeys(logs)
    return log, {k: f.read_text(encoding="utf-8") if f.exists() else None
                 for k, f in logs.items()}


def _final_port_mismatch(got: dict[str, str | None]) -> str | None:
    # The ports equiv_make actually paired, after every rename: "" when gold
    # and gate have the same names with the same directions, None when the
    # run stopped before they were listed.
    if any(got[k] is None for k in ("gold_i", "gold_o", "gate_i", "gate_o")):
        return None
    gold, gate = (_port_dirs(_select_names_text(got[f"{m}_i"], m),
                             _select_names_text(got[f"{m}_o"], m))
                  for m in ("gold", "gate"))
    if gold == gate:
        return ""
    return (f"ports do not correspond after renaming: golden {sorted(gold.items())}, "
            f"candidate {sorted(gate.items())}")


def _prove_yosys(root: Path, man: dict, gold_top: str, gate_top: str,
                 gparams: dict, cparams: dict, tmp: Path,
                 wrapper: str | None, induct_depth: int,
                 bounded_depth: int, clock_model: str, search_timeout: float = _SEARCH_TIMEOUT,
                 view: View = View(), module: str = "") -> tuple[str, str, dict[str, str]]:
    """(status, detail, side -> why its netlist was not simulated next to its source)"""
    gold = _read_cmds(root, man["golden"], gold_top, gparams, tmp, wrapper, "gold", view)
    gate = _read_cmds(root, man["candidate"], gate_top, cparams, tmp, None, "gate", view)
    # Same scope and collision rules on both sides (see the module docstring).
    gold_names = _list_names(root, gold, gold_top, clock_model, tmp, "gold")
    gate_names = _list_names(root, gate, gate_top, clock_model, tmp, "gate")
    for side, names in (("golden", gold_names), ("candidate", gate_names)):
        if isinstance(names, str):
            return SKIP, f"L2 could not run: yosys could not build the {side}: {names}", {}
    for side, tag in (("candidate", "gate"), ("golden", "gold")):
        first = tag == "gold"
        top, own, other = (gold_top, gold_names, gate_names) if first else (gate_top, gate_names, gold_names)
        if str(man[side]["language"]).lower() != "vhdl" or not (named := _case_renames(own[1], other[1])):
            continue
        cmds = [*(gold if first else gate), f"cd {top}", *(f"rename {old} {new}" for old, new in named), "cd .."]
        names = _list_names(root, cmds, top, clock_model, tmp, tag)
        if isinstance(names, str):
            return SKIP, f"L2 could not run: yosys could not rename the ports of the {side}: {names}", {}
        if first:
            gold, gold_names = cmds, names
        else:
            gate, gate_names = cmds, names
    if _same_source(root, man, wrapper, tmp, gate_top, gold_top, gparams, cparams, clock_model, view, module):
        raise ValueError(f"'{gate_top}' of the candidate comes from the same lines of the same files as "
                         "the golden, so it would be compared with itself (set `candidate_top` to the "
                         "module of the translation)")
    if why := _hidden_by_wrapper(root, man, gold_top, gate_top, tmp, wrapper, module):
        raise ValueError(why)
    mismatch = _port_mismatch(gold_names, gate_names)
    if mismatch:
        return FAIL, mismatch, {}
    if not wrapper and (why := _against_port_map(man, gold_top, gate_top, gold_names[1])):
        raise ValueError(why)
    # equiv_make treats an inout as an output and leaves its external drive
    # undriven (x), so a side that reads the pin is never checked.
    inouts = sorted(_unescaped(p) for p, d in gold_names[1].items() if d == "io")
    if inouts:
        return SKIP, f"L2 does not model inout ports ({', '.join(inouts)}); not proven", {}
    checked = {side: netlist_check.problems(
                   tmp, tag, top, _vhdl_names(root, man[side], wrapper if side == "golden" else None))
               for side, tag, top in
               (("golden", "gold", gold_top), ("candidate", "gate", gate_top))}
    for side, (why, _) in checked.items():
        if why:
            return SKIP, f"L2 cannot model the {side}: {why} (see rules/proof_discipline.md)", {}
    simulated = _simulated(root, man, wrapper, tmp, view,
                           {"golden": (gold_top, gparams), "candidate": (gate_top, cparams)})
    for side, (differs, _) in simulated.items():
        if differs:
            return SKIP, (f"L2 cannot use the netlist of the {side}, which does not do what its "
                          f"source does: {differs} (see rules/proof_discipline.md)"), {}
    # A name the golden never drives says nothing, and a candidate that drives
    # it is not wrong. If anything reads it, no verdict stands (see problems).
    gold_ren = _prepass_renames(gold_names, gate_names)
    new = dict(gold_ren)
    gold_ren += [(new.get(name, name), f"$translatehdl$undriven${i}") for i, name in enumerate(
        netlist_check.undriven(tmp, "gold", gold_top))
        if name in gold_names[0] and name not in gold_names[1]
        and not new.get(name, "").startswith("$") and not _UNSAFE_NAME.search(new.get(name, name))]
    gate_ren = _prepass_renames(gate_names, gold_names)
    vhdl = [str(man[side]["language"]).lower() == "vhdl" for side in ("golden", "candidate")]
    if vhdl[0] != vhdl[1]:
        own, other = _renamed(gold_names, gold_ren), _renamed(gate_names, gate_ren)
        if vhdl[0]:
            gold_ren += _inner_case_renames(own, other)
        else:
            gate_ren += _inner_case_renames(other, own)
    stems = {_unescaped(new) for names, ren in ((gold_names, gold_ren), (gate_names, gate_ren))
             for new in _after(names[0], ren) if not new.startswith("$")}
    status, detail = _equivalence(root, gold, gate, gold_top, gate_top, tmp, induct_depth,
                                  bounded_depth, clock_model, gold_ren, gate_ren,
                                  _suffix_renames(gold_names, gold_ren, stems),
                                  _suffix_renames(gate_names, gate_ren, stems),
                                  _unknowns(root, man["golden"], gold_top, tmp, "gold"),
                                  _unknowns(root, man["candidate"], gate_top, tmp, "gate"),
                                  _any_source(root, man, wrapper, languages.uses_casex), search_timeout)
    if status in (PASS, BOUNDED):
        for side, (_, why) in checked.items():
            if why:
                # Such a net is x, which agrees with anything it is compared to.
                return SKIP, (f"no difference found, but not proven: {side} has {why} "
                              "(see rules/proof_discipline.md)"), {}
    if status not in (PASS, BOUNDED, FAIL):
        return status, detail, {}
    # For a FAIL too: a wrong netlist may differ from a right one.
    return status, detail, {side: why for side, (_, why) in simulated.items() if why}


def _map_of(man: dict, gold_top: str, gate_top: str) -> dict[str, str] | None:
    """`interface.port_map`, if these are the modules that it is about."""
    given = (man.get("interface") or {}).get("port_map")
    if not given or str(man["golden"]["top"]) != gold_top or str(man["candidate"]["top"]) != gate_top:
        return None
    return {str(g): str(c) for g, c in given.items()}


def _is_vhdl(man: dict, side: str) -> bool:
    return str(man[side]["language"]).lower() == "vhdl"


def _hidden_by_wrapper(root: Path, man: dict, gold_top: str, gate_top: str, tmp: Path,
                       wrapper: str | None, module: str) -> str:
    """What the wrapper keeps this proof from seeing (see wrapper_check); "" if nothing."""
    inner = str(man["golden"].get("top", gold_top))
    if not wrapper and gold_top in (module, inner):
        return ""
    text = netlist_check.apart_path(tmp, "gold").read_text(encoding="utf-8", errors="replace")
    return wrapper_check.problem(text, gold_top, [module, inner], _map_of(man, inner, gate_top),
                                 _is_vhdl(man, "golden") or _is_vhdl(man, "candidate"), sure=bool(wrapper))


def _against_port_map(man: dict, gold_top: str, gate_top: str, ports: dict[str, str]) -> str:
    """Why `interface.port_map` says something else than this proof, which pairs ports by
    their names; "" if it does not."""
    vhdl = _is_vhdl(man, "golden") or _is_vhdl(man, "candidate")

    def same(name: str) -> str:
        return wrapper_check.plain(name).lower() if vhdl else wrapper_check.plain(name)

    have_ports = {same(p) for p in ports}
    for g, c in (_map_of(man, gold_top, gate_top) or {}).items():
        if same(g) != same(c) and same(g) in have_ports:
            return (f"interface.port_map says that '{g}' of the golden is '{c}' of the candidate, but both have a "
                    f"port '{g}', and this layer compares ports of one name (set a `wrapper` that connects them as "
                    "the map says, or correct the map)")
    return ""


def _vhdl_names(root: Path, side: dict, wrapper: str | None) -> frozenset[str] | None:
    if side["language"].lower() != "vhdl":
        return None
    return languages.vhdl_net_names(root, resolve_sources(root, side["sources"])
                                    + (resolve_sources(root, [wrapper]) if wrapper else []))


_WIRE_AT = re.compile(r'(?m)^  attribute \\src "([^"\n]*)"\n(?:  attribute .*\n)*  wire (?:.* )?\\\S+$')
_VHDL_AT = re.compile(r'\bsrc="([^"\n]*)"|/\*# (.*?:\d+:\d+) \*/')


def _places(root: Path, man: dict, wrapper: str | None, tmp: Path, gate_top: str, gold_top: str) -> bool:
    """Whether everything in the candidate is at a place that the golden reads too."""
    seen = []
    # The readers of two languages do not put a name at the same column.
    exact = str(man["golden"]["language"]).lower() == str(man["candidate"]["language"]).lower()
    for side, tag, top in (("golden", "gold", gold_top), ("candidate", "gate", gate_top)):
        sources = [(Path(root) / s).resolve() for s in resolve_sources(root, man[side]["sources"])
                   + (resolve_sources(root, [wrapper]) if wrapper and side == "golden" else [])]
        if _is_vhdl(man, side):
            # Yosys knows the ports only by their place in GHDL's netlist.
            text = languages.vhdl_netlist_text(tmp / tag, top)
            found = ["".join(m) for m in _VHDL_AT.findall(text)]
            found = [re.sub(r":(\d+):(\d+)$", r":\1.\2", place) for place in found]
            if side == "golden" or not found:       # `y <= a;` has no place there
                found += [f"{s.as_posix()}:{name.lower()}" for name in re.findall(r"(?m)^module (\w+)", text)
                          for s in sources if re.search(rf"(?im)^[^\n-]*\bentity\s+{name}\s+is\b",
                                                        s.read_text(encoding="utf-8", errors="replace"))]
        else:
            text = netlist_check.rtlil_path(tmp, tag).read_text(encoding="utf-8", errors="replace")
            found = [place for src in _WIRE_AT.findall(text) for place in src.split("|")]
        places = set()
        for name, _, at in (place.rpartition(":") for place in found):
            file = (Path(root) / name).resolve()
            if tmp.resolve() in file.parents:       # a copy with start values (vhdl_starts)
                copied = [s for s in sources if s.name == re.sub(r"^starts_\d+_", "", file.name)]
                file = copied[0] if len(copied) == 1 else Path(tag) / file.name
            places.add((file, at.partition("-")[0] if exact else at.partition(".")[0]))
        seen.append(places)
    return bool(seen[1]) and seen[1] <= seen[0]


def _logic(path: Path) -> Counter:
    """The lines of a netlist, without what differs from one run to the next."""
    text = path.read_text(encoding="utf-8", errors="replace")
    known = rtlil.names(text)
    text = re.sub(r"\$(?:pub|priv)@\d+", lambda m: known.get(m[0], "$"), rtlil.uncomment(text))
    # A name such as `$view_1/gate/m.v:8$not$1_Y` says where the file is.
    text = re.sub(r"\$[^\s$]*:[\d.|-]+(?=\$)", "$", text[max(0, text.find("\nmodule ")):])
    lines = re.sub(r"\$\d+", "$", text).splitlines()
    # The PRIORITY of a start value in a memory counts on from one file to the next.
    return Counter(line for line in lines if not re.match(r"\s*(?:attribute |parameter \\PRIORITY )", line))


def _reads(root: Path, spec: dict, source: str) -> set[Path]:
    """This source and what it includes."""
    if str(spec["language"]).lower() == "vhdl":
        return {(Path(root) / source).resolve()}
    return languages.included_files(root, source, spec.get("include_dirs"))


def _same_source(root: Path, man: dict, wrapper: str | None, tmp: Path, gate_top: str, gold_top: str,
                 gparams: dict, cparams: dict, clock_model: str, view: View, module: str) -> bool:
    """Whether the candidate is the golden's own module, and no translation of it: it stands
    where the golden does, and what both sides read gives all of it. Sides that share a file may
    still have a package, a header or an architecture of their own, if the manifest names this
    module for the candidate. If it does not, the name of the translation is missing."""
    if not _places(root, man, wrapper, tmp, gate_top, gold_top):
        return False
    vhdl = _is_vhdl(man, "golden")
    if not wrapper_check.has_module(netlist_check.apart_path(tmp, "gold").read_text(
            encoding="utf-8", errors="replace"), gate_top, vhdl):
        return False
    if str(man["candidate"]["top"]) != gate_top and not any(
            m.get("name") == module and "candidate_top" in m for m in man["formal"]["modules"]):
        return True
    one, two = man["golden"], man["candidate"]
    theirs = {file for s in [*one["sources"], *([wrapper] if wrapper else [])] for file in _reads(root, one, s)}
    dirs = {(Path(root) / d).resolve() for d in one.get("include_dirs") or []}
    # Of a file of its own, the candidate still shares what that includes.
    shared = {**two, "sources": list(dict.fromkeys(
        s for source in two["sources"] for s in ([source] if (Path(root) / source).resolve() in theirs else
                                                 sorted(f.as_posix() for f in _reads(root, two, source) & theirs))))}
    if "include_dirs" in two:
        shared["include_dirs"] = [d for d in two["include_dirs"] or [] if (Path(root) / d).resolve() in dirs]
        if not shared["include_dirs"]:
            del shared["include_dirs"]
    if not shared["sources"]:
        return False
    work = tmp / "shared"
    work.mkdir(exist_ok=True)
    try:
        # A wrapper sets the parameters of the golden itself.
        cmds = _read_cmds(root, shared, gate_top, cparams if wrapper else gparams, work, None, "gate", view)
        if isinstance(_list_names(root, cmds, gate_top, clock_model, work, "gate"), str):
            return False
    except (ToolMissing, RuntimeError, ValueError, TypeError, subprocess.CalledProcessError):
        return False                    # the candidate needs what only it has, as an architecture
    return _logic(netlist_check.rtlil_path(work, "gate")) == _logic(netlist_check.rtlil_path(tmp, "gate"))


def _simulated(root: Path, man: dict, wrapper: str | None, tmp: Path, view: View,
               tops: dict[str, tuple[str, dict]]) -> dict[str, tuple[str, str]]:
    """What source_check finds for each side."""
    sides = []
    for side, (top, params) in tops.items():
        spec = man[side]
        extra = resolve_sources(root, [wrapper]) if wrapper and side == "golden" else []
        sides.append(source_check.Side(
            spec["language"].lower(), top, resolve_sources(root, spec["sources"]) + extra,
            languages.side_std(spec), resolve_include_dirs(root, spec), params, view.synthesis, view.yosys,
            view.simulator))
    with ThreadPoolExecutor(2) as pool:
        return dict(zip(tops, pool.map(
            lambda side, tag: source_check.check(root, side, tmp, tag), sides, ("gold", "gate")),
            strict=True))


@dataclass(frozen=True)
class _Unknowns:
    """What an x in one side is.

    `x`: some value may be one. `simulates`: simulation can see it. `unset`:
    VHDL that writes none has one, so nothing sets some signal or variable.
    """
    x: bool
    simulates: bool = True
    unset: bool = False
    vhdl: bool = False

    @property
    def choices(self) -> str:
        return _VHDL_CHOICES if self.vhdl else _CHOICES


def _unknowns(root: Path, side: dict, top: str, tmp: Path, tag: str) -> _Unknowns:
    x = netlist_check.makes_x(tmp, tag, top)
    if not x or side.get("language", "vhdl").lower() != "vhdl":
        return _Unknowns(x)
    written = languages.vhdl_writes_x(root, resolve_sources(root, side.get("sources", [])))
    unset = not written and languages.vhdl_leaves_unset(tmp / tag, top)
    return _Unknowns(x, written or unset, unset, True)


def _equivalence(root: Path, gold: list[str], gate: list[str], gold_top: str, gate_top: str,
                 tmp: Path, induct_depth: int, bounded_depth: int, clock_model: str,
                 gold_ren: list, gate_ren: list, gold_own: list, gate_own: list,
                 gold_is: _Unknowns, gate_is: _Unknowns, casex: bool = False,
                 search_timeout: float = _SEARCH_TIMEOUT) -> tuple[str, str]:
    """`gold_own`, `gate_own`: more renames, for equiv_make only. `casex`: a side uses it."""
    gold_x, gate_x = gold_is.x, gate_is.x
    cells = _write_cells(tmp)

    def preps(with_x: bool, as_simulated: bool = True, loops: bool = False) -> list[str]:
        """`loops`: a signal that a full `case` always sets keeps its value where
        the selector is x, which may be a loop. Drop that where it cannot be."""
        opt = _KEEP_X if with_x else "opt -full"
        gold_proc, gate_proc = (
            tuple(_choices_as_simulated(
                cells, side.choices, ("proc_rmdead",) if loops and conditions_known(golden) else ()))
            if with_x and as_simulated else ("proc",)
            for golden, side in ((True, gold_is), (False, gate_is)))
        return [*_side_prep(gold, gold_top, "gold", clock_model, gold_ren, opt, gold_proc),
                *_side_prep(gate, gate_top, "gate", clock_model, gate_ren, opt, gate_proc)]

    @cache
    def never(golden: bool, outputs: bool) -> bool:
        cmds, top, side = (gold, gold_top, gold_is) if golden else (gate, gate_top, gate_is)
        said, _ = sat("known", lambda log: _never_x_script(
            cmds, top, clock_model, outputs, 2, cells, log, side.choices), _X_TIMEOUT)
        return bool(_INDUCT_OK_RE.search(said))

    def settled(golden: bool) -> bool:
        """Whether no condition of a side is ever x in simulation."""
        side = gold_is if golden else gate_is
        return not (side.x and side.simulates) or never(golden, True) or never(golden, False)

    def conditions_known(golden: bool) -> bool:
        """As `settled`, but for the netlist: also of a language without x."""
        return (not (gold_is if golden else gate_is).x
                or never(golden, True) or never(golden, False))

    def x_is_modelled() -> bool:
        """Whether the proofs that know x treat every condition as simulation
        does. An x in a `casex` matches anything there, not nothing. And VHDL
        compares 'U' and 'X' as values of their own, which no netlist does."""
        return all(settled(golden) for golden, side in ((True, gold_is), (False, gate_is))
                   if casex or side.vhdl)

    def x_is_harmless(steps: int) -> bool:
        """Whether every x is proven to be one in simulation too, and the
        candidate to have none of its own."""
        if settled(True) and (not gate_x or never(False, True)):
            return True
        if not x_is_modelled():
            return False
        said, _ = sat_loop_free("x", lambda loops, log: _no_new_x_script(
            preps(True, loops=loops), steps, log), _X_TIMEOUT)
        return bool(_INDUCT_OK_RE.search(said))

    def sat(name: str, script_for, timeout: float | None = None) -> tuple[str, str]:
        """(what the solver said, the whole log)"""
        file = {name: tmp / f"l2_{name}.txt"}
        full, said = _run_logged(root, script_for(file[name]), file, timeout)
        return said[name] or "", full

    def sat_loop_free(name: str, script_for, timeout: float | None) -> tuple[str, str]:
        said, full = sat(name, lambda log: script_for(False, log), timeout)
        if _LOOP_RE.search(full):
            said, full = sat(name, lambda log: script_for(True, log), timeout)
        return said, full

    def search(depth: int, with_x: bool, as_simulated: bool = True, limit: float = _X_TIMEOUT) -> tuple[str, str]:
        return sat_loop_free("bounded", lambda loops, log: _bounded_miter_script(
            preps(with_x, as_simulated, loops), depth, log, with_x,
            None if as_simulated else cells),
            limit)

    def bounded(what: str, with_x: bool, passed: str | None = None) -> tuple[str, str]:
        """Look for a difference at the outputs. Without one: `passed`, or
        BOUNDED if the manifest asks for a depth."""
        if with_x and (gold_x or gate_x) and not x_is_modelled():
            return SKIP, f"{what}; " + (
                "a `casex` may see an x, which matches anything in simulation but not in the "
                "netlist (use `case` or `casez`)" if casex else
                "a condition of the VHDL may see a value that is neither '0' nor '1' (one that is "
                "written, or that of a signal or variable nothing sets), which its netlist does "
                "not compare as simulation does")
        depth = bounded_depth if bounded_depth > 0 else _CE_PROBE_DEPTH
        # Without a depth in the manifest this only looks for a counterexample.
        limit = search_timeout if bounded_depth > 0 else min(search_timeout, _X_TIMEOUT)
        out, full = search(depth, False, limit=limit)
        if full.startswith(_STOPPED):
            tried, late = depth, f"a search of {depth} solver steps was stopped after {limit:g} s"
            for depth in (d for d in (20, 10, 5) if d < tried):
                out, full = search(depth, False, limit=min(search_timeout, _X_TIMEOUT))
                if not full.startswith(_STOPPED):
                    break
            else:
                return SKIP, (f"{what}; {late}, and shorter ones too: neither proven nor refuted "
                              "(see `formal.search_timeout_s`)")
            what += f"; {late}"
            if _SAT_OK_RE.search(out) and not (with_x and (gate_x or gold_x)):
                return SKIP, (f"{what}, and one of {depth} found no difference: neither proven nor refuted (set a "
                              "smaller `formal.bounded_depth`, or a larger `formal.search_timeout_s`)")
            late = True
        else:
            late = False
        differ, note = bool(_SAT_FAIL_RE.search(out)), ""
        # Without x a golden x gets a value of its own on each side, so that
        # search finds too much; and it sees neither an x of the candidate nor
        # what an x of the golden decides.
        if with_x and (differ or ((gate_x or gold_x) and _SAT_OK_RE.search(out))):
            for steps in sorted({depth, min(depth, _X_DEPTH)}, reverse=True):
                out, full = search(steps, True)
                if _SAT_FAIL_RE.search(out) or _SAT_OK_RE.search(out):
                    break
            if differ and steps < depth and _SAT_OK_RE.search(out):
                return SKIP, (f"{what}; they differ within {depth} solver steps, perhaps only "
                              "where the golden is x, which took too long to tell")
            if steps < depth:
                note = f"; the candidate is x only where the golden is for {steps} of them"
        if _SAT_FAIL_RE.search(out):
            ce = _extract_ce(out)
            unsettled = ce and ce["only_x"] and gold_x
            if with_x and gold_x and gate_x and not unsettled:
                # Where both can be x, the two front ends may build logic that
                # passes an x on differently, while simulation agrees. An x that
                # takes the `else` then makes that a different value.
                out, _ = search(steps, True, as_simulated=False)
                unsettled = not _SAT_FAIL_RE.search(out)
                ce = ce if unsettled else _extract_ce(out)
            if unsettled and not (ce and ce["only_x"]):
                return SKIP, (f"{what}; the sides may differ after an x, which only simulation can "
                              f"settle{': ' + _format_ce(ce) if ce else ''}")
            if unsettled:
                return SKIP, (f"{what}; the candidate may be x where the golden is not, which only "
                              f"simulation can settle: {_format_ce(ce)}")
            if ce and ce["only_x"]:
                what += "; the candidate becomes x"
            # A divergence whose trace does not parse is still a FAIL.
            return FAIL, f"{what}; " + (_format_ce(ce) if ce else
                                        "bounded miter found a counterexample")
        if not _SAT_OK_RE.search(out):
            return SKIP, f"{what}; bounded check could not run — {_error_tail(full)}"
        if passed is not None:
            return SKIP, passed
        if late:
            return SKIP, f"{what}, and one of {depth} found no difference: neither proven nor refuted"
        if bounded_depth > 0:
            return BOUNDED, (f"{what}, but bounded-equivalent for {depth} solver steps from reset "
                             f"({_steps_note(depth, clock_model)}; no counterexample){note}; "
                             "full proof needs a stronger engine")
        return SKIP, (f"{what}, and no counterexample within {depth} solver steps: neither proven "
                      "nor refuted. Set formal.bounded_depth to claim BOUNDED.")

    def final(status: str, detail: str) -> tuple[str, str]:
        for name, golden, side in (("golden", True, gold_is), ("candidate", False, gate_is)):
            if status in (PASS, BOUNDED) and side.unset and not never(golden, True):
                return SKIP, (f"no difference found, but not proven: a signal or variable of the "
                              f"{name} that nothing sets may reach an output "
                              "(see rules/proof_discipline.md)")
        return status, detail

    def proven(how: str, steps: int) -> tuple[str, str]:
        """The verdict of a proof that knows no x, which took this many steps."""
        if not (gate_x or gold_x):
            return final(PASS, how)
        if x_is_harmless(steps):
            return final(PASS, f"{how}; the candidate is x only where the golden is")
        what = "equal as long as neither side is x, which is not proven"
        return final(*bounded(what, True, None if bounded_depth > 0 else
                             f"{what}. Set formal.bounded_depth to claim BOUNDED."))

    logs = {k: tmp / f"l2_{k}.txt" for k in _LOGS}
    base_miter = tmp / "l2_basemiter.il"
    base_miter.unlink(missing_ok=True)
    script = _yosys_equiv_script(gold, gate, gold_top, gate_top, induct_depth, clock_model,
                                 gold_ren + gold_own, gate_ren + gate_own, logs, base_miter)
    # Decide on OUTPUT, not exit code: some yosys builds (yowasp) do not
    # propagate a non-zero exit on assert failure.
    log, got = _run_logged(root, script, logs)
    ports = _final_port_mismatch(got)
    if ports:
        return FAIL, ports
    status = got["status"]
    m = _STATUS_RE.search(status) if status is not None and ports is not None else None
    if not m:
        # No equiv_status verdict at all: yosys stopped (ERROR, assert, crash)
        # before the proof ran. That is no evidence either way, never a
        # divergence: SKIP, which the orchestrator reports as INCOMPLETE and
        # --strict refuses.
        return SKIP, f"L2 could not run: yosys stopped before equiv_status — {_error_tail(log)}"
    n = int(m.group(2))
    loops = netlist_check.has_loop(got["loops"] or "")
    if loops is None:
        return SKIP, f"L2 could not run: no check for loops between the sides — {_error_tail(log)}"
    if n == 0 and loops:
        # equiv_make lets the logic of both sides read its $equiv cells. Where an output and a
        # register are one net, `y = ~s` may so read the $equiv of y itself. No value fits that,
        # so the solver finds no difference either.
        sides = [*_side_prep(gold, gold_top, "gold", clock_model, gold_ren + gold_own),
                 *_side_prep(gate, gate_top, "gate", clock_model, gate_ren + gate_own)]
        apart = {k: tmp / f"l2_{k}.txt" for k in ("apart_loops", "apart")}
        _, said = _run_logged(root, _apart_script(sides, induct_depth + 1, apart), apart, _X_TIMEOUT)
        if (netlist_check.has_loop(said["apart_loops"] or "") is not False
                or not _INDUCT_OK_RE.search(said["apart"] or "")):
            return final(*bounded("the cells that Yosys ties the two sides with form a loop, so that "
                                  "proof does not count, and one without them did not close",
                                  gold_x or gate_x))
        return proven("induction over every name that both sides have, from the initial state: "
                      "equivalence successfully proven", induct_depth + 1)
    if n == 0 and _PROVEN_RE.search(status):
        if not base_miter.exists():
            return SKIP, f"L2 base check could not run: no miter — {_error_tail(log)}"
        # Agreement for every step the induction assumed, plus the one it proved.
        depth = _induct_steps(got["induct"], induct_depth) + 1
        base, full = sat("base", lambda log: _base_script(base_miter, depth, log))
        if _SAT_FAIL_RE.search(base):
            # Perhaps only at a point inside, which no output shows.
            return final(*bounded("induction closed, but the sides disagree inside within "
                                 f"{depth} solver steps of the initial state "
                                 f"({_steps_note(depth, clock_model)}): initial values "
                                 "differ, or uninitialised state is not reset the same way", True))
        if not _SAT_OK_RE.search(base):
            return SKIP, f"L2 base check could not run — {_error_tail(full)}"
        return proven("equiv_induct + equiv_status: equivalence successfully proven; "
                      f"base case holds for {depth} steps from the initial state", max(depth, induct_depth))
    if n == 0:
        return SKIP, f"L2: equiv_status reported no unproven cells but no proof — {_error_tail(status)}"

    # Induction did not close. Always run a bounded miter to either dig out a
    # concrete counterexample (real bug, actionable) or attest bounded equivalence
    # up to a depth (proof limitation, BOUNDED). Probe depth defaults to a small
    # value when the manifest does not set bounded_depth, so the verdict carries
    # actionable info without extra configuration.
    # Without x, each side gets a value of its own for a division by zero, and
    # the difference between the two would be reported.
    return final(*bounded(f"{n} unproven $equiv cell(s)", gold_x or gate_x))


def _any_source(root: Path, man: dict, wrapper: str | None, has) -> bool:
    """Whether `has` holds for the Verilog or SystemVerilog sources of a side."""
    return any(has(root, [*resolve_sources(root, man[side]["sources"]),
                          *(resolve_sources(root, [wrapper]) if wrapper else [])],
                   resolve_include_dirs(root, man[side]))
               for side in ("golden", "candidate") if man[side].get("language", "vhdl").lower() != "vhdl")


def _prove_views(root: Path, man: dict, gold_top: str, gate_top: str, gparams: dict,
                 cparams: dict, tmp: Path, wrapper: str | None, *depths, module: str = "") -> tuple[str, str, dict[str, str]]:
    """Prove the design as Yosys reads it and, if its sources ask for YOSYS, SYNTHESIS or the
    name of a simulator, also as other synthesis tools and as simulation do. The worst verdict
    counts."""
    asked = [name for name in ("SYNTHESIS", "YOSYS", *languages.SIMULATORS)
             if _any_source(root, man, wrapper, partial(languages.asks_for, name))]
    views = [View()]
    if "YOSYS" in asked:
        views.append(View(yosys=False))
    if "SYNTHESIS" in asked:
        views.append(View(synthesis=False, yosys="YOSYS" not in asked))
    views += [View(synthesis="SYNTHESIS" not in asked, yosys="YOSYS" not in asked, simulator=name)
              for name in languages.SIMULATORS if name in asked]
    found = []
    for view in views:
        # A folder of its own: nothing the other run left may be read.
        work = Path(tempfile.mkdtemp(prefix="view_", dir=tmp))
        status, detail, unchecked = _or_why_not(lambda view=view, work=work: _prove_yosys(
            root, man, gold_top, gate_top, gparams, cparams, work, wrapper, *depths, view=view, module=module))
        if view.simulator and (why := re.match(f"{COULD_NOT_RUN}|L2 could not run: ", detail)):
            # Such code may call what only that simulator has.
            status, detail = SKIP, f"what only {view.simulator} reads is not compared: {detail[why.end():]}"
        if len(views) > 1:
            detail = (COULD_NOT_RUN if detail.startswith(COULD_NOT_RUN) else "") \
                + f"{view.text(asked)}: {detail.removeprefix(COULD_NOT_RUN)}"
        found.append((status, detail, unchecked))
    # A difference comes before a run that could not tell.
    status, detail, unchecked = min(found, key=lambda f: (
        (FAIL, SKIP, BOUNDED, PASS).index(f[0]), f[1].startswith(COULD_NOT_RUN)))
    if status in (PASS, BOUNDED):       # then the netlists of each view count
        unchecked = {}
        for view, (_, _, sides) in zip(views, found, strict=True):
            where = f"{view.text(asked)}, " if len(views) > 1 else ""
            for side, why in sides.items():
                unchecked.setdefault(side, where + why)
    return status, detail, unchecked


def _or_why_not(run: Callable[[], tuple[str, str, dict[str, str]]]) -> tuple[str, str, dict[str, str]]:
    """What this proof says. One that cannot run must not hide what the others found."""
    try:
        return run()
    except ToolMissing as exc:
        return SKIP, str(exc), {}
    except RecursionError:
        return SKIP, "the design is nested too deeply for this tool", {}
    except Exception as exc:  # noqa: BLE001 - whatever stops it is an error, not a pass
        said = str(exc) if isinstance(exc, (RuntimeError, ValueError, subprocess.CalledProcessError)) \
            else f"{type(exc).__name__}: {exc}"
        return FAIL, f"{COULD_NOT_RUN}{said}", {}


def _yosys_has_unescape(root: Path) -> bool:
    _, out = run_output([tool("yosys"), "-h", "rename"], root)
    return "-unescape" in out


def prove(manifest_path: str) -> LayerResult:
    man = load_manifest(manifest_path)
    root = manifest_root(manifest_path)
    res = LayerResult("L2 formal", N_A)

    spec = man.get("formal")
    if not spec or not spec.get("enabled", True):
        # N_A, NOT pass. This layer IS the proof; returning PASS for a proof
        # that was switched off would report "equivalent" for a design nothing
        # ever checked. N_A carries no evidence, so the orchestrator cannot
        # fold it into a passing verdict. (SKIP means "a tool was missing or could not run";
        # N_A means "you configured this layer not to run" - both honest,
        # neither a pass.)
        res.detail = "no formal section - layer not configured (no evidence either way)"
        return res

    engine = spec.get("engine", "yosys")
    induct_depth = int(spec.get("induct_depth", 20))
    bounded_depth = int(spec.get("bounded_depth", 0))
    search_timeout = float(spec.get("search_timeout_s", _SEARCH_TIMEOUT))
    clock_model = str(spec.get("clock_model", "clk2fflogic")).lower()
    if clock_model not in CLOCK_MODELS:
        res.status = FAIL
        res.detail = (f"formal.clock_model must be one of {', '.join(CLOCK_MODELS)}, "
                      f"got {clock_model!r}")
        return res
    # Tool availability up front so we SKIP cleanly rather than half-run.
    missing = [] if have("yosys") else ["yosys"]
    for side in ("golden", "candidate"):
        for t in languages.get(man[side]["language"]).missing_tools(root):
            if t not in missing:
                missing.append(t)
    if missing:
        raise ToolMissing(missing)
    if engine == "yosys" and not _yosys_has_unescape(root):
        # Without it, generate-scope state silently stays unpaired. Refuse to
        # run (SKIP -> INCOMPLETE) rather than prove a weaker statement.
        raise ToolMissing(["yosys with `rename -unescape`"])

    with tempfile.TemporaryDirectory(prefix=".formal_", dir=root) as tmpname:
        tmp = Path(tmpname)
        for mod in spec["modules"]:
            name = mod["name"]
            gold_top = mod.get("golden_top", name)
            gate_top = mod.get("candidate_top", name)
            wrapper = mod.get("wrapper")
            # Symmetric param_sets (same on both sides) or per-side configs
            # (e.g. VHDL generic `reset_time` vs Verilog param `RESET_TIME`).
            try:
                configs = formal_configs(mod, man)
            except (ValueError, TypeError, AttributeError) as exc:
                res.add(name, FAIL, f"{COULD_NOT_RUN}{exc}")
                continue
            for gparams, cparams in configs:
                merged = {**gparams, **cparams}
                tag = name + ("[" + ",".join(f"{k}={v}" for k, v in merged.items()) + "]"
                              if merged else "")
                unchecked: dict[str, str] = {}
                if engine == "eqy":
                    # Never verified: it elaborated both sides with the golden
                    # params and had no base case (BUG-046). No evidence.
                    status, detail = SKIP, ("engine eqy is disabled until verified "
                                            "(BUG-046); use engine: yosys")
                else:
                    status, detail, unchecked = _or_why_not(lambda: _prove_views(
                        root, man, gold_top, gate_top, gparams, cparams, tmp, wrapper,
                        induct_depth, bounded_depth, clock_model, search_timeout, module=name))
                if clock_model == "global":
                    detail += " [clock model: global - clock-domain/edge NOT checked]"
                for side, why in unchecked.items():
                    detail += f"; the {side}'s netlist was not simulated next to its source: {why}"
                    if status in (PASS, BOUNDED):
                        res.unchecked.append(Unchecked(tag, side, why))
                res.add(tag, status, detail)

    res.status = res.rollup()
    res.detail = (f"engine={engine}, clock_model={clock_model}, "
                  f"{len(res.items)} module/config proofs")
    return res


if __name__ == "__main__":
    cli_main(prove)
