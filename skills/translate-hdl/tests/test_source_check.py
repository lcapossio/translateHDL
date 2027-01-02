# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""The netlist of a proof next to its source, both simulated with the same inputs."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import formal_equiv
import parity
import pytest
import source_check
import yaml
from _common import (
    BOUNDED,
    FAIL,
    N_A,
    PASS,
    SKIP,
    LayerResult,
    ToolMissing,
    Unchecked,
    have,
    run_for,
)
from test_parity import _sv_manifest, needs_slang

needs_all = pytest.mark.skipif(not (have("yosys") and have("iverilog") and have("vvp")),
                               reason="needs yosys and iverilog")
needs_verilator = pytest.mark.skipif(not have("verilator"), reason="needs verilator")
needs_ghdl = pytest.mark.skipif(not have("ghdl"), reason="needs ghdl")
SCRIPTS = Path(formal_equiv.__file__).parent
UNLIKE = "does not do what its source does"
UNCHECKED = "was not simulated next to its source"

USE = "library ieee; use ieee.std_logic_1164.all; use ieee.numeric_std.all;\n"
VHDL = (USE + "entity m is port(a: in std_logic_vector(%d downto 0); y: out std_logic_vector(%d downto 0));\n"
        "end; architecture r of m is begin y <= %s; end;\n")
VERILOG = "module m(input [%d:0] a, output [%d:0] y); assign y = %s; endmodule\n"

# With a bit of the port as a clock, its other bits are data like any other.
CLOCKED_BY_A_BIT = "module m(input [39:0] a, output reg q = 0, output [39:0] y);\n" \
                   "always @(posedge a[0]) q <= ~q; assign y = a & %s; endmodule\n"


@needs_all
@pytest.mark.parametrize(("given", "want"), (("'hfffff000", SKIP), ("40'hfffffff000", PASS)))
def test_bits_beside_a_clock_are_changed(tmp_path, given, want):
    """Yosys extends the sign of a literal without a size."""
    res = _prove(tmp_path, ("g.v", CLOCKED_BY_A_BIT % given), ("c.v", CLOCKED_BY_A_BIT % "40'hfffffff000"))
    assert res.status == want and (UNLIKE in str(res.items)) == (want == SKIP), res.items


@needs_all
def test_note_of_the_other_view_is_kept(tmp_path):
    """What the netlist without `SYNTHESIS` was not simulated for is said too."""
    stop = "`ifdef SYNTHESIS\n`else\n// synopsys translate_off\ninitial #2 $finish;\n" \
           "// synopsys translate_on\n`endif\nendmodule"
    text = VERILOG % (0, 0, "a")
    res = _prove(tmp_path, ("g.v", text.replace("endmodule", stop)), ("c.v", text))
    detail = str(res.items)
    assert res.status == PASS and f"golden's netlist {UNCHECKED}: without SYNTHESIS defined" in detail, detail
    assert detail.count(UNCHECKED) == 1, detail
    assert [(u.item, u.side) for u in res.unchecked] == [("m", "golden")], res.unchecked


@needs_all
@pytest.mark.parametrize(("at", "want"), (("{1'b1, a}", FAIL), ("{a, a}", FAIL), ("{1'b0, a}", PASS), ("{a, 1'b0}", PASS)))
def test_read_past_the_end_at_a_partly_constant_address(tmp_path, at, want):
    """Of three words, so address 3 reads an x and the candidate is 0."""
    text = "module m(input a, output y); %s endmodule\n"
    memory = f"reg x [0:2]; initial begin x[0] = 0; x[1] = 0; x[2] = 0; end assign y = x[{at}];"
    res = _prove(tmp_path, ("g.v", text % "assign y = 0;"), ("c.v", text % memory))
    assert res.status == want, res.items


# Expressions that a front end of a tested version builds wrong: the golden, what
# it is in simulation, and what the netlist does (which L2 used to prove).
MISBUILT = {
    "vhdl-compared-with-a-number-over-32-bits": (
        "vhd", VHDL, 40, 1, '"1" when signed(a) < -1000 else "0"',
        "$signed(a) < -40'sd1000", "$signed(a) < 40'sd4294966296"),
    "verilog-literal-without-a-size": (
        "v", VERILOG, 40, 40, "a & 'hfffff000", "a & 40'h00fffff000", "a & 40'hfffffff000"),
    "vhdl-signed-remainder": (
        "vhd", VHDL, 6, 6, "std_logic_vector(signed(a) rem 5)",
        "$signed(a) % 6'sd5", "{{26{a[5]}}, a} % 32'd5"),
    "vhdl-rotate-by-more-than-the-width": (
        "vhd", VHDL, 8, 8, "std_logic_vector(rotate_left(unsigned(a), 10))",
        "{a[5:0], a[7:6]}", "a >> 6"),
    "vhdl-arithmetic-shift-of-an-unsigned": (
        "vhd", VHDL, 8, 8, "std_logic_vector(unsigned(a) sra 2)", "a >> 2", "$signed(a) >>> 2"),
}


