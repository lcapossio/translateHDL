// SPDX-License-Identifier: MIT
// translateHDL self-test: WRONG on purpose - y follows b, not a.
module inout_t (inout a, inout b, output y);
    assign y = b;
endmodule
