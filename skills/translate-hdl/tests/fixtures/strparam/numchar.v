// SPDX-License-Identifier: MIT
// translateHDL self-test: integer MODE; y is 1 only for MODE == 10 (LF).
module numplus #(
    parameter integer MODE = 0
) (
    output wire y
);
    assign y = (MODE == 10);
endmodule
