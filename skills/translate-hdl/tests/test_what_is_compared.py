# SPDX-License-Identifier: MIT
# Copyright (C) 2026 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""A right proof about something else than the two designs is a wrong verdict: the golden next
to itself, a port nobody looks at, another header, code that only Yosys sees. And what two
designs are called must not keep them from being compared."""

from __future__ import annotations

import sys
from pathlib import Path

import formal_equiv
import iface_check
import languages
import manifest as manifest_mod
import parity
import pytest
import source_check
import yaml
from _common import COULD_NOT_RUN, FAIL, PASS, SKIP, have
from test_parity import needs_slang

needs_yosys = pytest.mark.skipif(not (have("yosys") and have("iverilog") and have("vvp")),
                                 reason="needs yosys and iverilog")
needs_ghdl = pytest.mark.skipif(not have("ghdl"), reason="needs ghdl")
needs_verilator = pytest.mark.skipif(not have("verilator"), reason="needs verilator")
USE = "library ieee; use ieee.std_logic_1164.all; use ieee.numeric_std.all;\n"
LANGUAGE = {".sv": "systemverilog", ".vhd": "vhdl", ".v": "verilog"}


def _write(work: Path, files: dict[str, str], golden, candidate, *, module=None, **sections) -> str:
    """`golden`, `candidate`: a source or a list of them; the top is `m`."""
    sides = {}
    for name, text in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text, encoding="utf-8")
    for side, given in (("golden", golden), ("candidate", candidate)):
        spec = given if isinstance(given, dict) else {"sources": [given] if isinstance(given, str) else given}
        sides[side] = {"language": LANGUAGE[Path(spec["sources"][0]).suffix], "top": "m", **spec}
    modules = module if isinstance(module, list) else [{"name": "m", **(module or {})}]
    path = work / "m.yml"
    path.write_text(yaml.safe_dump({"version": 1, "name": "m", **sides,
                                    "formal": {"induct_depth": 6, "modules": modules}, **sections}), encoding="utf-8")
    return str(path)


def _run(monkeypatch, capsys, *args) -> tuple[int, str]:
    monkeypatch.setattr(sys, "argv", ["parity.py", *args])
    try:
        code = parity.main()
    except SystemExit as stop:
        code = stop.code
    said = capsys.readouterr()
    return code, said.out + said.err


def _is(work, files, golden, candidate, want, text="", **more):
    res = formal_equiv.prove(_write(work, files, golden, candidate, **more))
    assert res.status == want and text in str(res.items), res.items
    return res


# --- the golden next to itself --------------------------------------------------
REGISTER = "module %s(input clk, input [3:0] d, output reg [3:0] q); always @(posedge clk) q <= %s; endmodule\n"
ENTITY = (USE + "entity %s is port(clk: in std_logic; d: in std_logic_vector(3 downto 0);\n"
          "q: out std_logic_vector(3 downto 0)); end; architecture r of %s is\nsignal r: unsigned(3 downto 0);\n"
          "begin process(clk) begin if rising_edge(clk) then r <= unsigned(d) + %d; end if; end process;\n"
          "q <= std_logic_vector(r); end;\n")


@needs_yosys
@pytest.mark.parametrize("module", ({"name": "old"}, {"name": "old", "golden_top": "wrapped", "wrapper": "w.v"}))
def test_module_is_not_compared_with_itself(tmp_path, monkeypatch, capsys, module):
    """`candidate_top` is forgotten, and the candidate's files have the old module too."""
    files = {"both.v": REGISTER % ("old", "d") + REGISTER % ("new", "d + 1"),
             "w.v": "module wrapped(input clk, input [3:0] d, output [3:0] q); old u(.clk(clk), .d(d), .q(q)); endmodule\n"}
    sides = {"sources": ["both.v"], "top": "old"}, {"sources": ["both.v"], "top": "new"}
    man = _write(tmp_path, files, *sides, module=[module])
    code, out = _run(monkeypatch, capsys, man, "--only", "L2", "--strict")
    assert code == 1 and "RESULT: ERROR" in out and "candidate_top" in out, out
    res = formal_equiv.prove(_write(tmp_path, files, *sides, module=[{**module, "candidate_top": "new"}]))
    assert res.status == FAIL and not res.is_error(), res.items


