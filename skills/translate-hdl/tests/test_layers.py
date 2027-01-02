# SPDX-License-Identifier: MIT
# Copyright (C) 2026-2027 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""What surrounds the proof: other runs in the same folder, the path of that
folder, tools that cannot build a design, the waveform window, the options."""

from __future__ import annotations

import re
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
import properties
import pytest
import synth_compare
import yaml
from _common import (
    BOUNDED,
    COULD_NOT_RUN,
    FAIL,
    INFO,
    N_A,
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
            want = INFO if name == "synth" else PASS
            assert res.rollup() == want, (name, res.detail, res.items)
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
        assert synth_compare.compare(man).status == INFO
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
def test_waveform_of_an_event_and_a_level_are_not_compared(tmp_path):
    event, level = BENCH % ("event e;", "initial begin #20 -> e; #20 $finish; end"), BENCH % ("reg e = 0;", "initial #40 $finish;")
    assert _waves(tmp_path, event, level, {"e": ("tb.e", "tb.e")})[0]["e"] == SKIP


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


@needs_icarus
def test_waveform_times_below_a_picosecond_are_compared(tmp_path):
    bench = (BENCH % ("reg e = 0;", "initial begin #%d e = 1; #4000 $finish; end")).replace("1ps/1ps", "1fs/1fs")
    for late, want in ((1400, FAIL), (1100, PASS)):
        got, res = _waves(tmp_path, bench % 1100, bench % late, {"e": ("tb.e", "tb.e")}, end_ps=4)
        assert got["e"] == want and (want == PASS or "@1.1ps" in str(res.items)), res.items


def test_waveform_times_are_rounded_to_those_of_the_coarser_file(tmp_path):
    files = [tmp_path / name for name in ("fs.vcd", "ps.vcd", "ns.vcd")]
    for path in files:
        path.write_text(f"$timescale\n  1 {path.stem}\n$end\n$enddefinitions $end\n#0\n", encoding="utf-8")
    fs, ps, ns = files
    assert compare_waveforms.time_step(fs, fs) == 0.001
    assert compare_waveforms.time_step(fs, ps) == compare_waveforms.time_step(ns, ns) == 1


@needs_icarus
@pytest.mark.parametrize(("one", "two"), ((0x80, 0x81), (0x20, 0x09), (0x0c, 0x0b), (0x85, 0x1c)))
def test_trace_of_any_character_is_compared(tmp_path, one, two):
    """Bytes that are no text, blanks at the end, and what Python calls the end of a line."""
    bench = 'module tb; reg [7:0] c = %d; initial $display("TRACE %%c", c); endmodule\n'
    for name, value in (("golden", one), ("candidate", two), ("same", one)):
        (tmp_path / f"tb_{name}.v").write_text(bench % value, encoding="utf-8")
    for other, want in (("candidate", FAIL), ("same", PASS)):
        man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1, simulation={"trace": {
            side: {"language": "verilog", "top": "tb", "sources": [f"tb_{name}.v"]}
            for side, name in (("golden", "golden"), ("candidate", other))}})
        assert compare_traces.compare(man).status == want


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


@pytest.mark.parametrize(("inside", "code"), (("", 0), ("<failure/>", 1), ("<error/>", 1)))
def test_cocotb_test_that_fails_fails_the_run(tmp_path, monkeypatch, inside, code):
    """Also where the runner itself reports success."""
    class Runner:
        def build(self, **_):
            pass

        def test(self, build_dir, **_):
            Path(build_dir, "results.xml").write_text(
                f"<testsuites><testsuite><testcase/><testcase>{inside}</testcase></testsuite></testsuites>",
                encoding="utf-8")

    runner = types.ModuleType("cocotb_tools.runner")
    runner.get_runner = lambda _: Runner()
    monkeypatch.setitem(sys.modules, "cocotb_tools", types.ModuleType("cocotb_tools"))
    monkeypatch.setitem(sys.modules, "cocotb_tools.runner", runner)
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr(_cocotb_run.shutil, "which", lambda name: name)
    (tmp_path / "bench.py").write_text("", encoding="utf-8")
    assert _cocotb_run.main(["--sim", "icarus", "--lang", "verilog", "--top", "m", "--bench", str(tmp_path / "bench.py"),
                             "--build-dir", str(tmp_path / "build"), "--sources", "m.v"]) == code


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
            res = formal_equiv.prove(man)
            assert res.is_error() and "takes `golden:`" in str(res.items), res.items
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
@pytest.mark.parametrize(("module", "why"), (
    ({"config": [{"golden": {"W": 8}, "candidate": {"W": 8}}]}, "unknown key 'config'"),
    ({"configs": [{"golden": {"W": 4}, "candidate": {"W": 4}}], "param_sets": [{"W": 8}]}, "exclude each other"),
), ids=("misspelt", "two-kinds"))
def test_parameters_that_would_be_ignored_are_refused(tmp_path, module, why):
    """The two differ for W = 8 only, which neither manifest gets proven."""
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % "(W == 8 ? 2 : 1)", module=module)
    assert manifest_mod.run(man).status == FAIL
    res = formal_equiv.prove(man)
    assert res.is_error() and why in " ".join(d for _, _, d in res.items), res.items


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
            res = formal_equiv.prove(man)
            assert res.is_error() and "would not be proven" in str(res.items), res.items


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
            assert code != 0 and "RESULT: PASS" not in out, out
        # Who asks for no more than simulations gets that, and it is not called a proof.
        code, out = _parity(monkeypatch, capsys, str(man), "--only", "L2,L3a", "--strict", "--expect", "simulated")
        assert code == 0 and "RESULT: SIMULATED" in out, out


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
def test_other_cell_count_decides_nothing(tmp_path, monkeypatch, capsys):
    """Neither against a proof nor, if the counts are the same, for a wrong design."""
    monkeypatch.setattr(synth_compare, "_stats", lambda *a: {"cells": 128 if a[-1][0] == "c" else 5})
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1, synth={"tolerance_pct": 0})
    _, alone = _parity(monkeypatch, capsys, man, "--only", "L2")
    for strict in ((), ("--strict",)):
        want, _ = _parity(monkeypatch, capsys, man, "--only", "L2", *strict)
        code, out = _parity(monkeypatch, capsys, man, "--only", "L2,L4", *strict)
        assert re.search(r"^  L4\s+INFO", out, re.MULTILINE) and "+2460.0%, beyond" in out, out
        assert code == want and re.search("RESULT: .*", out)[0] == re.search("RESULT: .*", alone)[0], out
    monkeypatch.setattr(synth_compare, "_stats", lambda *a: {"cells": 5})
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % "(a ^ 3)", synth={"tolerance_pct": 0})
    code, out = _parity(monkeypatch, capsys, man, "--only", "L2,L4")
    assert code == 1 and "NOT equivalent" in out, out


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


# --- what the manifest layer says of other layers' verdicts ---------------------
def _changed(work: Path, change, golden=ADD_VERILOG % 1, candidate=ADD_VERILOG % 1, **sections) -> str:
    """A manifest that `change` has edited."""
    path = Path(_manifest(work, golden, candidate, **sections))
    data = load_manifest(path)
    change(data)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return str(path)


def _refused_without_man(monkeypatch, man: str, only: str) -> bool:
    monkeypatch.setattr(sys, "argv", ["parity.py", man, "--only", only])
    try:
        parity._arguments()
    except SystemExit as exc:
        assert exc.code == 2
        return True
    return False


def test_design_compared_with_itself_is_refused(tmp_path, monkeypatch):
    def same(data):
        data["candidate"] = dict(data["golden"], sources=["./golden.v"])

    def same_with(**more):
        def change(data):
            same(data)
            data["candidate"].update(more)
        return change

    def two_modules(data):
        same(data)
        data["formal"]["modules"] = [{"name": "cnt", "candidate_top": "other"}]

    def two_configs(data):
        same(data)
        data["formal"]["modules"] = [{"name": "cnt", "configs": [{"golden": {"W": 4}, "candidate": {"W": 5}}]}]

    for change, ok in ((lambda _: None, True), (same, False), (same_with(top="other"), True),
                       (same_with(params={"W": 5}), True), (two_modules, True), (two_configs, True)):
        man = _changed(tmp_path, change)
        res = manifest_mod.run(man)
        assert ("compared with itself" not in str(res.items)) == ok, res.items
        assert ok or (res.status == FAIL and _refused_without_man(monkeypatch, man, "L2")), res.items


def test_entity_in_two_files_is_refused(tmp_path, monkeypatch):
    """The last one is used, which may be the golden's."""
    one, two = ADD_VHDL % 1, ADD_VHDL % 2
    (tmp_path / "again.vhd").write_text(one.replace("entity cnt", "ENTITY Cnt"), encoding="utf-8")
    (tmp_path / "uses.vhd").write_text("-- entity cnt is\nentity x is end; architecture a of x is begin\n"
                                       "u: entity work.cnt port map(clk, a, q); end;", encoding="utf-8")
    for more, ok in (("uses.vhd", True), ("again.vhd", False)):
        man = _changed(tmp_path, lambda data, more=more: data["candidate"]["sources"].append(more), candidate=two)
        res = manifest_mod.run(man)
        assert (res.status == PASS) == ok and ("twice" in str(res.items)) != ok, res.items
        assert _refused_without_man(monkeypatch, man, "L2") != ok


