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
import languages
import lint
import properties
import pytest
import races
import rtlil
import sv_feedback
import yaml
from _common import BOUNDED, FAIL, PASS, SKIP, ToolMissing, have, tool
from test_parity import SOUND_SLANG, _run, _sv_manifest, needs_slang

needs_yosys = pytest.mark.skipif(not have("yosys"), reason="needs yosys")
needs_ghdl = pytest.mark.skipif(not have("ghdl"), reason="needs ghdl")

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


# --- translations that several designs share ---------------------------------
SIGNED_INDEX = ("reg [3:0] f [0:7]; integer k; initial for (k = 0; k < 8; k = k + 1) f[k] = 0;\n"
                "assign y = {4'd0, f[a[2:0]]}; %s\nalways @(posedge clk) if (en) %s f[%s] <= a;")
UNSIGNED_INDEX = SIGNED_INDEX % ("", "", "b[2:0]")
SLICE_BITS = ("reg [7:0] q = 0; integer k; assign y = q; always @(posedge clk) if (en)\n"
              "for (k = 0; k < 3; k = k + 1) if (b - k < 8 %s) q[b - k] <= a[2 - k];")
BYTE_RAM = ("reg [7:0] m [0:3]; integer k; initial for (k = 0; k < 4; k = k + 1) m[k] = 0;\n"
            "assign y = m[b[1:0]]; always @(posedge clk) begin if (b[2]) m[b[1:0]][%s] <= a;\n"
            "if (b[3]) m[b[1:0]][%s] <= a; end")
STATES = ("reg [1:0] s = 0; always @(posedge clk) if (rst) s <= 0; else case (s)\n"
          "0: if (en) s <= 1; 1: if (a == %s) s <= 2; default: s <= 0; endcase\n"
          "assign y = {6'd0, s};")
ARBITER = ("reg [3:0] mask = 15; wire [3:0] p = a & mask; wire any = |p; wire [3:0] m = any ? p : a;\n"
           "wire [3:0] g = m & (~m + 4'd1); assign y = {any, 3'd0, g};\n"
           "always @(posedge clk) if (rst) mask <= 15; else if (%s) mask <= ~((g - 4'd1) | g);")
CASEX = ("reg [1:0] t; always @* begin t = %s;\n"
         "casex (t) 2'b01: y = 1; 2'b10: y = 2; default: y = 3; endcase end")
FLAGS = ("reg [3:0] f [0:3]; reg [2:0] w = 0, r = 0; integer k;\n"
         "initial for (k = 0; k < 4; k = k + 1) f[k] = 0;\n"
         "wire full = w[1:0] == r[1:0] && %s; wire empty = w == r;\n"
         "always @(posedge clk) if (rst) begin w <= 0; r <= 0; end else begin\n"
         "if (en && !full) begin f[w[1:0]] <= a; w <= w + 1; end if (b[0] && !empty) r <= r + 1; end\n"
         "assign y = {2'd0, full, empty, f[r[1:0]]};")