@needs_yosys
@needs_ghdl
def test_entity_is_not_compared_with_itself(tmp_path):
    plain = USE + "entity %s is port(a: in std_logic; y: out std_logic); end; architecture r of %s is begin y <= %s; end;\n"
    starts = (USE + "entity %s is port(clk: in std_logic; y: out std_logic); end;\narchitecture r of %s is\n"
              "type st is (one, two); signal s: st; begin process(clk) begin if rising_edge(clk) then\n"
              "if s = one then s <= two; else s <= one; end if; end if; end process; y <= '1' when s = %s else '0'; end;\n")
    for text, old, newer in ((ENTITY, 0, 1), (plain, "a", "not a"), (starts, "one", "two")):
        files = {"old.vhd": text % ("old", "old", old), "next.vhd": text % ("newer", "newer", newer)}
        sides = {"sources": ["old.vhd"], "top": "old"}, {"sources": ["next.vhd", "old.vhd"], "top": "newer"}
        res = formal_equiv.prove(_write(tmp_path, files, *sides, module=[{"name": "old"}]))
        assert res.is_error() and "candidate_top" in str(res.items), (text, res.items)
        res = formal_equiv.prove(_write(tmp_path, files, *sides, module=[{"name": "old", "candidate_top": "newer"}]))
        assert res.status == FAIL and not res.is_error(), (text, res.items)


@needs_yosys
def test_sides_may_share_files(tmp_path):
    """The top, a submodule, or a file of both designs."""
    top = "module m(input clk, input [3:0] d, output [3:0] q); sub u(.clk(clk), .d(d), .q(q)); endmodule\n"
    files = {"top.v": top, "two.v": top.replace("sub u(", "sub other("), "one.v": REGISTER % ("sub", "d"),
             "same.v": REGISTER % ("sub", "{d[3:1], d[0]}"), "not.v": REGISTER % ("sub", "~d"),
             "both.v": REGISTER % ("old", "d") + REGISTER % ("new", "{d[3:1], d[0]}")}
    _is(tmp_path, files, ["top.v", "one.v"], ["top.v", "same.v"], PASS)
    _is(tmp_path, files, ["top.v", "one.v"], ["top.v", "not.v"], FAIL, "counterexample")
    _is(tmp_path, files, ["top.v", "one.v"], ["two.v", "one.v"], PASS)
    _is(tmp_path, files, "both.v", "both.v", PASS, module={"golden_top": "old", "candidate_top": "new"})


# --- ports that nobody looks at -------------------------------------------------
PORTS = ("library ieee; use ieee.std_logic_1164.all;\npackage p is type inner is record a, b: std_logic; end record;\n"
         "type rc is record valid: std_logic; data: std_logic_vector(3 downto 0); more: inner; end record; end;\n"
         "library ieee; use ieee.std_logic_1164.all; use work.p.all;\n"
         "entity m is port(Clk: in std_logic; busi: in rc; q, err: out std_logic); end;\n"
         "architecture r of m is begin end;\n")
FIELDS = {"busi.valid": "v", "busi.data": "d", "busi.more.a": "a", "busi.more.b": "b"}


@pytest.mark.parametrize(("gone", "text", "want"), (
    (None, "", PASS), ("busi.data", "busi.data", FAIL), ("busi.more.b", "busi.more.b", FAIL), ("err", "err", FAIL),
    ("clk", "", PASS)))
def test_each_port_and_field_is_in_the_map(tmp_path, gone, text, want):
    """One that is left out may still have a port of its own name."""
    full = {"clk": "clk", "err": "err_o", "q": "q", **FIELDS}
    ports = {"clk": "input clk", "v": "input v", "d": "input [3:0] d", "a": "input a", "b": "input b", "q": "output q",
             "err_o": "output err_o"}
    used = {k: c for k, c in full.items() if k != gone}
    here = [p for c, p in ports.items() if c in used.values() or c == "clk"]
    res = iface_check.check(_write(tmp_path, {"g.vhd": PORTS, "c.v": f"module m({', '.join(here)}); endmodule\n"},
                                   "g.vhd", "c.v", interface={"port_map": used}))
    assert res.status == want and [n for n, s, _ in res.items if s == FAIL] == ([text] if text else []), res.items


