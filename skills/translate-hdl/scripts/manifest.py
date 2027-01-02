#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Parity-manifest schema validation + testbench-isomorphism check.

Generalized from spacewire_light's scripts/check_spwlink_parity_manifest.py.
Two jobs:

1. ``validate`` — structural sanity: required sections present, languages known,
   every referenced source file exists.
2. testbench isomorphism — for each entry under ``simulation.testbenches``,
   confirm the declared ``stimulus`` markers appear in BOTH the golden and the
   candidate bench source(s). This is what keeps a "stimulus-isomorphic" claim
   honest: if someone deletes a test case from one side, this fails.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Iterator
from pathlib import Path

import languages
from _common import (
    FAIL,
    PASS,
    LayerResult,
    cli_main,
    formal_configs,
    load_manifest,
    manifest_root,
    resolve_include_dirs,
    resolve_sources,
    unproven_params,
)

REQUIRED_SIDE_KEYS = {"language", "top", "sources"}

# Every key a section may have. One that nothing reads would be believed to do
# something: `config:` for `configs:` proves the default parameters.
_ABOUT = "name description"
_SIM_SIDE = f"{_ABOUT} language std top sources include_dirs"      # a bench sets its parameters
_SIDE = f"{_SIM_SIDE} params"
_KEYS = {
    "": f"{_ABOUT} version golden candidate interface formal properties simulation synth",
    "golden": _SIDE,
    "candidate": _SIDE,
    "interface": f"{_ABOUT} top port_map",
    "formal": f"{_ABOUT} enabled engine clock_model induct_depth bounded_depth search_timeout_s modules",
    # formal.modules: see formal_configs
    "properties": f"{_ABOUT} enabled engine mode depth timeout_s single_clock sides "
                  "expect_asserts modules",
    "properties.modules": f"{_ABOUT} sides expect_asserts golden_expect_asserts "
                          "candidate_expect_asserts golden_props candidate_props golden_top "
                          "candidate_top param_sets",
    "simulation": f"{_ABOUT} trace waveform testbenches",
    "simulation.trace": f"{_ABOUT} marker cocotb_bench golden candidate",
    "simulation.waveform": f"{_ABOUT} start_ps end_ps cocotb_bench golden candidate signals",
    "simulation.testbenches": f"{_ABOUT} class stimulus golden candidate",
    "synth": f"{_ABOUT} enabled tolerance_pct param_sets",
}
for _section in ("trace", "waveform", "testbenches"):
    for _side in ("golden", "candidate"):
        _KEYS[f"simulation.{_section}.{_side}"] = _SIM_SIDE


def unknown_keys(node, where: str = "") -> list[tuple[str, str, str]]:
    """The keys that no layer reads."""
    issues: list[tuple[str, str, str]] = []
    if isinstance(node, list):
        return [issue for item in node for issue in unknown_keys(item, where)]
    if where not in _KEYS or not isinstance(node, dict):
        return issues
    known = _KEYS[where].split()
    for key, value in node.items():
        if not where and str(key).startswith("x-"):
            continue                    # a place for YAML anchors
        if key not in known:
            near = difflib.get_close_matches(str(key), known, 1)
            issues.append((where or "manifest", FAIL, f"unknown key '{key}'" + (
                f" (did you mean '{near[0]}'?)" if near else f" (known: {', '.join(sorted(known))})")))
        else:
            issues += unknown_keys(value, f"{where}.{key}".lstrip("."))
    return issues