def _files(work, golden: tuple[str, str], candidate: tuple[str, str], **more) -> str:
    work.mkdir(parents=True, exist_ok=True)
    return _sv_manifest(work, golden, candidate, **more)


def _prove(work, golden: tuple[str, str], candidate: tuple[str, str], **more):
    return formal_equiv.prove(_files(work, golden, candidate, **more))


@needs_all
@needs_ghdl
@pytest.mark.parametrize("name", MISBUILT)
def test_netlist_that_is_not_its_source_proves_nothing(tmp_path, name):
    end, golden, n, k, source, right, wrong = MISBUILT[name]
    for folder, expr, never in (("right", right, FAIL), ("wrong", wrong, PASS)):
        res = _prove(tmp_path / folder, (f"g.{end}", golden % (n - 1, k - 1, source)),
                     ("c.v", VERILOG % (n - 1, k - 1, expr)))
        assert res.status not in (never, BOUNDED), (folder, res.items)
        assert res.status != SKIP or UNLIKE in res.items[0][2], res.items


STARTS = ("module m(input clk, input [39:0] a, output reg [39:0] q); reg d; initial d = 0;\n"
          "initial q = %s; always @(posedge clk) begin q <= a; d <= ~d; end endmodule\n")


@needs_all
def test_wrong_start_value_in_the_netlist_is_seen(tmp_path):
    """Yosys extends the sign of `'h80000000`. The second look, which starts the source
    with the values of the netlist, must not hide that."""
    for value, start, want in (("'h80000000", "40'hff80000000", SKIP), ("'h80000000", "40'h80000000", SKIP),
                               ("40'h80000000", "40'h80000000", PASS)):
        res = _prove(tmp_path / f"{want}{start[4:]}", ("g.v", STARTS % value), ("c.v", STARTS % start))
        assert res.status == want and (want == PASS or UNLIKE in res.items[0][2]), res.items


@needs_slang
def test_sv_streaming_target_of_another_width_is_refused(tmp_path):
    """No simulator here can run it, and slang takes the wrong end of the value."""
    text = ("module m(input logic [%d:0] a, output logic [15:0] y); logic [7:0] p, q;\n"
            "assign {>>{p, q}} = a; assign y = {p, q}; endmodule\n")
    for width, expr, want in ((24, "a[15:0]", SKIP), (24, "a[23:8]", SKIP), (16, "a", PASS)):
        res = _prove(tmp_path / f"{width}{expr[1:3].strip('[')}", ("g.sv", text % (width - 1)),
                     ("c.v", VERILOG % (width - 1, 15, expr)))
        assert res.status == want, res.items


COUNT = ("module m #(parameter W = 4)(input clk, rst_n, input [W-1:0] a, output reg [W-1:0] q = 1);\n"
         "always @(posedge clk or negedge rst_n) if (!rst_n) q <= 1; else q <= q + a; endmodule\n")


@needs_all
def test_difference_on_any_side_voids_every_verdict(tmp_path, monkeypatch):
    real, runs = source_check._icarus, []

    def once_wrong(*args):
        shown, what = real(*args), args[-1]
        runs.append(what)
        if what == "the netlist" and runs.count(what) == wrong:
            shown[-1] = shown[-1].translate(str.maketrans("01", "10"))
        return shown

    monkeypatch.setattr(source_check, "_icarus", once_wrong)
    monkeypatch.setattr(source_check, "_both", lambda one, two: (one(), two()))
    other = COUNT.replace("q + a", "q - a")
    for wrong, candidate, want in ((0, COUNT, PASS), (1, COUNT, SKIP), (2, COUNT, SKIP),
                                   (0, other, FAIL), (1, other, SKIP), (2, other, SKIP)):
        runs.clear()
        res = _prove(tmp_path / f"{wrong}{want}", ("g.v", COUNT), ("c.v", candidate))
        assert res.status == want and (UNLIKE in res.items[0][2]) == (want == SKIP), res.items
        assert UNCHECKED not in res.items[0][2], res.items


@needs_all
def test_source_that_cannot_be_simulated_is_reported(tmp_path, monkeypatch):
    """The proof stands, and says what it lacks. So does a FAIL: a netlist that is
    not its source may differ from a right one."""
    def absent(_):
        raise ToolMissing(["iverilog"])

    def slow(*_):
        raise source_check.NotChecked("simulating the source took more than 40 s")

    for n, (name, stub, why) in enumerate((("tool", absent, "iverilog"), ("_run", slow, "more than 40 s"))):
        with monkeypatch.context() as patch:
            patch.setattr(source_check, name, stub)
            res = _prove(tmp_path / f"{n}", ("g.v", COUNT), ("c.v", COUNT))
            assert res.status == PASS and UNCHECKED in res.items[0][2] and why in res.items[0][2], res.items
            assert [u.side for u in res.unchecked] == ["golden", "candidate"], res.unchecked
            res = _prove(tmp_path / f"{n}f", ("g.v", COUNT), ("c.v", COUNT.replace("q + a", "q - a")))
            assert res.status == FAIL and UNCHECKED in res.items[0][2] and why in res.items[0][2], res.items
            assert not res.unchecked and not res.gap(), res.unchecked