# --- SystemVerilog: golden, right, its verdict, wrong, its verdict -----------
# None: no translation of that kind is worth a run.
SV = {
    "decoder-at-an-x-index": (
        "logic [1:0] t; assign t = b == 0 ? 2'bx : b[1:0];\n"
        "always_comb begin y = a; y[t] = en; end", None, None,
        "always @* begin y = a; y[b[1:0]] = en; end", FAIL),
    "latch-reads-later-set": (
        "logic [3:0] q, t; always_latch begin if (en) q = t; t = a; end assign y = {4'd0, q};",
        None, None, "reg [3:0] q; always @* if (en) q = a; always @* y = {4'd0, q};", SKIP),
    "latch-reads-earlier-set": (
        "logic [3:0] q, t; always_latch begin t = a; if (en) q = t; end assign y = {4'd0, q};",
        "reg [3:0] q; always @* if (en) q = a; always @* y = {4'd0, q};", PASS,
        "reg [3:0] q; always @* if (en) q = b; always @* y = {4'd0, q};", FAIL),
    "latch-reads-later-set-in-local": (
        "logic [3:0] q; always_latch if (en) begin automatic logic [3:0] old = q; q = b;\n"
        "y = {4'd0, old}; end",
        None, None, "always @* if (en) y = {4'd0, b};", SKIP),
    "latch-reads-later-set-in-function-local": (
        "logic [3:0] q; function automatic void f(input [3:0] x); logic [3:0] old = q; q = x;\n"
        "y = {4'd0, old}; endfunction always_latch if (en) f(b);",
        None, None, "always @* if (en) y = {4'd0, b};", SKIP),
    "latch-reads-output-argument": (
        "logic [3:0] q; function automatic void f(input [3:0] x, output [3:0] o);\n"
        "y = {4'd0, q}; o = x; endfunction always_latch if (en) f(b, q);",
        None, None, "always @* if (en) y = {4'd0, b};", SKIP),
    "output-argument-then-read": (
        "logic [3:0] q; function automatic void f(input [3:0] x, output [3:0] o); o = x;\n"
        "endfunction always_comb begin automatic logic [3:0] n = ~a; f(n, q); y = {4'd0, q}; end",
        "always @* y = {4'd0, ~a};", PASS, "always @* y = {4'd0, a};", FAIL),
    "hidden-read-in-function-local": (
        "function automatic [3:0] f(input [3:0] x); logic [3:0] k = b; return x ^ k; endfunction\n"
        "assign y = {4'd0, f(a)};",
        None, None, "always @* y = {4'd0, a ^ b};", SKIP),
    "local-initialiser-sets-a-signal": (
        "logic [3:0] q = 0; function automatic logic [3:0] g(input [3:0] x); q = x; return ~x;\n"
        "endfunction function automatic logic [3:0] h(input [3:0] x); return x ^ q; endfunction\n"
        "logic [3:0] r = 0; always_ff @(posedge clk) begin automatic logic [3:0] n = g(b); r <= n;\n"
        "end assign y = {r, h(a)};",
        None, None, "reg [3:0] q = 0, r = 0; always @(posedge clk) begin q <= b; r <= ~b; end\n"
        "always @* y = {r, a ^ q};", SKIP),
    "hidden-task-read-of-another-part": (
        "logic [3:0] t; task automatic add(input [3:0] p, output [3:0] o); o = p + b; endtask\n"
        "always_comb begin add(a, t); y = {3'd0, b[0], t}; end",
        None, None, "wire [3:0] t = a + b; always @* y = {3'd0, b[0], t};", SKIP),
    "hidden-read-beside-dead-branch": (
        "parameter P = 5; function automatic [3:0] f(input [3:0] x); return x ^ b; endfunction\n"
        "always @* if (P == 5) y = {4'd0, f(a)}; else y = {4'd0, b};",
        None, None, "always @* y = {4'd0, a ^ b};", SKIP),
    "hidden-read-beside-dead-operand": (
        "parameter P = 5; function automatic [3:0] f(input [3:0] x); return x ^ b; endfunction\n"
        "assign y = {4'd0, P == 5 ? f(a) : b};",
        None, None, "always @* y = {4'd0, a ^ b};", SKIP),
    "hidden-task-read-beside-dead-branch": (
        "parameter P = 5; logic [3:0] t; task automatic add(input [3:0] p, output [3:0] o);\n"
        "o = p + b; endtask always_comb if (P == 5) begin add(a, t); y = {4'd0, t}; end\n"
        "else begin t = 0; y = {4'd0, b}; end",
        None, None, "reg [3:0] t; always @* begin t = a + b; y = {4'd0, t}; end", SKIP),
    "list-never-changes": (
        "logic [3:0] t = 3, k = 2; always @(k) t = k; assign y = {4'd0, t};",
        None, None, "wire [7:0] y; assign y = 8'd2;", SKIP),
    "port-of-two-signals": (
        "s u (.i(b), .j(a), .o(y)); endmodule\n"
        "module s (input .i({p, q}), input logic [3:0] j, output logic [7:0] o);\n"
        "logic [1:0] p, q; always @(j) o = {j, p, q};",
        None, None, "always @* y = {a, b};", SKIP),
    "static-read-in-initialiser": (
        "function int f(input int i); int c; automatic int d = c; c = i; return d; endfunction\n"
        "always_ff @(posedge clk) y <= f(6);",
        None, None, "always @(posedge clk) y <= 0;", SKIP),
    "early-read-quoted-name": (
        "logic [3:0] \\t\"x ; always_comb begin y = {4'd0, \\t\"x }; \\t\"x = a; end",
        None, None, "always @* y = {4'd0, a};", SKIP),
    "early-read-backslash-name": (
        "logic [3:0] \\t\\x ; always_comb begin y = {4'd0, \\t\\x }; \\t\\x = a; end",
        None, None, "always @* y = {4'd0, a};", SKIP),
    "hidden-read-other-port": (
        "function automatic [3:0] f(input [3:0] x); return x ^ b; endfunction\n"
        "s u (.i(f(a)), .j(b), .o(y)); endmodule\n"
        "module s (input logic [3:0] i, j, output logic [7:0] o); assign o = {4'd0, i};",
        None, None, "always @* y = {4'd0, a ^ b};", SKIP),
    "hidden-read-clock-edge": (
        "function automatic logic g(input logic c); return c & en; endfunction\n"
        "always_ff @(posedge g(clk)) y <= {4'd0, a};",
        None, None, "wire g = clk & en; always @(posedge g) y <= {4'd0, a};", SKIP),
    "static-recursion": (
        "function [3:0] f(input [3:0] n); if (n == 0) f = 0;\n"
        "else begin f = f(n - 4'd1); f = f + n; end endfunction assign y = {4'd0, f(4'd3)};",
        None, None, "always @* y = 8'd6;", SKIP),
    "static-result-in-initialiser": (
        "function [3:0] f(input [3:0] n); automatic logic [3:0] o = f; f = n; f = f ^ o;\n"
        "endfunction always_ff @(posedge clk) y <= {4'd0, f(a)};",
        None, None, "always @(posedge clk) y <= {4'd0, a};", SKIP),
    "case-true-reads-items": (
        "logic t; always @* case (1'b1) a[0]: t = 1; default: t = 0; endcase\n"
        "assign y = {7'd0, t};",
        "always @* y = {7'd0, a[0]};", PASS, "always @* y = {7'd0, a[1]};", FAIL),
    "case-true-first-item-constant": (
        "logic t; always @* case (1'b1) 1'b1: t = 1; a[0]: t = b[0]; endcase\n"
        "assign y = {7'd0, t};", None, None, "always @* y = 8'd1;", SKIP),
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
    "modport-expression": (
        "logic [3:0] d; assign y = {4'd0, d}; bus i(); s u(i.p); always_comb i.t = a;\n"
        "assign d = i.t; endmodule\ninterface bus; logic [3:0] t; modport p(input .q(t[3:0]));\n"
        "endinterface\nmodule s(bus.p i);",
        None, None, "always @* y = {4'd0, b};", SKIP),
    "hidden-read-other-bit": (
        "function automatic f(input x); return x ^ b[1]; endfunction\n"
        "assign y = {7'd0, f(b[0])};", None, None, "always @* y = {7'd0, b[0] ^ b[1]};", SKIP),
    "hidden-read-other-word": (
        "logic [3:0] m [2]; assign m[0] = a; assign m[1] = b;\n"
        "function automatic [3:0] f(input [3:0] x); return x ^ m[1]; endfunction\n"
        "assign y = {4'd0, f(m[0])};", None, None, "always @* y = {4'd0, a ^ b};", SKIP),
    "comb-latch-start-value": (
        "logic [3:0] q = 9; always_comb if (en) q = b; assign y = {4'd0, q};",
        "reg [3:0] q = 9; always @* if (en) q = b; always @* y = q;", SKIP,
        "reg [3:0] q = 0; always @* if (en) q = b; always @* y = q;", SKIP),
    "compound-index-effect": (
        "logic [3:0] m [4]; int j; always_comb begin j = 0; m[0] = a; m[1] = b; m[2] = 0; m[3] = 0;\n"
        "m[j++] += 3; y = {j[3:0], m[0]}; end",
        None, None, "always @* begin y = 0; y[3:0] = a + 3; y[7:4] = 2; end", SKIP),
    "increment-index-effect": (
        "logic [3:0] m [4]; int j; always_comb begin j = 0; m[0] = a; m[1] = b; m[2] = 0; m[3] = 0;\n"
        "m[j++]++; y = {j[3:0], m[0]}; end",
        None, None, "always @* begin y = 0; y[3:0] = a + 1; y[7:4] = 2; end", SKIP),
    "case-item-effect": (
        "int j; always_comb begin j = 0; case (a[1:0]) j++: y = 1; j++: y = 2; default: y = 3; endcase\n"
        "y[7:4] = j[3:0]; end", None, None,
        "always @* begin y = a[1:0] == 0 ? 1 : a[1:0] == 1 ? 2 : 3; y[7:4] = 2; end", SKIP),
    "x-to-two-state": (
        "int t; always_comb t = en ? 32'(a) : 'x; assign y = t[7:0];",
        None, None, "always @* y = a;", SKIP),
    "division-to-two-state": (
        "int t; always_comb t = a / b; assign y = t[7:0];",
        None, None, "always @* y = b == 0 ? 255 : a / b;", SKIP),
    "index-to-two-state": (
        "bit t; always_comb t = a[b[2:0]]; assign y = {7'd0, t};",
        None, None, "always @* y = b[2] ? 1 : a[b[1:0]];", SKIP),
    "x-to-two-state-far": (
        "logic [3:0] t; function automatic logic [3:0] f(input logic [3:0] v); return v; endfunction\n"
        "always_comb t = en ? a : 4'bx; bit [3:0] u; always_comb u = f(t); assign y = {4'd0, u};",
        None, None, "always @* y = a;", SKIP),
    "outside-two-state-array": (
        "bit [3:0] m [3]; assign m[0] = a; assign m[1] = b; assign m[2] = 4'd1;\n"
        "assign y = {4'd0, m[a[1:0]]};", None, None,
        "always @* case (a[1:0]) 0: y = a; 1: y = b; 2: y = 1; default: y = 7; endcase", SKIP),
    "meaningful-attribute": (
        "(* init = 4'd5 *) logic [3:0] q; always_ff @(posedge clk) if (en) q <= a;\n"
        "assign y = {4'd0, q};",
        None, None, "reg [3:0] q = 5; always @(posedge clk) if (en) q <= a; always @* y = q;", SKIP),
    # What the checks above must leave alone.
    "modport-renamed": (
        "bus i(); s u(i.p); always_comb i.t = a; assign y = {4'd0, i.r}; endmodule\n"
        "interface bus; logic [3:0] t, r; modport p(input .q(t), output r); endinterface\n"
        "module s(bus.p i); assign i.r = ~i.q;",
        "always @* y = {4'd0, ~a};", PASS, "always @* y = {4'd0, a};", FAIL),
    "hidden-read-covered": (
        "function automatic f(input x); return x ^ b[1]; endfunction\n"
        "always_comb y = {6'd0, b[1], f(b[0])};", "always @* y = {6'd0, b[1], b[0] ^ b[1]};", PASS,
        "always @* y = {6'd0, b[1], b[0]};", FAIL),
    # Correct too, but Icarus calls `f` only when b[0] changes, unlike the netlist.
    "hidden-read-covered-in-an-assign": (
        "function automatic f(input x); return x ^ b[1]; endfunction\n"
        "assign y = {6'd0, b[1], f(b[0])};", None, None, "always @* y = {6'd0, b[1], b[0]};", SKIP),
    "comb-latch-from-zero": (
        "logic [3:0] q = 0; always_comb if (en) q = b; assign y = {4'd0, q};",
        "reg [3:0] q = 0; always @* if (en) q = b; always @* y = q;", PASS,
        "reg [3:0] q = 0; always @* if (en) q = a; always @* y = q;", FAIL),
    "nested-latch": (
        "logic [3:0] q; always_comb if (en) begin if (rst) q = a; else if (a[0]) q[1:0] = b[1:0]; end\n"
        "assign y = {4'd0, q};",
        "reg [3:0] q; always @* if (en) begin if (rst) q = a; else if (a[0]) q[1:0] = b[1:0]; end\n"
        "always @* y = q;", PASS,
        "reg [3:0] q; always @* if (en) begin if (rst) q = a; else if (a[0]) q[1:0] = b[2:1]; end\n"
        "always @* y = q;", FAIL),
    "nested-case-latch": (
        "logic [3:0] q; always_latch case (a[1:0]) 0: case (b[1:0]) 1: q[3:2] = b[3:2]; 2: q = 7;\n"
        "endcase 3: q = b; endcase\nassign y = {4'd0, q};",
        "reg [3:0] q; always @* case (a[1:0]) 0: case (b[1:0]) 1: q[3:2] = b[3:2]; 2: q = 7;\n"
        "endcase 3: q = b; endcase\nalways @* y = q;", PASS,
        "reg [3:0] q; always @* case (a[1:0]) 0: case (b[1:0]) 1: q[3:2] = b[3:2]; 2: q = 6;\n"
        "endcase 3: q = b; endcase\nalways @* y = q;", FAIL),
    "partly-written-latch": (
        "logic [3:0] q; always_latch if (en) q[rst] = a[0]; assign y = {6'd0, q[1:0]};",
        "reg [3:0] q; always @* if (en) q[rst] = a[0]; assign y = {6'd0, q[1:0]};", BOUNDED,
        "reg [3:0] q; always @* if (en) q[rst] = b[0]; assign y = {6'd0, q[1:0]};", FAIL),
    "tool-attributes": (
        "(* ram_style = \"block\", KEEP *) logic [3:0] m [4]; (* ASYNC_REG = \"TRUE\" *) logic [3:0] q;\n"
        "always_ff @(posedge clk) begin if (en) m[a[1:0]] <= b; q <= m[a[3:2]]; end\n"
        "assign y = {4'd0, q};",
        "reg [3:0] m [0:3]; always @(posedge clk) begin if (en) m[a[1:0]] <= b; y <= m[a[3:2]]; end",
        PASS, "reg [3:0] m [0:3];\n"
        "always @(posedge clk) begin if (en) m[a[1:0]] <= a; y <= m[a[3:2]]; end", FAIL),
    "static-local-in-condition": (
        "function f(input [3:0] v); logic t; t = ^v; return t; endfunction\n"
        "assign y = {7'd0, en ? f(a) : f(b)};",
        "always @* y = {7'd0, en ? ^a : ^b};", PASS, "always @* y = {7'd0, en ? ^a : &b};", FAIL),
    "two-state-in-range": (
        "bit [3:0] m [4]; int n; always_comb begin n = 0; for (int i = 0; i < 4; i++) begin\n"
        "m[i] = a ^ 4'(i); n += int'(a[i]); end end\nassign y = {n[3:0], m[b[1:0]]};",
        "always @* begin y = 0; y[7:4] = a[0] + a[1] + a[2] + a[3]; y[3:0] = a ^ b[1:0]; end", PASS,
        "always @* begin y = 0; y[7:4] = a[0] + a[1] + a[2]; y[3:0] = a ^ b[1:0]; end", FAIL),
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
    "x-in-a-condition": (
        "logic t; always_comb begin t = a == 0 ? 1'bx : a[0]; if (t) y = 9; else y = {4'd0, a}; end",
        "always @* if (a[0]) y = 9; else y = {4'd0, a};", PASS,
        "always @* if (a[0] || a == 0) y = 9; else y = {4'd0, a};", FAIL),
    "x-in-a-full-case": (
        "logic [1:0] t; always_comb begin t = a == 0 ? 2'bx : a[1:0];\n"
        "case (t) 0: y = 1; 1: y = 1; 2: y = 1; 3: y = 1; default: y = 2; endcase end",
        "always @* y = a == 0 ? 2 : 1;", BOUNDED, "always @* y = 1;", FAIL),
    "x-in-a-condition-of-a-register": (
        "logic [3:0] q = 0; logic t; assign t = b == 0 ? 1'bx : b[0]; assign y = {4'd0, q};\n"
        "always_ff @(posedge clk) if (t) q <= a;",
        "reg [3:0] q = 0; always @(posedge clk) if (b[0]) q <= a; always @* y = {4'd0, q};", PASS,
        "reg [3:0] q = 0; always @(posedge clk) if (b[0] || b == 0) q <= a; always @* y = {4'd0, q};",
        FAIL),
    "waits-for-preset-signal": (
        "logic [3:0] n = 0; always_ff @(posedge clk) if (en) n <= n + 1;\n"
        "always @* y = {4'd0, n} + 1;", None, None,
        "reg [3:0] n = 0; always @(posedge clk) if (en) n <= n + 1; always @* y = {4'd0, n} + 1;", SKIP),
    "list-of-two-state-signals": (
        "int n; always_ff @(posedge clk) if (en) n <= int'(a); always @(n) y = n[7:0] + 8'd1;",
        None, None, "reg [3:0] n = 0; always @(posedge clk) if (en) n <= a; always @* y = {4'd0, n} + 1;",
        SKIP),
    "waits-for-an-input-too": (
        "logic [3:0] n = 0; always_ff @(posedge clk) if (en) n <= n + 1;\n"
        "always @* y = {4'd0, n} + {4'd0, a};",
        "reg [3:0] n = 0; always @(posedge clk) if (en) n <= n + 1; always @* y = a + {4'd0, n};", PASS,
        "reg [3:0] n = 0; always @(posedge clk) if (en) n <= n + 1; always @* y = b + {4'd0, n};", FAIL),
    "x-through-output-port": (
        "int t; s u(.i(a), .o(t)); assign y = t[7:0]; endmodule\n"
        "module s(input logic [3:0] i, output logic [31:0] o); assign o = i == 0 ? 'x : 32'(i);",
        None, None, "always @* y = a == 0 ? 8'd9 : {4'd0, a};", SKIP),
    "x-through-output-argument": (
        "bit [7:0] t; function automatic void f(input logic [3:0] i, output logic [7:0] o);\n"
        "o = i == 0 ? 'x : 8'(i); endfunction always_comb f(a, t); assign y = t;",
        None, None, "always @* y = a == 0 ? 8'd9 : {4'd0, a};", SKIP),
    "known-through-output-port": (
        "int t; s u(.i(a), .o(t)); assign y = t[7:0]; endmodule\n"
        "module s(input logic [3:0] i, output logic [31:0] o); assign o = 32'(i);",
        "always @* y = {4'd0, a};", PASS, "always @* y = {4'd0, b};", FAIL),
    "local-not-always-set-to-two-state": (
        "always_comb begin automatic logic [7:0] t; if (a != 0) t = 8'(a); y = 8'(int'(t)); end",
        None, None, "always @* y = a == 0 ? 8'd9 : {4'd0, a};", SKIP),
    "result-not-always-set-to-two-state": (
        "function automatic logic [7:0] f(input logic [3:0] i); if (i != 0) f = 8'(i); endfunction\n"
        "int t; always_comb t = int'(f(a)); assign y = t[7:0];",
        None, None, "always @* y = a == 0 ? 8'd9 : {4'd0, a};", SKIP),
    "function-locals-set-after-their-declaration": (
        "function automatic logic [3:0] f(input logic [3:0] i); logic [3:0] v; int n; v = i; n = 0;\n"
        "for (n = 0; n < 4 && !v[3]; n++) v = v << 1; return 4'(n); endfunction assign y = {4'd0, f(a)};",
        "always @* y = a[3] ? 0 : a[2] ? 1 : a[1] ? 2 : a[0] ? 3 : 4;", PASS,
        "always @* y = a[3] ? 0 : a[2] ? 1 : a[1] ? 2 : 3;", FAIL),
    "function-local-read-before-it-is-set": (
        "function automatic logic [7:0] f(input logic [3:0] i); logic [7:0] v; int n;\n"
        "if (i != 0) v = 8'(i); n = int'(v); return 8'(n); endfunction assign y = f(a);",
        None, None, "always @* y = a == 0 ? 8'd9 : {4'd0, a};", SKIP),
    "local-in-loop-to-two-state": (
        "int n; always_comb begin n = 0; for (int i = 0; i < 4; i++) begin automatic logic t;\n"
        "t = a[i]; n += int'(t); end end assign y = n[7:0];",
        "always @* y = {7'd0, a[0]} + a[1] + a[2] + a[3];", PASS,
        "always @* y = {7'd0, a[0]} + a[1] + a[2] + b[3];", FAIL),
    "signed-index-of-clocked-write": (
        "logic [3:0] m [8] = '{default: 0}; logic signed [2:0] i; assign i = b[2:0];\n"
        "always_ff @(posedge clk) if (en) m[i] <= a; assign y = {4'd0, m[a[2:0]]};",
        None, None, UNSIGNED_INDEX, SKIP),
    "unsigned-index-of-clocked-write": (
        "logic [3:0] f [8] = '{default: 0}; logic [2:0] i; assign i = b[2:0];\n"
        "always_ff @(posedge clk) if (en) f[i] <= a; assign y = {4'd0, f[a[2:0]]};",
        UNSIGNED_INDEX, PASS, SIGNED_INDEX % ("", "", "b[3:1]"), FAIL),
    "shift-through-array": (
        "logic [3:0] m [3] = '{default: 0}; always_ff @(posedge clk) begin m[0] <= a;\n"
        "for (int i = 1; i < 3; i++) m[i] <= m[i-1]; end assign y = {4'd0, m[2]};",
        "reg [3:0] m [0:2]; initial begin m[0] = 0; m[1] = 0; m[2] = 0; end always @* y = {4'd0, m[2]};\n"
        "always @(posedge clk) begin m[0] <= a; m[1] <= m[0]; m[2] <= m[1]; end", PASS,
        "reg [3:0] p = 0, q = 0; always @(posedge clk) {q, p} <= {p, a}; always @* y = {4'd0, q};", FAIL),
    "slice-below-bit-0": (
        "logic [7:0] q = 0; always_ff @(posedge clk) if (en) q[b - 2 +: 3] <= a[2:0]; assign y = q;",
        None, None, SLICE_BITS % "&& b >= 2", SKIP),
    "part-select-is-not-a-slice": (
        "logic [3:0] t; assign t = a; function automatic logic f(); return ^t[2:1]; endfunction\n"
        "always @* y = {6'd0, t[2 +: 1], f()};",
        None, None, "always @* y = {6'd0, a[2], a[2] ^ a[1]};", SKIP),
    "byte-enables": (
        "logic [7:0] m [4] = '{default: 0}; assign y = m[b[1:0]];\n"
        "always_ff @(posedge clk) for (int i = 0; i < 2; i++) if (b[2+i]) m[b[1:0]][i*4 +: 4] <= a;",
        BYTE_RAM % ("3:0", "7:4"), PASS, BYTE_RAM % ("7:4", "3:0"), FAIL),
    "state-machine": (
        "typedef enum logic [1:0] {IDLE, RUN, DONE} st_t; st_t s = IDLE, n;\n"
        "always_ff @(posedge clk) if (rst) s <= IDLE; else s <= n;\n"
        "always_comb begin n = s; unique case (s) IDLE: if (en) n = RUN; RUN: if (a == 3) n = DONE;\n"
        "DONE: n = IDLE; default: n = IDLE; endcase end assign y = {6'd0, s};",
        STATES % "3", PASS, STATES % "4", FAIL),
    "round-robin-arbiter-with-break": (
        "logic [3:0] mask = '1, m, g; logic any; assign y = {any, 3'd0, g};\n"
        "always_comb begin m = a & mask; any = |m; if (!any) m = a; g = '0;\n"
        "for (int i = 0; i < 4; i++) if (m[i]) begin g[i] = 1'b1; break; end end\n"
        "always_ff @(posedge clk) if (rst) mask <= '1; else if (|g) mask <= ~((g - 4'd1) | g);",
        ARBITER % "|g", PASS, ARBITER % "en", FAIL),
    "x-choice-compared-with-x": (
        "logic t; logic [1:0] v; assign t = a == 0 ? 1'bx : a[0]; assign y = {7'd0, v === 2'd2};\n"
        "always_comb if (t) v = 1; else v = 2;",
        None, None, "always @* y = a == 0 ? 0 : !a[0];", SKIP),     # 1 for a == 0, in simulation
    "state-machine-with-x-default": (
        "typedef enum logic [1:0] {IDLE, RUN, DONE} st_t; st_t s = IDLE, n;\n"
        "always_ff @(posedge clk) if (rst) s <= IDLE; else s <= n;\n"
        "always_comb case (s) IDLE: n = en ? RUN : IDLE; RUN: n = a == 3 ? DONE : RUN;\n"
        "DONE: n = IDLE; default: n = st_t'('x); endcase assign y = {6'd0, s};",
        STATES.replace("default: s <= 0;", "2: s <= 0; default: s <= 2'bx;") % "3", BOUNDED, STATES % "4", FAIL),
    "fifo-with-flags": (
        "logic [3:0] f [4] = '{default: 0}; logic [2:0] w = 0, r = 0; logic full, empty;\n"
        "assign full = w == {!r[2], r[1:0]}; assign empty = w == r;\n"
        "always_ff @(posedge clk) if (rst) begin w <= 0; r <= 0; end else begin\n"
        "if (en && !full) begin f[w[1:0]] <= a; w <= w + 1; end if (b[0] && !empty) r <= r + 1; end\n"
        "assign y = {2'd0, full, empty, f[r[1:0]]};", FLAGS % "w[2] != r[2]", PASS,
        FLAGS % "w[2] == r[2]", FAIL),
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
RESET_MEM = ("reg [3:0] f [0:3]; integer k; assign y = {4'd0, f[b[1:0]]};\n"
             "always @(posedge clk or posedge rst) if (rst) for (k = 0; k < 4; k = k + 1) f[k] <= 0;\n"
             "else if (en) f[%s] <= %s;")
SCOPED_ARRAY = ("generate if (1) begin : g reg [3:0] f [0:7]; end endgenerate integer k;\n"
                "initial for (k = 0; k < 8; k = k + 1) g.f[k] = 0;\n"
                "wire signed [2:0] i = b[2:0]; assign y = {4'd0, g.f[a[2:0]]};\n"
                "always @(posedge clk) if (en) g.f[%s] <= a;")
SLICE = "reg [7:0] q = 0; assign y = q; always @(posedge clk) if (en) q[%s 3] <= a[2:0];"
BYTES = ("reg [15:0] q = 0; assign y = rst ? q[15:8] : q[7:0];\n"
         "always @(posedge clk) if (en) q[%s] <= {a, b};")
GRID = ("reg [3:0] f [0:3][0:2]; integer i, j;\n"
        "initial for (i = 0; i < 4; i = i + 1) for (j = 0; j < 3; j = j + 1) f[i][j] = 0;\n"
        "assign y = {4'd0, f[b[1:0]][%s]}; always @(posedge clk) if (en) f[a[1:0]][%s] <= b;")
BYTE_WRITE = ("reg [7:0] f [0:7]; integer k; initial for (k = 0; k < 8; k = k + 1) f[k] = 0;\n"
              "assign y = f[a[2:0]]; always @(posedge clk) if (en) f[b[2:0]][%s] <= a;")
WIRES = ("wire [3:0] w [0:3]; genvar i; generate for (i = 0; i < 4; i = i + 1)\n"
         "begin : g assign w[i] = a + i * b; end endgenerate assign y = {4'd0, w[%s]};")
ONE_LINE = ("reg [7:0] r [0:7]; integer k; assign y = r[a[2:0]];\n"
            "always @(posedge clk) if (rst) for (k = 0; k < 8; k = k + 1) r[k] <= 0;"
            " else if (en) r[b[2:0]] <= %s;")
FIFO = ("reg [3:0] m [0:5]; reg [2:0] w = 0, r = 0;\n"
        "always @(posedge clk) begin if (en) begin m[w] <= a; w <= w == 5 ? 0 : w + 1; end\n"
        "if (b[0]) r <= r == 5 ? 0 : r + 1; end\nalways @* y = {4'd0, m[r]%s};")
VHDL_Z = """library ieee; use ieee.std_logic_1164.all;
entity m is port(clk, rst, en: in std_logic; a, b: in std_logic_vector(3 downto 0);
y: out std_logic_vector(7 downto 0)); end;
architecture r of m is begin y(7 downto 4) <= a;
y(3 downto 0) <= b when en = '1' else "ZZZZ"; y(3 downto 0) <= "0000"; end;
"""
LATE_X = ("reg [4:0] n = 0; always @(posedge clk) n <= n + 3'd1;\n"
          "assign y = n == 5'd30 ? %s : {3'd0, n};")
LATE_Q = ("reg [4:0] n = 0; reg [7:0] q = 0; assign y = q;\n"
          "always @(posedge clk) begin n <= n + 1; q <= %s; end")
VIEWS = "`ifdef SYNTHESIS\nalways @* y = a;\n`else\nalways @* y = b;\n`endif"
# Signals that are x where the golden cannot say: a bit, an index, an operand.
SOME_X = ("wire t = b == 0 ? 1'bx : b[0]; wire [1:0] u = b[3:2] == 0 ? 2'bx : b[1:0];\n"
          "wire [3:0] w = {a[3:2], u};\n")
WORDS = ("reg %s m [0:3]; initial begin m[0] = 0; m[1] = 0; m[2] = 0; m[3] = 0; end\n"
         "assign y = m[a[1:0]]; always @(posedge clk) if (en) %s;")
FIVES = ("reg [3:0] m [0:3]; initial begin m[0] = 5; m[1] = 5; m[2] = 5; m[3] = 5; end\n"
         "wire [1:0] u = %s; assign y = m[u];")
X_WRITE = "reg [3:0] q = 0; %s always @(posedge clk) if (en) q[%s] <= a[0]; assign y = q;"
X_WORD = ("reg [3:0] m [0:3]; initial begin m[0] = 0; m[1] = 0; m[2] = 0; m[3] = 0; end\n"
          "%s assign y = m[a[1:0]]; always @(posedge clk) if (en) m[%s] <= a;")
LATCH = "reg [3:0] q = 0; wire t = %s; always @* if (t) q = a; assign y = q;"
SAME_NAME = "wire [3:0] %s = {3'd0, %s}; always @* if (%s < 4'd1) y = 1; else y = 2;"
NO_INDEX = "wire [1:0] t = b == 0 ? 2'bx : b[1:0];"
SMALL_BIT = "!b[2] & a[b[1:0]]"
OTHER = {
    "if-not-of-an-x": (
        SOME_X + "always @* if (!t) y = 1; else y = 2;",
        "always @* if (b != 0 && !b[0]) y = 1; else y = 2;", (PASS, BOUNDED),
        "always @* if (b[0]) y = 2; else y = 1;", FAIL),
    "swapped-branches-of-an-x": (
        SOME_X + "always @* if (t) y = 1; else y = 2;",
        "always @* if (b[0]) y = 1; else y = 2;", PASS,
        SOME_X + "always @* if (!t) y = 2; else y = 1;", (FAIL, SKIP)),
    "part-of-an-ascending-word": (
        WORDS % ("[0:7]", "m[b[1:0]][0:3] <= a"), WORDS % ("[7:0]", "m[b[1:0]][7:4] <= a"), SKIP,
        WORDS % ("[7:0]", "m[b[1:0]][3:0] <= a"), SKIP),
    "part-below-the-low-end-of-a-word": (
        WORDS % ("[8:1]", "m[b[1:0]][b[3:1] +: 2] <= a[1:0]"),
        WORDS % ("[8:1]", "m[b[1:0]][b[3:1] +: 2] <= a[1:0]"), SKIP,
        WORDS % ("[8:1]", "if (b[3:1] != 0) m[b[1:0]][b[3:1] +: 2] <= a[1:0]"), SKIP),
    "whole-ascending-word": (
        WORDS % ("[0:7]", "m[b[1:0]] <= {a, b}"), WORDS % ("[7:0]", "m[b[1:0]] <= {a, b}"), PASS,
        WORDS % ("[7:0]", "m[b[1:0]] <= {b, a}"), FAIL),
    "bit-written-at-an-x-index": (
        X_WRITE % (NO_INDEX, "t"),
        X_WRITE.replace("(en)", "(en && b != 0)") % ("", "b[1:0]"), (PASS, BOUNDED),
        X_WRITE % ("", "b[1:0]"), (FAIL, SKIP)),
    "word-written-at-an-x-index": (
        X_WORD % (NO_INDEX, "t"),
        X_WORD.replace("(en)", "(en && b != 0)") % ("", "b[1:0]"), (PASS, BOUNDED),
        X_WORD % ("", "b[1:0]"), (FAIL, SKIP)),
    "decoder-at-an-x-index": (
        NO_INDEX + " always @* begin y = a; y[t] = en; end",
        "always @* begin y = a; if (b != 0) y[b[1:0]] = en; end", (PASS, BOUNDED),
        "always @* begin y = a; y[b[1:0]] = en; end", FAIL),
    "word-read-at-an-x-address": (
        FIVES % "b[1:0]", "assign y = 5;", PASS, FIVES % "b[3:2] == 0 ? 2'bx : b[1:0]", (FAIL, SKIP)),
    "latch-with-an-x-enable": (
        LATCH % "b[3:2] == 0 ? 1'bx : b[0]", LATCH % "b[3:2] != 0 && b[0]", (PASS, BOUNDED),
        LATCH % "b[0]", FAIL),
    "wire-of-the-same-name-hides-an-x": (
        SAME_NAME % ("w", "a[b[2:0]]", "w"),
        SAME_NAME % ("w", "a[b[2:0]]", "w"), (PASS, BOUNDED),
        SAME_NAME % ("w", SMALL_BIT, "w"), FAIL),
    "wire-of-another-name-hides-an-x": (
        SAME_NAME % ("w", "a[b[2:0]]", "w"),
        SAME_NAME % ("v", "a[b[2:0]]", "v"), (PASS, BOUNDED),
        SAME_NAME % ("v", SMALL_BIT, "v"), FAIL),
    # The front end adds registers of its own here, which nothing reads.
    "bit-written-at-a-counter": (
        "reg [7:0] r = 0; reg [2:0] i = 7; always @(posedge clk) if (rst) i <= 7; else if (en)\n"
        "begin r[i] <= a[0]; i <= i - 1; end assign y = r;",
        "reg [7:0] r = 0; reg [2:0] i = 7; always @(posedge clk) if (rst) i <= 7; else if (en)\n"
        "begin r[i] <= a[0]; i <= i + 7; end assign y = r;", PASS,
        "reg [7:0] r = 0; reg [2:0] i = 7; always @(posedge clk) if (rst) i <= 7; else if (en)\n"
        "begin r[i] <= a[0]; i <= i + 1; end assign y = r;", FAIL),
    # q, n and t are one signal in the golden, so each reads another one's pair.
    "aliases-hide-a-register": (
        "reg [3:0] q = 0; wire [3:0] n, t; always @(posedge clk) q <= b;\n"
        "assign n = q; assign t = n; assign y = {4'd0, t};",
        "reg [3:0] q = 0; wire [3:0] n, t; always @(posedge clk) q <= b;\n"
        "assign n = q | (q & b); assign t = n | (n & b); assign y = {4'd0, t};", PASS,
        "reg [3:0] q = 0; wire [3:0] n, t; always @(posedge clk) q <= a;\n"
        "assign n = q | (q & b); assign t = n | (n & b); assign y = {4'd0, t};", FAIL),
    "alias-of-an-undriven-name": (
        "reg [3:0] q = 0; wire [3:0] n, t; always @(posedge clk) q <= b;\n"
        "assign n = q; assign t = n; assign y = {4'd0, t};",
        "reg [3:0] q = 0; wire [3:0] n, t; always @(posedge clk) q <= b; assign y = {4'd0, q};",
        PASS,
        "reg [3:0] q = 0; wire [3:0] n, t; always @(posedge clk) q <= b;\n"
        "assign t = q & a; assign y = {4'd0, t};", FAIL),
    "register-array-index-too-wide": (
        RESET_MEM % ("a", "b"), None, None, RESET_MEM % ("a[1:0]", "b"), SKIP),
    "register-array-read-too-wide": (
        RESET_MEM.replace("b[1:0]", "b") % ("a[1:0]", "b"), None, None,
        RESET_MEM % ("a[1:0]", "b"), SKIP),
    "register-array-index-fits": (
        RESET_MEM % ("a[1:0]", "b"), RESET_MEM % ("{a[1], a[0]}", "b"), PASS,
        RESET_MEM % ("a[1:0]", "~b"), FAIL),
    "signed-array-index": (
        SIGNED_INDEX % ("wire signed [2:0] i = b[2:0];", "", "i"), None, None, UNSIGNED_INDEX, SKIP),
    "signed-array-index-extended": (
        SIGNED_INDEX % ("wire signed [1:0] i = b[1:0];", "", "i"), None, None,
        SIGNED_INDEX % ("", "", "{b[1], b[1:0]}"), SKIP),
    "signed-array-index-cast": (
        SIGNED_INDEX % ("", "", "$signed(b[2:0])"), None, None, UNSIGNED_INDEX, SKIP),
    "signed-array-index-variable": (
        SIGNED_INDEX % ("reg signed [2:0] i;", "begin i = b[2:0]; if (en)", "i") + " end",
        None, None, UNSIGNED_INDEX, SKIP),
    "signed-array-index-function": (
        SIGNED_INDEX % ("function signed [2:0] g(input [2:0] v); g = v; endfunction", "", "g(b[2:0])"),
        None, None, UNSIGNED_INDEX, SKIP),
    "signed-array-index-arithmetic": (
        SIGNED_INDEX % ("wire signed [2:0] i = b[2:0];", "", "(en ? i : -i) + 3'sd1"), None, None,
        SIGNED_INDEX % ("", "", "b[2:0] + 3'd1"), SKIP),
    "signed-array-index-wide-enough": (
        SIGNED_INDEX % ("wire signed [3:0] i = b;", "", "i"),
        SIGNED_INDEX % ("", "if (!b[3])", "b[2:0]"), PASS, UNSIGNED_INDEX, FAIL),
    "signed-array-index-of-scoped-array": (
        SCOPED_ARRAY % "i", None, None, SCOPED_ARRAY % "b[2:0]", SKIP),
    "unsigned-array-index-of-scoped-array": (
        SCOPED_ARRAY % "b[2:0]", SCOPED_ARRAY % "{b[2], b[1:0]}", PASS, SCOPED_ARRAY % "b[3:1]", FAIL),
    "signed-array-index-from-scope": (
        SIGNED_INDEX % ("generate if (1) begin : g wire signed [2:0] i = b[2:0]; end endgenerate", "",
                        "g.i"), None, None, UNSIGNED_INDEX, SKIP),
    "slice-below-bit-0": (SLICE % "b -:", None, None, SLICE_BITS % "&& b >= 2", SKIP),
    "slice-below-bit-0-by-subtraction": (SLICE % "b - 2 +:", None, None, SLICE_BITS % "&& b >= 2", SKIP),
    "slice-below-bit-0-of-a-word": (
        BYTE_WRITE.replace("<= a", "<= a[2:0]") % "b -: 3", None, None,
        BYTE_WRITE.replace("(en)", "(en && b > 1)").replace("<= a", "<= a[2:0]") % "b -: 3", SKIP),
    "slice-with-signed-base": (
        SLICE % "$signed({1'b0, b}) -:", SLICE_BITS % "&& b >= k", PASS, SLICE_BITS % "&& b >= 2", FAIL),
    "slice-down-in-range": (
        BYTES % "a[0] * 8 + 7 -: 8", BYTES % "{a[0], 3'd0} +: 8", PASS,
        BYTES % "{b[0], 3'd0} +: 8", FAIL),
    "slice-reversed-in-range": (
        BYTES % "15 - a[0] * 8 -: 8", BYTES % "{!a[0], 3'd0} +: 8", PASS,
        BYTES % "{a[0], 3'd0} +: 8", FAIL),
    "slice-in-loop": (
        "reg [7:0] q = 0; integer k; assign y = q; always @(posedge clk) if (en)\n"
        "for (k = 0; k < 2; k = k + 1) if (a[k]) q[7 - k * 4 -: 4] <= b;",
        "reg [7:0] q = 0; assign y = q; always @(posedge clk) if (en) begin\n"
        "if (a[0]) q[7:4] <= b; if (a[1]) q[3:0] <= b; end", PASS,
        "reg [7:0] q = 0; assign y = q; always @(posedge clk) if (en) begin\n"
        "if (a[1]) q[7:4] <= b; if (a[0]) q[3:0] <= b; end", FAIL),
    "inner-index-past-its-end": (GRID % ("0", "a[3:2]"), None, None, GRID % ("0", "a[3:2]"), SKIP),
    "inner-index-read-past-its-end": (GRID % ("a[1:0]", "1"), None, None, GRID % ("a[1:0]", "1"), SKIP),
    "inner-index-in-range": (GRID % ("a[0]", "b[0]"), GRID % ("a[0]", "{1'b0, b[0]}"), PASS,
                             GRID % ("a[0]", "b[1]"), FAIL),
    "write-of-part-of-a-word": (
        BYTE_WRITE % "3:0", BYTE_WRITE % "0 +: 4", PASS, BYTE_WRITE % "7:4", FAIL),
    "array-of-wires": (WIRES % "{rst, en}", WIRES % "rst * 2 + en", PASS, WIRES % "{en, rst}", FAIL),
    "array-of-wires-read-past-its-end": (WIRES % "b", None, None, WIRES % "b[1:0]", SKIP),
    "loop-on-the-line-of-another-access": (
        ONE_LINE % "{a, b}", ONE_LINE % "a * 16 + b", PASS, ONE_LINE % "{b, a}", FAIL),
    "x-in-a-condition": (
        "reg t; always @* begin t = a == 0 ? 1'bx : a[0]; if (t) y = 9; else y = {4'd0, a}; end",
        "always @* if (a[0]) y = 9; else y = {4'd0, a};", PASS,
        "always @* if (a[0] || a == 0) y = 9; else y = {4'd0, a};", FAIL),
    "x-in-a-casex": (CASEX % "a == 0 ? 2'bx : a[1:0]", CASEX % "a == 0 ? 2'd1 : a[1:0]", SKIP,
                     CASEX % "a == 0 ? 2'd3 : a[1:0]", SKIP),
    "casex-with-x-default": (CASEX.replace("y = 3", "y = 8'bx") % "a[1:0]",
                             CASEX.replace("y = 3", "y = 8'bx") % "{a[1], a[0]}", PASS,
                             CASEX.replace("y = 3", "y = 8'bx") % "b[1:0]", FAIL),
    "x-in-a-full-case": (
        "reg [1:0] t; always @* begin t = a == 0 ? 2'bx : a[1:0];\n"
        "case (t) 0: y = 1; 1: y = 1; 2: y = 1; 3: y = 1; default: y = 2; endcase end",
        None, None, "always @* y = 1;", FAIL),
    "fifo-with-flags": (FLAGS % "w[2] != r[2]", FLAGS % "(w[2] ^ r[2])", PASS,
                        FLAGS % "w[2] == r[2]", FAIL),
    "name-without-driver-in-the-golden": (
        "reg [3:0] q = 0; always @(posedge clk) q <= a + b; wire [3:0] n; assign y = {4'd0, q};",
        "reg [3:0] q = 0; always @(posedge clk) q <= a + b; wire [3:0] n; assign n = q;\n"
        "assign y = {4'd0, n};", PASS,
        "reg [3:0] q = 0; always @(posedge clk) q <= a + b; wire [3:0] n; assign n = q & a;\n"
        "assign y = {4'd0, n};", FAIL),
    "constant-logic-driver": (
        "assign y = {7'd0, en};", None, None,
        "reg t; always @(en) t = en; always @(rst) t = rst & 1'b0; assign y = {7'd0, t};", SKIP),
    "divided-clock": (
        "reg d = 0; reg [3:0] t = 0, q = 0; always @(posedge clk) begin d <= ~d; t <= a; end\n"
        "always @(posedge d) q <= t; assign y = {4'd0, q};", None, None,
        "reg d = 0; reg [3:0] t = 0, q = 0; always @(posedge clk) begin d <= ~d; t <= a; end\n"
        "always @(posedge clk) if (!d) q <= t; assign y = {4'd0, q};", SKIP),
    "clock-as-data": (
        "reg [3:0] q = 0; always @(posedge clk) q <= {3'd0, clk}; assign y = {4'd0, q};", None, None,
        "reg [3:0] q = 0; always @(posedge clk) q <= 0; assign y = {4'd0, q};", SKIP),
    "ripple-counter": (
        "reg p = 0, q = 0; always @(posedge clk) p <= ~p; always @(posedge p) q <= ~q;\n"
        "assign y = {6'd0, q, p};",
        "reg p = 0, q = 0; always @(posedge clk) p <= !p; always @(posedge p) q <= !q;\n"
        "assign y = {6'd0, q, p};", PASS,
        "reg p = 0, q = 0; always @(posedge clk) p <= ~p; always @(negedge p) q <= ~q;\n"
        "assign y = {6'd0, q, p};", FAIL),
    "clock-gate": (
        "reg l = 0, q = 0; always @* if (!clk) l = en; wire g = clk & l;\n"
        "always @(posedge g) q <= a[0]; assign y = {7'd0, q};",
        "reg l = 0, q = 0; always @* if (!clk) l = en;\n"
        "always @(posedge clk) if (l) q <= a[0]; assign y = {7'd0, q};", PASS,
        "reg q = 0; always @(posedge clk) if (rst) q <= a[0]; assign y = {7'd0, q};", FAIL),
    "async-load": (
        "reg [3:0] q = 0; always @(posedge clk or posedge rst) if (rst) q <= a; else q <= b;\n"
        "assign y = {4'd0, q};", None, None,
        "reg [3:0] q = 0; reg [3:0] h = 0; always @* if (rst) h = a;\n"
        "always @(posedge clk or posedge rst) if (rst) q <= 0; else q <= b;\n"
        "assign y = {4'd0, rst ? h : q};", SKIP),
    "comparison-with-x": (
        "always @* if (a == 4'b1x01) y = 1; else y = 2;", None, None,
        "always @* if (a == 4'b1001) y = 1; else y = 2;", SKIP),
    "memory-on-two-clocks": (
        "reg [3:0] m [0:3]; always @(posedge clk) if (a[3]) m[a[1:0]] <= b;\n"
        "always @(posedge en) if (b[3]) m[b[1:0]] <= a; assign y = {4'd0, m[a[1:0]]};",
        None, None, "assign y = 0;", SKIP),
    # The candidate alone becomes x, after the steps the base case covers.
    "late-x": (LATE_X % "8'd7", LATE_X % "8'd7", PASS, LATE_X % "8'dx", BOUNDED),
    # The same where the induction closes, so only the proof about x stops it.
    "late-x-in-register": (
        LATE_Q % "b", LATE_Q % "b", PASS, LATE_Q % "n == 20 ? 8'dx : b", BOUNDED),
    "same-late-x": (LATE_X % "8'dx", LATE_X % "8'dx", PASS, LATE_X.replace("3'd1", "3'd2") % "8'dx",
                    FAIL),
    # No value differs from an x of the golden: each side picks its own.
    "division-by-zero": (
        "reg [7:0] q = 0; always @(posedge clk) q <= a / b; assign y = q;",
        "reg [7:0] q = 0; always @(posedge clk) q <= b == 0 ? 8'd9 : a / b; assign y = q;", BOUNDED,
        "reg [7:0] q = 0; always @(posedge clk) q <= b == 1 ? 8'd9 : a / b; assign y = q;", FAIL),
    "early-x": ("assign y = a;", None, None, "assign y = b == 3 ? 8'dx : a;", FAIL),
    "simulation-only-branch": (
        VIEWS, VIEWS, PASS, "always @* y = a;", FAIL),
    "synthesis-only-branch": (VIEWS, None, None, "always @* y = b;", FAIL),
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
    # Yosys may drop these when it sees all modules at once, but the proof does not.
    "loop-over-modules": (
        "wire t, u; s i(t, u); s j(u, t); wire v; s k(v, v); assign y = a; endmodule\n"
        "module s(input i, output o); assign o = ~i;", "assign y = a;", SKIP, "assign y = b;", SKIP),
}


@needs_yosys
@pytest.mark.parametrize("name", OTHER)
def test_verilog_verdicts(tmp_path, name):
    golden, right, right_is, wrong, wrong_is = OTHER[name]
    for kind, body, want in (("right", right, right_is), ("wrong", wrong, wrong_is)):
        if body is not None:
            res = _verdict(tmp_path, _source(golden, "v"), _source(body, "v"), kind)
            assert res.status in (want if isinstance(want, tuple) else (want,)), res.items


@needs_yosys
@pytest.mark.parametrize("name", ["my design.v", "a$b.v"])
def test_array_in_a_file_with_an_odd_name(tmp_path, name):
    """The netlist writes such a name in another way than the parsed text."""
    for index, want in (("b[2:0]", PASS), ("$signed(b[2:0])", SKIP)):
        body = _source(SIGNED_INDEX % ("", "", index), "v")[1]
        work = tmp_path / want
        work.mkdir()
        res = formal_equiv.prove(_sv_manifest(work, ("g " + name, body), ("c " + name, body)))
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
    "signed-type-as-index": (
        "typedef logic signed [2:0] s_t; s_t i; assign i = b[2:0]; reg [3:0] f [0:7]; integer k;\n"
        "initial for (k = 0; k < 8; k = k + 1) f[k] = 0; assign y = f[a[2:0]]; reg s = 1;\n"
        "always @(posedge clk) begin if (en) f[i] <= a; s <= !(en && b[2:0] == 7 && a == 5); end\n"
        "always @* assert (s || f[7] == 5);", SKIP),
    "signed-field-as-index": (
        "typedef struct packed {logic signed [2:0] i; logic u;} p_t; p_t i; assign i = b;\n"
        "reg [3:0] f [0:7]; integer k; initial for (k = 0; k < 8; k = k + 1) f[k] = 0;\n"
        "assign y = f[a[2:0]]; reg s = 1;\n"
        "always @(posedge clk) begin if (en) f[i.i] <= a; s <= !(en && b[3:1] == 7 && a == 5); end\n"
        "always @* assert (s || f[7] == 5);", SKIP),
    "unsigned-type-as-index": (
        "typedef logic [2:0] u_t; u_t i; assign i = b[2:0]; reg [3:0] f [0:7]; integer k;\n"
        "initial for (k = 0; k < 8; k = k + 1) f[k] = 0; assign y = f[a[2:0]]; reg s = 1;\n"
        "always @(posedge clk) begin if (en) f[i] <= a; s <= !(en && b[2:0] == 7 && a == 5); end\n"
        "always @* assert (s || f[7] == 5);", PASS),
    "x-is-not-true": ("wire t; assign t = en ? 1'b1 : 1'bx; assign y = t;\n"
                      "always @* assert (t);", FAIL),
    "register-without-start": ("reg q; always @(posedge clk) q <= q; assign y = q;\n"
                               "always @(posedge clk) assert (q == 1'b0);", FAIL),
    "write-out-of-range": (
        "reg [3:0] mem [0:4]; integer i; initial for (i = 0; i < 5; i = i + 1) mem[i] = 0;\n"
        "always @(posedge clk) if (en) mem[a] <= b; assign y = {4'd0, mem[0]};\n"
        "reg s = 0; always @(posedge clk) if (en && a == 0) s <= 1;\n"
        "always @* assert (s || mem[0] == 0);", PASS),
    "division-by-zero": ("wire [3:0] t = a / b; assign y = t; always @* assert (t <= a || b != 0);", FAIL),
    "division": ("wire [3:0] t = a / b; assign y = t; always @* assert (t <= a || b == 0);", PASS),
    "bit-out-of-range": ("wire t = a[b]; assign y = t; always @* assert (!t || a != 0);", FAIL),
    "bit-in-range": ("wire t = a[b[1:0]]; assign y = t; always @* assert (!t || a != 0);", PASS),
    "word-out-of-range": (
        "reg [3:0] mem [0:4]; integer i; initial for (i = 0; i < 5; i = i + 1) mem[i] = 0;\n"
        "assign y = mem[a]; always @* assert (y == 0);", FAIL),
    "assumed": ("assign y = a; always @* assume (a == b); always @* assert (y == b);", PASS),
    "undriven": ("wire u; assign y = u; always @* assert ((a & b) <= a);", SKIP),
    "misleading-name": ("wire ERROR = a[0]; assign y = ERROR; always @* assert (y[0] == ERROR);", PASS),
    "display": ("assign y = a; always @(posedge clk) $display(\"FAIL! ERROR\");\n"
                "always @* assert (y == a);", PASS),
    "sound": ("wire t; assign t = a[0] & b[0]; assign y = t;\n"
              "always @* assert (t == (a[0] & b[0]));", PASS),
}


