-- SPDX-License-Identifier: MIT
-- translateHDL self-test: constff.v with the flop starting at 1 (wrong).
library ieee;
use ieee.std_logic_1164.all;

entity constff is
    port (
        c : in  std_logic;
        y : out std_logic
    );
end entity;

architecture rtl of constff is
    signal r : std_logic := '1';
begin
    process (c) begin
        if rising_edge(c) then
            r <= '1';
        end if;
    end process;
    y <= r;
end architecture;
