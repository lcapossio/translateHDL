# SPDX-License-Identifier: MIT
# Copyright (C) 2026-2027 Leonardo Capossio - bard0 design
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
import latch_check  # noqa: E402
import lint  # noqa: E402
import manifest as manifest_mod  # noqa: E402
import parity  # noqa: E402
import properties  # noqa: E402
import sv_ast  # noqa: E402
import synth_compare  # noqa: E402
from _common import (  # noqa: E402
    BOUNDED,
    FAIL,
    INFO,
    N_A,
    PASS,
    SKIP,
    have,
    resolve_include_dirs,
    resolve_sources,
    simulation_side,
    tool,
)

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
        out = _parity_out(path, "--only", "L2b")    # no property was violated
        assert "RESULT: ERROR" in out and "violated" not in out, out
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
    # bare machine as in CI. L0 compares ports, which is no evidence either.
    out = _parity_out(stripped_manifest, "--only", "L0,L2")
    assert "L2   N/A" in out, out
    assert "proven modules are equivalent" not in out, out
    assert "RESULT: INCOMPLETE" in out and "Not a proof" in out, out


def test_simulation_only_run_is_not_called_a_proof():
    # A manifest with sim layers but no `formal:` section: the layers that ran
    # did agree, but that is no PASS, and no exit 0.
    man = yaml.safe_load(Path(GOOD).read_text(encoding="utf-8"))
    man.pop("formal", None)
    man.pop("properties", None)
    with tempfile.NamedTemporaryFile("w", suffix=".yml", dir=str(FIX),
                                     delete=False, encoding="utf-8") as fh:
        yaml.safe_dump(man, fh)
        path = fh.name
    try:
        out = _parity_out(path, "--only", "L3a")
        assert "RESULT: SIMULATED" in out, out
        assert "simulation evidence only" in out, out
        assert _parity(path, "--only", "L3a") == 77
        assert _parity(path, "--only", "L3a", "--strict") == 1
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
    assert _parity(GOOD, "--only", "L3a", "--expect", "simulated") == 0
    assert _parity(GOOD, "--only", "L3a", "--expect", "pass") == 1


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
    assert res.rollup() == INFO and "beyond" not in str(res.items), res.items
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
    assert res.rollup() == INFO and "golden=1 candidate=3 " in res.items[0][2], res.items


def test_l4_top_matches_by_exact_name():
    # A kept child `L4case` used to be taken for the top `l4case`.
    res = parity._run_layer(synth_compare.compare,
                            str(ROOT / "tests" / "fixtures" / "l4kept" / "parity_case_bad.yml"),
                            "compare")
    if res.rollup() == SKIP:
        pytest.skip("yosys not present")
    assert res.rollup() == INFO and "golden=0 candidate=1 " in res.items[0][2], res.items


def test_l4_totals_add_kept_submodules():
    mods = {"top": {"num_cells": 1, "num_wires": 2, "num_cells_by_type": {"leaf": 2, "$and": 1}},
            "leaf": {"num_cells": 3, "num_wires": 4, "num_cells_by_type": {"$or": 3}}}
    tot = synth_compare._totals(mods["top"], mods)
    assert tot["cells"] == 7 and tot["wires"] == 10


STRPARAM = ROOT / "tests" / "fixtures" / "strparam"


def test_string_parameter_good_passes_formal_and_synth():
    # MODE="ADD" is not the default: it must reach the parent of the top on the
    # Verilog side and `-gMODE=ADD` on the GHDL side.
    for fn, want in ((formal_equiv.prove, PASS), (synth_compare.compare, INFO)):
        assert _run(fn, str(STRPARAM / "parity_good.yml")) in (want, SKIP)


def test_string_parameter_reaches_both_sides():
    # The bad twin differs from the golden only when MODE="ADD". If either side
    # fell back to the "XOR" default the two would agree and this would PASS.
    assert _run(formal_equiv.prove, str(STRPARAM / "parity_bad.yml")) in (FAIL, SKIP)


@pytest.mark.parametrize("val", ['A"B', "A B", "A\\B", "café", "A\x07", "A\x7f", 1.5, [1]])
def test_unsafe_string_parameter_is_rejected(val):
    with pytest.raises((ValueError, TypeError)):
        languages.verilog_param_cmds("top", {"MODE": val, "TAG": "RUN"})
    with pytest.raises((ValueError, TypeError)):
        languages.ghdl_generic_args({"MODE": val}, {"mode": "string"})


@pytest.mark.parametrize("val", ["1", "-3", "+1", "1_0", "1e1", "16#a#", ".5", "'1'", "",
                                 "true", "False", "10_100", "LF", "Run", "ADD"])
def test_string_needs_a_string_generic(val):
    # GHDL reads -g values by the generic's type (a number, a boolean, a
    # character, an enum literal); only a generic declared `string` takes
    # them as written.
    with pytest.raises(ValueError):
        languages.ghdl_generic_args({"MODE": val})
    with pytest.raises(ValueError):
        languages.ghdl_generic_args({"MODE": val}, {"other": "string", "mode": "integer"})
    assert languages.ghdl_generic_args({"MODE": val}, {"mode": "string"}) == [f"-gMODE={val}"]


def test_verilog_include_beside_the_source(tmp_path):
    # Yosys resolves `include next to the including file; Icarus must too,
    # or L1/L3 fail on RTL the formal layers read fine.
    if not have("iverilog"):
        pytest.skip("iverilog not present")
    rtl = tmp_path / "rtl"
    rtl.mkdir()
    (rtl / "w.vh").write_text("`define W 4\n")
    (rtl / "m.v").write_text('`include "w.vh"\nmodule m(output wire [`W-1:0] y);\n'
                             "assign y = 0;\nendmodule\n")
    root = tmp_path / "manifests"
    root.mkdir()
    # The paths the layers really pass: resolve_sources' OS-native ones
    # (backslashed on Windows, where -grelative-include needs them slashed).
    languages.Verilog().lint(root, resolve_sources(root, ["../rtl/m.v"]))


def test_verilog_include_dirs(tmp_path):
    # A generated header outside the RTL directory: the side's include_dirs
    # reach Icarus (L1/L3) and Yosys (L1/L2/L4) alike. The manifest sits
    # under a path with a space: Yosys gets the include directory relative
    # to it, because it splits an -I value at whitespace even when quoted.
    if not (have("iverilog") and have("yosys")):
        pytest.skip("iverilog or yosys not present")
    tmp_path = tmp_path / "check out"
    gen, rtl = tmp_path / "gen", tmp_path / "rtl"
    gen.mkdir(parents=True)
    rtl.mkdir()
    (gen / "c.vh").write_text("localparam integer W = 4;\n")
    (rtl / "m.v").write_text('module m(output wire [3:0] y);\n`include "c.vh"\n'
                             "assign y = W;\nendmodule\n")
    side = {"language": "verilog", "top": "m", "sources": ["rtl/m.v"], "include_dirs": ["gen"]}
    incs = resolve_include_dirs(tmp_path, side)
    assert incs == [str(gen)]
    with pytest.raises(subprocess.CalledProcessError):
        languages.Verilog().lint(tmp_path, ["rtl/m.v"])
    languages.Verilog().lint(tmp_path, ["rtl/m.v"], include_dirs=incs)
    cmds = languages.Verilog().yosys_read(tmp_path, "m", ["rtl/m.v"], include_dirs=incs)
    assert cmds[0] == "read_verilog -Igen rtl/m.v"
    subprocess.run([tool("yosys"), "-q", "-p", "; ".join(cmds)], check=True, cwd=tmp_path)


def test_icarus_reads_each_files_own_header(tmp_path):
    # Two source directories with a header of the same name: Yosys reads
    # each file's own, so Icarus must too (not the first -I match for all).
    if not (have("iverilog") and have("vvp")):
        pytest.skip("iverilog not present")
    for sub, val in (("a", 1), ("b", 2)):
        (tmp_path / sub).mkdir()
        (tmp_path / sub / "h.vh").write_text(f"`define V {val}\n")
        (tmp_path / sub / f"m{sub}.v").write_text(
            f'`include "h.vh"\nmodule m{sub}(output wire [1:0] y);\nassign y = `V;\nendmodule\n')
    (tmp_path / "tb.v").write_text(
        "module tb; wire [1:0] a, b; ma ua(a); mb ub(b);\n"
        'initial #1 $display("A=%0d B=%0d", a, b); endmodule\n')
    out = languages.Verilog().simulate(
        tmp_path, "tb", resolve_sources(tmp_path, ["a/ma.v", "b/mb.v", "tb.v"]))
    assert "A=1 B=2" in out, out


def test_include_dirs_refused_outside_the_manifest_layer(tmp_path):
    # `--only` skips the manifest layer, so the resolver checks for itself.
    (tmp_path / "gen").mkdir()
    (tmp_path / "sp ace").mkdir()
    with pytest.raises(ValueError, match="not Verilog"):
        resolve_include_dirs(tmp_path, {"language": "vhdl", "include_dirs": ["gen"]})
    with pytest.raises(ValueError, match="list"):
        resolve_include_dirs(tmp_path, {"language": "verilog", "include_dirs": "gen"})
    with pytest.raises(ValueError, match="whitespace"):
        resolve_include_dirs(tmp_path, {"language": "verilog", "include_dirs": ["sp ace"]})
    with pytest.raises(FileNotFoundError):
        resolve_include_dirs(tmp_path, {"language": "verilog", "include_dirs": ["nope"]})
    assert resolve_include_dirs(tmp_path, {"language": "verilog"}) == []


def test_include_dirs_manifest_check(tmp_path):
    (tmp_path / "gen").mkdir()
    (tmp_path / "sp ace").mkdir()
    (tmp_path / "m.v").write_text("module m; endmodule\n")
    (tmp_path / "m.vhd").write_text("")

    def check(golden: dict) -> tuple[str, str]:
        man = {"golden": {"top": "m", **golden},
               "candidate": {"language": "verilog", "top": "m", "sources": ["m.v"]}}
        hits = [(st, d) for tag, st, d in manifest_mod.validate(man, tmp_path)
                if tag == "golden include_dirs"]
        assert len(hits) == 1
        return hits[0]

    assert check({"language": "verilog", "sources": ["m.v"], "include_dirs": ["gen"]})[0] == PASS
    st, detail = check({"language": "verilog", "sources": ["m.v"], "include_dirs": ["nope"]})
    assert st == FAIL and "not found" in detail
    st, detail = check({"language": "verilog", "sources": ["m.v"], "include_dirs": "gen"})
    assert st == FAIL and "list" in detail
    st, detail = check({"language": "verilog", "sources": ["m.v"], "include_dirs": ["sp ace"]})
    assert st == FAIL and "whitespace" in detail
    st, detail = check({"language": "vhdl", "sources": ["m.vhd"], "include_dirs": ["gen"]})
    assert st == FAIL and "not Verilog" in detail


