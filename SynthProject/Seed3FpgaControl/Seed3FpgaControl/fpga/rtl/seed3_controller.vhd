library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use work.control_protocol.all;

entity seed3_controller is
    generic (
        CLOCK_HZ : positive := 50000000;
        BAUD : positive := 115200;
        ACK_CYCLES : positive := 1000000;
        REFRESH_CYCLES : positive := 5000000;
        LIVE_CYCLES : positive := 25000000
    );
    port (
        clk, reset : in std_logic;
        switches : in std_logic_vector(9 downto 0);
        refresh_request : in std_logic := '0';
        -- MIDI pitch/gate override; unconnected defaults keep switch-only v1 behavior.
        midi_active, midi_gate : in std_logic := '0';
        midi_note : in note_t := (others => '0');
        -- One-clock request: send opcode 05 ("BOOT"), then stay silent after
        -- its ACK until reset so the Daisy's USB DFU bootloader is undisturbed.
        bootloader_request : in std_logic := '0';
        handed_off : out std_logic;
        uart_rx : in std_logic;
        uart_tx : out std_logic;
        ack_live, transmitting, receive_error : out std_logic;
        switch_snapshot : out std_logic_vector(9 downto 0);
        -- Atomic DSP state: published only after all four snapshot commands ACK.
        audio_frequency : out unsigned(15 downto 0) := to_unsigned(110, 16);
        audio_waveform : out unsigned(1 downto 0) := (others => '0');
        audio_level : out unsigned(9 downto 0) := (others => '0');
        audio_gate : out std_logic := '0';
        audio_enabled : out std_logic := '0'
    );
end entity;

architecture rtl of seed3_controller is
    type state_t is (IDLE, BUILD, SEND_BYTE, BYTE_BUSY, WAIT_ACK, BOOT_HANDED_OFF);
    signal state : state_t := IDLE;
    signal snapshot : std_logic_vector(9 downto 0) := (others => '0');
    -- active & gate & note; all zero in switch mode so MIDI noise cannot start bursts.
    signal midi_now, midi_snapshot : std_logic_vector(8 downto 0) := (others => '0');
    signal sequence_id : unsigned(7 downto 0) := (others => '0');
    signal command_index : natural range 0 to 4 := 0; -- 0..3 = state burst, 4 = bootloader.
    signal boot_pending : std_logic := '0';
    signal byte_index : natural range 0 to 9 := 0;
    signal frame : frame_t := (others => (others => '0'));
    signal opcode : byte_t := x"01";
    signal requested : word_t := (others => '0');
    signal burst_done, manual_pending, live, error_latched : std_logic := '0';
    signal ack_age : natural range 0 to ACK_CYCLES - 1 := 0;
    signal refresh_age : natural range 0 to REFRESH_CYCLES := 0;
    signal live_age : natural range 0 to LIVE_CYCLES := LIVE_CYCLES;
    signal tx_valid, tx_busy, tx_done, rx_valid, rx_error : std_logic;
    signal rx_data, tx_data : byte_t;
    signal frame_valid, frame_error : std_logic;
    signal rx_version, rx_sequence, rx_opcode : byte_t;
    signal rx_value : word_t;
    signal audio_committed : std_logic := '0';
