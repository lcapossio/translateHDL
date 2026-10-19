// SPDX-License-Identifier: MIT
// translateHDL self-test: top `l4case` around a kept child named `L4case`.
module l4case (input a, output y);
    wire z;
    L4case u (.a(a), .y(z));
    assign y = z;
endmodule

(* keep_hierarchy = 1 *)
module L4case (input a, output y);
    assign y = a;
endmodule
