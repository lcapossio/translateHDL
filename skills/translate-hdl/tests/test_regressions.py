# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Verdicts on designs that once got a wrong one, and on random designs.

Each entry of the tables gives the verdict for a right and for a wrong
translation of one design: a wrong one is never PASS, whatever else changes.
The random designs compare the verdict with Icarus. Set FUZZ_SEEDS=first:count
to try more of them than the default.
"""

from __future__ import annotations

import os
import random
import re
import subprocess
from pathlib import Path

import formal_equiv
import lint
import properties
import pytest
import rtlil
import sv_feedback
from _common import BOUNDED, FAIL, PASS, SKIP, have, tool
from test_parity import SOUND_SLANG, _run, _sv_manifest, needs_slang

needs_yosys = pytest.mark.skipif(not have("yosys"), reason="needs yosys")

PORTS = ("(input {t}clk, input {t}rst, input {t}en, input {t}[3:0] a, input {t}[3:0] b,\n"
         "output {o}[7:0] y);\n")
STRUCT = "typedef struct {logic [3:0] p = 4'd5; logic [3:0] q;} s_t;\n"


def _source(body: str, lang: str) -> tuple[str, str]:
    if lang == "vhdl":
        return "c.vhd", body
    head = PORTS.format(t="logic ", o="logic ") if lang == "sv" else PORTS.format(
        t="", o="" if re.search(r"assign y\b|\.o\(y\)", body) else "reg ")
    before = STRUCT if "s_t" in body else ""
    return f"m.{lang}", f"{before}module m {head}{body}\nendmodule\n"


def _verdict(tmp_path, golden, candidate, name):
    work = tmp_path / name
    work.mkdir()
    return formal_equiv.prove(_sv_manifest(
        work, ("g_" + golden[0], golden[1]), ("c_" + candidate[0], candidate[1])))


# --- SystemVerilog: golden, right, its verdict, wrong, its verdict -----------
# None: no translation of that kind is worth a run.
SV = {
    "ref-argument": (
        "logic [3:0] t; function automatic void inc(ref logic [3:0] x); x = x + 4'd1; endfunction\n"
        "always_comb begin t = a; inc(t); y = {4'd0, t}; end",
        "always @* begin y = 0; y[3:0] = a + 4'd1; end", SKIP, "always @* y = {4'd0, a};", SKIP),
    "non-blocking-read": (
        "logic [3:0] n; always_comb begin n <= b; if (en) n <= a; y <= {4'd0, n}; end",
        None, None, "always @* y = {4'd0, en ? a : b};", SKIP),
    "non-blocking-latch": (
        "logic [3:0] t; always_latch if (en) begin t <= a; y <= {4'd0, t}; end",
        None, None, "always @* if (en) y = {4'd0, a};", SKIP),
    "hidden-read-assign": (
        "function automatic [3:0] f(input [3:0] x); return x ^ b; endfunction\n"
        "assign y = {4'd0, f(a)};", None, None, "always @* y = {4'd0, a ^ b};", SKIP),
    "hidden-read-net": (
        "function automatic [3:0] f(input [3:0] x); return x ^ b; endfunction\n"
        "wire [3:0] t = f(a); assign y = {4'd0, t};",
        None, None, "always @* y = {4'd0, a ^ b};", SKIP),
    "hidden-read-port": (
        "function automatic [3:0] f(input [3:0] x); return x ^ b; endfunction\n"
        "s u(f(a), y); endmodule\n"
        "module s(input logic [3:0] i, output logic [7:0] o); assign o = {4'd0, i};",
        None, None, "always @* y = {4'd0, a ^ b};", SKIP),
    "hidden-read-task": (
        "logic [3:0] t; task automatic add(input [3:0] p, output [3:0] o); o = p + b; endtask\n"
        "always_comb begin add(a, t); y = {4'd0, t}; end",
        None, None, "always @* begin y = 0; y[3:0] = a + b; end", SKIP),
    "hidden-read-comb": (
        "function automatic [3:0] f(input [3:0] x); return x ^ b; endfunction\n"
        "always_comb y = {4'd0, f(a)};",
        "always @* y = {4'd0, a ^ b};", PASS, "always @* y = {4'd0, a};", FAIL),
    "early-field": (
        "struct packed {logic [3:0] p, q;} s;\n"
        "always_comb begin s.p = a; y = {4'd0, s.q}; s.q = b; end",
        None, None, "always @* y = {4'd0, b};", SKIP),
    "early-static-local": (
        "function [3:0] f(input [3:0] x); logic [3:0] t; f = t; t = x; endfunction\n"
        "always_comb y = {4'd0, f(a)};", None, None, "always @* y = {4'd0, a};", SKIP),
    "early-stream": (
        "logic [3:0] t; always_comb begin y = {4'd0, t}; {<<{t}} = a; end",
        None, None, "always @* y = {4'd0, a[0], a[1], a[2], a[3]};", SKIP),
    "stream-target": (
        "logic [3:0] t; always_comb begin {<<{t}} = a; y = {4'd0, t}; end",
        "always @* y = {4'd0, a[0], a[1], a[2], a[3]};", PASS, "always @* y = {4'd0, a};", FAIL),
    "static-compound": (
        "function int f(input int x); int t; t += x; return t; endfunction\n"
        "always_ff @(posedge clk) y <= f(1);",
        None, None, "always @(posedge clk) y <= 1;", SKIP),
    "static-result-kept": (
        "function int f(input e, input [3:0] x); if (e) f = x; endfunction\n"
        "always_ff @(posedge clk) y <= f(en, a);",
        None, None, "always @(posedge clk) y <= en ? a : 0;", SKIP),
    "static-result-compound": (
        "function int f(input int x); f += x; endfunction\nalways_ff @(posedge clk) y <= f(1);",
        None, None, "always @(posedge clk) y <= 1;", SKIP),
    "static-result-set": (
        "function int g(input [1:0] x); case (x) 0, 1: return 3; 2: g = 4; 3: g = 5; endcase\n"
        "if (x[0]) g = g + 1; endfunction\n"
        "function int log(input int v); for (log = 0; v > 1; log = log + 1) v = v >> 1;\n"
        "endfunction\nalways_ff @(posedge clk) y <= g(a[1:0]) + log(16);",
        "always @(posedge clk) y <= a[1] ? (a[0] ? 10 : 8) : 7;", PASS,
        "always @(posedge clk) y <= a[1] ? (a[0] ? 9 : 8) : 7;", FAIL),
    "automatic-result": (
        "function automatic int f(input e, input [3:0] x); if (e) f = x; endfunction\n"
        "always_ff @(posedge clk) y <= f(en, a);",
        "always @(posedge clk) y <= en ? a : 0;", PASS, "always @(posedge clk) y <= a;", FAIL),
    "list-lacks-part": (
        "logic [1:0] t; assign t[1] = b[0];\n"
        "always @(a) begin t[0] = a[0]; y = {6'd0, t}; end",
        None, None, "always @* y = {6'd0, b[0], a[0]};", SKIP),
    "star-reads-nothing": (
        "logic [3:0] t = 4'd3; always @* t = 4'd5; assign y = {4'd0, t};",
        None, None, "always @* y = 5 + (a & 0);", SKIP),
    "star-dead-branch": (
        "parameter P = 5; logic [3:0] t = 4'd3;\n"
        "always @* if (P == 5) t = 4'd5; else t = a;\nassign y = {4'd0, t};",
        None, None, "always @* y = 5 + (a & 0);", SKIP),
    "star-dead-case": (
        "parameter P = 5; logic [3:0] t = 4'd3;\n"
        "always @* case (P) 5: t = 4'd5; default: t = a; endcase\nassign y = {4'd0, t};",
        None, None, "always @* y = 5 + (a & 0);", SKIP),
    "type-parameter-default": (
        "u #(.T(s_t)) i(clk, en, a, y); endmodule\n"
        "module u #(parameter type T = int)(input logic clk, input logic en,\n"
        "input logic [3:0] a, output logic [7:0] y);\n"
        "T s; always_ff @(posedge clk) if (en) s.p <= a;\nassign y = {4'd0, s.p};",
        None, None, "reg [3:0] p = 0; always @(posedge clk) if (en) p <= a; always @* y = p;", SKIP),
    # What the checks above must leave alone.
    "generate-chain": (
        "logic [4:0] c; assign c[0] = en;\n"
        "for (genvar i = 0; i < 4; i++) begin : g always_comb c[i+1] = c[i] & a[i]; end\n"
        "assign y = {3'd0, c};",
        "always @* y = {3'd0, en & (&a), en & (&a[2:0]), en & (&a[1:0]), en & a[0], en};", PASS,
        "always @* y = {3'd0, en & (&a), en & (&a[2:0]), en & a[1], en & a[0], en};", FAIL),
    "assign-chain": (
        "wire [4:0] c; assign c[0] = en; assign c[4:1] = c[3:0] & a; assign y = {3'd0, c};",
        "always @* y = {3'd0, en & (&a), en & (&a[2:0]), en & (&a[1:0]), en & a[0], en};", PASS,
        "always @* y = {3'd0, en & (&a), en & (&a[2:0]), en & a[1], en & a[0], en};", FAIL),
    "stream-struct": (
        "typedef struct packed {logic v; logic [3:0] d; logic r;} ax_t; ax_t m; assign m.r = en;\n"
        "always_comb begin m.v = a[0]; m.d = m.r ? b : 4'd0; end\nassign y = {2'd0, m};",
        "always @* y = {2'd0, a[0], en ? b : 4'd0, en};", PASS,
        "always @* y = {2'd0, a[0], b, en};", FAIL),
    "gray-loop": (
        "logic [3:0] q; always_comb for (int i = 3; i >= 0; i--)\n"
        "if (i == 3) q[i] = a[i]; else q[i] = q[i+1] ^ a[i];\nassign y = {4'd0, q};",
        "always @* y = {4'd0, a[3], ^a[3:2], ^a[3:1], ^a};", PASS,
        "always @* y = {4'd0, a ^ (a >> 1)};", FAIL),
    "accumulator-loop": (
        "logic [3:0] s; always_comb for (int i = 0; i < 2; i++) if (i == 0) s = a; else s = s + b;\n"
        "assign y = {4'd0, s};",
        "always @* begin y = 0; y[3:0] = a + b; end", PASS, "always @* y = {4'd0, a};", FAIL),
    "set-in-slices": (
        "logic [3:0] q; always_comb begin q[1:0] = a[1:0]; q[3:2] = b[1:0]; if (en) q = q + 4'd1; end\n"
        "assign y = {4'd0, q};",
        "always @* begin y = 0; y[3:0] = {b[1:0], a[1:0]} + {3'd0, en}; end", PASS,
        "always @* y = {4'd0, b[1:0], a[1:0]};", FAIL),
    "set-in-full-case": (
        "logic [3:0] n; always_comb begin\n"
        "unique case (a[1:0]) 0: n = 1; 1: n = 2; 2: n = 4; 3: n = 8; endcase\n"
        "if (en) n = n + 4'd1; end\nassign y = {4'd0, n};",
        "always @* begin y = 0; y[3:0] = (4'd1 << a[1:0]) + {3'd0, en}; end", PASS,
        "always @* begin y = 0; y[3:0] = 4'd1 << a[1:0]; end", FAIL),
    "list-of-selects": (
        "always @(a[0] or b) y = {3'd0, a[0], b};", "always @* y = {3'd0, a[0], b};", PASS,
        "always @* y = {3'd0, a[1], b};", FAIL),
    "list-lacks-constant": (
        "localparam logic [3:0] R [4] = '{4'd3, 4'd9, 4'd1, 4'd12};\n"
        "always @(a) y = {4'd0, R[a[1:0]]};",
        "always @* case (a[1:0]) 0: y = 3; 1: y = 9; 2: y = 1; default: y = 12; endcase", PASS,
        "always @* case (a[1:0]) 0: y = 3; 1: y = 9; 2: y = 1; default: y = 13; endcase", FAIL),
}


@needs_slang
@pytest.mark.parametrize("name", SV)
def test_systemverilog_verdicts(tmp_path, name):
    golden, right, right_is, wrong, wrong_is = SV[name]
    for body, want in ((right, right_is), (wrong, wrong_is)):
        if body is not None:
            res = _verdict(tmp_path, _source(golden, "sv"), _source(body, "v"),
                           "right" if body is right else "wrong")
            assert res.status == want, res.items


@needs_slang
def test_register_with_async_set_and_reset(tmp_path):
    """slang in Yosys 0.72 cannot build it, later ones can."""
    body = ("(posedge clk or posedge rst or posedge en)\n"
            "if (rst) y <= 0; else if (en) y <= {}; else y <= {{4'd0, a}};")
    golden = _source("always_ff @" + body.format(255), "sv")
    right, wrong = (_verdict(tmp_path, golden, _source("always @" + body.format(n), "v"), str(n))
                    for n in (255, 254))
    assert (right.status, wrong.status) in ((PASS, FAIL), (SKIP, SKIP)), (right.items, wrong.items)


# --- Verilog and VHDL --------------------------------------------------------
MEM = ("reg [7:0] m [0:3]; reg k; initial begin y = 0; k = 0; end\n"
       "always @(posedge clk) begin y <= m[a[1:0]]; if (en) m[b[1:0]] <= a;\n"
       "%s case (a[1:0]) 0: k <= 1; 1: k <= %s; default: k <= en; endcase if (k) y <= 1; end")
DEFAULT_X = ("initial y = 0; always @(posedge clk) if (rst) y <= 0; else\n"
             "%s case (y[1:0]) 0: y <= b; 1: y <= %s; 2: y <= 3; default: y <= 8'bx; endcase")
FIFO = ("reg [3:0] m [0:5]; reg [2:0] w = 0, r = 0;\n"
        "always @(posedge clk) begin if (en) begin m[w] <= a; w <= w == 5 ? 0 : w + 1; end\n"
        "if (b[0]) r <= r == 5 ? 0 : r + 1; end\nalways @* y = {4'd0, m[r]%s};")
VHDL_Z = """library ieee; use ieee.std_logic_1164.all;
entity m is port(clk, rst, en: in std_logic; a, b: in std_logic_vector(3 downto 0);
y: out std_logic_vector(7 downto 0)); end;
architecture r of m is begin y(7 downto 4) <= a;
y(3 downto 0) <= b when en = '1' else "ZZZZ"; y(3 downto 0) <= "0000"; end;
"""
OTHER = {
    "constant-logic-driver": (
        "assign y = {7'd0, en};", None, None,
        "reg t; always @(en) t = en; always @(rst) t = rst & 1'b0; assign y = {7'd0, t};", SKIP),
    "tied-output-bit": ("assign y = {a, b};", None, None,
                        "assign y = {a, b}; assign y[0] = 1'b0;", SKIP),
    "two-constants": ("assign y = {a, 4'd1};", None, None,
                      "wire [3:0] t; assign t = 4'd1; assign t = 4'd2; assign y = {a, t};", SKIP),
    "attribute-by-memory": (MEM % ("(* parallel_case *)", "0"), MEM % ("", "0"), PASS,
                            MEM % ("", "1"), FAIL),
    "full-case-around-memory-write": (
        "reg [7:0] m [0:3]; always @(posedge clk) begin y <= m[b[1:0]];\n"
        "(* full_case *) case (a[1:0]) 0: m[0] <= b; 1: m[b[1:0]] <= ~b; endcase end",
        "reg [7:0] m [0:3]; always @(posedge clk) begin y <= m[b[1:0]];\n"
        "case (a[1:0]) 0: m[0] <= b; 1: m[b[1:0]] <= ~b; endcase end", SKIP, None, None),
    "default-x-in-register": (
        DEFAULT_X % ("(* full_case, parallel_case *)", "~b"), DEFAULT_X % ("", "~b"), PASS,
        DEFAULT_X % ("", "b"), FAIL),
    "odd-depth-fifo": (FIFO % "", FIFO % "", PASS, FIFO % " ^ 4'd1", FAIL),
    "unused-open-input": (
        "wire [3:0] o; s u(.i(a), .be(1'b0), .o(o)); assign y = o; endmodule\n"
        "module s(input [3:0] i, input [3:0] m, input be, output [3:0] o);\n"
        "assign o = i ^ (m & {4{be}});", "assign y = a;", PASS, "assign y = b;", FAIL),
    "module-without-outputs": (
        "mon u(a); assign y = a; endmodule\nmodule mon(input [3:0] i);",
        "assign y = a;", PASS, "assign y = b;", FAIL),
    "unused-loop": ("wire [3:0] t; assign t = ~t; assign y = a;", "assign y = a;", SKIP,
                    "assign y = b;", SKIP),
}


@needs_yosys
@pytest.mark.parametrize("name", OTHER)
def test_verilog_verdicts(tmp_path, name):
    golden, right, right_is, wrong, wrong_is = OTHER[name]
    for body, want in ((right, right_is), (wrong, wrong_is)):
        if body is not None:
            res = _verdict(tmp_path, _source(golden, "v"), _source(body, "v"),
                           "right" if body is right else "wrong")
            assert res.status == want, res.items


@needs_yosys
def test_x_in_a_case_item_is_never_misread(tmp_path):
    """Older Yosys matches `x` in an item as a wildcard, simulation does not."""
    golden = _source("always @* case (a[1:0]) 2'b0x: y = b; 2'b1x: y = b; default: y = 3; endcase",
                     "v")
    wrong = _verdict(tmp_path, golden, _source("always @* y = b;", "v"), "wrong")
    right = _verdict(tmp_path, golden, _source("always @* y = 3 + (b & 0);", "v"), "right")
    assert (right.status, wrong.status) in ((PASS, FAIL), (SKIP, SKIP)), (right.items, wrong.items)


@pytest.mark.skipif(not (have("yosys") and have("ghdl")), reason="needs yosys and ghdl")
def test_vhdl_tristate_against_a_constant_is_never_proven(tmp_path):
    man = _sv_manifest(tmp_path, _source("always @* y = {a, 4'd0};", "v"), ("c.vhd", VHDL_Z))
    assert _run(formal_equiv.prove, man) == SKIP


# --- L2b: assertions on nets that the solver would see with one driver --------
ASSERTS = {
    "two-drivers": ("wire t; assign t = a[0] & b[0]; assign t = a[0] | b[0]; assign y = t;\n"
                    "always @* assert (t == (a[0] & b[0]));", SKIP),
    "two-drivers-unused": ("wire [3:0] t; assign t = a & b; assign t = a | b; assign y = a;\n"
                           "always @* assert (t == (a & b));", SKIP),
    "tri-state": ("wire t; assign t = en ? b[0] : 1'bz; assign t = a[0]; assign y = t;\n"
                  "always @* assert (t == a[0]);", SKIP),
    "constant-driver": ("wire [3:0] t; assign t = b; assign t = 4'd0; assign y = t;\n"
                        "always @* assert (t == 0);", SKIP),
    "x-is-not-true": ("wire t; assign t = en ? 1'b1 : 1'bx; assign y = t;\n"
                      "always @* assert (t);", FAIL),
    "register-without-start": ("reg q; always @(posedge clk) q <= q; assign y = q;\n"
                               "always @(posedge clk) assert (q == 1'b0);", FAIL),
    "sound": ("wire t; assign t = a[0] & b[0]; assign y = t;\n"
              "always @* assert (t == (a[0] & b[0]));", PASS),
}


@needs_yosys
@pytest.mark.parametrize("name", ASSERTS)
def test_property_verdicts(tmp_path, name):
    body, want = ASSERTS[name]
    src = _source(body, "v")
    man = _sv_manifest(tmp_path, src, ("c_m.v", src[1]), properties={
        "enabled": True, "mode": "prove", "single_clock": True, "sides": ["golden"],
        "expect_asserts": 1, "modules": [{"name": "m"}]})
    res = properties.check(man)
    assert res.status == want, res.items


# --- messages and refusals of the front end ----------------------------------
@needs_slang
def test_loop_fails_lint_and_skips_the_proof(tmp_path):
    loop = _source("logic t; assign t = ~(t & en); assign y = {7'd0, t};", "sv")
    man = _sv_manifest(tmp_path, loop, _source("always @* y = a;", "v"))
    assert _run(lint.lint, man) == FAIL
    assert _run(formal_equiv.prove, man) == SKIP


@needs_slang
def test_legal_code_slang_cannot_build_is_a_skip(tmp_path):
    body = ("always_ff @(posedge clk or negedge clk) y <= {4'd0, a};",
            "always_ff @(posedge clk) y <= {4'd0, %s};")
    good = _source("always @(posedge clk) y <= a;", "v")
    res = _run(formal_equiv.prove, _sv_manifest(tmp_path, _source(body[0], "sv"), good))
    assert res == SKIP
    (tmp_path / "bad").mkdir()
    bad = _sv_manifest(tmp_path / "bad", _source(body[1] % "nowhere", "sv"), good)
    res = formal_equiv.prove(bad)
    assert res.status == FAIL and "'nowhere'" in res.items[0][2], res.items


def test_rtlil_reads_signals():
    mod = rtlil.Module("m")
    mod.widths = {"\\a": 4, "$b": 1}
    assert mod.bits("{ \\a [2:1] 2'0x $b }") == [
        ("\\a", 2), ("\\a", 1), "0", "x", ("$b", 0)]


def test_early_read_in_a_netlist():
    text = ("module \\m\n  attribute \\hdlname \"m t\"\n  wire width 2 \\t\n"
            "  wire width 2 input 1 \\a\n  wire $w\n  cell $not $n\n    connect \\A {0}\n"
            "    connect \\Y $w\n  end\n  cell $buf $c\n    connect \\A {{ \\a [1] $w }}\n"
            "    connect \\Y \\t\n  end\nend\n")
    block = [sv_feedback.CombBlock(frozenset({"t"}), frozenset())]
    assert sv_feedback.early_reads(text.format("\\t [1]"), block) == ["t"]
    assert sv_feedback.early_reads(text.format("\\a [0]"), block) == []
    assert sv_feedback.early_reads(text.format("\\t [1]"), []) == []


# --- random designs ------------------------------------------------------------
class _Random:
    """A design as text that is both Verilog and SystemVerilog."""

    def __init__(self, seed: int):
        self.rand = random.Random(seed)
        self.width = {"a": 4, "b": 4, "en": 1, "rst": 1}
        self.text = self._design()

    def _ref(self, names):
        name = self.rand.choice(names)
        width = self.width[name]
        if width > 1 and self.rand.random() < 0.3:
            low = self.rand.randrange(width - 1)
            return self.rand.choice([f"{name}[{low}]", f"{name}[{low + 1}:{low}]"])
        return name

    def _expr(self, names, depth=0):
        pick = self.rand.random()
        if depth > 1 or pick < 0.35:
            return self._ref(names)
        if pick < 0.45:
            return f"4'd{self.rand.randrange(16)}"
        if pick < 0.55:
            return f"(~{self._expr(names, depth + 1)})"
        if pick < 0.65:
            return "({} ? {} : {})".format(*(self._expr(names, depth + 1) for _ in range(3)))
        oper = self.rand.choice(["&", "|", "^", "+", "-", "==", "<"])
        return f"({self._expr(names, depth + 1)} {oper} {self._expr(names, depth + 1)})"

    def _stmt(self, own, names, assign, depth=0):
        pick = self.rand.random()
        if depth > 1 or pick < 0.5:
            return f"{self._ref(own)} {assign} {self._expr(names)};"
        sub = [self._stmt(own, names, assign, depth + 1) for _ in range(3)]
        if pick < 0.75:
            return f"if ({self._expr(names)}) {sub[0]}" + self.rand.choice(["", f" else {sub[1]}"])
        if pick < 0.9:
            return (f"case ({self.rand.choice(['a[1:0]', 'b[2:1]'])}) 0: {sub[0]} 1: {sub[1]}"
                    + self.rand.choice(["", f" default: {sub[2]}"]) + " endcase")
        return "begin " + " ".join(sub) + " end"

    def _design(self):
        out, seen = [], ["a", "b", "en", "rst"]
        for block in range(self.rand.randint(1, 3)):
            clocked = self.rand.random() < 0.35
            own = [f"v{block}{i}" for i in range(self.rand.randint(1, 2))]
            self.width |= {name: self.rand.choice([2, 4]) for name in own}
            out += [f"reg [{self.width[n] - 1}:0] {n}{' = 0' if clocked else ''};" for n in own]
            stmts = [self._stmt(own, seen + own, "<=" if clocked else "=")
                     for _ in range(self.rand.randint(1, 3))]
            if clocked:
                out.append("always @(posedge clk) begin " + " ".join(stmts) + " end")
            else:
                # Mostly a default first; without it values are held or read early.
                # Nothing may stay without any driver: the solver picks its value.
                first = [f"{n} = {self._ref(seen)};" for n in own
                         if self.rand.random() < 0.8 or f"{n} = " not in " ".join(stmts)]
                out.append("always @* begin " + " ".join(first + stmts) + " end")
            seen += own
        names = [n for n in seen if n[0] == "v"]
        # Now and then a second driver.
        extra = f"assign y[0] = {self._ref(seen)};\n" if self.rand.random() < 0.1 else ""
        return "\n".join(out) + f"\nassign y = {{{', '.join(names[-2:])}}};\n" + extra

    def mutant(self):
        """The design with one operator, constant or signal changed."""
        spots = [m for m in re.finditer(r" [&|^+-] |4'd\d+|\b(?:a|b|en|rst)\b(?!\[)", self.text)]
        if not spots:
            return self.text.replace("assign y = ", "assign y = ~")
        spot = self.rand.choice(spots)
        old = spot.group(0)
        new = self.rand.choice(
            [o for o in (" & ", " | ", " ^ ", " + ") if o != old] if old[0] == " "
            else [f"4'd{(int(old[3:]) + 1) % 16}"] if old[0] == "4"
            else [n for n in ("a", "b", "en", "rst") if n != old])
        return self.text[:spot.start()] + new + self.text[spot.end():]


BENCH = """module bench; reg clk = 0, rst = 0, en = 0; reg [3:0] a = 0, b = 0; wire [7:0] g, c;
integer i, bad = 0; golden u(clk, rst, en, a, b, g); candidate v(clk, rst, en, a, b, c);
initial begin #1 {rst, en, a, b} = ~10'd0; #1 {rst, en, a, b} = 0;
for (i = 0; i < 2000; i = i + 1) begin #1 case ($random & 3)
0: a = $random; 1: b = $random; 2: {en, rst} = $random; default: clk = ~clk; endcase
#1 if (^g !== 1'bx && g !== c) bad = bad + 1; end
$display("differences=%0d", bad); $finish; end endmodule
"""


def _differs(work: Path, golden: str, candidate: str) -> bool:
    """Whether Icarus sees the two behave differently."""
    text = "".join(src.replace("module m ", f"module {name} ") for name, src in (
        ("golden", golden), ("candidate", candidate)))
    (work / "bench.v").write_text(text + BENCH, encoding="utf-8")
    subprocess.run([tool("iverilog"), "-g2012", "-s", "bench", "-o", "bench.vvp", "bench.v"],
                   cwd=work, check=True, capture_output=True)
    try:
        out = subprocess.run([tool("vvp"), "bench.vvp"], cwd=work, check=True, timeout=20,
                             capture_output=True, text=True).stdout
    except subprocess.TimeoutExpired:       # a loop that never settles
        return True
    return "differences=0" not in out


FIRST, COUNT = (int(n) for n in os.environ.get("FUZZ_SEEDS", "1:16").split(":"))


@pytest.mark.skipif(not (have("yosys") and have("iverilog") and have("vvp")),
                    reason="needs yosys and iverilog")
@pytest.mark.parametrize("seed", range(FIRST, FIRST + COUNT))
def test_random_design_verdict_agrees_with_simulation(tmp_path, seed):
    design = _Random(seed)
    same, other = _source(design.text, "v"), _source(design.mutant(), "v")
    # As SystemVerilog the text goes through the other front end.
    golden = ("m.sv" if SOUND_SLANG else "m.v", same[1])
    copy = _verdict(tmp_path, golden, same, "same")
    assert copy.status in (PASS, BOUNDED, SKIP), (design.text, copy.items)
    mutant = _verdict(tmp_path, golden, other, "other")
    if mutant.status in (PASS, BOUNDED):
        assert not _differs(tmp_path, same[1], other[1]), (design.text, other[1], mutant.items)