def test_map_that_cannot_be_complete(tmp_path):
    ports = "module m(input clk, input v, d, a, b, output q, err%s); endmodule\n"
    for golden, more, port_map, want, text in (
            (PORTS, ", input extra", FIELDS, FAIL, "extra"),
            (PORTS, "", {**FIELDS, "q": "err", "err": "err"}, FAIL, "mapped to this candidate port too"),
            (PORTS.replace("is record valid", "is record x: bit; end record; type other is record valid"), "", FIELDS,
             FAIL, "busi.x"),
            (PORTS.replace("type rc is", "type rd is"), "", FIELDS, SKIP, "may leave others out")):
        res = iface_check.check(_write(tmp_path, {"g.vhd": golden, "c.v": ports % more}, "g.vhd", "c.v",
                                       interface={"port_map": port_map}))
        assert res.status == want and text in str(res.items), (text, res.items)


def test_map_counts_in_one_language_too(tmp_path):
    golden = "module m(input clk, input [3:0] d, output q); endmodule\n"
    for candidate, port_map, want in (
            ("input clk, input [3:0] d_i, output q_o", {"d": "d_i", "q": "q_o"}, PASS),
            ("input clk, input [2:0] d_i, output q_o", {"d": "d_i", "q": "q_o"}, FAIL),
            ("input clk, input [3:0] d_i", {"d": "d_i"}, FAIL)):
        res = iface_check.check(_write(tmp_path, {"g.v": golden, "c.v": f"module m({candidate}); endmodule\n"},
                                       "g.v", "c.v", interface={"port_map": port_map}))
        assert res.status == want, res.items


@needs_yosys
@needs_ghdl
def test_dropped_port_behind_a_wrapper_is_no_pass(tmp_path, monkeypatch, capsys):
    """The wrapper leaves `err` open, so no proof sees that the candidate has none."""
    files = {"g.vhd": USE + "entity m is port(d: in std_logic; q, err: out std_logic); end;\n"
                            "architecture r of m is begin q <= d; err <= not d; end;\n",
             "w.vhd": USE + "entity w is port(d_i: in std_logic; q_o: out std_logic); end;\narchitecture r of w is begin\n"
                            "u: entity work.m port map(d => d_i, q => q_o, err => open); end;\n",
             "c.v": "module m(input d_i, output q_o); assign q_o = d_i; endmodule\n"}
    man = _write(tmp_path, files, "g.vhd", "c.v", module={"golden_top": "w", "candidate_top": "m", "wrapper": "w.vhd"},
                 interface={"port_map": {"d": "d_i", "q": "q_o"}})
    code, out = _run(monkeypatch, capsys, man, "--only", "L0,L2", "--strict")
    assert code == 1 and "RESULT: FAIL" in out and "err - golden port" in out, out


def test_generics_are_named_in_any_letters(tmp_path):
    """`reset_time` of VHDL is RESET_TIME, also beside a `port_map`."""
    golden = PORTS.replace("is port(Clk", "is generic(reset_time: integer := 1); port(Clk")
    for name, want in (("RESET_TIME", PASS), ("OTHER", SKIP)):
        candidate = f"module m #(parameter {name} = 1)(input clk, v, input [3:0] d, input a, b, output q, err); endmodule\n"
        res = iface_check.check(_write(tmp_path, {"g.vhd": golden, "c.v": candidate}, "g.vhd", "c.v",
                                       interface={"port_map": FIELDS}))
        assert res.status == want, res.items


# --- which header ---------------------------------------------------------------
INCLUDES = '`include "defs.vh"\nmodule m(input [3:0] a, output [3:0] y); assign y = a ^ `K; endmodule\n'
PLAIN = "module m(input [3:0] a, output [3:0] y); assign y = a ^ 4'd%d; endmodule\n"
DEFINES = "`define K 4'd%d\n"


@needs_yosys
@pytest.mark.parametrize(("where", "dirs"), (("rtl", []), ("inc", ["inc"])))
def test_header_beside_the_manifest_replaces_none(tmp_path, monkeypatch, capsys, where, dirs):
    """Yosys would take that one, and the other tools the one where the source is."""
    files = {"rtl/m.v": INCLUDES, f"{where}/defs.vh": DEFINES % 5, "defs.vh": DEFINES % 9, "c.v": PLAIN % 9}
    sides = {"sources": ["rtl/m.v"], "include_dirs": dirs}, "c.v"
    for args in ((), ("--only", "L2")):
        code, out = _run(monkeypatch, capsys, _write(tmp_path, files, *sides), "--strict", *args)
        assert code and "RESULT: PASS" not in out and "folder of the manifest differs" in out, out
    # The same text is no matter, nor is a header that only this folder has.
    _is(tmp_path, {**files, f"{where}/defs.vh": DEFINES % 9}, *sides, PASS)
    assert not languages.hidden_header(tmp_path, ["rtl/m.v"], dirs)
    (tmp_path / where / "defs.vh").unlink()
    assert not languages.hidden_header(tmp_path, ["rtl/m.v"], dirs)


