-- SPDX-License-Identifier: MIT
-- translateHDL self-test: genscope.vhd with a bug in gen_y (compares with 2).
library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

entity gs is
    generic (SEL : integer := 1; SUB : integer := 1);
    port (
        clk   : in  std_logic;
        rst_n : in  std_logic;
        d     : in  std_logic_vector(3 downto 0);
        hit   : out std_logic
    );
end entity;

architecture rtl of gs is
begin
    gen_a : if SEL = 0 generate
        signal cnt : unsigned(3 downto 0);
        signal h   : std_logic;
    begin
        process (clk, rst_n) begin
            if rst_n = '0' then
                cnt <= (others => '0');
                h   <= '0';
            elsif rising_edge(clk) then
                cnt <= cnt + unsigned(d);
                h   <= '1' when cnt = 3 else '0';
            end if;
        end process;
        hit <= h;
    end generate;

    gen_b : if SEL = 1 generate
        gen_x : if SUB = 0 generate
            signal cnt : unsigned(3 downto 0);
            signal h   : std_logic;
        begin
            process (clk, rst_n) begin
                if rst_n = '0' then
                    cnt <= (others => '0');
                    h   <= '0';
                elsif rising_edge(clk) then
                    cnt <= cnt - unsigned(d);
                    h   <= '1' when cnt = 3 else '0';
                end if;
            end process;
            hit <= h;
        end generate;
        gen_y : if SUB /= 0 generate
            signal cnt : unsigned(3 downto 0);
            signal h   : std_logic;
        begin
            process (clk, rst_n) begin
                if rst_n = '0' then
                    cnt <= (others => '0');
                    h   <= '0';
                elsif rising_edge(clk) then
                    cnt <= cnt xor unsigned(d);
                    h   <= '1' when cnt = 2 else '0';
                end if;
            end process;
            hit <= h;
        end generate;
    end generate;

    gen_c : if SEL /= 0 and SEL /= 1 generate
        signal cnt : unsigned(3 downto 0);
        signal h   : std_logic;
    begin
        process (clk, rst_n) begin
            if rst_n = '0' then
                cnt <= (others => '0');
                h   <= '0';
            elsif rising_edge(clk) then
                cnt <= cnt + unsigned(d) + 1;
                h   <= '1' when cnt = 3 else '0';
            end if;
        end process;
        hit <= h;
    end generate;
end architecture;
