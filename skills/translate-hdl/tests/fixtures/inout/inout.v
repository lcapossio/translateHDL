// SPDX-License-Identifier: MIT
// translateHDL self-test: y follows the inout pin a.
module inout_t (inout a, inout b, output y);
    assign y = a;
endmodule
