// SPDX-License-Identifier: MIT
// translateHDL self-test: L2 base case. A free-running counter with an
// initial value and no reset; y only rises when the counter reaches 255.
// The bad twin starts the counter at 1, so y rises one clock early, 254
// clocks after power-up: far beyond any induction depth.
module initval (
    input  wire clk,
    output wire y
);
    generate if (1) begin : g
        reg [7:0] r = 8'd0;
        always @(posedge clk) r <= r + 8'd1;
    end endgenerate
    assign y = (g.r == 8'd255);
endmodule