def misleading(man: dict, root: Path, layers: set[str] | None = None) -> list[tuple[str, str, str]]:
    """What makes a verdict of other layers say something else than it seems to, so that
    it counts also where this layer does not run. `layers`: those that run; None: all."""
    issues = [(f"simulation.{sect}.{side}", FAIL, why) for sect in ("trace", "waveform")
              for side in ("golden", "candidate") if (why := _simulates_other(man, root, sect, side))]
    try:
        if why := unproven_params(man):
            issues.append(("formal.modules", FAIL, why))
        if why := _same_design(man, root):
            issues.append(("candidate", FAIL, why))
    except ValueError:
        pass                            # of a formal module: `validate` tells it
    issues += [(where, FAIL, why) for where, spec, dirs in _verilog_parts(man)
               if (why := languages.hidden_header(root, [str(f) for f in _files(root, spec)], dirs))]
    issues += [(side, FAIL, why) for side in ("golden", "candidate") if (why := _entity_twice(man, root, side))]
    formal = man.get("formal") or {}
    if not formal.get("enabled", True) or not formal.get("modules") or layers and "L2" not in layers:
        issues += [(f"simulation.{sect}.{side}", FAIL, why) for sect in ("trace", "waveform")
                   for side in ("golden", "candidate") if (why := _unset_params(man, root, sect, side))]
    return issues


def _verilog_parts(man: dict) -> Iterator[tuple[str, dict, list[str]]]:
    """Each part that lists Verilog sources: where it is, what it says and its `include_dirs`."""
    for side in ("golden", "candidate"):
        own = _side_of(man, side)
        listed = [*((man.get("formal") or {}).get("modules") or []), *((man.get("properties") or {}).get("modules") or [])]
        more = [mod[key] for mod in listed if isinstance(mod, dict)
                for key in (*(["wrapper"] if side == "golden" else []), f"{side}_props") if mod.get(key)]
        more = [f for given in more for f in (given if isinstance(given, list) else [given])]
        parts = [(side, {**own, "sources": [*own["sources"], *more]} if isinstance(own.get("sources"), list) else own)]
        simulation = man.get("simulation") if isinstance(man.get("simulation"), dict) else {}
        for sect in ("trace", "waveform"):
            given = simulation.get(sect)
            if isinstance(given, dict) and isinstance(given.get(side), dict):
                parts.append((f"simulation.{sect}.{side}", given[side]))
        for where, spec in parts:
            dirs = spec.get("include_dirs") or own.get("include_dirs") or []
            if str(spec.get("language")).lower() in ("verilog", "systemverilog") and isinstance(dirs, list):
                yield where, spec, [str(d) for d in dirs]


def _side_of(man: dict, side: str) -> dict:
    return man[side] if isinstance(man.get(side), dict) else {}


def _files(root: Path, section: object) -> list[Path]:
    given = section.get("sources") if isinstance(section, dict) else None
    return [(root / str(s)).resolve() for s in given] if isinstance(given, list) else []


def _text(path: Path, comment: str) -> str:
    """A source without comments and strings; "" if there is none."""
    text = path.read_text(encoding="utf-8", errors="ignore") if path.is_file() else ""
    return re.sub(rf'{comment}[^\n]*|/\*.*?\*/|"(?:[^"\\\n]|\\.)*"', " ", text, flags=re.DOTALL)


def _same_design(man: dict, root: Path) -> str:
    """Why the two sides are one design, which is always equal to itself; "" if they are not."""
    one, two = ({**{"params": {}, "include_dirs": []}, **_side_of(man, side)} for side in ("golden", "candidate"))
    own = set(_files(root, one))
    if not own or own != set(_files(root, two)) or any(
            one.get(key) != two.get(key) for key in ("top", "params", "include_dirs", "std")):
        return ""
    if not {"formal", "simulation", "synth"} & man.keys():
        return ""
    for mod in (man.get("formal") or {}).get("modules") or []:
        if mod.get("wrapper") or mod.get("golden_top", mod.get("name")) != mod.get("candidate_top", mod.get("name")) \
                or any(g != c for g, c in formal_configs(mod, man)):
            return ""
    return "has the same `sources` and `top` as the golden, so it would be compared with itself"


def _entity_twice(man: dict, root: Path, side: str) -> str:
    """Why it depends on the order of the files which design a VHDL side is; "" if it does not."""
    spec = _side_of(man, side)
    seen: dict[str, Path] = {}
    for path in dict.fromkeys(_files(root, spec)) if str(spec.get("language")).lower() == "vhdl" else ():
        for name in re.findall(r"(?i)\bentity\s+(\w+)\s+is\b", _text(path, "--")):
            if name.lower() in seen:
                return (f"declares the entity '{name}' twice, in {seen[name.lower()].name} and {path.name}: "
                        "only the last one would be used")
            seen[name.lower()] = path
    return ""


