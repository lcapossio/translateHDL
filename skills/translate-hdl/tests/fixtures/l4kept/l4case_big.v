// SPDX-License-Identifier: MIT
// translateHDL self-test: as l4case.v, with one more cell in the top.
module l4case (input a, output y);
    wire z;
    L4case u (.a(a), .y(z));
    assign y = ~z;
endmodule

(* keep_hierarchy = 1 *)
module L4case (input a, output y);
    assign y = a;
endmodule
