-- SPDX-License-Identifier: MIT
-- translateHDL self-test: VHDL candidate, y follows b (wrong). Same top: the two netlists must not share a file.
library ieee;
use ieee.std_logic_1164.all;

entity vhdl2 is
    port (
        a : in  std_logic;
        b : in  std_logic;
        y : out std_logic
    );
end entity;

architecture rtl of vhdl2 is
begin
    y <= b;
end architecture;
