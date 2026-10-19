-- SPDX-License-Identifier: MIT
-- translateHDL self-test: WRONG on purpose - y is always 0, wrong for MODE = 1.
-- The ticks after "to" open character literals; read as attribute ticks, the
-- '"' made NOTE's default look like code declaring MODE as a string.
library ieee;
use ieee.std_logic_1164.all;

entity numplus is
    generic (C : character range '!' to '"' := '!'; NOTE : string := "x; MODE : string;y"; MODE : integer := 0; D : character range '!' to '"' := '!');
    port (
        y : out std_logic
    );
end entity;

architecture rtl of numplus is
begin
    y <= '0';
end architecture;
