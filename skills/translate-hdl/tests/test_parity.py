# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Self-tests for the translateHDL parity ladder.

The point of these tests is to prove the *harness* works: on an equivalent
translation no layer may FAIL, and on a deliberately broken one the comparison
layers must FAIL (never silently PASS). Layers whose tools are absent return
SKIP, so assertions are written as "must not FAIL" / "must not PASS" to stay
green on a machine that only has Icarus, while still being strict in CI where
the full toolchain is installed.

Run: pytest tests/  (from the repo root)
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import compare_traces  # noqa: E402
import compare_waveforms  # noqa: E402
import formal_equiv  # noqa: E402
import iface_check  # noqa: E402
import languages  # noqa: E402
import manifest as manifest_mod  # noqa: E402
import parity  # noqa: E402
import properties  # noqa: E402
import synth_compare  # noqa: E402
from _common import FAIL, N_A, PASS, SKIP  # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "counter"
GOOD = str(FIX / "parity_good.yml")
BAD = str(FIX / "parity_bad.yml")
COCOTB = str(FIX / "parity_cocotb.yml")


def _status(result):
    return result.rollup()


def _mutated(mutate):
    """Write GOOD with its `properties` section mutated; return the path.

    Used to prove the schema REJECTS things, so each case must be written to a
    real file - validation resolves source paths relative to the manifest dir.
    """
    man = yaml.safe_load(Path(GOOD).read_text(encoding="utf-8"))
    mutate(man)
    with tempfile.NamedTemporaryFile("w", suffix=".yml", dir=str(FIX),
                                     delete=False, encoding="utf-8") as fh:
        yaml.safe_dump(man, fh)
        return fh.name


def _run(fn, manifest):
    # Mirror the orchestrator: a missing tool becomes SKIP, not an exception.
    return parity._run_layer(fn, manifest, fn.__name__).rollup()


def test_manifest_valid():
    assert _status(manifest_mod.run(GOOD)) == PASS


def test_interface_matches():
    assert _status(iface_check.check(GOOD)) == PASS


def test_good_trace_passes():
    assert _status(compare_traces.compare(GOOD)) == PASS


def test_bad_trace_fails():
    assert _status(compare_traces.compare(BAD)) == FAIL


def test_good_waveform_passes():
    assert _status(compare_waveforms.compare(GOOD)) == PASS


def test_bad_waveform_fails():
    assert _status(compare_waveforms.compare(BAD)) == FAIL


def test_good_formal_never_fails():
    # PASS if yosys present and proof closes; SKIP if yosys absent. Never FAIL
    # on an equivalent design.
    assert _run(formal_equiv.prove, GOOD) in (PASS, SKIP)


def test_bad_formal_never_passes():
    # FAIL if yosys present (bug caught); SKIP if absent. Must never PASS a
    # broken design.
    assert _run(formal_equiv.prove, BAD) in (FAIL, SKIP)


def test_good_properties_never_fail():
    # PASS if yosys present and the harness proves; SKIP if absent. An equivalent
    # design that satisfies the stated contract may never FAIL here.
    assert _run(properties.check, GOOD) in (PASS, SKIP)


def test_bad_properties_fail_on_candidate_only():
    # The +2 counter violates "counts by one". The value of this layer over L2 is
    # that it says WHICH side is wrong: golden proves, candidate fails.
    res = parity._run_layer(properties.check, BAD, "properties")
    if res.rollup() == SKIP:
        pytest.skip("yosys not available")
    assert res.rollup() == FAIL
    by_side = {name.split("[")[1].split(",")[0]: status for name, status, _ in res.items}
    assert by_side["golden"] == PASS
    assert by_side["candidate"] == FAIL


def test_properties_absent_section_is_not_evidence():
    # THE core honesty property of this layer. An unconfigured optional layer
    # must report N/A, never PASS: `parity.py m.yml --only L2b` on a manifest
    # with no properties section would otherwise exit 0 and print a verdict
    # claiming something was proven, having run nothing at all.
    assert _status(properties.check(COCOTB)) == N_A


def test_na_layer_cannot_produce_a_pass_verdict():
    # End-to-end guard for the same thing, through the orchestrator's verdict.
    out = _parity_out(COCOTB, "--only", "L2b")
    assert "RESULT: INCOMPLETE" in out, out
    assert "proven modules are equivalent" not in out, out


def test_property_failure_is_not_reported_as_non_equivalence():
    # A violated property localizes a broken contract to one side. It is NOT an
    # equivalence divergence (both sides can satisfy a weak contract and differ;
    # a golden can break a contract while matching its candidate exactly), so
    # the verdict must not say "Translation is NOT equivalent" on L2b alone.
    res = parity._run_layer(properties.check, BAD, "properties")
    if res.rollup() != FAIL:
        pytest.skip("yosys not available")
    out = _parity_out(BAD, "--only", "L2b")
    assert "a stated property was violated" in out, out
    assert "NOT equivalent" not in out, out