def _traced(*benches: str) -> dict:
    return {"trace": {side: {"language": "verilog", "top": "tb", "sources": [*benches, f"{side}.v"]}
                      for side in ("golden", "candidate")}}


def test_simulation_with_a_file_of_the_other_side_is_refused(tmp_path, monkeypatch):
    """Also where it has one of its own."""
    (tmp_path / "tb.v").write_text(TB_VERILOG, encoding="utf-8")
    (tmp_path / "defs.v").write_text("`define X 1\n", encoding="utf-8")
    for shared, foreign, ok in ((False, "golden.v", False), (False, "candidate.v", True), (True, "candidate.v", True)):
        def change(data, shared=shared, foreign=foreign):
            data["candidate"]["sources"].append("defs.v")
            if shared:                  # a file of both sides
                data["golden"]["sources"].append("defs.v")
            data["simulation"]["trace"]["candidate"]["sources"] = ["tb.v", "defs.v", foreign]
        man = _changed(tmp_path, change, simulation=_traced("tb.v"))
        res = manifest_mod.run(man)
        assert (res.status == PASS) == ok and ("only in the `sources` of the golden" in str(res.items)) != ok, res.items
        assert _refused_without_man(monkeypatch, man, "L3a") != ok


def test_parameters_that_no_simulation_sets_are_refused(tmp_path, monkeypatch):
    """The sides differ for W = 8, and a bench that does not say so simulates W = 4."""
    (tmp_path / "tb.v").write_text("// W\n" + TB_VERILOG, encoding="utf-8")
    (tmp_path / "tb8.v").write_text(TB_VERILOG.replace("cnt u", "cnt #(.W(8)) u"), encoding="utf-8")

    def params(proven):
        def change(data):
            for side in ("golden", "candidate"):
                data[side]["params"] = {"W": 8}
            if not proven:
                del data["formal"]
        return change

    other = ADD_VERILOG % "(W == 8 ? 2 : 1)"
    for bench, proven, ok in (("tb.v", False, False), ("tb8.v", False, True), ("tb.v", True, True)):
        man = _changed(tmp_path, params(proven), candidate=other, simulation=_traced(bench))
        res = manifest_mod.run(man)
        assert (res.status == PASS) == ok and ("does not set the `params`" in str(res.items)) != ok, res.items
        # With the proof left out, the simulation stands alone.
        for only in ("L3a", "MAN,L3a"):
            refused = not ok and only == "L3a" or proven
            assert _refused_without_man(monkeypatch, man, only) == refused, (bench, proven, only)
        assert not (proven and _refused_without_man(monkeypatch, man, "L2,L3a"))


