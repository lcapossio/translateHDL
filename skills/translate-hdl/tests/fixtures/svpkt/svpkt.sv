// SPDX-License-Identifier: MIT
// Copyright (C) 2026 Leonardo Capossio - bard0 design
// Author: Leonardo Capossio - bard0 design - hello@bard0.com
// SystemVerilog golden for the self-tests: package, enum FSM, packed struct
// port, interface with modports, generate scopes and a typed parameter.
package svpkt_pkg;
    typedef enum logic [1:0] {IDLE = 2'd0, BUSY = 2'd1, DONE = 2'd2} state_t;
    typedef struct packed {
        logic       valid;
        logic [3:0] data;
    } beat_t;
endpackage

interface svpkt_if #(parameter int W = 8) (input logic clk);
    logic         clear;
    logic         add;
    logic [W-1:0] acc;
    modport ctl (output clear, add, input acc);
    modport dp  (input clk, clear, add, output acc);
endinterface

module svpkt_acc #(parameter int W = 8) (svpkt_if.dp bus, input logic [3:0] data);
    logic [W-1:0] acc = '0;
    always_ff @(posedge bus.clk) begin
        if (bus.clear)    acc <= '0;
        else if (bus.add) acc <= acc + W'(data);
    end
    assign bus.acc = acc;
endmodule

module svpkt import svpkt_pkg::*; #(
    parameter int W = 8
) (
    input  logic         clk,
    input  logic         rst,
    input  beat_t        beat,
    input  logic         ack,
    output logic [W-1:0] sum,
    output logic         done,
    output logic [1:0]   lane
);
    state_t state = IDLE;
    state_t next;

    svpkt_if #(.W(W)) bus (.clk(clk));
    svpkt_acc #(.W(W)) acc_i (.bus(bus), .data(beat.data));

    always_comb begin
        next = state;
        unique case (state)
            IDLE:    if (beat.valid) next = BUSY;
            BUSY:    if (beat.valid && beat.data == 4'hF) next = DONE;
            DONE:    if (ack) next = IDLE;
            default: next = IDLE;
        endcase
        if (rst) next = IDLE;
    end

    always_ff @(posedge clk) state <= next;

    assign bus.clear = rst || (state == DONE && ack);
    assign bus.add   = beat.valid && state != DONE;
    assign sum       = bus.acc;
    assign done      = state == DONE;

    for (genvar i = 0; i < 2; i++) begin : gen_lane
        logic hist = 1'b0;
        always_ff @(posedge clk) hist <= beat.data[i];
        assign lane[i] = hist;
    end
endmodule
