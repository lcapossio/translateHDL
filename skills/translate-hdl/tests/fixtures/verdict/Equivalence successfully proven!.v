// SPDX-License-Identifier: MIT
// translateHDL self-test: this file's name is the induction verdict text.
// Yosys prints it while parsing, so a verdict read from the whole log saw a
// proof that never happened. y rises 255 clocks after power-up.
module verdict (
    input  wire clk,
    output wire y
);
    reg [7:0] q = 8'd0;
    always @(posedge clk) q <= q + 8'd1;
    assign y = (q == 8'd255);
endmodule
