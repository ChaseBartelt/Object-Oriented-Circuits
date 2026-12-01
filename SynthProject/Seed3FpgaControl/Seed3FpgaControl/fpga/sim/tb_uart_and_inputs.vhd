library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use std.env.all;
use work.control_protocol.all;

entity tb_uart_and_inputs is end entity;
architecture test of tb_uart_and_inputs is
    constant BIT_PERIOD : time := 8680 ns;
    signal clk : std_logic := '0';
    signal reset : std_logic := '1';
    signal rx : std_logic := '1';
    signal rx_data : byte_t;
    signal rx_valid, rx_error : std_logic;
    signal count, error_count : natural := 0;
    signal raw, stable : std_logic_vector(1 downto 0) := "00";
    signal frame_data : byte_t := x"00";
    signal frame_byte, framing_error, frame_valid, frame_error : std_logic := '0';
    signal frame_count, packet_error_count : natural := 0;
    signal version, sequence_id, opcode : byte_t;
    signal value : word_t;
begin
    clk <= not clk after 10 ns;
    serial : entity work.uart_8n1
        port map (clk => clk, reset => reset, rx => rx, tx => open,
                  tx_data => x"00", tx_valid => '0', tx_busy => open, tx_done => open,
                  rx_data => rx_data, rx_valid => rx_valid, rx_error => rx_error);
    inputs : entity work.debounce
        generic map (WIDTH => 2, STABLE_CYCLES => 20)
        port map (clk => clk, reset => reset, asynchronous => raw, stable => stable);
    receiver : entity work.packet_receiver
        generic map (TIMEOUT_CYCLES => 100)
        port map (clk => clk, reset => reset, data => frame_data, data_valid => frame_byte,
                  framing_error => framing_error, frame_valid => frame_valid, frame_error => frame_error,
                  version => version, sequence_id => sequence_id, opcode => opcode, value => value);
    process(clk)
    begin
        if rising_edge(clk) then
            if rx_valid = '1' then count <= count + 1; end if;
            if rx_error = '1' then error_count <= error_count + 1; end if;
            if frame_valid = '1' then frame_count <= frame_count + 1; end if;
            if frame_error = '1' then packet_error_count <= packet_error_count + 1; end if;
        end if;
    end process;
    stimulus : process
        procedure wire_byte(data : byte_t; stop_bit : std_logic := '1') is
        begin
            rx <= '0'; wait for BIT_PERIOD;
            for i in 0 to 7 loop rx <= data(i); wait for BIT_PERIOD; end loop;
            rx <= stop_bit; wait for BIT_PERIOD;
            rx <= '1'; wait for BIT_PERIOD;
        end procedure;
        procedure parser_byte(data : byte_t) is
        begin
            wait until falling_edge(clk); frame_data <= data; frame_byte <= '1';
            wait until falling_edge(clk); frame_byte <= '0';
        end procedure;
        variable reply : frame_t;
    begin
        wait for 100 ns; wait until falling_edge(clk); reset <= '0';
        raw <= "11"; wait for 100 ns; raw <= "00"; wait for 100 ns;
        assert stable = "00" report "Input bounce leaked through" severity failure;
        raw <= "10"; wait for 1 us;
        assert stable = "10" report "Stable input did not debounce" severity failure;
        -- A short falling glitch is not a start bit.
        rx <= '0'; wait for 100 ns; rx <= '1'; wait for BIT_PERIOD*2;
        assert count = 0 and error_count = 0 report "UART accepted a start glitch" severity failure;
        wire_byte(x"A5"); assert count = 1 and rx_data = x"A5" severity failure;
        wire_byte(x"00", '0'); assert count = 1 and error_count >= 1 report "UART accepted missing stop bit" severity failure;
        wire_byte(x"5A"); assert count = 2 and rx_data = x"5A" report "UART did not recover" severity failure;

        parser_byte(x"A5"); parser_byte(x"5A"); parser_byte(x"01"); wait for 3 us;
        assert packet_error_count = 1 report "Partial packet did not expire" severity failure;
        reply := packet(to_unsigned(255,8),x"84",to_unsigned(0,32));
        parser_byte(x"00"); parser_byte(x"A5"); -- A5 A5 5A overlap must resynchronize.
        for i in reply'range loop parser_byte(reply(i)); end loop;
        wait for 100 ns;
        assert frame_count = 1 and sequence_id = x"FF" and opcode = x"84" and value = 0 report "Parser resynchronization failed" severity failure;
        framing_error <= '1'; wait until falling_edge(clk); framing_error <= '0';
        report "PASS: input debounce, RX start-glitch rejection, stop-bit errors, recovery and packet timeout/resynchronization" severity note;
        stop;
    end process;
end architecture;
