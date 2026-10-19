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
* ``eqy``: emit an ``.eqy`` config and run YosysHQ's eqy, which partitions large
  modules for scalable SEC. Use for big modules where induction is slow.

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
flop with none starts at 0 on both sides (FPGA power-up). A base-case
counterexample is a FAIL, and no SAT verdict is a SKIP, never a PASS.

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
golden side, or switch that module to the ``eqy`` engine with a ``[match]``
section. translateHDL deliberately favors faithful, name-preserving translation
precisely so this layer stays push-button.
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

import languages
from _common import (
    BOUNDED,
    FAIL,
    N_A,
    PASS,
    SKIP,
    LayerResult,
    ToolMissing,
    cli_main,
    have,
    load_manifest,
    manifest_root,
    resolve_sources,
    run_capture,
    run_output,
    tool,
)


def _read_cmds(root: Path, side: dict, top: str, params: dict, tmp: Path,
               wrapper: str | None) -> list[str]:
    lang = languages.get(side["language"])
    sources = resolve_sources(root, side["sources"])
    if wrapper:
        # Append, not prepend: a VHDL wrapper depends on the entities/packages
        # before it, and GHDL analyzes in order.
        sources = sources + resolve_sources(root, [wrapper])
    std = str(side.get("std", "08" if side["language"] == "vhdl" else "2001"))
    return lang.yosys_read(root, top, sources, params=params, std=std, workdir=tmp)


CLOCK_MODELS = ("clk2fflogic", "global")


def _normalize(cmds: list[str], top: str, clock_model: str) -> list[str]:
    # Everything _side_prep does before renaming. Shared with the name pre-pass
    # so the names it lists are exactly the ones `rename -unescape` will see.
    clocks = "clk2fflogic" if clock_model == "clk2fflogic" else "async2sync"
    return ["design -reset", *cmds, f"hierarchy -top {top}",
            "proc", "flatten", "memory_map", clocks]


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


def _list_names(root: Path, cmds: list[str], top: str, clock_model: str,
                tmp: Path, tag: str) -> tuple[list[str], set[str]] | None:
    # The public wires and ports of the normalized side, or None on any
    # failure (the main script then reports it).
    wf, pf = tmp / f"{tag}_wires.txt", tmp / f"{tag}_ports.txt"
    # tmp is shared by every config of a run: never read a previous config's list.
    wf.unlink(missing_ok=True)
    pf.unlink(missing_ok=True)
    script = "\n".join([*_normalize(cmds, top, clock_model),
                        f"tee -q -o {wf.as_posix()} select -list w:*",
                        f"tee -q -o {pf.as_posix()} select -list x:*"]) + "\n"
    run_output([tool("yosys"), "-q", "-"], root, input_text=script)
    if not (wf.exists() and pf.exists()):
        return None

    def names(path: Path) -> list[str]:
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            mod, _, name = line.strip().partition("/")
            # Private names start with `$`; `select -list` strips the `\` of
            # public ones.
            if mod == top and name and not name.startswith("$"):
                out.append(name)
        return out

    return names(wf), set(names(pf))


def _prepass_renames(own: tuple[list[str], set[str]] | None,
                     other: tuple[list[str], set[str]] | None) -> list[tuple[str, str]]:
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


def _port_mismatch(gold: tuple[list[str], set[str]],
                   gate: tuple[list[str], set[str]]) -> str:
    # equiv_make pairs ports by their (unescaped) name, and a gate port with no
    # gold port of that name can pair with a gold internal wire instead. Refuse
    # unless both sides have the same port names; "" when they match.
    gp, cp = ({_unescaped(p) for p in side[1]} for side in (gold, gate))
    if gp == cp:
        return ""
    return (f"port names differ after unescaping: golden only {sorted(gp - cp)}, "
            f"candidate only {sorted(cp - gp)}")


def _side_prep(cmds: list[str], top: str, name: str, clock_model: str,
               renames: list[tuple[str, str]] | None = None) -> list[str]:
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
        *_normalize(cmds, top, clock_model), *demote, "rename -unescape", "opt -full",
        f"rename {top} {name}", f"design -stash {name}",
    ]


def _combine() -> list[str]:
    return [
        "design -reset",
        "design -copy-from gold -as gold gold",
        "design -copy-from gate -as gate gate",
    ]


# Logged between the induction and the base check, so a verdict line is only
# ever read from the stage that printed it.
_BASE_MARK = "TRANSLATEHDL_BASE_CHECK"