def test_simulation_sides_inherit_include_dirs(tmp_path):
    # L3 reads its sides from the simulation section; the RTL they include
    # is the top-level side's, so its include_dirs apply unless restated.
    (tmp_path / "gen").mkdir()
    (tmp_path / "own").mkdir()
    (tmp_path / "m.v").write_text("module m; endmodule\n")
    (tmp_path / "m.vhd").write_text("")
    man = {
        "golden": {"language": "verilog", "top": "m", "sources": ["m.v"],
                   "include_dirs": ["gen"]},
        "candidate": {"language": "vhdl", "top": "m", "sources": ["m.vhd"]},
        "simulation": {"trace": {
            "golden": {"language": "verilog", "top": "m", "sources": ["m.v"]},
            "candidate": {"language": "vhdl", "top": "m", "sources": ["m.vhd"]}}},
    }
    spec = man["simulation"]["trace"]
    assert simulation_side(man, spec, "golden")["include_dirs"] == ["gen"]
    assert "include_dirs" not in simulation_side(man, spec, "candidate")
    assert "include_dirs" not in spec["golden"]          # the manifest is untouched
    spec["golden"]["include_dirs"] = ["own"]
    assert simulation_side(man, spec, "golden")["include_dirs"] == ["own"]
    # A simulation side's own include_dirs is checked like a top-level one.
    spec["golden"]["include_dirs"] = ["nope"]
    hits = [(st, d) for tag, st, d in manifest_mod.validate(man, tmp_path)
            if tag == "simulation.trace.golden include_dirs"]
    assert len(hits) == 1 and hits[0][0] == FAIL and "not found" in hits[0][1]


def test_include_dirs_through_the_ladder(tmp_path):
    # End to end: a header from include_dirs reaches lint, the formal proof
    # and synthesis. Pointing the candidate at a header with another value
    # must make the proof FAIL, which shows L2 really read the header from
    # include_dirs.
    if not (have("iverilog") and have("yosys")):
        pytest.skip("iverilog or yosys not present")
    root = tmp_path
    for sub, step in (("gen", 1), ("gen2", 2)):
        (root / sub).mkdir(parents=True)
        (root / sub / "step.vh").write_text(f"localparam [3:0] STEP = {step};\n")
    (root / "rtl").mkdir()
    for name in ("gold", "cand"):
        (root / "rtl" / f"{name}.v").write_text(
            "module ctr(input wire clk, input wire rst, output reg [3:0] q);\n"
            '`include "step.vh"\n'
            "always @(posedge clk) if (rst) q <= 4'd0; else q <= q + STEP;\n"
            "endmodule\n")

    def manifest(cand_gen: str) -> Path:
        man = {
            "version": 1, "name": "incdirs",
            "golden": {"language": "verilog", "top": "ctr", "sources": ["rtl/gold.v"],
                       "include_dirs": ["gen"]},
            "candidate": {"language": "verilog", "top": "ctr", "sources": ["rtl/cand.v"],
                          "include_dirs": [cand_gen]},
            "interface": {"top": "ctr"},
            "formal": {"enabled": True, "engine": "yosys", "induct_depth": 4,
                       "modules": [{"name": "ctr", "param_sets": [{}]}]},
            "synth": {"enabled": True},
        }
        path = root / f"parity_{cand_gen}.yml"
        path.write_text(yaml.safe_dump(man, sort_keys=False))
        return path

    out = _parity_out(str(manifest("gen")), "--only", "MAN,L1,L2,L4", "--strict")
    assert "RESULT: PASS" in out, out
    assert all(re.search(rf"^  {tag}\s+PASS", out, re.MULTILINE) for tag in ("L1", "L2")), out
    assert re.search(r"^  L4\s+INFO", out, re.MULTILINE), out
    out = _parity_out(str(manifest("gen2")), "--only", "MAN,L1,L2")
    assert re.search(r"^  L1\s+PASS", out, re.MULTILINE) and re.search(r"^  L2\s+FAIL", out, re.MULTILINE), out


def test_vhdl_string_generics(tmp_path):
    # The type comes from GHDL's analysed tree, never from reading the text:
    # comments, literals, directives and odd line ends cannot fake one.
    if not have("ghdl"):
        pytest.skip("ghdl not present")

    def gens(body: bytes, top: str = "t") -> set[str]:
        src = tmp_path / "g.vhd"
        src.write_bytes(body)
        kinds = languages.vhdl_generics(tmp_path, [src.name], top, "08")
        return {name for name, kind in kinds.items() if kind == "string"}

    tail = b" port (y : out bit); end;\narchitecture a of t is begin y <= '0'; end;\n"
    assert gens(b"entity t is generic (A, B : string := \"1;2\"; S : string(1 to 3) := \"abc\";"
                b" N : integer := 0; T : string);" + tail) == {"a", "b", "t"}
    # A ";" in a default, a character range, a comment ended by CR, VT or FF:
    # MODE is the integer GHDL sees.
    assert gens(b"entity t is generic (NOTE : string := \"x; MODE : string;y\";"
                b" MODE : integer := 0);" + tail) == {"note"}
    assert gens(b"entity t is generic (C : character range '!' to '\"' := '!'; NOTE : string :="
                b" \"x; MODE : string;y\"; MODE : integer := 0);" + tail) == {"note"}
    for eol in (b"\r", b"\x0b", b"\x0c"):
        assert gens(b"entity t is generic (MODE : -- c" + eol + b"integer := 0; NOTE :\n"
                    b"string := \"x\");" + tail) == {"note"}, eol
    # A decoy header in a comment changes nothing.
    assert gens(b"-- entity t is generic (MODE : string);\n"
                b"entity t is generic (MODE : integer := 0);" + tail) == set()
    # An unconstrained subtype of STRING is STRING to GHDL too.
    assert gens(b"package p is subtype s is string; end;\nuse work.p.all;\n"
                b"entity t is generic (MODE : s);" + tail) == {"mode"}
    # Extended identifiers are case-sensitive: \MODE\ (a string) is not
    # \mode\ (an integer). Neither counts.
    assert gens(b"entity t is generic (\\MODE\\ : string := \"x\"; \\mode\\ : integer := 0;"
                b" S : string);" + tail) == {"s"}
    # An extended top: nothing. The basic top t is not the extended \T\.
    assert gens(b"entity t is generic (MODE : string);" + tail, "\\t\\") == set()
    assert gens(b"entity \\T\\ is generic (MODE : integer := 0); port (y : out bit); end;\n"
                b"entity t is generic (MODE : string);" + tail) == {"mode"}
    # A design GHDL rejects, or a missing top: nothing (only stricter).
    assert gens(b"entity t is generic (MODE : string) port;" + tail) == set()
    assert gens(b"entity t is generic (MODE : string);" + tail, "missing") == set()


def test_string_parameter_is_never_coerced():
    assert '; top #(.MODE("ADD"), .W(3)) dut ()' in languages.verilog_param_cmds("top", {"MODE": "ADD", "W": 3})[0]
    assert languages.ghdl_generic_args({"MODE": "ADD", "W": 3},
                                       {"mode": "string"}) == ["-gMODE=ADD", "-gW=3"]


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


def test_unread_submodule_output_still_pairs():
    # pn_mid never reads pn_leaf's cnt output. GHDL declares an undriven net
    # u_l_cnt for it, and `rename -unescape` used to hand that net the name of
    # the flattened register u_l.cnt: the register paired against nothing and
    # this equivalent design FAILed with 5 unproven cells.
    assert _run(formal_equiv.prove, str(PORTNETS / "parity_mid.yml")) in (PASS, SKIP)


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


_NO_LOOPS = "Found and reported 0 problems.\n"


def _main_run(status=None, base=None, ports=_PORTS, log="", induct=_INDUCT_K2, miter=True, loops=_NO_LOOPS):
    # One canned main yosys run (the whole log and each `tee -o` file's text,
    # None where the run never got), followed by the base run if `base` is set.
    got = dict.fromkeys(formal_equiv._LOGS)
    got.update(ports or {})
    got.update(status=status, induct=induct, loops=loops)
    runs = [(log, got, miter)]
    if base is not None:
        runs.append((log, {"base": base}, False))
    return runs


def _fake_yosys(monkeypatch, tmp_path, runs, may_be_x=False, bounded_depth=0):
    # Drive _prove_yosys with canned yosys runs, in order. A main run with
    # `miter` leaves the base miter file behind, as the real one does.
    it = iter([r for group in runs for r in (group if isinstance(group, list) else [group])])
    scripts = []

    def run_logged(root, script, logs, timeout=None):
        scripts.append(script)
        log, got, miter = next(it)
        if miter:
            (tmp_path / "l2_basemiter.il").write_text("", encoding="utf-8")
        return log, got

    monkeypatch.setattr(formal_equiv, "_read_cmds", lambda *a, **k: [])
    monkeypatch.setattr(formal_equiv, "_list_names",
                        lambda *a, **k: ([], {"a": "i", "y": "o"}))
    monkeypatch.setattr(formal_equiv, "_run_logged", run_logged)
    monkeypatch.setattr(formal_equiv, "_same_source", lambda *a: False)
    monkeypatch.setattr(formal_equiv.netlist_check, "problems", lambda *a: ("", ""))
    monkeypatch.setattr(formal_equiv.netlist_check, "makes_x", lambda *a: may_be_x)
    monkeypatch.setattr(formal_equiv.netlist_check, "undriven", lambda *a: [])
    side = {"language": "verilog", "sources": []}
    st, detail, _ = formal_equiv._prove_yosys(Path("."), {"golden": side, "candidate": side}, "t", "t",
                                              {}, {}, tmp_path, None, 8, bounded_depth, "clk2fflogic")
    _fake_yosys.scripts = scripts
    return st, detail


