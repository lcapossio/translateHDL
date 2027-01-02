# SPDX-License-Identifier: MIT
# Copyright (C) 2027 Leonardo Capossio - bard0 design
# Author: Leonardo Capossio - bard0 design - hello@bard0.com
"""Both sides get the value that the manifest says, as what their parameter is, or none does."""

from __future__ import annotations

import formal_equiv
import iface_check
import languages
import properties
import pytest
import source_check
from _common import FAIL, PASS, have
from test_what_is_compared import USE, _is, _run, _write, needs_ghdl, needs_slang_now, needs_yosys

LESS = {"v": "module m #(parameter K = %s)(input signed [7:0] a, output y); assign y = a < K; endmodule\n",
        "sv": "module m #(parameter int K = %s)(input logic signed [7:0] a, output logic y); assign y = a < K; endmodule\n",
        "vhd": USE + "entity m is generic (K: integer := %s); port (a: in signed(7 downto 0); y: out std_logic); end;\n"
               "architecture r of m is begin y <= '1' when a < K else '0'; end;\n"}


def _can_read(*kinds: str) -> None:
    if "sv" in kinds:
        needs_slang_now()
    if "vhd" in kinds and not have("ghdl"):
        pytest.skip("needs ghdl")


@needs_yosys
@pytest.mark.parametrize(("one", "two"), (("v", "v"), ("v", "vhd"), ("vhd", "v"), ("v", "sv"), ("sv", "vhd")))
def test_negative_value_keeps_its_sign(tmp_path, one, two):
    _can_read(one, two)
    files = {f"g.{one}": LESS[one] % 0, f"c.{two}": LESS[two] % 9}
    res = _is(tmp_path, files, f"g.{one}", f"c.{two}", PASS, module={
        # A wider one than `a` is cut to its width by some builds of GHDL, and slang refuses the last.
        "param_sets": [{"K": -3}, {"K": 5}, {"K": -128}, *([{"K": -2**31}] if (one, two) == ("v", "v") else [])]})
    assert not res.unchecked, res.unchecked
    _is(tmp_path, files, f"g.{one}", f"c.{two}", FAIL, "counterexample", module={
        "configs": [{"golden": {"K": -3}, "candidate": {"K": -4}}]})


@needs_yosys
def test_negative_value_beside_others(tmp_path):
    """With a submodule and a string: the parent that sets them must not stay."""
    text = ("module sub #(parameter A = 1)(input signed [7:0] a, output y); assign y = a %s A; endmodule\n"
            "module m #(parameter K = 1, S = \"no\", W = 2)(input signed [7:0] a, output [W-1:0] y);\n"
            "sub #(.A(K)) s(a, y[0]); generate if (S == \"yes\") assign y[W-1:1] = a; else assign y[W-1:1] = ~a; endgenerate endmodule\n")
    files = {"g.v": text % "<", "same.v": text.replace("a %s A", "!(a %s A)") % ">=", "not.v": text % "<="}
    module = {"param_sets": [{"K": -3, "S": "yes", "W": 4}]}
    _is(tmp_path, files, "g.v", "same.v", PASS, module=module)
    _is(tmp_path, files, "g.v", "not.v", FAIL, module=module)


INVERT = {"boolean": ("false", "if EN"), "std_logic": ("'0'", "if EN = '1'"), "bit": ("'0'", "if EN = '1'"),
          "integer": ("0", "if EN = 1"), "flag": ("false", "if EN")}


@needs_yosys
@needs_ghdl
@pytest.mark.parametrize("kind", INVERT)
@pytest.mark.parametrize("value", (1, True, 0, False))
def test_generic_of_two_values_is_set(tmp_path, kind, value):
    default, test = INVERT[kind]
    other = "package p is subtype flag is boolean; end;\n"
    vhdl = (other + USE + f"use work.p.all;\nentity m is generic (EN: {kind} := {default}); port (a: in std_logic; y: out std_logic); end;\n"
            f"architecture r of m is begin g: {test} generate y <= not a; end generate; h: if not ({test[3:]}) generate y <= a; end generate; end;\n")
    files = {"g.vhd": vhdl, "c.v": "module m #(parameter EN = 0)(input a, output y); assign y = EN ? ~a : a; endmodule\n",
             "n.v": "module m #(parameter EN = 0)(input a, output y); assign y = EN ? a : ~a; endmodule\n"}
    res = _is(tmp_path, files, "g.vhd", "c.v", PASS, module={"param_sets": [{"EN": value}]})
    assert not res.unchecked, res.unchecked
    _is(tmp_path, files, "g.vhd", "n.v", FAIL, module={"param_sets": [{"EN": value}]})


