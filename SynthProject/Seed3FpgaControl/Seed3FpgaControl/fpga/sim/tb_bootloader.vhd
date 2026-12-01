-- Daisy bootloader hand-off: opcode 05 "BOOT", rejection fallback, silence
-- after the ACK, and the top-level KEY1-hold / SW9-mute interlock.
library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use std.env.all;
use work.control_protocol.all;

entity tb_bootloader_controller is end entity;
architecture test of tb_bootloader_controller is
    constant BIT_PERIOD : time := 8680 ns;
    -- Independent golden bytes from tools/protocol_reference.py.
    constant GOLDEN_BOOT : frame_t := (x"A5",x"5A",x"01",x"00",x"05",x"42",x"4F",x"4F",x"54",x"77");
    signal clk : std_logic := '0';
    signal reset : std_logic := '1';
    signal switches : std_logic_vector(9 downto 0) := (others => '0');
    signal request, reject_boot : std_logic := '0';
    signal rx : std_logic := '1';
    signal tx, handed_off : std_logic;
    type capture_t is array (0 to 31) of frame_t;
    signal frames : capture_t := (others => (others => (others => '0')));
    signal frame_count : natural := 0;
begin
    clk <= not clk after 10 ns;
    dut : entity work.seed3_controller
        generic map (ACK_CYCLES => 120000)
        port map (clk => clk, reset => reset, switches => switches,
                  bootloader_request => request, handed_off => handed_off,
                  uart_rx => rx, uart_tx => tx, ack_live => open, transmitting => open,
                  receive_error => open, switch_snapshot => open);

    -- Daisy stand-in. With reject_boot set it answers opcode 05 like the
    -- previous firmware: error reply FF, value 2 (unknown opcode).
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
        if result(4) = x"05" and reject_boot = '1' then
            reply := packet(unsigned(result(3)), x"FF", to_unsigned(2, 32));
        else
            reply := packet(unsigned(result(3)), result(4) or x"80", value);
        end if;
        for i in 0 to 9 loop
            rx <= '0'; wait for BIT_PERIOD;
            for b in 0 to 7 loop rx <= reply(i)(b); wait for BIT_PERIOD; end loop;
            rx <= '1';
            if i = 9 then wait for BIT_PERIOD / 2; else wait for BIT_PERIOD; end if;
        end loop;
    end process;

    stimulus : process
        procedure await_frames(count : natural; message : string) is
        begin
            if frame_count < count then wait until frame_count >= count for 30 ms; end if;
            assert frame_count >= count report message severity failure;
        end procedure;
        procedure expect_burst(first, sequence_base : natural; sound : natural; message : string) is
            type values_t is array (0 to 3) of natural;
            constant values : values_t := (110, 0, 250, sound);
        begin
            await_frames(first + 4, message & ": burst not sent");
            for k in 0 to 3 loop
                assert frames(first + k) = packet(to_unsigned(sequence_base + k, 8),
                        std_logic_vector(to_unsigned(k + 1, 8)), to_unsigned(values(k), 32))
                    report message & ": wrong command " & integer'image(k + 1) severity failure;
            end loop;
        end procedure;
        procedure pulse_request is
        begin
            wait until rising_edge(clk); request <= '1';
            wait until rising_edge(clk); request <= '0';
        end procedure;
    begin
        assert packet(to_unsigned(0, 8), x"05", BOOTLOADER_MAGIC) = GOLDEN_BOOT
            report "Bootloader packet differs from the reference encoder" severity failure;
        wait for 100 ns; wait until rising_edge(clk); reset <= '0';
        expect_burst(0, 0, 1, "Startup");

        -- Firmware without opcode 05 rejects it: resume normal control.
        reject_boot <= '1';
        pulse_request;
        await_frames(5, "Bootloader command not sent");
        assert frames(4) = packet(to_unsigned(4, 8), x"05", BOOTLOADER_MAGIC)
            report "Wrong bootloader command frame" severity failure;
        expect_burst(5, 5, 1, "Rejected bootloader command must resume with a full burst");
        assert handed_off = '0' report "Rejected command must not hand off" severity failure;

        -- Accepted: exactly one opcode 05 frame, then permanent silence.
        reject_boot <= '0';
        pulse_request;
        await_frames(10, "Second bootloader command not sent");
        assert frames(9) = packet(to_unsigned(9, 8), x"05", BOOTLOADER_MAGIC)
            report "Wrong second bootloader command frame" severity failure;
        wait for 2 ms;
        assert handed_off = '1' report "ACKed bootloader command did not hand off" severity failure;
        switches <= (others => '1'); pulse_request;
        wait for 30 ms;
        assert frame_count = 10 and tx = '1'
            report "FPGA transmitted after the bootloader hand-off" severity failure;

        reset <= '1'; wait for 100 ns; wait until rising_edge(clk); reset <= '0';
        switches <= (others => '0');
        assert handed_off = '0' report "Reset did not leave the hand-off state" severity failure;
        expect_burst(10, 0, 1, "Reset resumes normal control after hand-off");
        report "PASS: opcode 05 BOOT golden frame, rejection fallback to a full burst, silence after ACK, reset recovery" severity note;
        stop;
    end process;
    watchdog : process begin wait for 200 ms; assert false report "Bootloader controller watchdog" severity failure; end process;
