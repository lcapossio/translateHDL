-- SPDX-License-Identifier: MIT
-- Copyright (C) 2026 Leonardo Capossio - bard0 design
-- Author: Leonardo Capossio - bard0 design - hello@bard0.com
-- Faithful VHDL translation of svpkt.sv.
library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

entity svpkt is
    generic (
        W : integer := 8
    );
    port (
        clk  : in  std_logic;
        rst  : in  std_logic;
        beat : in  std_logic_vector(4 downto 0);  -- valid & data(3 downto 0)
        ack  : in  std_logic;
        sum  : out std_logic_vector(W-1 downto 0);
        done : out std_logic;
        lane : out std_logic_vector(1 downto 0)
    );
end entity svpkt;

architecture rtl of svpkt is
    constant ST_IDLE : std_logic_vector(1 downto 0) := "00";
    constant ST_BUSY : std_logic_vector(1 downto 0) := "01";
    constant ST_DONE : std_logic_vector(1 downto 0) := "10";

    alias beat_valid : std_logic is beat(4);
    alias beat_data  : std_logic_vector(3 downto 0) is beat(3 downto 0);

    signal state   : std_logic_vector(1 downto 0) := ST_IDLE;
    signal bus_acc : unsigned(W-1 downto 0) := (others => '0');
begin
    process (clk) is
    begin
        if rising_edge(clk) then
            case state is
                when ST_IDLE => if beat_valid = '1' then state <= ST_BUSY; end if;
                when ST_BUSY =>
                    if beat_valid = '1' and beat_data = "1111" then state <= ST_DONE; end if;
                when ST_DONE => if ack = '1' then state <= ST_IDLE; end if;
                when others  => state <= ST_IDLE;
            end case;
            if rst = '1' then
                state <= ST_IDLE;
            end if;

            if rst = '1' or (state = ST_DONE and ack = '1') then
                bus_acc <= (others => '0');
            elsif beat_valid = '1' and state /= ST_DONE then
                bus_acc <= bus_acc + unsigned(beat_data);
            end if;
        end if;
    end process;

    sum  <= std_logic_vector(bus_acc);
    done <= '1' when state = ST_DONE else '0';

    gen_lane : for i in 0 to 1 generate
        signal hist : std_logic := '0';
    begin
        process (clk) is
        begin
            if rising_edge(clk) then
                hist <= beat_data(i);
            end if;
        end process;
        lane(i) <= hist;
    end generate gen_lane;
end architecture rtl;