def test_header_of_a_wrapper_or_a_bench_counts_too(tmp_path):
    files = {"g.v": PLAIN % 5, "c.v": PLAIN % 5, "w/w.v": INCLUDES, "w/defs.vh": DEFINES % 5, "defs.vh": DEFINES % 9}
    bench = {side: {"language": "verilog", "top": "m", "sources": ["w/w.v"]} for side in ("golden", "candidate")}
    for more in ({"module": {"wrapper": "w/w.v"}}, {"simulation": {"trace": bench}}):
        path = _write(tmp_path, files, "g.v", "c.v", **more)
        found = manifest_mod.misleading(yaml.safe_load(Path(path).read_text()), tmp_path)
        assert "folder of the manifest differs" in str(found), found


@needs_yosys
@needs_slang
@needs_verilator
@pytest.mark.parametrize("apart", (True, False))
def test_verilator_reads_the_header_that_yosys_reads(tmp_path, apart):
    """That beside the source. With such headers in two folders it cannot."""
    source = ('`include "defs.svh"\nmodule %s(input logic [3:0] a, output logic [3:0] y);\n'
              "assign y = a inside {[3:5]} ? `K : 0; endmodule\n")
    files = {"sv/m.sv": source % "m", "sv/defs.svh": "`undef K\n" + DEFINES % 5, "inc/defs.svh": DEFINES % 9,
             "c.v": PLAIN.replace("a ^ 4'd%d", "a >= 3 && a <= 5 ? 5 : 0")}
    sources = ["sv/m.sv"]
    if apart:
        files |= {"two/n.sv": source % "n", "two/defs.svh": "`undef K\n" + DEFINES % 9}
        sources.append("two/n.sv")
    res = _is(tmp_path, files, {"sources": sources, "include_dirs": ["inc"]}, "c.v", PASS)
    assert [u.side for u in res.unchecked] == ["golden"] * apart, res.items
    assert not apart or "another header" in str(res.items), res.items


# --- code for some tools only ---------------------------------------------------
ONLY = "module m(input clk, input [3:0] a, output reg [3:0] y); always @(posedge clk)\n%s endmodule\n"


@needs_yosys
@pytest.mark.parametrize("end", ("v", pytest.param("sv", marks=needs_slang)))
@pytest.mark.parametrize(("body", "want", "view"), (
    ("`ifdef YOSYS\ny <= a;\n`else\ny <= ~a;\n`endif\n", FAIL, "without YOSYS defined"),
    ("`ifdef YOSYS\ny <= a;\n`else\ny <= {a[3:1], a[0]};\n`endif\n", PASS, "with YOSYS defined"),
    ("`ifdef YOSYS\ny <= ~a;\n`else\ny <= a;\n`endif\n", FAIL, "with YOSYS defined"),
    # Only a synthesis tool that is not Yosys has this one.
    ("`ifdef SYNTHESIS\n`ifdef YOSYS\ny <= a;\n`else\ny <= ~a;\n`endif\n`else\ny <= a;\n`endif\n", FAIL,
     "with SYNTHESIS but not YOSYS defined"),
    ("`ifdef YOSYS\ny <= a;\n`elsif SYNTHESIS\ny <= a;\n`else\ny <= ~a;\n`endif\n", FAIL,
     "without SYNTHESIS and YOSYS defined")))
def test_code_that_only_some_tools_see_is_proven(tmp_path, end, body, want, view):
    _is(tmp_path, {f"g.{end}": ONLY % body, "c.v": ONLY % "y <= a;"}, f"g.{end}", "c.v", want, view)


