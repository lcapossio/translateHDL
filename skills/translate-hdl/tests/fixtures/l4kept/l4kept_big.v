// SPDX-License-Identifier: MIT
// translateHDL self-test: the same top around a kept leaf with more cells.
(* keep_hierarchy = 1 *)
module l4kept_leaf (input [3:0] a, output y);
    assign y = (a[0] & a[1]) | (a[2] & a[3]);
endmodule

module l4kept (input [3:0] a, output y);
    l4kept_leaf u (.a(a), .y(y));
endmodule
