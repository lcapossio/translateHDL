-- SPDX-License-Identifier: MIT
-- translateHDL self-test: VHDL golden, y follows a.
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
    y <= a;
end architecture;