@pytest.mark.parametrize(("case", "mutate"), [
    ("bad mode", lambda m: m["properties"].update(mode="nonsense")),
    ("cover dropped", lambda m: m["properties"].update(mode="cover")),
    ("sby not shipped", lambda m: m["properties"].update(engine="sby")),
    ("no clock attestation", lambda m: m["properties"].pop("single_clock")),
    ("no expect_asserts", lambda m: m["properties"]["modules"][0].pop("expect_asserts")),
    ("zero expect_asserts", lambda m: m["properties"]["modules"][0].update(expect_asserts=0)),
    ("unnamed module", lambda m: m["properties"].update(modules=[{}])),
])
def test_properties_schema_rejects(case, mutate):
    # Each of these would otherwise reach the solver and either crash or, worse,
    # quietly check something other than what the user wrote.
    path = _mutated(mutate)
    try:
        assert _status(manifest_mod.run(path)) == FAIL, case
    finally:
        Path(path).unlink(missing_ok=True)


def test_properties_layer_self_validates():
    # `--only L2b` skips the MAN layer, so the layer has to re-run the schema
    # check itself or a malformed section reaches yosys unvalidated.
    path = _mutated(lambda m: m["properties"].pop("single_clock"))
    try:
        assert _status(properties.check(path)) == FAIL
    finally:
        Path(path).unlink(missing_ok=True)


def test_expect_asserts_mismatch_fails():
    # The vacuity gate: claim four properties where the harness states three and
    # the layer must FAIL rather than report the solver's happy verdict.
    path = _mutated(lambda m: m["properties"]["modules"][0].update(expect_asserts=4))
    try:
        res = parity._run_layer(properties.check, path, "properties")
        if res.rollup() == SKIP:
            pytest.skip("yosys not available")
        assert res.rollup() == FAIL
        assert any("ingestion mismatch" in d for _, _, d in res.items), res.items
    finally:
        Path(path).unlink(missing_ok=True)


# --- no layer may claim a pass it did not earn ------------------------------
#
# Three separate false-PASS bugs have come from the same one-line shape:
#
#     res = LayerResult("Lx", PASS)
#     if not man.get("<section>"):
#         return res            # <- "I checked nothing" reported as "it holds"
#
# L2b had it, then L2 (the centrepiece proof), L3a, L3b and L4 turned out to
# share it. This test is written against the SHAPE rather than the instances,
# so a new layer added later cannot reintroduce it quietly.

_OPTIONAL_SECTIONS = ["formal", "properties", "simulation", "synth"]

_SECTION_LAYERS = [
    ("L2 formal", formal_equiv.prove),
    ("L2b properties", properties.check),
    ("L3a trace", compare_traces.compare),
    ("L3b waveform", compare_waveforms.compare),
    ("L4 synth", synth_compare.compare),
]


@pytest.fixture
def stripped_manifest():
    """GOOD with every optional section removed - nothing left to check."""
    man = yaml.safe_load(Path(GOOD).read_text(encoding="utf-8"))
    for key in _OPTIONAL_SECTIONS:
        man.pop(key, None)
    with tempfile.NamedTemporaryFile("w", suffix=".yml", dir=str(FIX),
                                     delete=False, encoding="utf-8") as fh:
        yaml.safe_dump(man, fh)
        path = fh.name
    yield path
    Path(path).unlink(missing_ok=True)


@pytest.mark.parametrize(("name", "fn"), _SECTION_LAYERS, ids=[n for n, _ in _SECTION_LAYERS])
def test_unconfigured_layer_never_reports_pass(name, fn, stripped_manifest):
    assert _run(fn, stripped_manifest) == N_A, f"{name} claimed a verdict it never earned"


def test_disabled_formal_does_not_produce_a_proof_verdict(stripped_manifest):
    # The user-facing consequence: switching the proof off (because it is too
    # expensive) must not hand back a verdict that says "equivalent".
    # L0 + L2 only: L0 needs no external tool, so the verdict is the same on a
    # bare machine as in CI and this test asserts on wording, not toolchain.
    out = _parity_out(stripped_manifest, "--only", "L0,L2")
    assert "L2   N/A" in out, out
    assert "proven modules are equivalent" not in out, out
    assert "NO formal proof ran" in out, out


def test_simulation_only_run_is_not_called_a_proof():
    # A manifest with sim layers but no `formal:` section still exits 0 - the
    # layers that ran did agree - but the wording must not claim a proof.
    man = yaml.safe_load(Path(GOOD).read_text(encoding="utf-8"))
    man.pop("formal", None)
    man.pop("properties", None)
    with tempfile.NamedTemporaryFile("w", suffix=".yml", dir=str(FIX),
                                     delete=False, encoding="utf-8") as fh:
        yaml.safe_dump(man, fh)
        path = fh.name
    try:
        out = _parity_out(path, "--only", "L3a")
        assert "RESULT: PASS" in out, out
        assert "simulation evidence only" in out, out
    finally:
        Path(path).unlink(missing_ok=True)


def test_orchestrator_rejects_broken_fixture():
    # End-to-end: the orchestrator must exit 1 (FAIL) on the broken fixture
    # (the trace/waveform layers catch the divergence even without yosys).
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "parity.py"), BAD],
                       capture_output=True, text=True, check=False)
    assert r.returncode == 1, f"expected FAIL exit 1, got {r.returncode}\n{r.stdout}\n{r.stderr}"