def _apart(text, loops=_NO_LOOPS):
    return ("", {"apart": text, "apart_loops": loops}, False)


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
    # Induction closed but the sides disagree from the initial state -> FAIL if
    # an output shows it within the depth; else nothing is refuted.
    for shown, want in ((_SAT_FAIL, FAIL), (_SAT_OK, SKIP)):
        st, detail = fy(monkeypatch, tmp_path, [_main_run(_PROVEN, _SAT_FAIL), _bounded(shown),
                                                _bounded(shown)])
        assert st == want and "initial state" in detail
    # A loop through the $equiv cells proves anything. Only a proof without them counts, and
    # only if it has no loop either; else the bounded search decides.
    loop = "Warning: found logic loop in module equiv:\n" + _NO_LOOPS
    closed = "Induction step proven: SUCCESS!\n"
    st, detail = fy(monkeypatch, tmp_path, [_main_run(_PROVEN, loops=loop), _apart(closed)])
    assert st == PASS and "every name" in detail
    # With x on both sides, it also has to be proven harmless.
    st, detail = fy(monkeypatch, tmp_path, [_main_run(_PROVEN, loops=loop), _apart(closed), *(
        ("", got, False) for got in ({"known": None}, {"known": None}, {"x": closed}))], may_be_x=True)
    assert st == PASS and "x only where the golden is" in detail
    for apart in (_apart(closed, loop), _apart(closed, None), _apart(None), _apart("Reached maximum number of steps")):
        for shown, want in ((_SAT_FAIL, FAIL), (_SAT_OK, SKIP)):
            st, detail = fy(monkeypatch, tmp_path, [_main_run(_PROVEN, loops=loop), apart,
                                                    _bounded(shown), _bounded(shown)])
            assert st == want and "form a loop" in detail
    assert fy(monkeypatch, tmp_path, [_main_run(_PROVEN, loops=None)])[0] == SKIP
    # ... and no verdict if that could not be looked for.
    st, detail = fy(monkeypatch, tmp_path, [_main_run(_PROVEN, _SAT_FAIL), _bounded(None)])
    assert st == SKIP
    # The candidate may be x: PASS only with a proof that knows x.
    main, proven = _main_run(_PROVEN, _SAT_OK), "Induction step proven: SUCCESS!\n"

    def never_x(said):
        return "", {"known": said}, False

    def only_with_golden(said):
        return "", {"x": said}, False

    # Either no side ever is, or the candidate only where the golden is. The
    # golden may also have an x as long as no condition has.
    for runs in ([never_x(proven), never_x(proven)], [never_x(None), never_x(proven), never_x(proven)],
                 [never_x(None), never_x(None), only_with_golden(proven)],
                 [never_x(proven), never_x(None), only_with_golden(proven)]):
        assert fy(monkeypatch, tmp_path, [main, *runs], True)[0] == PASS
    # One side alone proves nothing.
    st, _ = fy(monkeypatch, tmp_path, [main, never_x(proven), never_x(_SAT_OK), only_with_golden(None),
                                       _bounded(_SAT_OK), _bounded(_SAT_OK)], True)
    assert st == SKIP
    for said in (None, _SAT_OK, "Reached maximum number of time steps -> proof failed.\n"):
        # A difference counts if it is there without conditions as simulated too:
        # that rule can turn an x one front end passes on into a wrong value.
        for shown, confirmed, want in ((_SAT_FAIL, _SAT_FAIL, FAIL), (_SAT_FAIL, _SAT_OK, SKIP),
                                       (_SAT_FAIL, None, SKIP), (_SAT_OK, None, SKIP)):
            st, _ = fy(monkeypatch, tmp_path, [
                main, never_x(said), never_x(said), only_with_golden(said), _bounded(_SAT_OK),
                _bounded(shown), _bounded(confirmed)], True)
            assert st == want
    # A search that knows x and takes too long is tried once more, less deep.
    # What that one shows is all the verdict may claim.
    for plain, short, want in ((_SAT_OK, _SAT_OK, BOUNDED), (_SAT_OK, _SAT_FAIL, FAIL),
                               (_SAT_OK, None, SKIP), (_SAT_FAIL, _SAT_OK, SKIP),
                               (_SAT_FAIL, _SAT_FAIL, FAIL), (_SAT_FAIL, None, SKIP)):
        st, detail = fy(monkeypatch, tmp_path, [_main_run(_UNPROVEN), _bounded(plain), _bounded(None),
                                                _bounded(short), _bounded(short)], True, 80)
        assert st == want, detail
        assert "-seq 20 " in fy.scripts[-1]
        assert st != BOUNDED or "for 20 of them" in detail
    st, detail = fy(monkeypatch, tmp_path, [_main_run(_PROVEN, _SAT_FAIL), _bounded(_SAT_FAIL),
                                            _bounded(_SAT_FAIL)])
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


# --- SystemVerilog (read through slang) --------------------------------------

SVPKT = ROOT / "tests" / "fixtures" / "svpkt"
SV = languages.get("systemverilog")
SOUND_SLANG = not SV.missing_tools(ROOT) and languages._slang_is_sound(
    languages.tool("yosys"), languages._slang_setup(languages.tool("yosys")))
# CI proves the svpkt fixture with --strict, so an unsound reader fails there.
needs_slang = pytest.mark.skipif(not SOUND_SLANG,
                                 reason="yosys with a sound read_slang not present")
SV_LEAF = """module leaf #(parameter int W = 4, parameter string MODE = "ADD",
              localparam int L = 2) (input logic [W-1:0] a, output logic [W-1:0] y);
  localparam int B = 1;
  assign y = (MODE == "ADD") ? a + W'(B) : a - W'(L);
endmodule
"""


@needs_slang
@pytest.mark.parametrize("name", ["parity_good.yml", "parity_vhdl.yml"])
def test_sv_source_is_proven(name):
    if "vhdl" in name and not have("ghdl"):
        pytest.skip("ghdl not present")
    for layer in (manifest_mod.run, iface_check.check, lint.lint, formal_equiv.prove):
        assert _run(layer, str(SVPKT / name)) == PASS, layer
    assert _run(synth_compare.compare, str(SVPKT / name)) == INFO


@needs_slang
def test_sv_parameters_reach_the_proof():
    # The candidate equals the golden at W=8 only: an override slang dropped
    # would prove the default twice.
    res = formal_equiv.prove(str(SVPKT / "parity_bad.yml"))
    assert [(n, s) for n, s, _ in res.items] == [("svpkt[W=8]", PASS), ("svpkt[W=6]", FAIL)]


@needs_slang
def test_sv_target_is_proven():
    if not have("ghdl"):
        pytest.skip("ghdl not present")
    man = str(FIX / "parity_xlang_sv.yml")
    assert _run(formal_equiv.prove, man) == PASS
    items = {n: s for n, s, _ in properties.check(man).items}
    assert items["counter[candidate,WIDTH=8]"] == PASS
    if have("iverilog"):
        assert _run(compare_traces.compare, man) == PASS
        assert _run(compare_waveforms.compare, man) == PASS


@needs_slang
@pytest.mark.parametrize("key", ["NOPE", "B", "L"])
def test_sv_override_of_no_parameter_is_refused(tmp_path, key):
    # Unknown name, body localparam, header localparam: slang ignores all
    # three as -G, which would prove the default configuration instead.
    (tmp_path / "leaf.sv").write_text(SV_LEAF)
    with pytest.raises(RuntimeError, match="slang rejected parameters"):
        SV.yosys_read(tmp_path, "leaf", ["leaf.sv"], params={key: 3})


@needs_slang
def test_sv_string_and_integer_parameters(tmp_path):
    (tmp_path / "leaf.sv").write_text(SV_LEAF)
    cmds = SV.yosys_read(tmp_path, "leaf", ["leaf.sv"], params={"W": 6, "MODE": "SUB"})
    out = subprocess.run([tool("yosys"), "-"], cwd=tmp_path, capture_output=True, text=True,
                         input="\n".join([*cmds, "opt -full", "stat"]) + "\n", check=False).stdout
    assert "$sub" in out and "$add" not in out
    assert SV.ports(tmp_path, "leaf", ["leaf.sv"], params={"W": 6})["y"] == ("output", 6)
    with pytest.raises(ValueError, match="string value"):
        SV.yosys_read(tmp_path, "leaf", ["leaf.sv"], params={"MODE": "A;B"})


@needs_slang
def test_sv_struct_port_cannot_go_missing(tmp_path):
    # L0 reads elaborated ports: a port of a named type is seen, with width.
    (tmp_path / "g.sv").write_text(
        "package p; typedef struct packed {logic v; logic [3:0] d;} t; endpackage\n"
        "module m (input p::t i, output logic y); assign y = ^i; endmodule\n")
    (tmp_path / "c.sv").write_text("module m (output logic y); assign y = 0; endmodule\n")
    man = {"golden": {"language": "systemverilog", "top": "m", "sources": ["g.sv"]},
           "candidate": {"language": "systemverilog", "top": "m", "sources": ["c.sv"]}}
    (tmp_path / "m.yml").write_text(yaml.safe_dump(man))
    res = iface_check.check(str(tmp_path / "m.yml"))
    assert res.rollup() == FAIL
    assert ("i", FAIL) in [(n, s) for n, s, _ in res.items]


@needs_slang
def test_sv_multiple_drivers_fail_lint(tmp_path):
    (tmp_path / "m.sv").write_text("module m (input logic a, b, output wire y);\n"
                                   "assign y = a; assign y = b; endmodule\n")
    side = {"language": "systemverilog", "top": "m", "sources": ["m.sv"]}
    (tmp_path / "m.yml").write_text(yaml.safe_dump({"golden": side, "candidate": side}))
    assert _run(lint.lint, str(tmp_path / "m.yml")) == FAIL


@needs_slang
def test_sv_include_dirs_under_a_path_with_a_space(tmp_path):
    root = tmp_path / "check out"
    (root / "gen").mkdir(parents=True)
    (root / "gen" / "c.svh").write_text("localparam int V = 4;\n")
    (root / "m.sv").write_text('module m (output logic [3:0] y);\n`include "c.svh"\n'
                               "assign y = 4'(V); endmodule\n")
    side = {"language": "systemverilog", "include_dirs": ["gen"]}
    srcs, incs = resolve_sources(root, ["m.sv"]), resolve_include_dirs(root, side)
    with pytest.raises(RuntimeError, match="slang rejected lint"):
        SV.lint(root, srcs)
    SV.lint(root, srcs, include_dirs=incs)
    assert SV.ports(root, "m", srcs, include_dirs=incs) == {"y": ("output", 4)}


def test_sv_without_slang_skips(monkeypatch):
    monkeypatch.setattr(languages, "_slang_setup", lambda yosys: None)
    for layer in (iface_check.check, lint.lint, formal_equiv.prove, synth_compare.compare):
        assert _run(layer, str(SVPKT / "parity_good.yml")) == SKIP, layer


@needs_slang
def test_sv_icarus_rejection_is_never_agreement(tmp_path, monkeypatch):
    # The rejection is simulated: which constructs Icarus lacks varies by release.
    def reject(cmd, *args, **kwargs):
        raise subprocess.CalledProcessError(1, cmd)
    monkeypatch.setattr(languages, "require", lambda *tools: None)
    monkeypatch.setattr(languages, "run", reject)
    (tmp_path / "ok.sv").write_text("module m (output logic y); assign y = 1; endmodule\n")
    (tmp_path / "bad.sv").write_text("module m (output logic y); assign y = ; endmodule\n")
    with pytest.raises(languages.ToolMissing, match="slang accepts them"):
        SV.simulate(tmp_path, "m", ["ok.sv"])
    with pytest.raises(RuntimeError, match="slang rejected lint"):
        SV.simulate(tmp_path, "m", ["bad.sv"])


@needs_slang
def test_sv_defines_carry_across_files(tmp_path):
    # As in Icarus and read_verilog, or the proof covers other RTL than L3.
    (tmp_path / "a.sv").write_text("`define WIDE\n")
    (tmp_path / "b.sv").write_text("module b (\n`ifdef WIDE\n  output logic [3:0] y\n`else\n"
                                   "  output logic y\n`endif\n);\nassign y = 0;\nendmodule\n")
    assert SV.ports(tmp_path, "b", ["a.sv", "b.sv"]) == {"y": ("output", 4)}


@needs_slang
def test_sv_dropped_port_against_verilog_fails_formal(tmp_path):
    # Mixed languages: L0 defers a missing port to L2, which must refuse it.
    (tmp_path / "g.sv").write_text("module m (input logic a, b, output logic y);\n"
                                   "assign y = a; endmodule\n")
    (tmp_path / "c.v").write_text("module m (input a, output y); assign y = a; endmodule\n")
    (tmp_path / "m.yml").write_text(yaml.safe_dump({
        "golden": {"language": "systemverilog", "top": "m", "sources": ["g.sv"]},
        "candidate": {"language": "verilog", "top": "m", "sources": ["c.v"]},
        "formal": {"enabled": True, "modules": [{"name": "m"}]}}))
    assert _run(iface_check.check, str(tmp_path / "m.yml")) == SKIP
    assert _run(formal_equiv.prove, str(tmp_path / "m.yml")) == FAIL