def test_parameters_that_a_simulation_sets_to_another_value_are_refused(tmp_path, monkeypatch):
    use, head = "cnt #(.W(%s)) u", "module tb;"
    benches = {
        "other": (use % 4, "", "another configuration"), "same": (use % 8, "", ""), "based": (use % "32'h0000_0008", "", ""),
        "constant": (use % "N", "localparam N = 8;", ""), "other-constant": (use % "N", "localparam N = 4;", "another"),
        "computed": (use % "N * 2", "localparam N = 4;", ""), "by-place": ("cnt #(8) u", "// W\nwire W;", ""),
        "defparam": ("defparam u.W = 8; cnt u", "", ""), "several": (use % 4 + "2(); " + use % 8, "", ""),
        "only-named": ("cnt u", "localparam W = 8;", "does not set the `params`")}
    for name, (made, before, why) in benches.items():
        (tmp_path / f"{name}.v").write_text(TB_VERILOG.replace("cnt u", made).replace(head, head + before), encoding="utf-8")

        def change(data):
            for side in ("golden", "candidate"):
                data[side]["params"] = {"W": 8}
            del data["formal"]
        man = _changed(tmp_path, change, simulation=_traced(f"{name}.v"))
        res = manifest_mod.run(man)
        assert (res.status == PASS) == (not why) and why in str(res.items), (name, res.items)
        assert _refused_without_man(monkeypatch, man, "L3a") == bool(why), name


def test_values_that_a_bench_gives_a_generic():
    for text, want in (
            ("u: entity work.m generic map (W => 8, D => 2) port map (a);", [8]), ("generic map(w=>16#8#)", [None]),
            ("constant N : integer := 8; generic map (W => N)", [8]), ("generic map (8) port map (a)", None),
            ("signal w : bit; u: m port map (a);", [])):
        assert manifest_mod._given_values(text, "W", "(?i)") == want, text


def test_manifest_without_what_it_needs_fails(tmp_path):
    def drop(*keys):
        def change(data):
            for key in keys[:-1]:
                data = data[key]
            del data[keys[-1]]
        return change

    def put(section, **more):
        return lambda data: data[section].update(more)

    for change, what in ((drop("candidate"), "missing required top-level section"),
                         (drop("golden", "top"), "missing keys: ['top']"),
                         (put("golden", language="verilog95"), "unknown language 'verilog95'"),
                         (put("golden", sources=["no.v"]), "no.v")):
        res = manifest_mod.run(_changed(tmp_path, change))
        assert res.status == FAIL and what in str(res.items), res.items
    res = manifest_mod.run(_manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1,
                                     simulation={"trace": {**_traced()["trace"], "cocotb_bench": "no.py"}}))
    assert res.status == FAIL and "no.py" in str(res.items), res.items
    for wrong in ({"modules": [{"nam": "x"}]}, {"depth": 0, "modules": [{"name": "cnt"}]}):
        res = manifest_mod.run(_manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1,
                                         properties={"single_clock": True, "expect_asserts": 1, **wrong}))
        assert res.status == FAIL, res.items