def _parity(*extra):
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "parity.py"), *extra],
                          capture_output=True, text=True,
                          check=False).returncode


def _parity_out(*extra):
    """Orchestrator stdout - for asserting on the WORDING of a verdict."""
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "parity.py"), *extra],
                       capture_output=True, text=True, check=False)
    return r.stdout + r.stderr


def test_cocotb_manifest_valid():
    # Schema-validate the cocotb fixture even if cocotb itself isn't installed.
    # The end-to-end cocotb run is exercised by the CI orchestrator step
    # (parity.py parity_cocotb.yml --strict) rather than here - pytest in a
    # mixed-toolchain environment runs into platform-specific GHDL/cocotb
    # quirks (e.g. mcode VHPI on Windows) that don't surface in the
    # orchestrator path on a Linux full-toolchain runner.
    assert _status(manifest_mod.run(COCOTB)) == PASS


def test_strict_evidence_gate_is_not_bypassed_by_expect():
    # A property-only run is INCOMPLETE by construction, so `--expect incomplete`
    # is the right assertion for it - but it must not become a way to accept an
    # L2b that proved nothing. --strict's refusal of a SKIPped/BOUNDED property
    # layer is evaluated BEFORE --expect, so the pair still fails without a
    # working solver. Outcome depends on the toolchain present, so derive it.
    out = _parity_out(GOOD, "--only", "L2b", "--expect", "incomplete")
    assert "EXPECT INCOMPLETE: OK" in out
    proved = "[L2b] PASS" in out
    rc = _parity(GOOD, "--only", "L2b", "--expect", "incomplete", "--strict")
    assert rc == (0 if proved else 1), out


def test_expect_flag_matches_and_mismatches():
    # --expect asserts the verdict: exit 0 on match, 1 on mismatch. Use L3a only
    # so the result is deterministic with just Icarus present.
    assert _parity(BAD, "--only", "L3a", "--expect", "fail") == 0
    assert _parity(BAD, "--only", "L3a", "--expect", "pass") == 1
    assert _parity(GOOD, "--only", "L3a", "--expect", "pass") == 0


# --- two clocks + generate-scoped state (Verilog golden, VHDL candidate) ------
TWOCLK = ROOT / "tests" / "fixtures" / "twoclk"
TWOCLK_GOOD = str(TWOCLK / "parity_good.yml")
TWOCLK_BADCLK = str(TWOCLK / "parity_badclk.yml")


def _with_clock_model(path, model):
    man = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    man["formal"]["clock_model"] = model
    with tempfile.NamedTemporaryFile("w", suffix=".yml", dir=str(TWOCLK),
                                     delete=False, encoding="utf-8") as fh:
        yaml.safe_dump(man, fh)
        return fh.name


def test_function_inputs_are_not_ports():
    # twoclk.v declares `function inv; input ...`. L0 used to count that
    # `input` as a module port and SKIP the cross-language interface check.
    assert _status(iface_check.check(TWOCLK_GOOD)) == PASS


def test_twoclk_good_formal_never_fails():
    # The RAM sits in generate block gen_b: Yosys names it gen_b.mem, GHDL
    # gen_b_mem. Without `rename -unescape` the two never pair, start from
    # independent contents, and this equivalent design FAILs.
    assert _run(formal_equiv.prove, TWOCLK_GOOD) in (PASS, SKIP)


def test_wrong_clock_domain_never_passes():
    # The candidate writes the RAM on clk_a instead of clk_b. Same logic per
    # flop, so only a proof that models clocks can see it.
    assert _run(formal_equiv.prove, TWOCLK_BADCLK) in (FAIL, SKIP)


def test_global_clock_model_is_labelled_unchecked():
    # Ablation: under the opt-in `global` model the wrong-clock candidate is
    # NOT caught (that was the default before) - so the clk2fflogic default is
    # what catches it, and a global-model verdict must say clocks went unchecked.
    path = _with_clock_model(TWOCLK_BADCLK, "global")
    try:
        res = parity._run_layer(formal_equiv.prove, path, "prove")
        if res.rollup() == SKIP:
            pytest.skip("formal toolchain not present")
        assert res.rollup() == PASS
        assert all("clock-domain/edge NOT checked" in item[2] for item in res.items), res.items
    finally:
        Path(path).unlink()


def test_unknown_clock_model_is_rejected():
    path = _with_clock_model(TWOCLK_GOOD, "bogus")
    try:
        assert _run(formal_equiv.prove, path) == FAIL
    finally:
        Path(path).unlink()


HIER_L4 = str(ROOT / "tests" / "fixtures" / "hier" / "parity_l4.yml")


def test_l4_counts_the_flattened_top():
    # hier is pure glue around a parameterized leaf. L4 used to take the first
    # module in `stat -json` - the $paramod leaf on the Verilog side, the
    # cell-less top on the VHDL side - and FAIL an equivalent pair, or count 0.
    res = parity._run_layer(synth_compare.compare, HIER_L4, "compare")
    if res.rollup() == SKIP:
        pytest.skip("ghdl/yosys not present")
    assert res.rollup() == PASS, res.items
    assert all("golden=0 " not in item[2] and "candidate=0 " not in item[2]
               for item in res.items), res.items


