# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Find what a proof on a flattened netlist would silently get wrong.

* A cell that is still an instance: its outputs have no driver, so whatever it
  does is never compared.
* Several drivers on one net, or a `z`: the solver knows only 0, 1 and x.
* A combinational loop: the solver may find no value for it at all, and from a
  contradiction everything can be proven.
* A register the clock model gets wrong, or a comparison with x (see
  sim_check).
* A net that is used but not driven: it is x, and x agrees with everything.

Only the last one leaves a verdict to trust: it can hide a difference, but a
counterexample still counts.

The netlist is recorded twice. Drivers and `z` must be seen before any
optimisation, which keeps one driver and drops the others. Loops must be seen
after the clock model, which opens those through a register.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import rtlil
import sim_check

# After `hierarchy -top`, before `flatten`, which leaves a module (or an
# instance) with this attribute as it is.
FLATTEN_ALL = ("setattr -mod -unset keep_hierarchy =*", "setattr -unset keep_hierarchy =*/c:*")

_WARNING = re.compile(r"(?m)^Warning: (.*)$")
_LOOP = re.compile(r"found logic loop in module ")
_DRIVERS = re.compile(r"multiple conflicting drivers for \S+?\.(\S+)")
_CONSTANT = re.compile(r"Drivers conflicting with a constant ")
_UNDRIVEN = re.compile(r"Wire \S+?\.(\S+(?: \[\d+\])?) is used but has no driver\.")
_DONE = re.compile(r"(?m)^Found and reported \d+ problems")
_Z = re.compile(r"(?<![\w\\$.])\d+'[01xzm-]*z")


def _files(tmp: Path, tag: str) -> dict[str, Path]:
    return {k: tmp / f"{tag}_netlist_{k}" for k in ("stat", "check", "used", "loops", "before", "rtlil", "apart")}


def commands(tmp: Path, tag: str, rtlil_file: str) -> list[str]:
    """Yosys commands that record the design as written; they leave it unchanged.

    Run them after `proc; flatten`, before anything optimises. `rtlil_file` is
    the path Yosys can write the netlist to.
    """
    f = _files(tmp, tag)
    for path in f.values():
        path.unlink(missing_ok=True)
    return ["design -push-copy",
            f"tee -q -o {f['stat'].as_posix()} stat -json",
            f"tee -q -o {f['check'].as_posix()} check",
            f"write_rtlil {rtlil_file}",
            # A floating net is harmless where only dead logic reads it, or an
            # enable tied to 0 masks it. No option here folds an x.
            "opt_expr", "opt_clean -purge",
            f"tee -q -o {f['used'].as_posix()} check",
            "design -pop"]


def simplify_commands(tmp: Path, tag: str) -> list[str]:
    """The `opt_expr -keepdc` that ends `proc`, after a record of the flat design
    without it: it removes a clock such as `clk & ~clk`. Run them after `proc -noopt`
    and before `flatten`, as `proc` does: over module borders it also removes loops."""
    return [f"write_rtlil {_files(tmp, tag)['apart'].as_posix()}",
            "design -push-copy", "flatten",
            f"write_rtlil {_files(tmp, tag)['before'].as_posix()}",
            "design -pop", "opt_expr -keepdc"]


def has_loop(log: str) -> bool | None:
    """Whether this output of `check` names a combinational loop; None if it is not complete."""
    return any(_LOOP.match(w) for w in _WARNING.findall(log)) if _DONE.search(log) else None


def loop_commands(tmp: Path, tag: str) -> list[str]:
    """Yosys commands that record the loops; run them after the clock model."""
    return [f"tee -q -o {_files(tmp, tag)['loops'].as_posix()} check"]


def apart_path(tmp: Path, tag: str) -> Path:
    """The netlist before it was made flat."""
    return _files(tmp, tag)["apart"]


def rtlil_path(tmp: Path, tag: str) -> Path:
    return _files(tmp, tag)["rtlil"]


def _some(names) -> str:
    names = sorted({"an unnamed net" if n.startswith("$") else n.lstrip("\\") for n in names})
    return ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")


def _two_constants(mod: rtlil.Module) -> list[str]:
    """Wires tied to two different constants, which `check` does not report."""
    parent: dict = {}

    def find(bit):
        while parent.get(bit, bit) != bit:
            bit = parent[bit]
        return bit

    value: dict = {}
    found = []
    for left, right in mod.connects:
        for pair in zip(mod.bits(left), mod.bits(right), strict=False):
            a, b = pair[::-1] if isinstance(pair[0], str) else pair
            if isinstance(a, str):
                continue
            root = find(a)
            if isinstance(b, str):
                have = b
            else:
                other = find(b)
                if other == root:
                    continue
                parent[other] = root
                have = value.pop(other, None)
            if have is not None and value.setdefault(root, have) != have:
                found.append(a[0])
    return found


