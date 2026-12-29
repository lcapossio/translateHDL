# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""What surrounds the proof: other runs in the same folder, the path of that
folder, tools that cannot build a design, the waveform window, the options."""

from __future__ import annotations

import subprocess
import sys
import types
from pathlib import Path

import _cocotb_run
import compare_traces
import compare_waveforms
import formal_equiv
import iface_check
import languages
import lint
import manifest as manifest_mod
import parity
import pytest
import synth_compare
import yaml
from _common import (
    COULD_NOT_RUN,
    FAIL,
    PASS,
    SKIP,
    LayerResult,
    ToolMissing,
    have,
    load_manifest,
    tool,
)
from test_parity import needs_slang

needs_yosys = pytest.mark.skipif(not have("yosys"), reason="needs yosys")
needs_ghdl = pytest.mark.skipif(not have("ghdl"), reason="needs ghdl")
needs_icarus = pytest.mark.skipif(not (have("iverilog") and have("vvp")), reason="needs iverilog")

ADD_VHDL = """library ieee; use ieee.std_logic_1164.all; use ieee.numeric_std.all;
entity cnt is generic(W: integer := 4; UP: boolean := true);
port(clk: in std_logic; a: in std_logic_vector(W-1 downto 0); q: out std_logic_vector(W-1 downto 0));
end;
architecture r of cnt is begin process(clk) begin if rising_edge(clk) then
q <= std_logic_vector(unsigned(a) + %d); end if; end process; end;
"""
ADD_VERILOG = ("module cnt #(parameter W = 4)(input clk, input [W-1:0] a, output reg [W-1:0] q);\n"
               "always @(posedge clk) q <= a + %s; endmodule\n")
# GHDL analyses and simulates `abs` of an integer signal, but cannot synthesise it.
ABS_VHDL = """library ieee; use ieee.std_logic_1164.all; use ieee.numeric_std.all;
entity cnt is port(clk: in std_logic; a: in std_logic_vector(3 downto 0);
q: out std_logic_vector(3 downto 0)); end;
architecture r of cnt is signal i: integer range -8 to 7 := 0; begin i <= to_integer(signed(a));
process(clk) begin if rising_edge(clk) then q <= std_logic_vector(to_unsigned(abs(i), 4)); end if;
end process; end;
"""


def _manifest(work: Path, golden: str, candidate: str, *, module=None, **sections) -> str:
    """Golden is Verilog; the candidate is VHDL if it has an architecture."""
    sides = {}
    for side, text in (("golden", golden), ("candidate", candidate)):
        lang, end = ("vhdl", "vhd") if "architecture" in text else ("verilog", "v")
        (work / f"{side}.{end}").write_text(text, encoding="utf-8")
        sides[side] = {"language": lang, "top": "cnt", "sources": [f"{side}.{end}"]}
    path = work / "m.yml"
    path.write_text(yaml.safe_dump({
        "version": 1, "name": "m", **sides, "synth": {"tolerance_pct": 1000},
        "formal": {"induct_depth": 4, "modules": [{"name": "cnt", **(module or {})}]},
        **sections}), encoding="utf-8")
    return str(path)


# --- other runs in the same folder --------------------------------------------
@needs_yosys
@needs_ghdl
def test_library_of_another_run_is_not_read(tmp_path, monkeypatch):
    """The other run analyses the right design between two steps of this one."""
    other = tmp_path / "other.vhd"
    other.write_text(ADD_VHDL % 1, encoding="utf-8")
    real = languages.ghdl_generic_args

    def meanwhile(*args):
        subprocess.run([tool("ghdl"), "-a", "--std=08", other.name], cwd=tmp_path, check=True)
        return real(*args)

    monkeypatch.setattr(languages, "ghdl_generic_args", meanwhile)
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VHDL % 2)
    assert formal_equiv.prove(man).status == FAIL


TB_VERILOG = """`timescale 1ns/1ps
module tb; reg clk = 0; reg [3:0] a = 3; wire [3:0] q; reg [4095:0] w;
cnt u(clk, a, q);
initial begin if ($value$plusargs("WAVE=%s", w)) begin $dumpfile(w); $dumpvars(0, tb); end
repeat (8) #5 clk = ~clk; $display("TRACE q=%0d", q); $finish; end endmodule
"""
TB_VHDL = """library ieee; use ieee.std_logic_1164.all; use ieee.numeric_std.all; use std.textio.all;
entity tb is end; architecture s of tb is signal clk: std_logic := '0';
signal a: std_logic_vector(3 downto 0) := "0011"; signal q: std_logic_vector(3 downto 0); begin
u: entity work.cnt port map (clk => clk, a => a, q => q);
process variable l: line; begin for i in 1 to 8 loop wait for 5 ns; clk <= not clk; end loop; wait for 0 ns;
write(l, string'("TRACE q=") & integer'image(to_integer(unsigned(q)))); writeline(output, l); wait; end process; end;
"""


@needs_yosys
@needs_ghdl
@needs_icarus
def test_run_leaves_the_folder_as_it_was(tmp_path):
    (tmp_path / "tb.v").write_text(TB_VERILOG, encoding="utf-8")
    (tmp_path / "tb.vhd").write_text(TB_VHDL, encoding="utf-8")
    sides = {"golden": {"language": "verilog", "top": "tb", "sources": ["tb.v", "golden.v"]},
             "candidate": {"language": "vhdl", "top": "tb", "sources": ["candidate.vhd", "tb.vhd"]}}
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VHDL % 1, simulation={
        "trace": sides, "waveform": {**sides, "signals": {"q": ["tb.q", "tb.q"]}}})
    for name in ("work-obj08.cf", ".tb.vvp"):
        (tmp_path / name).write_text("the user's", encoding="utf-8")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    for _, name, layer in parity.LAYERS:
        if name != "properties":
            res = parity._run_layer(layer, man, name)
            assert res.rollup() == PASS, (name, res.detail, res.items)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


# --- the path of the folder ---------------------------------------------------
@needs_yosys
@pytest.mark.parametrize("candidate", (
    ADD_VERILOG, pytest.param(ADD_VHDL, marks=needs_ghdl)), ids=("verilog", "vhdl"))
def test_folder_with_a_space_in_its_path(tmp_path, candidate):
    work = tmp_path / "my dir (x) \u00e9"
    work.mkdir()
    for add, want in ((1, PASS), (2, FAIL)):
        man = _manifest(work, ADD_VERILOG % 1, candidate % add)
        assert formal_equiv.prove(man).status == want, (add, want)
        assert synth_compare.compare(man).status == PASS
        assert lint.lint(man).status == PASS


@needs_icarus
def test_waveform_in_a_folder_with_a_space_in_its_path(tmp_path):
    work = tmp_path / "my dir (x) \u00e9"
    work.mkdir()
    bench = BENCH % ("reg e = 0;", "initial begin #50 e = %d; #50 $finish; end")
    for value, want in ((1, PASS), (0, FAIL)):
        got, res = _waves(work, bench % 1, bench % value, {"e": ("tb.e", "tb.e")})
        assert got["e"] == want, res.items


@needs_slang
def test_systemverilog_in_a_folder_with_a_space_is_skipped(tmp_path):
    """`read_slang` takes no such path below the manifest: that is no difference."""
    (tmp_path / "my rtl").mkdir()
    man = Path(_manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1))
    (tmp_path / "candidate.v").rename(tmp_path / "my rtl" / "candidate.sv")
    man.write_text(man.read_text(encoding="utf-8").replace("candidate.v", "my rtl/candidate.sv").replace(
        "candidate:\n  language: verilog", "candidate:\n  language: systemverilog"), encoding="utf-8")
    assert "systemverilog" in man.read_text(encoding="utf-8")
    res = formal_equiv.prove(str(man))
    assert res.status == SKIP and "path with whitespace" in str(res.items), res.items


# --- a design the tool cannot build -------------------------------------------
@needs_yosys
@needs_ghdl
def test_vhdl_that_ghdl_cannot_synthesise_is_no_difference(tmp_path):
    man = _manifest(tmp_path, ADD_VERILOG % 1, ABS_VHDL)
    for layer in (formal_equiv.prove, synth_compare.compare):
        res = layer(man)
        assert res.status == SKIP and "GHDL that can synthesise 'cnt'" in str(res.items), res.items


@needs_yosys
@needs_ghdl
def test_vhdl_with_an_error_still_fails(tmp_path):
    man = _manifest(tmp_path, ADD_VERILOG % 1, (ADD_VHDL % 1).replace("unsigned(a)", "nowhere"))
    assert formal_equiv.prove(man).status == FAIL


@needs_yosys
@needs_ghdl
def test_vhdl_with_a_generic_it_lacks_fails(tmp_path):
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VHDL % 1,
                    module={"configs": [{"candidate": {"WIDTH": 4}}]})
    res = formal_equiv.prove(man)
    assert res.status == FAIL and 'no generic "width"' in str(res.items), res.items


# --- the waveform window ------------------------------------------------------
PULSE = "module cnt(output reg e, output reg k); initial begin e = %d; k = 0; %s end endmodule\n"
PULSE_TB = """module tb; wire e, k; reg [4095:0] w; cnt u(e, k);
initial begin if ($value$plusargs("WAVE=%s", w)) begin $dumpfile(w); $dumpvars(0, tb); end
#100 $dumpflush; #1 $finish; end reg t = 0; always #1 t = ~t; endmodule
"""


@needs_icarus
@pytest.mark.parametrize(("golden", "candidate", "start", "want"), (
    ((0, ""), (1, ""), 0, FAIL),
    ((0, ""), (1, ""), 25, FAIL),                   # never changes after the start
    ((0, "#50 e = 0;"), (0, "#50 e = 1;"), 25, FAIL),       # after the golden's last change
    ((1, "#10 e = 0;"), (0, "#10 e = 0;"), 25, PASS),       # they settle before it
), ids=("from-0", "constant", "late", "settled"))
def test_waveform_differences_in_the_window(tmp_path, golden, candidate, start, want):
    (tmp_path / "tb.v").write_text("`timescale 1ps/1ps\n" + PULSE_TB, encoding="utf-8")
    sides = {side: {"language": "verilog", "top": "tb", "sources": ["tb.v", f"{side}.v"]}
             for side in ("golden", "candidate")}
    man = _manifest(tmp_path, PULSE % golden, PULSE % candidate, simulation={"waveform": {
        **sides, "start_ps": start, "signals": {"e": ["tb.e", "tb.e"], "k": ["tb.k", "tb.k"]}}})
    res = compare_waveforms.compare(man)
    assert res.status == want, res.items


