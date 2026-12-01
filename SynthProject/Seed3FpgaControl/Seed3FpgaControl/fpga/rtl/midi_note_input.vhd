library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use work.control_protocol.all;

-- MIDI IN at 31250 baud, 8N1, 3.3 V idle-high logic, to one monophonic note.
-- * Omni: Note On/Off on every channel is accepted.
-- * Running status, real-time bytes (F8..FF) between data bytes, and SysEx are
--   handled. Note On with velocity 0 is a Note Off.
-- * The latest Note On sets the pitch. Releasing that note falls back to the
--   highest note still held; the gate closes when no note is held.
-- * CC 120 (All Sound Off), CC 123 (All Notes Off) and System Reset (FF)
--   release every note.
-- * The first Note On enters MIDI mode. exit_midi (or reset) returns to switch
--   mode and forgets held notes.
entity midi_note_input is
    generic (
        CLOCK_HZ : positive := 50000000;
        ACTIVITY_CYCLES : positive := 2500000 -- 50 ms activity indication.
    );
    port (
        clk, reset : in std_logic;
        midi_rx : in std_logic;
        exit_midi : in std_logic;
        active, gate : out std_logic;
        note : out note_t;
        activity, receive_error : out std_logic
    );
end entity;

architecture rtl of midi_note_input is
    constant NO_NOTES : std_logic_vector(127 downto 0) := (others => '0');
    signal rx_data : byte_t;
    signal rx_valid, rx_error : std_logic;
    signal status : byte_t := x"00"; -- Running status; bit 7 clear = none.
    signal have_first : std_logic := '0';
    signal first : note_t := (others => '0');
    signal held : std_logic_vector(127 downto 0) := (others => '0');
    signal current : note_t := (others => '0');
    signal midi_mode, fallback_pending, error_latched : std_logic := '0';
    signal activity_age : natural range 0 to ACTIVITY_CYCLES := ACTIVITY_CYCLES;

    function highest(bits : std_logic_vector(127 downto 0)) return note_t is
    begin
        for i in 127 downto 0 loop
            if bits(i) = '1' then return to_unsigned(i, 7); end if;
        end loop;
        return to_unsigned(0, 7);
    end;
begin
    serial : entity work.uart_8n1
        generic map (CLOCK_HZ => CLOCK_HZ, BAUD => 31250)
        port map (clk => clk, reset => reset, rx => midi_rx, tx => open,
                  tx_data => x"00", tx_valid => '0', tx_busy => open, tx_done => open,
                  rx_data => rx_data, rx_valid => rx_valid, rx_error => rx_error);

    active <= midi_mode;
    gate <= '1' when midi_mode = '1' and held /= NO_NOTES else '0';
    note <= current;
    activity <= '1' when activity_age < ACTIVITY_CYCLES else '0';
    receive_error <= error_latched;

    process(clk)
        variable index : natural range 0 to 127;
    begin
        if rising_edge(clk) then
            if reset = '1' then
                status <= x"00"; have_first <= '0'; first <= (others => '0');
                held <= (others => '0'); current <= (others => '0');
                midi_mode <= '0'; fallback_pending <= '0'; error_latched <= '0';
                activity_age <= ACTIVITY_CYCLES;
            else
                if activity_age < ACTIVITY_CYCLES then activity_age <= activity_age + 1; end if;

                -- One clock after the sounding note is released, follow the
                -- highest note still held (held is registered by then).
                if fallback_pending = '1' then
                    fallback_pending <= '0';
                    if held /= NO_NOTES then current <= highest(held); end if;
                end if;

                if rx_error = '1' then
                    error_latched <= '1'; have_first <= '0';
                elsif rx_valid = '1' then
                    activity_age <= 0;
                    if rx_data(7 downto 3) = "11111" then
                        -- F8..FF real time: may interleave anywhere; keeps status.
                        if rx_data = x"FF" then held <= (others => '0'); end if;
                    elsif rx_data(7 downto 4) = x"F" then
                        -- F0..F7 SysEx/system common: cancels running status, so
                        -- SysEx payload bytes are ignored.
                        status <= x"00"; have_first <= '0';
                    elsif rx_data(7) = '1' then
                        status <= rx_data; have_first <= '0';
                    elsif status(7) = '1' then
                        case status(7 downto 4) is
                            when x"C" | x"D" => null; -- One data byte; unused.
                            when others =>
                                if have_first = '0' then
                                    first <= unsigned(rx_data(6 downto 0)); have_first <= '1';
                                else
                                    have_first <= '0';
                                    index := to_integer(first);
                                    if status(7 downto 4) = x"9" and rx_data /= x"00" then
                                        held(index) <= '1'; current <= first; midi_mode <= '1';
                                    elsif status(7 downto 4) = x"9" or status(7 downto 4) = x"8" then
                                        held(index) <= '0';
                                        if first = current then fallback_pending <= '1'; end if;
                                    elsif status(7 downto 4) = x"B" and
                                          (first = to_unsigned(120, 7) or first = to_unsigned(123, 7)) then
                                        held <= (others => '0');
                                    end if;
                                end if;
                        end case;
                    end if;
                end if;

                -- Returning to switch control wins over a same-cycle MIDI byte.
                if exit_midi = '1' then
                    midi_mode <= '0'; held <= (others => '0');
                    have_first <= '0'; fallback_pending <= '0';
                end if;
            end if;
        end if;
    end process;
end architecture;