@needs_yosys
def test_view_without_yosys_reads_every_file(tmp_path):
    """Each of several files, in a folder with a space, with its own header; and a race stays one."""
    guard = "`ifdef YOSYS\nassign y = a;\n`else\nassign y = %s;\n`endif\n"
    files = {"my rtl/m.v": "module m(input clk, input a, output y); wire t; one u(.a(a), .y(t)); two v(.a(t), .y(y)); endmodule\n",
             "my rtl/one.v": '`include "how.vh"\nmodule one(input a, output y);\n' + guard % "`HOW" + "endmodule\n",
             "my rtl/how.vh": "`define HOW %s\n", "b/two.v": "module two(input a, output y); assign y = a; endmodule\n",
             "c.v": "module m(input clk, input a, output y); assign y = a; endmodule\n"}
    sources = ["my rtl/m.v", "my rtl/one.v", "b/two.v"]
    for how, want in (("a", PASS), ("~a", FAIL)):
        _is(tmp_path, {**files, "my rtl/how.vh": files["my rtl/how.vh"] % how}, sources, "c.v", want)
    racing = {"a.v": "`ifdef YOSYS\n`endif\nmodule m(input clk, d, output reg q); wire r; n u(clk, d, r);\n"
                     "always @(posedge clk) q <= r; endmodule\n",
              "b.v": "module n(input clk, d, output reg r); always @(posedge clk) r %s d; endmodule\n"}
    for sign, want in (("=", SKIP), ("<=", PASS)):
        one = {**racing, "b.v": racing["b.v"] % sign}
        _is(tmp_path, {**one, "c.v": "module m(input clk, d, output reg q); reg r; always @(posedge clk) begin r <= d; "
                                     "q <= r; end endmodule\n"}, ["a.v", "b.v"], "c.v", want)


# --- what Verilator may confirm -------------------------------------------------
ODD = "module m(input [7:0] a, b, output %s [7:0] y, output [7:0] z);\n"
LIKE_SYNTHESIS = {
    "read-before-set": ("reg [7:0] t; always @* begin y = t; t = a ^ b; end", "a ^ b"),
    "read-in-a-function": ("function [7:0] f(input [7:0] x); f = x & b; endfunction always @* y = f(a);", "a & b")}


@needs_yosys
@pytest.mark.parametrize("name", LIKE_SYNTHESIS)
def test_verilator_confirms_no_verilog(tmp_path, monkeypatch, capsys, name):
    """Icarus takes no `{a, 1}`. Verilator does, and runs both blocks as Yosys builds them."""
    body, expr = LIKE_SYNTHESIS[name]
    golden = ODD % "reg" + "assign z = {a[3:0], %s} >> 1;\n" + body + " endmodule\n"
    files = {"g.v": golden % "1", "c.v": ODD % "" + f"assign y = {expr}; assign z = 0; endmodule\n"}
    code, out = _run(monkeypatch, capsys, _write(tmp_path, files, "g.v", "c.v"), "--only", "L2", "--strict")
    assert code == 1 and "RESULT: INCOMPLETE" in out and "netlist of the golden of m" in out, out
    _is(tmp_path, {**files, "g.v": golden % "32'd1"}, "g.v", "c.v", SKIP, "does not do what its source does")


@needs_yosys
@needs_slang
@pytest.mark.parametrize("name", LIKE_SYNTHESIS)
def test_such_systemverilog_is_refused(tmp_path, name):
    """That is why Verilator may confirm SystemVerilog."""
    body, expr = LIKE_SYNTHESIS[name]
    files = {"g.sv": ODD % "reg" + "assign z = a inside {[3:5]};\n" + body + " endmodule\n",
             "c.v": ODD % "" + f"assign y = {expr}; assign z = a >= 3 && a <= 5; endmodule\n"}
    _is(tmp_path, files, "g.sv", "c.v", SKIP, "systemverilog.md, section 4")


@needs_yosys
@needs_slang
@needs_verilator
def test_enum_at_the_top_is_simulated(tmp_path):
    """A port and a parameter of an enum type, set from the manifest by its value."""
    golden = ("package p; typedef enum logic [3:0] {A = 0, B = 3, D = 9} e; endpackage\n"
              "module m #(parameter p::e K = p::A)(input p::e a, output logic [3:0] y);\n"
              "assign y = a inside {[3:5]} ? K : 0; endmodule\n")
    candidate = "module m #(parameter K = 0)(input [3:0] a, output [3:0] y); assign y = a >= 3 && a <= 5 ? K : 0; endmodule\n"
    res = _is(tmp_path, {"g.sv": golden, "c.v": candidate}, "g.sv", "c.v", PASS, module={"param_sets": [{"K": 9}]})
    assert not res.unchecked, res.items


