#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (C) 2026-2027 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Parity ladder orchestrator.

Runs every layer against a manifest and prints a single verdict table.

    python scripts/parity.py <manifest.yml> [--only L0,L2] [--strict]

Exit codes:
    0  L2 proved the listed modules, every other executed layer PASSed, nothing
       equivalence-relevant was skipped, and L2 left no netlist that was not
       simulated next to its source
    1  at least one layer FAILed (a real divergence)
    77 no FAILs, but a tool was missing or could not run, or L2 proved something about
       a netlist that was not checked, so the proof is incomplete (SKIP), or the
       simulations agree and L2 proved nothing (SIMULATED)

``--strict`` turns any of these into a failure (use in CI where all tools must be
present, so a missing tool can never silently weaken the guarantee).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import compare_traces
import compare_waveforms
import formal_equiv
import iface_check
import lint
import manifest as manifest_mod
import properties
import synth_compare
from _common import (
    BOUNDED,
    COULD_NOT_RUN,
    EXIT,
    FAIL,
    N_A,
    PASS,
    SKIP,
    LayerResult,
    ToolMissing,
    load_manifest,
    manifest_root,
)

# Tags whose result is a CONTRACT claim about one side, not an equivalence
# claim about the pair. Kept out of the equivalence verdict below.
PROPERTY_TAGS = {"L2b"}

# Layers that compare what the two sides do. The others look at the manifest, the
# ports, each side by itself, or the number of cells.
BEHAVIOUR_TAGS = {"L2", "L3a", "L3b"}

LAYERS = [
    ("MAN", "manifest", manifest_mod.run),
    ("L0", "interface", iface_check.check),
    ("L1", "lint", lint.lint),
    ("L2", "formal SEC", formal_equiv.prove),
    ("L2b", "properties", properties.check),
    ("L3a", "trace", compare_traces.compare),
    ("L3b", "waveform", compare_waveforms.compare),
    ("L4", "synth", synth_compare.compare),
]


def _run_layer(fn, manifest_path: str, name: str) -> LayerResult:
    try:
        return fn(manifest_path)
    except ToolMissing as exc:
        return LayerResult(name, SKIP, str(exc))
    except RecursionError:
        return LayerResult(name, SKIP, "the design is nested too deeply for this tool")
    except Exception as exc:  # noqa: BLE001 - a crashing layer is a failure, not a pass
        # But no evidence against the translation either.
        return LayerResult(name, FAIL, f"{COULD_NOT_RUN}{type(exc).__name__}: {exc}")


def _tags(text: str) -> set[str]:
    tags = {tag.strip() for tag in text.split(",")}
    known = [tag for tag, _, _ in LAYERS]
    if not tags <= set(known):
        raise argparse.ArgumentTypeError(
            f"unknown layer {sorted(tags - set(known))} (known: {', '.join(known)})")
    return tags


class _Once(argparse.Action):
    """An option that may not be given twice: the first would be lost."""

    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            parser.error(f"{option_string} is given twice")
        setattr(namespace, self.dest, values)


def _arguments() -> argparse.Namespace:
    # Nothing is guessed or ignored: `--strct` would silently drop --strict.
    parser = argparse.ArgumentParser(prog="parity.py", allow_abbrev=False)
    parser.add_argument("manifest", metavar="manifest.yml")
    parser.add_argument("--only", type=_tags, action=_Once, metavar="L0,L2",
                        help="run these layers only")
    parser.add_argument("--strict", action="store_true",
                        help="fail on anything less than a full proof")
    parser.add_argument("--expect", type=str.lower, action=_Once,
                        choices=("pass", "fail", "bounded", "incomplete", "simulated"),
                        help="fail unless this is the verdict")
    args = parser.parse_args()
    # Each layer would FAIL on it, and `--expect fail` be content.
    try:
        man = load_manifest(args.manifest)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        parser.error(f"cannot read the manifest {args.manifest}: {exc}")
    # A misspelt key does nothing, which only the manifest layer would say. Nor would
    # another layer say that it compares something else than the two sides.
    if args.only:
        root = manifest_root(args.manifest)
        wrong = manifest_mod.misleading(man, root, args.only)
        if "MAN" in args.only:          # the rest is for that layer to say
            wrong = [w for w in wrong if w not in manifest_mod.misleading(man, root)]
        else:
            wrong = manifest_mod.unknown_keys(man) or wrong
        if wrong:
            parser.error("; ".join(f"{where}: {what}" for where, _, what in wrong))
    return args


