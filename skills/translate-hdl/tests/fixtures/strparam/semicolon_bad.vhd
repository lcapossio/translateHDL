-- SPDX-License-Identifier: MIT
-- translateHDL self-test: WRONG on purpose - y is always 0, wrong for MODE = 1.
-- NOTE's default holds text that reads like a string declaration of MODE.
library ieee;
use ieee.std_logic_1164.all;

entity numplus is
    generic (
        NOTE : string  := "x; MODE : string;y";
        MODE : integer := 0
    );
    port (
        y : out std_logic
    );
end entity;

architecture rtl of numplus is
begin
    y <= '0';
end architecture;
