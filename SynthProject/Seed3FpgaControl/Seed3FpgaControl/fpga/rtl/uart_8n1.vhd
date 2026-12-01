library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

entity uart_8n1 is
    generic (CLOCK_HZ : positive := 50000000; BAUD : positive := 115200);
    port (
        clk, reset : in std_logic;
        rx : in std_logic;
        tx : out std_logic := '1';
        tx_data : in std_logic_vector(7 downto 0);
        tx_valid : in std_logic;
        tx_busy, tx_done : out std_logic := '0';
        rx_data : out std_logic_vector(7 downto 0) := (others => '0');
        rx_valid, rx_error : out std_logic := '0'
    );
end entity;

architecture rtl of uart_8n1 is
    constant BIT_CYCLES : positive := (CLOCK_HZ + BAUD/2) / BAUD;
    signal tx_shift : std_logic_vector(9 downto 0) := (others => '1');
    signal tx_count : natural range 0 to BIT_CYCLES - 1 := 0;
    signal tx_bit : natural range 0 to 9 := 0;
    signal sending : std_logic := '0';
    signal rx_meta, rx_sync : std_logic := '1';
    attribute altera_attribute : string;
    attribute altera_attribute of rx_meta, rx_sync : signal is
        "-name SYNCHRONIZER_IDENTIFICATION FORCED_IF_ASYNCHRONOUS";
    type rx_state_t is (IDLE, START_BIT, DATA_BITS, STOP_BIT);
    signal rx_state : rx_state_t := IDLE;
    signal rx_count : natural range 0 to BIT_CYCLES - 1 := 0;
    signal rx_bit : natural range 0 to 7 := 0;
    signal rx_shift : std_logic_vector(7 downto 0) := (others => '0');
begin
    assert BIT_CYCLES >= 8 report "UART requires at least eight clocks per bit" severity failure;
    tx_busy <= sending;
    tx <= tx_shift(0) when sending = '1' else '1';

    process(clk)
    begin
        if rising_edge(clk) then
            tx_done <= '0';
            if reset = '1' then
                sending <= '0'; tx_shift <= (others => '1'); tx_count <= 0; tx_bit <= 0;
            elsif sending = '0' then
                if tx_valid = '1' then
                    tx_shift <= '1' & tx_data & '0';
                    tx_bit <= 0; tx_count <= 0; sending <= '1';
                end if;
            elsif tx_count = BIT_CYCLES - 1 then
                tx_count <= 0;
                if tx_bit = 9 then sending <= '0'; tx_done <= '1';
                else tx_shift <= '1' & tx_shift(9 downto 1); tx_bit <= tx_bit + 1;
                end if;
            else tx_count <= tx_count + 1;
            end if;
        end if;
    end process;

    process(clk)
    begin
        if rising_edge(clk) then
            rx_meta <= rx; rx_sync <= rx_meta;
            rx_valid <= '0'; rx_error <= '0';
            if reset = '1' then
                rx_meta <= '1'; rx_sync <= '1'; rx_state <= IDLE; rx_count <= 0;
                rx_bit <= 0; rx_shift <= (others => '0'); rx_data <= (others => '0');
            else
                case rx_state is
                    when IDLE =>
                        if rx_sync = '0' then rx_count <= BIT_CYCLES/2 - 1; rx_state <= START_BIT; end if;
                    when START_BIT =>
                        if rx_count /= 0 then rx_count <= rx_count - 1;
                        elsif rx_sync = '0' then
                            rx_count <= BIT_CYCLES - 1; rx_bit <= 0; rx_state <= DATA_BITS;
                        else rx_state <= IDLE;
                        end if;
                    when DATA_BITS =>
                        if rx_count /= 0 then rx_count <= rx_count - 1;
                        else
                            rx_shift(rx_bit) <= rx_sync; rx_count <= BIT_CYCLES - 1;
                            if rx_bit = 7 then rx_state <= STOP_BIT; else rx_bit <= rx_bit + 1; end if;
                        end if;
                    when STOP_BIT =>
                        if rx_count /= 0 then rx_count <= rx_count - 1;
                        else
                            if rx_sync = '1' then rx_data <= rx_shift; rx_valid <= '1';
                            else rx_error <= '1'; end if;
                            rx_state <= IDLE;
                        end if;
                end case;
            end if;
        end if;
    end process;
end architecture;
