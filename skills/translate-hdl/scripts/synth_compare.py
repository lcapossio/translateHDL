#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Layer 4 — synthesis resource sanity.

Generalized from spacewire_light's scripts/synth_resource_compare.py. This is
NOT an equivalence proof — Layer 2 is. It synthesizes both sides with Yosys and
compares cell/wire/memory counts per parameter set, flagging gross structural
divergence and documenting area parity. A delta beyond ``synth.tolerance_pct``
(default 5%) is reported as FAIL; otherwise PASS with the table.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

import languages
from _common import (
    COULD_NOT_RUN,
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
    resolve_include_dirs,
    resolve_sources,
    run_output,
    scratch_script,
    tool,
)


def _stats(root: Path, side: dict, params: dict, tmp: Path, tag: str) -> dict:
    lang = languages.get(side["language"])
    sources = resolve_sources(root, side["sources"])
    std = languages.side_std(side)
    read_cmds = lang.yosys_read(root, side["top"], sources, params=params, std=std, workdir=tmp,
                                include_dirs=resolve_include_dirs(root, side))
    stats_path = tmp / f"{tag}.json"
    bb_path = tmp / f"{tag}_blackbox.txt"
    # tmp is shared by every config: never read a previous config's stats.
    stats_path.unlink(missing_ok=True)
    bb_path.unlink(missing_ok=True)
    # flatten: count the whole design, not just the top's own cells (a
    # hierarchical golden vs a hierarchical candidate otherwise compares glue
    # logic, or whichever module stat happens to list first).
    # opt -full: implies opt_expr -mux_undef, which drops the undefined-arm
    # muxes Yosys' Verilog front end leaves behind inlined functions; without
    # it a function-heavy golden counts ~2x the cells of the same logic.
    # A port-only module is a blackbox to Yosys and stat leaves it out: list
    # the blackboxes so such a top counts as empty instead of missing.
    script = "\n".join([*read_cmds, f"tee -q -o {bb_path.as_posix()} select -list =A:blackbox",
                        "proc", "flatten", "memory", "opt -full",
                        f"tee -o {stats_path.as_posix()} stat -json"])
    # Decide on output, not exit code (yowasp-yosys may exit 0 on error): if
    # synth errored, refuse to report bogus stats.
    _, out = run_output([tool("yosys"), "-q", "-"], root,
                        input_text=scratch_script(script, root) + "\n")
    errors = [ln.strip() for ln in out.splitlines() if re.match(r"(?:\S+: )?ERROR: ", ln.strip())]
    if errors or not stats_path.exists():
        tail = next(reversed(errors),
                    "no stats produced")
        raise RuntimeError(f"yosys synth failed for {tag}: {tail}")
    data = json.loads(stats_path.read_text(encoding="utf-8"))
    mods = data.get("modules", {})
    # Pick the top by name; dict order is not the hierarchy order. The exact
    # name first; ignoring case (GHDL lower-cases VHDL names) only when that
    # matches exactly one module, never a same-named child of another case.
    # A port-only module is a blackbox stat leaves out: it counts as empty.
    names = {k.lstrip("\\"): v for k, v in mods.items()}
    blackboxes = ({ln.strip().lstrip("\\") for ln in
                   bb_path.read_text(encoding="utf-8").splitlines() if "/" not in ln}
                  if bb_path.exists() else set())
    every = {**{b: {} for b in blackboxes if b}, **names}
    folded = [k for k in every if k.lower() == side["top"].lower()]
    key = side["top"] if side["top"] in every else (folded[0] if len(folded) == 1 else None)
    if key is None:
        raise RuntimeError(f"yosys stat for {tag}: top '{side['top']}' not found once among "
                           f"{sorted(every)}")
    return _totals(every[key], names)


_STAT_KEYS = {"cells": "num_cells", "wires": "num_wires", "wire_bits": "num_wire_bits",
              "memories": "num_memories", "memory_bits": "num_memory_bits"}


def _totals(mod: dict, mods: dict) -> dict:
    # flatten keeps (* keep_hierarchy *) modules: add each kept submodule's
    # own totals once per instance, or the top counts only its glue.
    tot = {k: mod.get(key, 0) for k, key in _STAT_KEYS.items()}
    for typ, n in mod.get("num_cells_by_type", {}).items():
        sub = mods.get(typ.lstrip("\\"))
        if sub is not None:
            for k, v in _totals(sub, mods).items():
                tot[k] += n * v
    return tot


def compare(manifest_path: str) -> LayerResult:
    man = load_manifest(manifest_path)
    root = manifest_root(manifest_path)
    res = LayerResult("L4 synth", N_A)

    spec = man.get("synth")
    if not spec or not spec.get("enabled", True):
        # N_A, not PASS: nothing was compared (see formal_equiv.prove).
        res.detail = "no synth section - layer not configured (no evidence either way)"
        return res
    if not have("yosys"):
        raise ToolMissing(["yosys"])

    tol = float(spec.get("tolerance_pct", 5.0))
    sets = [(p, p) for p in spec.get("param_sets") or ()] or [
        tuple(man[side].get("params") or {} for side in ("golden", "candidate"))]
    with tempfile.TemporaryDirectory(prefix=".synthcmp_", dir=root) as tmpname:
        tmp = Path(tmpname)
        rows = []
        for i, (gparams, cparams) in enumerate(sets):
            label = ",".join(f"{k}={v}" for k, v in {**gparams, **cparams}.items()) or "default"
            # Per config: one that cannot run must not hide what the others found.
            try:
                g = _stats(root, man["golden"], gparams, tmp, f"g{i}")
                c = _stats(root, man["candidate"], cparams, tmp, f"c{i}")
            except ToolMissing as exc:
                res.add(label, SKIP, str(exc))
                continue
            except (RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
                res.add(label, FAIL, f"{COULD_NOT_RUN}{exc}")
                continue
            ref = g["cells"] or 1
            delta = 100.0 * (c["cells"] - g["cells"]) / ref
            rows.append((label, g["cells"], c["cells"], delta))
            status = FAIL if abs(delta) > tol else PASS
            res.add(label, status, f"cells golden={g['cells']} candidate={c['cells']} "
                                   f"({delta:+.1f}%)")

    print("\nSynthesis resource comparison (cells)")
    print(f"{'config':<28} {'golden':>8} {'candidate':>10} {'delta':>8}")
    for label, gc, cc, d in rows:
        print(f"{label:<28} {gc:>8} {cc:>10} {d:>+7.1f}%")
    res.detail = f"tolerance {tol}%"
    res.status = res.rollup()
    return res


if __name__ == "__main__":
    cli_main(compare)
