-- SPDX-License-Identifier: MIT
-- translateHDL self-test: wrong only for MODE="ADD" (subtracts instead of
-- adding). Equivalent under the default "XOR", so only a run that really
-- applies the string parameter on both sides can FAIL it.
library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

entity strparam is
    generic (
        MODE : string  := "XOR";
        W    : integer := 4
    );
    port (
        clk   : in  std_logic;
        rst_n : in  std_logic;
        d     : in  std_logic_vector(W-1 downto 0);
        q     : out std_logic_vector(W-1 downto 0)
    );
end entity;

architecture rtl of strparam is
    signal q_i : unsigned(W-1 downto 0);
begin
    process (clk, rst_n)
    begin
        if rst_n = '0' then
            q_i <= (others => '0');
        elsif rising_edge(clk) then
            if MODE = "ADD" then
                q_i <= q_i - unsigned(d);
            else
                q_i <= q_i xor unsigned(d);
            end if;
        end if;
    end process;
    q <= std_logic_vector(q_i);
end architecture;
