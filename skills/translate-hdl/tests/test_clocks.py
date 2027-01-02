# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Which clocks, asynchronous resets and latches L2 compares, and which it refuses."""

from __future__ import annotations

from pathlib import Path

import formal_equiv
import pytest
import races
import yaml
from _common import BOUNDED, FAIL, PASS, SKIP, have
from test_parity import SOUND_SLANG, _sv_manifest, needs_slang

needs_yosys = pytest.mark.skipif(not have("yosys"), reason="needs yosys")

RESET_SYNC = ("module m(input clk, arst_n, d, output reg q); reg [1:0] s;\n"
              "initial begin s = 0; q = 0; end wire rn = s[1];\n"
              "always @(posedge clk or negedge arst_n) if (!arst_n) s <= 0; else s <= {s[0], 1'b1};\n"
              "always @(posedge clk or negedge rn) if (!rn) q <= 0; else q <= d; endmodule\n")
GATE = ("module m(input clk, rst_n, en, d, output reg q); reg l; reg [1:0] c;\n"
        "initial begin l = 0; q = 0; c = 0; end\n"
        "always @(posedge clk or negedge rst_n) if (!rst_n) c <= 0; else c <= c + 1;\n"
        "%s\nwire g = clk & l;\n"
        "always @(posedge g or negedge rst_n) if (!rst_n) q <= 0; else q <= d; endmodule\n")
LATCHED = ("module m(input clk, input [3:0] x, output reg [1:0] q); reg [3:0] a;\n"
           "initial begin a = 0; q = 0; end always @(posedge clk) a <= x;\n%s endmodule\n")

# Correct designs of kinds that are in use: text, and a change that must FAIL.
ORDINARY = {
    "async-fifo": (
        "module m(input wc, rc, wr_n, rr_n, w, r, input [3:0] d, output reg full, empty,\n"
        "         output [3:0] q);\n"
        "reg [3:0] mem [0:3]; reg [2:0] wb, rb, wg, rg, w1, w2, r1, r2; integer i;\n"
        "initial begin wb = 0; rb = 0; wg = 0; rg = 0; w1 = 0; w2 = 0; r1 = 0; r2 = 0; full = 0;\n"
        "empty = 1; for (i = 0; i < 4; i = i + 1) mem[i] = 0; end\n"
        "wire [2:0] wn = wb + (w & ~full), rn = rb + (r & ~empty);\n"
        "wire [2:0] wgn = wn ^ (wn >> 1), rgn = rn ^ (rn >> 1);\n"
        "always @(posedge wc) if (w & ~full) mem[wb[1:0]] <= d;\n"
        "assign q = mem[rb[1:0]];\n"
        "always @(posedge wc or negedge wr_n) if (!wr_n) begin wb <= 0; wg <= 0; r1 <= 0; r2 <= 0;\n"
        "full <= 0; end else begin wb <= wn; wg <= wgn; r1 <= rg; r2 <= r1;\n"
        "full <= wgn == {~r2[2:1], r2[0]}; end\n"
        "always @(posedge rc or negedge rr_n) if (!rr_n) begin rb <= 0; rg <= 0; w1 <= 0; w2 <= 0;\n"
        "empty <= 1; end else begin rb <= rn; rg <= rgn; w1 <= wg; w2 <= w1; empty <= rgn == w2; end\n"
        "endmodule\n", "w2 <= w1", "w2 <= wg"),
    "two-clock-gates-in-a-row": (
        "module cg(input c, e, output g); reg l; initial l = 0; always @* if (!c) l = e;\n"
        "assign g = c & l; endmodule\n"
        "module m(input clk, e, f, x, output reg q); initial q = 0; wire c1, c2;\n"
        "cg a(.c(clk), .e(e), .g(c1)); cg b(.c(c1), .e(f), .g(c2));\n"
        "always @(posedge c2) q <= x; endmodule\n", "q <= x", "q <= ~x"),
    "parameters-in-the-headers": (          # no delays
        "module ff #(parameter N = 2)(input wire clk, input wire d, output reg q = 1'b0);\n"
        "always @(posedge clk) q <= d; endmodule\n"
        "module m #(parameter W = (1), V = 2)(input clk, x, output q, output reg r = 1'b0);\n"
        "reg a = 0; always @(posedge clk) begin a <= x; r <= q; end\n"
        "ff #(.N(3)) u(clk, a, q); endmodule\n", "a <= x", "a <= ~x"),
    "latch-enables-behind-a-reset-synchronizer": (      # which only ends a reset at a clock edge
        "module m(input clk, arst_n, e, x, output reg q); reg [1:0] s; reg en;\n"
        "initial begin s = 0; en = 0; q = 0; end wire rn = s[1];\n"
        "always @(posedge clk or negedge arst_n) if (!arst_n) s <= 0; else s <= {s[0], 1'b1};\n"
        "always @(posedge clk or negedge rn) if (!rn) en <= 0; else en <= e;\n"
        "always @* if (en) q = x; endmodule\n", "en <= e;", "en <= ~e;"),
    "clock-seen-by-an-output": (
        "module m(input clk, r, d, output reg q, output o); initial q = 0;\n"
        "always @(posedge clk or posedge r) if (r) q <= 0; else q <= d;\n"
        "assign o = q & clk; endmodule\n", "q & clk", "q | clk"),
    "both-edges-of-a-clock": (
        "module m(input clk, input [1:0] d, output q); reg a, b; initial begin a = 0; b = 0; end\n"
        "always @(posedge clk) a <= d[0]; always @(negedge clk) b <= d[1];\n"
        "assign q = clk ? a : b; endmodule\n", "clk ? a : b", "clk ? b : a"),
    "divider": (
        "module m(input clk, r, d, output reg q); reg v; initial begin v = 0; q = 0; end\n"
        "always @(posedge clk or posedge r) if (r) v <= 0; else v <= ~v;\n"
        "always @(posedge v or posedge r) if (r) q <= 0; else q <= d; endmodule\n",
        "q <= d", "q <= ~d"),
    "memory-on-two-clocks": (
        "module m(input ca, cb, we, re, input [1:0] wa, ra, input [3:0] d, output reg [3:0] q);\n"
        "reg [3:0] mem [0:3]; integer i;\n"
        "initial begin q = 0; for (i = 0; i < 4; i = i + 1) mem[i] = 0; end\n"
        "always @(posedge ca) if (we) mem[wa] <= d; always @(posedge cb) if (re) q <= mem[ra];\n"
        "endmodule\n", "if (re)", "if (we)"),
    "clock-gate-with-a-latch": (
        GATE % "always @* if (!clk) l = en;", "q <= d;", "q <= ~d;"),
    "clock-gate-from-a-counter": (
        GATE % "always @* if (!clk) l = c == 3 && en;", "c == 3", "c == 2"),
    "clock-gate-with-a-register": (
        GATE % "always @(negedge clk) l <= en;", "l <= en", "l <= ~en"),
    "pulse-synchronizer": (
        "module m(input ca, cb, p, output reg o); reg t, a, b, c;\n"
        "initial begin t = 0; a = 0; b = 0; c = 0; o = 0; end\n"
        "always @(posedge ca) if (p) t <= ~t;\n"
        "always @(posedge cb) begin a <= t; b <= a; c <= b; o <= b ^ c; end endmodule\n",
        "o <= b ^ c", "o <= a ^ c"),
    "ripple-counter": (
        "module m(input clk, r, output [2:0] q); reg [2:0] c; initial c = 0; assign q = c;\n"
        "always @(negedge clk or posedge r) if (r) c[0] <= 0; else c[0] <= ~c[0];\n"
        "always @(negedge c[0] or posedge r) if (r) c[1] <= 0; else c[1] <= ~c[1];\n"
        "always @(negedge c[1] or posedge r) if (r) c[2] <= 0; else c[2] <= ~c[2];\n"
        "endmodule\n", "negedge c[1]", "posedge c[1]"),
    "reset-synchronizer": (RESET_SYNC, "rn = s[1]", "rn = s[0]"),
    "soft-reset": (
        "module m(input clk, rst_n, sr, d, output reg q); reg s; initial begin s = 0; q = 0; end\n"
        "wire rn = rst_n & ~s; always @(posedge clk or negedge rst_n) if (!rst_n) s <= 0;\n"
        "else s <= sr; always @(posedge clk or negedge rn) if (!rn) q <= 0; else q <= d;\n"
        "endmodule\n", "s <= sr", "s <= ~sr"),
    "watchdog": (
        "module m(input clk, rst_n, kick, output reg o); reg [1:0] c; reg z;\n"
        "initial begin c = 0; z = 0; o = 0; end\n"
        "always @(posedge clk or negedge rst_n) if (!rst_n) c <= 0; else if (kick) c <= 0;\n"
        "else if (c != 3) c <= c + 1;\n"
        "always @(posedge clk or negedge rst_n) if (!rst_n) z <= 0; else z <= c == 3;\n"
        "wire rn = rst_n & ~z;\n"
        "always @(posedge clk or negedge rn) if (!rn) o <= 0; else o <= ~o; endmodule\n",
        "z <= c == 3", "z <= c == 2"),
    "reset-to-a-value": (
        "module m(input clk, r, s, d, output reg q); initial q = 0; wire a = r | s;\n"
        "always @(posedge clk or posedge a) if (a) q <= 1; else q <= d; endmodule\n",
        "r | s", "r & s"),
    "spi-slave": (
        "module m(input clk, rst_n, sck, cs_n, mosi, output reg miso, output reg [3:0] rx,\n"
        "         output reg v);\n"
        "reg [3:0] sh; reg [1:0] n; reg t, t1, t2, t3; initial begin miso = 0; rx = 0; v = 0;\n"
        "sh = 0; n = 0; t = 0; t1 = 0; t2 = 0; t3 = 0; end\n"
        "always @(posedge sck or posedge cs_n) if (cs_n) n <= 0; else n <= n + 1;\n"
        "always @(posedge sck) begin sh <= {sh[2:0], mosi};\n"
        "if (n == 3) begin rx <= {sh[2:0], mosi}; t <= ~t; end end\n"
        "always @(negedge sck or posedge cs_n) if (cs_n) miso <= 0; else miso <= sh[3];\n"
        "always @(posedge clk or negedge rst_n) if (!rst_n) begin t1 <= 0; t2 <= 0; t3 <= 0; v <= 0;\n"
        "end else begin t1 <= t; t2 <= t1; t3 <= t2; v <= t2 ^ t3; end endmodule\n",
        "miso <= sh[3]", "miso <= ~sh[3]"),
    "register-of-latches": (
        "module m(input we, input [1:0] a, input [3:0] d, output reg [3:0] q, output reg [3:0] r);\n"
        "always @* if (we && a == 1) q = d; always @* if (we && a == 2) r = d; endmodule\n",
        "a == 2", "a == 3"),
    "latch-with-a-reset": (
        "module m(input rst, en, input [3:0] d, output reg [3:0] q);\n"
        "always @* if (rst) q = 0; else if (en) q = d; endmodule\n", "else if (en)", "else if (!en)"),
    "latch-with-a-registered-enable": (
        LATCHED % "always @* if (a[3]) q = a[1:0];", "a[3]", "a[2]"),
    "latch-with-an-enable-from-a-decoder": (
        LATCHED % "always @* if (a[3:2] == 2) q = a[1:0];", "== 2", "== 1"),
    "latch-of-its-own-module": (
        "module m(input clk, input [3:0] x, output [1:0] q, output e); reg [3:0] a = 0;\n"
        "always @(posedge clk) a <= x; assign e = a[3]; hold u(a[3], a[1:0], q); endmodule\n"
        "module hold(input g, input [1:0] d, output reg [1:0] q);\n"
        "always @* if (g) q = d; endmodule\n", "a[3], a", "a[2], a"),
    "master-and-slave-latch": (
        "module m(input clk, d, output reg q); reg t;\n"
        "always @* if (!clk) t = d; always @* if (clk) q = t; endmodule\n", "q = t", "q = ~t"),
    "latch-between-registers": (
        "module m(input clk, d, output reg q); reg a, l; initial begin a = 0; q = 0; end\n"
        "always @(posedge clk) a <= d; always @* if (!clk) l = a; always @(posedge clk) q <= l;\n"
        "endmodule\n", "l = a", "l = ~a"),
    "latch-that-shares-constants": (    # Yosys makes no reset of them
        "module m(input en, r, s, input [3:0] d, output reg [3:0] q, output [3:0] y); wire [3:0] t;\n"
        "assign y = t; assign t = r ? 4'd12 : s ? 4'd3 : d; always @* if (en) q = t; endmodule\n",
        "y = t", "y = d"),
    "latch-enable-over-a-wire-from-an-input": (
        "module m(input en, d, output reg q); wire e; assign e = en; always @* if (e) q = d;\n"
        "endmodule\n", "q = d", "q = ~d"),
    "levels-and-gates-set-by-parameters": (
        "module m(input clk, rst, d, output reg q, output reg l); initial q = 0;\n"
        "parameter INV = 1, LEVEL = 0, GATED = 0; wire on, c, r, e;\n"
        "assign on = GATED == 0; assign c = (clk ^ INV[0]) & on; assign r = (rst == LEVEL) | ~on;\n"
        "assign e = GATED ? d : rst; always @(posedge c or posedge r) if (r) q <= 0; else q <= d;\n"
        "always @* if (e) l = d; endmodule\n", "else q <= d", "else q <= ~d"),
}


