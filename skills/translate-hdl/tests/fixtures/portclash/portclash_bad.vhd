-- SPDX-License-Identifier: MIT
-- translateHDL self-test: one of portclash.v's outputs is missing (wrong).
library ieee;
use ieee.std_logic_1164.all;

entity portclash is
    port (
        a   : in  std_logic;
        b   : in  std_logic;
        a_b : out std_logic
    );
end entity;

architecture rtl of portclash is
    signal a_b_1 : std_logic;
    attribute keep : boolean;
    attribute keep of a_b_1 : signal is true;
begin
    a_b_1 <= a;
    a_b <= b;
end architecture;