@needs_yosys
@pytest.mark.parametrize("name", ASSERTS)
def test_property_verdicts(tmp_path, name):
    _check_assertions(tmp_path, *ASSERTS[name], 0, "v")


SV_ASSERTS = {
    "asserted-before-set": ("logic [3:0] t; always_comb begin assert (t == a); t = a;\n"
                            "y = {4'd0, t}; end", SKIP),
    "assumed-before-set": ("logic [3:0] t; always_comb begin assume (t == b); t = a;\n"
                           "y = {4'd0, t}; end always_comb assert (a == b);", SKIP),
    "asserted-after-set": ("logic [3:0] t; always_comb begin t = a; assert (t == a);\n"
                           "y = {4'd0, t}; end", PASS),
    "asserted-then-set-again": ("logic [3:0] t; always_comb begin t = a; assert (t == a);\n"
                                "t = b; y = {4'd0, t}; end", PASS),
    "asserted-in-loop": ("always_comb begin for (int i = 0; i < 4; i++) begin y[i] = a[i];\n"
                         "y[i + 4] = 0; end for (int j = 0; j < 4; j++) assert (y[j] == a[j]); end",
                         PASS, 4),       # unrolled
    "asserted-wrong": ("logic [3:0] t; always_comb begin t = a; assert (t == b);\n"
                       "y = {4'd0, t}; end", FAIL),
}


