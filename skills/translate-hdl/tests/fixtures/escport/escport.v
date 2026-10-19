// SPDX-License-Identifier: MIT
// translateHDL self-test: an escaped output port whose name looks like a
// generate wrapper scope (genblk1.g...), beside a kept internal wire that
// unescapes to the candidate's port name. The candidate's y is the internal
// wire, not this output, so the pair is not equivalent.
module escport (
    input  wire a,
    output wire \genblk1.g.a_b_c
);
    (* keep *) wire \g_a.b.c = a;
    assign \genblk1.g.a_b_c = ~a;
endmodule