@needs_icarus
@pytest.mark.parametrize(("golden", "candidate", "end", "want"), (
    (";", "e = 1;", None, SKIP),                     # stopped before or after the change?
    (";", "e = 1;", 99, PASS),
    ("e = 1'bx;", "e = 1;", None, FAIL),            # both change, to different values
    (";", ";", 10, None),
), ids=("last-instant", "end-before-it", "both-change", "empty-window"))
def test_waveform_where_the_simulation_stops(tmp_path, golden, candidate, end, want):
    tb = PULSE_TB.replace("#100 $dumpflush; #1 $finish;", "#100 #0 #0 $finish;")
    (tmp_path / "tb.v").write_text("`timescale 1ps/1ps\n" + tb, encoding="utf-8")
    sides = {side: {"language": "verilog", "top": "tb", "sources": ["tb.v", f"{side}.v"]}
             for side in ("golden", "candidate")}
    man = _manifest(tmp_path, PULSE % (0, "#100 " + golden), PULSE % (0, "#100 " + candidate),
                    simulation={"waveform": {**sides, "start_ps": 25, "signals": {
                        "e": ["tb.e", "tb.e"]}, **({"end_ps": end} if end else {})}})
    if want is None:
        with pytest.raises(ValueError, match="nothing to compare"):
            compare_waveforms.compare(man)
        return
    res = compare_waveforms.compare(man)
    assert res.status == want, res.items