@needs_slang
@pytest.mark.parametrize("name", SV_ASSERTS)
def test_systemverilog_property_verdicts(tmp_path, name):
    body, want, *count = SV_ASSERTS[name]
    _check_assertions(tmp_path, body, want, *(count or [0]), "sv")


def _check_assertions(tmp_path, body, want, count, lang):
    src = _source(body, lang)
    man = _sv_manifest(tmp_path, src, ("c_" + src[0], src[1]), properties={
        "enabled": True, "mode": "prove", "single_clock": True, "sides": ["golden"],
        "expect_asserts": count or body.count("assert ("), "modules": [{"name": "m"}]})
    res = properties.check(man)
    assert res.status == want, res.items


# --- races between clocked blocks --------------------------------------------
QR = "reg [3:0] q = 0, r = 0; assign y = {q, r};\n"
CLK = "always @(posedge clk) "
CHILD = ("endmodule\nmodule sub(input c, input [3:0] d, output reg [3:0] o);\n"
         "initial o = 0; always @(posedge c) o = d;")
# body, the register the message must name
KEPT_LOCAL = {      # function or task, how it is used, the right netlist, and Yosys' choice
    "result": ("function f(input a, input b); if (a) f = b; endfunction assign y = f(en, a[0]);",
               "assign y = a[0];", "f"),
    "result-of-a-case": (
        "function [1:0] f(input [1:0] a); case (a) 0: f = 1; 1: f = 2; 2: f = 3; endcase endfunction\n"
        "reg [1:0] q = 0; assign y = q; " + CLK + "q <= f(a[1:0]);",
        "reg [1:0] q = 0; assign y = q; " + CLK + "q <= a[1:0] == 1 ? 2 : a[1:0] == 2 ? 3 : 1;", "f"),
    "local": ("function f(input a, input b); reg t; begin if (a) t = b; f = t; end endfunction\n"
              "assign y = f(en, a[0]);", "assign y = a[0];", "f.t"),
    "local-of-a-task": ("task p(input a, input b, output o); reg t; begin if (a) t = b; o = t; end\n"
                        "endtask always @* p(en, a[0], y[0]); always @* y[7:1] = 0;",
                        "always @* y = a[0];", "p.t"),
}


@needs_yosys
@pytest.mark.parametrize("name", KEPT_LOCAL)
def test_verilog_subroutine_that_uses_its_last_call_is_refused(tmp_path, name):
    body, candidate, variable = KEPT_LOCAL[name]
    for n, pair in enumerate(((body, candidate), (candidate, body), (body, body))):
        res = _verdict(tmp_path, *(_source(b, "v") for b in pair), str(n))
        assert res.status == SKIP and f"left in '{variable}'" in res.items[0][2], res.items


SET_LOCAL = {       # called only sometimes, or set in every way that matters
    "called-if-enabled": (
        "function [7:0] f(input [3:0] a); reg [3:0] t; begin t = a; if (a[0]) t = ~a; f = t; end\n"
        "endfunction always @* begin y = 0; if (en) y = f(a); end",
        "always @* y = !en ? 0 : a[0] ? {4'd0, ~a} : a;"),
    "full-case": (
        "function [7:0] f(input [1:0] a); case (a) 0: f = 5; 1: f = 6; 2: f = 7; 3: f = 9; endcase\n"
        "endfunction assign y = f(a[1:0]);",
        "always @* case (a[1:0]) 0: y = 5; 1: y = 6; 2: y = 7; default: y = 9; endcase"),
    "bit-by-bit": (
        "function [3:0] f(input [3:0] a); integer i; for (i = 0; i < 4; i = i + 1) f[i] = a[3 - i];\n"
        "endfunction reg [3:0] q = 0; assign y = q; " + CLK + "if (en) q <= f(a);",
        "reg [3:0] q = 0; assign y = q; " + CLK + "if (en) q <= {a[0], a[1], a[2], a[3]};"),
}


@needs_yosys
@pytest.mark.parametrize("name", SET_LOCAL)
def test_verilog_subroutine_that_sets_all_it_uses_is_proven(tmp_path, name):
    body, candidate = SET_LOCAL[name]
    assert _verdict(tmp_path, _source(body, "v"), _source(candidate, "v"), "x").status == PASS
    wrong = candidate.replace("a[0]", "a[1]").replace("7;", "8;")
    assert _verdict(tmp_path, _source(body, "v"), _source(wrong, "v"), "y").status == FAIL


@needs_slang
def test_sv_latch_with_no_name_for_its_net_does_not_stop_the_check(tmp_path):
    # The static function shares its result with the latch.
    body = ("function [3:0] fn(input [3:0] x); fn = {x[2:0], x[3]}; endfunction\n"
            "reg [3:0] r = 0, l = 0, q = 0; assign y = {4'd0, q};\n"
            "always @(posedge clk) r <= a; always @* if (!clk) l = fn(r);\n"
            "always @(posedge clk) q <= fn(l);")
    res = _verdict(tmp_path, _source(body, "sv"), _source(body, "sv"), "x")
    assert res.status == SKIP and "fn.x" in res.items[0][2], res.items


