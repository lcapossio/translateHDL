// SPDX-License-Identifier: MIT
// translateHDL self-test: a golden yosys cannot read (the `endmodule` is
// missing). L2 must report that it could not run, never a divergence.
module pn_top (
    input  wire       clk,
    input  wire       rst_n,
    input  wire [3:0] d,
    output reg        hit
);
    always @(posedge clk or negedge rst_n)
        if (!rst_n) hit <= 1'b0;
        else        hit <= (d == 4'd3);
