// SPDX-License-Identifier: MIT
// translateHDL self-test: a top whose logic sits in a parameterized submodule.
// L4 must count the flattened design by top name; picking the first module in
// `stat -json` (here the $paramod leaf, or the glue-only top) is wrong.
module hier_leaf #(parameter W = 4) (
    input  wire         clk,
    input  wire         rst_n,
    input  wire [W-1:0] d,
    output reg  [W-1:0] q
);
    always @(posedge clk or negedge rst_n)
        if (!rst_n) q <= {W{1'b0}};
        else        q <= q + d;
endmodule

module hier #(parameter W = 4) (
    input  wire         clk,
    input  wire         rst_n,
    input  wire [W-1:0] d,
    output wire [W-1:0] q
);
    hier_leaf #(.W(W)) u_leaf (.clk(clk), .rst_n(rst_n), .d(d), .q(q));
endmodule