RACES = {
    "direct": (QR + CLK + "q = a;\n" + CLK + "r <= q;", "q"),
    "through-an-assign": (QR + "wire [3:0] w = q + 1;\n" + CLK + "q = a;\n" + CLK + "r <= w;", "q"),
    "through-combinational-code": (
        QR + "reg [3:0] w; always @* begin w = 0; if (en) w = q; end\n"
        + CLK + "q = a;\n" + CLK + "r <= w;", "q"),
    "only-as-a-condition": (QR + CLK + "q = a;\n" + CLK + "if (q[0]) r <= b;", "q"),
    "through-a-port": (
        "wire [3:0] q; reg [3:0] r = 0; assign y = {q, r}; sub u(clk, a, q);\n"
        + CLK + "r <= q;\n" + CHILD, "u.o"),
    "memory": (
        "reg [3:0] m [0:3]; reg [3:0] r = 0; assign y = {4'd0, r};\n"
        + CLK + "if (en) m[a[1:0]] = b;\n" + CLK + "r <= m[b[1:0]];", "m"),
    "async-reset": (
        QR + "always @(posedge clk or posedge rst) if (rst) q = 0; else q = a;\n"
        "always @(posedge clk or posedge rst) if (rst) r <= 0; else r <= q;", "q"),
    "gated-clock": (
        QR + "wire g = clk & en;\n" + CLK + "q = a;\nalways @(posedge g) r <= q;", "q"),
    "clock-inverted-twice": (
        QR + "wire n = ~clk, p = ~n;\n" + CLK + "q = a;\nalways @(posedge p) r <= q;", "q"),
    "between-generated-blocks": (
        "genvar g; generate for (g = 0; g < 2; g = g + 1) begin : s reg [3:0] p = 0;\n"
        "if (g == 0) begin : f " + CLK + "p = a; end else begin : n " + CLK + "p = s[g-1].p; end\n"
        "end endgenerate assign y = {s[1].p, s[0].p};", "s[0].p"),
    "in-a-task": (
        QR + "task automatic put; input [3:0] d; q = d; endtask\n"
        + CLK + "put(a);\n" + CLK + "r <= q;", "q"),
    "in-a-concatenation": (
        QR + "reg c = 0;\n" + CLK + "{c, q} = a + b;\n" + CLK + "r <= {4{c}};", "c"),
    "escaped-name": (
        "reg [3:0] \\q[1].x = 0; reg [3:0] r = 0; assign y = {4'd0, r};\n"
        + CLK + "\\q[1].x = a;\n" + CLK + "r <= \\q[1].x ;", "q[1].x"),
    "kept-value-of-a-shared-variable": (
        QR + "reg [3:0] t = 0;\n" + CLK + "begin if (en) t = a; q <= t; end\n"
        + CLK + "begin if (rst) t = b; r <= t; end", "t"),
    "output-of-a-task": (
        QR + "task automatic cp; input [3:0] x; output [3:0] z; z = x; endtask\n"
        + CLK + "cp(a, q);\n" + CLK + "r <= q;", "q"),
    "output-of-a-function": (
        QR + "function automatic [0:0] f; input [3:0] x; output [3:0] z; begin z = x; f = 0; end\n"
        "endfunction reg d; " + CLK + "d = f(a, q);\n" + CLK + "r <= q;", "q"),
    "bits-of-one-vector": (
        "reg [4:3] s = 0; assign y = {6'd0, s};\n" + CLK + "s[3] = en;\n"
        + CLK + "s[4] <= s[3];", "s"),
    "name-with-an-apostrophe": (
        "reg [3:0] \\q' = 0; reg [3:0] r = 0; assign y = {4'd0, r};\n"
        + CLK + "\\q' = a;\n" + CLK + "r <= \\q' ;", "q'"),
    "written-by-one-iteration": (
        "reg [3:0] o = 0; assign y = {4'd0, o}; genvar g; generate\n"
        "for (g = 2; g < 6; g = g + 2) begin : s reg [3:0] p = 0;\n"
        "if (g == 2) begin : f " + CLK + "p = a; end\n"
        "else begin : n " + CLK + "begin p = b; o <= s[2].p; end end end endgenerate", "s[2].p"),
    # The reset may come at the reader's edge.
    "reset-at-the-other-edge": (
        QR + "always @(posedge clk or posedge rst) if (rst) q = 0; else q = a;\n"
        "always @(negedge clk) r <= q;", "q"),
    "read-during-the-reset": (
        QR + CLK + "q = a;\nalways @(negedge clk or posedge rst) if (rst) r <= q; else r <= b;",
        "q"),
    "gate-of-a-clock": (
        "reg e = 0; reg [3:0] r = 0; assign y = {4'd0, r}; wire g = clk & e;\n"
        + CLK + "e = en;\nalways @(posedge g) r <= a;", "e"),
    "gate-in-combinational-code": (
        "reg e = 0, g; reg [3:0] r = 0; assign y = {4'd0, r}; always @* if (e) g = clk; else g = 0;\n"
        + CLK + "e = en;\nalways @(posedge g) r <= a;", "e"),
    "in-a-function-with-a-local-of-that-name": (
        "generate if (1) begin : k reg [3:0] q = 0; end endgenerate reg [3:0] r = 0; reg d;\n"
        "assign y = {4'd0, r}; function f; input [3:0] q; begin k.q = q; f = 0; end endfunction\n"
        + CLK + "d = f(a);\n" + CLK + "r <= k.q;", "k.q"),
    "latch-that-opens-at-that-edge": (
        "reg [3:0] p = 0, l = 0, r = 0; assign y = {4'd0, r};\nalways @(negedge clk) p <= a;\n"
        "always @* if (clk) l = p;\n" + CLK + "r <= l;", "l"),
    "escaped-names-that-differ-in-an-index": (
        "reg [3:0] \\q[0] = 0; reg [3:0] \\q[1] = 0; assign y = {\\q[0] , \\q[1] };\n"
        + CLK + "\\q[0] = a;\n" + CLK + "\\q[1] <= \\q[0] ;", "q[0]"),
    **{f"two-blocks-write-one-memory-{how}": (
        "reg [3:0] m [0:3]; integer i; initial for (i = 0; i < 4; i = i + 1) m[i] = 0;\n"
        "assign y = {4'd0, m[a[3:2]]};\n" + CLK + f"if (a[2]) m[b[1:0]] {op} a;\n"
        + CLK + f"if (en) m[a[1:0]] {op} b;", "m") for how, op in (("blocking", "="), ("nonblocking", "<="))},
    "bits-of-the-same-name": (
        "reg [3:0] s = 0; reg [3:0] r = 0; assign y = {4'd0, r};\n" + CLK + "s[3:1] = s[2:0];\n"
        + CLK + "s[0] <= en;\n" + CLK + "r <= s;", "s"),
    "words-of-the-same-name": (
        "reg [3:0] m [0:3]; reg [3:0] r = 0; integer i; initial for (i = 0; i < 4; i = i + 1)\n"
        "m[i] = i; assign y = {4'd0, r};\n" + CLK + "m[b[1:0]] = m[a[1:0]];\n"
        + CLK + "r <= m[b[1:0]];", "m"),
    "variable-of-a-named-block": (
        "reg [3:0] r = 0; assign y = {4'd0, r};\n" + CLK + "begin : k reg [3:0] t; t = a; end\n"
        + CLK + "r <= k.t;", "k.t"),
    "clock-that-a-block-sets-twice": (
        "reg [3:0] r = 0; assign y = {4'd0, r}; reg g;\n"
        "always @* begin g = 0; if (en) g = clk; end\nalways @(posedge g) r <= a;", "g"),
    "register-that-a-block-sets-twice-as-a-clock": (
        "reg [3:0] r = 0; assign y = {4'd0, r}; reg t = 0;\n"
        + CLK + "begin t <= 0; if (en) t <= 1; end\nalways @(posedge t) r <= a;", "t"),
}
GATED = "reg e = 0, f = 0; reg [3:0] r = 0; assign y = {4'd0, r}; wire g = %s;\n"
ON_G = "\nalways @(posedge g) r <= a;"
# Clocks for which netlist and simulation may see different edges.
UNSAFE_CLOCKS = {
    "enable-set-at-the-rising-edge": GATED % "clk & e" + CLK + "e <= en;" + ON_G,
    "enable-from-another-clock": GATED % "b[0] & e" + CLK + "e <= en;" + ON_G,
    "two-registers": GATED % "e & f" + CLK + "e = a[0];\n" + CLK + "f <= b[0];" + ON_G,
    "reset-from-two-clocks": (
        "reg d = 0, u = 0, v = 0; reg [3:0] r = 0; assign y = {4'd0, r}; wire g = u & ~v;\n"
        + CLK + "begin d <= ~d; if (!d) u <= en; end\nalways @(posedge d) v <= en;\n"
        "always @(negedge clk or posedge g) if (g) r <= 1; else r <= a & r;"),
    "reset-from-a-register-that-another-one-resets": (
        "reg s = 0, u = 0; reg [3:0] r = 0; assign y = {4'd0, r};\n" + CLK + "s <= en;\n"
        "always @(posedge clk or posedge s) if (s) u <= 0; else u <= 1;\n"
        "always @(negedge clk or posedge u) if (u) r <= 1; else r <= a & r;"),
    "reset-from-a-register-with-another-reset": (
        "reg s = 0, u = 1, v = 1; reg [3:0] r = 0; assign y = {4'd0, r}; wire g = u & ~v;\n"
        + CLK + "begin s <= en; v <= ~en; end\n"
        "always @(posedge clk or posedge s) if (s) u <= 0; else u <= 1;\n"
        "always @(negedge clk or posedge g) if (g) r <= 1; else r <= a & r;"),
    "latch-open-at-the-rising-edge": (
        GATED % "clk & e" + "always @* if (clk) e = f;\nalways @(negedge clk) f <= en;" + ON_G),
    # These two may be right, which this check does not try to find out.
    "divided-clock-and-a-test-clock": GATED % "en ? clk : e" + CLK + "e = ~e;" + ON_G,
    "divider-with-a-bypass": (
        "reg [3:0] c = 0, r = 0; assign y = {4'd0, r}; wire g = en ? clk : c[b[1:0]];\n"
        + CLK + "c = c + 1;" + ON_G),
}
DIV = "reg d = 0, t = 0; reg [3:0] p = 0, r = 0; assign y = {4'd0, r};\n"
ON_CLK_RST = "always @(posedge clk or posedge rst) if (rst) "
# A divided clock with a reset or its own source in the data: (common part, golden,
# another design). The two simulate differently; the netlists are the same.
MIXED_RESETS = {
    "reset-of-the-data-only": (
        DIV + CLK + "d <= ~d;\nalways @(negedge clk or posedge rst) if (rst) p <= 0; else p <= a;",
        "always @(negedge d) r <= p;", CLK + "if (d) r <= p;"),
    "reset-of-the-data-of-a-memory": (
        "reg d = 0; reg [3:0] p = 0; reg [3:0] mem [0:3]; assign y = {4'd0, mem[b[1:0]]};\n"
        "integer i; initial for (i = 0; i < 4; i = i + 1) mem[i] = 0;\n" + CLK + "d <= ~d;\n"
        "always @(negedge clk or posedge rst) if (rst) p <= 0; else p <= a;",
        "always @(negedge d) mem[a[1:0]] <= p;", CLK + "if (d) mem[a[1:0]] <= p;"),
    "reset-that-makes-the-clock-edge": (
        DIV + ON_CLK_RST + "d <= 0; else d <= 1;\nalways @(negedge clk) p <= a;",
        "always @(negedge d) r <= p;", "always @(posedge rst) if (d) r <= p;"),
    "reset-as-data": (
        DIV + ON_CLK_RST + "d <= 0; else d <= ~d;",
        "always @(negedge d) r <= {3'd0, rst};", "always @(negedge d) r <= 0;"),
    "shared-reset-from-a-register": (
        DIV + "reg s = 1;\n" + CLK + "begin s <= rst; t <= ~t; end\nalways @(posedge t) d <= ~d;\n"
        "always @(negedge t or posedge s) if (s) p <= 0; else p <= a;",
        "always @(posedge d or posedge s) if (s) r <= 0; else r <= ~p;",
        "always @(posedge clk or posedge s) if (s) r <= 0; else if (!t && !d) r <= ~p;"),
    "reset-in-a-ripple-chain": (
        DIV + "reg h = 0, e = 1;\n" + CLK + "h <= ~h;\nalways @(posedge h) t <= ~t;\n"
        "always @(posedge t) d <= ~d;\n"
        "always @(negedge d or posedge rst) if (rst) e <= 0; else e <= 1;\n"
        "always @(negedge e) p <= a;",
        "always @(posedge d) r <= p;", CLK + "if (!h && !t && !d) r <= p;"),
    "original-clock-as-data": (
        DIV + CLK + "d <= ~d;",
        "always @(negedge d) r <= {3'd0, clk};", "always @(negedge d) r <= 0;"),
    "original-clock-of-a-gate-as-data": (
        DIV + "always @(negedge clk) t <= en;\nwire g = clk & t;\nalways @(posedge g) d <= ~d;",
        "always @(posedge d) r <= {3'd0, clk};", "always @(posedge d) r <= 0;"),
}
ON_D = "\nalways @(posedge d%s) %sr <= r + a;"
# Ordinary designs with such a clock, and the end of a wrong translation.
ONE_RESET = {
    "none": (DIV + CLK + "d <= ~d;", ON_D % ("", "")),
    "synchronous": (DIV + CLK + "if (rst) d <= 0; else d <= ~d;",
                    ON_D % ("", "if (rst) r <= 0; else ")),
    "for-all": (DIV + ON_CLK_RST + "d <= 0; else d <= ~d;",
                ON_D % (" or posedge rst", "if (rst) r <= 0; else ")),
    "for-all-active-low": (
        DIV + "always @(posedge clk or negedge rst) if (!rst) d <= 0; else d <= ~d;",
        ON_D % (" or negedge rst", "if (!rst) r <= 0; else ")),
    "for-all-once-inverted": (
        DIV + "wire n = ~rst;\n" + ON_CLK_RST + "d <= 0; else d <= ~d;",
        ON_D % (" or negedge n", "if (!n) r <= 0; else ")),
    "for-the-register-only": (DIV + CLK + "d <= ~d;",
                              ON_D % (" or posedge rst", "if (rst) r <= 0; else ")),
    "for-a-register-elsewhere": (
        DIV + CLK + "d <= ~d;\n" + ON_CLK_RST + "p <= 0; else p <= r;", ON_D % ("", "")),
    "for-a-ripple-counter": (
        DIV + ON_CLK_RST + "t <= 0; else t <= ~t;\n"
        "always @(posedge t or posedge rst) if (rst) d <= 0; else d <= ~d;",
        ON_D % (" or posedge rst", "if (rst) r <= 0; else ")),
}
# No other block reads the value at that edge.
NO_RACES = {
    "temporary": ("reg [3:0] t, r = 0; assign y = {4'd0, r};\n"
                  + CLK + "begin t = a; if (en) t = t + b; r <= t; end"),
    "read-by-its-own-block": QR + CLK + "begin r <= q; q = q + 1; end",
    "only-an-output": QR + CLK + "q = a;\n" + CLK + "r <= b;",
    "opposite-edge": QR + CLK + "q = a;\nalways @(negedge clk) r <= q;",
    "edge-of-the-inverted-clock": (
        QR + "wire n = ~clk;\n" + CLK + "q = a;\nalways @(posedge n) r <= q;"),
    "non-blocking": QR + CLK + "q <= a;\n" + CLK + "r <= q;",
    "neighbouring-bits": (
        QR + "wire [7:0] w = {q, b};\n" + CLK + "q = a;\n" + CLK + "r <= w[3:0];"),
    "same-name-in-a-child": (
        "wire [3:0] s; reg [3:0] o = 0, r = 0; assign y = {r, s}; sub u(clk, a, s);\n"
        + CLK + "o <= b;\n" + CLK + "r <= o;\n" + CHILD),
    "opposite-edge-and-one-reset": (
        QR + "always @(posedge clk or negedge rst) if (!rst) q = 0; else q = a;\n"
        "always @(negedge clk or negedge rst) if (rst == 1'b0) r <= 0; else r <= q;"),
    "opposite-edge-and-reset-of-the-reader": (
        QR + CLK + "q = a;\nalways @(negedge clk or negedge rst) if (~rst) r <= 0; else r <= q;"),
    "opposite-edge-and-synchronous-reset": (
        QR + "always @(posedge clk or posedge rst) if (rst) q = 0; else q = a;\n"
        "always @(negedge clk) if (rst) r <= 0; else r <= q;"),
    "variable-of-a-function": (
        "reg [3:0] cnt = 0, r = 0; assign y = {cnt, r}; function automatic [3:0] step;\n"
        "input [3:0] cnt; begin if (cnt == 9) cnt = 15; step = cnt + 1; end endfunction\n"
        + CLK + "cnt <= step(cnt);\n" + CLK + "r <= cnt;"),
    "input-of-a-task": (
        QR + "task automatic cp; input [3:0] x; output [3:0] z; z = x; endtask\n"
        + CLK + "q <= a;\n" + CLK + "cp(q, r);"),
    "gate-of-a-clock-set-while-it-is-low": (
        "reg e = 0; reg [3:0] r = 0; assign y = {4'd0, r}; wire g = clk & e;\n"
        "always @(negedge clk) e = en;\nalways @(posedge g) r <= a;"),
    "clock-gate-with-a-latch": (
        "reg q = 0, e = 0; reg [3:0] r = 0; assign y = {4'd0, r}; wire g = clk & e;\n"
        "always @* if (!clk) e = q;\n" + CLK + "q = en;\nalways @(posedge g) r <= a;"),
    "gate-of-a-clock-set-at-its-falling-edge": (
        GATED % "clk & e" + "always @(negedge clk) e <= en;" + ON_G),
    "gate-of-the-inverted-clock": GATED % "clk | e" + CLK + "e <= en;" + ON_G,
    "divided-clock": GATED % "e" + CLK + "e <= ~e;" + ON_G,
    "latch-that-closes-at-that-edge": (
        "reg [3:0] p = 0, l = 0, r = 0; assign y = {4'd0, r};\n" + CLK + "p <= a;\n"
        "always @* if (!clk) l = p;\n" + CLK + "r <= l;"),
    "reset-after-the-read": (
        QR + "always @(posedge clk or posedge rst) if (rst) q = 0; else q = a;\n"
        "always @(negedge clk) begin r <= q; if (rst) r <= 0; end"),
    "register-that-its-block-displays": (
        "reg [3:0] r = 0; assign y = {4'd0, r};\n" + CLK
        + "begin r <= r + b; if (en && r[0]) $display(\"%d\", r); end"),
    "register-whose-size-is-asked": (
        "reg [3:0] q = 0, r = 0; assign y = {q, r};\n" + CLK + "r <= a + $bits(r);\n" + CLK
        + "q <= r;"),
    "reset-in-a-casez": (
        QR + "always @(posedge clk or posedge rst) if (rst) q = 0; else q = a;\n"
        "always @(negedge clk) casez ({rst, en}) 2'b1?: r <= 0; 2'b01: r <= b; default: r <= q;\n"
        "endcase"),
    "temporary-in-a-generate-loop": (
        "reg [3:0] o = 0; assign y = {4'd0, o}; genvar g; generate for (g = 0; g < 4; g = g + 1)\n"
        "begin : k reg t = 0; " + CLK + "begin if (en) t = a[g] ^ b[g]; o[g] <= t; end end\n"
        "endgenerate"),
    # The time for it once doubled with every bit.
    "carry-chain": (
        "reg [23:0] p = 0, s = 0; wire [24:0] c; assign c[0] = 0; reg [3:0] q = 0, r = 0, t = 0;\n"
        "assign y = {t, r}; genvar i; generate for (i = 0; i < 24; i = i + 1) begin : k\n"
        "assign c[i+1] = (p[i] & s[i]) | (p[i] & c[i]) | (s[i] & c[i]); end endgenerate\n"
        "always @(posedge clk or posedge rst) if (rst) q = 0; else q = a;\n"
        + CLK + "begin p <= {p, a}; s <= {s, b}; end\n"
        "always @(negedge clk) begin t <= {4{c[24]}}; if (rst) r <= 0; else r <= q; end"),
}
# The proof of this one does not close.
NOT_PASS = {("clock-gate-with-a-latch", "sv"): BOUNDED}
BOTH = [pytest.param("v", marks=needs_yosys), pytest.param("sv", marks=needs_slang)]


