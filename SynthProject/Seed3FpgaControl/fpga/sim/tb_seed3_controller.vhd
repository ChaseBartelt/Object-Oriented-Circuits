library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use std.env.all;
use work.control_protocol.all;

entity tb_seed3_controller is end entity;
architecture test of tb_seed3_controller is
    constant CLOCK_PERIOD : time := 20 ns;
    constant BIT_PERIOD : time := 8680 ns; -- 434 clocks at the real 50 MHz clock.
    constant GOLDEN_COMMAND : frame_t := (x"A5",x"5A",x"01",x"00",x"01",x"6E",x"00",x"00",x"00",x"2C");
    constant GOLDEN_ACK : frame_t := (x"A5",x"5A",x"01",x"00",x"81",x"6E",x"00",x"00",x"00",x"BB");
    signal clk : std_logic := '0';
    signal reset : std_logic := '1';
    signal switches, snapshot : std_logic_vector(9 downto 0) := (others => '0');
    signal rx : std_logic := '1';
    signal tx, live, active, receive_error : std_logic;
    signal manual_refresh : std_logic := '0';
    signal dsp_hz : unsigned(15 downto 0);
    signal dsp_shape : unsigned(1 downto 0);
    signal dsp_level : unsigned(9 downto 0);
    signal dsp_gate, dsp_enabled : std_logic;
    type capture_t is array (0 to 127) of frame_t;
    signal frames : capture_t := (others => (others => (others => '0')));
    signal frame_count : natural := 0;