def test_l4_counts_kept_hierarchy():
    # flatten keeps (* keep_hierarchy *) modules; L4 counted only the top's
    # own cells (0 vs 0) and passed a 1-cell vs 3-cell leaf.
    res = parity._run_layer(synth_compare.compare,
                            str(ROOT / "tests" / "fixtures" / "l4kept" / "parity_bad.yml"),
                            "compare")
    if res.rollup() == SKIP:
        pytest.skip("yosys not present")
    assert res.rollup() == FAIL, res.items


def test_l4_top_matches_by_exact_name():
    # A kept child `L4case` used to be taken for the top `l4case`.
    res = parity._run_layer(synth_compare.compare,
                            str(ROOT / "tests" / "fixtures" / "l4kept" / "parity_case_bad.yml"),
                            "compare")
    if res.rollup() == SKIP:
        pytest.skip("yosys not present")
    assert res.rollup() == FAIL, res.items


def test_l4_totals_add_kept_submodules():
    mods = {"top": {"num_cells": 1, "num_wires": 2, "num_cells_by_type": {"leaf": 2, "$and": 1}},
            "leaf": {"num_cells": 3, "num_wires": 4, "num_cells_by_type": {"$or": 3}}}
    tot = synth_compare._totals(mods["top"], mods)
    assert tot["cells"] == 7 and tot["wires"] == 10


STRPARAM = ROOT / "tests" / "fixtures" / "strparam"


def test_string_parameter_good_passes_formal_and_synth():
    # MODE="ADD" is not the default: it must reach `chparam -set` on the
    # Verilog side and `-gMODE=ADD` on the GHDL side.
    for fn in (formal_equiv.prove, synth_compare.compare):
        assert _run(fn, str(STRPARAM / "parity_good.yml")) in (PASS, SKIP)


def test_string_parameter_reaches_both_sides():
    # The bad twin differs from the golden only when MODE="ADD". If either side
    # fell back to the "XOR" default the two would agree and this would PASS.
    assert _run(formal_equiv.prove, str(STRPARAM / "parity_bad.yml")) in (FAIL, SKIP)


@pytest.mark.parametrize("val", ['A"B', "A B", "A\\B", 1.5, [1]])
def test_unsafe_string_parameter_is_rejected(val):
    with pytest.raises((ValueError, TypeError)):
        languages.verilog_param_cmds("top", {"MODE": val, "TAG": "RUN"})
    with pytest.raises((ValueError, TypeError)):
        languages.ghdl_generic_args({"MODE": val}, {"mode"})


@pytest.mark.parametrize("val", ["1", "-3", "+1", "1_0", "1e1", "16#a#", ".5", "'1'", "",
                                 "true", "False", "10_100", "LF", "Run", "ADD"])
def test_string_needs_a_string_generic(val):
    # GHDL reads -g values by the generic's type (a number, a boolean, a
    # character, an enum literal); only a generic declared `string` takes
    # them as written.
    with pytest.raises(ValueError):
        languages.ghdl_generic_args({"MODE": val})
    with pytest.raises(ValueError):
        languages.ghdl_generic_args({"MODE": val}, {"other"})
    assert languages.ghdl_generic_args({"MODE": val}, {"mode"}) == [f"-gMODE={val}"]


def test_vhdl_string_generics(tmp_path):
    src = tmp_path / "e.vhd"
    src.write_text("library ieee; use ieee.std_logic_1164.all;\n"
                   "entity other is generic (Q : string := \"x\"); end;\n"
                   "entity e is\n  generic (\n    A, B : string := \"1;2\"\"\"; -- C : string\n"
                   "    NOTE : string := \"x; M : string;y\"; M : integer := 0;\n"
                   "    K : character := ';'; P : integer := t'(1) /* ; R : string */;\n"
                   "    N : integer := f(1, 2);\n    S : string(1 to 3) := \"abc\";\n"
                   "    T : string\n  );\n  port (y : out std_logic);\nend;\n",
                   encoding="utf-8")
    # Literals and comments never read as declarations; a constrained string
    # is left out (only stricter).
    gens = languages.vhdl_string_generics
    assert gens([str(src)], "e") == {"a", "b", "note", "t"}
    assert gens([str(src)], "other") == {"q"}
    assert gens([str(src)], "missing") == set()
    # A tick after a reserved word opens a character literal; after a name
    # it is an attribute tick or a qualifier.
    mask = languages._mask_vhdl
    assert mask("""c : character range '!' to '"' := '"'; s'length; t'('a')""") == (
        """c : character range '_' to '_' := '_'; s'length; t'('_')""")
    assert mask("y <= a when b else 'z'; x'range") == "y <= a when b else '_'; x'range"
    # A tick that is neither: give up.
    assert mask("a := + 'b;") is None
    # Unlexable text after the header does not matter; a redeclared `string`
    # anywhere does.
    bad = tmp_path / "bad.vhd"
    for extra, want in (('constant c : string := "open', {"a", "b", "note", "t"}),
                        ("\\ext\\", {"a", "b", "note", "t"}),
                        ("subtype string is integer;", set())):
        bad.write_text(src.read_text(encoding="utf-8") + extra + "\n", encoding="utf-8")
        assert gens([str(bad)], "e") == want, extra

    def one(body: str) -> set[str]:
        bad.write_bytes(body.encode("latin-1"))
        return gens([str(bad)], "t")

    # Inside the header, anything uncertain gives up: a tool directive, a
    # subprogram generic (its parameters hold ";"), an unterminated string.
    assert one("entity t is generic (S : string;\n`protect x; MODE : string;\n"
               "MODE : integer := 0); port (y : out bit); end;\n") == set()
    assert one("entity t is generic (function f(a : integer; MODE : string) return integer"
               " is g; MODE : integer := 0); port (y : out bit); end;\n") == set()
    assert one('entity t is generic (S : string := "x); port (y : out bit); end;\n') == set()
    # A second header (in a string, a comment or a protected region): give up.
    assert one('entity d is generic (N : string := "entity t is generic (MODE : string);");'
               " end;\nentity t is generic (MODE : integer := 0); end;\n") == set()
    # What precedes the header (PSL, directives) never changes how it reads.
    assert one("architecture a of d is begin assert always '\"' = c; end;\n"
               "entity t is generic (NOTE : string := \"x; MODE : string;y\";"
               " MODE : integer := 0); port (y : out bit); end;\n") == {"note"}
    # Latin-1 letters are kept, never dropped into another name.
    assert one("entity t is generic (M\xe9ODE : string; MODE : integer := 0);"
               " port (y : out bit); end;\n") == {"m\xe9ode"}


