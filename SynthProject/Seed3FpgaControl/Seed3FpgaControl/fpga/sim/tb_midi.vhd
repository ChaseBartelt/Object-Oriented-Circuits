-- MIDI input benches: wire-level MIDI parser, controller MIDI override, and the
-- real top level (debounce, MIDI pin, pitch-switch hand-back, displays).
library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use std.env.all;
use work.control_protocol.all;

entity tb_midi_input is end entity;
architecture test of tb_midi_input is
    constant MIDI_BIT : time := 32 us; -- 31250 baud.
    signal clk : std_logic := '0';
    signal reset : std_logic := '1';
    signal rx : std_logic := '1';
    signal exit_midi : std_logic := '0';
    signal active, gate, activity, receive_error : std_logic;
    signal sounding : note_t;
begin
    clk <= not clk after 10 ns; -- Real 50 MHz clock and bit timing.
    dut : entity work.midi_note_input
        generic map (ACTIVITY_CYCLES => 5000) -- 100 us, to check expiry quickly.
        port map (clk => clk, reset => reset, midi_rx => rx, exit_midi => exit_midi,
                  active => active, gate => gate, note => sounding,
                  activity => activity, receive_error => receive_error);

    stimulus : process
        procedure midi_byte(data : byte_t; stop_bit : std_logic := '1') is
        begin
            rx <= '0'; wait for MIDI_BIT;
            for i in 0 to 7 loop rx <= data(i); wait for MIDI_BIT; end loop;
            rx <= stop_bit; wait for MIDI_BIT;
            rx <= '1';
        end procedure;
        procedure expect(a, g : std_logic; n : natural; message : string) is
        begin
            wait for 1 us;
            assert active = a and gate = g and to_integer(sounding) = n
                report message & " (active=" & std_logic'image(active) & " gate=" &
                       std_logic'image(gate) & " note=" & integer'image(to_integer(sounding)) & ")"
                severity failure;
        end procedure;
    begin
        wait for 100 ns; wait until rising_edge(clk); reset <= '0';
        wait for 100 us;
        assert active = '0' and gate = '0' and activity = '0' and receive_error = '0'
            report "MIDI state not idle after reset" severity failure;

        midi_byte(x"3C"); midi_byte(x"40");
        expect('0', '0', 0, "Data bytes without a status byte were used");
        assert activity = '1' report "MIDI byte activity not indicated" severity failure;
        wait for 150 us;
        assert activity = '0' report "MIDI activity indication never expired" severity failure;

        midi_byte(x"93"); midi_byte(x"3C"); midi_byte(x"64");
        expect('1', '1', 60, "Note On (channel 4, omni) failed");
        midi_byte(x"40"); midi_byte(x"F8"); midi_byte(x"50");
        expect('1', '1', 64, "Running status with a real-time byte between data bytes failed");
        midi_byte(x"43"); midi_byte(x"7F");
        expect('1', '1', 67, "Second running-status Note On failed");
        midi_byte(x"43"); midi_byte(x"00");
        expect('1', '1', 64, "Velocity-0 release did not fall back to the highest held note");
        midi_byte(x"80"); midi_byte(x"3C"); midi_byte(x"00");
        expect('1', '1', 64, "Releasing a background note changed the sounding note");

        midi_byte(x"F0"); midi_byte(x"7D"); midi_byte(x"10"); midi_byte(x"F7");
        midi_byte(x"30"); midi_byte(x"7F");
        expect('1', '1', 64, "SysEx payload or statusless data changed the note");
        midi_byte(x"C0"); midi_byte(x"05"); midi_byte(x"06"); midi_byte(x"D0"); midi_byte(x"30");
        midi_byte(x"90"); midi_byte(x"30"); midi_byte(x"20");
        expect('1', '1', 48, "Note On after program change/channel pressure failed");
        midi_byte(x"80"); midi_byte(x"30"); midi_byte(x"40");
        expect('1', '1', 64, "Note Off did not fall back to the remaining held note");

        midi_byte(x"B2"); midi_byte(x"7B"); midi_byte(x"00");
        expect('1', '0', 64, "All Notes Off (CC 123) did not close the gate");
        midi_byte(x"9F"); midi_byte(x"7F"); midi_byte(x"01");
        expect('1', '1', 127, "Note 127 on channel 16 failed");
        midi_byte(x"FF");
        expect('1', '0', 127, "System Reset (FF) did not release notes");
        midi_byte(x"90"); midi_byte(x"00"); midi_byte(x"40");
        expect('1', '1', 0, "Note 0 failed");

        wait until rising_edge(clk); exit_midi <= '1';
        wait until rising_edge(clk); exit_midi <= '0';
        expect('0', '0', 0, "exit_midi did not return to switch mode");
        midi_byte(x"90"); midi_byte(x"45"); midi_byte(x"40");
        expect('1', '1', 69, "Note On after exit_midi did not re-enter MIDI mode");
        midi_byte(x"80"); midi_byte(x"45"); midi_byte(x"00");
        expect('1', '0', 69, "exit_midi did not forget previously held notes");

        assert receive_error = '0' report "Valid MIDI raised a framing error" severity failure;
        midi_byte(x"90", '0'); wait for MIDI_BIT * 3;
        assert receive_error = '1' report "MIDI framing error not latched" severity failure;
        reset <= '1'; wait for 100 ns;
        assert active = '0' and gate = '0' and receive_error = '0'
            report "Reset did not clear MIDI state" severity failure;
        report "PASS: MIDI 31250-baud wire bytes, omni Note On/Off, velocity-0, running status, real-time interleave, SysEx, one-byte messages, last-note pitch with highest-held fallback, CC123, FF, notes 0/127, exit, framing error, activity" severity note;
        stop;
    end process;
    watchdog : process begin wait for 100 ms; assert false report "MIDI input watchdog" severity failure; end process;
