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


@pytest.mark.parametrize("val", ['A"B', "A B", "A\\B", "1", "-3", 1.5, [1]])
def test_unsafe_string_parameter_is_rejected(val):
    import languages
    with pytest.raises(ValueError):
        languages.verilog_param_cmds("top", {"MODE": val, "TAG": "RUN"})
    with pytest.raises(ValueError):
        languages.ghdl_generic_args({"MODE": val})


def test_string_parameter_is_never_coerced():
    import languages
    cmds, suffix = languages.verilog_param_cmds("top", {"MODE": "ADD", "W": 3})
    assert cmds == ['chparam -set MODE "ADD" top', "chparam -set W 3 top"] and suffix == ""
    assert languages.ghdl_generic_args({"MODE": "ADD", "W": 3}) == ["-gMODE=ADD", "-gW=3"]


def test_numeric_looking_string_parameter_never_passes():
    # MODE="1" used to reach Verilog as the integer 1 (never equal to "1") and
    # VHDL as the string "1": the bad candidate matched the mis-set golden.
    assert _run(formal_equiv.prove,
                str(STRPARAM / "parity_numstr_bad.yml")) in (FAIL, SKIP)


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


def _fake_yosys(monkeypatch, outputs):
    # Drive _prove_yosys with canned yosys output, one entry per yosys run.
    outs = iter(outputs)
    monkeypatch.setattr(formal_equiv, "_read_cmds", lambda *a, **k: [])
    monkeypatch.setattr(formal_equiv, "_list_names", lambda *a, **k: ([], set()))
    monkeypatch.setattr(formal_equiv, "run_output", lambda *a, **k: (0, next(outs)))
    return formal_equiv._prove_yosys(Path("."), {"golden": {}, "candidate": {}}, "t", "t",
                                     {}, {}, Path("."), None, 8, 0, "clk2fflogic")


def test_yosys_crash_verdicts(monkeypatch):
    # An assert (or a crash with no ERROR line) before equiv_status -> SKIP.
    st, detail = _fake_yosys(monkeypatch, ["ERROR: Assert `count_id(wire->name) == 0' failed"])
    assert st == SKIP and "could not run" in detail and "count_id" in detail
    st, _ = _fake_yosys(monkeypatch, ["Segmentation fault"])
    assert st == SKIP
    # Unproven cells, then the bounded miter dies -> SKIP, not FAIL.
    st, detail = _fake_yosys(monkeypatch, ["Found a total of 3 unproven $equiv cells.",
                                           "ERROR: out of memory"])
    assert st == SKIP and "bounded check could not run" in detail
    # A real counterexample is still a FAIL, even if its trace does not parse.
    st, _ = _fake_yosys(monkeypatch, ["Found a total of 3 unproven $equiv cells.",
                                      "SAT proof finished - model found: FAIL!"])
    assert st == FAIL


# --- L2 base case: induction alone never checks the initial state -------------
INITVAL = ROOT / "tests" / "fixtures" / "initval"
_PROVEN = "Equivalence successfully proven!\n"
_MARK = formal_equiv._BASE_MARK + "\n"
_BASE_OK = "SAT proof finished - no model found: SUCCESS!\n"


def test_base_case_verdicts(monkeypatch):
    # Induction closed and the base case holds -> PASS.
    st, _ = _fake_yosys(monkeypatch, [_PROVEN + _MARK + _BASE_OK])
    assert st == PASS
    # Induction closed but the sides disagree from the initial state -> FAIL.
    st, detail = _fake_yosys(monkeypatch,
                             [_PROVEN + _MARK + "SAT proof finished - model found: FAIL!"])
    assert st == FAIL and "initial state" in detail
    # Yosys died in or before the base check -> SKIP, never PASS.
    st, _ = _fake_yosys(monkeypatch, [_PROVEN + _MARK + "ERROR: out of memory"])
    assert st == SKIP
    st, _ = _fake_yosys(monkeypatch, [_PROVEN + "ERROR: out of memory"])
    assert st == SKIP
    # A SAT verdict printed before the base check never counts for it.
    st, _ = _fake_yosys(monkeypatch, [_PROVEN + _BASE_OK + _MARK + "ERROR: out of memory"])
    assert st == SKIP
    # "proven" printed after the marker is not the induction's verdict.
    st, _ = _fake_yosys(monkeypatch, ["Found a total of 3 unproven $equiv cells.\n" + _MARK
                                      + _PROVEN + _BASE_OK, _BASE_OK])
    assert st != PASS


def test_initial_values_good_passes():
    assert _run(formal_equiv.prove, str(INITVAL / "parity_good.yml")) in (PASS, SKIP)


def test_initial_value_mismatch_never_passes():
    # Golden counter starts at 0, candidate at 1: y rises one clock early, 254
    # clocks in. Induction closes at depth 4 because it assumes the paired
    # counters already agree; only the base case sees that they never did.
    assert _run(formal_equiv.prove, str(INITVAL / "parity_bad.yml")) in (FAIL, SKIP)


# --- top-level ports are never renamed, and must correspond -------------------
ESCPORT = ROOT / "tests" / "fixtures" / "escport"


def test_escaped_port_is_never_demoted():
    # The golden output \genblk1.g.a_b_c looks like a wrapper scope. Stripping
    # it used to make it lose a collision to the internal wire \g_a.b.c, and
    # the candidate's g_a_b_c was then compared with that wire: a PASS that
    # never looked at the real output.
    assert _run(formal_equiv.prove, str(ESCPORT / "parity_bad.yml")) in (FAIL, SKIP)


def test_ports_are_never_renamed():
    ports = {"genblk1.g.a_b_c"}
    wires = ["genblk1.g.a_b_c", "g_a.b.c"]
    ren = formal_equiv._prepass_renames((wires, ports), (["g_a_b_c"], {"g_a_b_c"}))
    assert all(old not in ports for old, _ in ren)
    assert formal_equiv._scope_renames(wires, ["g_a_b_c"], ports) == []
    assert formal_equiv._port_mismatch((wires, ports), ([], {"g_a_b_c"}))
    assert formal_equiv._port_mismatch((["a.b"], {"a.b", "y"}), ([], {"a_b", "y"})) == ""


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
