# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""The netlist of a proof next to its source, both simulated with the same inputs."""

from __future__ import annotations

import formal_equiv
import pytest
import source_check
from _common import BOUNDED, FAIL, PASS, SKIP, ToolMissing, have
from test_parity import _sv_manifest, needs_slang

needs_all = pytest.mark.skipif(not (have("yosys") and have("iverilog") and have("vvp")),
                               reason="needs yosys and iverilog")
needs_ghdl = pytest.mark.skipif(not have("ghdl"), reason="needs ghdl")
UNLIKE = "does not do what its source does"
UNCHECKED = "was not simulated next to its source"

USE = "library ieee; use ieee.std_logic_1164.all; use ieee.numeric_std.all;\n"
VHDL = (USE + "entity m is port(a: in std_logic_vector(%d downto 0); y: out std_logic_vector(%d downto 0));\n"
        "end; architecture r of m is begin y <= %s; end;\n")
VERILOG = "module m(input [%d:0] a, output [%d:0] y); assign y = %s; endmodule\n"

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


def _prove(work, golden: tuple[str, str], candidate: tuple[str, str], **more):
    work.mkdir(exist_ok=True)
    return formal_equiv.prove(_sv_manifest(work, golden, candidate, **more))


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

    def once_wrong(files, options, old, bench, root, what):
        shown = real(files, options, old, bench, root, what)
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
    """The proof stands, and says what it lacks; a FAIL needs no such note."""
    def absent(_):
        raise ToolMissing(["iverilog"])

    def slow(*_):
        raise source_check.NotChecked("simulating the source took more than 40 s")

    for n, (name, stub, why) in enumerate((("tool", absent, "iverilog"), ("_run", slow, "more than 40 s"))):
        with monkeypatch.context() as patch:
            patch.setattr(source_check, name, stub)
            res = _prove(tmp_path / f"{n}", ("g.v", COUNT), ("c.v", COUNT))
            assert res.status == PASS and UNCHECKED in res.items[0][2] and why in res.items[0][2], res.items
            res = _prove(tmp_path / f"{n}f", ("g.v", COUNT), ("c.v", COUNT.replace("q + a", "q - a")))
            assert res.status == FAIL, res.items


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
    assert now["rst_n"] == 1 and now["i"] == 2 and len(plan.steps) == source_check.STEPS + plan.skipped
    changed = set()
    for step in plan.steps:
        control = [k for k in step if k in ("clk", "rst_n", "en")]
        assert not control or (len(step) == 1 and (now[control[0]] ^ step[control[0]]).bit_count() == 1)
        now.update(step)
        changed |= set(step)
        assert 2 <= now["i"] <= 9
    assert changed == {"clk", "rst_n", "en", "a", "i"}


def test_unknown_values_agree_with_anything():
    todo = source_check.Plan([source_check.Port("q", False, 2)], {}, [{}])
    assert source_check._difference(todo, ["0x", "x1"], ["00", "11"]) == ""
    assert "q=2'b01 and its netlist 2'b11" in source_check._difference(todo, ["00", "01"], ["00", "11"])
    with pytest.raises(source_check.NotChecked, match="never known"):
        source_check._difference(todo, ["xx", "xx"], ["00", "11"])
    with pytest.raises(source_check.NotChecked, match="stopped after 1"):
        source_check._difference(todo, ["00"], ["00", "11"])