def _yosys_equiv_script(gold_cmds: list[str], gate_cmds: list[str], gold_top: str,
                        gate_top: str, induct_depth: int, clock_model: str,
                        gold_renames: list | None = None,
                        gate_renames: list | None = None) -> str:
    return "\n".join([
        *_side_prep(gold_cmds, gold_top, "gold", clock_model, gold_renames),
        *_side_prep(gate_cmds, gate_top, "gate", clock_model, gate_renames),
        *_combine(),
        "equiv_make gold gate equiv",
        "hierarchy -top equiv",
        "clean -purge",
        "opt -full",
        # equiv_struct merges structurally-equivalent points; it is what lets
        # induction close designs whose state is encoded differently (e.g. a VHDL
        # enum FSM vs Verilog binary localparams) by relating the re-encoded state.
        "equiv_struct",
        "design -save base",
        "equiv_simple",
        f"equiv_induct -seq {induct_depth}",
        "equiv_status",
        # Base case. equiv_induct only proves the sides cannot diverge once
        # every $equiv point has agreed for -seq steps; it never looks at the
        # initial state. Check that agreement from the initial values, on the
        # same $equiv cells the induction used (saved before any was proven).
        # equiv_miter drops init attributes, so zinit first turns every
        # declared initial value into an inverter around a zero-initialised
        # flop; -set-init-zero then restores exactly those values. A flop with
        # no initial value starts at 0 on both sides (FPGA power-up).
        f"log {_BASE_MARK}",
        "design -load base",
        "zinit -all",
        "equiv_miter -assert -undef basemiter equiv",
        "hierarchy -top basemiter",
        "flatten",
        "opt_clean",
        f"sat -prove-asserts -seq {induct_depth + 1} -set-init-zero -enable_undef "
        "-set-def-inputs basemiter",
    ]) + "\n"