def test_values_as_different_tools_write_them():
    def same(one, two):
        return compare_waveforms.same_value(*(
            compare_waveforms.read_value(v + (" !" if v[0] in "br" else "!"))[1] for v in (one, two)))

    for one, two in (("bUUUU", "bx"), ("b0011", "b11"), ("b0000", "b0"), ("bxx01", "bx01"),
                     ("b00x", "b0x"), ("bzz1", "bz1"), ("U", "z"), ("U", "x"), ("H", "1"), ("L", "0"),
                     ("W", "x"), ("-", "x"), ("bHL", "b10"), ("r1.5", "r1.50"), ("r0.1", "r0.10000000000000001")):
        assert same(one, two), (one, two)
    for one, two in (("b000x", "bxxxx"), ("z", "x"), ("U", "0"), ("L", "1"), ("bz1", "b01"),
                     ("r1.5", "r99"), ("r1", "1")):
        assert not same(one, two), (one, two)


def _waves(work, golden, candidate, signals, **window):
    """The verdicts per signal for two benches; one with an architecture is VHDL."""
    sides = {}
    for side, text in (("golden", golden), ("candidate", candidate)):
        lang, end = ("vhdl", "vhd") if "architecture" in text else ("verilog", "v")
        (work / f"wave_{side}.{end}").write_text(text.replace("WAVE=@", "WAVE=%s"), encoding="utf-8")
        sides[side] = {"language": lang, "top": "tb", "sources": [f"wave_{side}.{end}"]}
    sides["golden"].update({"std": "08"} if sides["golden"]["language"] == "vhdl" else {})
    man = _manifest(work, golden, candidate, simulation={"waveform": {
        **sides, "signals": {name: list(pair) for name, pair in signals.items()}, **window}})
    res = compare_waveforms.compare(man)
    return {name: status for name, status, _ in res.items}, res


BENCH = """`timescale 1ps/1ps
module tb; %s reg [4095:0] w; reg t = 0; always #1 t = ~t;
initial if ($value$plusargs("WAVE=@", w)) begin $dumpfile(w); $dumpvars(0, tb); end
%s endmodule
"""


