// SPDX-License-Identifier: MIT
// Copyright (C) 2026 Leonardo Capossio - bard0 design
// Author: Leonardo Capossio - bard0 design - hello@bard0.com
// BROKEN on purpose: equals svpkt.sv at W = 8, one too many per beat otherwise.
module svpkt #(
    parameter W = 8
) (
    input  wire         clk,
    input  wire         rst,
    input  wire [4:0]   beat,      // {valid, data[3:0]}
    input  wire         ack,
    output wire [W-1:0] sum,
    output wire         done,
    output wire [1:0]   lane
);
    localparam [1:0] IDLE = 2'd0, BUSY = 2'd1, DONE = 2'd2;

    wire       beat_valid = beat[4];
    wire [3:0] beat_data  = beat[3:0];

    reg [1:0]   state;
    reg [1:0]   next;
    reg [W-1:0] bus_acc;
    initial begin
        state   = IDLE;
        bus_acc = {W{1'b0}};
    end

    always @* begin
        next = state;
        case (state)
            IDLE:    if (beat_valid) next = BUSY;
            BUSY:    if (beat_valid && beat_data == 4'hF) next = DONE;
            DONE:    if (ack) next = IDLE;
            default: next = IDLE;
        endcase
        if (rst) next = IDLE;
    end

    wire bus_clear = rst || (state == DONE && ack);
    wire bus_add   = beat_valid && state != DONE;

    always @(posedge clk) begin
        state <= next;
        if (bus_clear)    bus_acc <= {W{1'b0}};
        else if (bus_add) bus_acc <= bus_acc + beat_data + (W != 8);
    end

    assign sum  = bus_acc;
    assign done = state == DONE;

    genvar i;
    generate
        for (i = 0; i < 2; i = i + 1) begin : gen_lane
            reg hist;
            initial hist = 1'b0;
            always @(posedge clk) hist <= beat_data[i];
            assign lane[i] = hist;
        end
    endgenerate
endmodule
