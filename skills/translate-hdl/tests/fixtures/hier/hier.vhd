-- SPDX-License-Identifier: MIT
-- translateHDL self-test: VHDL twin of hier.v (see there).
library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

entity hier_leaf is
    generic (W : integer := 4);
    port (
        clk   : in  std_logic;
        rst_n : in  std_logic;
        d     : in  std_logic_vector(W-1 downto 0);
        q     : out std_logic_vector(W-1 downto 0)
    );
end entity;

architecture rtl of hier_leaf is
    signal q_i : unsigned(W-1 downto 0);
begin
    process (clk, rst_n)
    begin
        if rst_n = '0' then
            q_i <= (others => '0');
        elsif rising_edge(clk) then
            q_i <= q_i + unsigned(d);
        end if;
    end process;
    q <= std_logic_vector(q_i);
end architecture;

library ieee;
use ieee.std_logic_1164.all;

entity hier is
    generic (W : integer := 4);
    port (
        clk   : in  std_logic;
        rst_n : in  std_logic;
        d     : in  std_logic_vector(W-1 downto 0);
        q     : out std_logic_vector(W-1 downto 0)
    );
end entity;

architecture rtl of hier is
begin
    u_leaf : entity work.hier_leaf
        generic map (W => W)
        port map (clk => clk, rst_n => rst_n, d => d, q => q);
end architecture;