@needs_icarus
def test_waveform_of_a_real(tmp_path):
    bench = BENCH % ("real r;", "initial begin r = 1.5; #50 r = %s; #50 $finish; end")
    for value, want in (("2.5", PASS), ("99.0", FAIL)):
        got, res = _waves(tmp_path, bench % "2.5", bench % value, {"r": ("tb.r", "tb.r")})
        assert got["r"] == want, res.items


@needs_icarus
def test_waveform_of_z_is_not_x(tmp_path):
    bench = BENCH % ("reg e = 0;", "initial begin #50 e = 1'b%s; #50 $finish; end")
    got, res = _waves(tmp_path, bench % "z", bench % "x", {"e": ("tb.e", "tb.e")})
    assert got["e"] == FAIL, res.items


@needs_icarus
def test_waveform_of_a_net_with_several_names(tmp_path):
    """The file has one code for them, and each is to be compared."""
    bench = BENCH % ("reg s = 0; wire x = ~s; wire z = s;",
                     "always #5 s = ~s; initial #60 $finish;")
    got, res = _waves(tmp_path, bench, bench, {
        "a": ("tb.x", "tb.z"), "b": ("tb.x", "tb.x"), "c": ("tb.z", "tb.z")})
    assert (got["a"], got["b"], got["c"]) == (FAIL, PASS, PASS), res.items


@needs_icarus
@pytest.mark.parametrize("window", ({}, {"end_ps": 190}))
def test_waveform_of_a_simulation_that_stops_early(tmp_path, window):
    bench = BENCH % ("reg e = 0;", "initial begin %s $finish; end")
    got, res = _waves(tmp_path, bench % "#50 e = 1; #150", bench % "#30", {"e": ("tb.e", "tb.e")},
                      **window)
    assert res.rollup() == SKIP and got["window"] == SKIP, res.items
    # Up to where both run, they are equal.
    got, res = _waves(tmp_path, bench % "#50 e = 1; #150", bench % "#30", {"e": ("tb.e", "tb.e")},
                      end_ps=29)
    assert res.rollup() == PASS, res.items


@needs_icarus
def test_waveform_change_that_stops_only_its_own_side(tmp_path):
    """The other one goes on, so that it did not change there is certain."""
    bench = BENCH % ("reg e = 0;", "initial #%d e = 1; always @(posedge e) $finish;")
    got, res = _waves(tmp_path, bench % 50, bench % 60, {"e": ("tb.e", "tb.e")})
    assert got["e"] == FAIL, res.items


@needs_ghdl
@needs_icarus
def test_waveform_of_a_pull_up(tmp_path):
    golden = """library ieee; use ieee.std_logic_1164.all; entity tb is end;
architecture r of tb is signal sda: std_logic; begin sda <= 'H';
process begin sda <= '0'; wait for 50 ps; sda <= 'Z'; wait for 50 ps; std.env.stop; wait; end process;
end;
"""
    bench = BENCH % ("reg o = 0; tri1 sda; assign sda = o ? 1'bz : 1'b0;",
                     "initial begin #50 o = %d; #50 $finish; end")
    for released, want in ((1, PASS), (0, FAIL)):
        got, res = _waves(tmp_path, golden, bench % released, {"sda": ("tb.sda", "tb.sda")}, end_ps=99)
        assert got["sda"] == want, res.items


@needs_icarus
def test_waveform_of_an_event(tmp_path):
    """It is not a level: what counts is when it was triggered."""
    bench = BENCH % ("event e;", "initial begin %s #20 -> e; #20 $finish; end")
    for golden, want in (("#20", PASS), ("#30", FAIL)):
        got, res = _waves(tmp_path, bench % golden, bench % "#20", {"e": ("tb.e", "tb.e")}, end_ps=59)
        assert got["e"] == want, res.items


@needs_icarus
def test_waveform_that_compares_nothing_is_no_pass(tmp_path):
    bench = BENCH % ("reg e = 0;", "initial begin #%d e = 1; #50 $finish; end")
    for window in ({"start_ps": 5, "end_ps": 5}, {"end_ps": 0}):
        with pytest.raises(ValueError, match="nothing to compare"):
            _waves(tmp_path, bench % 10, bench % 20, {"e": ("tb.e", "tb.e")}, **window)
    with pytest.raises(ValueError, match="names nothing"):
        _waves(tmp_path, bench % 10, bench % 20, {})


def test_waveform_with_changes_closer_than_a_picosecond_is_not_compared(tmp_path):
    vcd = tmp_path / "w.vcd"
    vcd.write_text("$timescale 1 fs $end\n$scope module tb $end\n$var reg 1 ! s $end\n"
                   "$upscope $end\n$enddefinitions $end\n#0\n0!\n#5100\n1!\n#5200\n0!\n#9000\n",
                   encoding="utf-8")
    with pytest.raises(ToolMissing, match="finer than 1 ps, for s"):
        compare_waveforms.parse_vcd(vcd, {"s": "tb.s"})


