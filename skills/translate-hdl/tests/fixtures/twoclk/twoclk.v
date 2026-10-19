// SPDX-License-Identifier: MIT
// Copyright (C) 2026 Leonardo Capossio - bard0 design
// Author: Leonardo Capossio - bard0 design - hello@bard0.com
// Two-clock golden for the clock-model and name-pairing self-tests: a clk_a
// register feeding a small clk_b RAM that lives inside a named generate block
// (its name differs between front ends: gen_b.mem vs gen_b_mem), plus a
// function (whose `input` must not be read as a module port by L0).
module twoclk #(
    parameter W = 4
)(
    input  wire         clk_a,
    input  wire         clk_b,
    input  wire         rst_n,
    input  wire [W-1:0] d,
    output wire [W-1:0] q
);
    function [W-1:0] inv;
        input [W-1:0] x;
        begin
            inv = ~x;
        end
    endfunction

    reg [W-1:0] a_r;
    always @(posedge clk_a or negedge rst_n) begin
        if (!rst_n) a_r <= {W{1'b0}};
        else        a_r <= inv(d);
    end

    generate
        if (W > 1) begin : gen_b
            reg [W-1:0] mem [0:1];
            always @(posedge clk_b) mem[d[0]] <= a_r;
            assign q = mem[d[1]];
        end
    endgenerate
endmodule
