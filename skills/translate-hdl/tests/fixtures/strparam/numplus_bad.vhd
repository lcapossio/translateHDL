-- SPDX-License-Identifier: MIT
-- translateHDL self-test: WRONG on purpose - y is always 0, wrong for MODE = 1.
library ieee;
use ieee.std_logic_1164.all;

entity numplus is
    generic (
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