def test_waveform_value_of_an_unknown_kind_is_not_skipped_over(tmp_path):
    vcd = tmp_path / "w.vcd"
    vcd.write_text("$timescale 1 ps $end\n$scope module tb $end\n$var string 1 ! s $end\n"
                   "$upscope $end\n$enddefinitions $end\n#0\nsabc !\n#5\n", encoding="utf-8")
    with pytest.raises(ToolMissing, match="of a kind this reads"):
        compare_waveforms.parse_vcd(vcd, {"s": "tb.s"})


@pytest.mark.parametrize("results", (None, "<testsuites/>", "<testsuites><testsuite/></testsuites>"))
def test_cocotb_run_without_a_test_is_no_success(tmp_path, results):
    path = tmp_path / "results.xml"
    if results:
        path.write_text(results, encoding="utf-8")
    with pytest.raises((OSError, ValueError)):
        _cocotb_run._has_failures(path)


@needs_icarus
def test_trace_of_the_wrong_side_fails(tmp_path):
    (tmp_path / "tb.v").write_text(TB_VERILOG, encoding="utf-8")
    sides = {side: {"language": "verilog", "top": "tb", "sources": ["tb.v", f"{side}.v"]}
             for side in ("golden", "candidate")}
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 2, simulation={"trace": sides})
    assert compare_traces.compare(man).status == FAIL


# --- the configuration and the options ----------------------------------------
@needs_yosys
def test_configs_must_name_the_sides(tmp_path):
    differ_at_8 = ADD_VERILOG % "(W == 8 ? 2 : 1)"
    for configs, want in (([{"W": 8}], None), ([{"golden": {"W": 8}, "candidate": {"W": 8}}], FAIL),
                          ([{"golden": {"W": 4}}], PASS)):
        man = _manifest(tmp_path, ADD_VERILOG % 1, differ_at_8, module={"configs": configs})
        if want is None:
            with pytest.raises(ValueError, match="takes `golden:`"):
                formal_equiv.prove(man)
            assert manifest_mod.run(man).status == FAIL
        else:
            assert formal_equiv.prove(man).status == want, configs


@pytest.mark.parametrize("wrong", (["--strct"], ["--stric"], ["--only"], ["--expect"],
                                   ["--only", "L2,L9"], ["--expect", "maybe"], ["another.yml"]))
def test_unknown_options_are_refused(monkeypatch, wrong):
    monkeypatch.setattr(sys, "argv", ["parity.py", "m.yml", *wrong])
    with pytest.raises(SystemExit) as stop:
        parity.main()
    assert stop.value.code == 2


@needs_yosys
@pytest.mark.parametrize("module", (
    {"config": [{"golden": {"W": 8}, "candidate": {"W": 8}}]},
    {"configs": [{"golden": {"W": 4}, "candidate": {"W": 4}}], "param_sets": [{"W": 8}]},
), ids=("misspelt", "two-kinds"))
def test_parameters_that_would_be_ignored_are_refused(tmp_path, module):
    """The two differ for W = 8 only, which neither manifest gets proven."""
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % "(W == 8 ? 2 : 1)", module=module)
    assert manifest_mod.run(man).status == FAIL
    with pytest.raises(ValueError, match="unknown key 'config'|exclude each other"):
        formal_equiv.prove(man)


def test_keys_that_nothing_reads_are_named(tmp_path):
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1, sinth={}, **{"x-common": {"any": 1}},
                    simulation={"trace": {"markr": "T"}})
    res = manifest_mod.run(man)
    unknown = [detail for _, status, detail in res.items if status == FAIL and "unknown key" in detail]
    assert len(unknown) == 2 and "'synth'" in str(unknown) and "'marker'" in str(unknown), res.items


def _parity(monkeypatch, capsys, *args) -> tuple[int, str]:
    monkeypatch.setattr(sys, "argv", ["parity.py", *args])
    code = parity.main()
    return code, capsys.readouterr().out


def test_layers_that_compare_no_behaviour_are_no_evidence(tmp_path, monkeypatch, capsys):
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 2)
    code, out = _parity(monkeypatch, capsys, man, "--only", "MAN,L0", "--strict")
    assert code != 0 and "RESULT: INCOMPLETE" in out, out


@pytest.mark.parametrize("how", (["--strict"], ["--expect", "incomplete"]))
def test_properties_asked_for_by_name_must_exist(tmp_path, monkeypatch, capsys, how):
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1)
    code, out = _parity(monkeypatch, capsys, man, "--only", "L2b", *how)
    assert code != 0 and "checked nothing" in out, out