def _in(lang: str, text: str) -> str:
    """slang wants a latch to say that it is one."""
    return text if lang == "v" else text.replace("always @* if", "always_latch if") \
        .replace("always @* s =", "always_comb s =").replace("always @* n =", "always_comb n =")


# slang gives a latch an x while it is closed; without a start value that remains.
NOT_PASS = {("clock-gate-from-a-counter", "sv", PASS): BOUNDED,
            ("latch-enables-behind-a-reset-synchronizer", "sv", PASS): BOUNDED}
LANGS = [pytest.param("v", marks=needs_yosys), pytest.param("sv", marks=needs_slang)]


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("name", ORDINARY)
def test_ordinary_clocks_resets_and_latches_are_compared(tmp_path, name, lang):
    text, right, wrong = (_in(lang, part) for part in ORDINARY[name])
    assert text.count(right) == 1
    for folder, candidate, verdict in (("same", text, PASS), ("wrong", text.replace(right, wrong), FAIL)):
        work = tmp_path / folder
        work.mkdir()
        res = formal_equiv.prove(_sv_manifest(work, (f"g.{lang}", text), (f"c.{lang}", candidate)))
        assert res.status == NOT_PASS.get((name, lang, verdict), verdict), res.items


VHDL = ("library ieee; use ieee.std_logic_1164.all;\n"
        "entity m is port(clk, en, x: in std_logic; q: out std_logic); end;\n"
        "architecture a of m is signal el, el2, d, c1, c2, g, n1, qi: std_logic := '0'; begin\n"
        "process(clk) begin if falling_edge(clk) then el <= en; end if; end process;\n"
        "%s\nq <= qi; end;\n")
