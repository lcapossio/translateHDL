-- SPDX-License-Identifier: MIT
-- translateHDL self-test: numstr.v with the MODE="1" branch missing (wrong).
library ieee;
use ieee.std_logic_1164.all;

entity numstr is
    generic (
        MODE : string := "0";
        TAG  : string := "OFF"
    );
    port (
        a : in  std_logic;
        b : in  std_logic;
        y : out std_logic
    );
end entity;

architecture rtl of numstr is
begin
    y <= b;
end architecture;