@pytest.mark.parametrize("args", (
    ["none.yml", "--expect", "fail"], ["list.yml", "--expect", "fail"],
    ["m.yml", "--only", "L2", "--only", "L0"],
    ["m.yml", "--expect", "fail", "--expect", "pass"]))
def test_run_that_was_not_asked_for_does_not_start(tmp_path, monkeypatch, args):
    _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1)
    (tmp_path / "list.yml").write_text("[1, 2", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["parity.py", str(tmp_path / args[0]), *args[1:]])
    with pytest.raises(SystemExit) as stop:
        parity.main()
    assert stop.value.code == 2


def test_layers_may_be_listed_with_spaces():
    assert parity._tags("L0, L2") == {"L0", "L2"}


def _manifest_with(work: Path, old: str, new: str, golden=ADD_VERILOG % 1,
                   candidate=ADD_VERILOG % "(W == 8 ? 2 : 1)", **sections) -> str:
    """A manifest of which one piece of text is changed. The two sides differ for W = 8."""
    path = Path(_manifest(work, golden, candidate, **sections))
    text = path.read_text(encoding="utf-8")
    assert old in text, text
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    return str(path)


@pytest.mark.parametrize("args", (["--expect", "fail"], ["--only", "L2"]))
@pytest.mark.parametrize("twice", (
    "formal:\n  modules: [{name: cnt, param_sets: [{W: 8}]}]\nformal:",
    "formal:\n  modules: [{name: cnt, param_sets: [{W: 8}], param_sets: [{W: 4}]}]\nold:"))
def test_key_given_twice_is_refused(tmp_path, monkeypatch, capsys, twice, args):
    """YAML would keep the last, and the configuration that differs is in the first."""
    man = _manifest_with(tmp_path, "formal:", twice)
    monkeypatch.setattr(sys, "argv", ["parity.py", man, *args])
    with pytest.raises(SystemExit) as stop:
        parity.main()
    assert stop.value.code == 2 and "is given twice" in capsys.readouterr().err


def test_key_that_overrides_a_merged_one_is_fine(tmp_path):
    path = tmp_path / "m.yml"
    path.write_text("x-a: &a {language: vhdl, top: a}\ngolden: {<<: *a, top: b}\n", encoding="utf-8")
    assert load_manifest(path)["golden"] == {"language": "vhdl", "top": "b"}


@needs_yosys
def test_parameters_of_a_side_are_those_that_are_proven(tmp_path):
    """The two differ for W = 8, which is what the manifest says the sides have."""
    at_8 = "top: cnt\n  params: {W: 8}\n"
    man = _manifest_with(tmp_path, "top: cnt\n", at_8)
    Path(man).write_text(at_8.join(Path(man).read_text(encoding="utf-8").rsplit("top: cnt\n", 1)),
                         encoding="utf-8")
    assert formal_equiv.prove(man).status == FAIL
    # A list that leaves W = 8 out is no proof of what the sides are.
    for module, want in (({"param_sets": [{"W": 8}]}, FAIL), ({"param_sets": [{"W": 4}]}, None)):
        data = load_manifest(man)
        data["formal"]["modules"][0].update(module)
        Path(man).write_text(yaml.safe_dump(data), encoding="utf-8")
        if want:
            assert formal_equiv.prove(man).status == want
        else:
            assert manifest_mod.run(man).status == FAIL
            with pytest.raises(ValueError, match="would not be proven"):
                formal_equiv.prove(man)


def test_parameters_of_a_bench_are_refused(tmp_path):
    side = {"language": "verilog", "top": "tb", "sources": ["golden.v"]}
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1, simulation={"trace": {
        "golden": {**side, "params": {"W": 8}}, "candidate": side}})
    assert "unknown key 'params'" in str(manifest_mod.run(man).items)


def test_misspelt_key_is_refused_with_only_one_layer(tmp_path, monkeypatch, capsys):
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1, simulaton={})
    monkeypatch.setattr(sys, "argv", ["parity.py", man, "--only", "L0"])
    with pytest.raises(SystemExit) as stop:
        parity.main()
    assert stop.value.code == 2 and "'simulaton'" in capsys.readouterr().err


@needs_yosys
def test_strict_wants_a_formal_section_to_prove_something(tmp_path, monkeypatch, capsys):
    trace = {side: {"language": "verilog", "top": "tb", "sources": ["tb.v", f"{side}.v"]}
             for side in ("golden", "candidate")}
    (tmp_path / "tb.v").write_text(TB_VERILOG, encoding="utf-8")
    for formal in ({"modules": []}, {"enabled": False}):
        man = Path(_manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1, simulation={"trace": trace}))
        data = load_manifest(man)
        data["formal"] = formal
        man.write_text(yaml.safe_dump(data), encoding="utf-8")
        for expected in ([], ["--expect", "pass"]):
            code, out = _parity(monkeypatch, capsys, str(man), "--only", "L2,L3a", "--strict", *expected)
            assert code != 0, out


