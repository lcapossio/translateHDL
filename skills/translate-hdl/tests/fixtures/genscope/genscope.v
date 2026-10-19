// SPDX-License-Identifier: MIT
// translateHDL self-test: state inside an `if / else if / else` chain of named
// generate blocks. Yosys names the first branch gen_a.* but wraps the later
// ones in an implicit genblk1 scope (genblk1.gen_b.*, genblk1.gen_c.*, and
// genblk1.gen_b.genblk1.gen_y.* one level further down), while GHDL names the
// VHDL twin gen_b_*. The accumulator cnt is only visible through the
// registered compare hit, so the proof needs cnt to pair.
module gs #(
    parameter integer SEL = 1,
    parameter integer SUB = 1
) (
    input  wire       clk,
    input  wire       rst_n,
    input  wire [3:0] d,
    output wire       hit
);
    generate
        if (SEL == 0) begin : gen_a
            reg [3:0] cnt;
            reg       h;
            always @(posedge clk or negedge rst_n)
                if (!rst_n) begin cnt <= 4'd0; h <= 1'b0; end
                else begin cnt <= cnt + d; h <= (cnt == 4'd3); end
            assign hit = h;
        end else if (SEL == 1) begin : gen_b
            if (SUB == 0) begin : gen_x
                reg [3:0] cnt;
                reg       h;
                always @(posedge clk or negedge rst_n)
                    if (!rst_n) begin cnt <= 4'd0; h <= 1'b0; end
                    else begin cnt <= cnt - d; h <= (cnt == 4'd3); end
                assign hit = h;
            end else begin : gen_y
                reg [3:0] cnt;
                reg       h;
                always @(posedge clk or negedge rst_n)
                    if (!rst_n) begin cnt <= 4'd0; h <= 1'b0; end
                    else begin cnt <= cnt ^ d; h <= (cnt == 4'd3); end
                assign hit = h;
            end
        end else begin : gen_c
            reg [3:0] cnt;
            reg       h;
            always @(posedge clk or negedge rst_n)
                if (!rst_n) begin cnt <= 4'd0; h <= 1'b0; end
                else begin cnt <= cnt + d + 4'd1; h <= (cnt == 4'd3); end
            assign hit = h;
        end
    endgenerate
endmodule