def test_generic_takes_only_what_it_can_hold():
    kinds = {"b": "boolean", "l": "bit", "v": "array", "n": "integer"}
    assert languages.ghdl_generic_args({"B": 1, "L": False, "n": -3}, kinds) == ["-gB=true", "-gL='0'", "-gn=-3"]
    for params in ({"B": 2}, {"L": -1}, {"V": 1010}, {"B": "true"}):
        with pytest.raises(ValueError, match="parameter"):
            languages.ghdl_generic_args(params, kinds)


@needs_yosys
@pytest.mark.parametrize("value", ("08", "8", "8'hFF"))
@pytest.mark.parametrize("kind", ("v", "sv"))
def test_number_given_as_text_is_refused(tmp_path, value, kind):
    """YAML reads `W: 08` as text, which would be the code of its two letters on both sides."""
    _can_read(kind)
    text = "module m #(parameter %sW = 8)(input [31:0] a, output [31:0] y); assign y = a + W%s; endmodule\n"
    for typ in ("", "[15:0] ") if kind == "v" else ("", "int ", "logic [15:0] "):
        files = {f"g.{kind}": text % (typ, ""), f"c.{kind}": text % (typ, " + 0")}
        res = formal_equiv.prove(_write(tmp_path, files, f"g.{kind}", f"c.{kind}", module={"param_sets": [{"W": value}]}))
        assert res.is_error() and "W=" in str(res.items), (typ, res.items)


@needs_yosys
def test_number_given_as_text_is_refused_for_properties_too(tmp_path):
    text = "module m #(parameter W = 8)(input [7:0] a); always @* assert (a < 1 << W); endmodule\n"
    for value, want in ((8, PASS), ("08", FAIL)):
        man = _write(tmp_path, {"g.v": text}, "g.v", "g.v", properties={
            "enabled": True, "single_clock": True, "mode": "bmc", "depth": 3,
            "modules": [{"name": "m", "expect_asserts": 1, "param_sets": [{"W": value}]}]})
        res = properties.check(man)
        assert ("W='08'" in str(res.items)) == (want == FAIL) and res.is_error() == (want == FAIL), res.items


@needs_yosys
@pytest.mark.parametrize("kind", ("v", "sv"))
def test_text_is_set_where_the_default_is_text(tmp_path, kind):
    _can_read(kind)
    text = ("module m #(parameter %s)(input a, output y); generate if (S == \"08\") assign y = a;"
            " else assign y = ~a; endgenerate endmodule\n")
    defaults = ['S = "no"', 'S = ""', 'D = "no", parameter S = D'] + (['string S = "no"'] if kind == "sv" else [])
    for default in defaults:
        files = {f"g.{kind}": text % default, "c.v": "module m #(parameter S = \"x\")(input a, output y); assign y = a; endmodule\n"}
        _is(tmp_path, files, f"g.{kind}", "c.v", PASS, module={"param_sets": [{"S": "08"}]})


@needs_yosys
@needs_ghdl
def test_port_range_from_a_generic_is_simulated(tmp_path):
    text = (USE + "package p is constant K: integer := 3; end;\n" + USE + "use work.p.all;\n"
            "entity m is generic (N: positive := 10); port (clk: in std_logic; i: in integer range 0 to 2**K - 1;\n"
            "cnt: out integer range 0 to N - 1; neg: out integer range -N to (N + 1) / 2); end;\n"
            "architecture r of m is signal c: integer range 0 to N - 1 := 0; begin process (clk) begin if rising_edge(clk) then\n"
            "if c = N - 1 then c <= 0; else c <= c + 1; end if; end if; end process; cnt <= c; neg <= %s; end;\n")
    files = {"g.vhd": text % "-c when i > 3 else 0", "c.vhd": text % "0 - c when i >= 4 else 0"}
    for params in ({}, {"N": 5}, {"n": 16}):
        res = _is(tmp_path, files, "g.vhd", "c.vhd", PASS, module={"param_sets": [params]})
        assert not res.unchecked, (params, res.unchecked)