def test_string_parameter_is_never_coerced():
    cmds, suffix = languages.verilog_param_cmds("top", {"MODE": "ADD", "W": 3})
    assert cmds == ['chparam -set MODE "ADD" top', "chparam -set W 3 top"] and suffix == ""
    assert languages.ghdl_generic_args({"MODE": "ADD", "W": 3},
                                       {"mode"}) == ["-gMODE=ADD", "-gW=3"]


def test_numeric_looking_string_parameter_never_passes():
    # MODE="1" used to reach Verilog as the integer 1 (never equal to "1") and
    # VHDL as the string "1": the bad candidate matched the mis-set golden.
    assert _run(formal_equiv.prove,
                str(STRPARAM / "parity_numstr_bad.yml")) in (FAIL, SKIP)
    # MODE="+1": GHDL reads the integer 1, Verilog gets a string.
    assert _run(formal_equiv.prove,
                str(STRPARAM / "parity_numplus_bad.yml")) in (FAIL, SKIP)


def test_string_parameter_tricks_never_pass():
    # A ";" in a string default faked `MODE : string`; the plain word "LF"
    # reached a VHDL character generic as LF (10).
    for bad in ("parity_semicolon_bad.yml", "parity_char_bad.yml", "parity_charrange_bad.yml"):
        assert _run(formal_equiv.prove, str(STRPARAM / bad)) in (FAIL, SKIP), bad


# --- unread submodule outputs (GHDL's dangling <inst>_<port> nets) ------------
PORTNETS = ROOT / "tests" / "fixtures" / "portnets"


def _ghdl_major() -> int:
    try:
        out = subprocess.run([formal_equiv.tool("ghdl"), "--version"], capture_output=True,
                             text=True, check=False).stdout
    except OSError:
        return 0
    m = re.match(r"GHDL (\d+)\.", out)
    return int(m.group(1)) if m else 0


# GHDL 6 names the flattened nets differently and they collide in `flatten`,
# before the name pre-pass can see them: a false FAIL (BUG-042), never a false
# PASS. The tested toolchain is GHDL 4.1.
_GHDL6_PORTNETS = pytest.mark.xfail(
    condition=_ghdl_major() >= 6, strict=False,
    reason="BUG-042: GHDL 6 nets collide in flatten (false FAIL, not a false PASS)")


@_GHDL6_PORTNETS
def test_unread_submodule_output_still_pairs():
    # pn_mid never reads pn_leaf's cnt output. GHDL declares an undriven net
    # u_l_cnt for it, and `rename -unescape` used to hand that net the name of
    # the flattened register u_l.cnt: the register paired against nothing and
    # this equivalent design FAILed with 5 unproven cells.
    assert _run(formal_equiv.prove, str(PORTNETS / "parity_mid.yml")) in (PASS, SKIP)


@_GHDL6_PORTNETS
def test_colliding_unescaped_names_do_not_crash_yosys():
    # One level further down (pn_top) both colliding names need unescaping
    # (u_m.u_l_cnt, u_m.u_l.cnt) and Yosys 0.63 asserted in `rename -unescape`.
    assert _run(formal_equiv.prove, str(PORTNETS / "parity_top.yml")) in (PASS, SKIP)


def test_collision_fix_still_catches_a_divergence():
    # The collision renames may only drop pairing points, never hide a bug.
    assert _run(formal_equiv.prove, str(PORTNETS / "parity_top_bad.yml")) in (FAIL, SKIP)


