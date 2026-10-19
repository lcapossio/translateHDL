// SPDX-License-Identifier: MIT
// translateHDL self-test: a string parameter whose value reads as an integer.
// MODE="1" must reach Verilog as the string "1"; coerced to the integer 1 it
// never equals "1" and the golden takes the b branch.
module numstr #(
    parameter MODE = "0",
    parameter TAG  = "OFF"
) (
    input  wire a,
    input  wire b,
    output wire y
);
    assign y = (MODE == "1") ? a : b;
endmodule
