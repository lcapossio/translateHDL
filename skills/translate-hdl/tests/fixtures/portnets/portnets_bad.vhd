-- SPDX-License-Identifier: MIT
-- translateHDL self-test: BROKEN twin of portnets.v - pn_leaf.hit fires at
-- cnt = 2 instead of 3. The fix for dangling port nets must still catch it.
library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

entity pn_leaf is
    port (
        clk   : in  std_logic;
        rst_n : in  std_logic;
        d     : in  std_logic_vector(3 downto 0);
        cnt   : out std_logic_vector(3 downto 0);
        hit   : out std_logic
    );
end entity;

architecture rtl of pn_leaf is
    signal cnt_i : unsigned(3 downto 0);
begin
    process (clk, rst_n)
    begin
        if rst_n = '0' then
            cnt_i <= (others => '0');
            hit   <= '0';
        elsif rising_edge(clk) then
            cnt_i <= cnt_i + unsigned(d);
            if cnt_i = 2 then
                hit <= '1';
            else
                hit <= '0';
            end if;
        end if;
    end process;
    cnt <= std_logic_vector(cnt_i);
end architecture;

library ieee;
use ieee.std_logic_1164.all;

entity pn_mid is
    port (
        clk   : in  std_logic;
        rst_n : in  std_logic;
        d     : in  std_logic_vector(3 downto 0);
        hit   : out std_logic
    );
end entity;

architecture rtl of pn_mid is
    signal l_cnt : std_logic_vector(3 downto 0);   -- never read
begin
    u_l : entity work.pn_leaf
        port map (clk => clk, rst_n => rst_n, d => d, cnt => l_cnt, hit => hit);
end architecture;

library ieee;
use ieee.std_logic_1164.all;

entity pn_top is
    port (
        clk   : in  std_logic;
        rst_n : in  std_logic;
        d     : in  std_logic_vector(3 downto 0);
        hit   : out std_logic
    );
end entity;

architecture rtl of pn_top is
begin
    u_m : entity work.pn_mid
        port map (clk => clk, rst_n => rst_n, d => d, hit => hit);
end architecture;
