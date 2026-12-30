#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Layer 3a — deterministic trace comparison.

Generalized from spacewire_light's scripts/compare_vhdl_verilog_traces.py.
Both sides run a matched, deterministic testbench that prints lines beginning
with a marker (default ``TRACE ``). Determinism (e.g. seeded LFSR stimulus)
makes the two marker streams byte-identical iff the designs behave identically
at the observed points. This covers behavior that formal SEC cannot (testbench
sequencing, non-synthesizable stimulus).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import languages
from _common import (
    COULD_NOT_RUN,
    FAIL,
    N_A,
    PASS,
    LayerResult,
    ToolMissing,
    cli_main,
    load_manifest,
    manifest_root,
    printable,
    resolve_include_dirs,
    resolve_sources,
    simulation_side,
)

_HERE = Path(__file__).resolve().parent
_COCOTB_RUNNER = _HERE / "_cocotb_run.py"


def _cocotb_interp() -> str:
    """Interpreter used to run _cocotb_run.py.

    Cocotb's VPI/VHPI shim loads libpython at runtime; if a simulator (e.g.
    OSS CAD Suite Icarus / GHDL) is built against its own bundled libpython +
    libm, calling it through a SYSTEM Python whose libpython.so needs a newer
    GLIBC than the bundled libm provides causes a silent VPI load failure
    (zero TRACE lines, no error from cocotb). Export ``COCOTB_PYTHON`` to the
    toolchain's bundled python (e.g. ``$OSS_CAD_SUITE/py3bin/python3``) to
    pin the cocotb subprocess to the matching ABI. Defaults to the
    orchestrator's interpreter.
    """
    return os.environ.get("COCOTB_PYTHON") or sys.executable


def _trace_lines(stdout: str, marker: str) -> list[str]:
    # Not splitlines() or strip(): a bench may print any character of a value.
    return [ln.removesuffix("\r") for ln in stdout.split("\n") if ln.startswith(marker)]


def _include_args(root: Path, side: dict) -> list[str]:
    incs = resolve_include_dirs(root, side)
    return ["--include-dirs", *incs] if incs else []


def _run_cocotb(root: Path, side: dict, bench: Path, build_dir: Path,
                side_label: str) -> str:
    """Drive one side through cocotb via the _cocotb_run.py subprocess helper."""
    lang = side["language"].lower()
    sim = languages.get(lang).cocotb_sim
    std = languages.side_std(side)
    sources = [str(p) for p in resolve_sources(root, side["sources"])]
    build_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        _cocotb_interp(), str(_COCOTB_RUNNER),
        "--sim", sim, "--lang", lang, "--top", side["top"],
        "--bench", str(bench), "--std", std,
        "--build-dir", str(build_dir),
        *_include_args(root, side),
        "--sources", *sources,
    ]
    print("+ " + " ".join(cmd), flush=True)
    proc = subprocess.run(cmd, cwd=str(root), capture_output=True, check=False,
                          encoding="utf-8", errors="surrogateescape")
    sys.stdout.write(printable(proc.stdout))
    sys.stderr.write(printable(proc.stderr))
    if proc.returncode == 77:
        raise ToolMissing(["cocotb and its simulator (see the message above)"])
    if proc.returncode != 0:
        raise RuntimeError(f"cocotb {side_label} side exited {proc.returncode}")
    return proc.stdout


def _run_side(root: Path, side: dict, marker: str,
              cocotb_bench: Path | None = None,
              build_dir: Path | None = None,
              side_label: str = "") -> list[str]:
    if cocotb_bench is not None:
        out = _run_cocotb(root, side, cocotb_bench, build_dir, side_label)
        return _trace_lines(out, marker)
    lang = languages.get(side["language"])
    sources = resolve_sources(root, side["sources"])
    std = languages.side_std(side)
    out = lang.simulate(root, side["top"], sources, std=std,
                        include_dirs=resolve_include_dirs(root, side))
    return _trace_lines(out, marker)


def compare(manifest_path: str) -> LayerResult:
    man = load_manifest(manifest_path)
    root = manifest_root(manifest_path)
    res = LayerResult("L3a trace", N_A)

    spec = (man.get("simulation") or {}).get("trace")
    if not spec:
        # N_A, not PASS: "nothing to compare" is not "the traces agree".
        res.detail = "no simulation.trace section - layer not configured"
        return res

    marker = spec.get("marker", "TRACE ")
    cocotb_bench: Path | None = None
    tmp: Path | None = None
    if spec.get("cocotb_bench"):
        cocotb_bench = (root / spec["cocotb_bench"]).resolve()
        if not cocotb_bench.exists():
            raise FileNotFoundError(f"cocotb_bench not found: {cocotb_bench}")
        tmp = Path(tempfile.mkdtemp(prefix=".cocotb_trace_", dir=root))
    try:
        golden = _run_side(root, simulation_side(man, spec, "golden"), marker,
                           cocotb_bench=cocotb_bench,
                           build_dir=(tmp / "golden") if tmp else None,
                           side_label="golden")
        candidate = _run_side(root, simulation_side(man, spec, "candidate"), marker,
                              cocotb_bench=cocotb_bench,
                              build_dir=(tmp / "candidate") if tmp else None,
                              side_label="candidate")
    finally:
        # ToolMissing propagates untouched here - cli_main / the orchestrator
        # turn it into SKIP.
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)

    print("\n-- golden trace --\n" + printable("\n".join(golden)))
    print("\n-- candidate trace --\n" + printable("\n".join(candidate)))

    if not golden:
        res.add("trace", FAIL, f"{COULD_NOT_RUN}golden produced no '{marker.strip()}' lines")
    elif golden == candidate:
        res.add("trace", PASS, f"{len(golden)} marker lines identical")
    else:
        first = next((i for i, (a, b) in enumerate(zip(golden, candidate)) if a != b),
                     min(len(golden), len(candidate)))
        res.add("trace", FAIL, f"diverge at line {first}: "
                               f"{golden[first:first+1]} vs {candidate[first:first+1]}; "
                               f"len {len(golden)} vs {len(candidate)}")
    res.status = res.rollup()
    return res


if __name__ == "__main__":
    cli_main(compare)