end architecture;

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use std.env.all;
use work.control_protocol.all;

entity tb_midi_controller is end entity;
architecture test of tb_midi_controller is
    constant BIT_PERIOD : time := 8680 ns;
    -- Original v1 switch table (MIDI 45..108), kept here as an independent check.
    type notes_t is array (0 to 63) of natural;
    constant V1_NOTES : notes_t := (
        110,117,123,131,139,147,156,165,175,185,196,208,220,233,247,262,
        277,294,311,330,349,370,392,415,440,466,494,523,554,587,622,659,
        698,740,784,831,880,932,988,1047,1109,1175,1245,1319,1397,1480,
        1568,1661,1760,1865,1976,2093,2217,2349,2489,2637,2794,2960,
        3136,3322,3520,3729,3951,4186);
    signal clk : std_logic := '0';
    signal reset : std_logic := '1';
    signal switches : std_logic_vector(9 downto 0) := (others => '0');
    signal midi_active, midi_gate : std_logic := '0';
    signal midi_note : note_t := (others => '0');
    signal rx : std_logic := '1';
    signal tx : std_logic;
    type capture_t is array (0 to 63) of frame_t;
    signal frames : capture_t := (others => (others => (others => '0')));
    signal frame_count : natural := 0;
begin
    clk <= not clk after 10 ns;
    -- Real 100 ms refresh: every burst in this bench is caused by a change.
    dut : entity work.seed3_controller
        generic map (ACK_CYCLES => 120000)
        port map (clk => clk, reset => reset, switches => switches,
                  midi_active => midi_active, midi_gate => midi_gate, midi_note => midi_note,
                  uart_rx => rx, uart_tx => tx, ack_live => open, transmitting => open,
                  receive_error => open, switch_snapshot => open);

    -- Daisy stand-in: decode each command at wire level and acknowledge it.
    daisy : process
        variable result, reply : frame_t;
        variable value : word_t;
    begin
        for i in 0 to 9 loop
            wait until falling_edge(tx);
            wait for BIT_PERIOD * 3 / 2;
            for b in 0 to 7 loop result(i)(b) := tx; wait for BIT_PERIOD; end loop;
            assert tx = '1' report "TX stop bit missing" severity failure;
        end loop;
        frames(frame_count) <= result;
        frame_count <= frame_count + 1;
        value := unsigned(result(8)) & unsigned(result(7)) & unsigned(result(6)) & unsigned(result(5));
        reply := packet(unsigned(result(3)), result(4) or x"80", value);
        for i in 0 to 9 loop
            rx <= '0'; wait for BIT_PERIOD;
            for b in 0 to 7 loop rx <= reply(i)(b); wait for BIT_PERIOD; end loop;
            rx <= '1';
            -- The FPGA may start its next command right after sampling the
            -- final ACK stop bit; listen again from that stop-bit center.
            if i = 9 then wait for BIT_PERIOD / 2; else wait for BIT_PERIOD; end if;
        end loop;
    end process;

    stimulus : process
        procedure expect_burst(first : natural; hz, wave, level, sound : natural; message : string) is
            type values_t is array (0 to 3) of natural;
            constant values : values_t := (hz, wave, level, sound);
        begin
            if frame_count < first + 4 then wait until frame_count >= first + 4 for 30 ms; end if;
            assert frame_count >= first + 4 report message & ": burst not sent" severity failure;
            for k in 0 to 3 loop
                assert frames(first + k) = packet(to_unsigned(first + k, 8),
                        std_logic_vector(to_unsigned(k + 1, 8)), to_unsigned(values(k), 32))
                    report message & ": wrong command " & integer'image(k + 1) severity failure;
            end loop;
        end procedure;
        variable started : time;
    begin
        assert note_hz(to_unsigned(69, 7)) = 440 and note_hz(to_unsigned(60, 7)) = 262 and
               note_hz(to_unsigned(0, 7)) = 20 and note_hz(to_unsigned(16, 7)) = 21 and
               note_hz(to_unsigned(127, 7)) = 12544 report "MIDI note table anchor values wrong" severity failure;
        for k in 0 to 63 loop
            assert control_value(std_logic_vector(to_unsigned(k, 10)), 0) = V1_NOTES(k)
                report "Switch pitch table changed at offset " & integer'image(k) severity failure;
        end loop;

        wait for 100 ns; wait until rising_edge(clk); reset <= '0';
        expect_burst(0, 110, 0, 250, 1, "Switch-mode startup");

        started := now;
        midi_active <= '1'; midi_note <= to_unsigned(48, 7); midi_gate <= '1';
        expect_burst(4, 131, 0, 250, 1, "MIDI Note On");
        assert now - started < 12 ms report "MIDI note was not sent promptly" severity failure;
        midi_gate <= '0';
        expect_burst(8, 131, 0, 250, 0, "MIDI Note Off");
        midi_note <= to_unsigned(69, 7); midi_gate <= '1'; switches(9) <= '1';
        expect_burst(12, 440, 0, 250, 0, "SW9 mute must override a held MIDI note");
        switches(9) <= '0'; switches(7 downto 6) <= "11"; switches(8) <= '1';
        expect_burst(16, 440, 3, 500, 1, "Waveform/level switches in MIDI mode");
        midi_note <= to_unsigned(0, 7);
        expect_burst(20, 20, 3, 500, 1, "MIDI note 0 clamps to 20 Hz");
        midi_note <= to_unsigned(127, 7);
        expect_burst(24, 12544, 3, 500, 1, "MIDI note 127");
        midi_active <= '0';
        expect_burst(28, 110, 3, 500, 1, "Leaving MIDI mode restores switch pitch and gate");

        midi_note <= to_unsigned(60, 7); midi_gate <= '0';
        wait for 10 ms;
        assert frame_count = 32 report "MIDI note changes in switch mode started a burst" severity failure;
        report "PASS: 128-note table (v1 switch table unchanged), MIDI pitch/gate bursts, SW9 mute override, waveform/level in MIDI mode, note clamps, return to switch mode" severity note;
        stop;
    end process;
    watchdog : process begin wait for 150 ms; assert false report "MIDI controller watchdog" severity failure; end process;