def test_collision_renames_rule():
    # Deepest name wins, a top-level port always wins, losers go private.
    ren = dict(formal_equiv._collision_renames(
        ["u_l_cnt", "u_l.cnt", "u_m.u_l_q", "u_m.u_l.q", "u_q", "u.q", "solo"], {"u_q"}))
    assert set(ren) == {"u_l_cnt", "u_m.u_l_q", "u.q"}
    assert all(new.startswith("$") for new in ren.values())
    assert len(set(ren.values())) == len(ren)
    # Two ports in one group are left to Yosys untouched.
    assert formal_equiv._collision_renames(["a.b", "a_b"], {"a.b", "a_b"}) == []



# --- a yosys error in L2 is "could not run", never a divergence (BUG-037) ----
YERROR = ROOT / "tests" / "fixtures" / "yerror" / "parity_yerror.yml"


def test_yosys_error_is_incomplete_not_divergence():
    # The golden does not parse, so yosys stops before equiv_status. That is
    # no evidence either way: SKIP (INCOMPLETE, exit 77), not FAIL.
    assert _run(formal_equiv.prove, str(YERROR)) == SKIP
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "parity.py"), str(YERROR),
                        "--only", "L2"], capture_output=True, text=True, check=False)
    out = r.stdout + r.stderr
    assert r.returncode == 77
    assert "NOT equivalent" not in out
    # --strict must still refuse it.
    assert _parity(str(YERROR), "--only", "L2", "--strict") == 1


_PORTS = {"gold_i": "gold/a\n", "gold_o": "gold/y\n", "gate_i": "gate/a\n", "gate_o": "gate/y\n"}
_PROVEN = ("Found 3 $equiv cells in equiv:\n  Of those cells 3 are proven and 0 are unproven.\n"
           "  Equivalence successfully proven!\n")
_UNPROVEN = "Found 3 $equiv cells in equiv:\n  Of those cells 0 are proven and 3 are unproven.\n"
_SAT_OK = "SAT proof finished - no model found: SUCCESS!\n"
_SAT_FAIL = "SAT proof finished - model found: FAIL!\n"


_INDUCT_K2 = ("Found 3 unproven $equiv cells in module equiv:\n"
              "  Proving existence of base case for step 1. (10 clauses over 4 variables)\n"
              "  Proving induction step 1. (20 clauses over 8 variables)\n"
              "  Induction step failed. Incrementing number of time steps.\n"
              "  Proving existence of base case for step 2. (10 clauses over 4 variables)\n"
              "  Proving induction step 2. (20 clauses over 8 variables)\n"
              "  Proof for induction step holds. Entire workset of 3 cells proven!\n")


def _main_run(status=None, base=None, ports=_PORTS, log="", induct=_INDUCT_K2, miter=True):
    # One canned main yosys run (the whole log and each `tee -o` file's text,
    # None where the run never got), followed by the base run if `base` is set.
    got = dict.fromkeys(formal_equiv._LOGS)
    got.update(ports or {})
    got.update(status=status, induct=induct)
    runs = [(log, got, miter)]
    if base is not None:
        runs.append((log, {"base": base}, False))
    return runs


def _fake_yosys(monkeypatch, tmp_path, runs):
    # Drive _prove_yosys with canned yosys runs, in order. A main run with
    # `miter` leaves the base miter file behind, as the real one does.
    it = iter([r for group in runs for r in (group if isinstance(group, list) else [group])])
    scripts = []

    def run_logged(root, script, logs):
        scripts.append(script)
        log, got, miter = next(it)
        if miter:
            (tmp_path / "l2_basemiter.il").write_text("", encoding="utf-8")
        return log, got

    monkeypatch.setattr(formal_equiv, "_read_cmds", lambda *a, **k: [])
    monkeypatch.setattr(formal_equiv, "_list_names",
                        lambda *a, **k: ([], {"a": "i", "y": "o"}))
    monkeypatch.setattr(formal_equiv, "_run_logged", run_logged)
    st, detail = formal_equiv._prove_yosys(Path("."), {"golden": {}, "candidate": {}}, "t", "t",
                                           {}, {}, tmp_path, None, 8, 0, "clk2fflogic")
    _fake_yosys.scripts = scripts
    return st, detail


def _bounded(text, log=""):
    return (log, {"bounded": text}, False)


def test_yosys_crash_verdicts(monkeypatch, tmp_path):
    # An assert (or a crash with no ERROR line) before equiv_status -> SKIP.
    st, detail = _fake_yosys(monkeypatch, tmp_path, [_main_run(
        ports=None, log="ERROR: Assert `count_id(wire->name) == 0' failed", miter=False)])
    assert st == SKIP and "could not run" in detail and "count_id" in detail
    st, _ = _fake_yosys(monkeypatch, tmp_path,
                        [_main_run(ports=None, log="Segmentation fault", miter=False)])
    assert st == SKIP
    # Unproven cells, then the bounded miter dies -> SKIP, not FAIL.
    st, detail = _fake_yosys(monkeypatch, tmp_path, [_main_run(_UNPROVEN),
                                                     _bounded(None, "ERROR: out of memory")])
    assert st == SKIP and "bounded check could not run" in detail
    # A real counterexample is still a FAIL, even if its trace does not parse.
    st, _ = _fake_yosys(monkeypatch, tmp_path, [_main_run(_UNPROVEN), _bounded(_SAT_FAIL)])
    assert st == FAIL


