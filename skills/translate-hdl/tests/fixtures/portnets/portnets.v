// SPDX-License-Identifier: MIT
// translateHDL self-test: a submodule output the parent never reads.
// pn_leaf's cnt is state that also leaves the module; pn_mid ties it to a wire
// it never reads. GHDL then leaves that instance output unconnected and
// declares a dangling parent-level net u_l_cnt, which after flatten +
// `rename -unescape` used to steal the name of the flattened register
// u_l.cnt, so the register never paired. One level further down (pn_top) the
// same collision made Yosys 0.63 assert in `rename -unescape`.
module pn_leaf (
    input  wire       clk,
    input  wire       rst_n,
    input  wire [3:0] d,
    output reg  [3:0] cnt,
    output reg        hit
);
    always @(posedge clk or negedge rst_n)
        if (!rst_n) begin
            cnt <= 4'd0;
            hit <= 1'b0;
        end else begin
            cnt <= cnt + d;
            hit <= (cnt == 4'd3);
        end
endmodule

module pn_mid (
    input  wire       clk,
    input  wire       rst_n,
    input  wire [3:0] d,
    output wire       hit
);
    wire [3:0] l_cnt;   // never read
    pn_leaf u_l (.clk(clk), .rst_n(rst_n), .d(d), .cnt(l_cnt), .hit(hit));
endmodule

module pn_top (
    input  wire       clk,
    input  wire       rst_n,
    input  wire [3:0] d,
    output wire       hit
);
    pn_mid u_m (.clk(clk), .rst_n(rst_n), .d(d), .hit(hit));
endmodule
