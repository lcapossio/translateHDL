// SPDX-License-Identifier: MIT
// translateHDL self-test: an uninitialised flop loaded with a constant. It
// starts at 0 (the L2 power-up semantics) and is 1 from the first clock;
// opt used to fold it into the constant before zinit could start it at 0.
module constff (
    input  wire c,
    output reg  y
);
    always @(posedge c) y <= 1'b1;
endmodule