@needs_yosys
@needs_slang
def test_assertion_does_not_stop_the_simulation(tmp_path):
    golden = ("module m(input logic clk, input logic [3:0] a, output logic [3:0] q);\n"
              "always_ff @(posedge clk) begin q <= a; assert (a != 9) else $fatal(1, \"bad\"); end endmodule\n")
    candidate = "module m(input clk, input [3:0] a, output reg [3:0] q); always @(posedge clk) q <= a; endmodule\n"
    res = _is(tmp_path, {"g.sv": golden, "c.v": candidate}, "g.sv", "c.v", PASS)
    assert not res.unchecked, res.items
    # One that does more is not dropped without a word.
    _is(tmp_path, {"g.sv": golden.replace("$fatal(1, \"bad\")", "q <= 1"), "c.v": candidate}, "g.sv", "c.v", SKIP)


def test_old_verilator_is_named(tmp_path, monkeypatch):
    monkeypatch.setattr(source_check, "_run", lambda *_, **__: "%Error: Invalid option: --sched-zero-delay\n")
    with pytest.raises(source_check.NotChecked, match="too old"):
        source_check._verilator([], [], [], lambda table: "", source_check.Plan([], {}), tmp_path)


# --- a difference that another proof found --------------------------------------
@needs_yosys
@pytest.mark.parametrize("bad", ({"param_sets": [{"W": 1.5}]}, {"wrapper": "none.v"}, {"configs": [{"W": 1}]}))
def test_proof_that_cannot_run_hides_no_difference(tmp_path, monkeypatch, capsys, bad):
    for expr, want in (("~d", "FAIL"), ("{d[3:1], d[0]}", "ERROR")):
        files = {"g.v": REGISTER % ("m", "d"), "c.v": REGISTER % ("m", expr)}
        for modules in ([{"name": "m"}, {"name": "m", **bad}], [{"name": "m", **bad}, {"name": "m"}]):
            res = formal_equiv.prove(_write(tmp_path, files, "g.v", "c.v", module=modules))
            assert res.status == FAIL and res.is_error() == (want == "ERROR"), res.items
            assert sum(d.startswith(COULD_NOT_RUN) for _, _, d in res.items) == 1, res.items


# --- names ----------------------------------------------------------------------
COUNTER = (USE + "entity %s is port(Clk, Rst, Go: in std_logic; Done: out std_logic); end;\n"
           "architecture Rtl of %s is signal Cnt: unsigned(3 downto 0) := \"0000\"; signal Busy: std_logic := '0'; begin\n"
           "process(Clk) begin if rising_edge(Clk) then if Rst = '1' then Cnt <= \"0000\"; Busy <= '0';\n"
           "elsif Busy = '0' then if Go = '1' then Busy <= '1'; Cnt <= \"0000\"; end if;\n"
           "elsif Cnt = 9 then Busy <= '0'; else Cnt <= Cnt + 1; end if; end if; end process;\n"
           "Done <= '1' when Busy = '1' and Cnt = 9 else '0'; end;\n")
COUNTER_V = ("module m(input Clk, Rst, Go, output Done); reg [3:0] Cnt = 0; reg Busy = 0;\n"
             "always @(posedge Clk) if (Rst) begin Cnt <= 0; Busy <= 0; end else if (!Busy) begin\n"
             "if (Go) begin Busy <= 1; Cnt <= 0; end end else if (Cnt == %d) Busy <= 0; else Cnt <= Cnt + 4'd1;\n"
             "assign Done = Busy && Cnt == 9; endmodule\n")


@needs_yosys
@needs_ghdl
@pytest.mark.parametrize("entity", ("m", "M"))
def test_names_of_vhdl_with_capitals_are_found(tmp_path, entity):
    """The entity, and the registers inside, by which the proof closes."""
    files = {"g.vhd": COUNTER % (entity, entity), "c.v": COUNTER_V % 9, "d.v": COUNTER_V % 8}
    _is(tmp_path, files, "g.vhd", "c.v", PASS)
    _is(tmp_path, files, "g.vhd", "d.v", FAIL)
    _is(tmp_path, files, "c.v", "g.vhd", PASS)


def test_only_names_without_a_double_get_other_letters():
    renames = formal_equiv._inner_case_renames({n: n for n in ("cnt", "busy", "state")},
                                               {n: n for n in ("Cnt", "busy", "State", "STATE")})
    assert renames == [("cnt", "Cnt")]