MADE_BY_LOGIC, LATCH = "is made by logic", "of this latch"
EARLY, DELAYED = "what this latch holds may change", "after a delay"
PULSED = ("module m(input clk, input [1:0] x, output reg q); reg s0, s1;\n"
          "initial begin s0 = 0; s1 = 0; q = 0; end\n"
          "always @(posedge clk) begin s0 <= x[0]; s1 <= x[1]; end wire dec = %s;\n"
          "always @(posedge clk or posedge dec) if (dec) q <= 0; else q <= 1; endmodule\n")
COPIED = ("module m(input clk, x, output reg q); reg d; %s initial begin d = 0; q = 0; end\n"
          "always @(posedge clk) d <= x; always @(posedge c2) q <= d; endmodule\n")
ONLY = ("module m(input clk, en, x, output reg q); initial q = 0; %s\n"
        "always @(posedge p) q <= x; endmodule\n")
# `e & n` is always 0 in the netlist; in simulation it is 1 until n follows e.
FOLDED = ("module m(input clk, r, x, output reg q); reg e, n; initial begin e = 0; q = 0; end\n"
          "always @(negedge clk) e <= x; always @* n = ~e; wire c; assign c = %s;\n")

# Simulation differs between the two, and L2 used to prove them equivalent.
REFUSED = {
    "latch-enable-from-a-divided-clock": (
        "module m(input clk, x, output reg q); reg a, b, d;\n"
        "initial begin a = 0; b = 0; d = 0; q = 0; end always @(posedge clk) a <= ~a;\n"
        "%s b <= ~b; always @(posedge clk) d <= x; always @* if (!b) q = d; endmodule\n",
        "always @(posedge a)", "always @(posedge clk) if (!a)", EARLY),
    "latch-enable-with-a-clock": (
        "module m(input clk, e, x, output reg q); reg en, d; initial begin en = 0; d = 0; q = 0; end\n"
        "always @(posedge clk) en <= e; always @(negedge clk) d <= x;\n%s endmodule\n",
        "always @* if (clk & en) q = d;", "always @(posedge clk) if (e) q <= d;", LATCH),
    "latch-enable-from-two-registers-over-a-wire": (
        LATCHED, "wire s; assign s = a[3] & ~a[2]; always @* if (s) q = a[1:0];",
        "always @* if (a[3:2] == 2) q = a[1:0];", LATCH),
    "latch-enable-from-a-comparison-over-a-wire": (
        LATCHED, "wire s = a[3:2] == 2; always @* if (s) q = a[1:0];",
        "always @* if (a[3:2] == 2) q = a[1:0];", LATCH),
    "latch-enable-with-another-name": (
        LATCHED, "wire s; assign s = a[3]; always @* if (s) q = a[1:0];",
        "always @* if (a[3]) q = a[1:0];", EARLY),
    "latch-enable-from-another-block": (
        LATCHED, "reg s; always @* s = a[3]; always @* if (s) q = a[1:0];",
        "always @* if (a[3]) q = a[1:0];", EARLY),
    "latch-that-an-input-closes-and-changes": (
        LATCHED, "wire s; assign s = x[0] & x[0]; always @* if (clk & ~s) q = {a[0], x[0]};",
        "always @* if (clk & ~x[0]) q = {a[0], x[0]};", EARLY),
    "latch-enable-over-a-wire-after-its-data": (
        LATCHED, "wire s = ~a[3]; always @* if (s) q = a[1:0];",
        "always @* if (~a[3]) q = a[1:0];", EARLY),
    "reset-from-two-registers": (PULSED, "s0 & ~s1", "{s1, s0} == 2'b01", MADE_BY_LOGIC),
    "reset-from-a-memory": (
        "module m(input c, a, output reg y); reg mem [0:1]; reg q; initial begin y = 0; q = 0;\n"
        "mem[0] = 0; mem[1] = 0; end always @(posedge c) q <= ~q; wire rst = q & ~mem[a];\n"
        "always @(negedge c or posedge rst) if (rst) y <= 1; else y <= 0;\n%s mem[a] <= 1; endmodule\n",
        "always @(posedge q)", "always @(posedge c) if (!q)", MADE_BY_LOGIC),
    "reset-from-a-gated-clock": (
        "module m(input c, output reg y); reg q, e; initial begin y = 0; q = 0; e = 0; end\n"
        "always @(negedge c) e <= 1; wire g = c & e; always @(posedge g) q <= 1;\n"
        "wire rst = c & ~q & e; always @(negedge c or posedge rst) if (rst) y <= %s; else y <= 0;\n"
        "endmodule\n", "1", "0", MADE_BY_LOGIC),
    "reset-that-is-the-clock": (
        "module m(input clk, d, output reg q); initial q = 0; wire act = clk;\n"
        "always @(posedge clk or negedge act) if (!act) q <= 0; else q <= %s; endmodule\n",
        "d", "1'b0", MADE_BY_LOGIC),
    "both-edges-in-one-block": (
        "module m(input c, output reg y); initial y = 0;\n"
        "always @(negedge c or posedge c) if (!c) y <= 0; else y <= %s; endmodule\n",
        "1", "0", MADE_BY_LOGIC),
    "clock-copied-with-<=": (COPIED, "reg c2; always @* c2 <= clk;", "wire c2 = clk;", DELAYED),
    "clock-after-a-delay": (COPIED, "wire c2; assign #1 c2 = clk;", "wire c2 = clk;", DELAYED),
    "clock-net-with-a-delay": (COPIED, "wire #(2, 3) c2 = clk;", "wire c2 = clk;", DELAYED),
    "clock-gate-with-a-delay": (COPIED, "wire c2; buf #1 b(c2, clk);", "wire c2 = clk;", DELAYED),
    "clock-that-is-never-on": (
        ONLY, "wire n, p; assign n = clk; assign p = clk & ~n;", "wire p = 0;",
        MADE_BY_LOGIC),
    "clock-with-a-pulse-that-yosys-removes": (
        FOLDED + "always @(posedge c) q <= x; endmodule\n", "clk | (e & n)", "clk", MADE_BY_LOGIC),
    "clock-with-a-pulse-from-an-input": (
        ONLY, "wire n, p; assign n = ~en; assign p = clk & ~(en & n);", "wire p = clk;", MADE_BY_LOGIC),
    "clock-gated-by-one-input-in-two-places": (
        ONLY, "wire a, p; assign a = en | ~clk; assign p = a | clk;", "wire p = 1;", MADE_BY_LOGIC),
    "clock-gated-twice-by-one-input": (
        ONLY, "wire a, p; assign a = clk | en; assign p = a & ~en;", "wire p = clk & ~en;",
        MADE_BY_LOGIC),
    "reset-with-a-pulse-that-yosys-removes": (
        FOLDED + "always @(posedge clk or posedge c) if (c) q <= 0; else q <= x; endmodule\n",
        "r | (e & n)", "r", MADE_BY_LOGIC),
    "latch-enable-from-a-clock-that-an-input-stops": (
        "module m(input clk, en, x, output reg q); reg a; initial begin a = 0; q = 0; end\n"
        "always @(posedge clk) a <= x; wire w, p; assign w = ~clk | en; assign p = w & ~a;\n"
        "always @* if (%s) q = a; endmodule\n", "p", "(~clk | en) & ~a", LATCH),
    "latch-that-its-only-input-closes": (
        "module m(input x, output reg q); initial q = 1; wire s; assign s = ~x;\n"
        "always @* if (%s) q = x; endmodule\n", "s", "~x", EARLY),
    "latch-that-opens-before-its-gate-closes": (
        "module m(input clk, en, x, output reg q); reg l; initial begin l = 0; q = 0; end\n"
        "always @* if (%s) l = x; wire g, p; assign g = clk & en; assign p = g & l;\n"
        "always @(posedge p) q <= x; endmodule\n", "~clk", "!clk", MADE_BY_LOGIC),
    "latch-enable-with-a-pulse-that-yosys-removes": (
        FOLDED + "always @* if (c) q = x; endmodule\n", "r | (e & n)", "r", LATCH),
    "latch-enable-with-a-pulse-from-an-input": (
        FOLDED + "always @* if (c) q = x; endmodule\n", "r | (x & ~x)", "r", LATCH),
    "clock-gated-by-itself": (
        ONLY, "wire a, n, p; assign a = clk & en; assign n = ~a; assign p = clk & n;",
        "wire p; assign p = clk & ~en;", MADE_BY_LOGIC),
    "latch-that-opens-with-a-gated-clock": (
        "module m(input clk, en, d, output reg q); reg e, l; initial begin e = 0; l = 0; q = 0; end\n"
        "always @* if (!clk) e = en; always @* if (clk) l %s d; wire g; assign g = clk & e;\n"
        "always @(posedge g) q <= l; endmodule\n", "=", "<=", "a block writes it with `=`"),
    "gate-with-a-latch-that-may-stay-open": (
        "module m(input c, e, output reg y); reg mask, l, q;\n"
        "initial begin mask = 0; l = 0; q = 0; y = 0; end always @(posedge c) q <= 1;\n"
        "always @(negedge c) mask <= e; wire h = c & mask; always @* if (!h) l = ~q & ~mask;\n"
        "wire g = c & l; always @(posedge g) y <= %s; endmodule\n", "1", "0", MADE_BY_LOGIC),
    "clock-held-in-a-latch": (
        "module m(input clk, en, output reg q); reg l; initial begin l = 0; q = 0; end\n"
        "always @* if (en) l = clk; always @(posedge clk) q <= %s; endmodule\n",
        "l", "en ? 1'b0 : l", "is also used as data"),
    "latch-enable-cleared-by-a-register": (
        "module m(input clk, r, e, x, output reg q); reg s, en; initial begin s = 0; en = 0; q = 0; end\n"
        "always @(posedge clk) s <= r; %s\nalways @* if (en) q = x; endmodule\n",
        "always @(posedge clk or posedge s) if (s) en <= 0; else en <= e;",
        "always @(posedge clk) if (s | r) en <= 0; else en <= e;", LATCH),
    "clock-after-a-delay-of-its-own": (
        "module m(input clk, x, output reg q); reg c2, d; initial begin c2 = 0; d = 0; q = 0; end\n"
        "always @(clk) begin %sc2 = clk; end always @(posedge clk) d <= x;\n"
        "always @(posedge c2) q <= d; endmodule\n", "#1; ", "", DELAYED),
    "latch-data-set-before-its-enable": (
        "module m(input clk, e, x, output reg q); reg en, d; initial begin en = 0; d = 0; q = 0; end\n"
        "always @(posedge clk) begin d %s x; en <= e; end always @* if (en) q = d; endmodule\n",
        "=", "<=", "a block writes it with `=`"),
    "latch-data-from-a-gated-clock": (
        "module m(input clk, g, e, x, output reg q); reg l, d, a, t, s;\n"
        "initial begin l = 0; d = 0; a = 0; q = 0; end always @* if (!clk) l = g; wire c = clk & l;\n"
        "always @(posedge c) d <= x; always @(posedge clk) a <= e; %s endmodule\n",
        "always @* t = a; always @* s = t; always @* if (s) q = d;", "always @* if (a) q = d;", EARLY),
    "vhdl-late-clock-and-its-own-reset": (
        VHDL, "c2 <= clk; process(clk, en) begin if en = '0' then d <= '0'; el2 <= '0';\n"
        "elsif rising_edge(clk) then d <= '1'; el2 <= d; end if; end process;\n"
        "process(c2, el2) begin if el2 = '0' then qi <= '0'; elsif rising_edge(c2) then qi <= x;\n"
        "end if; end process;",
        "module m(input clk, en, x, output reg q); reg d, e2; initial begin d = 0; e2 = 0; q = 0; end\n"
        "always @(posedge clk or negedge en) if (!en) begin d <= 0; e2 <= 0; end\n"
        "else begin d <= 1; e2 <= d; end\n"
        "always @(posedge clk or negedge e2) if (!e2) q <= 0; else q <= x; endmodule\n",
        "a delta cycle late"),
    "vhdl-gate-of-a-late-clock": (
        VHDL, "c1 <= clk; c2 <= c1; g <= c2 and el; process(g) begin if rising_edge(g) then qi <= x;\n"
        "end if; end process;",
        "module m(input clk, en, x, output reg q); reg el; initial begin el = 0; q = 0; end\n"
        "always @(negedge clk) el <= en; always @(posedge clk) if (el) q <= x; endmodule\n",
        "a delta cycle late"),
    "vhdl-clock-with-a-name-like-those-of-ghdl": (
        VHDL, "n1 <= clk; process(clk) begin if rising_edge(clk) then d <= x; end if; end process;\n"
        "process(n1) begin if rising_edge(n1) then qi <= d; end if; end process;",
        "module m(input clk, en, x, output reg q); reg d; initial begin d = 0; q = 0; end\n"
        "always @(posedge clk) begin d <= x; q <= d; end endmodule\n", "a delta cycle late"),
    "vhdl-gated-clock-that-is-late-for-another": (
        VHDL, "c1 <= clk; c2 <= c1; g <= clk and el; process(g) begin if rising_edge(g) then d <= x;\n"
        "end if; end process; process(c2) begin if rising_edge(c2) then qi <= d; end if; end process;",
        "module m(input clk, en, x, output reg q); reg el, d; initial begin el = 0; d = 0; q = 0; end\n"
        "always @(negedge clk) el <= en; always @(posedge clk) begin if (el) d <= x; q <= d; end\n"
        "endmodule\n", "a delta cycle late"),
    "vhdl-gated-clock-a-delta-late": (
        VHDL, "c2 <= clk and el; process(clk) begin if rising_edge(clk) then d <= x; end if;\n"
        "end process; process(c2) begin if rising_edge(c2) then qi <= d; end if; end process;",
        "module m(input clk, en, x, output reg q); reg el, d; initial begin el = 0; d = 0; q = 0; end\n"
        "always @(negedge clk) el <= en; wire g = clk & el; always @(posedge clk) d <= x;\n"
        "always @(posedge g) q <= d; endmodule\n", "a delta cycle late"),
    "vhdl-inverted-clock-a-delta-late": (
        VHDL, "c2 <= not clk; process(clk) begin if falling_edge(clk) then d <= x; end if;\n"
        "end process; process(c2) begin if rising_edge(c2) then qi <= d; end if; end process;",
        "module m(input clk, en, x, output reg q); reg d; initial begin d = 0; q = 0; end\n"
        "always @(negedge clk) begin d <= x; q <= d; end endmodule\n", "a delta cycle late"),
    "vhdl-copied-clock-a-delta-late": (
        VHDL, "c2 <= clk; process(clk) begin if rising_edge(clk) then d <= x; end if;\n"
        "end process; process(c2) begin if rising_edge(c2) then qi <= d; end if; end process;",
        "module m(input clk, en, x, output reg q); reg d; initial begin d = 0; q = 0; end\n"
        "always @(posedge clk) begin d <= x; q <= d; end endmodule\n", "a delta cycle late"),
}


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("name", REFUSED)
def test_design_that_simulates_unlike_its_netlist_is_refused(tmp_path, name, lang):
    text, one, two, why = REFUSED[name]
    golden, candidate = (_in(lang, text.replace("%s", part)) for part in (one, two))
    first = f"g.{lang}"
    if text is VHDL:
        if not have("ghdl"):
            pytest.skip("needs ghdl")
        first, candidate = "g.vhd", two
    res = formal_equiv.prove(_sv_manifest(tmp_path, (first, golden), (f"c.{lang}", candidate)))
    # In SystemVerilog the netlist may show another of the reasons first.
    reasons = [why] if lang == "v" else [*{r[3] for r in REFUSED.values()}, "a front end known to handle"]
    assert res.status == SKIP and any(r in res.items[0][2] for r in reasons), res.items