def test_yosys_without_runtime_plugins_has_no_ghdl(monkeypatch, tmp_path):
    # YoWASP's answer to `-m ghdl`: a missing capability, so SKIP, not FAIL.
    replies = {(): "No such command or cell type: ghdl",
               ("-m", "ghdl"): "ERROR: \n  This version of Yosys cannot load plugins at runtime."}
    monkeypatch.setattr(properties, "run_output",
                        lambda cmd, root: (0, replies[tuple(cmd[1:-2])]))
    properties._ghdl_yosys_args.cache_clear()
    try:
        assert properties._ghdl_yosys_args(tmp_path) is None
    finally:
        properties._ghdl_yosys_args.cache_clear()


def _sv_manifest(tmp_path, golden, candidate, *, top="m", module=None, **sections):
    """Write golden (SystemVerilog) and candidate, given as (file, text); return the manifest."""
    sides = {}
    for side, (name, text) in (("golden", golden), ("candidate", candidate)):
        (tmp_path / name).write_text(text)
        lang = {".sv": "systemverilog", ".vhd": "vhdl"}.get(Path(name).suffix, "verilog")
        sides[side] = {"language": lang, "top": top, "sources": [name]}
    man = {**sides, "synth": {"enabled": True},
           "formal": {"enabled": True, "induct_depth": 6, "bounded_depth": 12,
                      "modules": [{"name": top, **(module or {})}]}, **sections}
    path = tmp_path / "m.yml"
    path.write_text(yaml.safe_dump(man))
    return str(path)


@needs_slang
def test_sv_wide_integer_parameter_is_refused(tmp_path):
    # slang cuts 2**40 to 0, which would prove y == 0 "at S=2**40".
    man = _sv_manifest(
        tmp_path,
        ("g.sv", "module m #(parameter logic [63:0] S = 1) (output logic y);\n"
                 "assign y = S[40]; endmodule\n"),
        ("c.v", "module m #(parameter [63:0] S = 1) (output y); assign y = 0; endmodule\n"),
        module={"param_sets": [{"S": 2**40}]})
    assert _run(formal_equiv.prove, man) == FAIL
    for val in (2**31, -2**31 - 1):
        with pytest.raises(ValueError, match="32-bit"):
            SV._param_values({"S": val})
    assert SV._param_values({"S": -2**31, "T": 2**31 - 1}) == {"S": "-2147483648",
                                                              "T": "2147483647"}


@needs_slang
def test_sv_readmem_is_never_compared(tmp_path):
    # Some slang versions drop the call: any two ROMs would be equivalent.
    rom = ("module m (input logic clk, input logic [1:0] a, output logic [7:0] y);\n"
           "logic [7:0] r [4]; initial $readmemh(\"%s\", r);\n"
           "always_ff @(posedge clk) y <= r[a]; endmodule\n")
    man = _sv_manifest(tmp_path, ("g.sv", rom % "a.hex"), ("c.sv", rom % "b.hex"))
    (tmp_path / "a.hex").write_text("11\n22\n33\n44\n")
    (tmp_path / "b.hex").write_text("55\n66\n77\n88\n")
    for layer in (lint.lint, formal_equiv.prove, synth_compare.compare):
        assert _run(layer, man) == SKIP, layer


@needs_slang
def test_sv_array_initialiser_reaches_the_proof(tmp_path):
    # What the guide offers instead of $readmemh.
    rom = ("module m (input logic clk, input logic [1:0] a, output logic [7:0] y);\n"
           "logic [7:0] r [4]; initial r = '{8'h11, 8'h22, 8'h33, %s};\n"
           "always_ff @(posedge clk) y <= r[a]; endmodule\n")
    good = _sv_manifest(tmp_path, ("g.sv", rom % "8'h44"), ("c.sv", rom % "8'h44"))
    assert _run(formal_equiv.prove, good) == PASS
    bad = _sv_manifest(tmp_path, ("g.sv", rom % "8'h44"), ("c.sv", rom % "8'h45"))
    assert _run(formal_equiv.prove, bad) == FAIL


UNIQUE = {
    "case": "%s case (a) 2'd0: y <= 0; 2'd1: y <= 1; endcase",
    "if": "%s if (a == 0) y <= 0; else if (a == 1) y <= 1;",
    "overlap": "%s if (a[0]) y <= 0; else if (a[1]) y <= 1; else y <= y;",
}


@needs_slang
@pytest.mark.parametrize("shape", UNIQUE)
@pytest.mark.parametrize("word", ["unique", "unique0", "priority"])
def test_sv_unique_and_priority_are_not_dont_cares(tmp_path, word, shape):
    golden = ("g.sv", "module m (input logic clk, input logic [1:0] a, output logic y);\n"
                      f"always_ff @(posedge clk) {UNIQUE[shape] % word}\nendmodule\n")
    head = "module m (input clk, input [1:0] a, output reg y);\nalways @(posedge clk) "
    same = ("c.v", head + UNIQUE[shape] % "" + "\nendmodule\n")
    # Agrees wherever exactly one arm matches, differs where none or two do.
    other = ("c.v", head + ("y <= a[1];" if shape == "overlap" else "y <= (a == 1);")
             + "\nendmodule\n")
    assert _run(formal_equiv.prove, _sv_manifest(tmp_path, golden, same)) == PASS
    assert _run(formal_equiv.prove, _sv_manifest(tmp_path, golden, other)) == FAIL


@needs_slang
def test_sv_state_named_error_is_not_a_tool_error(tmp_path):
    # slang echoes the source line in its overflow warning.
    fsm = ("g.sv", "module m (input logic clk, output logic [3:0] y);\n"
                   "typedef enum logic {IDLE, ERROR} t; t s = IDLE;\n"
                   "always_ff @(posedge clk) case (s)\nIDLE: s <= ERROR;\n"
                   "ERROR: begin y <= 4'd99; s <= IDLE; end\nendcase endmodule\n")
    man = _sv_manifest(tmp_path, fsm, ("c.sv", fsm[1]))
    for layer in (iface_check.check, lint.lint, formal_equiv.prove):
        assert _run(layer, man) == PASS, layer
    assert _run(synth_compare.compare, man) == INFO


@needs_slang
def test_sv_unused_interface_module_does_not_fail_lint(tmp_path):
    src = ("g.sv", "interface i_f; logic v; endinterface\n"
                   "module helper (i_f x, output logic y); assign y = x.v; endmodule\n"
                   "module m (input logic a, output logic y); assign y = a; endmodule\n")
    assert _run(lint.lint, _sv_manifest(tmp_path, src, src)) == PASS


@needs_slang
def test_sv_enum_parameter_can_be_set(tmp_path):
    man = _sv_manifest(
        tmp_path,
        ("g.sv", "package p; typedef enum logic [1:0] {A, B, C} e_t; endpackage\n"
                 "module m #(parameter p::e_t E = p::A) (output logic y);\n"
                 "assign y = E == p::C; endmodule\n"),
        ("c.v", "module m #(parameter E = 0) (output y); assign y = 1; endmodule\n"),
        module={"param_sets": [{"E": 2}, {"E": 1}]})
    res = formal_equiv.prove(man)
    assert [(n, s) for n, s, _ in res.items] == [("m[E=2]", PASS), ("m[E=1]", FAIL)]


@needs_slang
def test_sv_icarus_fallback_checks_the_top_and_std(tmp_path, monkeypatch):
    def reject(cmd, *args, **kwargs):
        raise subprocess.CalledProcessError(1, cmd)
    monkeypatch.setattr(languages, "require", lambda *tools: None)
    monkeypatch.setattr(languages, "run", reject)
    (tmp_path / "m.sv").write_text('module m; initial $display("""TRACE"""); endmodule\n')
    with pytest.raises(RuntimeError, match="nosuchtop"):
        SV.simulate(tmp_path, "nosuchtop", ["m.sv"], std="2023")
    with pytest.raises(languages.ToolMissing):
        SV.simulate(tmp_path, "m", ["m.sv"], std="2023")
    with pytest.raises(languages.ToolMissing):
        SV.simulate_vcd(tmp_path, "m", ["m.sv"], tmp_path / "w.vcd", std="2023")


@needs_slang
def test_sv_and_verilog_agree_on_the_yosys_define(tmp_path):
    src = ("module m (input %s a, output %s y);\n`ifdef YOSYS\nassign y = a;\n`else\n"
           "assign y = ~a;\n`endif\nendmodule\n")
    man = _sv_manifest(tmp_path, ("g.sv", src % ("logic", "logic")),
                       ("c.v", src % ("wire", "wire")))
    assert _run(formal_equiv.prove, man) == PASS


@needs_slang
def test_sv_parameter_without_default(tmp_path):
    src = ("g.sv", "module m #(parameter int W) (input logic [W-1:0] a,\n"
                   "output logic [W-1:0] y); assign y = a; endmodule\n")
    man = _sv_manifest(tmp_path, src, ("c.sv", src[1]), module={"param_sets": [{"W": 4}]})
    for layer in (iface_check.check, lint.lint, formal_equiv.prove):
        assert _run(layer, man) == PASS, layer


@needs_slang
def test_sv_interface_top_through_a_wrapper_as_top(tmp_path):
    # The recipe in rules/systemverilog.md, over every static layer.
    man = _sv_manifest(
        tmp_path,
        ("g.sv", "interface i_f; logic v; endinterface\n"
                 "module core (i_f x, output logic y); assign y = x.v; endmodule\n"
                 "module m (input logic x_v, output logic y); i_f x (); assign x.v = x_v;\n"
                 "core u (.x(x), .y(y)); endmodule\n"),
        ("c.v", "module m (input x_v, output y); assign y = x_v; endmodule\n"))
    for layer in (iface_check.check, lint.lint, formal_equiv.prove):
        assert _run(layer, man) == PASS, layer
    assert _run(synth_compare.compare, man) == INFO


# --- SystemVerilog: what the proof may rely on (sv_ast.py) --------------------
SV_HEAD = "module m (input logic clk, input logic [1:0] a, output logic [7:0] y);\n"
V_HEAD = "module m (input clk, input [1:0] a, output reg [7:0] y);\n"
SV_FF = "always_ff @(posedge clk) "

