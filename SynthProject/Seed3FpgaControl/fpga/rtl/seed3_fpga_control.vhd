library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use work.control_protocol.all;

entity seed3_fpga_control is
    generic (
        -- KEY1 held this long with SW9 up (muted) sends the Daisy into its USB
        -- DFU bootloader. 150,000,000 cycles = 3 s at 50 MHz.
        BOOT_HOLD_CYCLES : positive := 150000000;
        DEBOUNCE_CYCLES : positive := 500000; -- 10 ms; override only in focused simulations.
        ENABLE_FM : boolean := false;
        FM_DEPTH_HZ : natural range 0 to 2000 := 100
    );
    port (
        MAX10_CLK1_50 : in std_logic;
        KEY : in std_logic_vector(1 downto 0);
        SW : in std_logic_vector(9 downto 0);
        LEDR : out std_logic_vector(9 downto 0);
        UART_TX : out std_logic;
        UART_RX : in std_logic;
        -- MIDI IN, 31250 baud 3.3 V logic. Idle-high default lets switch-only
        -- benches leave it unconnected; the board pin has a weak pull-up.
        MIDI_RX : in std_logic := '1';
        -- External SAI2, Daisy clock master. 24-bit MSB-justified in 32-bit
        -- slots, FS high = left. Defaults keep existing UART-only benches.
        AUDIO_BCLK, AUDIO_FS, AUDIO_RX : in std_logic := '0';
        AUDIO_MCLK : in std_logic := '0'; -- Optional; never required by DDS.
        AUDIO_TX : out std_logic := '0';
        -- Common-anode displays: bits 0..6 = segments a..g, bit 7 = DP; low = lit.
        HEX0, HEX1, HEX2, HEX3, HEX4, HEX5 : out std_logic_vector(7 downto 0)
    );
end entity;

architecture rtl of seed3_fpga_control is
    signal reset_release : std_logic_vector(2 downto 0) := (others => '0');
    signal reset, controller_reset, controls_ready : std_logic;
    signal controls : std_logic_vector(11 downto 0);
    signal controller_switches : std_logic_vector(9 downto 0);
    signal reset_key_n : std_logic;
    signal chord_guard : std_logic := '0';
    signal chord_release_age : natural range 0 to DEBOUNCE_CYCLES := 0;
    signal guard_key_meta, guard_key_sync : std_logic_vector(1 downto 0) := "11";
    signal snapshot : std_logic_vector(9 downto 0);
    signal refresh_pressed, refresh_request : std_logic := '0';
    signal ack_live, transmitting, receive_error : std_logic;
    signal pitch_seen : std_logic_vector(5 downto 0) := (others => '0');
    signal midi_release, controller_midi : std_logic;
    signal midi_active, midi_gate, midi_activity, midi_error : std_logic;
    signal midi_note, shown_note : note_t;
    signal boot_hold : natural range 0 to BOOT_HOLD_CYCLES := 0;
    signal boot_request : std_logic := '0';
    signal boot_handed_off : std_logic;
    signal audio_frequency : unsigned(15 downto 0);
    signal audio_shape : unsigned(1 downto 0);
    signal audio_level : unsigned(9 downto 0);
    signal audio_gate, audio_enabled, audio_tick, audio_framed, audio_ready, audio_reset : std_logic;
    signal audio_left, audio_right, adc_left, adc_right : signed(23 downto 0);
    attribute altera_attribute : string;
    attribute altera_attribute of reset_release, guard_key_meta, guard_key_sync : signal is
        "-name SYNCHRONIZER_IDENTIFICATION FORCED_IF_ASYNCHRONOUS";

    constant BLANK : std_logic_vector(7 downto 0) := (others => '1');

    -- Active-low segments a..g in bits 0..6; decimal point (bit 7) off.
    function digit(value : natural range 0 to 9) return std_logic_vector is
        type patterns_t is array (0 to 9) of std_logic_vector(6 downto 0);
        constant lit : patterns_t := ("0111111", "0000110", "1011011", "1001111", "1100110",
                                      "1101101", "1111101", "0000111", "1111111", "1101111");
    begin
        return '1' & not lit(value);
    end;
