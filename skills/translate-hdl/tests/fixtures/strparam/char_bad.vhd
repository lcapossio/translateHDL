-- SPDX-License-Identifier: MIT
-- translateHDL self-test: WRONG on purpose - MODE is a character (LF = 10
-- in VHDL, the string bits of "LF" in Verilog) and y is always 0.
library ieee;
use ieee.std_logic_1164.all;

entity numplus is
    generic (
        MODE : character := NUL
    );
    port (
        y : out std_logic
    );
end entity;

architecture rtl of numplus is
begin
    y <= '0';
end architecture;