begin
    ack_live <= live;
    transmitting <= tx_busy;
    receive_error <= error_latched;
    switch_snapshot <= snapshot;
    handed_off <= '1' when state = BOOT_HANDED_OFF else '0';
    tx_valid <= '1' when state = SEND_BYTE else '0';
    tx_data <= frame(byte_index);
    midi_now <= ('1' & midi_gate & std_logic_vector(midi_note)) when midi_active = '1'
                else (others => '0');
    audio_enabled <= live and audio_committed when state /= BOOT_HANDED_OFF and
                     command_index /= 4 and boot_pending = '0' and bootloader_request = '0' else '0';

    serial : entity work.uart_8n1
        generic map (CLOCK_HZ => CLOCK_HZ, BAUD => BAUD)
        port map (clk => clk, reset => reset, rx => uart_rx, tx => uart_tx,
                  tx_data => tx_data, tx_valid => tx_valid,
                  tx_busy => tx_busy, tx_done => tx_done,
                  rx_data => rx_data, rx_valid => rx_valid, rx_error => rx_error);

    receiver : entity work.packet_receiver
        generic map (TIMEOUT_CYCLES => ACK_CYCLES)
        port map (clk => clk, reset => reset, data => rx_data, data_valid => rx_valid,
                  framing_error => rx_error, frame_valid => frame_valid, frame_error => frame_error,
                  version => rx_version, sequence_id => rx_sequence, opcode => rx_opcode, value => rx_value);

    process(clk)
        variable next_opcode : byte_t;
        variable next_value : word_t;
    begin
        if rising_edge(clk) then
            if reset = '1' then
                state <= IDLE; snapshot <= (others => '0'); midi_snapshot <= (others => '0');
                sequence_id <= (others => '0');
                command_index <= 0; byte_index <= 0; burst_done <= '0'; manual_pending <= '0';
                ack_age <= 0; refresh_age <= 0; live_age <= LIVE_CYCLES; live <= '0';
                error_latched <= '0'; boot_pending <= '0';
                audio_frequency <= to_unsigned(110,16); audio_waveform <= (others => '0');
                audio_level <= (others => '0'); audio_gate <= '0'; audio_committed <= '0';
            else
                if refresh_age < REFRESH_CYCLES then refresh_age <= refresh_age + 1; end if;
                if live_age < LIVE_CYCLES then live_age <= live_age + 1;
                else live <= '0'; end if;
                if refresh_request = '1' then manual_pending <= '1'; end if;
                if bootloader_request = '1' then boot_pending <= '1'; end if;
                if frame_error = '1' then error_latched <= '1'; end if;

                case state is
                    when IDLE =>
                        if boot_pending = '1' then
                            boot_pending <= '0'; command_index <= 4; state <= BUILD;
                        elsif burst_done = '0' or switches /= snapshot or midi_now /= midi_snapshot or
                           refresh_age = REFRESH_CYCLES or manual_pending = '1' then
                            snapshot <= switches; midi_snapshot <= midi_now;
                            command_index <= 0; refresh_age <= 0;
                            manual_pending <= '0'; state <= BUILD;
                        end if;
                    when BUILD =>
                        next_opcode := std_logic_vector(to_unsigned(command_index + 1, 8));
                        if command_index = 4 then
                            next_value := BOOTLOADER_MAGIC;
                        else
                            next_value := state_value(snapshot, midi_snapshot(8), midi_snapshot(7),
                                                      unsigned(midi_snapshot(6 downto 0)), command_index);
                        end if;
                        opcode <= next_opcode; requested <= next_value;
                        frame <= packet(sequence_id, next_opcode, next_value);
                        byte_index <= 0; state <= SEND_BYTE;
                    when SEND_BYTE =>
                        if tx_busy = '0' then state <= BYTE_BUSY; end if;
                    when BYTE_BUSY =>
                        if tx_done = '1' then
                            if byte_index = 9 then ack_age <= 0; state <= WAIT_ACK;
                            else byte_index <= byte_index + 1; state <= SEND_BYTE; end if;
                        end if;
                    when WAIT_ACK =>
                        if frame_valid = '1' and rx_version = x"01" and
                           rx_sequence = std_logic_vector(sequence_id) and
                           rx_opcode = (opcode or x"80") and rx_value = requested then
                            live <= '1'; live_age <= 0; sequence_id <= sequence_id + 1;
                            if command_index = 4 then state <= BOOT_HANDED_OFF;
                            elsif command_index = 3 then
                                audio_frequency <= resize(state_value(snapshot, midi_snapshot(8), midi_snapshot(7),
                                                             unsigned(midi_snapshot(6 downto 0)), 0),16);
                                audio_waveform <= unsigned(snapshot(7 downto 6));
                                audio_level <= resize(control_value(snapshot,2),10);
                                audio_gate <= requested(0); audio_committed <= '1';
                                burst_done <= '1'; state <= IDLE;
                            else command_index <= command_index + 1; state <= BUILD; end if;
                        elsif command_index = 4 and frame_valid = '1' and rx_version = x"01" and
                              rx_sequence = std_logic_vector(sequence_id) and rx_opcode = x"FF" then
                            -- Daisy firmware without opcode 05 rejects it: give up
                            -- and resume normal control with a fresh full burst.
                            sequence_id <= sequence_id + 1; burst_done <= '0'; state <= IDLE;
                        elsif ack_age = ACK_CYCLES - 1 then
                            -- Retain the exact frame and sequence until a matching ACK.
                            byte_index <= 0; state <= SEND_BYTE;
                        else ack_age <= ack_age + 1;
                        end if;
                    when BOOT_HANDED_OFF =>
                        null; -- TX stays idle high until KEY0/power-on reset.
                end case;
            end if;
        end if;
    end process;
end architecture;