# --- L2 base case: induction alone never checks the initial state -------------
FIXTURES = ROOT / "tests" / "fixtures"
INITVAL = FIXTURES / "initval"


def test_base_case_verdicts(monkeypatch, tmp_path):
    fy = _fake_yosys
    # Induction closed at step 2 and the base case holds for 3 steps -> PASS.
    st, detail = fy(monkeypatch, tmp_path, [_main_run(_PROVEN, _SAT_OK)])
    assert st == PASS and "3 steps" in detail and "-seq 3 " in fy.scripts[-1]
    # Induction closed but the sides disagree from the initial state -> FAIL.
    st, detail = fy(monkeypatch, tmp_path, [_main_run(_PROVEN, _SAT_FAIL)])
    assert st == FAIL and "initial state" in detail
    # Yosys died in the base check, or never wrote the miter -> SKIP, never PASS.
    assert fy(monkeypatch, tmp_path, [_main_run(_PROVEN, "ERROR: out of memory")])[0] == SKIP
    assert fy(monkeypatch, tmp_path, [_main_run(_PROVEN, miter=False)])[0] == SKIP
    # Verdict text anywhere else in the log (a file name, a $display) never counts.
    log = "Equivalence successfully proven!\n" + _SAT_OK
    st, _ = fy(monkeypatch, tmp_path, [_main_run(_UNPROVEN, log=log), _bounded(None)])
    assert st != PASS
    assert fy(monkeypatch, tmp_path, [_main_run(None, log=log, miter=False)])[0] == SKIP
    # The verdict must be a whole line of equiv_status's own output.
    st, _ = fy(monkeypatch, tmp_path, [_main_run(
        _UNPROVEN + "  Unproven $equiv x: Equivalence successfully proven!_gold\n"),
        _bounded(None)])
    assert st != PASS


def test_base_depth_follows_the_induction():
    steps = formal_equiv._induct_steps
    assert steps(_INDUCT_K2, 20) == 2
    # Nothing left for equiv_induct (equiv_simple, one step) -> 1.
    assert steps("No selected unproven $equiv cells found in equiv.\n", 20) == 1
    # The per-cell fallback after the last step assumes every step.
    fallback = _INDUCT_K2.replace("  Proof for induction step holds. Entire workset of 3 "
                                  "cells proven!\n", "  Trying to prove $equiv for x: success!\n")
    assert steps(fallback, 20) == 20
    # Unrecognised or missing output: every step.
    assert steps("", 20) == 20
    assert steps(None, 20) == 20


def test_initial_values_good_passes():
    assert _run(formal_equiv.prove, str(INITVAL / "parity_good.yml")) in (PASS, SKIP)


def test_initial_value_mismatch_never_passes():
    # Golden counter starts at 0, candidate at 1: y rises one clock early, 254
    # clocks in. Induction closes at depth 4 because it assumes the paired
    # counters already agree; only the base case sees that they never did.
    assert _run(formal_equiv.prove, str(INITVAL / "parity_bad.yml")) in (FAIL, SKIP)


def test_uninitialised_constant_flop_starts_at_zero():
    # `reg y; always @(posedge c) y <= 1;` starts at 0, the candidate at 1.
    # opt used to fold the golden flop into the constant before zinit ran.
    assert _run(formal_equiv.prove,
                str(FIXTURES / "constff" / "parity_bad.yml")) in (FAIL, SKIP)


def test_file_name_cannot_impersonate_the_verdict():
    # The golden file is named "Equivalence successfully proven!.v"; Yosys
    # prints that name while parsing, and induction did not close.
    assert _run(formal_equiv.prove,
                str(FIXTURES / "verdict" / "parity_bad.yml")) in (FAIL, SKIP)


def test_two_vhdl_sides_get_their_own_netlists():
    # Same top name on both sides: the candidate's netlist used to overwrite
    # the golden's, and the candidate was compared with itself.
    assert _run(formal_equiv.prove,
                str(FIXTURES / "vhdl2" / "parity_bad.yml")) in (FAIL, SKIP)


# --- top-level ports are never renamed, and must correspond -------------------
ESCPORT = FIXTURES / "escport"


def test_escaped_port_is_never_demoted():
    # The golden output \genblk1.g.a_b_c looks like a wrapper scope. Stripping
    # it used to make it lose a collision to the internal wire \g_a.b.c, and
    # the candidate's g_a_b_c was then compared with that wire: a PASS that
    # never looked at the real output.
    assert _run(formal_equiv.prove, str(ESCPORT / "parity_bad.yml")) in (FAIL, SKIP)


def test_colliding_ports_never_pass():
    # Golden outputs \a.b and a_b unescape to one name; the candidate has only
    # a_b. Yosys renamed \a.b to a_b_1, which paired with a candidate wire.
    assert _run(formal_equiv.prove,
                str(FIXTURES / "portclash" / "parity_bad.yml")) in (FAIL, SKIP)


