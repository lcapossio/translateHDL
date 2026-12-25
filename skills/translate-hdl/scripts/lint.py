#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Layer 1 — lint both designs clean.

Generalized from spacewire_light's scripts/lint_hdl.py. Each side is analyzed /
elaborated with its native toolchain (SystemVerilog: slang, through Yosys
``read_slang``); for (System)Verilog an optional Yosys structural
pass (``hierarchy -check; proc; check -assert``) catches issues iverilog misses,
such as multi-driven nets. Missing tools yield SKIP, never a false PASS.
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

import languages
from _common import (
    FAIL,
    PASS,
    SKIP,
    LayerResult,
    ToolMissing,
    cli_main,
    elaboration_params,
    have,
    load_manifest,
    manifest_root,
    resolve_include_dirs,
    resolve_sources,
    run_output,
    tool,
)


def _yosys_check(root: Path, lang: languages.Language, top: str, sources: list[str],
                 params: dict | None, std: str,
                 include_dirs: list[str] | None = None) -> tuple[bool, str]:
    # Decide on OUTPUT, not exit code: yowasp-yosys exits 0 even when
    # `check -assert` reports problems (e.g. multiple conflicting drivers), so an
    # exit-code-only check could pass a structurally broken design. `check`
    # prints "Found and reported N problems."; we parse N.
    # Read exactly as Layers 2 and 4 do, so lint sees the design they compare.
    with tempfile.TemporaryDirectory(prefix=".lint_", dir=root) as tmp:
        cmds = [*lang.yosys_read(root, top, sources, params=params, std=std, workdir=Path(tmp),
                                 include_dirs=include_dirs), "proc", "check"]
        _, out = run_output([tool("yosys"), "-"], root, input_text="\n".join(cmds) + "\n")
    m = re.search(r"Found and reported (\d+) problems", out)
    if m:
        n = int(m.group(1))
        found = [ln.strip().removeprefix("Warning: ") for ln in out.splitlines()
                 if re.match(r"Warning: (?!Unique|Resizing)", ln)]
        return (n == 0), ("" if n == 0 else
                          f"{n} structural problem(s): {'; '.join(found[-3:]) or 'see log'}")
    tail = next((ln.strip() for ln in reversed(out.splitlines()) if "ERROR" in ln), "")
    return False, f"yosys check did not complete{(' — ' + tail) if tail else ''}"


def _lint_side(root: Path, side: dict, res: LayerResult, label: str, params: dict) -> None:
    lang = languages.get(side["language"])
    sources = resolve_sources(root, side["sources"])
    std = languages.side_std(side)
    incdirs = resolve_include_dirs(root, side)
    try:
        lang.lint(root, sources, std=std, include_dirs=incdirs, top=side["top"], params=params)
        res.add(f"{label}:{side['language']} analyze", PASS)
    except ToolMissing as exc:
        res.add(f"{label}:{side['language']} analyze", SKIP, str(exc))
        return

    if lang.yosys_lint:
        if have("yosys"):
            try:
                ok, detail = _yosys_check(root, lang, side["top"], sources,
                                          params, std, incdirs)
                res.add(f"{label}: yosys structural check", PASS if ok else FAIL, detail)
            except languages.CombinationalLoop as exc:
                res.add(f"{label}: yosys structural check", FAIL, str(exc))
            except ToolMissing as exc:
                res.add(f"{label}: yosys structural check", SKIP, str(exc))
            except Exception as exc:  # noqa: BLE001 - report any structural failure
                res.add(f"{label}: yosys structural check", FAIL, str(exc))
        else:
            res.add(f"{label}: yosys structural check", SKIP, "yosys not installed")


def lint(manifest_path: str) -> LayerResult:
    man = load_manifest(manifest_path)
    root = manifest_root(manifest_path)
    res = LayerResult("L1 lint", PASS)
    _lint_side(root, man["golden"], res, "golden", elaboration_params(man, "golden"))
    _lint_side(root, man["candidate"], res, "candidate", elaboration_params(man, "candidate"))
    res.status = res.rollup()
    return res


if __name__ == "__main__":
    cli_main(lint)
