# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Find what a proof on a flattened netlist would silently get wrong.

* A cell that is still an instance: its outputs have no driver, so whatever it
  does is never compared.
* A combinational loop: the solver may find no value for it at all, and from a
  contradiction everything can be proven.
* Several drivers on one net, or a `z`: the solver knows only 0, 1 and x.
* A net that is used but not driven: it is x, and x agrees with everything.

The first three leave no verdict to trust. The last one can only hide a
difference, so a counterexample still counts.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

# After `hierarchy -top`, before `flatten`, which leaves a module (or an
# instance) with this attribute as it is.
FLATTEN_ALL = ("setattr -mod -unset keep_hierarchy =*", "setattr -unset keep_hierarchy =*/c:*")

_LOOP = re.compile(r"(?m)^Warning: found logic loop in module ")
_DRIVERS = re.compile(r"(?m)^Warning: multiple conflicting drivers for \S+?\.(\S+)")
_UNDRIVEN = re.compile(r"(?m)^Warning: Wire \S+?\.(\S+(?: \[\d+\])?) is used but has no driver\.")
_DONE = re.compile(r"(?m)^Found and reported \d+ problems")
_Z = re.compile(r"(?<![\w\\$.])\d+'[01xzm-]*z")


def _files(tmp: Path, tag: str) -> dict[str, Path]:
    return {k: tmp / f"{tag}_netlist_{k}" for k in ("stat", "check", "used", "rtlil")}


def commands(tmp: Path, tag: str, rtlil: str) -> list[str]:
    """Yosys commands that record the current design; they leave it unchanged.

    `rtlil` is the path Yosys can write the netlist to.
    """
    f = _files(tmp, tag)
    for path in f.values():
        path.unlink(missing_ok=True)
    return ["design -push-copy",
            f"tee -q -o {f['stat'].as_posix()} stat -json",
            f"tee -q -o {f['check'].as_posix()} check",
            "opt_clean -purge",     # a floating net only dead logic reads is harmless
            f"tee -q -o {f['used'].as_posix()} check",
            f"write_rtlil {rtlil}",
            "design -pop"]


def rtlil_path(tmp: Path, tag: str) -> Path:
    return _files(tmp, tag)["rtlil"]


def _some(names) -> str:
    names = sorted({n.lstrip("\\") for n in names})
    return ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")


def problems(tmp: Path, tag: str, top: str) -> tuple[str, str]:
    """(why no verdict can be trusted, why only a counterexample can); "" if fine."""
    f = _files(tmp, tag)
    try:
        text = {k: p.read_text(encoding="utf-8", errors="replace") for k, p in f.items()}
        mods = json.loads(text["stat"])["modules"]
        cells = next(m for n, m in mods.items() if n.lstrip("\\") == top)["num_cells_by_type"]
    except (OSError, ValueError, KeyError, StopIteration) as exc:
        return f"the netlist could not be checked ({type(exc).__name__}: {exc})", ""
    if not (_DONE.search(text["check"]) and _DONE.search(text["used"])):
        return "yosys could not check the netlist", ""
    left = [c for c in cells if not c.startswith("$") or c.startswith("$paramod")]
    if left:
        return f"no logic to compare for submodule {_some(left)}", ""
    if _LOOP.search(text["check"]):
        return "combinational loop (through logic, a latch or an async reset)", ""
    nets = _DRIVERS.findall(text["check"])
    if nets:
        return f"several drivers on {_some(nets)}", ""
    if "$tribuf" in cells or any(_Z.search(ln) for ln in text["rtlil"].splitlines()
                                 if not ln.lstrip().startswith(("attribute ", "#"))):
        return "tri-state (`z`) logic", ""
    nets = _UNDRIVEN.findall(text["used"])
    return "", f"no driver for {_some(nets)}" if nets else ""
