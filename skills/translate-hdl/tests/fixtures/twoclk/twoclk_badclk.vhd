-- SPDX-License-Identifier: MIT
-- Copyright (C) 2026 Leonardo Capossio - bard0 design
-- Author: Leonardo Capossio - bard0 design - hello@bard0.com
-- BROKEN on purpose: mem is written by clk_a instead of clk_b. Every
-- flop still computes the same function, so only a clock-aware proof sees it.

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

entity twoclk is
    generic ( W : integer := 4 );
    port (
        clk_a : in  std_logic;
        clk_b : in  std_logic;
        rst_n : in  std_logic;
        d     : in  std_logic_vector(W-1 downto 0);
        q     : out std_logic_vector(W-1 downto 0)
    );
end entity twoclk;

architecture rtl of twoclk is
    signal a_r : std_logic_vector(W-1 downto 0);
begin
    process (clk_a, rst_n)
    begin
        if rst_n = '0' then
            a_r <= (others => '0');
        elsif rising_edge(clk_a) then
            a_r <= not d;
        end if;
    end process;

    gen_b : if W > 1 generate
        type mem_t is array (0 to 1) of std_logic_vector(W-1 downto 0);
        signal mem : mem_t;
    begin
        process (clk_a)
        begin
            if rising_edge(clk_a) then
                mem(to_integer(unsigned(d(0 downto 0)))) <= a_r;
            end if;
        end process;
        q <= mem(to_integer(unsigned(d(1 downto 1))));
    end generate gen_b;
end architecture rtl;
