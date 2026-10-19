// SPDX-License-Identifier: MIT
// translateHDL self-test: two outputs, \a.b and a_b, unescape to one name.
// The candidate has only a_b; Yosys renamed the golden \a.b to a_b_1, which
// paired with a candidate internal wire, so one output was never compared.
module portclash (
    input  wire a,
    input  wire b,
    output wire \a.b ,
    output wire a_b
);
    assign \a.b = a;
    assign a_b = b;
endmodule