@pytest.mark.parametrize("lang", BOTH)
@pytest.mark.parametrize("name", RACES)
def test_race_between_clocked_blocks_is_refused(tmp_path, name, lang):
    body, register = RACES[name]
    res = _verdict(tmp_path, _source(body, lang), _source(body, lang), name)
    assert res.status == SKIP and f"'{register}'" in str(res.items), res.items


@pytest.mark.parametrize("lang", BOTH)
@pytest.mark.parametrize("name", NO_RACES)
def test_blocking_assignment_without_a_race_is_proven(tmp_path, name, lang):
    body = NO_RACES[name]
    res = _verdict(tmp_path, _source(body, lang), _source(body, lang), name)
    assert res.status == NOT_PASS.get((name, lang), PASS), res.items


@pytest.mark.parametrize("lang", BOTH)
@pytest.mark.parametrize("name", UNSAFE_CLOCKS)
def test_clock_made_by_logic_is_refused(tmp_path, name, lang):
    src = _source(UNSAFE_CLOCKS[name], lang)
    res = _verdict(tmp_path, src, src, name)
    assert res.status == SKIP and "is made by logic from" in str(res.items), res.items


@pytest.mark.parametrize("lang", BOTH)
@pytest.mark.parametrize("name", MIXED_RESETS)
def test_divided_clock_with_another_reset_is_refused(tmp_path, name, lang):
    common, golden, other = MIXED_RESETS[name]
    src = _source(f"{common}\n{golden}", lang)
    for n, end in enumerate((golden, other)):
        res = _verdict(tmp_path, src, _source(f"{common}\n{end}", lang), f"{name}{n}")
        assert res.status == SKIP, res.items
        assert any(why in str(res.items) for why in (
            "can change what it samples", "simulation samples the new value")), res.items


@pytest.mark.parametrize("lang", BOTH)
@pytest.mark.parametrize("name", ONE_RESET)
def test_divided_clock_with_one_reset_is_compared(tmp_path, name, lang):
    common, end = ONE_RESET[name]
    src = _source(common + end, lang)
    assert _verdict(tmp_path, src, src, "right").status == PASS
    wrong = _source(common + end.replace("r + a", "r - a"), lang)
    assert _verdict(tmp_path, src, wrong, "wrong").status == FAIL


@needs_yosys
@needs_ghdl
def test_gated_clock_in_vhdl_is_not_an_enable(tmp_path):
    """Simulation gates the edge with the value that `e` had before it."""
    vhdl = ("library ieee; use ieee.std_logic_1164.all;\nentity m is port(clk, rst, en: in std_logic;"
            " a, b: in std_logic_vector(3 downto 0);\ny: out std_logic_vector(7 downto 0)); end;\n"
            "architecture r of m is signal e, g: std_logic := '0';\n"
            "signal q: std_logic_vector(3 downto 0) := x\"0\"; begin y <= x\"0\" & q; g <= clk and e;\n"
            "process(clk) begin if rising_edge(clk) then e <= en; end if; end process;\n"
            "process(g) begin if rising_edge(g) then q <= a; end if; end process; end;\n")
    enabled = _source("reg [3:0] r = 0; assign y = {4'd0, r}; " + CLK + "if (en) r <= a;", "v")
    assert _verdict(tmp_path, ("m.vhd", vhdl), enabled, "vhdl").status == SKIP


@needs_yosys
@needs_ghdl
def test_divided_clock_with_one_reset_in_vhdl_is_compared(tmp_path):
    vhdl = ("library ieee; use ieee.std_logic_1164.all; use ieee.numeric_std.all;\n"
            "entity m is port(clk, rst, en: in std_logic; a, b: in std_logic_vector(3 downto 0);\n"
            "y: out std_logic_vector(7 downto 0)); end;\narchitecture r of m is\n"
            "signal d: std_logic := '0'; signal q: unsigned(3 downto 0) := x\"0\";\n"
            "begin y <= x\"0\" & std_logic_vector(q);\n"
            "process(clk, rst) begin if rst = '1' then d <= '0';\n"
            "elsif rising_edge(clk) then d <= not d; end if; end process;\n"
            "process(d, rst) begin if rst = '1' then q <= x\"0\";\n"
            "elsif rising_edge(d) then q <= q + unsigned(a); end if; end process; end;\n")
    common, end = ONE_RESET["for-all"]
    for n, (text, verdict) in enumerate(((end, PASS), (end.replace("r + a", "r - a"), FAIL))):
        res = _verdict(tmp_path, ("m.vhd", vhdl), _source(common + text, "v"), f"vhdl{n}")
        assert res.status == verdict, res.items


def test_deep_design_is_read():
    """An `else if` chain is as deep in the parsed text as it is long."""
    depth = 5000
    lines = ["AST_MODULE <m.v:1.1-9.9> [0x0]", *(
        "  " * (1 + at) + "AST_BLOCK <m.v:1.1-1.2> [0x0]" for at in range(depth)),
        "  " * (1 + depth) + "AST_ALWAYS <m.v:7.1-7.2> [0x0]"]
    assert [b[0] for b in races._Text("\n".join(lines)).blocks()] == ["m.v:7.1-7.2"]


@pytest.mark.parametrize("lang", BOTH)
def test_shared_loop_counter_is_no_race(tmp_path, lang):
    """Each block sets it first. Yosys may still see several drivers on it."""
    loops = "".join(CLK + f"if ({c}) for (i = 0; i < 4; i = i + 1) {to}\n" for c, to in
                    (("en", "q[i] <= a[i];"), ("rst", "r[i] <= q[3 - i];")))
    src = _source(QR + "integer i;\n" + loops, lang)
    assert "same clock edge" not in str(_verdict(tmp_path, src, src, "loops").items)


@needs_yosys
def test_design_that_yosys_cannot_build_is_no_failure(tmp_path):
    src = _source("reg [3:0] q = 0; always @(posedge clk) q = a; sub u(clk, a, 4'd3);\n"
                  "assign y = q;\n" + CHILD, "v")
    assert _verdict(tmp_path, src, src, "constant").status == SKIP


@needs_slang
def test_static_variable_of_a_task_is_no_race(tmp_path):
    golden = _source("logic [3:0] t = 0; task f(input e, input [3:0] x, output [3:0] o);\n"
                     "if (e) o = x; endtask initial y = 0;\n"
                     "always @(posedge clk) begin f(en, a, t); y <= {4'd0, t}; end", "sv")
    wrong = _source("initial y = 0; always @(posedge clk) y <= en ? {4'd0, a} : 8'h03;", "v")
    assert _verdict(tmp_path, golden, wrong, "wrong").status == FAIL


@needs_yosys
def test_race_only_in_the_candidate_is_refused(tmp_path):
    golden, bad = (_source(QR + CLK + f"q {op} a;\n" + CLK + "r <= q;", "v") for op in ("<=", "="))
    assert _verdict(tmp_path, golden, bad, "race").status == SKIP


# --- the same race in VHDL, and reads into an instance ------------------------
SHARED = ("library ieee; use ieee.std_logic_1164.all;\n"
          "entity m is port(clk: in std_logic; a: in std_logic_vector(3 downto 0);\n"
          "  y: out std_logic_vector(3 downto 0)); end;\n"
          "architecture r of m is\n"
          "  shared variable q: std_logic_vector(3 downto 0) := \"0000\"; %s\nbegin\n%s\nend;\n")
PUT = ("procedure put(x: in std_logic_vector(3 downto 0)) is begin q := x; end procedure;\n"
       "attribute ram_style: string; attribute ram_style of q: variable is \"block\";")


def _process(body, edge="rising"):
    return f"process(clk) begin if {edge}_edge(clk) then {body} end if; end process;\n"


SHARED_RACES = {
    "direct": ("", _process("q := a;") + _process("y <= q;")),
    "through-an-alias": ("alias w: std_logic_vector(3 downto 0) is q;",
                         _process("w := a;") + _process("y <= q;")),
    "in-a-procedure": (PUT, _process("put(a);") + _process("y <= q;")),
    "read-by-a-concurrent-statement": ("", _process("q := a;") + "y <= q;"),
    "both-edges-in-one-process": (
        "", "process(clk) begin if rising_edge(clk) then q := a; elsif falling_edge(clk) then\n"
        "q := not a; end if; end process;\n" + _process("y <= q;", "falling")),
    "generated-processes": (
        "", "g: for i in 0 to 3 generate " + _process("y(i) <= q(3 - i); q(i) := a(i);")
        + "end generate;"),
    "clocks-in-two-records": (
        "type ck is record c: std_logic; end record; signal k1, k2: ck;",
        "k1.c <= clk; k2.c <= not clk;\n"
        "process(k1) begin if rising_edge(k1.c) then q := a; end if; end process;\n"
        "process(k2) begin if falling_edge(k2.c) then y <= q; end if; end process;"),
}
SHARED_FINE = {
    "one-process": (PUT, _process("y <= q; put(a);")),
    "opposite-edges": ("", _process("q := a;") + _process("y <= q;", "falling")),
    "never-set": ("", _process("y(1 downto 0) <= q(1 downto 0);")
                  + _process("y(3 downto 2) <= q(3 downto 2);")),
}


def _read_vhdl(tmp_path, body):
    (tmp_path / "m.vhd").write_text(SHARED % body, encoding="utf-8")
    return languages.get("vhdl").yosys_read(tmp_path, "m", ["m.vhd"], std="93", workdir=tmp_path)


@needs_ghdl
@needs_yosys
@pytest.mark.parametrize("name", SHARED_RACES)
def test_race_on_a_shared_variable_is_refused(tmp_path, name):
    with pytest.raises(ToolMissing, match="one meaning for 'q'"):
        _read_vhdl(tmp_path, SHARED_RACES[name])


@needs_ghdl
@needs_yosys
@pytest.mark.parametrize("name", SHARED_FINE)
def test_shared_variable_without_a_race_is_read(tmp_path, name):
    assert _read_vhdl(tmp_path, SHARED_FINE[name])


@needs_yosys
@pytest.mark.parametrize("use", ("y <= u.o;", "begin y <= q; if (en) u.o <= 0; end"))
def test_verilog_name_into_an_instance_is_refused(tmp_path, use):
    """Yosys makes an undriven wire of it, so a right translation got FAIL."""
    child = CHILD.replace("o = d", "o <= d")
    body = "wire [3:0] q; sub u(clk, a, q); initial y = 0;\n" + CLK
    res = _verdict(tmp_path, _source(body + use + "\n" + child, "v"),
                   _source(body + "y <= q;\n" + child, "v"), "inside")
    assert res.status == SKIP and "looks for 'u.o'" in str(res.items), res.items


@needs_yosys
def test_verilog_name_into_a_generate_block_is_proven(tmp_path):
    golden, right, wrong = (_source(
        "generate if (1) begin : g wire [3:0] z = a + 1; end endgenerate\n"
        f"initial y = 0; always @(posedge clk) y <= {of};", "v")
        for of in ("g.z", "(a + 4'd1) & 4'd15", "a"))
    assert _verdict(tmp_path, golden, right, "right").status == PASS
    assert _verdict(tmp_path, golden, wrong, "wrong").status == FAIL


