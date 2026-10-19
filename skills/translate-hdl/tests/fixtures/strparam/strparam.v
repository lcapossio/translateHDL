// SPDX-License-Identifier: MIT
// translateHDL self-test: a string parameter selects the logic. The manifest
// sets MODE="ADD" (not the default), so a run that silently ignores string
// parameters elaborates the default "XOR" branch on both sides.
module strparam #(
    parameter MODE = "XOR",
    parameter W    = 4
) (
    input  wire         clk,
    input  wire         rst_n,
    input  wire [W-1:0] d,
    output reg  [W-1:0] q
);
    always @(posedge clk or negedge rst_n)
        if (!rst_n)              q <= {W{1'b0}};
        else if (MODE == "ADD")  q <= q + d;
        else                     q <= q ^ d;
endmodule