VHDL_FINE = {     # the clock is late for all, or for the one that is read
    "all-on-the-copy": "c2 <= clk; process(c2) begin if rising_edge(c2) then d <= x; qi <= d; end if;\n"
                       "end process;",
    "read-by-the-original": "c2 <= clk; process(c2) begin if rising_edge(c2) then d <= x; end if;\n"
                            "end process; process(clk) begin if rising_edge(clk) then qi <= d; end if;\n"
                            "end process;",
    "falling-edge": "process(clk) begin if falling_edge(clk) then d <= x; qi <= d; end if; end process;",
}


@pytest.mark.skipif(not (have("yosys") and have("ghdl")), reason="needs yosys and ghdl")
@pytest.mark.parametrize("name", VHDL_FINE)
def test_vhdl_clock_that_is_late_for_no_reader_is_compared(tmp_path, name):
    text = VHDL.replace("%s", VHDL_FINE[name])
    edge = "negedge" if name == "falling-edge" else "posedge"
    good = ("module m(input clk, en, x, output reg q); reg d; initial begin d = 0; q = 0; end\n"
            f"always @({edge} clk) begin d <= x; q <= d; end endmodule\n")
    for folder, candidate, verdict in (("good", good, PASS), ("bad", good.replace("q <= d", "q <= x"), FAIL)):
        work = tmp_path / folder
        work.mkdir()
        res = formal_equiv.prove(_sv_manifest(work, ("g.vhd", text), ("c.v", candidate)))
        assert res.status == verdict, res.items