def number(text: object) -> int | None:
    """The value of a plain number, as VHDL, Verilog or YAML have it."""
    text = str(text).strip().replace("_", "").lower()
    if based := re.fullmatch(r"\d*'s?([bodh])([0-9a-f]+)", text):
        base = {"b": 2, "o": 8, "d": 10, "h": 16}[based[1]]
        return int(based[2], base) if all(int(c, 16) < base for c in based[2]) else None
    return int(text) if re.fullmatch(r"-?\d+", text) else {"true": 1, "false": 0}.get(text)


def _given_values(bench: str, name: str, ignore: str) -> list[int | None] | None:
    """The values a bench gives this parameter by its name, None for one that is no plain
    number; None for all if it gives some by their place, which this does not follow."""
    word = re.escape(name)
    given = re.findall(rf"{ignore}\.\s*{word}\s*(?:\(\s*([^()]*?)\s*\)|=\s*([^;,]*?)\s*[;,])", bench) \
        if not ignore else [(v, "") for v in re.findall(rf"{ignore}\b{word}\s*=>\s*([^,()]*?)\s*[,)]", bench)]
    others = re.search(rf"\.\s*{word}\s*\(" if not ignore else rf"{ignore}\b{word}\s*=>", bench)
    if not given:
        by_place = re.search(r"#\s*\(\s*[^.\s]" if not ignore else r"(?i)\bgeneric\s+map\s*\((?![^;]*?=>)", bench)
        return None if others or by_place else []
    out = []
    for value in (a or b for a, b in given):
        set_to = [value]
        if re.fullmatch(r"[A-Za-z_]\w*", value) and number(value) is None:
            # A constant of the bench.
            set_to = re.findall(rf"{ignore}\b(?:parameter|localparam|constant)\b[^;=]*\b{value}\s*(?::[^:=;]*:)?=\s*"
                                r"([^;,)]*)", bench)
        out.append(number(set_to[0]) if len(set_to) == 1 else None)
    return out


def _unset_params(man: dict, root: Path, sect: str, side: str) -> str:
    """Why this simulation, with no proof beside it, does not have the `params` of its side."""
    simulation = (man.get("simulation") or {}).get(sect) or {}
    spec, own = simulation.get(side), _side_of(man, side).get("params") or {}
    if not own or not isinstance(spec, dict):
        return ""
    if simulation.get("cocotb_bench"):
        unset = sorted(own)
    else:
        design = set(_files(root, man.get(side)))
        comment, ignore = ("--", "(?i)") if str(spec.get("language")).lower() == "vhdl" else ("//", "")
        bench = "\n".join(_text(p, comment) for p in _files(root, spec) if p not in design)
        unset = sorted(k for k in own if not re.search(rf"{ignore}\b{re.escape(str(k))}\b", bench))
        for name, value in own.items() if not unset else ():
            given = _given_values(bench, str(name), ignore)
            if given == []:
                unset.append(name)
            elif given and number(value) is not None and None not in given and number(value) not in given:
                return (f"gives '{name}' the value {given[0]}, and the `params` of the {side} say {value}: "
                        "it simulates another configuration")
    return (f"does not set the `params` {unset} of the {side}: its bench must do that, or a wrapper"
            if unset else "")


