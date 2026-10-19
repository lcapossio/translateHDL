// SPDX-License-Identifier: MIT
// translateHDL self-test: y follows a. The bad twin swaps the directions.
module portdir (
    input  wire a,
    output wire y
);
    assign y = a;
endmodule