VHDL_FF = ("library ieee; use ieee.std_logic_1164.all;\nentity ff is port(c, d: in std_logic;\n"
           "q: out std_logic := '0'); end;\narchitecture a of ff is begin process(c) begin\n"
           "if rising_edge(c) then q <= d; end if; end process; end;\n")


@pytest.mark.skipif(not (have("yosys") and have("ghdl")), reason="needs yosys and ghdl")
def test_vhdl_expression_in_a_port_map_takes_a_delta(tmp_path):
    """`c => not clk` is an assignment to a signal without a name."""
    clocked = "process(clk) begin if %s(clk) then d <= x; end if; end process; u: entity work.ff "
    for clock, edge, want in (("not clk", "falling_edge", SKIP), ("clk", "rising_edge", PASS)):
        text = VHDL_FF + VHDL.replace("%s", clocked % edge + f"port map(c => {clock}, d => d, q => qi);")
        verilog = ("module m(input clk, en, x, output reg q); reg d; initial begin d = 0; q = 0; end\n"
                   f"always @({edge[:3].replace('ris', 'pos').replace('fal', 'neg')}edge clk)\n"
                   "begin d <= x; q <= d; end endmodule\n")
        work = tmp_path / edge
        work.mkdir()
        res = formal_equiv.prove(_sv_manifest(work, ("g.vhd", text), ("c.v", verilog)))
        assert res.status == want and (want == PASS or "a delta cycle late" in res.items[0][2]), res.items


BUS = "interface bus; logic we; modport o(output we); modport i(input we); endinterface\n"
ENABLED = ("%smodule m(input logic clk, x, e, output logic q); logic a = 0, d = 0;\n"
           "always_ff @(posedge clk) begin a <= e; d <= x; end %s endmodule\n")
OPENS = "always_latch if (%s) q = d;"
LEAF = "module l(%s, input logic d, output logic q); always_latch if (%s) q = d; endmodule\n"
OVER_AN_INSTANCE = {        # modules, body, verdict
    "interface-set-by-a-block": (BUS, "bus b(); always_comb b.we = a; " + OPENS % "b.we", SKIP),
    "interface-set-by-an-assign": (BUS, "bus b(); assign b.we = a; " + OPENS % "b.we", SKIP),
    "interface-set-in-a-submodule": (
        BUS + "module s(input logic a, bus.o p); always_comb p.we = a; endmodule\n",
        "bus b(); s u(.a(a), .p(b)); " + OPENS % "b.we", SKIP),
    "interface-read-in-a-submodule": (
        BUS + LEAF % ("bus.i p", "p.we"), "bus b(); assign b.we = a; l u(.p(b), .d(d), .q(q));", SKIP),
    "array-of-interfaces": (BUS, "bus b[2](); assign b[1].we = a; " + OPENS % "b[1].we", SKIP),
    "interface-in-an-interface": (
        BUS + "interface big; bus n(); endinterface\n", "big b(); assign b.n.we = a; " + OPENS % "b.n.we", SKIP),
    # A port is one net with what it is connected to.
    "port-of-an-interface": (
        "interface bus(input logic we); endinterface\n", "bus b(.we(a)); " + OPENS % "b.we", PASS),
    "port-of-a-module": (LEAF % ("input logic we", "we"), "l u(.we(a), .d(d), .q(q));", PASS),
    "ports-of-two-modules": (
        LEAF % ("input logic we", "we") + "module k(input logic g, d, output logic q);\n"
        "l v(.we(g), .*); endmodule\n", "k u(.g(a), .d(d), .q(q));", PASS),
}


@needs_slang
@pytest.mark.parametrize("name", OVER_AN_INSTANCE)
def test_latch_enable_from_another_instance(tmp_path, name):
    modules, body, want = OVER_AN_INSTANCE[name]
    text = ENABLED % (modules, body)
    res = formal_equiv.prove(_sv_manifest(tmp_path, ("g.sv", text), ("c.sv", text)))
    assert res.status == want, res.items
    assert want == PASS or LATCH in str(res.items) or "what this latch holds may change" in str(res.items), res.items


# Races that no random run may meet: `late` stays 0 for 200 clocks. Only a rule finds them.
RARE = """module m(input clk, clk2, a, b, d, rst, output reg q);
reg [7:0] n = 0; always @(%s) n <= n + 1; wire late = n >= 200;
initial q = 0;
%s
endmodule
"""
MAY_CHANGE, LATER_COPY, SAMPLES = ("what this latch holds may change", "a later copy of the clock",
                                   "samples what others changed")
