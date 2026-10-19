// SPDX-License-Identifier: MIT
// translateHDL self-test: integer MODE; y is 1 only for MODE == 1.
module numplus #(
    parameter integer MODE = 0
) (
    output wire y
);
    assign y = (MODE == 1);
endmodule