@needs_yosys
@pytest.mark.parametrize(("body", "want"), (
    ("reg [3:0] q = 0; assign y = q; always @(posedge clk) q = a & 3;\n"
     "always @* assert (q < 8);", PASS),
    ("reg [3:0] q = 0; assign y = q; always @(posedge clk) q = a & 3;\n"
     "always @(posedge clk) if (en) assert (q < 8);", SKIP),
    ("struct packed {logic [3:0] p;} s; reg [3:0] r = 0; assign y = r;\ninitial s = 0;\n"
     "always @(posedge clk) s.p = a; always @(posedge clk) r <= s.p;\n"
     "always @* assert (r < 16);", SKIP),
), ids=("not-clocked", "clocked", "struct"))
def test_races_where_properties_are_proven(tmp_path, body, want):
    name, text = _source(body, "v")
    (tmp_path / name).write_text(text, encoding="utf-8")
    side = {"language": "verilog", "top": "m", "sources": [name]}
    (tmp_path / "m.yml").write_text(yaml.safe_dump({
        "golden": side, "candidate": side, "properties": {
            "enabled": True, "mode": "prove", "single_clock": True, "sides": ["golden"],
            "expect_asserts": 1, "modules": [{"name": "m"}]}}), encoding="utf-8")
    res = properties.check(str(tmp_path / "m.yml"))
    assert res.status == want and (want == PASS or "one meaning" in str(res.items)), res.items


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
    """A design that is both Verilog and SystemVerilog, and a rewriting of it.

    `plain`: only what the proof can model, so it must not refuse the design.
    """

    def __init__(self, seed: int):
        self.rand = random.Random(seed)
        self.plain = self.rand.random() < 0.4
        self.width = {"a": 4, "b": 4, "en": 1, "rst": 1}
        both = self._design()
        self.text, self.rewritten = (self._pick(both, side) for side in (1, 2))

    @staticmethod
    def _pick(both: str, side: int) -> str:
        """Resolve each `<one way|~|another way>`, the inner ones first."""
        pair = re.compile(r"<\{((?:(?!<\{|\}>).)*?)\|~\|((?:(?!<\{|\}>).)*?)\}>", re.DOTALL)
        while pair.search(both):
            both = pair.sub(lambda m: m.group(side), both)
        return both

    @staticmethod
    def _or(one: str, other: str) -> str:
        return f"<{{{one}|~|{other}}}>"

    def _ref(self, names, target=False):
        name = self.rand.choice(names)
        width = self.width[name]
        pick = self.rand.random()
        if width == 4 and pick > 0.92 and not target:
            # b[2:0] may lie outside.
            return f"{name}[{'a[1:0]' if self.plain else self.rand.choice(['a[1:0]', 'b[2:0]'])}]"
        if width > 1 and pick < 0.3:
            low = self.rand.randrange(width - 1)
            return self.rand.choice([f"{name}[{low}]", f"{name}[{low + 1}:{low}]"])
        return name

    def _expr(self, names, depth=0):
        pick = self.rand.random()
        if depth > 1 or pick < 0.35:
            return self._ref(names)
        if pick < 0.43:
            return f"4'd{self.rand.randrange(16)}"
        if pick < 0.5:
            return f"(~{self._expr(names, depth + 1)})"
        if pick < 0.56:
            return f"mix({self._expr(names, depth + 1)}, {self._expr(names, depth + 1)})"
        one, two = self._expr(names, depth + 1), self._expr(names, depth + 1)
        if pick < 0.65:
            cond = self._expr(names, depth + 1)
            return self._or(f"({cond} ? {one} : {two})", f"(!{cond} ? {two} : {one})")
        if pick < 0.7:
            return f"({one} - {two})"
        if pick < 0.74:
            return self._or(f"({one} < {two})", f"({two} > {one})")
        if pick < 0.77 and not self.plain:
            return f"({one} {self.rand.choice('/%')} {two})"
        oper = self.rand.choice(["&", "|", "^", "+", "=="])
        return self._or(f"({one} {oper} {two})", f"({two} {oper} {one})")

    def _stmt(self, own, names, assign, depth=0):
        pick = self.rand.random()
        if depth > 1 or pick < 0.5:
            return f"{self._ref(own, True)} {assign} {self._expr(names)};"
        sub = [self._stmt(own, names, assign, depth + 1) for _ in range(3)]
        if pick < 0.75:
            return f"if ({self._expr(names)}) begin {sub[0]} end" + self.rand.choice(
                ["", f" else begin {sub[1]} end"])
        if pick < 0.9:
            return (f"case ({self.rand.choice(['a[1:0]', 'b[2:1]'])}) "
                    + self._or(f"0: {sub[0]} 1: {sub[1]}", f"1: {sub[1]} 0: {sub[0]}")
                    + self.rand.choice(["", f" default: {sub[2]}"]) + " endcase")
        return "begin " + " ".join(sub) + " end"

    def _clocked(self, body: str, own, clocks) -> str:
        """`body` in a clocked block, with one of several kinds of clock and reset."""
        pick = self.rand.random()
        if pick < 0.2:
            reset = " ".join(f"{n} <= {self.rand.randrange(4)};" for n in own)
            return (f"always @(posedge clk or posedge rst) if (rst) begin {reset} end\n"
                    f"else begin {body} end")
        if pick < 0.3:
            return f"always @(negedge clk) begin {body} end"
        if pick < 0.5 and clocks and not self.plain:
            return f"always @(posedge {self.rand.choice(clocks)}[0]) begin {body} end"
        return f"always @(posedge clk) begin {body} end"

    def _memory(self, names) -> list[str]:
        words = 4 if self.plain else self.rand.choice([4, 6])
        low = "[1:0]" if words == 4 else "[2:0]"
        self.width["v9"] = 4
        return [f"reg [3:0] mem [0:{words - 1}];",
                f"always @(posedge clk) if ({self._ref(names)}) mem[a{low}] <= {self._expr(names)};",
                f"wire [3:0] v9 = mem[b{low}];"]

    def _design(self):
        out = ["function automatic [3:0] mix(input [3:0] p, input [3:0] q);\n"
               "begin mix = p ^ {q[0], q[3:1]}; if (p[0]) mix = mix + q; end endfunction"]
        seen, clocks = ["a", "b", "en", "rst"], []
        for block in range(self.rand.randint(1, 3)):
            clocked = self.rand.random() < 0.45
            own = [f"v{block}{i}" for i in range(self.rand.randint(1, 2))]
            self.width |= {name: self.rand.choice([2, 4]) for name in own}
            start = " = 0" if clocked and (self.plain or self.rand.random() < 0.8) else ""
            out += [f"reg [{self.width[n] - 1}:0] {n}{start};" for n in own]
            stmts = [self._stmt(own, seen + own, "<=" if clocked else "=")
                     for _ in range(self.rand.randint(1, 3))]
            if clocked:
                out.append(self._clocked(" ".join(stmts), own, clocks))
                clocks += own
            else:
                # Mostly a default first; without it values are held or read early.
                # Nothing may stay without any driver: the solver picks its value.
                first = [f"{n} = {self._ref(seen)};" for n in own
                         if self.plain or self.rand.random() < 0.8
                         or f"{n} = " not in " ".join(stmts)]
                out.append("always @* begin " + " ".join(first + stmts) + " end")
            seen += own
            if block == 0 and self.rand.random() < 0.25:
                out += self._memory(seen)
                seen.append("v9")
        names = [n for n in seen if n[0] == "v"]
        # Now and then a second driver.
        extra = f"assign y[0] = {self._ref(seen)};\n" \
            if not self.plain and self.rand.random() < 0.1 else ""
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


FIRST, COUNT = (int(n) for n in os.environ.get("FUZZ_SEEDS", "1:24").split(":"))


@pytest.mark.skipif(not (have("yosys") and have("iverilog") and have("vvp")),
                    reason="needs yosys and iverilog")
@pytest.mark.parametrize("seed", range(FIRST, FIRST + COUNT))
def test_random_design_verdict_agrees_with_simulation(tmp_path, seed):
    design = _Random(seed)
    golden = _source(design.text, "v")[1]
    if SOUND_SLANG:     # through the other front end
        golden = golden.replace("always @*", "always_comb")
    for kind, text in (("rewritten", design.rewritten), ("mutant", design.mutant())):
        candidate = _source(text, "v")
        res = _verdict(tmp_path, ("m.sv" if SOUND_SLANG else "m.v", golden), candidate, kind)
        about = (golden, candidate[1], res.items)
        if kind == "rewritten":
            assert res.status in ((PASS, BOUNDED) if design.plain else (PASS, BOUNDED, SKIP)), about
        if res.status == SKIP:
            continue
        # Not `golden`: Icarus 12 never gets past time 0 with some `always_comb`.
        differs = _differs(tmp_path, _source(design.text, "v")[1], candidate[1])
        # The solver looks further than a simulation, but shows what it found.
        assert (not differs) if res.status in (PASS, BOUNDED) else (
            differs or "counterexample at" in str(res.items)), about


# --- the netlist that the proofs with x use, against the source in Icarus ------
# Not in a loop: Yosys 0.63 crashes while it reads some of those.
REGS = "reg [3:0] m [0:3]; initial begin m[0] = 0; m[1] = 1; m[2] = 2; m[3] = 3; end\n"
IN_SIMULATION = {
    "if": "always @* if (t) y = 1; else y = 2;",
    "if-not": "always @* if (!t) y = 1; else y = 2;",
    "if-vector": "always @* if (w) y = 1; else y = 2;",
    "if-no-vector": "always @* if (!w) y = 1; else y = 2;",
    "if-equal": "always @* if (u == 2'd0) y = 1; else y = 2;",
    "if-unequal": "always @* if (u != a[1:0]) y = 1; else y = 2;",
    "if-less": "always @* if (w < 4'd9) y = 1; else y = 2;",
    "if-not-less": "always @* if (!(w >= 4'd9)) y = 1; else y = 2;",
    "if-identical": "always @* if (t === 1'b0) y = 1; else if (u !== a[1:0]) y = 2; else y = 3;",
    "if-of-a-choice": "always @* if (en ? t : u[0]) y = 1; else y = 2;",
    "if-out-of-range": "always @* if (a[b[2:0]] == 0) y = 1; else y = 2;",
    "if-division": "always @* if (a / b > 1) y = 1; else y = 2;",
    "choice": "assign y = t ? a : b;",
    "case": "always @* case (u) 0: y = 1; 1: y = 2; 2: y = 3; default: y = 4; endcase",
    "case-of-signals": "always @* case (u) a[1:0]: y = 1; a[3:2]: y = 2; default: y = 4; endcase",
    "case-true": "always @* case (1'b1) t: y = 1; u[1]: y = 2; a[0]: y = 3; default: y = 4; endcase",
    "case-false": "always @* case (1'b0) t: y = 1; u[1]: y = 2; a[0]: y = 3; default: y = 4; endcase",
    "casez": "always @* casez (w) 4'b1??1: y = 1; 4'b0?1?: y = 2; 4'b??00: y = 3; default: y = 4; endcase",
    "compare": "assign y = {w == a, w != a, w < a, w >= a, w === a, &w, |w, ^w};",
    "logic": "assign y = {t && a[0], t || a[0], !t, w && a, w || a, t & a[0], t | a[0], t ^ a[0]};",
    "add": "assign y = {w + a, w - b};",
    "shift": "assign y = {w >> a[1:0], w >> u};",
    "read-bit": "assign y = {a[u], w[a[1:0]], a[u +: 2]};",
    "read-word": REGS + "assign y = m[u];",
    "write-word": REGS + "always @(posedge clk) if (en) m[u] <= a; assign y = m[b[1:0]];",
    "write-word-if": REGS + "always @(posedge clk) if (t) m[a[1:0]] <= a; assign y = m[b[1:0]];",
    "write-bit": "reg [7:0] q = 0; always @(posedge clk) if (en) q[u] <= a[0]; assign y = q;",
    "write-slice": "reg [7:0] q = 0; always @(posedge clk) if (en) q[{u, 1'b0} +: 2] <= a[1:0];\n"
                   "assign y = q;",
    "decoder": "always @* begin y = 0; y[u] = 1; end",
    "loop": "integer i; always @* begin y = 0; for (i = 0; i < 4; i = i + 1) if (w[i]) y = y + 1; end",
    "function": "function [3:0] f(input c, input [3:0] x); if (c == 0) f = x; else f = ~x;\n"
                "endfunction assign y = f(t, a);",
    "reset": "reg [3:0] q = 0; always @(posedge clk) if (!t) q <= 0; else if (en) q <= a; assign y = q;",
    "count": "reg [3:0] q = 0; always @(posedge clk) if (!t) q <= q + 1; assign y = q;",
    "nested": "reg [3:0] q = 0; always @(posedge clk) if (en) begin if (t && a[0]) q <= 1;\n"
              "else if (u == 2) q <= 2; else if (!u[0]) q <= 3; end assign y = q;",
    "latch": "reg [3:0] q = 0; always @* if (t) q = a; assign y = q;",
}
# Only x and known bits that are equal pass. The first inputs come after time 0,
# when an `always @*` may not have run yet. `b` changes alone: a latch must not
# see `a` change at the moment it closes.
SAME_BENCH = """module bench; reg clk = 0, rst = 0, en = 0; reg [3:0] a = 0, b = 0; wire [7:0] g, c;
integer i, bad = 0, xs = 0; golden u(clk, rst, en, a, b, g); netlist v(.clk(clk), .rst(rst), .en(en),
.a(a), .b(b), .y(c));
initial begin #1 {rst, en, a, b} = ~10'd0;
for (i = 0; i < 1000; i = i + 1) begin #1 {en, a} = $random; #1 b = $random; #1 clk = 1; #1 clk = 0;
#1 if (^g === 1'bx) xs = xs + 1; if (g !== c) begin
if (bad == 0) $display("a=%b b=%b en=%b source=%b netlist=%b", a, b, en, g, c); bad = bad + 1; end end
$display("different=%0d x=%0d", bad, xs); $finish; end endmodule
"""


@pytest.mark.skipif(not (have("yosys") and have("iverilog") and have("vvp")),
                    reason="needs yosys and iverilog")
@pytest.mark.parametrize("lang", ["v", pytest.param("sv", marks=needs_slang)])
@pytest.mark.parametrize("name", IN_SIMULATION)
def test_netlist_with_x_does_what_simulation_does(tmp_path, name, lang):
    source = _source(SOME_X + IN_SIMULATION[name], "v")[1]
    if lang == "sv":
        if name == "latch":
            pytest.skip("slang wants an `always_latch`")
        source = re.sub(r"always @\*", "always_comb", source)
    (tmp_path / f"m.{lang}").write_text(source, encoding="utf-8")
    read = languages.get({"v": "verilog", "sv": "systemverilog"}[lang]).yosys_read_formal(
        tmp_path, "m", [f"m.{lang}"], workdir=tmp_path)
    cells = formal_equiv._write_cells(tmp_path)
    script = "\n".join([
        *read, "hierarchy -top m", *formal_equiv._choices_as_simulated(cells), "flatten",
        "memory_map", formal_equiv._KEEP_X, "techmap t:$bwmux",       # which Icarus does not know
        "rename m netlist", "write_verilog -noattr netlist.v"])
    subprocess.run([tool("yosys"), "-q", "-"], input=script + "\n", cwd=tmp_path, check=True,
                   text=True)
    # Not the `always_comb`: Icarus 12 never gets past time 0 with some.
    golden = _source(SOME_X + IN_SIMULATION[name], "v")[1].replace("module m ", "module golden ")
    (tmp_path / "bench.v").write_text(golden + SAME_BENCH, encoding="utf-8")
    subprocess.run([tool("iverilog"), "-g2012", "-s", "bench", "-o", "bench.vvp", "bench.v",
                    "netlist.v"], cwd=tmp_path, check=True)
    out = subprocess.run([tool("vvp"), "bench.vvp"], cwd=tmp_path, check=True, timeout=60,
                         capture_output=True, text=True).stdout
    assert "different=0 " in out, out


VHDL_STATES = """library ieee; use ieee.std_logic_1164.all;
entity m is port (clk, rst, en : in std_logic; a, b : in std_logic_vector(3 downto 0);
                  y : out std_logic_vector(7 downto 0)); end;
architecture r of m is type t is (IDLE, RUN, DONE); signal s : t := IDLE; begin
process (clk) begin if rising_edge(clk) then if rst = '1' then s <= IDLE; else case s is
when IDLE => if en = '1' then s <= RUN; end if; when RUN => if a = "0011" then s <= DONE; end if;
when DONE => s <= IDLE; end case; end if; end if; end process;
y <= x"00" when s = IDLE else x"01" when s = RUN else x"02"; end;
"""


@needs_yosys
@needs_ghdl
@pytest.mark.parametrize("right,want", [("3", PASS), ("4", FAIL)])
def test_vhdl_enum_with_an_unused_code(tmp_path, right, want):
    # GHDL gives the fourth code an x, which simulation never sees.
    man = _sv_manifest(tmp_path, ("g.vhd", VHDL_STATES), _source(STATES % right, "v"))
    report = formal_equiv.prove(man)
    assert report.status == want, report.items