GATE = "wire g = %s & e; always @(posedge g) q <= d;"
RACES = {       # clock of `late`, body, reason; and a body that has no race
    "enable-cleared-by-a-register-of-another-clock": (
        "posedge clk2", "reg r = 0, en = 0, dd = 0; always @(posedge clk2) begin r <= a & late; dd <= d; end\n"
        "always @(posedge clk or posedge r) if (r) en <= 0; else en <= b; always @* if (en) q = dd;", MAY_CHANGE,
        "reg en = 0; always @(posedge clk or posedge rst) if (rst) en <= 0; else en <= b & late;\n"
        "always @* if (en) q = d;"),
    "enable-cleared-at-the-other-edge": (
        "negedge clk", "reg r = 0, en = 0, dd = 0; always @(negedge clk) begin r <= a & late; dd <= d; end\n"
        "always @(posedge clk or posedge r) if (r) en <= 0; else en <= b; always @* if (en) q = dd;", MAY_CHANGE,
        "reg en = 0, dd = 0; always @(negedge clk) dd <= d;\n"
        "always @(posedge clk) en <= b & late; always @* if (en) q = dd;"),
    "enable-and-reset-of-a-divided-clock": (
        "posedge clk", "reg r = 0, v = 0, en = 0, dd = 0; always @(posedge clk) begin r <= a; v <= ~v; end\n"
        "always @(posedge clk) dd <= d & late; always @(posedge v) en <= b;\n"
        "always @* begin if (en) q = dd; if (r) q = 0; end", MAY_CHANGE,
        "reg r = 0, en = 0, dd = 0; always @(posedge clk) begin r <= a; en <= b; dd <= d & late; end\n"
        "always @* begin if (en) q = dd; if (r) q = 0; end"),
    "enable-with-a-delay": (
        "posedge clk", "reg en = 0, dd = 0; always @(posedge clk) en <= #1 a;\n"
        "always @(posedge clk) dd <= b & late; always @* if (en) q = dd;", MAY_CHANGE,
        "reg en = 0, dd = 0; always @(posedge clk) en <= #1 a;\n"
        "always @(posedge clk) dd <= #1 b & late; always @* if (en) q = dd;"),
    "enable-half-with-equals": (
        "posedge clk", "reg r1 = 0, r2 = 0; always @(posedge clk) r1 = a & late;\n"
        "always @(posedge clk) r2 <= b; always @* if (r1 & r2) q = d;", MAY_CHANGE,
        "reg r1 = 0, r2 = 0; always @(posedge clk) r1 <= a & late;\n"
        "always @(posedge clk) r2 <= b; always @* if (r1 & r2) q = d;"),
    "gate-behind-two-inverters": (
        "posedge clk", "reg e = 0; wire cn = ~clk; wire c1 = ~cn; always @(negedge clk) e = a & late;\n"
        + GATE % "c1", LATER_COPY,
        "reg e = 0; wire cn = ~clk; wire c1 = ~cn; always @(negedge c1) e = a & late;\n" + GATE % "c1"),
    "gate-behind-two-blocks": (
        "posedge clk", "reg e = 0, c0, c1; always @(negedge clk) e = a & late; always @* c1 = c0;\n"
        "always @* c0 = clk; " + GATE % "c1", LATER_COPY,
        "reg e = 0; always @(negedge clk) e = a & late; " + GATE % "clk"),
    "gate-with-a-latch-behind-two-blocks": (
        "posedge clk", "reg e = 0, c0, c1; always @* if (!clk) e = a & late; always @* c1 = c0;\n"
        "always @* c0 = clk; " + GATE % "c1", LATER_COPY,
        "reg e = 0; wire c1 = clk; always @* if (!c1) e = a & late; " + GATE % "c1"),
    "block-that-waits": (
        "posedge clk", "reg r = 0; always @(posedge clk) r <= d & late; always @(posedge clk) #1 q <= r;", SAMPLES,
        "reg r = 0; always @(posedge clk) r <= #1 d & late; always @(posedge clk) q <= #1 r;"),
    "clock-set-in-a-block-that-waits": (
        "posedge clk", "reg r = 0, c2, x; always @(clk or a) #1 begin x = a; c2 = clk; end\n"
        "always @(posedge clk) r <= d & late; always @(posedge c2) q <= r;", SAMPLES,
        "reg r = 0, c2, x; always @(clk or a) begin x = a; c2 = clk; end\n"
        "always @(posedge c2) r <= d & late; always @(posedge c2) q <= r;"),
    "clock-set-in-an-if-that-waits": (
        "posedge clk", "reg r = 0, c2; always @(clk) #1 if (clk == 1) c2 = 1; else c2 = 0;\n"
        "always @(posedge clk) r <= d & late; always @(posedge c2) q <= r;", SAMPLES,
        "wire r; wire #1 y = a; wire c2; assign c2 = clk; reg s = 0; assign r = s;\n"
        "always @(posedge c2) s <= d & late; always @(posedge c2) q <= r;"),
    "clock-on-a-wire-with-a-delay": (
        "posedge clk", "reg r = 0; wire #1 c2; assign c2 = clk;\n"
        "always @(posedge clk) r <= d & late; always @(posedge c2) q <= r;", SAMPLES,
        "reg r = 0; wire #1 c2; assign c2 = clk; always @(posedge clk) r <= d & late;\n"
        "always @(posedge clk) q <= r;"),
    "reset-chain-with-two-values": (
        "posedge clk", "reg s0 = 1, s1 = 0, en = 0; always @(posedge clk or negedge rst)\n"
        "if (!rst) {s1, s0} <= 2'b01; else {s1, s0} <= {s0, 1'b0};\n"
        "always @(posedge clk or negedge s1) if (!s1) en <= 0; else en <= a & late; always @* if (en) q = d;",
        LATCH, "reg s0 = 0, s1 = 0, en = 0; always @(posedge clk or negedge rst)\n"
        "if (!rst) {s1, s0} <= 2'b00; else {s1, s0} <= {s0, 1'b1};\n"
        "always @(posedge clk or negedge s1) if (!s1) en <= 0; else en <= a & late; always @* if (en) q = d;"),
    "reset-chain-that-starts-half-off": (
        "posedge clk", "reg s0 = 0, s1 = 1, en = 0; always @(posedge clk or negedge rst)\n"
        "if (!rst) {s1, s0} <= 2'b00; else {s1, s0} <= {s0, 1'b1};\n"
        "always @(posedge clk or negedge s1) if (!s1) en <= 0; else en <= a & late; always @* if (en) q = d;",
        LATCH, "reg s0 = 1, s1 = 0, en = 0; always @(posedge clk or negedge rst)\n"
        "if (!rst) {s1, s0} <= 2'b00; else {s1, s0} <= {s0, 1'b1};\n"
        "always @(posedge clk or negedge s1) if (!s1) en <= 0; else en <= a & late; always @* if (en) q = d;"),
    "enable-on-a-clock-with-a-delay": (
        "posedge clk", "reg en = 0, dd = 0; wire #1 c2 = clk; always @(posedge c2) en <= a;\n"
        "always @(posedge clk) dd <= b & late; always @* if (en) q = dd;", MAY_CHANGE,
        "reg en = 0, dd = 0; wire #1 c2 = clk; always @(posedge c2) en <= a;\n"
        "always @(posedge c2) dd <= b; always @* if (en) q = dd;"),
    "enable-on-an-assigned-clock-with-a-delay": (
        "posedge clk", "reg en = 0, dd = 0; wire c2; assign #1 c2 = clk; always @(posedge c2) en <= a;\n"
        "always @(posedge clk) dd <= b & late; always @* if (en) q = dd;", MAY_CHANGE,
        "reg en = 0, dd = 0; wire c2, x; assign c2 = clk; assign #1 x = b; always @(posedge c2) en <= a;\n"
        "always @(posedge clk) dd <= b & late; always @* if (en) q = dd;"),
    "task-that-waits": (
        "posedge clk", "reg r = 0; task s; #1 q <= r; endtask\n"
        "always @(posedge clk) r <= d & late; always @(posedge clk) s;", SAMPLES,
        "reg r = 0; task s; q <= #1 r; endtask\n"
        "always @(posedge clk) r <= #1 d & late; always @(posedge clk) s;"),
    "task-that-calls-one-that-waits": (
        "posedge clk", "reg r = 0; task s(input i); #1 q <= i; endtask task t; begin s(r); end endtask\n"
        "always @(posedge clk) r <= d & late; always @(posedge clk) begin t; end", SAMPLES,
        "reg r = 0; task s(input i); q <= i; endtask task t; begin s(r); end endtask\n"
        "always @(posedge clk) r <= d & late; always @(posedge clk) begin t; end"),
    "clock-from-a-task-that-waits": (
        "posedge clk", "reg r = 0, c2; task s(input i, output o); #1 o = i; endtask always @(clk) s(clk, c2);\n"
        "always @(posedge clk) r <= d & late; always @(posedge c2) q <= r;", SAMPLES,
        "reg r = 0, c2; task s(input i, output o); o = i; endtask always @(clk) s(clk, c2);\n"
        "always @(posedge c2) r <= d & late; always @(posedge c2) q <= r;"),
}