def test_keys_that_no_layer_reads_are_found_at_any_depth(tmp_path):
    def put(value):
        return lambda data: data["formal"].update(value)

    module = {"name": "cnt"}
    for change, unknown in ((put({"modules": [{**module, "param_set": []}]}), "param_set"),
                            (put({"modules": [module, {**module, "x-more": 1}]}), "x-more"),
                            (put({"modules": [module], "x-more": 1}), "x-more"),
                            (lambda data: data.update({"x-more": 1}), None)):
        res = manifest_mod.run(_changed(tmp_path, change))
        assert (f"unknown key '{unknown}'" in str(res.items)) == bool(unknown), res.items
        assert res.status == (FAIL if unknown else PASS), res.items
    res = manifest_mod.run(_manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1,
                                     properties={"single_clock": True, "expect_assert": 1, "modules": []}))
    assert res.status == FAIL and "unknown key 'expect_assert'" in str(res.items), res.items
    res = manifest_mod.run(_manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1,
                                     simulation={"testbenches": [{"name": "tb"}, {"nam": "tb"}]}))
    assert res.status == FAIL and "unknown key 'nam'" in str(res.items), res.items


def test_params_that_a_proof_replaces_are_refused(tmp_path):
    """The proof is of a submodule, and W has another value there."""
    for value, ok in ((8, True), (5, False)):
        def change(data, value=value):
            for side in ("golden", "candidate"):
                data[side]["params"] = {"W": 8}
            data["formal"]["modules"] = [{"name": "sub", "param_sets": [{"W": value}]}]
        res = manifest_mod.run(_changed(tmp_path, change))
        assert (res.status == PASS) == ok and ("no proof has the `params`" in str(res.items)) != ok, res.items


def test_marker_of_a_bench_must_be_on_both_sides(tmp_path):
    (tmp_path / "one.v").write_text("// Test 1\n// Test 2\n", encoding="utf-8")
    (tmp_path / "two.v").write_text("// Test 1\n", encoding="utf-8")
    for marker, want in (("Test 1", PASS), ("Test 2", FAIL)):
        bench = {"name": "tb", "class": "stimulus-isomorphic", "stimulus": [marker],
                 "golden": {"sources": ["one.v"]}, "candidate": {"sources": ["two.v"]}}
        res = manifest_mod.run(_manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1,
                                         simulation={"testbenches": [bench]}))
        assert res.status == want and (want == PASS or "missing in" in str(res.items)), res.items


# --- ports ----------------------------------------------------------------------
def _l0(work, golden: str, candidate: str, **sections) -> LayerResult:
    return iface_check.check(_manifest(work, golden, candidate, **sections))


VHDL_PORTS = ("library ieee; use ieee.std_logic_1164.all; use work.p.all;\nentity cnt is port(%s); end;\n"
              "architecture r of cnt is begin end;\n")


def test_ports_that_differ_fail(tmp_path):
    one = "module cnt(input clk, input [3:0] a, output q); endmodule"
    for two, item in (("input clk, output [3:0] a, output q", ("a", "direction")),
                      ("input clk, input [4:0] a, output q", ("a", "width 4 vs 5")),
                      ("input clk, output q", ("a", "missing in candidate")),
                      ("input clk, input [3:0] a, output q, output r", ("r", "missing in golden")),
                      ("input clk, input [0:3] a, output q", None)):
        res = _l0(tmp_path, one, f"module cnt({two}); endmodule")
        assert [(n, item[1] in d) for n, s, d in res.items if s == FAIL] == ([(item[0], True)] if item else []), res.items
        assert res.status == (FAIL if item else PASS), res.items


def test_what_only_looks_like_a_port_or_a_parameter_is_left_out(tmp_path):
    plain = "module cnt #(parameter W = 4) (input a, output q); endmodule"
    for text, want in (
        ("module cnt #(parameter W = 4, localparam X = 1) (input a, output q); endmodule", PASS),
        ("module cnt #(parameter X = 4) (input a, output q); endmodule", SKIP),
        ("module cnt(a, q); parameter W = 4; input a; output q;\n"
         "function f; input b; f = b; endfunction\ntask t; output c; c = 1; endtask endmodule", PASS),
        # Yosys reads the ports if a directive is among them.
        *([("module cnt #(parameter W = 4) (input a,\n`ifdef SOME\n`else\n`endif\noutput q); endmodule", PASS)]
          if have("yosys") else [])):
        res = _l0(tmp_path, plain, text)
        assert res.status == want, (text, res.items)


def test_names_of_ports_are_compared_as_the_language_does(tmp_path):
    for one, two, want in (
        ("module cnt(input \\clk , output q); endmodule", "module cnt(input clk, output q); endmodule", PASS),
        ("module cnt(input Clk, output q); endmodule", "module cnt(input clk, output q); endmodule", FAIL),
        (VHDL_PORTS % "Clk: in std_logic; Q: out std_logic", VHDL_PORTS % "clk: in std_logic; q: out std_logic", PASS),
        (VHDL_PORTS % "Clk: in std_logic; Q: out std_logic", "module cnt(input CLK, output q); endmodule", PASS),
        (VHDL_PORTS % "Clk: in std_logic; Q: out std_logic", VHDL_PORTS % "clk: in std_logic; q: in std_logic", FAIL)):
        res = _l0(tmp_path, one, two)
        assert res.status == want, res.items


