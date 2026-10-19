-- SPDX-License-Identifier: MIT
-- translateHDL self-test: y never rises (wrong).
library ieee;
use ieee.std_logic_1164.all;

entity verdict is
    port (
        clk : in  std_logic;
        y   : out std_logic
    );
end entity;

architecture rtl of verdict is
begin
    y <= '0';
end architecture;