@needs_yosys
@pytest.mark.parametrize("end", ("gate", "gold"))
def test_signal_named_like_a_side_is_compared(tmp_path, end):
    """`en` beside `en_gate`: Yosys gives that name to one side of `en`."""
    text = (f"module m(input clk, en, en_{end}, d, output reg q, output q_{end}); reg t, t_{end};\n"
            f"always @(posedge clk) begin if (en & en_{end}) q <= d; t <= d; t_{end} <= %s; end\n"
            f"assign q_{end} = %s; endmodule\n")
    good = {"g.v": text % ("t", f"t_{end}"), "c.v": text % ("t & 1'b1", f"t_{end}")}
    _is(tmp_path, good, "g.v", "c.v", PASS)
    for wrong in (text % ("~t", f"t_{end}"), text % ("t", f"~t_{end}"),
                  text.replace(f"(en & en_{end})", f"(en & ~en_{end})") % ("t", f"t_{end}")):
        _is(tmp_path, {**good, "c.v": wrong}, "g.v", "c.v", FAIL)


RECORD = (USE + "entity m is port(clk, rst, v: in std_logic; o: out std_logic); end;\narchitecture r of m is\n"
          "type regs is record cnt: unsigned(2 downto 0); dat: unsigned(1 downto 0); end record;\n"
          "constant first: regs := (\"000\", \"00\"); signal r, rin: regs := first; begin\n"
          "process(r, rst, v) variable x: regs; begin x := r; if v = '1' then x.cnt := r.cnt + 1;\n"
          "if r.cnt = 7 then x.dat := r.dat + 1; end if; end if; if rst = '1' then x := first; end if; rin <= x; end process;\n"
          "process(clk) begin if rising_edge(clk) then r <= rin; end if; end process;\n"
          "o <= '1' when r.cnt = 7 and r.dat = %d else '0'; end;\n")


@needs_yosys
@needs_ghdl
def test_record_style_closes_with_a_wire_of_its_name(tmp_path):
    """What rules/vhdl_to_verilog.md says of a record of registers."""
    candidate = ("module m(input clk, rst, v, output o); reg [2:0] cnt = 0; reg [1:0] dat = 0; wire [4:0] r = {dat, cnt};\n"
                 "always @(posedge clk) if (rst) begin cnt <= 0; dat <= 0; end else if (v) begin cnt <= cnt + 3'd1;\n"
                 "if (cnt == 7) dat <= dat + 2'd1; end assign o = cnt == 7 && dat == 3; endmodule\n")
    for last, want in ((3, PASS), (0, FAIL)):
        _is(tmp_path, {"g.vhd": RECORD % last, "c.v": candidate}, "g.vhd", "c.v", want, module={})


@needs_yosys
@pytest.mark.parametrize("state", ("a", "s", "zz"))
def test_inverted_output_is_found(tmp_path, state):
    """Where the output and a register are one net, the two sides of a proof may be tied in
    a loop (`y = ~y`), which has no solution and so no counterexample."""
    text = (f"module m(input clk, rst, d, output y, output z); reg {state}; always @(posedge clk)\n"
            f"if (rst) {state} <= 0; else if (d) {state} <= ~{state}; assign y = %s; assign z = d; endmodule\n")
    for golden, candidate, want in ((f"~{state}", state, FAIL), (state, f"~{state}", FAIL),
                                    (f"~{state}", f"{state} ? 1'b0 : 1'b1", PASS), (state, f"{state} == 1'b1", PASS)):
        _is(tmp_path, {"g.v": text % golden, "c.v": text % candidate}, "g.v", "c.v", want)


@needs_yosys
def test_inverted_wire_is_found(tmp_path):
    """As above, on Yosys 0.72 too: `any` is `~g`, or `g` in the wrong translation."""
    text = ("module m(input clk, rst, input [1:0] b, output [1:0] y, v); reg [1:0] g = 0; wire [1:0] t, any, s;\n"
            "assign t = %s; assign any = (t ? g : ~g); assign s = ~any; assign y = any; assign v = g;\n"
            "always @(posedge clk) if (rst) g <= 0; else g <= s ^ b; endmodule\n")
    for candidate, want in (("~(g ^ g)", FAIL), ("g & ~g", PASS)):
        _is(tmp_path, {"g.v": text % "g ^ g", "c.v": text % candidate}, "g.v", "c.v", want)