def test_delays_are_read_from_any_target():
    text = """module m; always @(posedge clk) begin : blk a <= #1 x; end
    always @* if (a <= b) {c, d[i[0]]} <= # (2) y; else \\e+n <= #D z; assign o = (p <= q);
    always @(posedge clk) begin f[i[1]][3:0] <= #1.5 a; g.h <= 0; f[0] <= 1; end bufif1 #1 (w, a, b); endmodule"""
    assert races.non_blocking_delays(text) == {
        "a": {"#1"}, "c": {"#(2)"}, "d": {"#(2)"}, "e+n": {"#D"}, "f": {"#1.5", ""}, "h": {""}}
    assert races.samples_late(text) == ""


DELAYED = """module r(input clk, d, output reg o = 0); parameter D = 1; always @(posedge clk) o <= #D d; endmodule
module m(input clk, a, b, output reg q); wire en, dd; r #(.D(%d)) u(clk, a, en); r #(.D(%d)) v(clk, b, dd);
always @* if (en) q = dd; endmodule
"""


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
def test_delay_in_another_instance_counts(tmp_path):
    """`#D` may be another time there."""
    same = DELAYED.replace("#D", "#1") % (1, 1)
    one_only = same.replace("module m", "module p(input clk, d, output reg o = 0); always @(posedge clk) o <= d;"
                            "\nendmodule\nmodule m").replace("r #(.D(1)) v", "p v")
    for name, text, want in (("param", DELAYED % (3, 1), SKIP), ("one", one_only, SKIP), ("same", same, PASS)):
        work = tmp_path / name
        work.mkdir()
        res = formal_equiv.prove(_sv_manifest(work, ("g.v", text), ("c.v", text)))
        assert res.status == want and (want == PASS or MAY_CHANGE in str(res.items)), (name, res.items)


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
@pytest.mark.parametrize("name", RACES)
def test_race_that_no_random_run_meets_is_refused(tmp_path, name):
    clock, body, why, ordinary = RACES[name]
    # Yosys 0.63 builds this one so that an older rule refuses it first.
    other = LATCH if name == "enable-and-reset-of-a-divided-clock" and not SOUND_SLANG else ""
    for folder, logic, want in (("race", body, SKIP), ("ordinary", ordinary, PASS)):
        text = RARE % (clock, logic)
        work = tmp_path / folder
        work.mkdir()
        res = formal_equiv.prove(_sv_manifest(work, ("g.v", text), ("c.v", text)))
        assert res.status == want and (want == PASS or why in str(res.items) or other and other in str(res.items)), (folder, res.items)


def _several_files(work, golden: dict, candidate: dict, ext=".v") -> str:
    """A manifest where each side has these files, name -> text, read in this order."""
    sides = {}
    for side, files in (("golden", golden), ("candidate", candidate)):
        (work / side).mkdir(parents=True)
        for name, text in files.items():
            (work / side / (name + ext)).write_text(text, encoding="utf-8")
        sides[side] = {"language": "verilog" if ext == ".v" else "systemverilog", "top": "m",
                       "sources": [f"{side}/{name}{ext}" for name in files]}
    path = work / "m.yml"
    path.write_text(yaml.safe_dump({**sides, "formal": {
        "induct_depth": 6, "bounded_depth": 12, "modules": [{"name": "m"}]}}), encoding="utf-8")
    return str(path)


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
@pytest.mark.parametrize("name", RACES)
def test_race_in_the_second_file_is_refused(tmp_path, name):
    """Yosys prints each file by itself, and the race may be in any."""
    clock, body, why, ordinary = RACES[name]
    other = LATCH if name == "enable-and-reset-of-a-divided-clock" and not SOUND_SLANG else ""
    for folder, logic, want in (("race", body, SKIP), ("ordinary", ordinary, PASS)):
        files = {"p": "module p(input a, output y); assign y = a; endmodule\n", "m": RARE % (clock, logic),
                 "z": "module z(input a, output y); assign y = ~a; endmodule\n"}
        res = formal_equiv.prove(_several_files(tmp_path / folder, files, files))
        assert res.status == want and (want == PASS or why in str(res.items) or other and other in str(res.items)), (folder, res.items)


# A counter, its register with a delay, a latch and a synchronized reset, each in a file.
APART = {
    "sync": "module sync(input clk, rst_n, output ok); reg [1:0] s = 0; assign ok = s[1];\n"
            "always @(posedge clk or negedge rst_n) if (!rst_n) s <= 0; else s <= #1 {s[0], 1'b1}; endmodule\n",
    "count": "module count(input clk, ok, up, output reg [3:0] n = 0);\n"
             "always @(posedge clk or negedge ok) if (!ok) n <= #1 0; else if (up) n <= #1 n + 1; endmodule\n",
    "hold": "module hold(input clk, en, input [3:0] d, output reg [3:0] q = 0); reg e = 0; reg [3:0] dd = 0;\n"
            "always @(posedge clk) begin e <= #1 en; dd <= #1 d; end always @* if (e) q = dd; endmodule\n",
    "m": "module m(input clk, rst_n, up, en, output [3:0] q); wire ok; wire [3:0] n;\n"
         "sync a(clk, rst_n, ok); count b(clk, ok, up, n); hold c(clk, en, n, q); endmodule\n"}


@pytest.mark.parametrize("ext", [pytest.param(".v", marks=pytest.mark.skipif(
    not have("yosys"), reason="needs yosys")), pytest.param(".sv", marks=needs_slang)])
def test_design_in_several_files(tmp_path, ext):
    """In any order of the files; and a difference in any of them is found."""
    def text(files: dict) -> dict:
        return {name: file if ext == ".v" else file.replace("always @*", "always_latch").replace("q = 0)", "q)")
                for name, file in files.items()}

    for name, change, want in (
            ("same", {}, PASS), ("count", {"count": APART["count"].replace("n + 1", "n + 1 + (n == 1)")}, FAIL),
            ("hold", {"hold": APART["hold"].replace("q = dd", "q = dd ^ (dd == 2)")}, FAIL)):
        candidate = {**APART, **change}
        res = formal_equiv.prove(_several_files(
            tmp_path / name, text(APART), text({n: candidate[n] for n in reversed(candidate)}), ext))
        assert res.status == want, (name, res.items)


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
def test_delays_in_files_with_other_time_units(tmp_path):
    """`#1` is another time after another `timescale, which Yosys drops."""
    reg = "module r(input clk, d, output reg o = 0); always @(posedge clk) o <= #1 d; endmodule\n"
    top = "module m(input clk, a, b, output reg q); wire en; reg dd = 0; r u(clk, a, en);\n" \
          "always @(posedge clk) dd <= #1 b; always @* if (en) q = dd; endmodule\n"
    ns, ps = "`timescale 1ns/1ps\n", "`timescale 1ps/1ps\n"
    for name, files, want in (
            ("other", {"r": ns + reg, "m": ps + top}, SKIP), ("one-file", {"m": ns + reg + ps + top}, SKIP),
            ("none-first", {"r": reg, "m": ps + top}, SKIP), ("same", {"r": ns + reg, "m": ns + top}, PASS),
            ("none", {"r": reg, "m": top}, PASS), ("only-first", {"r": ns + reg, "m": top}, PASS)):
        res = formal_equiv.prove(_several_files(tmp_path / name, files, files))
        assert res.status == want and (want == PASS or MAY_CHANGE in str(res.items)), (name, res.items)


