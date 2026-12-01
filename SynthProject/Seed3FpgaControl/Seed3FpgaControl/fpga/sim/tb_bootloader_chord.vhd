library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use std.env.all;
use work.control_protocol.all;

entity tb_bootloader_chord is end entity;
architecture test of tb_bootloader_chord is
    constant BIT_PERIOD : time := 8680 ns;
    signal clk : std_logic := '0';
    signal keys : std_logic_vector(1 downto 0) := "11";
    signal switches : std_logic_vector(9 downto 0) := (others => '0'); -- SW9 down: chord must mute itself.
    signal leds : std_logic_vector(9 downto 0);
    signal h0,h1,h2,h3,h4,h5 : std_logic_vector(7 downto 0);
    signal rx : std_logic := '1';
    signal tx : std_logic;
    signal boot_count, command_count : natural := 0;
    signal gate_value : word_t := (others => '0');
begin
    clk <= not clk after 10 ns;
    dut : entity work.seed3_fpga_control
        generic map (BOOT_HOLD_CYCLES => 1000000, DEBOUNCE_CYCLES => 1000)
        port map (MAX10_CLK1_50 => clk, KEY => keys, SW => switches, LEDR => leds,
                  UART_TX => tx, UART_RX => rx, HEX0 => h0, HEX1 => h1, HEX2 => h2,
                  HEX3 => h3, HEX4 => h4, HEX5 => h5);
    daisy : process
        variable command, reply : frame_t;
        variable value : word_t;
    begin
        for i in 0 to 9 loop
            wait until falling_edge(tx); wait for BIT_PERIOD*3/2;
            for b in 0 to 7 loop command(i)(b) := tx; wait for BIT_PERIOD; end loop;
            assert tx = '1' report "Broken UART during button chord" severity failure;
            wait for BIT_PERIOD/2;
        end loop;
        value := unsigned(command(8)) & unsigned(command(7)) & unsigned(command(6)) & unsigned(command(5));
        assert command = packet(unsigned(command(3)),command(4),value) report "Chord corrupted CRC/payload" severity failure;
        command_count <= command_count + 1;
        if command(4) = x"05" then
            assert value = BOOTLOADER_MAGIC and gate_value = 0 report "Chord failed to mute/send BOOT magic" severity failure;
            boot_count <= boot_count + 1;
        elsif command(4) = x"04" then gate_value <= value; end if;
        reply := packet(unsigned(command(3)),command(4) or x"80",value);
        for i in 0 to 9 loop
            rx <= '0'; wait for BIT_PERIOD;
            for b in 0 to 7 loop rx <= reply(i)(b); wait for BIT_PERIOD; end loop;
            rx <= '1';
            if i = 9 then wait for BIT_PERIOD/2; else wait for BIT_PERIOD; end if;
        end loop;
    end process;
    stimulus : process
        procedure await_dfu(expected_count : positive) is
        begin
            if boot_count < expected_count then wait until boot_count = expected_count for 50 ms; end if;
            assert boot_count = expected_count report "Both-button hold did not send boot command" severity failure;
            wait for 1 ms;
            assert h5 = x"A1" and h4 = x"8E" and h3 = x"C1" report "Boot ACK did not latch dFU" severity failure;
        end procedure;
        variable before : natural;
    begin
        wait for 10 ms;
        -- A short chord is below the 20 ms accelerated hold threshold.
        keys <= "00"; wait for 5 ms; keys <= "11"; wait for 10 ms;
        assert boot_count = 0 report "Short chord entered DFU" severity failure;
        -- KEY0 first: standalone reset, then chord takes over without perpetual reset.
        keys(0) <= '0'; wait for 1 ms; keys(1) <= '0';
        await_dfu(1); before := command_count;
        keys <= "11"; wait for 5 us; keys <= "10"; wait for 5 us; keys <= "00"; wait for 5 us;
        assert command_count = before and h5 = x"A1" report "Release contact bounce reset the DFU handoff" severity failure;
        -- Release KEY1 first while KEY0 stays down: must not reset dFU.
        keys(1) <= '1'; wait for 2 ms; keys(0) <= '1'; wait for 3 ms;
        assert command_count = before and h5 = x"A1" report "Chord release restarted control after DFU" severity failure;
        -- A new single KEY0 press still performs a normal reset.
        keys(0) <= '0'; wait for 200 ns; keys(0) <= '1'; wait for 10 ms;
        assert h5 = x"FF" and command_count > before and gate_value = 1 report "Standalone KEY0 reset no longer works" severity failure;
        -- KEY1 first and opposite release order must work identically.
        keys(1) <= '0'; wait for 1 ms; keys(0) <= '0'; await_dfu(2);
        before := command_count; keys(0) <= '1'; wait for 2 ms; keys(1) <= '1'; wait for 3 ms;
        assert command_count = before and h5 = x"A1" report "Opposite chord release restarted control" severity failure;
        report "PASS: short chord ignored, both press/release orders with bounce, chord mute with SW9down, singleKEY0 reset and ACKedDFUlatch" severity note;
        stop;
    end process;
    watchdog : process begin wait for 200 ms; assert false report "Chord watchdog" severity failure; end process;
end architecture;