def test_vhdl_array_port_has_no_width_here(tmp_path):
    """`bytes(3 downto 0)` has four elements, not four bits."""
    verilog = "module cnt(input [%d:0] a, output q); endmodule"
    for typ, n, want in (("bytes(3 downto 0)", 32, PASS), ("std_logic_vector(3 downto 0)", 32, FAIL),
                         ("ieee.numeric_std.unsigned(3 downto 0)", 32, FAIL), ("signed (3 downto 0)", 4, PASS)):
        res = _l0(tmp_path, VHDL_PORTS % f"a: in {typ}; q: out std_logic", verilog % (n - 1))
        assert res.status == want, (typ, res.items)


def test_port_map_names_ports_and_fields_of_records(tmp_path):
    golden = VHDL_PORTS % "Clk: in std_logic; busi: in rc; q: out std_logic"
    candidate = "module cnt(input clk, input busi_valid, output busi_ready, output q); endmodule"
    record = "package p is type rc is record valid%s: std_logic; end record; end;\n"
    for fields, more, wrong in (
            ("", {}, "busi - golden"), ("", {"busi.valid": "busi_valid"}, "busi_ready - candidate"),
            (", ready", {"busi.valid": "busi_valid", "busi.ready": "busi_ready"}, "direction"),
            ("", {"clk.x": "busi_valid"}, "golden port not found"), ("", {"d": "q"}, "golden port not found"),
            ("", {"busi.valid": "none"}, "candidate port not found")):
        res = _l0(tmp_path, record % fields + golden, candidate, interface={"port_map": {"clk": "clk", "q": "q", **more}})
        said = [f"{name} - {detail}" for name, _, detail in res.items]
        assert res.status == FAIL and any(wrong in s for s in said), res.items
    res = _l0(tmp_path, record % "" + golden, candidate.replace(", output busi_ready", ""),
              interface={"port_map": {"clk": "clk", "q": "q", "busi.valid": "busi_valid"}})
    assert res.status == PASS and "only the direction" in str(res.items), res.items


@needs_yosys
@needs_ghdl
def test_vhdl_ports_with_other_letters_are_proven(tmp_path):
    text = ("library ieee; use ieee.std_logic_1164.all;\nentity cnt is port(%s, %s: in std_logic; %s: out std_logic); end;\n"
            "architecture r of cnt is begin process(clk) begin if rising_edge(clk) then q <= %s; end if; end process; end;\n")
    verilog = "module cnt(input Clk, input d, output reg q); always @(posedge Clk) q <= d; endmodule\n"
    for candidate, want in ((text % ("clk", "d", "q", "d"), PASS), (text % ("CLK", "d", "q", "not d"), FAIL), (verilog, PASS)):
        res = formal_equiv.prove(_manifest(tmp_path, text % ("Clk", "D", "Q", "D"), candidate))
        assert res.status == want, res.items


# --- simulation -----------------------------------------------------------------
@needs_icarus
def test_bench_that_stops_ends_there(tmp_path):
    """Icarus went on after `$stop`, and the clock never ends."""
    (tmp_path / "tb.v").write_text(
        "module tb; reg clk = 0; reg [3:0] a = 5; wire [3:0] q; cnt u(clk, a, q); always #5 clk = ~clk;\n"
        "initial begin #22 $display(\"TRACE %0d\", q); $stop; end endmodule\n", encoding="utf-8")
    for candidate, want in ((ADD_VERILOG % 1, 0), (ADD_VERILOG % 2, 1)):
        man = _manifest(tmp_path, ADD_VERILOG % 1, candidate, simulation=_traced("tb.v"))
        done = subprocess.run([sys.executable, compare_traces.__file__, man], capture_output=True, timeout=30, check=False)
        assert done.returncode == want, done.stdout


@needs_icarus
def test_bench_that_never_ends_is_an_error(tmp_path, monkeypatch):
    (tmp_path / "tb.v").write_text(TB_VERILOG.replace("$finish", "forever #5 clk = ~clk"), encoding="utf-8")
    monkeypatch.setattr(languages, "SIM_TIMEOUT", 1)
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1, simulation=_traced("tb.v"))
    res = parity._run_layer(compare_traces.compare, man, "trace")
    assert res.status == FAIL and res.is_error() and "TimeoutExpired" in res.detail, res.detail


@needs_icarus
def test_trace_without_a_line_is_an_error(tmp_path):
    (tmp_path / "tb.v").write_text(TB_VERILOG.replace("TRACE", "SAYS"), encoding="utf-8")
    res = compare_traces.compare(_manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1, simulation=_traced("tb.v")))
    assert res.status == FAIL and res.is_error(), res.items