# slang drops or changes each of these; most without a word in some version.
REFUSED = {
    "sreadmemh": 'logic [7:0] r [4]; initial $sreadmemh(r, 0, 3, "11 22 33 44");\n'
                 + SV_FF + "y <= r[a];",
    "sformat": 'logic [7:0] s; initial $sformat(s, "%s", "A");\n' + SV_FF + "y <= s;",
    "swrite": 'logic [7:0] s; initial $swrite(s, "A");\n' + SV_FF + "y <= s;",
    "random": "logic [7:0] s; initial s = $random;\n" + SV_FF + "y <= s;",
    "fork": "logic [7:0] s = 0; initial fork s = 1; join\n" + SV_FF + "y <= s;",
    "wait-in-assignment": SV_FF + "y <= repeat (2) @(posedge clk) a;",
    "edge-in-assignment": SV_FF + "y <= @(negedge clk) a;",
    "event-in-initial": "logic [7:0] s; initial begin s = 0; @(posedge clk); s = 1; end\n"
                        "always @(posedge clk) y <= s;",
    "delay-in-initial": "logic [7:0] s; initial begin s = 0; #20 s = 1; end\n"
                        "always @(posedge clk) y <= s;",
    "wait": "logic [7:0] s; initial begin s = 0; wait (a[0]); s = 1; end\n"
            "always @(posedge clk) y <= s;",
    "assert-else": SV_FF + "begin y <= 0; assert (a[0]) else y <= 1; end",
    "assert-pass": SV_FF + "assert (a[0]) y <= 1; else y <= 2;",
    "cover-pass": SV_FF + "begin y <= 0; cover (a[0]) y <= 1; end",
    "assert-side-effect": "logic [7:0] c = 0;\n"
                          "function logic f(); c = c + 1; return 1; endfunction\n"
                          + SV_FF + "begin assert (f()); y <= c; end",
    "display-side-effect": "logic [7:0] c = 0;\n"
                           "function int f(); c = c + 1; return 1; endfunction\n"
                           + SV_FF + "begin $display(f()); y <= c; end",
    "and-side-effect": "logic [7:0] c = 0;\n"
                       "function logic f(); c = c + 1; return 1; endfunction\n"
                       + SV_FF + "begin if (a[0] && f()) ; y <= c; end",
    "nested-side-effect": "logic [7:0] c = 0;\n"
                          "function logic f(); c++; return 1; endfunction\n"
                          "function logic g(); return f(); endfunction\n"
                          + SV_FF + "begin if (a[0] || g()) ; y <= c; end",
    "conditional-side-effect": "logic [7:0] c = 0;\n"
                               "function logic f(); c = c + 1; return 1; endfunction\n"
                               + SV_FF + "begin y <= a[0] ? f() : c; end",
    "elaboration-info": '$info("x");\n' + SV_FF + "y <= a;",
    "sampled": SV_FF + "y <= $sampled(a);",
    # Wrong only on newer slang: it runs every matching arm, and takes x as true.
    "initial-case": "logic [7:0] s; initial case (2) 2: s = 6; default: s = 1; endcase\n"
                    "always @(posedge clk) y <= s;",
    "initial-case-in-task": "logic [7:0] s; task t(); case (2) 2: s = 6; default: s = 1; endcase\n"
                            "endtask initial t();\nalways @(posedge clk) y <= s;",
    "initial-if-x": "logic [7:0] s, u; initial begin s = 1; if (u) s = 6; end\n"
                    "always @(posedge clk) y <= s;",
    "initial-while-x": "logic [7:0] s, u; initial begin s = 1; while (u) begin s = 6; u = 0; end\n"
                       "end always @(posedge clk) y <= s;",
    "initial-divide-by-zero": "logic [7:0] s; int u; initial begin s = 1; if (1 / u) s = 6; end\n"
                              "always @(posedge clk) y <= s;",
    "initial-power": "logic [7:0] s; int u = 0, v = -1; initial begin s = 1; if (u ** v) s = 6; end\n"
                     "always @(posedge clk) y <= s;",
    "static-initialiser": "function logic [7:0] f(); static logic [7:0] c = 3; c = c + 1; return c;\n"
                          "endfunction\n" + SV_FF + "y <= f();",
    "static-kept": "function [7:0] f(input v); reg [7:0] c; begin if (v) c = 1; f = c; end\n"
                   "endfunction\n" + SV_FF + "y <= f(0);",
    "static-nested": "function int f(); static int c = 3; c++; return c; endfunction\n"
                     "function automatic int g(); return f(); endfunction\n" + SV_FF + "y <= g();",
    "struct-default": "typedef struct {logic [7:0] f = 5;} s_t; s_t s;\n"
                      "always_ff @(posedge clk) if (a[0]) s.f <= a;\nalways_comb y = s.f;",
    "struct-default-array": "typedef struct {logic [7:0] f = 5;} s_t; typedef s_t t_t; t_t s [2];\n"
                            "always_ff @(posedge clk) s[0].f <= a;\nalways_comb y = s[1].f;",
    "struct-default-anonymous": "struct {logic [7:0] f = 5;} s;\nalways_comb y = s.f;",
    "empty-module": "logic [7:0] t; leaf u(a, t); always_comb y = t - a; endmodule\n"
                    "module leaf(input logic [1:0] p, output logic [7:0] q);",
    "sensitivity": "always @(a[0]) y = a;",
    "sensitivity-function": "logic [7:0] s;\n" + SV_FF + "s <= a;\n"
                            "function logic [7:0] f(input logic q); return s + q; endfunction\n"
                            "always @* y = f(a[0]);",
    "read-first": "logic [7:0] p; always_comb begin y = p; p = a; end",
    "read-first-star": "logic [7:0] p; always @* begin y = p; p = a; end",
    "read-first-branch": "logic [7:0] p; always_comb begin if (a[0]) p = 1; y = p; p = a; end",
    "read-first-task": "logic [7:0] p; task t(); p = a; endtask always_comb begin y = p; t(); end",
    "read-first-function": "logic [7:0] p; function logic [7:0] f(); return p; endfunction\n"
                           "always_comb begin y = f(); p = a; end",
    "read-first-static": "always_comb begin static logic [7:0] p; y = p; p = a; end",
    "force": "logic w; assign w = a[0]; initial force w = 1;\n" + SV_FF + "y <= w;",
    "supply": "supply1 w;\n" + SV_FF + "y <= w;",
    "strength": "wire w; assign (weak1, strong0) w = a[0]; assign w = a[1];\n" + SV_FF + "y <= w;",
    "both-edges": "always @(edge clk) y <= a;",
    "dpi": 'import "DPI-C" function int f (input int x);\n' + SV_FF + "y <= f(a);",
}


@needs_slang
@pytest.mark.parametrize("name", REFUSED)
def test_sv_construct_the_netlist_loses_is_never_compared(tmp_path, name):
    src = SV_HEAD + REFUSED[name] + "\nendmodule\n"
    man = _sv_manifest(tmp_path, ("g.sv", src), ("c.v", V_HEAD + "always @* y = 0; endmodule\n"))
    res = formal_equiv.prove(man)
    assert res.status == SKIP, res.items
    assert "systemverilog.md" in res.items[0][2]


# name -> SystemVerilog, a right Verilog body and a wrong one.
PROVEN = {
    "for": (SV_FF + "begin automatic int s = 0; for (int i = 0; i < 4; i++) begin\n"
            "if (i == 1) continue; if (i == 3) break; s += i; end y <= s; end", "y <= 2;", "y <= 3;"),
    "while": (SV_FF + "begin automatic int i = 0; while (i < 3) i++; y <= i; end",
              "y <= 3;", "y <= 4;"),
    "foreach": (SV_FF + "begin automatic int s = 0; foreach (y[i]) s += i; y <= s; end",
                "y <= 28;", "y <= 27;"),
    "return": ("function automatic logic [7:0] f(input logic [1:0] q);\n"
               "if (q == 0) return 9; return q; endfunction\n" + SV_FF + "y <= f(a);",
               "y <= (a == 0) ? 9 : a;", "y <= a;"),
    "function-writes-signal": ("logic [7:0] c = 0; task t(input logic [1:0] q); c = c + q;\n"
                               "endtask\n" + SV_FF + "begin t(a); y <= c; end",
                               "begin c = c + a; y <= c; end", "begin y <= c; c = c + a; end"),
    "pure-function-after-and": ("function automatic logic f(input logic q); logic r; r = ~q;\n"
                                "return r; endfunction\n" + SV_FF + "y <= a[0] && f(a[1]);",
                                "y <= a[0] & ~a[1];", "y <= a[0];"),
    "increment": ("logic [7:0] c = 0;\n" + SV_FF + "y <= c++;",
                  "begin y <= c; c = c + 1; end", "begin c = c + 1; y <= c; end"),
    "casez": (SV_FF + "casez (a) 2'b1?: y <= 1; default: y <= 0; endcase", "y <= a[1];", "y <= a[0];"),
    "inside": (SV_FF + "case (a) inside [1:2]: y <= 1; default: y <= 0; endcase",
               "y <= a[0] ^ a[1];", "y <= |a;"),
    "streaming": (SV_FF + "y <= {<<{a}};", "y <= {a[0], a[1], 6'd0};", "y <= {a, 6'd0};"),
    "gate": ("wire w; nand n1 (w, a[0], a[1]);\n" + SV_FF + "y <= w;",
             "y <= !(a[0] & a[1]);", "y <= !(a[0] | a[1]);"),
    "past": (SV_FF + "y <= $past(a);", "begin y <= c; c <= a; end", "y <= a;"),
    "clock-to-output-delay": (SV_FF + "y <= #1 a;", "y <= a;", "y <= ~a;"),
    "casex": (SV_FF + "casex (a) 2'b1x: y <= 1; default: y <= 0; endcase",
              "y <= a[1];", "y <= a[0];"),
    "structure-pattern": ("typedef struct packed {logic [3:0] p, q;} s_t; s_t s;\n"
                          "always_comb s = '{q: 1, p: a}; " + SV_FF + "y <= s;",
                          "y <= {2'b0, a, 4'd1};", "y <= {4'd1, 2'b0, a};"),
    "array-pattern": ("logic [3:0] s [2]; always_comb s = '{a, 1}; " + SV_FF + "y <= {s[0], s[1]};",
                      "y <= {2'b0, a, 4'd1};", "y <= {4'd1, 2'b0, a};"),
    "replicated-pattern": ("logic [3:0] s [2]; always_comb s = '{2{a}}; " + SV_FF
                           + "y <= {s[0], s[1]};", "y <= {2'b0, a, 2'b0, a};", "y <= a;"),
    "bits-of-type": ("typedef logic [4:0] t_t; " + SV_FF + "y <= $bits(t_t);", "y <= 5;", "y <= 4;"),
    "initial-memory-loop": ("logic [7:0] r [4]; initial for (int i = 0; i < 4; i++) r[i] = 8'(i * 3);\n"
                            + SV_FF + "y <= r[a];", "y <= a * 3;", "y <= a * 2;"),
    "initial-integer-loop": ("logic [7:0] r [4]; integer i; initial for (i = 0; i < 4; i = i + 1)\n"
                             "r[i] = i + 3; " + SV_FF + "y <= r[a];", "y <= a + 3;", "y <= a;"),
    "initial-sequence": ("logic [7:0] s, t; initial begin t = 4; s = t; t = 9; s = s + 1; end\n"
                         "always @(posedge clk) y <= s;", "y <= 5;", "y <= 10;"),
    "initial-if": ("localparam P = 2; logic [7:0] s; initial begin s = 0;\n"
                   "for (int i = 0; i < 9; i++) begin if (i == 1) continue; if (i == 4) break;\n"
                   "s += i; end if (P == 1) s = 0; else s = s + 1; end\n"
                   "always @(posedge clk) y <= s;", "y <= 6;", "y <= 7;"),
    "initial-constant-function": (
        "function automatic logic [7:0] f(input int q); logic [7:0] r;\n"
        "case (q) 2: r = 6; default: r = 1; endcase return r; endfunction\n"
        "logic [7:0] s, t = f(2); initial s = f(2);\n"
        "always @(posedge clk) y <= s + t;", "y <= 12;", "y <= 2;"),
    "module-level-assertion": ("p: assert property (@(posedge clk) a[0] |-> a[1]);\n"
                               "assert property (@(posedge clk) a[0]);\n" + SV_FF + "y <= a;",
                               "y <= a;", "y <= ~a;"),
    # Constant calls of functions whose variables are static, but always set first.
    "static-set-first": ("function [7:0] f(input [7:0] v); integer i; begin f = 0;\n"
                         "for (i = 0; i < 4; i = i + 1) f = f + v[i]; end endfunction\n"
                         + SV_FF + "y <= f(7) + a;", "y <= a + 3;", "y <= a + 2;"),
    "unpacked-struct": ("typedef struct {logic [7:0] f; logic g;} s_t; s_t s = '{f: 5, g: 0};\n"
                        + SV_FF + "s.f <= a;\n" + SV_FF + "y <= s.f;",
                        "begin c <= a; y <= (n ? c : 5); n <= 1; end",
                        "begin c <= a; y <= c; n <= 1; end"),
    "sensitivity-list": ("logic [7:0] p, q; always @(a or q) begin : blk integer i;\n"
                         "p = q; for (i = 0; i < 2; i = i + 1) p = p + a[i]; end\n"
                         + SV_FF + "q <= a;\n" + SV_FF + "y <= p;",
                         "begin c <= a; y <= c + a[0] + a[1]; end", "begin c <= a; y <= c; end"),
    "carry-chain": ("logic [2:0] p; always_comb begin p[0] = 1; for (int i = 0; i < 2; i++)\n"
                    "p[i+1] = p[i] & a[i]; end\n" + SV_FF + "y <= p;",
                    "y <= {&a, a[0], 1'b1};", "y <= {a[1], a[0], 1'b1};"),
    "temporaries": ("logic [7:0] p, q; always_comb begin automatic int t = a; q = 0; t = t + 1;\n"
                    "for (int i = 0; i < 2; i++) begin p = a[i]; q = q + p; end\n"
                    "case (a) 0: p = t; 1: p = 2; default: p = 3; endcase\n"
                    "if (a[0]) p = p + 1; else p = p + q; end\n" + SV_FF + "y <= p;",
                    "y <= a == 0 ? 1 : a == 1 ? 3 : a == 2 ? 4 : 4;",
                    "y <= a == 0 ? 1 : a == 1 ? 3 : a == 2 ? 3 : 4;"),
    "task-output": ("logic [7:0] p; task automatic t(input logic [1:0] v, output logic [7:0] w);\n"
                    "w = v; w = w + 1; endtask always_comb t(a, p); " + SV_FF + "y <= p;",
                    "y <= a + 1;", "y <= a;"),
    "assertion": (SV_FF + 'begin assert (a[0]) else $error("x"); y <= a; end', "y <= a;", "y <= ~a;"),
}