def _top(text: str, top: str) -> tuple[rtlil.Module | None, dict[str, str]]:
    """The module of this name in an RTLIL text, and the names in that."""
    known = rtlil.names(text)
    return next((m for m in rtlil.modules(text)
                 if known.get(m.name, m.name).lstrip("\\") == top), None), known


def problems(tmp: Path, tag: str, top: str,
             vhdl: frozenset[str] | None = None) -> tuple[str, str]:
    """(why no verdict can be trusted, why only a counterexample can); "" if fine.
    `vhdl`: languages.vhdl_net_names of a VHDL side."""
    f = _files(tmp, tag)
    try:
        text = {k: p.read_text(encoding="utf-8", errors="replace") for k, p in f.items()}
        mods = json.loads(text["stat"])["modules"]
        cells = next(m for n, m in mods.items() if n.lstrip("\\") == top)["num_cells_by_type"]
        known = rtlil.names(text["rtlil"])
        netlist = {known.get(m.name, m.name).lstrip("\\"): m for m in rtlil.modules(text["rtlil"])}
        main = netlist[top]
    except (OSError, ValueError, KeyError, StopIteration) as exc:
        return f"the netlist could not be checked ({type(exc).__name__}: {exc})", ""
    if not all(_DONE.search(text[k]) for k in ("check", "used", "loops")):
        return "yosys could not check the netlist", ""
    # An instance without outputs (a monitor) has nothing to compare.
    left = [c for c in cells if (not c.startswith("$") or c.startswith("$paramod"))
            and (c.lstrip("\\") not in netlist
                 or set(netlist[c.lstrip("\\")].ports.values()) - {"input"})]
    if left:
        return f"no logic to compare for submodule {_some(left)}", ""
    warnings = _WARNING.findall(text["check"])
    nets = [n for w in warnings for n in _DRIVERS.findall(w)]
    if any(_CONSTANT.match(w) for w in warnings):
        nets.append("a net that is also tied to a constant")
    nets += [known.get(n, n) for n in _two_constants(main)]
    if nets:
        return f"several drivers on {_some(nets)}", ""
    if "$tribuf" in cells or any(_Z.search(ln) for ln in text["rtlil"].splitlines()
                                 if not ln.lstrip().startswith(("attribute ", "#"))):
        return "tri-state (`z`) logic", ""
    if has_loop(text["loops"]):
        return "combinational loop (through logic, a latch or an async reset)", ""
    why = sim_check.problem(main, known, _top(text["before"], top)[0], vhdl)
    if why:
        return why, ""
    # Anything else `check` says is a problem this module does not know.
    for w in warnings:
        if not (_LOOP.match(w) or _UNDRIVEN.match(w)):
            return f"yosys warns: {w}", ""
    nets = [n for w in _WARNING.findall(text["used"]) for n in _UNDRIVEN.findall(w)]
    return "", f"no driver for {_some(nets)}" if nets else ""


def top_module(tmp: Path, tag: str, top: str) -> tuple[rtlil.Module, dict[str, str]]:
    """The recorded netlist of a design that `problems` could read, and the names in it."""
    text = _files(tmp, tag)["rtlil"].read_text(encoding="utf-8", errors="replace")
    mod, known = _top(text, top)
    if mod is None:
        raise KeyError(top)
    return mod, known


def undriven(tmp: Path, tag: str, top: str) -> list[str]:
    """The names in this design that nothing drives, not even in part."""
    text = _files(tmp, tag)["rtlil"].read_text(encoding="utf-8", errors="replace")
    mod, known = _top(text, top)
    return sorted(known.get(w, w).lstrip("\\") for w in sim_check.undriven(mod)
                  if known.get(w, w).startswith("\\")) if mod else []


def makes_x(tmp: Path, tag: str, top: str) -> bool:
    """Whether some value in this design can be x other than by its inputs.

    Only for a design `problems` found nothing wrong with.
    """
    text = _files(tmp, tag)["rtlil"].read_text(encoding="utf-8", errors="replace")
    mod, _ = _top(text, top)
    return mod is not None and sim_check.makes_x(mod)