def _bounded_miter_script(gold_cmds: list[str], gate_cmds: list[str], gold_top: str,
                          gate_top: str, depth: int, clock_model: str,
                          gold_renames: list | None = None,
                          gate_renames: list | None = None) -> str:
    # Bounded equivalence: prove no input sequence makes the designs differ within
    # `depth` cycles of reset. Not a full proof, but it tells "proof limitation"
    # (induction can't close, but no divergence exists) apart from a real bug
    # (a concrete counterexample trace). -show-inputs/-show-public expose the
    # per-cycle stimulus + the `trigger` wire so a counterexample is parseable.
    return "\n".join([
        *_side_prep(gold_cmds, gold_top, "gold", clock_model, gold_renames),
        *_side_prep(gate_cmds, gate_top, "gate", clock_model, gate_renames),
        *_combine(),
        "miter -equiv -make_assert -flatten gold gate miter",
        "hierarchy -top miter",
        "opt -full",
        f"sat -seq {depth} -prove-asserts -show-inputs -show-public",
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
    the input (`\\in_*`) stimulus up to and including that cycle.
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
    return {"cycle": div, "trace": trace}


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


def _prove_yosys(root: Path, man: dict, gold_top: str, gate_top: str,
                 gparams: dict, cparams: dict, tmp: Path,
                 wrapper: str | None, induct_depth: int,
                 bounded_depth: int, clock_model: str) -> tuple[str, str]:
    gold = _read_cmds(root, man["golden"], gold_top, gparams, tmp, wrapper)
    gate = _read_cmds(root, man["candidate"], gate_top, cparams, tmp, None)
    # Same scope and collision rules on both sides (see the module docstring).
    gold_names = _list_names(root, gold, gold_top, clock_model, tmp, "gold")
    gate_names = _list_names(root, gate, gate_top, clock_model, tmp, "gate")
    if gold_names is None or gate_names is None:
        return SKIP, "L2 could not run: yosys could not elaborate a side to list its names"
    mismatch = _port_mismatch(gold_names, gate_names)
    if mismatch:
        return FAIL, mismatch
    gold_ren = _prepass_renames(gold_names, gate_names)
    gate_ren = _prepass_renames(gate_names, gold_names)
    script = _yosys_equiv_script(gold, gate, gold_top, gate_top, induct_depth, clock_model,
                                 gold_ren, gate_ren)
    # Decide on OUTPUT, not exit code: equiv_status prints a definitive summary
    # and some yosys builds (yowasp) do not propagate a non-zero exit on assert
    # failure, so an exit-code-only check could mistake "not equivalent" for PASS.
    _, log = run_output([tool("yosys"), "-"], root, input_text=script)
    out, mark, base = log.partition(_BASE_MARK)
    if "Equivalence successfully proven" in out:
        if not mark:
            return SKIP, f"L2 could not run: yosys stopped before the base check — {_error_tail(log)}"
        if "SAT proof finished - no model found: SUCCESS" in base:
            return PASS, (f"equiv_induct + equiv_status: equivalence successfully proven; "
                          f"base case holds for {induct_depth + 1} steps from the initial state")
        if "model found: FAIL" in base:
            return FAIL, (f"induction closed, but the sides disagree at an $equiv point within "
                          f"{induct_depth + 1} solver steps of the initial state "
                          f"({_steps_note(induct_depth + 1, clock_model)}): initial values "
                          f"differ, or uninitialised state is not reset the same way")
        return SKIP, f"L2 base check could not run — {_error_tail(base)}"
    m = re.search(r"Found a total of (\d+) unproven", out) or re.search(r"(\d+) are unproven", out)
    if not m:
        # No equiv_status verdict at all: yosys stopped (ERROR, assert, crash)
        # before the proof ran. That is no evidence either way, never a
        # divergence: SKIP, which the orchestrator reports as INCOMPLETE and
        # --strict refuses.
        return SKIP, f"L2 could not run: yosys stopped before equiv_status — {_error_tail(out)}"
    n = m.group(1)

    # Induction did not close. Always run a bounded miter to either dig out a
    # concrete counterexample (real bug, actionable) or attest bounded equivalence
    # up to a depth (proof limitation, BOUNDED). Probe depth defaults to a small
    # value when the manifest does not set bounded_depth, so the verdict carries
    # actionable info without extra configuration.
    probe_depth = bounded_depth if bounded_depth > 0 else _CE_PROBE_DEPTH
    bscript = _bounded_miter_script(gold, gate, gold_top, gate_top, probe_depth, clock_model,
                                    gold_ren, gate_ren)
    _, bout = run_output([tool("yosys"), "-"], root, input_text=bscript)
    ce = _extract_ce(bout)
    if ce is not None:
        return FAIL, f"{n} unproven $equiv cell(s); {_format_ce(ce)}"
    if "no model found" in bout:
        if bounded_depth > 0:
            return BOUNDED, (f"{n} cell(s) not inductively closed, but bounded-equivalent "
                             f"for {bounded_depth} solver steps from reset "
                             f"({_steps_note(bounded_depth, clock_model)}; no counterexample); "
                             f"full proof needs a stronger engine")
        return FAIL, (f"{n} unproven $equiv cell(s); no shallow counterexample within "
                      f"{probe_depth} solver steps (likely a proof limitation, not a bug). "
                      f"Set formal.bounded_depth to claim BOUNDED.")
    if "model found" in bout and "FAIL" in bout:
        # The solver found a divergence but its trace did not parse: still a FAIL.
        return FAIL, f"{n} unproven $equiv cell(s); bounded miter found a counterexample"
    # The bounded miter never reached a SAT verdict: it could not run.
    return SKIP, (f"{n} unproven $equiv cell(s); bounded check could not run — "
                  f"{_error_tail(bout)}")


def _yosys_has_unescape(root: Path) -> bool:
    _, out = run_output([tool("yosys"), "-h", "rename"], root)
    return "-unescape" in out


def _prove_eqy(root: Path, man: dict, module: str, params: dict, tmp: Path) -> tuple[str, str]:
    if not have("eqy"):
        raise ToolMissing(["eqy"])
    # Minimal eqy config: gold/gate are yosys scripts produced via the registry.
    gold = "\n".join(_read_cmds(root, man["golden"], module, params, tmp, None))
    gate = "\n".join(_read_cmds(root, man["candidate"], module, params, tmp, None))
    cfg = tmp / f"{module}.eqy"
    cfg.write_text(
        f"[gold]\n{gold}\nprep -top {module}\n\n"
        f"[gate]\n{gate}\nprep -top {module}\n\n"
        f"[strategy simple]\nuse sby\ndepth 10\nengine smtbmc\n",
        encoding="utf-8",
    )
    try:
        out = run_capture([tool("eqy"), "-f", str(cfg)], root)
    except Exception as exc:  # noqa: BLE001
        return FAIL, f"eqy failed: {exc}"
    return (PASS, "eqy: equivalent") if "Equivalence successfully proven" in out \
        else (FAIL, "eqy: not proven")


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
    clock_model = str(spec.get("clock_model", "clk2fflogic")).lower()
    if clock_model not in CLOCK_MODELS:
        res.status = FAIL
        res.detail = (f"formal.clock_model must be one of {', '.join(CLOCK_MODELS)}, "
                      f"got {clock_model!r}")
        return res
    # Tool availability up front so we SKIP cleanly rather than half-run.
    needs = {"yosys"}
    if "vhdl" in (man["golden"]["language"].lower(), man["candidate"]["language"].lower()):
        needs.add("ghdl")
    if engine == "eqy":
        needs.add("eqy")
    missing = [t for t in needs if not have(t)]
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
            if mod.get("configs"):
                configs = [(c.get("golden", {}), c.get("candidate", {})) for c in mod["configs"]]
            else:
                configs = [(p, p) for p in (mod.get("param_sets") or [{}])]
            for gparams, cparams in configs:
                merged = {**gparams, **cparams}
                tag = name + ("[" + ",".join(f"{k}={v}" for k, v in merged.items()) + "]"
                              if merged else "")
                if engine == "eqy":
                    status, detail = _prove_eqy(root, man, name, gparams, tmp)
                else:
                    status, detail = _prove_yosys(root, man, gold_top, gate_top,
                                                  gparams, cparams, tmp, wrapper, induct_depth,
                                                  bounded_depth, clock_model)
                if clock_model == "global":
                    detail += " [clock model: global - clock-domain/edge NOT checked]"
                res.add(tag, status, detail)

    res.status = res.rollup()
    res.detail = (f"engine={engine}, clock_model={clock_model}, "
                  f"{len(res.items)} module/config proofs")
    return res


if __name__ == "__main__":
    cli_main(prove)
