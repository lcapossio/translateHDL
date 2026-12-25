// SPDX-License-Identifier: MIT
// Copyright (C) 2026 Leonardo Capossio - bard0 design
// Author: Leonardo Capossio - bard0 design - hello@bard0.com
// SystemVerilog translation of counter.vhd (SystemVerilog as the target).
`timescale 1ns / 1ps

module counter #(
    parameter int WIDTH = 8
) (
    input  logic             clk,
    input  logic             rst,
    input  logic             en,
    output logic [WIDTH-1:0] count
);
    logic [WIDTH-1:0] cnt = '0;

    always_ff @(posedge clk) begin
        if (rst)     cnt <= '0;
        else if (en) cnt <= cnt + 1'b1;
    end

    assign count = cnt;
endmodule