@pytest.mark.skipif(not have("yosys"), reason="needs yosys")
def test_time_unit_of_an_included_file(tmp_path):
    """Found by `include_dirs`; the second file has the same unit, or another."""
    reg = "module r(input clk, d, output reg o = 0); always @(posedge clk) o <= #1 d; endmodule\n"
    top = "module m(input clk, a, b, output reg q); wire en; reg dd = 0; r u(clk, a, en);\n" \
          "always @(posedge clk) dd <= #1 b; always @* if (en) q = dd; endmodule\n"
    for unit, want in (("1ns", PASS), ("1ps", SKIP)):
        files = {"r": '`include "unit.vh"\n' + reg, "m": f"`timescale {unit}/1ps\n" + top}
        path = Path(_several_files(tmp_path / unit, files, files))
        (path.parent / "inc").mkdir()
        (path.parent / "inc" / "unit.vh").write_text("`timescale 1ns/1ps\n", encoding="utf-8")
        man = yaml.safe_load(path.read_text(encoding="utf-8"))
        for side in ("golden", "candidate"):
            man[side]["include_dirs"] = ["inc"]
        path.write_text(yaml.safe_dump(man), encoding="utf-8")
        res = formal_equiv.prove(str(path))
        assert res.status == want and (want == PASS or MAY_CHANGE in str(res.items)), (unit, res.items)


@needs_slang
def test_sv_latch_behind_delays(tmp_path):
    """A delay on the clock of the enable; and `#1` in two instances, which this takes for two delays."""
    late = "module m(input logic clk, a, b, output logic q); logic en = 0, dd = 0; wire %s c2 = clk;\n" \
           "always_ff @(posedge c2) en <= %s a; always_ff @(posedge clk) dd <= %s b; always_latch if (en) q = dd; endmodule\n"
    two = "module r(input logic c, d, output logic o); initial o = 0; always_ff @(posedge c) o <= %s d; endmodule\n" \
          "module m(input logic clk, a, b, output logic q); logic en, dd; r u(clk, a, en); r v(clk, b, dd);\n" \
          "always_latch if (en) q = dd; endmodule\n"
    for name, text, want in (
            ("clock", late % ("#1", "", ""), SKIP), ("same", late % ("", "#1", "#1"), PASS), ("plain", late % ("", "", ""), PASS),
            ("instances", two % "#1", SKIP), ("plain-instances", two % "", PASS)):
        res = formal_equiv.prove(_several_files(tmp_path / name, {"m": text}, {"m": text}, ".sv"))
        assert res.status == want and (want == PASS or MAY_CHANGE in str(res.items)), (name, res.items)


def test_time_units_are_read_in_the_order_of_yosys():
    unit, mod = "`timescale 1ns/1ps\n", "module m; endmodule\n"
    for files, one in (
            ([("a", unit + mod), ("b", mod)], True), ([("a", mod), ("b", unit + mod)], False),
            ([("a.v", '`include "ts.v"\n' + mod), ("inc/ts.v", unit), ("b", unit + mod)], True),
            ([("a.v", '`include "d.v"\n' + mod), ("d.v", "`define X\n"), ("b", unit + mod)], False),
            ([("a", f"`ifdef A\n{unit}`else\n`timescale 1ps/1ps\n`endif\n" + mod)], False),
            ([("a", f"// `timescale 1ps/1ps\n{unit}/* `resetall */" + mod)], True),
            ([("a", unit + mod + "`resetall\n" + mod)], False),
            ([("a", "`timescale  1 ns / 1ps\n" + mod), ("b", unit + mod)], True)):
        assert races.one_time_unit(files) == one, files


SET_BELOW = """module at_once(input c, d, output reg o); initial o = 0; always @(posedge c) o = d; endmodule
module later(input c, d, output reg o); initial o = 0; always @(posedge c) o <= d; endmodule
"""
BELOW = {
    "latch": ("wire r; reg s = 0; %s u(clk, a & late, r); always @(posedge clk) s <= b;\n"
              "always @* if (r & s) q = d;", "one meaning for"),
    "gate": ("wire e; wire cn = ~clk; wire c1 = ~cn; %s u(~clk, a & late, e);\n" + GATE % "c1", LATER_COPY)}


@pytest.mark.parametrize("ext", [pytest.param(".v", marks=pytest.mark.skipif(
    not have("yosys"), reason="needs yosys")), pytest.param(".sv", marks=needs_slang)])
@pytest.mark.parametrize("name", BELOW)
def test_race_counts_when_a_submodule_sets_the_register(tmp_path, name, ext):
    """The wire at its output has another name, which no block sets."""
    body, why = BELOW[name]
    for how, want in (("at_once", SKIP), ("later", PASS)):
        text = SET_BELOW + RARE % ("posedge clk", body % how)
        work = tmp_path / how
        work.mkdir()
        res = formal_equiv.prove(_sv_manifest(work, ("g" + ext, text), ("c" + ext, text)))
        # For a latch that may see an x, SystemVerilog only gets to BOUNDED.
        ok = {want, BOUNDED} if (want, name, ext) == (PASS, "latch", ".sv") else {want}
        assert res.status in ok and (want == PASS or why in str(res.items)), (how, res.items)


@needs_slang
def test_sv_race_that_no_random_run_meets_is_refused(tmp_path):
    late = ("module m(input logic clk, clk2, a, b, d, rst, output logic q);\nlogic [7:0] n = 0;\n"
            "always_ff @(posedge clk) n <= n + 1;\nwire late = n >= 200; %s endmodule\n")
    leaf = ("module c(input logic clk, a, output logic o); initial o = 0;\n"
            "always_ff @(posedge clk) o <= a; endmodule\n")
    latch = "always_latch if (w) q = dd;"
    for name, text, why in (
        ("delay", late % ("logic en = 0, dd = 0; always_ff @(posedge clk) en <= #1 a;\n"
                          "always_ff @(posedge clk) dd <= b & late; always_latch if (en) q = dd;"), MAY_CHANGE),
        ("no-delay", late % ("logic en = 0, dd = 0; always_ff @(posedge clk) en <= #1 a;\n"
                             "always_ff @(posedge clk) dd <= #1 b & late; always_latch if (en) q = dd;"), ""),
        ("gate", late % ("logic e = 0; initial q = 0; wire cn = ~clk; wire c1 = ~cn; wire g = c1 & e;\n"
                         "always_ff @(negedge clk) e = a & late; always_ff @(posedge g) q <= d;"), LATER_COPY),
        ("no-gate", late % ("logic e = 0; initial q = 0; wire c1 = clk; wire g = c1 & e;\n"
                            "always_ff @(negedge c1) e = a & late; always_ff @(posedge g) q <= d;"), ""),
        ("output-by-name", leaf + late % (
            "logic x, w, dd = 0; c u(.clk, .a, .o(x)); always_comb w = u.o;\n"
            "always_ff @(posedge clk) dd <= d & late; " + latch), MAY_CHANGE),
        ("output", leaf + late % ("logic w, dd = 0; c u(.clk, .a, .o(w));\n"
                                  "always_ff @(posedge clk) dd <= d & late; " + latch), "")):
        work = tmp_path / name
        work.mkdir()
        res = formal_equiv.prove(_sv_manifest(work, ("g.sv", text), ("c.sv", text)))
        assert res.status == (SKIP if why else PASS) and why in str(res.items), (name, res.items)