@pytest.mark.parametrize("args", ([], ["--strict"], ["--expect", "fail"]))
def test_layer_that_crashes_is_no_divergence(tmp_path, monkeypatch, capsys, args):
    def crash(_):
        raise KeyError("EN")

    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1)
    monkeypatch.setattr(parity, "LAYERS", [("L2", "formal SEC", crash)])
    code, out = _parity(monkeypatch, capsys, man, "--only", "L2", *args)
    assert code != 0 and "NOT equivalent" not in out and "RESULT: ERROR" in out, out


def test_empty_interface_section_is_like_none(tmp_path):
    man = _manifest_with(tmp_path, "formal:", "interface:\nformal:", candidate=ADD_VERILOG % 1)
    assert iface_check.check(man).rollup() == PASS


def test_both_sides_get_the_same_random_numbers(tmp_path, monkeypatch):
    """cocotb takes its seed from the clock, unless it is given one."""
    given = []

    class Runner:
        def build(self, **_):
            pass

        def test(self, **kwargs):
            given.append(kwargs.get("seed"))
            (tmp_path / "results.xml").write_text(
                "<testsuites><testsuite><testcase/></testsuite></testsuites>", encoding="utf-8")
            return tmp_path / "results.xml"

    module = types.ModuleType("cocotb_tools.runner")
    module.get_runner = lambda _: Runner()
    monkeypatch.setitem(sys.modules, "cocotb_tools", types.ModuleType("cocotb_tools"))
    monkeypatch.setitem(sys.modules, "cocotb_tools.runner", module)
    monkeypatch.setattr(_cocotb_run.shutil, "which", lambda name: name)
    for name in ("COCOTB_RANDOM_SEED", "RANDOM_SEED"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "bench.py").touch()
    (tmp_path / "d.v").touch()
    args = ["--sim", "icarus", "--lang", "verilog", "--top", "d", "--bench",
            str(tmp_path / "bench.py"), "--build-dir", str(tmp_path), "--sources", "d.v"]
    assert _cocotb_run.main(args) == 0
    monkeypatch.setenv("COCOTB_RANDOM_SEED", "7")
    assert _cocotb_run.main(args) == 0
    assert given == [1, None]       # then cocotb reads the variable, on both sides


def test_parameters_that_no_proof_has_are_refused(tmp_path):
    """Those of the top, if only another module is proven, or a wrapper that hides them."""
    inner = ADD_VERILOG % 1 + "module sub(input a, output y); assign y = a; endmodule\n"
    wrapped = {"name": "w", "golden_top": "w", "candidate_top": "cnt", "wrapper": "w.v"}
    (tmp_path / "w.v").write_text("module w(input clk, input [3:0] a, output [3:0] q);\n"
                                  "cnt u(clk, a, q); endmodule\n", encoding="utf-8")
    for module, ok in (({"name": "sub"}, False), (wrapped, False), ({"name": "cnt"}, True),
                       ({"name": "cnt", "param_sets": [{"W": 8}, {"W": 2}]}, True)):
        man = Path(_manifest(tmp_path, inner, inner))
        data = load_manifest(man)
        data["golden"]["params"] = {"W": 8}
        data["formal"]["modules"] = [module]
        man.write_text(yaml.safe_dump(data), encoding="utf-8")
        res = manifest_mod.run(str(man))
        assert (res.status == PASS) == ok and ("no proof has the `params`" in str(res.items)) != ok, res.items


def test_simulation_of_the_other_side_is_refused(tmp_path):
    """It would compare the golden with itself."""
    (tmp_path / "tb.v").write_text(TB_VERILOG, encoding="utf-8")
    for layer in ("trace", "waveform"):
        for files, ok in ((["tb.v", "candidate.v"], True), (["tb.v", "golden.v"], False), (["tb.v"], False),
                          (["tb.v", "./candidate.v"], True)):
            sides = {side: {"language": "verilog", "top": "tb", "sources": sources} for side, sources in
                     (("golden", ["tb.v", "golden.v"]), ("candidate", files))}
            res = manifest_mod.run(_manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 2,
                                             simulation={layer: sides}))
            assert (res.status == PASS) == ok, (files, res.items)
            assert ok or f"simulation.{layer}.candidate" in str(res.items), res.items