begin
    clk <= not clk after CLOCK_PERIOD/2;
    dut : entity work.seed3_controller
        generic map (ACK_CYCLES => 120000, REFRESH_CYCLES => 1000000, LIVE_CYCLES => 2000000)
        port map (clk => clk, reset => reset, switches => switches,
                  refresh_request => manual_refresh, uart_rx => rx, uart_tx => tx,
                  ack_live => live, transmitting => active, receive_error => receive_error,
                  switch_snapshot => snapshot, audio_frequency => dsp_hz,
                  audio_waveform => dsp_shape, audio_level => dsp_level,
                  audio_gate => dsp_gate, audio_enabled => dsp_enabled);

    -- Independent wire-level receiver: checks bit centers and stop-bit timing.
    monitor : process
        variable result : frame_t;
        variable data : byte_t;
    begin
        for i in 0 to 9 loop
            wait until falling_edge(tx);
            wait for BIT_PERIOD/2;
            assert tx = '0' report "TX start bit too short" severity failure;
            wait for BIT_PERIOD;
            for bit_index in 0 to 7 loop
                data(bit_index) := tx;
                wait for BIT_PERIOD;
            end loop;
            assert tx = '1' report "TX stop bit missing" severity failure;
            result(i) := data;
            wait for BIT_PERIOD/2;
        end loop;
        assert result(0) = x"A5" and result(1) = x"5A" report "Bad TX frame boundaries" severity failure;
        frames(frame_count) <= result;
        frame_count <= frame_count + 1;
    end process;

    stimulus : process
        procedure send_byte(data : byte_t) is
        begin
            rx <= '0'; wait for BIT_PERIOD;
            for i in 0 to 7 loop rx <= data(i); wait for BIT_PERIOD; end loop;
            rx <= '1'; wait for BIT_PERIOD;
        end procedure;
        procedure send_frame(data : frame_t) is
        begin for i in data'range loop send_byte(data(i)); end loop; end procedure;
        procedure await_frame(index : natural) is
        begin
            if frame_count <= index then wait until frame_count > index for 25 ms; end if;
            assert frame_count > index report "Expected command not transmitted" severity failure;
        end procedure;
        procedure accept(index, sequence_number, operation, value : natural) is
            variable expected, reply : frame_t;
        begin
            await_frame(index);
            expected := packet(to_unsigned(sequence_number, 8), std_logic_vector(to_unsigned(operation, 8)), to_unsigned(value, 32));
            assert frames(index) = expected report "Wrong command, sequence, snapshot, value or CRC at frame " & natural'image(index) severity failure;
            reply := packet(to_unsigned(sequence_number, 8), std_logic_vector(to_unsigned(operation + 128, 8)), to_unsigned(value, 32));
            send_frame(reply);
        end procedure;
        variable reply : frame_t;
        variable checksum : byte_t := x"00";
        variable last_ack : time;
    begin
        -- Published CRC-8/ATM check string and independent Python golden bytes.
        for i in 1 to 9 loop checksum := crc8(checksum, std_logic_vector(to_unsigned(48+i, 8))); end loop;
        assert checksum = x"F4" report "CRC-8/ATM check vector failed" severity failure;
        assert packet(to_unsigned(0,8),x"01",to_unsigned(110,32)) = GOLDEN_COMMAND severity failure;
        assert packet(to_unsigned(0,8),x"81",to_unsigned(110,32)) = GOLDEN_ACK severity failure;
        assert control_value("0000011000",0) = 440 severity failure;
        assert control_value("1111111111",0) = 4186 severity failure;
        wait for 100 ns; wait until rising_edge(clk); reset <= '0';
        await_frame(0);
        assert frames(0) = GOLDEN_COMMAND and live = '0' severity failure;

        reply := GOLDEN_ACK; reply(9) := reply(9) xor x"01"; send_frame(reply);
        await_frame(1); assert frames(1) = GOLDEN_COMMAND and live = '0' report "Bad CRC advanced the controller" severity failure;
        assert receive_error = '1' report "Malformed packet was not indicated" severity failure;
        send_frame(packet(to_unsigned(1,8), x"81",to_unsigned(110,32)));
        await_frame(2); assert frames(2) = GOLDEN_COMMAND and live = '0' report "Wrong ACK sequence accepted" severity failure;
        send_frame(packet(to_unsigned(0,8), x"82",to_unsigned(110,32)));
        await_frame(3); assert frames(3) = GOLDEN_COMMAND and live = '0' report "Wrong ACK opcode accepted" severity failure;
        send_frame(packet(to_unsigned(0,8), x"81",to_unsigned(111,32)));
        await_frame(4); assert frames(4) = GOLDEN_COMMAND and live = '0' report "Wrong ACK value accepted" severity failure;
        send_frame(GOLDEN_ACK);
        wait for 1 us;
        assert dsp_enabled = '0' report "DSP enabled before the complete four-command ACK burst" severity failure;

        -- An entire burst uses one snapshot, even if all switches change mid-burst.
        switches <= (others => '1');
        accept(5,1,2,0); accept(6,2,3,250); accept(7,3,4,1);
        accept(8,4,1,4186); accept(9,5,2,3); accept(10,6,3,500); accept(11,7,4,0);
        wait for 2 us;
        assert live = '1' and snapshot = "1111111111" report "ACK link or new snapshot missing" severity failure;
        assert dsp_enabled = '1' and dsp_hz = 4186 and dsp_shape = 3 and dsp_level = 500 and dsp_gate = '0'
            report "DSP state did not atomically commit the acknowledged snapshot" severity failure;

        -- Unchanged controls still send the full state again at the refresh interval.
        accept(12,8,1,4186); accept(13,9,2,3); accept(14,10,3,500); accept(15,11,4,0);
        last_ack := now;
        manual_refresh <= '1'; wait until rising_edge(clk); manual_refresh <= '0';
        accept(16,12,1,4186); accept(17,13,2,3); accept(18,14,3,500); accept(19,15,4,0);
        assert now - last_ack < 12 ms report "Manual refresh did not begin promptly" severity failure;

        -- Stop replying: identical packets retry and the return-link indication expires.
        await_frame(20); await_frame(21);
        assert frames(20) = frames(21) report "Retry changed sequence or payload" severity failure;
        wait for 42 ms;
        assert live = '0' report "Stale ACK link never expired" severity failure;
        assert dsp_enabled = '0' report "Stale return link left DSP enabled" severity failure;
        reset <= '1'; wait for 100 ns;
        assert receive_error = '0' and tx = '1' report "Reset failed to clear state" severity failure;
        report "PASS: wire UART, independent CRC vectors, all controls, immutable bursts, ACK validation, retries, refresh and link timeout" severity note;
        stop;
    end process;
    watchdog : process begin wait for 200 ms; assert false report "Simulation watchdog" severity failure; end process;
end architecture;