end architecture;

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use std.env.all;
use work.control_protocol.all;

entity tb_midi_top is end entity;
architecture test of tb_midi_top is
    constant BIT_PERIOD : time := 8680 ns;
    constant MIDI_BIT : time := 32 us;
    -- Standard common-anode codes, DP off (bit 7 = 1).
    type codes_t is array (0 to 9) of std_logic_vector(7 downto 0);
    constant CODE : codes_t := (x"C0", x"F9", x"A4", x"B0", x"99", x"92", x"82", x"F8", x"80", x"90");
    signal clk : std_logic := '0';
    signal keys : std_logic_vector(1 downto 0) := "11";
    signal switches : std_logic_vector(9 downto 0) := (others => '0');
    signal leds : std_logic_vector(9 downto 0);
    signal hex0, hex1, hex2, hex3 : std_logic_vector(7 downto 0);
    signal rx, midi : std_logic := '1';
    signal tx : std_logic;
    type capture_t is array (0 to 31) of frame_t;
    signal frames : capture_t := (others => (others => (others => '0')));
    signal frame_count : natural := 0;
begin
    clk <= not clk after 10 ns;
    dut : entity work.seed3_fpga_control
        port map (MAX10_CLK1_50 => clk, KEY => keys, SW => switches, LEDR => leds,
                  UART_TX => tx, UART_RX => rx, MIDI_RX => midi,
                  HEX0 => hex0, HEX1 => hex1, HEX2 => hex2, HEX3 => hex3, HEX4 => open, HEX5 => open);

    daisy : process
        variable result, reply : frame_t;
        variable value : word_t;
    begin
        for i in 0 to 9 loop
            wait until falling_edge(tx);
            wait for BIT_PERIOD * 3 / 2;
            for b in 0 to 7 loop result(i)(b) := tx; wait for BIT_PERIOD; end loop;
            assert tx = '1' report "TX stop bit missing" severity failure;
        end loop;
        frames(frame_count) <= result;
        frame_count <= frame_count + 1;
        value := unsigned(result(8)) & unsigned(result(7)) & unsigned(result(6)) & unsigned(result(5));
        reply := packet(unsigned(result(3)), result(4) or x"80", value);
        for i in 0 to 9 loop
            rx <= '0'; wait for BIT_PERIOD;
            for b in 0 to 7 loop rx <= reply(i)(b); wait for BIT_PERIOD; end loop;
            rx <= '1';
            -- The FPGA may start its next command right after sampling the
            -- final ACK stop bit; listen again from that stop-bit center.
            if i = 9 then wait for BIT_PERIOD / 2; else wait for BIT_PERIOD; end if;
        end loop;
    end process;

    stimulus : process
        procedure midi_byte(data : byte_t) is
        begin
            midi <= '0'; wait for MIDI_BIT;
            for i in 0 to 7 loop midi <= data(i); wait for MIDI_BIT; end loop;
            midi <= '1'; wait for MIDI_BIT;
        end procedure;
        procedure expect_burst(first : natural; hz, sound : natural; message : string) is
            type values_t is array (0 to 3) of natural;
            constant values : values_t := (hz, 0, 250, sound);
        begin
            if frame_count < first + 4 then wait until frame_count >= first + 4 for 40 ms; end if;
            assert frame_count >= first + 4 report message & ": burst not sent" severity failure;
            for k in 0 to 3 loop
                assert frames(first + k) = packet(to_unsigned(first + k, 8),
                        std_logic_vector(to_unsigned(k + 1, 8)), to_unsigned(values(k), 32))
                    report message & ": wrong command " & integer'image(k + 1) severity failure;
            end loop;
        end procedure;
    begin
        expect_burst(0, 110, 1, "Switch-mode startup");
        assert hex2 = x"FF" and hex1 = CODE(4) and hex0 = CODE(5) and hex3 = x"FF"
            report "Display should show note 45 with all MIDI indicators off" severity failure;
        assert leds(8) = '1' and leds(9) = '1' report "Gate/link LEDs wrong at startup" severity failure;

        midi_byte(x"90"); midi_byte(x"3C"); midi_byte(x"64");
        expect_burst(4, 262, 1, "MIDI Note On 60 through the MIDI_RX pin");
        assert hex2 = x"7F" and hex1 = CODE(6) and hex0 = (CODE(0) and x"7F")
            report "Display should show 60 with MIDI mode and activity points lit" severity failure;
        assert leds(8) = '1' report "LEDR8 should show a held MIDI note" severity failure;

        midi_byte(x"80"); midi_byte(x"3C"); midi_byte(x"00");
        expect_burst(8, 262, 0, "MIDI Note Off");
        assert leds(8) = '0' report "LEDR8 should be off with no MIDI note held" severity failure;

        switches(0) <= '1';
        expect_burst(12, 117, 1, "Moving SW0 must hand pitch back to the switches in one burst");
        assert hex2(6 downto 0) = "1111111" and hex2(7) = '1' and hex1 = CODE(4) and
               hex0(6 downto 0) = CODE(6)(6 downto 0)
            report "Display should show 46 with MIDI mode off" severity failure;
        wait for 12 ms;
        assert frame_count = 16 report "Unexpected extra burst after switch hand-back" severity failure;
        report "PASS: top level MIDI_RX pin, MIDI note bursts, LEDR8 gate, pitch-switch hand-back, decimal note display and MIDI indicators" severity note;
        stop;
    end process;
    watchdog : process begin wait for 150 ms; assert false report "MIDI top-level watchdog" severity failure; end process;
end architecture;
