-- SPDX-License-Identifier: MIT
-- translateHDL self-test: initval.v with the counter starting at 1 (wrong).
library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

entity initval is
    port (
        clk : in  std_logic;
        y   : out std_logic
    );
end entity;

architecture rtl of initval is
begin
    g : if true generate
        signal r : unsigned(7 downto 0) := to_unsigned(1, 8);
    begin
        process (clk) begin
            if rising_edge(clk) then
                r <= r + 1;
            end if;
        end process;
        y <= '1' when r = 255 else '0';
    end generate;
end architecture;
