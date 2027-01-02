#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Layer 3b — normalized VCD waveform comparison.

Generalized from spacewire_light's scripts/compare_vhdl_verilog_waveforms.py.
The hard part — reconciling GHDL vs Icarus timescales, differing signal-path
spellings, and bit-vector formatting — is kept verbatim; sources, tops, the
signal map and the comparison window come from the manifest.

manifest:
  simulation:
    waveform:
      golden:    {language: vhdl,    top: ..., sources: [...]}
      candidate: {language: verilog, top: ..., sources: [...]}
      start_ps: 25000              # ignore power-on settling before this
      signals:
        clk: ["tb.sysclk", "tb.clk"]   # [golden_path, candidate_path]
        ...
"""

from __future__ import annotations

import itertools
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import languages
from _common import (
    FAIL,
    N_A,
    PASS,
    SKIP,
    LayerResult,
    ToolMissing,
    cli_main,
    load_manifest,
    manifest_root,
    resolve_include_dirs,
    resolve_sources,
    simulation_side,
)

_HERE = Path(__file__).resolve().parent
_COCOTB_RUNNER = _HERE / "_cocotb_run.py"


def _cocotb_interp() -> str:
    # See compare_traces._cocotb_interp for the rationale (libpython/libm ABI).
    return os.environ.get("COCOTB_PYTHON") or sys.executable


def timescale_to_ps(text: str) -> float:
    match = re.search(r"\$timescale\s+(\d+)\s*([fpnum]?s)\s+\$end", text, re.DOTALL)
    if not match:
        raise ValueError(f"unsupported VCD timescale: {text!r}")
    value, unit = int(match.group(1)), match.group(2)
    factors = {"fs": 0.001, "ps": 1.0, "ns": 1000.0, "us": 1_000_000.0,
               "ms": 1_000_000_000.0, "s": 1_000_000_000_000.0}
    return value * factors[unit]


# Bits, the highest first, each one of 0 1 x z u; or a real; or, of an event, the
# time in ps when it was last triggered.
Value = str | float | int


# GHDL writes the nine values of std_logic. A weak 0 or 1 is one to every reader.
_BITS = str.maketrans("HLXWZUhlw-", "10xxzu10xx")


def read_value(line: str) -> tuple[str, Value] | None:
    """(code, value) of a value change; None if this is no such line."""
    if line[0] in "01xXzZuUwWhHlL-":
        return line[1:].strip(), line[0].translate(_BITS)
    if line[0] in "bBrR" and len(line.split()) == 2:
        value, code = line.split()
        return code, float(value[1:]) if value[0] in "rR" else value[1:].translate(_BITS)
    return None


def same_value(one: Value, two: Value) -> bool:
    """Reals to 9 digits, which every simulator writes. `u` was never driven: VHDL
    says so where Verilog has x or z."""
    if isinstance(one, int) or isinstance(two, int):
        return one == two
    if isinstance(one, float) or isinstance(two, float):
        return isinstance(one, float) and isinstance(two, float) and (
            one == two or math.isclose(one, two, rel_tol=1e-9, abs_tol=1e-15))
    # Leading bits may be left out: 0 stands before a 0 or 1, else the same as the first.
    width = max(len(one), len(two))
    one, two = (v.rjust(width, "0" if v[0] in "01" else v[0]) for v in (one, two))
    return all(a == b or (a + b).strip("u") in ("x", "z") for a, b in zip(one, two, strict=True))


def time_step(*vcds: Path) -> float:
    """In ps, the steps in which to compare the times of these files: 1, or less if all
    of them are finer. One that is not had to round its times."""
    found = []
    for path in vcds:
        with path.open() as file:
            head = "".join(itertools.takewhile(lambda line: "$enddefinitions" not in line, file))
        found.append(timescale_to_ps(" ".join(head.split())))
    return min(1.0, max(found))


def parse_vcd(path: Path, wanted: dict[str, str], step: float = 1.0) -> dict[str, list[tuple[int, Value]]]:
    """Name -> its changes, each with the time in steps of `step` ps."""
    lines = path.read_text().splitlines()
    scale_ps = None
    scopes: list[str] = []
    code_to_names: dict[str, list[str]] = {}
    events: set[str] = set()
    start_idx = 0
    in_defs = True

    for idx, line in enumerate(lines):
        s = line.strip()
        if s.startswith("$timescale"):
            text = s
            j = idx + 1
            while "$end" not in text and j < len(lines):
                text += " " + lines[j].strip()
                j += 1
            scale_ps = timescale_to_ps(text)
        elif s.startswith("$scope"):
            scopes.append(s.split()[2])
        elif s.startswith("$upscope"):
            scopes.pop()
        elif s.startswith("$var"):
            parts = s.split()
            code = parts[3]
            if parts[1] == "event":
                events.add(code)
            ref = " ".join(parts[4:-1])
            code_to_names.setdefault(code, []).append(".".join([*scopes, ref]))
        elif s.startswith("$enddefinitions"):
            start_idx = idx + 1
            in_defs = False
            break

    if in_defs or scale_ps is None:
        raise ValueError(f"{path}: incomplete VCD header")

    def _strip_range(n: str) -> str:
        return re.sub(r"\s*\[\d+:\d+\]\s*$", "", n).strip()

    codes: dict[str, str] = {}
    for name, full in wanted.items():
        want = _strip_range(full)
        for code, names in code_to_names.items():
            if any(full == n or want == _strip_range(n) for n in names):
                codes[name] = code
                break
        else:
            avail = "\n  ".join(sorted(n for ns in code_to_names.values() for n in ns))
            raise ValueError(f"{path}: missing signal {full}\nAvailable:\n  {avail}")

    # Several names may be one net, which the file has once.
    changes: dict[str, list[tuple[int, Value]]] = {code: [] for code in codes.values()}
    now, exact = 0, 0
    last: dict[str, tuple[int, int]] = {}       # code -> the time of its last change, in ps and as it is
    comment = False
    for line in lines[start_idx:]:
        s = line.strip()
        comment = comment or s.startswith("$comment")
        if not s or comment:
            comment = comment and not s.endswith("$end")
        elif re.fullmatch(r"#\d+", s):
            exact = int(s[1:])
            now = round(exact * scale_ps / step)
        elif change := read_value(s):
            code, value = change
            if code in changes:
                before, last[code] = last.get(code), (now, exact)
                if before and before[0] == now and before[1] != exact:
                    raise ToolMissing([f"a comparison finer than {step:g} ps, for "
                                       + ", ".join(sorted(n for n, c in codes.items() if c == code))
                                       + f", which changes twice within {now * step:.12g} ps"])
                changes[code].append((now, now if code in events else value))
        elif s.split()[-1] in changes and not s.startswith("$"):
            raise ToolMissing([f"a value of a kind this reads, not `{s[:60]}`, for "
                               + ", ".join(sorted(n for n, c in codes.items()
                                                  if c == s.split()[-1]))])
    return {name: changes[code] for name, code in codes.items()}


def end_of_vcd(path: Path, step: float = 1.0) -> int:
    """The last time in it: a signal may well be silent long before."""
    text = path.read_text()
    scale = re.search(r"\$timescale.*?\$end", text, re.DOTALL)
    times = re.findall(r"(?m)^#(\d+)", text)
    return round(int(times[-1]) * timescale_to_ps(scale.group(0)) / step) if scale and times else 0


def value_at(changes: list[tuple[int, Value]], t: int) -> Value:
    value: Value = "x"
    for ct, cv in changes:
        if ct > t:
            break
        value = cv
    return value


def ever_known(changes: list[tuple[int, Value]], start: int, end: int) -> bool:
    """Whether any bit has a value at any time of the window."""
    values = [value_at(changes, start), *(v for t, v in changes if start < t <= end)]
    return any(not isinstance(v, str) or set(v) & {"0", "1"} for v in values)


def _include_args(root: Path, side: dict) -> list[str]:
    incs = resolve_include_dirs(root, side)
    return ["--include-dirs", *incs] if incs else []


def _build(root: Path, side: dict, vcd: Path,
           cocotb_bench: Path | None = None, build_dir: Path | None = None,
           side_label: str = "") -> None:
    if cocotb_bench is not None:
        lang = side["language"].lower()
        sim = languages.get(lang).cocotb_sim
        std = languages.side_std(side)
        sources = [str(p) for p in resolve_sources(root, side["sources"])]
        build_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            _cocotb_interp(), str(_COCOTB_RUNNER),
            "--sim", sim, "--lang", lang, "--top", side["top"],
            "--bench", str(cocotb_bench), "--std", std,
            "--build-dir", str(build_dir),
            "--vcd", str(vcd),
            *_include_args(root, side),
            "--sources", *sources,
        ]
        print("+ " + " ".join(cmd), flush=True)
        proc = subprocess.run(cmd, cwd=str(root), check=False)
        if proc.returncode == 77:
            raise ToolMissing(["cocotb and its simulator (see the message above)"])
        if proc.returncode != 0:
            raise RuntimeError(f"cocotb {side_label} side exited {proc.returncode}")
        return
    lang_obj = languages.get(side["language"])
    sources = resolve_sources(root, side["sources"])
    std = languages.side_std(side)
    lang_obj.simulate_vcd(root, side["top"], sources, vcd, std=std,
                          include_dirs=resolve_include_dirs(root, side))


def compare(manifest_path: str) -> LayerResult:
    man = load_manifest(manifest_path)
    root = manifest_root(manifest_path)
    res = LayerResult("L3b waveform", N_A)

    spec = (man.get("simulation") or {}).get("waveform")
    if not spec:
        # N_A, not PASS: "nothing to compare" is not "the waveforms agree".
        res.detail = "no simulation.waveform section - layer not configured"
        return res

    signals: dict[str, list[str]] = spec.get("signals") or {}
    if not signals:
        raise ValueError("waveform: `signals` names nothing to compare")

    cocotb_bench: Path | None = None
    if spec.get("cocotb_bench"):
        cocotb_bench = (root / spec["cocotb_bench"]).resolve()
        if not cocotb_bench.exists():
            raise FileNotFoundError(f"cocotb_bench not found: {cocotb_bench}")

    tmp = Path(tempfile.mkdtemp(prefix=".wavecmp_", dir=root))
    try:
        gvcd, cvcd = tmp / "golden.vcd", tmp / "candidate.vcd"
        # ToolMissing from either side propagates untouched: cli_main / the
        # orchestrator turn it into SKIP, and the outer `finally` still cleans up.
        _build(root, simulation_side(man, spec, "golden"), gvcd, cocotb_bench=cocotb_bench,
               build_dir=(tmp / "cocotb_golden") if cocotb_bench else None,
               side_label="golden")
        _build(root, simulation_side(man, spec, "candidate"), cvcd, cocotb_bench=cocotb_bench,
               build_dir=(tmp / "cocotb_candidate") if cocotb_bench else None,
               side_label="candidate")

        step = time_step(gvcd, cvcd)
        golden = parse_vcd(gvcd, {n: p[0] for n, p in signals.items()}, step)
        candidate = parse_vcd(cvcd, {n: p[1] for n, p in signals.items()}, step)

        def ps(at: int) -> str:
            return f"{at * step:.12g}"

        stops = {"golden": end_of_vcd(gvcd, step), "candidate": end_of_vcd(cvcd, step)}
        start = round(int(spec.get("start_ps", 0)) / step)
        wanted = round(int(spec["end_ps"]) / step) if "end_ps" in spec else max(stops.values())
        end = min(wanted, *stops.values())
        if start >= end:
            raise ValueError(f"waveform: nothing to compare, start_ps {ps(start)} is not before "
                             f"the end ({ps(end)} ps)")
        for side, stop in stops.items():
            if stop < wanted:
                res.add("window", SKIP, f"the {side} simulation stops at {ps(stop)} ps, before {ps(wanted)} "
                                        "ps: what comes after is not compared (run it longer, or "
                                        "set end_ps to where both still run)")
        for name in signals:
            silent = [side for side, ch in (("golden", golden[name]), ("candidate", candidate[name]))
                      if not ch]
            if silent:
                res.add(name, SKIP, f"no value in the waveform of the {' and '.join(silent)}")
                continue
            events = [bool(ch) and isinstance(ch[0][1], int) for ch in (golden[name], candidate[name])]
            if any(events):
                if not all(events):
                    res.add(name, SKIP, "an event on one side only")
                    continue
                # What it did before the window is not compared.
                for side in (golden, candidate):
                    side[name] = [(t, v) for t, v in side[name] if t >= start]
            times = sorted({t for ch in (golden[name], candidate[name])
                            for t, _ in ch if start < t <= end} | {start})
            diff = next((t for t in times if not same_value(
                value_at(golden[name], t), value_at(candidate[name], t))), None)
            unknown = [side for side, ch in (("golden", golden[name]), ("candidate", candidate[name]))
                       if not ever_known(ch, start, end)]
            if diff is None and unknown:
                res.add(name, SKIP, f"never known (x) in the {' and the '.join(unknown)}: nothing to compare "
                                    "(does the bench reset the design?)")
            elif diff is None:
                res.add(name, PASS)
            elif diff > start and any(
                    stop == diff and all(t != diff for t, _ in ch) for stop, ch in
                    ((stops["golden"], golden[name]), (stops["candidate"], candidate[name]))):
                # A simulator that stops in an instant may not have finished it.
                res.add(name, SKIP, f"only one side changes @{ps(diff)}ps, where the other stops; "
                                    "set end_ps to end before it")
            else:
                res.add(name, FAIL, f"@{ps(diff)}ps golden={value_at(golden[name], diff)} "
                                    f"candidate={value_at(candidate[name], diff)}")
        res.detail = f"{len(signals)} signals, {ps(start)}..{ps(end)} ps"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    res.status = res.rollup()
    return res


if __name__ == "__main__":
    cli_main(compare)