@needs_slang
@pytest.mark.parametrize("name", PROVEN)
def test_sv_accepted_construct_is_proven_and_refuted(tmp_path, name):
    body, right, wrong = PROVEN[name]
    golden = ("g.sv", SV_HEAD + body + "\nendmodule\n")
    head = V_HEAD + "reg [7:0] c = 0; reg n = 0; always @(posedge clk) "
    # Not PASS where the two sides' state does not pair up: BOUNDED is honest.
    good = _run(formal_equiv.prove, _sv_manifest(tmp_path, golden,
                                                 ("c.v", head + right + " endmodule\n")))
    assert good in ((PASS, BOUNDED) if "c" in re.findall(r"\w+", right) else (PASS,))
    assert _run(formal_equiv.prove, _sv_manifest(
        tmp_path, golden, ("c.v", head + wrong + " endmodule\n"))) == FAIL


def test_slang_is_only_trusted_when_it_agrees_with_read_verilog(tmp_path, monkeypatch):
    # The probe must see each known fault: here read_verilog plays the reader.
    if not have("yosys"):
        pytest.skip("needs yosys")
    probe, real = languages._SLANG_PROBE, languages.run_output

    def reader(broken):
        def run(cmd, root, **kw):
            (Path(root) / "slang.v").write_text(broken, encoding="utf-8")
            kw["input_text"] = re.sub(r"read_slang .*", "read_verilog slang.v", kw["input_text"])
            return real(cmd, root, **kw)
        monkeypatch.setattr(languages, "run_output", run)
        languages._slang_is_sound.cache_clear()
        return languages._slang_is_sound(languages.tool("yosys"), ())

    try:
        assert reader(probe)
        for old, new in (("a[1:0] < 4'd12", "1'b0"), ("4'd12 > a[1:0]", "1'b0"),
                         ("a[1:0] >= 4'd4", "1'b1"), ("a[0] <= 3'd5", "1'b0"),
                         ("s <= 1;", ""), ("p <= 2;", "p <= 0;")):
            assert old in probe and not reader(probe.replace(old, new)), old
        assert not reader("syntax error")
        monkeypatch.setattr(languages, "_slang_is_sound", lambda *_: False)
        monkeypatch.setattr(languages, "_slang_setup", lambda _: ())
        (tmp_path / "m.sv").write_text("module m(input a, output y); assign y = a; endmodule\n")
        with pytest.raises(languages.ToolMissing, match="reader is right"):
            SV.yosys_read(tmp_path, "m", ["m.sv"], workdir=tmp_path)
    finally:
        monkeypatch.undo()
        languages._slang_is_sound.cache_clear()


NET_HEAD = "module m (input clk, input rst, input en, input [3:0] a, output [7:0] y);\n"
KEPT = """(* keep_hierarchy = "yes" *) module g(input [7:0] p, output [7:0] q); assign q = {0}; endmodule
(* keep_hierarchy *) module s #(parameter W = 4)(input [W-1:0] p, output [7:0] q);
(* keep_hierarchy *) g u(.p(p), .q(q)); endmodule
""" + NET_HEAD + "wire [7:0] t; s #(.W(5)) u({{1'b0, a}}, t); assign y = t; endmodule\n"
_LATE = ("reg [4:0] n = 0; always @(posedge clk) n <= n + 1;\n"
         "reg [5:0] t = 0; always @(posedge clk) t <= (n == 20 && a[{0}]); assign y = {{1'b0, q, t}};")
# Golden and wrong candidate, both Verilog, that a flattened proof cannot compare.
UNMODELLED = {
    "async-reset-loop": ("combinational loop",
                         "reg q = 0; always @(posedge clk or posedge q) if (q) q <= 0; else q <= 1;\n"
                         + _LATE.format(0), None),
    "latch-loop": ("combinational loop", "reg q = 0; always @* if (en) q = ~q;\n" + _LATE.format(0), None),
    "two-tri-states": ("several drivers", "wire [7:0] w; assign w = en ? a : 8'hzz;\n"
                       "assign w = en ? 8'hzz : 1; assign y = w;", "assign y = a;"),
    "tri-state": ("tri-state", "wire [7:0] w; assign w = en ? a : 8'hzz; assign y = w;", "assign y = a;"),
    "blackbox": ("submodule bb", "bb u(a, y); endmodule\n(* blackbox *)\n"
                 "module bb(input [3:0] p, output [7:0] q); assign q = p;",
                 "bb u(~a, y); endmodule\n(* blackbox *)\n"
                 "module bb(input [3:0] p, output [7:0] q); assign q = p;"),
    "floating-net": ("no driver", "wire [7:0] d; assign y = d ^ a;", "wire [7:0] d; assign y = d ^ ~a;"),
    "empty-module": ("submodule bb", "wire [7:0] t; bb u(a, t); assign y = t - a; endmodule\n"
                     "module bb(input [3:0] p, output [7:0] q);",
                     "wire [7:0] t; bb u(a, t); assign y = t + a; endmodule\n"
                     "module bb(input [3:0] p, output [7:0] q);"),
    "full-case": ("full_case", "reg [7:0] r; assign y = r;\n"
                  "always @* (* full_case *) case (a[1:0]) 0: r = 1; 1: r = 2; endcase",
                  "reg [7:0] r; assign y = r;\nalways @* case (a[1:0]) 0: r = 1; default: r = 2; endcase"),
}


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
@pytest.mark.parametrize("name", UNMODELLED)
def test_design_the_solver_cannot_model_is_never_proven(tmp_path, name):
    why, golden, wrong = UNMODELLED[name]
    wrong = wrong or golden.replace("a[0]", "a[1]")
    assert wrong != golden
    res = formal_equiv.prove(_sv_manifest(tmp_path, ("g.v", NET_HEAD + golden + "\nendmodule\n"),
                                          ("c.v", NET_HEAD + wrong + "\nendmodule\n")))
    assert res.status == SKIP, res.items
    assert why in res.items[0][2]


@needs_slang
def test_sv_blackbox_with_a_body_is_never_proven(tmp_path):
    why, golden, wrong = UNMODELLED["blackbox"]
    res = formal_equiv.prove(_sv_manifest(tmp_path, ("g.sv", NET_HEAD + golden + "\nendmodule\n"),
                                          ("c.v", NET_HEAD + wrong + "\nendmodule\n")))
    assert res.status == SKIP and why in res.items[0][2], res.items


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
def test_kept_hierarchy_is_compared(tmp_path):
    golden = ("g.v", KEPT.format("p + 1"))
    assert _run(formal_equiv.prove, _sv_manifest(
        tmp_path, golden, ("c.v", NET_HEAD + "assign y = a + 1; endmodule\n"))) == PASS
    assert _run(formal_equiv.prove, _sv_manifest(
        tmp_path, golden, ("c.v", KEPT.format("p + 2")))) == FAIL


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
def test_undriven_output_is_still_refuted(tmp_path):
    golden = ("g.v", NET_HEAD + "assign y = a; endmodule\n")
    assert _run(formal_equiv.prove, _sv_manifest(
        tmp_path, golden, ("c.v", NET_HEAD + "wire [7:0] d; assign y = d; endmodule\n"))) == FAIL


