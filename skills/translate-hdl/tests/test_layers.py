# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""What surrounds the proof: other runs in the same folder, the path of that
folder, tools that cannot build a design, the waveform window, the options."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import compare_traces
import compare_waveforms
import formal_equiv
import languages
import manifest as manifest_mod
import parity
import pytest
import synth_compare
import yaml
from _common import FAIL, PASS, SKIP, have, tool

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
    same = (("bUUUU", "bx"), ("b0011", "b11"), ("b0000", "b0"), ("bxx01", "bx01"), ("b00x", "b0x"))
    assert all(len({compare_waveforms.canonical(v) for v in pair}) == 1 for pair in same)
    assert compare_waveforms.canonical("b000x") != compare_waveforms.canonical("bxxxx")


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


def test_layers_may_be_listed_with_spaces():
    assert parity._tags("L0, L2") == {"L0", "L2"}
