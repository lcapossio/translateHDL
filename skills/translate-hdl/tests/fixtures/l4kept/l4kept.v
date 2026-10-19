// SPDX-License-Identifier: MIT
// translateHDL self-test: a kept leaf (flatten leaves it) under a glue top.
(* keep_hierarchy = 1 *)
module l4kept_leaf (input [3:0] a, output y);
    assign y = &a;
endmodule

module l4kept (input [3:0] a, output y);
    l4kept_leaf u (.a(a), .y(y));
endmodule