# full_case and parallel_case where they change nothing, or only an overlap.
CASES = {
    "complete": ("always @* (* full_case *) case (a[0]) 0: r = 1; 1: r = a; endcase",
                 "always @* r = a[0] ? a : 1;", "always @* r = a[0] ? 1 : a;"),
    "default": ("always @* (* full_case *) case (a) 0: r = 1; default: r = 2; endcase",
                "always @* r = a == 0 ? 1 : 2;", "always @* r = a == 0 ? 2 : 1;"),
    "clocked": ("always @(posedge clk) (* full_case *) case (a) 0: r <= 1; 1: r <= 2; endcase",
                "always @(posedge clk) if (a < 2) r <= a + 1;",
                "always @(posedge clk) r <= a == 0 ? 1 : 2;"),
    "overlap": ("always @* begin r = 0; (* parallel_case *) case (1'b1) a[0]: r = 1; a[1]: r = 2;\n"
                "endcase end", "always @* r = a[0] ? 1 : a[1] ? 2 : 0;",
                "always @* r = {a[1], a[0]};"),
}


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
@pytest.mark.parametrize("name", CASES)
def test_verilog_case_attributes_follow_simulation(tmp_path, name):
    golden, right, wrong = (NET_HEAD + "reg [7:0] r = 0; assign y = r;\n" + b + "\nendmodule\n"
                            for b in CASES[name])
    for text, want in ((right, PASS), (wrong, FAIL)):
        assert _run(formal_equiv.prove,
                    _sv_manifest(tmp_path, ("g.v", golden), ("c.v", text))) == want


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
def test_properties_of_an_unmodelled_design_are_never_proven(tmp_path):
    # The loop contradicts itself, so even a false assertion would hold.
    loop = ("reg q = 0; always @(posedge clk or posedge q) if (q) q <= 0; else q <= 1;\n"
            "assign y = q; always @* assert (a == 0); endmodule\n")
    kept = KEPT.format("p").replace("assign y = t;", "assign y = t; always @* assert (t == a);")
    wrong = kept.replace("t == a", "t != a")
    for text, want in ((NET_HEAD + loop, SKIP), (kept, PASS), (wrong, FAIL)):
        man = _sv_manifest(tmp_path, ("g.v", text), ("c.v", text), properties={
            "enabled": True, "mode": "prove", "single_clock": True, "sides": ["golden"],
            "expect_asserts": 1, "modules": [{"name": "m"}]})
        res = properties.check(man)
        assert res.status == want, res.items


@needs_slang
def test_sv_display_does_not_stop_a_proof(tmp_path):
    golden = ("g.sv", SV_HEAD + SV_FF + 'begin $display("%d", a); y <= a; end endmodule\n')
    assert _run(formal_equiv.prove, _sv_manifest(
        tmp_path, golden, ("c.v", V_HEAD + "always @(posedge clk) y <= a; endmodule\n"))) == PASS


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
@pytest.mark.xfail(strict=True, reason="Yosys stops on a $print cell once a proof does not close")
def test_display_does_not_stop_a_refutation(tmp_path):
    body = "always @(posedge clk) begin %s y <= %sa; end endmodule\n"
    man = _sv_manifest(tmp_path, ("g.v", V_HEAD + body % ('$display("%d", a);', "")),
                       ("c.v", V_HEAD + body % ("", "~")))
    assert _run(formal_equiv.prove, man) == FAIL


HELD = {        # body with {} where the two candidates differ: held, or not
    "case": ("always_comb unique case (a) 0: y = 1; 1: y = 2; 2: y = 3; {} endcase",
             "", "default: y = 1;"),
    "case-zero": ("always_comb case (a) 0: y = 0; 1: y = 1; 2: y = 0; {} endcase",
                  "", "default: y = 0;"),
    "slices": ("always_comb case (a) 0: y = 0; 1: y[1:0] = a; 2: y[7:4] = 3; {} endcase",
               "", "default: y = 0;"),
    "latch": ("logic t; always_latch {} assign y = t;", "if (a[1]) t = a[0];", "t = a[1] & a[0];"),
    "chained": ("logic t, u; always_comb {} always_comb if (a[0]) u = t; assign y = {{t, u}};",
                "if (a[1]) t = a[0];", "t = a[1] & a[0];"),
}


@needs_slang
@pytest.mark.parametrize("name", HELD)
def test_sv_held_value_is_a_latch(tmp_path, name):
    # Was a combinational loop: L1 failed it and L2 refuted right translations.
    body, held, not_held = HELD[name]

    def verilog(arm):
        text = body.format(arm).replace("unique ", "").replace("logic", "reg")
        text = re.sub(r"always_(comb|latch)", "always @*", text)
        return "c.v", V_HEAD + text.replace("assign", "always @*") + "\nendmodule\n"

    golden = ("g.sv", SV_HEAD + body.format(held) + "\nendmodule\n")
    right = _sv_manifest(tmp_path, golden, verilog(held))
    assert _run(lint.lint, right) == PASS
    assert _run(formal_equiv.prove, right) == PASS
    assert _run(formal_equiv.prove, _sv_manifest(tmp_path, golden, verilog(not_held))) == FAIL


READ_BACK = ("module m (input en, input [1:0] a, output reg y); reg t;\n"
             "always @* begin if (en) t = a[0]; y = t; end endmodule\n")
NOT_HELD = "module m (input en, input [1:0] a, output y); assign y = %sa[0]; endmodule\n"


@needs_slang
def test_sv_held_value_read_back_in_its_own_block(tmp_path):
    golden = ("g.sv", READ_BACK.replace("reg", "logic").replace("always @*", "always_comb"))
    split = READ_BACK.replace("begin if", "if").replace("y = t; end", "always @* y = t;")
    assert _run(formal_equiv.prove, _sv_manifest(tmp_path, golden, ("c.v", split))) == PASS
    for wrong in (NOT_HELD % "", NOT_HELD % "en & "):
        assert _run(formal_equiv.prove, _sv_manifest(tmp_path, golden, ("c.v", wrong))) == FAIL


LATCH_HEAD = ("module m (input en, input s, input [1:0] a, output reg y, output reg [1:0] z);\n"
              "reg t, x; reg [1:0] u;\n")
# Yosys cuts the held value out of logic that something else reads too.
MISREAD = {
    "read-after": "always @* begin if (en) t = a[0]; y = t; z = 0; end",
    "reassigned": "always @* begin if (en) t = a[0]; y = t; if (a[1]) t = 0; z = 0; end",
    "own-other-bit": "always @* begin if (en) u[0] = a[0]; u[1] = u[0]; z = u; y = 0; end",
    "second-latch": "always @* begin if (en) t = a[0]; if (s) u = t; z = u; y = 0; end",
    "condition": "always @* begin if (en) t = a[0]; if (t) y = a[1]; else y = 0; z = 0; end",
    "own-condition": "always @* begin if (en) t = a[0]; if (s & t) t = 0; y = 0; z = 0; end",
    "ternary": "always @* begin t = en ? a[0] : t; y = t; z = 0; end",
    "flop": "always @* if (en) t = a[0]; always @(posedge s) z <= u;\n"
            "always @* begin y = 0; if (en) u = a; x = u[1]; end",
}


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
@pytest.mark.parametrize("name", MISREAD)
def test_verilog_latch_yosys_gets_wrong_is_never_compared(tmp_path, name):
    # On either side; the other one is what Yosys used to make of it.
    good = ("g.v", LATCH_HEAD + "always @* begin y = a[0]; z = 0; end endmodule\n")
    bad = ("c.v", LATCH_HEAD + MISREAD[name] + "\nendmodule\n")
    for man in (_sv_manifest(tmp_path, good, bad), _sv_manifest(tmp_path, bad, good)):
        res = formal_equiv.prove(man)
        assert res.status == SKIP, res.items
        assert "latch" in res.items[0][2]


LATCH_RESET = {     # Yosys makes the constant an asynchronous reset of the latch
    "mux": ("assign y = s ? 1'b0 : a[0]; always @* if (en) z = y;",
            "assign y = a[0]; always @* if (en) z = s ? 1'b0 : a[0];"),
    "nested": ("assign y = a == 0 ? 1'b1 : a == 1 ? 1'b1 : s; always @* if (en) z = y;",
               "assign y = s; always @* if (en) z = a == 0 ? 1'b1 : a == 1 ? 1'b1 : s;"),
}


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
@pytest.mark.parametrize("name", LATCH_RESET)
def test_verilog_logic_shared_with_a_latch_keeps_its_constants(tmp_path, name):
    head = LATCH_HEAD.replace("output reg y", "output y")
    golden, wrong = (f"{head}{b}\nendmodule\n" for b in LATCH_RESET[name])
    for man in (_sv_manifest(tmp_path, ("g.v", golden), ("c.v", wrong)),
                _sv_manifest(tmp_path, ("g.v", wrong), ("c.v", golden))):
        res = formal_equiv.prove(man)
        # Yosys 0.63 makes no reset of them, and so sees that the two differ.
        assert res.status in (SKIP, FAIL), res.items
        assert res.status == FAIL or "a latch whose multiplexers something else reads" in res.items[0][2]


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
def test_verilog_register_that_yosys_cannot_start_is_skipped(tmp_path):
    text = ("module m(input clk, d, output y); reg a = 0, b = 1; always @(posedge clk) begin a <= d;\n"
            "b <= d; end wire w; assign w = a; assign w = b; assign y = w; endmodule\n")
    res = formal_equiv.prove(_sv_manifest(tmp_path, ("g.v", text), ("c.v", text)))
    assert res.status == SKIP and "Conflicting init" in res.items[0][2], res.items


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
def test_verilog_misread_latch_below_the_top_is_found(tmp_path):
    sub = READ_BACK.replace("module m", "module sub")
    top = "module m (input en, input [1:0] a, output y); sub u (en, a, y); endmodule\n"
    man = _sv_manifest(tmp_path, ("g.v", sub + top), ("c.v", NOT_HELD % ""))
    assert _run(formal_equiv.prove, man) == SKIP
    # The bench reads and property checks go through the same guard.
    with pytest.raises(languages.ToolMissing, match="t in sub"):
        languages.get("verilog").yosys_read_formal(tmp_path, "m", [str(tmp_path / "g.v")])


LATCHES = {     # ordinary latches: body, right and wrong translation
    "pair": ("always @* if (en) begin t = a[0]; u = a; end always @* begin y = t; z = u; end",
             "always @* if (en) t = a[0]; always @* if (en) u = a; always @* begin y = t; z = u; end",
             "always @* if (en) t = a[0]; always @* if (s) u = a; always @* begin y = t; z = u; end"),
    "shared-input": ("always @* begin x = s ? a[0] : a[1]; if (en) t = x; y = x; end always @* z = t;",
                     "always @* y = s ? a[0] : a[1]; always @* if (en) t = y; always @* z = t;",
                     "always @* y = s ? a[0] : a[1]; always @* if (en) t = y; always @* z = ~t;"),
    "nested": ("always @* if (en) begin if (s) t = a[0]; else t = a[1]; end\n"
               "always @* begin y = t; z = 0; end",
               "always @* if (en) t = s ? a[0] : a[1]; always @* begin y = t; z = 0; end",
               "always @* if (en) t = s ? a[1] : a[0]; always @* begin y = t; z = 0; end"),
    "own-reset": ("always @* if (s) t = 0; else if (en) t = a[0]; always @* begin y = t; z = 0; end",
                  "always @* t = s ? 1'b0 : en ? a[0] : t; always @* begin y = t; z = 0; end",
                  "always @* if (s) t = 0; else if (en) t = a[1]; always @* begin y = t; z = 0; end"),
    "function": ("function g; input q; reg r; begin r = ~q; g = r; end endfunction\n"
                 "always @* begin y = 0; z = 0; if (en) y = g(a[0]); end",
                 "always @* begin y = en & ~a[0]; z = 0; end",
                 "always @* begin y = ~a[0]; z = 0; end"),
}


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
@pytest.mark.parametrize("name", LATCHES)
def test_verilog_ordinary_latch_is_still_compared(tmp_path, name):
    body, right, wrong = (("x.v", LATCH_HEAD + b + "\nendmodule\n") for b in LATCHES[name])
    golden = ("g.v", body[1])
    assert _run(formal_equiv.prove, _sv_manifest(tmp_path, golden, ("c.v", right[1]))) == PASS
    assert _run(formal_equiv.prove, _sv_manifest(tmp_path, golden, ("c.v", wrong[1]))) == FAIL