def validate(man: dict, root: Path) -> list[tuple[str, str, str]]:
    issues = unknown_keys({k: v for k, v in man.items() if k != "properties"})
    for side in ("golden", "candidate"):
        if side not in man:
            issues.append((side, FAIL, "missing required top-level section"))
            continue
        missing = REQUIRED_SIDE_KEYS - set(man[side])
        if missing:
            issues.append((side, FAIL, f"missing keys: {sorted(missing)}"))
            continue
        if man[side]["language"].lower() not in languages.REGISTRY:
            issues.append((side, FAIL, f"unknown language '{man[side]['language']}'"))
        try:
            resolve_sources(root, man[side]["sources"])
            issues.append((f"{side} sources", PASS, f"{len(man[side]['sources'])} files"))
        except FileNotFoundError as exc:
            issues.append((f"{side} sources", FAIL, str(exc)))
        if "include_dirs" in man[side]:
            issues.append(_check_include_dirs(man[side], root, side))
    # cocotb_bench is optional; if set under simulation.{trace,waveform}, the
    # referenced .py must exist. Drives both sides identically by construction
    # (no testbench-isomorphism check needed because there is only one bench).
    for sect in ("trace", "waveform"):
        bench = ((man.get("simulation") or {}).get(sect) or {}).get("cocotb_bench")
        if bench:
            p = (root / bench).resolve()
            tag = f"simulation.{sect}.cocotb_bench"
            if p.exists():
                issues.append((tag, PASS, str(p.name)))
            else:
                issues.append((tag, FAIL, f"file not found: {p}"))
    issues += misleading(man, root)
    # A simulation side's include_dirs (its own, or the top-level side's it
    # inherits) is checked like a top-level one: L3 reads it the same way.
    for sect in ("trace", "waveform"):
        spec = (man.get("simulation") or {}).get(sect) or {}
        for side in ("golden", "candidate"):
            if isinstance(spec.get(side), dict) and "include_dirs" in spec[side]:
                issues.append(_check_include_dirs(spec[side], root,
                                                  f"simulation.{sect}.{side}"))
    for mod in (man.get("formal") or {}).get("modules") or []:
        try:
            formal_configs(mod, man)
        except ValueError as exc:
            issues.append(("formal.modules", FAIL, str(exc)))
            break
    issues += validate_properties(man, root)
    return issues


def _simulates_other(man: dict, root: Path, sect: str, side: str) -> str:
    """Why this simulation says nothing about its side, or may not; "" if it does. With the
    sources of the golden on both sides, it would compare the golden with itself."""
    spec = ((man.get("simulation") or {}).get(sect) or {}).get(side)
    if not isinstance(spec, dict) or not isinstance(spec.get("sources"), list):
        return ""
    other = "candidate" if side == "golden" else "golden"

    own, theirs, here = (set(_files(root, s)) for s in (man.get(side), man.get(other), spec))
    if not own:
        return ""
    if not here & (own - theirs or own):
        return f"has none of the {side}'s own `sources`" + (f", but some of the {other}'s" if here & theirs else "")
    if foreign := sorted(p.name for p in here & (theirs - own)):
        return f"has {', '.join(foreign)}, which is only in the `sources` of the {other}"
    return ""


def _check_include_dirs(spec: dict, root: Path, side: str) -> tuple[str, str, str]:
    tag = f"{side} include_dirs"
    try:
        dirs = resolve_include_dirs(root, spec)
    except (FileNotFoundError, ValueError) as exc:
        return tag, FAIL, str(exc)
    return tag, PASS, f"{len(dirs)} directories"