@needs_ghdl
def test_range_that_only_a_function_knows_is_not_guessed(tmp_path):
    text = (USE + "package p is function f(a: integer) return integer; end;\npackage body p is function f(a: integer) return integer is\n"
            "begin return a + 1; end; end;\n" + USE + "use work.p.all;\nentity m is generic (N: integer := 2);\n"
            "port (a: in integer range 0 to f(N); b: in integer range 0 to N * (2 + 1); y: out std_logic); end;\n"
            "architecture r of m is begin y <= '1'; end;\n")
    (tmp_path / "m.vhd").write_text(text, encoding="utf-8")
    ports = source_check._vhdl_ports(tmp_path, ["m.vhd"], "m", "08", {"N": 4})
    assert ports["a"][1] is None and ports["b"][1].limits == (0, 12), ports


def test_other_parameters_are_named(tmp_path, monkeypatch, capsys):
    """In a remark: real numbers in VHDL are integers in Verilog, and that is no fault."""
    vhdl = USE + "entity m is generic (N: integer := 8; G: real := 1.0); port (a: in std_logic); end;\n"
    files = {"g.vhd": vhdl + "architecture r of m is begin end;\n",
             "same.v": "module m #(parameter N = 8, G = 1)(input a); endmodule\n",
             "other.v": "module m #(parameter N = 4, EXTRA = 1)(input a); endmodule\n"}
    res = iface_check.check(_write(tmp_path, files, "g.vhd", "same.v"))
    assert res.status == PASS and "parameters" not in str(res.items), res.items
    _, out = _run(monkeypatch, capsys, _write(tmp_path, files, "g.vhd", "other.v"), "--only", "L0")
    assert "FAIL" not in out and "NOTE: only the golden has G; only the candidate has EXTRA; the default of N is 8" in out, out


PADDED = ("module m #(parameter %s DEVICE = \"7SERIES\")(input [7:0] a, output [7:0] y);\n"
          "generate if (DEVICE == \"ULTRASCALE\") assign y = %s; else assign y = a; endgenerate endmodule\n")


@needs_yosys
@pytest.mark.parametrize("size", ("", "[95:0]", "[8*16:1]"))
def test_text_in_a_larger_parameter_is_text(tmp_path, size):
    """Yosys pads such a default, and keeps no mark that it was a text."""
    files = {"g.v": PADDED % (size, "a + 1"), "same.v": PADDED % (size, "1 + a"), "other.v": PADDED % (size, "a + 2")}
    for value, other in (("ULTRASCALE", FAIL), ("7SERIES", PASS)):
        module = {"param_sets": [{"DEVICE": value}]}
        _is(tmp_path, files, "g.v", "same.v", PASS, module=module)
        _is(tmp_path, files, "g.v", "other.v", other, module=module)


def test_what_is_a_number_and_what_a_text():
    bits = {text: "".join(f"{ord(c):08b}" for c in text).zfill(96) for text in ("7SERIES", "FAST", "A")}
    assert languages._is_padded_text(bits["7SERIES"]) and languages._is_padded_text(bits["FAST"])
    assert not languages._is_padded_text(bits["A"]) and not languages._is_padded_text("0" * 96)
    assert not languages._is_padded_text(f"{8:032b}") and not languages._is_padded_text("x" * 32)
    for text in ("08", "1e1", "8'hFF", "'b01", "0x1F", "-3", "1_000", "1.5"):
        assert languages._NUMBER.fullmatch(text), text
    for text in ("7SERIES", "FAST", "a.hex", "1a", "x"):
        assert not languages._NUMBER.fullmatch(text), text