def test_swapped_port_directions_never_pass():
    assert _run(formal_equiv.prove,
                str(FIXTURES / "portdir" / "parity_bad.yml")) in (FAIL, SKIP)


def test_inout_ports_never_pass():
    # equiv_make treats an inout as an output and its external drive as x:
    # y = a vs y = b used to PASS.
    assert _run(formal_equiv.prove,
                str(FIXTURES / "inout" / "parity_bad.yml")) in (FAIL, SKIP)


def test_ports_are_never_renamed():
    ports = {"genblk1.g.a_b_c": "o"}
    wires = ["genblk1.g.a_b_c", "g_a.b.c"]
    ren = formal_equiv._prepass_renames((wires, ports), (["g_a_b_c"], {"g_a_b_c": "o"}))
    assert all(old not in ports for old, _ in ren)
    assert formal_equiv._scope_renames(wires, ["g_a_b_c"], ports) == []


def test_port_mismatch_rule():
    pm = formal_equiv._port_mismatch
    assert pm(([], {"genblk1.g.a_b_c": "o"}), ([], {"g_a_b_c": "o"}))
    assert pm(([], {"a.b": "o", "y": "o"}), ([], {"a_b": "o", "y": "o"})) == ""
    assert "collide" in pm(([], {"a.b": "o", "a_b": "o"}), ([], {"a_b": "o"}))
    assert "directions" in pm(([], {"a": "i", "y": "o"}), ([], {"a": "o", "y": "i"}))
    # The ports equiv_make really saw, after every rename.
    fp = formal_equiv._final_port_mismatch
    assert fp(dict(_PORTS)) == ""
    assert fp({**_PORTS, "gate_o": "gate/y\ngate/a_b_1\n"})
    assert fp({**_PORTS, "gate_i": None}) is None


def test_eqy_engine_never_passes():
    man = yaml.safe_load(Path(GOOD).read_text(encoding="utf-8"))
    man["formal"]["engine"] = "eqy"
    with tempfile.NamedTemporaryFile("w", suffix=".yml", dir=str(FIX),
                                     delete=False, encoding="utf-8") as fh:
        yaml.safe_dump(man, fh)
    try:
        assert _run(formal_equiv.prove, fh.name) == SKIP
    finally:
        Path(fh.name).unlink()


# --- Yosys's else-if wrapper scopes (genblk<N>) -------------------------------
GENSCOPE = ROOT / "tests" / "fixtures" / "genscope"


def test_else_if_generate_state_pairs():
    # Yosys names the later branches of an if / else if / else generate chain
    # genblk1.gen_b.* (and genblk1.gen_b.genblk1.gen_y.* nested); GHDL names
    # them gen_b_*. Without the scope rule cnt never paired and this
    # equivalent design FAILed on every config but the first branch.
    assert _run(formal_equiv.prove, str(GENSCOPE / "parity_good.yml")) in (PASS, SKIP)


def test_scope_rule_still_catches_a_divergence():
    # The bug sits in the nested gen_y branch, behind two wrapper scopes.
    assert _run(formal_equiv.prove, str(GENSCOPE / "parity_bad.yml")) in (FAIL, SKIP)


def test_scope_renames_rule():
    gate = ["gen_a_r", "gen_b_gen_y_r", "gen_c_r", "gen_q_r", "genblk1_g2_r"]
    ren = dict(formal_equiv._scope_renames(
        ["gen_a.r",                      # first branch: no wrapper
         "genblk1.gen_b.genblk1.gen_y.r",  # nested: both wrappers go
         "genblk1.gen_c.r",
         "genblk2.r",                    # unnamed block, no named scope inside
         "genblk1.genblk1.g2.r",         # real unnamed scope + wrapper
         "genblk3.gen_q.r",              # stripped only if the other side wants it
         "genblk4.gen_z.r"],             # other side has no gen_z_*: left alone
        gate))
    assert ren == {"genblk1.gen_b.genblk1.gen_y.r": "gen_b.gen_y.r",
                   "genblk1.gen_c.r": "gen_c.r",
                   "genblk1.genblk1.g2.r": "genblk1.g2.r",
                   "genblk3.gen_q.r": "gen_q.r"}
    # Two scopes that would merge into one name: neither is stripped.
    assert formal_equiv._scope_renames(["genblk1.gen_x.a", "genblk2.gen_x.b"],
                                       ["gen_x_a", "gen_x_b"]) == []
    # The stripped scope already exists on this side: left alone.
    assert formal_equiv._scope_renames(["gen_x.a", "genblk1.gen_x.b"], ["gen_x_b"]) == []
    # The other side uses the wrapper's name itself: left alone.
    assert formal_equiv._scope_renames(["genblk1.gen_x.a"], ["genblk1_gen_x_a"]) == []
    # Two wires that would end up with one name: neither is renamed.
    assert formal_equiv._scope_renames(["genblk1.g.h.r", "genblk1.g.genblk1.h.r"],
                                       ["g_h_r"]) == []

if __name__ == "__main__":
    sys.exit(pytest.main([str(Path(__file__)), "-v"]))