def validate_properties(man: dict, root: Path) -> list[tuple[str, str, str]]:
    """Schema-check the optional Layer 2b `properties` section.

    Stricter than the other sections on purpose. L2b's failure mode is proving
    NOTHING and calling it success, so the schema forces the user to state what
    they expect to be proved (`expect_asserts`) and to attest to the clocking
    model the engine actually supports (`single_clock`). Both are load-bearing,
    not paperwork: properties.py refuses to report a proof without them.
    """
    spec = man.get("properties")
    if not spec or not spec.get("enabled", True):
        return []
    issues = unknown_keys(spec, "properties")

    mode = str(spec.get("mode", "prove")).lower()
    if mode not in ("prove", "bmc"):
        hint = " (cover is not supported in this version)" if mode == "cover" else ""
        issues.append(("properties.mode", FAIL, f"must be prove|bmc, got '{mode}'{hint}"))

    engine = str(spec.get("engine", "yosys")).lower()
    if engine != "yosys":
        hint = (" (sby is not wired up in this version - it has no executed test, "
                "and an untested backend cannot be trusted with a verdict)"
                if engine == "sby" else "")
        issues.append(("properties.engine", FAIL, f"must be yosys, got '{engine}'{hint}"))

    # Yosys' `sat` advances one global time step and `async2sync` carries its own
    # timing assumption, so a multi-clock or async design can be "proved" under a
    # transition model that never explores the real interleavings. Require the
    # user to attest to the model rather than silently assuming it.
    if spec.get("single_clock") is not True:
        issues.append(("properties.single_clock", FAIL,
                       "must be `single_clock: true` - this engine models one global "
                       "clock step, so multi-clock / dual-edge / async designs are out "
                       "of scope and would risk a false PASS"))

    for key in ("depth", "timeout_s"):
        if key in spec:
            try:
                if float(spec[key]) <= 0:
                    raise ValueError
            except (TypeError, ValueError):
                issues.append((f"properties.{key}", FAIL,
                               f"must be a positive number, got {spec[key]!r}"))

    mods = spec.get("modules")
    if not mods:
        issues.append(("properties.modules", FAIL, "at least one module is required"))
        return issues

    for mod in mods:
        if not isinstance(mod, dict) or not mod.get("name"):
            issues.append(("properties.modules", FAIL,
                           f"each module needs a `name`, got {mod!r}"))
            continue
        name = mod["name"]
        for side in mod.get("sides") or spec.get("sides") or ("golden", "candidate"):
            if side not in ("golden", "candidate"):
                issues.append((f"properties:{name}", FAIL,
                               f"unknown side '{side}' (use golden/candidate)"))
                continue
            tag = f"properties:{name}[{side}]"

            # The vacuity gate. Without a declared count, a run that reads none
            # of the properties proves an empty conjunction and reports success.
            expect = mod.get(f"{side}_expect_asserts", mod.get("expect_asserts",
                                                               spec.get("expect_asserts")))
            try:
                if int(expect) < 1:
                    raise ValueError
            except (TypeError, ValueError):
                issues.append((tag, FAIL,
                               "needs `expect_asserts: <n>` (n >= 1): the number of assert "
                               "cells this side must contribute. The layer compares it "
                               "against the prepared design and FAILs on a mismatch, which "
                               "is what stops a silently-unread property file from passing"))
                continue

            files = mod.get(f"{side}_props") or []
            try:
                resolve_sources(root, files)
                issues.append((tag, PASS,
                               f"{len(files)} property file(s), expect {int(expect)} assert(s)"
                               if files else
                               f"inline properties in RTL, expect {int(expect)} assert(s)"))
            except FileNotFoundError as exc:
                issues.append((tag, FAIL, str(exc)))
    return issues


def _bench_text(root: Path, spec: dict) -> str:
    return "\n".join(Path(s).read_text(encoding="utf-8", errors="ignore")
                     for s in resolve_sources(root, spec["sources"]))


def check_testbenches(man: dict, root: Path) -> list[tuple[str, str, str]]:
    issues: list[tuple[str, str, str]] = []
    tbs = (man.get("simulation") or {}).get("testbenches") or []
    for tb in tbs:
        name = tb.get("name", "<unnamed>")
        markers = tb.get("stimulus", [])
        golden_txt = _bench_text(root, tb["golden"]) if "golden" in tb else ""
        cand_txt = _bench_text(root, tb["candidate"]) if "candidate" in tb else ""
        for marker in markers:
            g = marker in golden_txt
            c = marker in cand_txt
            if g and c:
                issues.append((f"{name}:{marker}", PASS, "present both sides"))
            else:
                where = "golden" if not g else "candidate"
                issues.append((f"{name}:{marker}", FAIL, f"missing in {where}"))
    return issues


def run(manifest_path: str) -> LayerResult:
    man = load_manifest(manifest_path)
    root = manifest_root(manifest_path)
    res = LayerResult("manifest", PASS)
    for name, status, detail in validate(man, root) + check_testbenches(man, root):
        res.add(name, status, detail)
    res.status = res.rollup()
    return res


if __name__ == "__main__":
    cli_main(run)