begin
    -- A single KEY0 press still resets. Both buttons form a bootloader chord;
    -- remember the chord through either release order so KEY1 release cannot
    -- accidentally reset the controller and undo an acknowledged DFU handoff.
    process(MAX10_CLK1_50)
    begin
        if rising_edge(MAX10_CLK1_50) then
            guard_key_meta <= KEY; guard_key_sync <= guard_key_meta;
            if guard_key_sync = "00" then chord_guard <= '1'; chord_release_age <= 0;
            elsif guard_key_sync /= "11" then chord_release_age <= 0;
            elsif chord_release_age < DEBOUNCE_CYCLES then chord_release_age <= chord_release_age + 1;
            else chord_guard <= '0'; end if;
        end if;
    end process;
    reset_key_n <= '0' when KEY(0) = '0' and KEY(1) = '1' and chord_guard = '0' else '1';
    process(MAX10_CLK1_50, reset_key_n)
    begin
        if reset_key_n = '0' then reset_release <= (others => '0');
        elsif rising_edge(MAX10_CLK1_50) then reset_release <= reset_release(1 downto 0) & '1'; end if;
    end process;
    reset <= not reset_release(2);

    switches : entity work.debounce
        generic map (WIDTH => 12, STABLE_CYCLES => DEBOUNCE_CYCLES)
        port map (clk => MAX10_CLK1_50, reset => reset,
                  asynchronous => (not KEY(0)) & (not KEY(1)) & SW, stable => controls, ready => controls_ready);
    -- Do not briefly send gate-on defaults before the initial physical switch
    -- snapshot is stable (especially when SW9 is already set to mute).
    controller_reset <= reset or not controls_ready;

    process(MAX10_CLK1_50)
    begin
        if rising_edge(MAX10_CLK1_50) then
            refresh_request <= '0';
            if reset = '1' then refresh_pressed <= '0';
            else
                refresh_request <= controls(10) and not refresh_pressed;
                refresh_pressed <= controls(10);
            end if;
            pitch_seen <= controls(5 downto 0);

            -- One request per continuous KEY1+mute hold OR both-button hold.
            boot_request <= '0';
            if controller_reset = '1' or controls(10) = '0' or (controls(9) = '0' and controls(11) = '0') then
                boot_hold <= 0;
            elsif boot_hold < BOOT_HOLD_CYCLES then
                boot_hold <= boot_hold + 1;
                if boot_hold = BOOT_HOLD_CYCLES - 1 then boot_request <= '1'; end if;
            end if;
        end if;
    end process;
    -- Moving any pitch switch (SW0..SW5) hands pitch back to the switches. The
    -- controller sees MIDI as inactive in that same clock, so it never sends a
    -- burst that mixes the new switch snapshot with the old MIDI state.
    midi_release <= '1' when controller_reset = '0' and controls(5 downto 0) /= pitch_seen else '0';
    controller_midi <= midi_active and not midi_release;
    controller_switches(8 downto 0) <= controls(8 downto 0);
    controller_switches(9) <= controls(9) or (controls(10) and controls(11));

    midi : entity work.midi_note_input
        port map (clk => MAX10_CLK1_50, reset => controller_reset, midi_rx => MIDI_RX,
                  exit_midi => midi_release, active => midi_active, gate => midi_gate,
                  note => midi_note, activity => midi_activity, receive_error => midi_error);

    controller : entity work.seed3_controller
        port map (clk => MAX10_CLK1_50, reset => controller_reset, switches => controller_switches,
                  refresh_request => refresh_request, midi_active => controller_midi,
                  midi_gate => midi_gate, midi_note => midi_note,
                  bootloader_request => boot_request, handed_off => boot_handed_off,
                  uart_rx => UART_RX, uart_tx => UART_TX,
                  ack_live => ack_live, transmitting => transmitting, receive_error => receive_error,
                  switch_snapshot => snapshot, audio_frequency => audio_frequency,
                  audio_waveform => audio_shape, audio_level => audio_level,
                  audio_gate => audio_gate, audio_enabled => audio_enabled);

    audio_reset <= controller_reset or not audio_framed;
    oscillator : entity work.audio_dds
        generic map (ENABLE_FM => ENABLE_FM, FM_DEPTH_HZ => FM_DEPTH_HZ)
        port map (clk => MAX10_CLK1_50, reset => audio_reset, frame_tick => audio_tick,
                  enabled => audio_enabled, gate => audio_gate, frequency => audio_frequency,
                  shape => audio_shape, level => audio_level, left_sample => audio_left,
                  right_sample => audio_right, samples_valid => audio_ready);
    serializer : entity work.audio_serializer
        port map (clk => MAX10_CLK1_50, reset => controller_reset,
                  bclk => AUDIO_BCLK, fs => AUDIO_FS, data_in => AUDIO_RX, mclk => AUDIO_MCLK,
                  enabled => audio_enabled, samples_valid => audio_ready,
                  left_sample => audio_left, right_sample => audio_right, data_out => AUDIO_TX,
                  frame_tick => audio_tick, framed => audio_framed,
                  return_left => adc_left, return_right => adc_right, return_valid => open);

    LEDR(5 downto 0) <= snapshot(5 downto 0);
    LEDR(6) <= receive_error; -- Sticky malformed/partial receive frame; KEY0 clears.
    LEDR(7) <= transmitting;
    -- Requested sound gate after initial debounce: SW9 down and, in MIDI mode, a held note.
    LEDR(8) <= (not snapshot(9)) and controls_ready and ((not midi_active) or midi_gate);
    LEDR(9) <= ack_live;       -- At least one matching ACK in the last 500 ms.

    -- HEX2..HEX0: requested MIDI note number in decimal (switch mode: 45 + SW0..SW5).
    -- DPs: HEX0 = MIDI byte activity, HEX1 = sticky MIDI framing error, HEX2 = MIDI mode.
    shown_note <= midi_note when midi_active = '1'
                  else to_unsigned(45, 7) + unsigned(snapshot(5 downto 0));
    process(all)
        variable n : natural range 0 to 127;
    begin
        n := to_integer(shown_note);
        HEX0 <= digit(n mod 10);
        HEX1 <= digit((n / 10) mod 10);
        HEX2 <= digit(n / 100);
        if n < 10 then HEX1 <= BLANK; end if;
        if n < 100 then HEX2 <= BLANK; end if;
        if controls_ready = '0' then HEX0 <= BLANK; HEX1 <= BLANK; HEX2 <= BLANK; end if;
        HEX0(7) <= not midi_activity;
        HEX1(7) <= not midi_error;
        HEX2(7) <= not midi_active;
    end process;
    -- HEX5..HEX3 spell "dFU" once the Daisy acknowledged the bootloader command.
    HEX5 <= x"A1" when boot_handed_off = '1' else BLANK;
    HEX4 <= x"8E" when boot_handed_off = '1' else BLANK;
    HEX3 <= x"C1" when boot_handed_off = '1' else BLANK;
end architecture;
