library ieee;
use ieee.std_logic_1164.all;

entity debounce is
    generic (WIDTH : positive := 10; STABLE_CYCLES : positive := 500000);
    port (clk, reset : in std_logic;
          asynchronous : in std_logic_vector(WIDTH - 1 downto 0);
          stable : out std_logic_vector(WIDTH - 1 downto 0) := (others => '0');
          ready : out std_logic := '0');
end entity;

architecture rtl of debounce is
    signal meta, synchronized, candidate : std_logic_vector(WIDTH - 1 downto 0) := (others => '0');
    signal count : natural range 0 to STABLE_CYCLES - 1 := 0;
    attribute altera_attribute : string;
    attribute altera_attribute of meta, synchronized : signal is
        "-name SYNCHRONIZER_IDENTIFICATION FORCED_IF_ASYNCHRONOUS";
begin
    process(clk)
    begin
        if rising_edge(clk) then
            meta <= asynchronous; synchronized <= meta;
            if reset = '1' then
                meta <= (others => '0'); synchronized <= (others => '0');
                candidate <= (others => '0'); stable <= (others => '0'); count <= 0; ready <= '0';
            elsif synchronized /= candidate then candidate <= synchronized; count <= 0;
            elsif count = STABLE_CYCLES - 1 then stable <= candidate; ready <= '1';
            else count <= count + 1;
            end if;
        end if;
    end process;
end architecture;