# --- VHDL signals without an initial value start at the leftmost of their type
STARTS_VHDL = """library ieee; use ieee.std_logic_1164.all;
package p is
constant TOP : integer := 9;
subtype five_t is integer range 5 to TOP;
type e_t is (A0, B0, C0, D0);
type r_t is record
	n : five_t; f : integer range TOP - 1 downto 0; v : std_logic_vector(1 downto 0);
end record r_t;
type a_t is array (natural range <>) of positive;
type m_t is array (0 to 1, 0 to 2) of integer range 3 to 4;
type n_t is array (0 to 1) of r_t;
end;
library ieee; use ieee.std_logic_1164.all; use work.p.all;
entity sub is generic (LO : integer := 3); port (clk, en : in std_logic;
	q : out integer range LO to 9); end;
architecture r of sub is begin
process (clk) begin if rising_edge(clk) then if en = '1' then q <= 7; end if; end if; end process; end;
library ieee; use ieee.std_logic_1164.all; use ieee.numeric_std.all; use work.p.all;
entity m is generic (LO : integer := 4);
port (clk, rst, en : in std_logic; a, b : in std_logic_vector(3 downto 0);
	y : out std_logic_vector(7 downto 0)); end;
architecture r of m is %s begin
%s
y <= std_logic_vector(to_signed(%s, 8)); end;
"""
STARTS_BENCH = """library ieee; use ieee.std_logic_1164.all; use ieee.numeric_std.all;
entity tb is end; architecture t of tb is signal c : std_logic := '0';
signal n : std_logic_vector(3 downto 0) := x"0"; signal y : std_logic_vector(7 downto 0);
begin u: entity work.m port map (c, c, c, n, n, y);
process begin wait for 1 ns; report "start=" & integer'image(to_integer(unsigned(y))); wait; end process;
end;
"""
WHEN_EN = "process (clk) begin if rising_edge(clk) then if en = '1' then %s; end if; end if; end process;"
# The declaration, the logic, the output; the output once `en` was seen.
STARTS = {
    "range": ("signal n : integer range 3 to 12;", WHEN_EN % "n <= 7", "n", 7),
    "two-names": ("signal k, n : integer range 3 to 12;", WHEN_EN % "n <= 7; k <= 6", "n + k", 13),
    "generic": ("signal n : integer range LO + 1 to 12;", WHEN_EN % "n <= 7", "n", 7),
    "literal-in-the-range": ("signal n : integer range character'pos('(') -- 40; to\n to 50;",
                             WHEN_EN % "n <= 41", "n", 41),
    "downto": ("signal n : integer range 9 downto 0;", WHEN_EN % "n <= 2", "n", 2),
    "negative": ("signal n : integer range -3 to 4;", WHEN_EN % "n <= 2", "n", 2),
    "integer": ("signal n : integer;", WHEN_EN % "n <= 0", "n / 2**24", 0),
    "positive": ("signal n : positive range 2 to 9;", WHEN_EN % "n <= 7", "n", 7),
    "subtype-in-package": ("signal n : work.p.five_t;", WHEN_EN % "n <= 7", "n", 7),
    "enum": ("subtype s_t is e_t range C0 to D0; signal n : s_t;", WHEN_EN % "n <= D0",
             "e_t'pos(n)", 3),
    "record": ("signal n : r_t;", WHEN_EN % "n.n <= 7; n.f <= 1", "n.n * 10 + n.f", 71),
    "array": ("signal n : a_t(1 to 2);", WHEN_EN % "n(1) <= 7", "n(1) + n(2)", 8),
    "array-of-two-dimensions": ("signal n : m_t;", WHEN_EN % "n(1, 2) <= 4",
                                "n(0, 1) * 10 + n(1, 2)", 34),
    "array-of-records": ("signal n : n_t;", WHEN_EN % "n(1).n <= 7", "n(0).n * 10 + n(1).n", 57),
    "output-of-an-instance": ("signal n : integer range LO to 9;",
                              "u: entity work.sub generic map (LO) port map (clk, en, n);", "n", 7),
    "undriven": ("signal n : integer range 3 to 12; signal k : integer range 0 to 9;",
                 WHEN_EN % "k <= 1", "n + k", 4),
    "generate": ("signal k : integer range 0 to 15;",
                 "g: for i in 1 to 1 generate signal n : positive; begin " + WHEN_EN % "n <= 7"
                 + " k <= n; end generate;", "k", 7),
    "variable": ("signal k : integer range 0 to 15;",
                 "process (clk) variable n : r_t; begin if rising_edge(clk) then if en = '1' then "
                 "n.n := 7; end if; end if; k <= n.n; end process;", "k", 7),
}


def _starts(name: str) -> str:
    return STARTS_VHDL % STARTS[name][:3]


def _simulated_start(work: Path, source: str) -> int:
    """What the output shows in GHDL's simulation before anything happened."""
    work.mkdir()
    (work / "s.vhd").write_text(source + STARTS_BENCH, encoding="utf-8")
    subprocess.run([tool("ghdl"), "-a", "--std=08", "s.vhd"], cwd=work, check=True)
    subprocess.run([tool("ghdl"), "-e", "--std=08", "tb"], cwd=work, check=True)
    out = subprocess.run([tool("ghdl"), "-r", "--std=08", "tb"], cwd=work, check=True,
                         capture_output=True, text=True)
    return int(re.search(r"start=(\d+)", out.stdout + out.stderr)[1])


@needs_yosys
@needs_ghdl
@pytest.mark.parametrize("name", STARTS)
def test_vhdl_start_value_is_the_one_of_simulation(tmp_path, name):
    source, end = _starts(name), STARTS[name][3]
    start = _simulated_start(tmp_path / "sim", source)
    assert start not in (0, end)
    body = f"reg [7:0] s = %d; assign y = s; always @(posedge clk) if (en) s <= {end};"
    for init, want in ((start, PASS), (0, FAIL)):
        report = _verdict(tmp_path, ("g.vhd", source), _source(body % init, "v"), f"golden{init}")
        assert report.status == want, (init, report.items)
        # The same with the VHDL as the translation.
        report = _verdict(tmp_path, _source(body % init, "v"), ("c.vhd", source), f"candidate{init}")
        assert report.status == want, (init, report.items)


@needs_yosys
@needs_ghdl
@pytest.mark.parametrize("given", ["", " := 1"])
@pytest.mark.parametrize("start,wrap,want", [("reg [3:0] n = 1;", 5, PASS), ("reg [3:0] n;", 5, BOUNDED),
                                             ("reg [3:0] n = 1;", 6, FAIL)])
def test_vhdl_start_value_that_is_never_seen(tmp_path, given, start, wrap, want):
    # The counter shows only after a reset. Whether the VHDL writes its start value or
    # leaves it to the type is the same.
    golden = (STARTS_VHDL % (
        f"signal n : integer range 1 to 12{given}; signal ok : std_logic := '0';",
        "process (clk) begin if rising_edge(clk) then if rst = '1' then n <= 1; ok <= '1'; "
        "elsif en = '1' then if n = 5 then n <= 1; else n <= n + 1; end if; end if; end if; "
        "end process;", "n")).replace("(n, 8));", "(n, 8)) when ok = '1' else x\"00\";")
    candidate = _source(
        f"{start} reg ok = 0; assign y = ok ? {{4'd0, n}} : 8'd0; always @(posedge clk)\n"
        f"if (rst) begin n <= 1; ok <= 1; end else if (en) n <= n == {wrap} ? 1 : n + 1;", "v")
    report = _verdict(tmp_path, ("g.vhd", golden), candidate, "one")
    assert report.status == want, report.items


@needs_yosys
@needs_ghdl
@pytest.mark.parametrize("comb", ["n <= 4 when en = '1' else 5;",
                                  "process (all) begin n <= 5; if en = '1' then n <= 4; end if; end process;"])
def test_vhdl_start_value_of_plain_logic_changes_nothing(tmp_path, comb):
    golden = STARTS_VHDL % ("signal n : integer range 3 to 9;", comb, "n")
    for value, want in (("4", PASS), ("3", FAIL)):
        report = _verdict(tmp_path, ("g.vhd", golden),
                          _source(f"assign y = en ? {value} : 5;", "v"), "w" + value)
        assert report.status == want, report.items


@needs_yosys
@needs_ghdl
def test_vhdl_start_value_in_a_property_check(tmp_path):
    if properties._ghdl_yosys_args(tmp_path) is None:
        pytest.skip("needs the GHDL plugin of Yosys")
    source = STARTS_VHDL % (STARTS["range"][0], STARTS["range"][1] + "\n%s", "n")
    for low, want in ((3, PASS), (4, FAIL)):
        work = tmp_path / str(low)
        work.mkdir()
        (work / "g.vhd").write_text(source % (
            "default clock is rising_edge(clk); -- psl\n"
            f"assert always (n >= {low});"), encoding="utf-8")
        cmds = languages.get("vhdl").yosys_read_formal(work, "m", ["g.vhd"], workdir=work)
        script = "\n".join([*properties._prep(cmds, "m", work / "stat.json"),
                            properties._sat_cmd("prove", 5, properties._sat_log(work / "stat.json"))])
        status, detail = properties._check_module(
            work, script + "\n", "prove", 5, 60, work / "stat.json", 1, "m",
            properties._ghdl_yosys_args(work))
        assert status == want, detail


@needs_ghdl
def test_vhdl_start_value_that_cannot_be_written_skips(tmp_path):
    source = STARTS_VHDL % (
        "signal k : integer range 3 to 9; signal n : k'subtype;", WHEN_EN % "n <= 7", "n")
    (tmp_path / "s.vhd").write_text(source, encoding="utf-8")
    with pytest.raises(ToolMissing, match="n, q the start value of simulation"):
        languages.get("vhdl").netlist(tmp_path, "m", ["s.vhd"], tmp_path / "out.v")


VHDL_M = """library ieee; use ieee.std_logic_1164.all; use ieee.numeric_std.all;
entity m is port (clk, rst, en : in std_logic; a, b : in std_logic_vector(3 downto 0);
                  y : out std_logic_vector(7 downto 0)); end;
architecture r of m is
%s
begin
%s
end;
"""
ASYNC = ("process (clk, rst) begin if rst = '1' then n <= 1; elsif rising_edge(clk) then "
         "if n = 9 then n <= 1; else n <= n + 1; end if; end if; end process;\n"
         "y <= std_logic_vector(to_unsigned(n, 8));")
ASYNC_BIT = ("process (clk, rst) begin if rst = '1' then q <= '0'; elsif rising_edge(clk) then "
             "q <= not q; end if; end process;\ny <= \"0000000\" & q;")
# VHDL, the body of a Verilog translation, and the start that is right and wrong.
VHDL_MORE = {
    "async-reset-from-the-type": (
        VHDL_M % ("signal n : positive range 2 to 9;", ASYNC.replace("n <= 1", "n <= 2")),
        "reg [7:0] s = %d; assign y = s; always @(posedge clk or posedge rst)\n"
        "if (rst) s <= 2; else s <= s == 9 ? 2 : s + 1;", 2, 0),
    "async-reset-given": (
        VHDL_M % ("signal n : integer range 0 to 9 := 6;", ASYNC),
        "reg [7:0] s = %d; assign y = s; always @(posedge clk or posedge rst)\n"
        "if (rst) s <= 1; else s <= s == 9 ? 1 : s + 1;", 6, 1),
    "async-reset-bit": (
        VHDL_M % ("signal q : std_logic := '1';", ASYNC_BIT),
        "reg s = %d; assign y = s; always @(posedge clk or posedge rst)\n"
        "if (rst) s <= 0; else s <= !s;", 1, 0),
    "tab-at-column-eight": (
        VHDL_M % (" signal\tn : integer range 3 to 12;\n signal k : std_logic;",
                  WHEN_EN % "n <= 7" + "\ny <= std_logic_vector(to_unsigned(n, 8));"),
        "reg [7:0] s = %d; assign y = s; always @(posedge clk) if (en) s <= 7;", 3, 0),
    "range-of-an-array": (
        VHDL_M % ("constant c : std_logic_vector(3 to 9) := (others => '0'); "
                  "signal n : integer range c'range;",
                  WHEN_EN % "n <= 7" + "\ny <= std_logic_vector(to_unsigned(n, 8));"),
        "reg [7:0] s = %d; assign y = s; always @(posedge clk) if (en) s <= 7;", 3, 0),
}


@needs_yosys
@needs_ghdl
@pytest.mark.parametrize("name", VHDL_MORE)
def test_vhdl_start_value_of_more_forms(tmp_path, name):
    source, body, right, wrong = VHDL_MORE[name]
    for start, want in ((right, (PASS, BOUNDED)), (wrong, (FAIL,))):
        report = _verdict(tmp_path, ("g.vhd", source), _source(body % start, "v"), f"s{start}")
        assert report.status in want, (start, report.items)


NEVER_SET = {
    "variable": ("", "process (all) variable v : std_logic; begin if v = '%s' then y <= x\"0%s\"; "
                     "else y <= x\"0%s\"; end if; end process;"),
    "record": ("type r_t is record a : std_logic; n : integer range 3 to 9; end record; signal v : r_t;",
               "v.n <= 4; process (all) begin if v.a = '%s' then y <= x\"0%s\"; "
               "else y <= x\"0%s\"; end if; end process;"),
}


@needs_yosys
@needs_ghdl
@pytest.mark.parametrize("name", NEVER_SET)
def test_vhdl_if_on_a_signal_nothing_sets_is_never_proven(tmp_path, name):
    """It is 'U', which is neither '0' nor '1': both take the `else`."""
    declared, logic = NEVER_SET[name]
    golden = VHDL_M % (declared, logic % (1, 1, 2))
    wrong = VHDL_M % (declared, logic % (0, 2, 1))
    report = _verdict(tmp_path, ("g.vhd", golden), ("c.vhd", wrong), "wrong")
    assert report.status in (FAIL, SKIP), report.items


COUNTER = "reg [7:0] s = %d; assign y = s; always @(posedge clk) if (en) s <= 7;"


@needs_yosys
@needs_ghdl
def test_vhdl_design_unit_in_two_files(tmp_path):
    """The last one counts, also where the design is in a folder with an `&`."""
    old, new = (VHDL_M % (f"signal n : integer range {low} to 12;",
                          WHEN_EN % "n <= 7" + "\ny <= std_logic_vector(to_unsigned(n, 8));")
                for low in (2, 3))
    for start, want in ((3, PASS), (2, FAIL)):
        work = tmp_path / f"r&d{start}"
        work.mkdir()
        path = Path(_sv_manifest(work, ("g.vhd", old), _source(COUNTER % start, "v")))
        (work / "new.vhd").write_text(new, encoding="utf-8")
        man = yaml.safe_load(path.read_text(encoding="utf-8"))
        man["golden"]["sources"] = ["g.vhd", "new.vhd"]
        path.write_text(yaml.safe_dump(man), encoding="utf-8")
        report = formal_equiv.prove(str(path))
        assert report.status == want, (start, report.items)


HARNESS = """library ieee; use ieee.std_logic_1164.all;
entity h is port (clk, en : in std_logic); end;
architecture r of h is signal y : std_logic_vector(7 downto 0);
signal n : integer range 3 to 9; begin
u: entity work.m port map (clk, '0', en, "0000", "0000", y);
%s
-- psl default clock is rising_edge(clk);
-- psl assert always (n /= %d);
end;
"""


@needs_yosys
@needs_ghdl
def test_vhdl_start_value_in_a_property_file(tmp_path):
    if properties._ghdl_yosys_args(tmp_path) is None:
        pytest.skip("needs the GHDL plugin of Yosys")
    design = VHDL_M % ("signal n : integer range 3 to 9;",
                       WHEN_EN % "n <= 7" + "\ny <= std_logic_vector(to_unsigned(n, 8));")
    for never, want in ((0, PASS), (3, FAIL)):
        work = tmp_path / str(never)
        work.mkdir()
        (work / "g.vhd").write_text(design, encoding="utf-8")
        (work / "p.vhd").write_text(HARNESS % (WHEN_EN % "n <= 7", never), encoding="utf-8")
        side = {"language": "vhdl", "top": "m", "sources": ["g.vhd"]}
        (work / "m.yml").write_text(yaml.safe_dump({
            "golden": side, "candidate": side, "properties": {
                "enabled": True, "engine": "yosys", "mode": "prove", "depth": 8,
                "single_clock": True, "sides": ["golden"], "modules": [{
                    "name": "m", "golden_top": "h", "expect_asserts": 1,
                    "golden_props": ["p.vhd"]}]}}), encoding="utf-8")
        report = properties.check(str(work / "m.yml"))
        assert report.status == want, report.items