def _run_layers(manifest: str, *args, script="parity.py", **env) -> tuple[int, str]:
    done = subprocess.run([sys.executable, str(SCRIPTS / script), manifest, *args], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", env={**os.environ, **env}, check=False)
    return done.returncode, done.stdout + done.stderr


@needs_all
def test_proof_about_an_unchecked_netlist_is_incomplete(tmp_path):
    """The proof of two netlists says nothing about a source that one may not be."""
    text = "module m(input a, output y); assign y = %s; endmodule\n"
    good = _files(tmp_path / "good", ("g.v", text % "a"), ("c.v", text % "a"))
    bad = _files(tmp_path / "bad", ("g.v", text % "a"), ("c.v", text % "~a"))
    here, gone = {}, {"IVERILOG": "no-such-simulator"}
    only, both = ("--only", "L2"), "the netlist of the golden of m, the candidate of m"
    for args, manifest, env, want, said in (
            ((), good, here, 0, "RESULT: PASS"), (("--strict",), good, here, 0, "RESULT: PASS"),
            ((), good, gone, 77, "RESULT: INCOMPLETE"), ((), good, gone, 77, both),
            (("--strict",), good, gone, 1, "RESULT: FAIL (--strict) - not simulated"),
            (("--expect", "incomplete"), good, gone, 0, "OK"),
            (("--expect", "incomplete", "--strict"), good, gone, 1, both),
            (("--expect", "pass"), good, gone, 1, "MISMATCH"),
            (("--expect", "fail"), good, gone, 1, "MISMATCH"),
            (("--expect", "fail", "--strict"), good, gone, 1, both),
            (("--expect", "fail", "--strict"), bad, gone, 0, "RESULT: FAIL - a divergence")):
        code, out = _run_layers(manifest, *only, *args, **env)
        assert code == want and said in out, (args, code, out)
        assert ("are equivalent" in out) == (env == here), out
    for env, want in ((here, 0), (gone, 77)):
        code, out = _run_layers(good, script="formal_equiv.py", **env)
        assert code == want and ("INCOMPLETE" in out) == (want == 77), out


@needs_all
def test_bounded_proof_about_an_unchecked_netlist_stays_bounded(monkeypatch, tmp_path, capsys):
    """Any proof of several counts, and the weaker verdict is the one to say."""
    for status, how, want in ((BOUNDED, [], 77), (BOUNDED, ["--expect", "bounded"], 0),
                              (BOUNDED, ["--expect", "bounded", "--strict"], 1), (PASS, [], 77)):
        res = LayerResult("L2 formal", N_A)
        res.add("one", PASS)
        res.add("two", status)
        res.unchecked.append(Unchecked("one", "candidate", "no iverilog"))
        monkeypatch.setattr(parity, "LAYERS", [("L2", "formal", lambda _, res=res: res)])
        monkeypatch.setattr(sys, "argv", ["parity.py", _files(tmp_path / f"{status}{want}{len(how)}", ("g.v", COUNT),
                                          ("c.v", COUNT)), "--only", "L2", *how])
        assert parity.main() == want
        out = capsys.readouterr().out
        assert f"RESULT: {'BOUNDED' if status == BOUNDED else 'INCOMPLETE'}" in out and "candidate of one" in out


# Icarus has no `inside`. The rest is what must be as it is for Icarus: a header beside the
# source and one in a folder, a parameter, no name of the simulator, delays, words of SV.
UNREAD = """`timescale 1ns/1ps
`include "near.svh"
`include "far.svh"
`ifdef YOSYS
`define HIT 1
`else
`define HIT 2
`endif
module m #(parameter int W = 2)(input logic clk, rst, input logic [W-1:0] a, output logic [W-1:0] q, output logic u);
logic [W-1:0] mem [0:2] = '{1, 2, 3};
always_ff @(posedge clk) if (rst) q <= #`NEAR '0; else if (a inside {[1:`FAR]}) q <= #1 q + mem[a[1:0]];
always_ff @(posedge clk) if (a == `HIT) u <= 1; endmodule
"""
READ = """`ifdef YOSYS
`define HIT 1
`else
`define HIT 2
`endif
module m #(parameter W = 2)(input clk, rst, input [W-1:0] a, output reg [W-1:0] q, output reg u);
reg [W-1:0] mem [0:2]; initial begin mem[0] = 1; mem[1] = 2; mem[2] = 3; end
always @(posedge clk) if (rst) q <= 0; else if (a >= 1 && a <= 5) q <= q + mem[a[1:0]];
always @(posedge clk) if (a == `HIT) u <= 1; endmodule
"""


def _unread(work, more: str = "") -> str:
    (work / "far").mkdir(parents=True)
    (work / "near.svh").write_text("`define NEAR 2\n")
    (work / "far" / "far.svh").write_text("`define FAR 5\n")
    manifest = _files(work, ("g.sv", UNREAD), ("c.v", READ + more), module={"param_sets": [{"W": 4}]})
    man = yaml.safe_load(Path(manifest).read_text())
    man["golden"]["include_dirs"] = ["far"]
    Path(manifest).write_text(yaml.safe_dump(man))
    return manifest


@needs_slang
@needs_all
@needs_verilator
def test_verilator_simulates_what_icarus_cannot(tmp_path):
    manifest = _unread(tmp_path)
    before = sorted(p.name for p in tmp_path.rglob("*"))
    res = formal_equiv.prove(manifest)
    assert res.status == PASS and not res.unchecked and UNCHECKED not in str(res.items), res.items
    assert sorted(p.name for p in tmp_path.rglob("*")) == before
    code, out = _run_layers(manifest, "--only", "L2", "--strict")
    assert code == 0, out


@needs_slang
@needs_all
@pytest.mark.parametrize(("env", "why"), (({"VERILATOR": "no-such-simulator"}, "is not installed"),
                                          ({"VERILATOR": sys.executable}, "Verilator cannot build it")))
def test_side_that_no_simulator_runs_is_named(tmp_path, monkeypatch, env, why):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    res = formal_equiv.prove(_unread(tmp_path))
    assert res.status == PASS and [u.side for u in res.unchecked] == ["golden"], res.items
    assert "Icarus cannot compile" in res.unchecked[0].why and why in res.unchecked[0].why, res.unchecked


ONLY_VERILATOR = "module m(input logic clk, input logic [3:0] a, b, output logic [3:0] y);\n" \
                 "logic o; assign o = a inside {[3:5]};\n%s endmodule\n"


@needs_slang
@needs_all
@needs_verilator
@pytest.mark.parametrize(("golden", "candidate", "want"), (
    # It writes to bit 3 for a `b` of 15, and takes no branch for an `a` of 3.
    ("logic [3:0] r = 1; always_ff @(posedge clk) r[b] <= o; assign y = r;",
     "reg [3:0] r = 1; always @(posedge clk) if (b < 4) r[b[1:0]] <= o; assign y = r;", PASS),
    ("logic [3:0] r = 1; always_ff @(posedge clk) r[b] <= o; assign y = r;",
     "reg [3:0] r = 1; always @(posedge clk) r[b[1:0]] <= o; assign y = r;", FAIL),
    ("logic [3:0] r [0:3] = '{default: 1}; always_ff @(posedge clk) r[b] <= {4{o}}; assign y = r[a[1:0]];",
     "reg [3:0] r [0:3]; initial begin r[0] = 1; r[1] = 1; r[2] = 1; r[3] = 1; end\n"
     "always @(posedge clk) r[b[1:0]] <= {4{o}}; assign y = r[a[1:0]];", FAIL),
    ("always_comb begin y = {3'd4, o}; unique if (a[0]) y = b; else if (a[1]) y = 1; end",
     "assign y = a[0] ? b : a[1] ? 1 : {3'd4, o};", PASS)))
def test_verilator_alone_accuses_no_netlist(tmp_path, golden, candidate, want):
    """Where it departs from the language, the netlist is right."""
    wires = "wire o = a >= 3 && a <= 5;\n"
    res = _prove(tmp_path, ("g.sv", ONLY_VERILATOR % golden),
                 ("c.v", f"module m(input clk, input [3:0] a, b, output [3:0] y);\n{wires}{candidate} endmodule\n"))
    assert res.status == want and UNLIKE not in str(res.items), res.items
    assert "may be its own" in res.items[0][2] and [u.side for u in res.unchecked] == ["golden"] * (want == PASS)


@needs_slang
@needs_all
@needs_verilator
@pytest.mark.parametrize("name", ("VERILATOR", "VERILATOR_TIMING", "verilator3", "SYSTEMVERILOG"))
def test_verilator_defines_its_names_only_where_the_proof_does(tmp_path, name):
    """Only Verilator can run this golden, and it must read what the netlist was made of."""
    choice = f"\n`ifdef {name}\nassign y = {{4{{o}}}} ^ b;\n`else\nassign y = {{4{{o}}}} & b;\n`endif\n"
    res = _prove(tmp_path, ("g.sv", ONLY_VERILATOR % choice),
                 ("c.v", f"module m(input clk, input [3:0] a, b, output [3:0] y);\nwire o = a >= 3 && a <= 5;{choice}endmodule\n"))
    assert res.status == PASS and not res.unchecked, res.items


@needs_slang
@needs_all
@needs_verilator
def test_wrong_netlist_is_not_confirmed_by_verilator(tmp_path, monkeypatch):
    real = source_check._icarus

    def wrong(*args):
        shown = real(*args)
        return [*shown[:-1], shown[-1].translate(str.maketrans("01", "10"))] if args[-1] == "the netlist" else shown

    monkeypatch.setattr(source_check, "_icarus", wrong)
    text = ONLY_VERILATOR % "assign y = {4{o}} ^ b;"
    res = _prove(tmp_path, ("g.sv", text), ("c.sv", text))
    assert res.status == PASS and [u.side for u in res.unchecked] == ["golden", "candidate"], res.items
    assert res.gap() and res.items[0][2].count("may be its own") == 2, res.items


@needs_slang
@needs_all
@needs_verilator
def test_unknown_value_is_none_in_verilator_either(tmp_path):
    """Nothing sets `r`, so each run of Verilator has another value: no difference, and no check."""
    for name, more, said in (("some", " assign y[3:1] = {3{o}};", "y[0] is always x"), ("none", "", "")):
        text = ONLY_VERILATOR % f"logic r; always_ff @(posedge clk) if (0) r <= o; assign y[0] = r;{more}"
        res = _prove(tmp_path / name, ("g.sv", text), ("c.sv", text))
        assert UNLIKE not in str(res.items) and "may be its own" not in str(res.items), res.items
        assert res.status != PASS or (res.unchecked and said in str(res.unchecked)), res.items


RICH = USE + """entity m is generic(W: natural := 8);
port(clk: in std_logic; a: in std_logic_vector(W-1 downto 0); i: in integer range 0 to 9;
b: boolean; u: unsigned(0 to 3); y: out std_logic_vector(7 downto 0); s: out signed(3 downto 0);
k: out integer range -4 to 3); end;
architecture r of m is signal d: std_logic_vector(7 downto 0) := x"00"; begin
process(clk) begin if rising_edge(clk) then d <= a; y <= std_logic_vector(rotate_left(unsigned(d), %d));
end if; end process; s <= signed(u) when b else to_signed(i, 4);
k <= 0 when b else 3 - i when i < 7 else -4; end;
"""


@needs_all
@needs_ghdl
def test_vhdl_ports_of_many_types_are_simulated(tmp_path):
    for by, want in ((2, PASS), (10, SKIP)):
        res = _prove(tmp_path / f"{by}", ("g.vhd", RICH % by), ("c.vhd", RICH % by))
        note = res.items[0][2]
        assert UNCHECKED not in note and (res.status == want or (by == 10 and res.status == PASS)), res.items
        assert res.status == PASS or UNLIKE in note, res.items


# What simulation does at time 0, but no proof has: an `always @*` waits for a
# first change, and a clock that starts at 0 is no falling edge.
START = {
    "flags-that-read-only-a-register": (        # which `always @*` does not see at time 0
        "reg f, e; reg [3:0] n = 0; always @* f = n == 8; always @* e = n == 0;\n"
        "always @(posedge clk or negedge rst_n) if (!rst_n) n <= 0; else if (a[0] && !f && !(a[1] && !e)) n <= n + 1;\n"
        "else if (a[1] && !e) n <= n - 1; always @* q = {f, e, n[1:0]};"),
    "ripple-of-registers-with-flags": (
        "reg [2:0] n = 0; reg f; always @(posedge clk) n[0] <= ~n[0]; always @(negedge n[0]) n[1] <= ~n[1];\n"
        "always @(negedge n[1]) n[2] <= ~n[2]; always @* f = n == 0; always @* q = {f, n};"),
    "falling-edge": "always @(negedge clk) q <= q + a;",
    "open-latch": "always @* if (!rst_n || clk) q = a;",
    "both-edges": "reg [3:0] p = 3; always @(negedge clk) p <= a; always @(posedge clk) q <= p;",
    "names-that-are-words-in-systemverilog": "reg [3:0] logic = 2, bit = 1; always @(posedge clk) begin "
                                             "logic <= a; bit <= logic; q <= bit; end",
}


@needs_all
@pytest.mark.parametrize("name", START)
def test_start_of_a_simulation_is_no_difference(tmp_path, name):
    text = ("module m(input clk, rst_n, input [3:0] a, output reg [3:0] q = 1);\n"
            f"{START[name]} endmodule\n")
    res = _prove(tmp_path, ("g.v", text), ("c.v", text))
    assert res.status == PASS and UNCHECKED not in res.items[0][2], res.items


def test_only_one_control_bit_changes_at_a_time(tmp_path):
    """Which of two comes first is not part of a design."""
    class Inputs:
        def __init__(self, *_):
            self.names = {n: n for n in ("clk", "rst_n", "en", "a", "i")}
            self.clocks, self.resets = {("clk", 0), ("clk", 1)}, {("rst_n", 0): False}
            self.timing = self.clocks | {("rst_n", 0), ("en", 0)}

    class Module:
        cells = ()

    ports = [source_check.Port(n, n != "q", w) for n, w in
             (("clk", 2), ("rst_n", 1), ("en", 1), ("a", 8), ("i", 4), ("q", 1))]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(source_check, "_Inputs", Inputs)
        plan = source_check.plan(Module, {}, ports, {"i": (2, 9)})
    now = dict(plan.start)
    assert now["rst_n"] == 1 and now["i"] == 2 and plan.needed == source_check.STEPS + plan.skipped
    changed, longest, edges = set(), 0, 0
    for step in plan.steps:
        control = [k for k in step if k in ("clk", "rst_n", "en")]
        assert not control or (len(step) == 1 and (now[control[0]] ^ step[control[0]]).bit_count() == 1)
        now.update(step)
        changed |= set(step)
        assert 2 <= now["i"] <= 9
        edges = edges + ("clk" in step) if now["rst_n"] else 0
        longest = max(longest, edges)
    assert longest > 500        # what a counter needs that starts again at each reset
    assert changed == {"clk", "rst_n", "en", "a", "i"}


def test_unknown_values_agree_with_anything():
    todo = source_check.Plan([source_check.Port("q", False, 2)], {}, [{}])
    assert source_check._difference(todo, ["0x", "x1"], ["00", "11"]) == ""
    assert "q=2'b01 and its netlist 2'b11" in source_check._difference(todo, ["00", "01"], ["00", "11"])
    with pytest.raises(source_check.NotChecked, match=r"q is always x in simulation"):
        source_check._difference(todo, ["xx", "xx"], ["00", "11"])
    # Each bit counts, and it must be known on both sides at once.
    ports = [source_check.Port("a", False, 1), source_check.Port("b", False, 4)]
    for source, netlist, said in ((["1xx00", "1xx00"], ["10000", "1xx00"], r"b\[3:2\] is"),
                                  (["1000x", "1x000"], ["1x000", "10000"], r"b\[3\] is"),
                                  (["x1111", "x1111"], ["11111", "11111"], "^a is"), (["xxxxx"] * 2, ["1" * 5] * 2, "a, b are")):
        with pytest.raises(source_check.NotChecked, match=said):
            source_check._difference(source_check.Plan(ports, {}, [{}]), source, netlist)
    with pytest.raises(source_check.NotChecked, match="stopped after 1"):
        source_check._difference(todo, ["00"], ["00", "11"])


COUNTER = """module m(input clk, input %(reset)s, output reg q); reg [7:0] n;
always @(posedge clk%(sens)s) if (%(when)s) begin n <= 0; q <= 0; end
else begin n <= n + 1; if (n == 200) q <= %(value)s; end endmodule
"""
RESETS = {name: {"reset": reset, "sens": sens, "when": when} for name, reset, sens, when in (
    ("async", "rst", " or posedge rst", "rst"), ("async-low", "rst_n", " or negedge rst_n", "!rst_n"),
    ("sync", "rst", "", "rst"), ("sync-low", "aresetn", "", "!aresetn"))}


@needs_all
@pytest.mark.parametrize("name", RESETS)
def test_what_only_a_counter_reaches_is_simulated(tmp_path, name):
    """A reset that comes too often hides it. The literal is one that Yosys reads wrong."""
    for value, want in (("((40'd1 << 35) & 'hfffff000) != 0", SKIP), ("1", PASS)):
        text = COUNTER % (RESETS[name] | {"value": value})
        res = _prove(tmp_path / want, ("g.v", text), ("c.v", text))
        assert res.status == want and UNCHECKED not in res.items[0][2], res.items
        assert want == PASS or UNLIKE in res.items[0][2], res.items


RANGES = {
    "from-one": ("input [40:1] a, output [40:1] y",), "input": ("input [40:1] a, output [39:0] y",),
    "output": ("input [39:0] a, output [40:1] y",), "upwards": ("input [0:39] a, output [0:39] y",),
    "negative": ("input [37:-2] a, output [37:-2] y",),
}


@needs_all
@pytest.mark.parametrize("name", RANGES)
def test_verilog_port_with_any_range_is_simulated(tmp_path, name):
    text = f"module m({RANGES[name][0]}); assign y = a & %s; endmodule\n"
    for literal, want in (("'hfffff000", SKIP), ("40'hfffff000", PASS)):
        res = _prove(tmp_path / want, ("g.v", text % literal), ("c.v", text % literal))
        assert res.status == want and UNCHECKED not in res.items[0][2], res.items
        assert want == PASS or UNLIKE in res.items[0][2], res.items


@needs_all
def test_verilog_clock_with_a_range_is_a_clock(tmp_path):
    text = "module m(input [1:1] clk, input [4:1] a, output reg [4:1] q);\nalways @(posedge clk) q <= a; endmodule\n"
    res = _prove(tmp_path, ("g.v", text), ("c.v", text))
    assert res.status == PASS and UNCHECKED not in res.items[0][2], res.items


def test_ports_that_could_not_be_read_are_not_left_out():
    module = source_check.rtlil.Module("m", widths={"\\a": 4, "\\y": 4}, ports={"\\a": "input", "\\y": "output"})
    text = "module m(a, y);\n  input %s a;\n  output [4:1] y;\nendmodule\n"
    ports = source_check._netlist_ports(text % "[4:1]", "m", module, {})
    assert [(p.name, p.is_input, p.width) for p in ports] == [("a", True, 4), ("y", False, 4)]
    for unread in ("[W:1]", "[5:1]"):
        with pytest.raises(source_check.NotChecked, match="ports of its netlist"):
            source_check._netlist_ports(text % unread, "m", module, {})


@needs_all
@needs_ghdl
def test_vhdl_ports_with_capital_letters_are_simulated(tmp_path):
    text = (USE + "entity m is port(Clk: in std_logic; Din: in std_logic_vector(5 downto 0);\n"
            "NAME: in std_logic; Dout: out std_logic_vector(5 downto 0));\n"
            "end; architecture r of m is begin process(Clk) begin if rising_edge(Clk) then\n"
            "if NAME = '1' then Dout <= %s; else Dout <= Din; end if; end if; end process; end;\n")
    for n, (expr, name, wanted) in enumerate((("std_logic_vector(signed(Din) rem 5)", "En", (SKIP, PASS)),
                                              ("not Din", "En", (PASS,)), ("not Din", "\\Ext\\", (SKIP, PASS)))):
        source = (text % expr).replace("NAME", name)
        res = _prove(tmp_path / str(n), ("g.vhd", source), ("c.vhd", source))
        assert res.status in wanted and UNCHECKED not in res.items[0][2], res.items
        # Without its plugin, GHDL writes `\\Ext` as Verilog that Yosys cannot read.
        assert res.status == PASS or UNLIKE in res.items[0][2] or (
            name != "En" and "could not build" in res.items[0][2]), res.items


@needs_all
def test_what_a_design_prints_or_dumps_does_no_harm(tmp_path):
    """`$dumpfile` must not write over a waveform of the user."""
    noisy = COUNT.replace("endmodule", 'initial begin $dumpfile("dump.vcd"); $dumpvars; end\n'
                          'always @(q) $write("%b", q); always @(posedge clk) $display("q=%d", q); endmodule')
    (tmp_path / "dump.vcd").write_text("mine", encoding="utf-8")
    res = _prove(tmp_path, ("g.v", noisy), ("c.v", COUNT))
    assert res.status == PASS and UNCHECKED not in res.items[0][2], res.items
    assert (tmp_path / "dump.vcd").read_text(encoding="utf-8") == "mine"


def test_samples_mixed_with_other_text_are_no_difference():
    mark = source_check._MARK
    assert source_check._shown(f"x\n{mark} 0 0z\nnoise\n{mark} 1 1L\n") == ["0x", "10"]
    for text in (f"{mark} 0 01 more\n", f"{mark} 1 01\n", f"{mark} 0 01\n{mark} 0 01\n", f"{mark} 0\n"):
        with pytest.raises(source_check.NotChecked, match="mixed"):
            source_check._shown(text)


@needs_all
def test_text_for_one_tool_only_is_read_as_the_proof_does(tmp_path):
    text = ("module m(input a, output y);\n`ifdef __ICARUS__\nassign y = ~a;\n`else\nassign y = a;\n"
            "`endif\nendmodule\n")
    res = _prove(tmp_path, ("g.v", text), ("c.v", text))
    assert res.status == PASS and UNCHECKED not in res.items[0][2], res.items


GATED = """module icg(input clk, en, output g); reg l; always @(%s) if (%s) l %s en; assign g = clk %s l; endmodule
module m(input clk, clk2, ena, enb, output reg [3:0] q = %s, output reg [3:0] z = 0); wire ga, gb;
icg a(clk, ena, ga); icg b(clk2, enb, gb);
always @(%s ga) q <= q + 1; always @(%s gb) z <= z + 1; endmodule
"""


@needs_all
@pytest.mark.parametrize("sense", ("clk or en", "*"))
@pytest.mark.parametrize("sets", ("<=", "="))
@pytest.mark.parametrize("kind", (("!clk", "&", "posedge"), ("clk", "|", "negedge")))
def test_clock_gate_without_a_start_value_is_compared(tmp_path, sense, sets, kind):
    """Its latch is x until its clock first closes it, and so would be a counter behind it."""
    opens, gate, edge = kind
    golden = GATED % (sense, opens, sets, gate, 0, edge, edge)
    other = GATED % (sense, opens, sets, gate, 1, edge, edge)
    for candidate, want in ((golden, PASS), (other, FAIL)):
        res = _prove(tmp_path / want, ("g.v", golden), ("c.v", candidate))
        assert res.status == want and UNCHECKED not in res.items[0][2], res.items


def test_simulation_that_never_ends_is_stopped_with_all_it_started(tmp_path):
    late = tmp_path / "late"
    child = f"import time, pathlib; time.sleep(4); pathlib.Path({str(late)!r}).write_text('x')"
    parent = f"import subprocess, sys; print('on', flush=True); subprocess.run([sys.executable, '-c', {child!r}])"
    began = time.time()
    out, ended = run_for([sys.executable, "-c", parent], tmp_path, 1.5)
    assert out.strip() == "on" and not ended and time.time() - began < 3.5
    time.sleep(4)
    assert not late.exists()
    assert run_for([sys.executable, "-c", "print(1)"], tmp_path, 30)[1]


# --- what the two simulations could not compare ---------------------------------------


@needs_all
@pytest.mark.parametrize("start", ("", " = 0"))
def test_output_that_is_never_known_is_named(tmp_path, start):
    """The netlist of `ph` was compared with nothing, and the proof said no word of it."""
    text = ("module m(input clk, input [7:0] step, output [9:0] ph, output reg [7:0] q); reg [9:0] acc%s;\n"
            "always @(posedge clk) begin acc <= %s; q <= step; end assign ph = acc; endmodule\n")
    manifest = _files(tmp_path, ("g.v", text % (start, "acc + step")), ("c.v", text % (start, "step + acc")))
    res = formal_equiv.prove(manifest)
    assert res.status == PASS, res.items
    if start:
        assert not res.unchecked, res.unchecked
    else:
        assert [u.side for u in res.unchecked] == ["golden", "candidate"] and "ph is always x" in res.gap() + str(res.unchecked)
        code, out = _run_layers(manifest, "--only", "L2", "--strict")
        assert code == 1 and "ph is always x" in out, out


@needs_all
def test_state_that_only_the_default_sets_is_compared(tmp_path, monkeypatch):
    """The source is known once `default` ran. The netlist is x for ever, unless its choice does so too."""
    text = ("module m(input clk, go, done, output reg busy, output reg [1:0] st);\nalways @(posedge clk) case (st)\n"
            "0: if (go) begin st <= 1; busy <= 1; end\n1: %s\n2: begin st <= 0; busy <= 0; end\n"
            "default: begin st <= 0; busy <= 0; end endcase endmodule\n")
    for same, want in (("st <= done ? 2 : 1;", PASS), ("st <= done ? 0 : 1;", FAIL)):
        res = formal_equiv.prove(_files(tmp_path, ("g.v", text % "if (done) st <= 2;"), ("c.v", text % same)))
        assert res.status == want and not res.unchecked, (res.items, res.unchecked)
    # A netlist that is wrong there is not taken for checked.
    real = source_check._icarus
    monkeypatch.setattr(source_check, "_icarus", lambda *args: [
        s.translate(str.maketrans("01", "10")) if args[-1] == "the netlist" else s for s in real(*args)])
    res = formal_equiv.prove(_files(tmp_path, ("g.v", text % "if (done) st <= 2;"), ("c.v", text % "st <= done ? 2 : 1;")))
    assert [u.side for u in res.unchecked] == ["golden", "candidate"], res.items


@needs_all
def test_x_as_a_selector_stays_x_in_the_netlist(tmp_path):
    """`t` has no start value, and the first choice made with it is x in the source too."""
    text = ("module m(input clk, rst, car, ped, output yel, grn); reg [1:0] st = 0; reg [2:0] t;\n"
            "always @(posedge clk) if (rst) begin st <= 2; t <= 0; end else begin t <= t + 1;\n"
            "case (st) 0: if (%s) st <= 1; 1: if (t == %s) st <= 2; default: st <= 0; endcase end\n"
            "assign yel = st == 1, grn = st == 0; endmodule\n")
    for test, count, want in (("ped || !car && t >= 5", 1, PASS), ("t >= 5 && !car || ped", 2, FAIL)):
        res = formal_equiv.prove(_files(tmp_path, ("g.v", text % ("t >= 5 && !car || ped", 1)), ("c.v", text % (test, count))))
        assert res.status == want and not res.unchecked, res.items


@needs_all
def test_monitor_without_outputs_does_not_stop_the_simulation(tmp_path):
    text = ("(* blackbox *) module mon #(parameter P = 1)(input a, b); endmodule\n"
            "module m(input clk, d, output reg q); reg r = 0; mon #(.P(3)) u(r, q); mon v(d, q);\n"
            "always @(posedge clk) begin r <= %s; q <= r; end endmodule\n")
    for value, want in (("!(!d)", PASS), ("!d", FAIL)):
        res = formal_equiv.prove(_files(tmp_path, ("g.v", text % "d"), ("c.v", text % value)))
        assert res.status == want and not res.unchecked, (res.items, res.unchecked)


@needs_all
@needs_ghdl
def test_vhdl_files_of_one_name_are_simulated(tmp_path):
    for folder, text in (("a", "package pa is constant ka: integer := 1; end;\n"),
                         ("b", USE + "use work.pa.all;\nentity m is port(a: in unsigned(3 downto 0); y: out unsigned(3 downto 0)); end;\n"
                               "architecture r of m is begin y <= a + ka; end;\n")):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "m.vhd").write_text(text, encoding="utf-8")
    manifest = _files(tmp_path, ("b/m.vhd", (tmp_path / "b" / "m.vhd").read_text(encoding="utf-8")),
                      ("c.v", "module m(input [3:0] a, output [3:0] y); assign y = a + 1; endmodule\n"))
    man = yaml.safe_load(Path(manifest).read_text())
    man["golden"]["sources"].insert(0, "a/m.vhd")
    Path(manifest).write_text(yaml.safe_dump(man))
    res = formal_equiv.prove(manifest)
    assert res.status == PASS and not res.unchecked, (res.items, res.unchecked)