end architecture;

library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use std.env.all;
use work.control_protocol.all;

entity tb_bootloader_top is end entity;
architecture test of tb_bootloader_top is
    constant BIT_PERIOD : time := 8680 ns;
    signal clk : std_logic := '0';
    signal keys : std_logic_vector(1 downto 0) := "11";
    signal switches : std_logic_vector(9 downto 0) := (others => '0');
    signal hex3, hex4, hex5 : std_logic_vector(7 downto 0);
    signal rx : std_logic := '1';
    signal tx : std_logic;
    type capture_t is array (0 to 31) of frame_t;
    signal frames : capture_t := (others => (others => (others => '0')));
    signal frame_count : natural := 0;
begin
    clk <= not clk after 10 ns;
    -- 1 ms hold instead of 3 s keeps the simulation short; logic is identical.
    dut : entity work.seed3_fpga_control
        generic map (BOOT_HOLD_CYCLES => 50000)
        port map (MAX10_CLK1_50 => clk, KEY => keys, SW => switches, LEDR => open,
                  UART_TX => tx, UART_RX => rx,
                  HEX3 => hex3, HEX4 => hex4, HEX5 => hex5);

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
            if i = 9 then wait for BIT_PERIOD / 2; else wait for BIT_PERIOD; end if;
        end loop;
    end process;

    stimulus : process
        procedure await_frames(count : natural; message : string) is
        begin
            if frame_count < count then wait until frame_count >= count for 40 ms; end if;
            assert frame_count >= count report message severity failure;
        end procedure;
        variable boot_frames : natural;
    begin
        await_frames(4, "Startup burst missing");

        -- Interlock: KEY1 held with SW9 down (playing) only resends settings.
        keys(1) <= '0'; wait for 20 ms; keys(1) <= '1';
        await_frames(8, "KEY1 refresh burst missing");
        wait for 15 ms;
        boot_frames := 0;
        for i in 0 to frame_count - 1 loop
            if frames(i)(4) = x"05" then boot_frames := boot_frames + 1; end if;
        end loop;
        assert boot_frames = 0 report "KEY1 hold with SW9 down sent the bootloader command" severity failure;
        assert hex5 = x"FF" and hex4 = x"FF" and hex3 = x"FF" report "dFU shown without hand-off" severity failure;

        -- SW9 up (mute), then hold KEY1: refresh burst, then one opcode 05 frame.
        switches(9) <= '1';
        await_frames(12, "Mute burst missing");
        assert frames(11)(4) = x"04" and frames(11)(5) = x"00" report "SW9 up did not mute" severity failure;
        keys(1) <= '0'; wait for 25 ms; keys(1) <= '1';
        await_frames(17, "Bootloader command missing after KEY1 hold with SW9 up");
        assert frames(16) = packet(to_unsigned(16, 8), x"05", BOOTLOADER_MAGIC)
            report "Wrong top-level bootloader frame" severity failure;
        wait for 2 ms;
        assert hex5 = x"A1" and hex4 = x"8E" and hex3 = x"C1" report "Display does not show dFU" severity failure;
        switches(9) <= '0'; wait for 30 ms;
        assert frame_count = 17 and tx = '1' report "FPGA transmitted after hand-off" severity failure;
        report "PASS: top level KEY1 hold needs SW9 up; one BOOT frame; dFU display; UART silent after hand-off" severity note;
        stop;
    end process;
    watchdog : process begin wait for 300 ms; assert false report "Bootloader top-level watchdog" severity failure; end process;
end architecture;