@needs_icarus
def test_waveform_that_is_never_known_is_no_evidence(tmp_path):
    known, unknown, late = (BENCH % (f"reg [1:0] q; reg r = 0; initial begin {sets} end", "initial #100 $finish;")
                            for sets in ("q = 1;", "q = 2'bx;", "#40 q = 2'bx1;"))
    signals = {"q": ("tb.q", "tb.q"), "r": ("tb.r", "tb.r")}
    for one, two, window, want in ((unknown, unknown, {}, SKIP), (known, known, {}, PASS), (late, late, {}, PASS),
                                   (late, late, {"end_ps": 30}, SKIP), (known, unknown, {}, FAIL)):
        found, res = _waves(tmp_path, one, two, signals, **window)
        assert found["q"] == want and found["r"] == PASS, res.items


def test_cocotb_that_fails_is_an_error(tmp_path, monkeypatch):
    side = {"language": "verilog", "top": "cnt", "sources": []}
    for code, error in ((77, ToolMissing), (1, RuntimeError)):
        done = subprocess.CompletedProcess([], code, "", "")
        for module, args in ((compare_traces, ()), (compare_waveforms, (tmp_path / "w.vcd",))):
            monkeypatch.setattr(module.subprocess, "run", lambda *_, done=done, **__: done)
            start = compare_traces._run_cocotb if not args else compare_waveforms._build
            with pytest.raises(error):
                start(tmp_path, side, *args, tmp_path / "b.py", tmp_path / "build", "golden")


# --- arrays of records, as rules/vhdl_to_verilog.md translates them --------------
ARRAY_VHDL = """library ieee; use ieee.std_logic_1164.all;
package p is
  type words_t is array (0 to 1) of std_logic_vector(7 downto 0);
  type rec_t is record cfg : words_t; pad : std_logic_vector(2 downto 0); end record;
  type recs_t is array (%s) of rec_t;
end package;
library ieee; use ieee.std_logic_1164.all; use ieee.numeric_std.all; use work.p.all;
entity cnt is port (b : in recs_t; n : in unsigned(1 downto 0); w : in unsigned(0 downto 0);
                    q : out std_logic_vector(7 downto 0)); end;
architecture rtl of cnt is begin q <= b(to_integer(n)).cfg(to_integer(w)); end;
"""
ARRAY_HEAD = "module cnt (input wire [4*19-1:0] b, input wire [1:0] n, input wire [0:0] w, output wire [7:0] q);\n"
ARRAY_SELECTS = ARRAY_HEAD + """wire [18:0] r = b[(%s)*7'd19 +: 19];
assign q = r[(1'd1 - w)*4'd8 +: 8]; endmodule
"""
ARRAY_TABLE = ARRAY_HEAD + """wire [7:0] word [0:7]; genvar i, j;
generate for (i = 0; i < 4; i = i + 1) begin : rec for (j = 0; j < 2; j = j + 1) begin : wrd
  assign word[2*i+j] = b[(3-i)*19 + (1-j)*8 +: 8];
end end endgenerate
assign q = word[{n, w}]; endmodule
"""


@needs_yosys
@needs_ghdl
@pytest.mark.parametrize(("order", "candidate", "want"), (
    ("0 to 3", ARRAY_SELECTS % "2'd3 - n", PASS), ("0 to 3", ARRAY_TABLE, PASS),
    ("0 to 3", ARRAY_SELECTS % "n", FAIL), ("3 downto 0", ARRAY_SELECTS % "n", PASS)),
    ids=("selects", "table", "numbers-copied", "downto"))
def test_array_of_records_has_its_leftmost_element_in_the_top_bits(tmp_path, order, candidate, want):
    res = formal_equiv.prove(_manifest(tmp_path, ARRAY_VHDL % order, candidate))
    assert res.status == want, res.items