ONE_HOT = """module cnt(input clk, rst, x, output o); reg [2:0] s = 1; assign o = s[2];
always @(posedge clk) if (rst) s <= 1; else begin s[0] <= (s[0] | s[1] | s[2]) & !x;
s[1] <= s[0] & x; s[2] <= (s[1] | s[2]) & x; end endmodule
"""
BINARY = """module cnt(input clk, rst, x, output o); reg [1:0] s = 0; assign o = s == 2;
always @(posedge clk) if (rst) s <= 0; else case (s) 0: if (x) s <= 1; 1: s <= x ? 2 : 0;
2: if (!x) s <= 0; default: s <= 0; endcase endmodule
"""


@needs_yosys
def test_proof_that_does_not_close_is_no_difference(tmp_path, monkeypatch, capsys):
    """The two are equivalent, but have their states in other registers."""
    code, out = _parity(monkeypatch, capsys, _manifest(tmp_path, ONE_HOT, BINARY), "--only", "L2")
    assert "RESULT: INCOMPLETE" in out and "NOT equivalent" not in out and code != 0, out
    wrong = BINARY.replace("1: s <= x ? 2 : 0", "1: s <= x ? 2 : 1")
    code, out = _parity(monkeypatch, capsys, _manifest(tmp_path, ONE_HOT, wrong), "--only", "L2")
    assert "RESULT: FAIL" in out and "NOT equivalent" in out, out


@needs_yosys
def test_other_cell_count_is_a_difference_in_size_only(tmp_path, monkeypatch, capsys):
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % "~(~4'd1) + (a ^ a)", synth={"tolerance_pct": 0})
    code, out = _parity(monkeypatch, capsys, man, "--only", "L2,L4")
    if "L4   FAIL" not in out:          # this Yosys simplifies it
        monkeypatch.setattr(synth_compare, "_stats", lambda *a: {"cells": 1 + ("c" in a[-1])})
        code, out = _parity(monkeypatch, capsys, man, "--only", "L2,L4")
    assert code != 0 and "NOT equivalent" not in out and "difference in size" in out, out
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % "(a ^ 3)", synth={"tolerance_pct": 0})
    code, out = _parity(monkeypatch, capsys, man, "--only", "L2,L4")
    assert code != 0 and "NOT equivalent" in out, out


def test_property_layer_that_cannot_run_hides_no_divergence(tmp_path, monkeypatch, capsys):
    def layer(name, detail):
        def run(_):
            res = LayerResult(name, FAIL)
            res.add("m", FAIL, detail)
            return res
        return run

    monkeypatch.setattr(parity, "LAYERS", [("L2", "formal SEC", layer("L2", "counterexample")),
                                           ("L2b", "properties", layer("L2b", COULD_NOT_RUN + "no file"))])
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 2)
    code, out = _parity(monkeypatch, capsys, man, "--only", "L2,L2b")
    assert code != 0 and "RESULT: FAIL" in out and "NOT equivalent" in out, out


PORT_LISTS = {
    "start-value": ("module cnt(input clk, output reg q = 0, output reg [1:0] r = 2'd1); endmodule",
                    "module cnt(clk, q, r); input clk; output q; output [1:0] r; reg q; reg [1:0] r; endmodule"),
    "address-in-a-comment": ("// see http://x.y/*\nmodule cnt(input clk, output q); endmodule // */\n",
                             "module cnt(input clk, output q); /* // */ endmodule"),
    "names-like-directions": ("module cnt(input input_a, inout_b, output output_c); endmodule",
                              "module cnt(input input_a, input inout_b, output output_c); endmodule"),
    "a-direction-for-several": ("module cnt(input [3:0] a, b, output q); endmodule",
                                "module cnt(input [3:0] a, input [3:0] b, output q); endmodule"),
    "strings-and-attributes": ("module cnt((* keep = \"input z,\" *) input a, output q); endmodule",
                               "module cnt(input a, output q); wire x = \"/*\"; endmodule"),
}


@pytest.mark.parametrize("name", PORT_LISTS)
def test_ports_as_verilog_can_declare_them(name):
    one, two = (iface_check.parse_verilog(text, "cnt")[0] for text in PORT_LISTS[name])
    assert one == two and len(one) > 1
    assert "input" in {p.direction for p in one.values()}, one


def test_parameters_and_buffer_ports_are_read():
    ports, params = iface_check.parse_verilog(
        "module cnt #(parameter W = 8, D = (2), parameter [3:0] E = f(1, 2))(input a); endmodule", "cnt")
    assert set(params) == {"W", "D", "E"} and set(ports) == {"a"}
    ports, _ = iface_check.parse_vhdl(
        "entity cnt is port(signal a: std_logic; q: buffer std_logic_vector(3 downto 0) := \"0--0\"); end;", "cnt")
    assert (ports["a"].direction, ports["q"].direction, ports["q"].width) == ("in", "buffer", 4)