def main() -> int:
    args = _arguments()
    manifest_path, strict, only, expect = args.manifest, args.strict, args.only, args.expect

    results: list[tuple[str, LayerResult]] = []
    for tag, name, fn in LAYERS:
        if only and tag not in only:
            continue
        print(f"\n{'=' * 70}\n== {tag} {name}\n{'=' * 70}")
        res = _run_layer(fn, manifest_path, name)
        status = res.rollup()
        results.append((tag, res))
        print(f"\n[{tag}] {status}: {res.detail}".rstrip())
        for iname, istatus, idetail in res.items:
            print(f"    {istatus:<5} {iname} {('- ' + idetail) if idetail else ''}")

    print(f"\n{'=' * 70}\n== VERDICT\n{'=' * 70}")
    # L2b answers a DIFFERENT question from every other layer. The rest of
    # the ladder asks "is the candidate the same as the golden?"; L2b asks
    # "does this side satisfy its stated contract?" - both sides can satisfy
    # a weak contract and still differ, and the golden can break a contract
    # while being perfectly equivalent to the candidate. Different claim, so
    # it is excluded from the equivalence verdict and reported separately.
    equiv = [(tag, r) for tag, r in results if tag not in PROPERTY_TAGS]
    props = next((r for tag, r in results if tag == "L2b"), None)

    errors = [tag for tag, r in equiv if r.is_error() or (
        r.rollup() == FAIL and tag in ("MAN", "L1"))]       # these two compare nothing
    any_fail = any(r.rollup() == FAIL for tag, r in equiv if tag not in errors)
    any_bounded = any(r.rollup() == BOUNDED for _, r in equiv)
    any_skip = any(r.rollup() == SKIP for _, r in equiv)
    # N_A carries no evidence: a run of nothing but N_A layers is not a pass.
    any_evidence = any(r.items and r.rollup() in (PASS, BOUNDED) for tag, r in equiv if tag in BEHAVIOUR_TAGS)
    for tag, r in results:
        print(f"  {tag:<4} {r.rollup():<7} {r.layer}")

    formal = next((r for t, r in results if t == "L2"), None)
    gap = formal.gap() if formal is not None else ""
    proven = formal is not None and formal.rollup() == PASS and any(s == PASS for _, s, _ in formal.items)
    if proven:
        print("\n  Layer 2 formally proved the listed modules equivalent." if not gap else
              "\n  Layer 2 formally proved the netlists of the listed modules equivalent.")
    if gap:
        print(f"  But {gap}")

    if props is not None and props.rollup() == PASS and props.items:
        print("  Layer 2b proved the declared properties for the listed sides "
              "(a contract result about each side, NOT an equivalence result).")

    # Natural verdict (independent of --strict / --expect).
    if any_fail and not any(r.rollup() == FAIL for tag, r in equiv if tag not in (*errors, "L4")):
        verdict, msg = "fail", ("the cell counts differ by more than synth.tolerance_pct (L4). "
                                "That is a difference in size and says nothing about behaviour.")
    elif any_fail:
        verdict, msg = "fail", "a divergence was found. Translation is NOT equivalent."
    elif errors:
        # Its own verdict, so that `--expect fail` is not content with it.
        verdict, msg = "error", (f"{', '.join(errors)} failed without comparing the designs (see "
                                 "the layer detail). This says nothing about equivalence.")
    elif any_bounded:
        verdict, msg = "bounded", ("no divergence found and bounded-equivalent, but a module "
                                   "is not fully proven (see L2 detail). Stronger engine needed.")
    elif any_skip:
        verdict, msg = "incomplete", ("no divergence found, but some layers were skipped "
                                      "or could not run (missing tools, or a tool error - "
                                      "see the layer detail). Not a full proof.")
    elif not equiv:
        # e.g. `--only L2b`: a property-only run makes no equivalence claim at
        # all, and must not borrow the word "pass" from a layer that never ran.
        verdict, msg = "incomplete", ("no equivalence layer was run (property layers only). "
                                      "This run makes no equivalence claim.")
    elif gap:
        verdict, msg = "incomplete", ("no divergence found and the netlists are proven equivalent, but "
                                      "not every netlist was checked against its source (see above).")
    elif not any_evidence:
        verdict, msg = "incomplete", ("no layer that compares behaviour (L2, L3a, L3b) ran. "
                                      "Not a proof.")
    elif not proven:
        # Every executed layer agrees, but the layer that produces the PROOF
        # never ran. Simulation agreement is evidence, not equivalence - a
        # PASS here would be the claim this project exists to avoid making.
        verdict, msg = "simulated", ("all executed layers agree, but NO formal proof ran "
                                     "(L2 not run) - simulation evidence only.")
    else:
        verdict, msg = "pass", "all executed parity layers agree; proven modules are equivalent."

    # A property failure fails the run in its OWN words; it never rewrites the
    # equivalence sentence above into "translation is NOT equivalent".
    if props is not None and props.rollup() == FAIL:
        print(f"\n  EQUIVALENCE: {verdict.upper()} - {msg}")
        if props.is_error():
            # It takes nothing away from a divergence that another layer found.
            if verdict != "fail":
                verdict, msg = "error", "L2b could not run (see the layer detail)."
        else:
            verdict, msg = "fail", ("a stated property was violated (see L2b). That localizes "
                                    "a broken contract to one side; it is not by itself an "
                                    "equivalence divergence.")
    print(f"\nRESULT: {verdict.upper()} - {msg}")

    # --strict refuses a properties layer that was configured but could not run,
    # or that produced only bounded evidence. This runs BEFORE --expect: the
    # expected verdict of a property-only run is "incomplete" either way, so a
    # later check would let `--expect incomplete` accept a layer that proved
    # nothing - exactly the false pass this project exists to prevent.
    if props is not None and props.rollup() == N_A and only and "L2b" in only and (
            strict or expect is not None):
        print(f"RESULT: FAIL - L2b was asked for by name, but checked nothing: {props.detail}")
        return EXIT[FAIL]
    if strict and props is not None and props.rollup() in (SKIP, BOUNDED):
        print(f"RESULT: FAIL (--strict) - L2b {props.rollup()}: {props.detail}")
        return EXIT[FAIL]
    # Nor any other layer that SKIPped: `--expect incomplete`, or bounded, would
    # be content with a simulation that never ran. A divergence stays one.
    skipped = [tag for tag, r in equiv if any(s == SKIP for _, s, _ in r.items) or r.rollup() == SKIP]
    if strict and skipped and verdict not in ("fail", "error"):
        print(f"RESULT: FAIL (--strict) - {', '.join(skipped)} skipped something (see the layer detail).")
        return EXIT[FAIL]

    # Nor a proof about a netlist that was not checked. Before --expect, for the same reason;
    # a divergence stays one.
    if strict and gap and verdict not in ("fail", "error"):
        print(f"RESULT: FAIL (--strict) - {gap}")
        return EXIT[FAIL]

    # --expect: assert the verdict (lets CI demand e.g. a BOUNDED module, or a
    # deliberately property-only run, without shell exit-code logic). Takes
    # precedence over --strict for the OVERALL verdict only.
    if expect is not None:
        ok = verdict == expect
        print(f"EXPECT {expect.upper()}: {'OK' if ok else 'MISMATCH (got ' + verdict.upper() + ')'}")
        return EXIT[PASS] if ok else EXIT[FAIL]

    # --strict turns BOUNDED / INCOMPLETE / SIMULATED into failures.
    if strict and verdict in ("bounded", "incomplete", "simulated"):
        print("RESULT: FAIL (--strict) - not a full proof.")
        return EXIT[FAIL]
    return {"fail": EXIT[FAIL], "error": EXIT[FAIL], "bounded": EXIT[BOUNDED],
            "incomplete": EXIT[SKIP], "simulated": EXIT[SKIP], "pass": EXIT[PASS]}[verdict]


if __name__ == "__main__":
    raise SystemExit(main())