# --- the verdict ----------------------------------------------------------------
@pytest.mark.parametrize(("layers", "says", "strict"), (
    ({"L2": PASS}, "PASS", 0), ({"L2": BOUNDED}, "BOUNDED", 1), ({"L2": SKIP}, "INCOMPLETE", 1),
    ({"L2": FAIL}, "FAIL", 1), ({"L2": PASS, "L3a": SKIP}, "INCOMPLETE", 1),
    ({"L2": BOUNDED, "L3a": SKIP}, "BOUNDED", 1), ({"L2": PASS, "L0": FAIL}, "FAIL", 1),
    ({"L2": PASS, "MAN": FAIL}, "ERROR", 1), ({"L2": PASS, "L1": FAIL}, "ERROR", 1),
    ({"L2": FAIL, "MAN": FAIL}, "FAIL", 1), ({"L2": N_A}, "INCOMPLETE", 1), ({"L0": PASS}, "INCOMPLETE", 1),
    ({"L2": PASS, "L2b": SKIP}, "PASS", 1), ({"L2": PASS, "L2b": BOUNDED}, "PASS", 1),
    ({"L2": PASS, "L2b": FAIL}, "FAIL", 1), ({"L2b": PASS}, "INCOMPLETE", 1), ({"L2": [PASS, BOUNDED]}, "BOUNDED", 1),
    ({"L2": [PASS, SKIP]}, "INCOMPLETE", 1), ({"L2": [BOUNDED, SKIP]}, "BOUNDED", 1),
    ({"L2": [PASS, N_A]}, "PASS", 0), ({"L2": [N_A, N_A]}, "INCOMPLETE", 1),
    ({"L3a": PASS}, "SIMULATED", 1), ({"L0": PASS, "L3b": PASS}, "SIMULATED", 1), ({"L2": N_A, "L3a": PASS}, "SIMULATED", 1),
    ({"L2": [], "L3a": PASS}, "SIMULATED", 1), ({"L2": []}, "INCOMPLETE", 1), ({"L3a": PASS, "L3b": SKIP}, "INCOMPLETE", 1),
    ({"L3a": PASS, "L3b": FAIL}, "FAIL", 1), ({"L3a": PASS, "MAN": FAIL}, "ERROR", 1),
    ({"L2b": PASS, "L3a": PASS}, "SIMULATED", 1), ({"L2b": FAIL, "L3a": PASS}, "FAIL", 1),
    ({"L4": INFO}, "INCOMPLETE", 1), ({"L0": PASS, "L4": INFO}, "INCOMPLETE", 1),
    ({"L2": PASS, "L4": INFO}, "PASS", 0), ({"L2": PASS, "L4": [INFO, N_A]}, "PASS", 0),
    ({"L2": FAIL, "L4": INFO}, "FAIL", 1), ({"L2": BOUNDED, "L4": INFO}, "BOUNDED", 1),
    ({"L2": SKIP, "L4": INFO}, "INCOMPLETE", 1), ({"L2": N_A, "L4": INFO}, "INCOMPLETE", 1),
    ({"L2": PASS, "L4": [INFO, SKIP]}, "INCOMPLETE", 1),
    ({"L3a": PASS, "L4": INFO}, "SIMULATED", 1), ({"L3a": FAIL, "L4": INFO}, "FAIL", 1)), ids=str)
def test_only_a_full_proof_is_strictly_a_pass(tmp_path, monkeypatch, capsys, layers, says, strict):
    def layer(statuses):
        def run(_):
            many = statuses if isinstance(statuses, list) else [statuses]
            res = LayerResult("x", many[0] if many else PASS)      # [] claims it with nothing to show
            for n, status in enumerate(many):
                res.add(f"m{n}", status, "")
            return res
        return run

    monkeypatch.setattr(parity, "LAYERS", [(tag, tag, layer(status)) for tag, status in layers.items()])
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 2)
    code, out = _parity(monkeypatch, capsys, man)
    assert f"RESULT: {says} " in out and (code == 0) == (says == "PASS"), out
    code, out = _parity(monkeypatch, capsys, man, "--strict")
    assert code == strict, out


@pytest.mark.parametrize(("layers", "expect", "code"), (
    ({"L3a": PASS, "L3b": PASS}, "simulated", 0), ({"L2": PASS, "L3a": PASS}, "simulated", 1),
    ({"L3a": PASS}, "pass", 1), ({"L3a": PASS, "L3b": SKIP}, "simulated", 1), ({"L3a": SKIP}, "simulated", 1),
    ({"L3a": SKIP, "L3b": PASS}, "incomplete", 1), ({"L0": PASS}, "incomplete", 0), ({"L2": BOUNDED}, "bounded", 0),
    ({"L2": BOUNDED, "L3a": SKIP}, "bounded", 1), ({"L2": [BOUNDED, SKIP]}, "bounded", 1),
    ({"L2": FAIL, "L3a": SKIP}, "fail", 0)), ids=str)
def test_strict_takes_no_skipped_layer_whatever_is_expected(tmp_path, monkeypatch, capsys, layers, expect, code):
    def layer(statuses):
        res = LayerResult("x", N_A)
        for n, status in enumerate(statuses if isinstance(statuses, list) else [statuses]):
            res.add(f"m{n}", status, "")
        return lambda _: res

    monkeypatch.setattr(parity, "LAYERS", [(tag, tag, layer(status)) for tag, status in layers.items()])
    man = _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1)
    got, out = _parity(monkeypatch, capsys, man, "--strict", "--expect", expect)
    assert got == code, out


def test_status_that_nobody_knows_is_no_pass(tmp_path, monkeypatch, capsys):
    def layer(_):
        res = LayerResult("x", PASS)
        res.add("m", "OVER")
        res.status = res.rollup()
        return res

    monkeypatch.setattr(parity, "LAYERS", [("L2", "L2", layer)])
    code, out = _parity(monkeypatch, capsys, _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1))
    assert code == 1 and "RESULT: ERROR" in out and "no such status: OVER" in out, out


def test_error_beside_a_divergence_is_a_divergence():
    could_not = f"{COULD_NOT_RUN}: x"
    for details, error in (((could_not,), True), ((could_not, "count differs"), False), (("count differs",), False)):
        res = LayerResult("x", FAIL)
        for n, detail in enumerate(details):
            res.add(f"m{n}", FAIL, detail)
        assert res.is_error() == error


