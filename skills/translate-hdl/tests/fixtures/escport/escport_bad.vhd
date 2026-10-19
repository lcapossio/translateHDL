-- SPDX-License-Identifier: MIT
-- translateHDL self-test: drives a port named like escport.v's internal wire
-- (g_a_b_c = a) instead of its inverted output (wrong).
library ieee;
use ieee.std_logic_1164.all;

entity escport is
    port (
        a       : in  std_logic;
        g_a_b_c : out std_logic
    );
end entity;

architecture rtl of escport is
begin
    g_a_b_c <= a;
end architecture;