def test_latch_check_refuses_a_netlist_it_cannot_read():
    good = ("module \\m\n  wire \\q\n  wire width 2 \\d\n  process $p\n    sync always\n"
            "      update \\q \\d [1]\n  end\nend\n")
    assert latch_check.misread_latches(good, good) == []
    for old, new in (("\\d [1]", "\\d [2]"), ("\\d [1]", "\\e"), ("\\d [1]", "\\d"), ("\\d [1]", "?"),
                     ("    sync", "    assign \\q \\d [0]\n    sync")):
        with pytest.raises(ValueError):
            latch_check.misread_latches(good.replace(old, new), good)
    # A plain connection is a reader too, under either way Yosys writes names.
    held = ("module \\m\n  wire \\q\n  wire \\en\n  wire \\d\n  wire $n\n  wire {0}\n"
            "  cell $mux $c\n    connect \\A \\q\n    connect \\B \\d\n    connect \\S \\en\n"
            "    connect \\Y $n\n  end\n  process $p\n    sync always\n      update \\q $n\n"
            "  end\n  connect {0} $n\nend\n")
    assert latch_check.misread_latches(held.format("$priv"), good) == []
    for name in ("\\y", "$pub@7"):
        assert latch_check.misread_latches(held.format(name), good) == ["q in m"]
    mod = latch_check._Module("m")
    mod.widths = {"\\a": 4, "$b": 1}
    assert mod.bits("{ \\a [2:1] 2'0x $b }") == [("$b", 0), None, None, ("\\a", 1), ("\\a", 2)]


@needs_slang
def test_sv_held_value_the_rewrite_misses_is_never_a_proof(tmp_path, monkeypatch):
    src = ("g.sv", SV_HEAD + HELD["case"][0].format("") + "\nendmodule\n")
    monkeypatch.setattr(languages, "_latch_held_values", lambda text: text)
    res = formal_equiv.prove(_sv_manifest(tmp_path, src, src))
    assert res.status == SKIP
    assert "read before it is assigned" in res.items[0][2]


def test_sv_held_value_must_not_be_read_outside_its_latch():
    proc = ["  process $p", "    assign $r \\a", "    sync always", "      update $h $r", "  end"]
    held = {"$r": "$h"}
    languages._check_held(["  wire $r", *proc], held)
    for left in ("    connect \\A $r", "  connect \\y { $r \\b }", "    assign \\y $r [1:0]",
                 "      update \\y $r", "    switch $r"):
        with pytest.raises(RuntimeError, match="held value"):
            languages._check_held([*proc, "  process $q", left], held)
    with pytest.raises(RuntimeError, match="writers"):
        languages._check_held([*proc, "  process $q", "    assign $r \\b"], held)


@needs_slang
def test_sv_fsm_without_default_passes_lint_and_proof(tmp_path):
    fsm = ("module m (input logic clk, input logic [1:0] a, output logic [1:0] y);\n"
           "typedef enum logic [1:0] {A, B, C} st; st s = A, n;\n"
           "always_comb unique case (s) A: n = a[0] ? B : A; B: n = C; C: n = A; endcase\n"
           "always_ff @(posedge clk) s <= n; assign y = s; endmodule\n")
    ver = ("module m (input clk, input [1:0] a, output [1:0] y); reg [1:0] s = 0, n;\n"
           "always @* case (s) 0: n = a[0] ? 1 : 0; 1: n = 2; 2: n = %d; endcase\n"
           "always @(posedge clk) s <= n; assign y = s; endmodule\n")
    right = _sv_manifest(tmp_path, ("g.sv", fsm), ("c.v", ver % 0))
    assert _run(lint.lint, right) == PASS
    assert _run(formal_equiv.prove, right) == PASS
    assert _run(formal_equiv.prove,
                _sv_manifest(tmp_path, ("g.sv", fsm), ("c.v", ver % 1))) == FAIL


@needs_slang
@pytest.mark.parametrize("decl,key,val,cut", [
    ("parameter logic [3:0] S = 0", "S", 18, "y = 2"),
    ("parameter logic [3:0] S = 0", "S", -1, "y = 15"),
    ("parameter p::e_t S = p::A", "S", 5, "y = 1"),
    ("parameter p::e_t S = p::A", "S", 3, "y = 3"),        # fits, but no such member
])
def test_sv_parameter_value_must_fit(tmp_path, decl, key, val, cut):
    pkg = "package p; typedef enum logic [1:0] {A, B, C} e_t; endpackage\n"
    man = _sv_manifest(
        tmp_path,
        ("g.sv", pkg + f"module m #({decl}) (output logic [7:0] y); assign y = S; endmodule\n"),
        ("c.v", f"module m #(parameter S = 0) (output [7:0] y); assign {cut}; endmodule\n"),
        module={"param_sets": [{key: val}]})
    assert _run(formal_equiv.prove, man) == FAIL


@needs_slang
def test_sv_enum_parameter_of_a_local_type_is_skipped(tmp_path):
    src = ("g.sv", "module m #(parameter enum {A, B} E = A) (output logic y);\n"
                   "assign y = E == B; endmodule\n")
    man = _sv_manifest(tmp_path, src, src, module={"param_sets": [{"E": 1}]})
    assert _run(formal_equiv.prove, man) == SKIP


@needs_slang
def test_sv_parameters_do_not_relax_the_rules_of_the_design(tmp_path):
    src = ("g.sv", "package p; typedef enum logic [1:0] {A, B} e_t; endpackage\n"
                   "module m #(parameter int W = 2, parameter p::e_t E = p::A)\n"
                   "(input logic clk, input logic [1:0] a, output logic [1:0] y);\n"
                   "p::e_t s; always_ff @(posedge clk) s <= a; assign y = s; endmodule\n")
    for params in ({"W": 2}, {"W": 2, "E": 1}):
        man = _sv_manifest(tmp_path, src, src, module={"param_sets": [params]})
        with pytest.raises(RuntimeError, match="no implicit conversion"):
            lint.lint(man)


@needs_slang
@pytest.mark.parametrize("order", [("bad", "rom"), ("rom", "bad")])
def test_unprovable_module_does_not_hide_a_divergence(tmp_path, order):
    rom = ("module rom (input logic clk, input logic [1:0] a, output logic [7:0] y);\n"
           "logic [7:0] r [4]; initial $readmemh(\"r.hex\", r);\n"
           "always_ff @(posedge clk) y <= r[a]; endmodule\n")
    bad = "module bad (input logic a, output logic y); assign y = %sa; endmodule\n"
    man = _sv_manifest(tmp_path, ("g.sv", rom + bad % ""), ("c.sv", rom + bad % "~"), top="bad",
                       formal={"enabled": True, "modules": [{"name": n} for n in order]})
    res = formal_equiv.prove(man)
    assert res.status == FAIL
    assert {n: s for n, s, _ in res.items} == {"bad": FAIL, "rom": SKIP}


def test_config_that_cannot_run_does_not_hide_the_cells_of_another(tmp_path, monkeypatch):
    def stats(root, side, params, tmp, tag):
        if params["W"] == 1:
            raise languages.ToolMissing(["x"])
        return {"cells": 10 if tag.startswith("g") else 20}
    monkeypatch.setattr(synth_compare, "_stats", stats)
    monkeypatch.setattr(synth_compare, "have", lambda name: True)
    for sets in ([{"W": 1}, {"W": 2}], [{"W": 2}, {"W": 1}]):
        path = tmp_path / "m.yml"
        path.write_text(yaml.safe_dump({"golden": {}, "candidate": {},
                                        "synth": {"param_sets": sets}}))
        monkeypatch.setattr(synth_compare, "load_manifest",
                            lambda p: yaml.safe_load(Path(p).read_text()))
        res = synth_compare.compare(str(path))
        assert res.status == SKIP
        assert sorted(s for _, s, _ in res.items) == [INFO, SKIP]
        assert "golden=10 candidate=20 " in str(res.items)


@needs_slang
def test_sv_non_ascii_string(tmp_path):
    text = 'module m (input logic a, output logic y); initial $display("\u00c1"); ' \
           "assign y = a; endmodule\n"
    man = _sv_manifest(tmp_path, ("g.sv", ""), ("c.sv", ""))
    for name in ("g.sv", "c.sv"):
        (tmp_path / name).write_text(text, encoding="utf-8")
    for layer in (iface_check.check, lint.lint, formal_equiv.prove):
        assert _run(layer, man) == PASS, layer


def test_sv_ast_refuses_what_it_does_not_know():
    def root(*members):
        return {"kind": "Root", "members": [{"kind": "Instance", "name": "m", "body": {
            "kind": "InstanceBody", "members": list(members)}}]}
    sv_ast.check(root({"kind": "Variable", "name": "v"}))
    for bad in ({"kind": "NewThing"}, {"kind": "Variable", "name": "v", "newField": 1},
                {"kind": "ProceduralBlock", "procedureKind": "New", "body": {"kind": "Empty"}},
                {"kind": "Block", "blockKind": "New"}):
        with pytest.raises(sv_ast.Unsupported):
            sv_ast.check(root(bad))
    for unreadable in (None, {"kind": "Root"}, root({"kind": "Invalid"})):
        with pytest.raises(sv_ast.BadDump):
            sv_ast.check(unreadable)


def test_sv_unreadable_ast_is_never_a_proof(tmp_path, monkeypatch):
    def output(cmd, cwd, *, input_text=None, **_):
        return 0, "Build succeeded: 0 errors, 0 warnings\n" + input_text.split("log ")[-1]
    monkeypatch.setattr(languages, "run_output", output)
    monkeypatch.setattr(languages, "tool", lambda name: name)
    with pytest.raises(RuntimeError, match="cannot be checked"):
        languages._run_slang(tmp_path, ["read_slang x.sv"], "x", supported_only=True)


@pytest.mark.parametrize("text,want", [
    ("s <= 'X';", True), ('v <= "01-1";', True), ('v <= x"ZZ";', True), ("s <= std_logic'('U');", True),
    ("s <= std_logic'left;", True), ("s <= '1'; -- 'X'", False), ("/* 'X'\n */ s <= '0';", False),
    ("s <= v(v'left); t <= '0';", False), ('v <= x"0F"; w <= "0_1";', False), ('report "bad-X value";', False)])
def test_vhdl_writes_x(tmp_path, text, want):
    (tmp_path / "a.vhd").write_text(text, encoding="utf-8")
    assert languages.vhdl_writes_x(tmp_path, ["a.vhd"]) is want