def test_design_that_nests_too_deeply_is_skipped():
    def deep(_):
        raise RecursionError
    assert parity._run_layer(deep, "m.yml", "x").status == SKIP


@pytest.mark.parametrize(("golden", "candidate", "says"), (
    (100, 106, "(+6.0%, beyond tolerance_pct 5.0)"), (100, 94, "(-6.0%, beyond tolerance_pct 5.0)"),
    (100, 104, "(+4.0%)"), (100, 96, "(-4.0%)"), (0, 0, "(+0.0%)"), (0, 1, "(from 0, beyond tolerance_pct 5.0)")))
def test_cell_counts_are_information(tmp_path, monkeypatch, capsys, golden, candidate, says):
    monkeypatch.setattr(synth_compare, "have", lambda _: True)
    monkeypatch.setattr(synth_compare, "_stats", lambda *a: {"cells": golden if a[-1][0] == "g" else candidate})
    res = synth_compare.compare(_manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1, synth={"tolerance_pct": 5}))
    assert res.status == INFO and res.exit_code == 0, res.items
    assert [i[1:] for i in res.items] == [(INFO, f"cells golden={golden} candidate={candidate} {says}")]
    assert says.strip("()") in capsys.readouterr().out      # also for a run of this layer alone


def test_cells_that_cannot_be_counted_stop_the_run(tmp_path, monkeypatch, capsys):
    def broken(*_):
        raise RuntimeError("no stats")
    monkeypatch.setattr(synth_compare, "have", lambda _: True)
    monkeypatch.setattr(synth_compare, "_stats", broken)
    code, out = _parity(monkeypatch, capsys, _manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1), "--only", "L4")
    assert code == 1 and "RESULT: ERROR" in out, out


def test_cells_are_counted_with_the_parameters_of_each_side(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(synth_compare, "have", lambda _: True)
    monkeypatch.setattr(synth_compare, "_stats", lambda *a: seen.append(a[2]) or {"cells": 1})
    sides = {side: {"params": {"W": n}} for side, n in (("golden", 8), ("candidate", 9))}
    man = Path(_manifest(tmp_path, ADD_VERILOG % 1, ADD_VERILOG % 1, synth={}))
    data = load_manifest(man)
    for side, more in sides.items():
        data[side].update(more)
    data["synth"] = {"enabled": True}
    man.write_text(yaml.safe_dump(data), encoding="utf-8")
    synth_compare.compare(str(man))
    assert seen == [{"W": 8}, {"W": 9}]


def test_cells_of_an_earlier_or_a_broken_run_are_not_counted(tmp_path, monkeypatch):
    side = {"language": "verilog", "top": "cnt", "sources": ["golden.v"]}
    (tmp_path / "golden.v").write_text(ADD_VERILOG % 1, encoding="utf-8")
    stats = tmp_path / "g.json"
    one = '{"modules": {"cnt": {"num_cells": 1}}}'

    def run(writes, says):
        def fake(*_, **__):
            if writes:
                stats.write_text(one, encoding="utf-8")
            return 0, says
        monkeypatch.setattr(synth_compare, "run_output", fake)
        return synth_compare._stats(tmp_path, side, {}, tmp_path, "g")

    assert run(True, "")["cells"] == 1
    for writes, says in ((True, "ERROR: x"), (False, "")):      # g.json is there from before
        with pytest.raises(RuntimeError):
            run(writes, says)


def test_lint_that_does_not_end_is_not_clean(tmp_path, monkeypatch):
    (tmp_path / "golden.v").write_text(ADD_VERILOG % 1, encoding="utf-8")
    for says, clean in (("Found and reported 0 problems.", True), ("Found and reported 2 problems.", False),
                        ("ERROR: x", False), ("", False)):
        monkeypatch.setattr(lint, "run_output", lambda *_, says=says, **__: (0, says))
        got = lint._yosys_check(tmp_path, languages.get("verilog"), "cnt", ["golden.v"], {}, "2001")
        assert got[0] == clean, got


def test_property_check_without_a_verdict_is_no_proof(tmp_path, monkeypatch):
    for said, mode, want in (("SAT proof finished - no model found: SUCCESS!", "prove", PASS),
                             ("Induction step proven: SUCCESS!", "prove", PASS),
                             ("SAT proof finished - no model found: SUCCESS!", "bmc", BOUNDED),
                             ("Reached maximum number of time steps -> proof failed.", "prove", SKIP), ("", "bmc", SKIP),
                             ("SAT proof finished - model found: FAIL!", "prove", FAIL)):
        assert properties._verdict(said + "\n", mode, 5)[0] == want, said

    def slow(*_, **__):
        raise subprocess.TimeoutExpired("yosys", 1)
    monkeypatch.setattr(properties, "run_output", slow)
    assert properties._check_module(tmp_path, "", "prove", 5, 1, tmp_path / "s.json", 1, "m")[0] == SKIP
