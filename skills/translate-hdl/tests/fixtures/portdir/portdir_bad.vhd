-- SPDX-License-Identifier: MIT
-- translateHDL self-test: portdir.v with input and output swapped (wrong).
library ieee;
use ieee.std_logic_1164.all;

entity portdir is
    port (
        a : out std_logic;
        y : in  std_logic
    );
end entity;

architecture rtl of portdir is
begin
    a <= y;
end architecture;
