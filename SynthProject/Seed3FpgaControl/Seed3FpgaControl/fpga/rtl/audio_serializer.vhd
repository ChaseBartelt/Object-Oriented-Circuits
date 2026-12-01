library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use work.audio_waveforms.all;

entity audio_serializer is
    generic (STALL_CYCLES : positive := 5000);
    port (
        clk, reset : in std_logic;
        bclk, fs, data_in : in std_logic;
        mclk : in std_logic := '0'; -- Optional observation only, never a clock dependency.
        enabled, samples_valid : in std_logic;
        left_sample, right_sample : in sample_t;
        data_out : out std_logic := '0';
        frame_tick, framed : out std_logic := '0';
        return_left, return_right : out sample_t := (others => '0');
        return_valid : out std_logic := '0'
    );
end entity;

architecture rtl of audio_serializer is
    signal bclk_meta, bclk_sync, bclk_previous : std_logic := '0';
    signal fs_meta, fs_sync, rx_meta, rx_sync : std_logic := '0';
    signal mclk_meta, mclk_sync : std_logic := '0';
    signal falling_pending, rising_pending : std_logic := '0';
    signal fs_previous, saw_right, locked : std_logic := '0';
    signal bit_index : natural range 0 to 31 := 0;
    signal age : natural range 0 to STALL_CYCLES := STALL_CYCLES;
    signal held_left, held_right, rx_shift, rx_left, rx_right : sample_t := (others => '0');
    signal tx_bit : std_logic := '0';
    attribute altera_attribute : string;
    attribute altera_attribute of bclk_meta, bclk_sync, fs_meta, fs_sync,
                                  rx_meta, rx_sync, mclk_meta, mclk_sync : signal is
        "-name SYNCHRONIZER_IDENTIFICATION FORCED_IF_ASYNCHRONOUS";
    -- Keep optional return-path words and MCLK observation in the real FPGA,
    -- even though this version intentionally does not mix ADC return into audio.
    attribute preserve : boolean;
    attribute noprune : boolean;
    attribute preserve of rx_left, rx_right, mclk_meta, mclk_sync : signal is true;
    attribute noprune of rx_left, rx_right, mclk_meta, mclk_sync : signal is true;
begin
    data_out <= tx_bit;
    framed <= locked;
    return_left <= rx_left; return_right <= rx_right;
    process(clk)
        variable pair_left, pair_right, capture : sample_t;
        variable slot_fs : std_logic;
    begin
        if rising_edge(clk) then
            bclk_meta <= bclk; bclk_sync <= bclk_meta; bclk_previous <= bclk_sync;
            fs_meta <= fs; fs_sync <= fs_meta; rx_meta <= data_in; rx_sync <= rx_meta;
            mclk_meta <= mclk; mclk_sync <= mclk_meta;
            falling_pending <= bclk_previous and not bclk_sync;
            rising_pending <= (not bclk_previous) and bclk_sync;
            frame_tick <= '0'; return_valid <= '0';
            if reset = '1' then
                bclk_previous <= '0'; falling_pending <= '0'; rising_pending <= '0';
                locked <= '0'; saw_right <= '0'; fs_previous <= '0';
                bit_index <= 0; age <= STALL_CYCLES; tx_bit <= '0';
                held_left <= (others => '0'); held_right <= (others => '0');
                rx_shift <= (others => '0'); rx_left <= (others => '0'); rx_right <= (others => '0');
            else
                if age < STALL_CYCLES then age <= age + 1;
                else locked <= '0'; saw_right <= '0'; tx_bit <= '0'; bit_index <= 0; end if;
                -- The extra pending cycle lets FS settle after the common
                -- external falling edge: <=4 system clocks from wire to launch.
                if falling_pending = '1' then
                    -- FS may lag external BCLK by 20 ns. The deferred event
                    -- FFs form its gated second capture stage; fs_meta has at
                    -- least one settling clock for <=30 ns total FS skew.
                    slot_fs := fs_meta;
                    age <= 0; fs_previous <= slot_fs;
                    if locked = '0' then
                        tx_bit <= '0';
                        if slot_fs = '0' then saw_right <= '1';
                        elsif saw_right = '1' then
                            locked <= '1'; frame_tick <= '1'; bit_index <= 1;
                            pair_left := (others => '0'); pair_right := (others => '0');
                            if enabled = '1' and samples_valid = '1' then pair_left := left_sample; pair_right := right_sample; end if;
                            held_left <= pair_left; held_right <= pair_right; tx_bit <= pair_left(23);
                        end if;
                    elsif slot_fs /= fs_previous then
                        if bit_index /= 0 then
                            -- Short/malformed slots: never shift a partial word
                            -- into the next channel; re-acquire a left boundary.
                            locked <= '0'; saw_right <= not slot_fs; tx_bit <= '0'; bit_index <= 0;
                        else
                            bit_index <= 1;
                            if slot_fs = '1' then
                                frame_tick <= '1';
                                pair_left := (others => '0'); pair_right := (others => '0');
                                if enabled = '1' and samples_valid = '1' then pair_left := left_sample; pair_right := right_sample; end if;
                                held_left <= pair_left; held_right <= pair_right; tx_bit <= pair_left(23);
                            else tx_bit <= held_right(23); end if;
                        end if;
                    elsif bit_index = 0 then
                        locked <= '0'; saw_right <= not slot_fs; tx_bit <= '0';
                    else
                        tx_bit <= '0'; -- Eight zero pad bits after each 24-bit word.
                        if bit_index < 24 then
                            if slot_fs = '1' then tx_bit <= held_left(23-bit_index);
                            else tx_bit <= held_right(23-bit_index); end if;
                        end if;
                        if bit_index = 31 then bit_index <= 0; else bit_index <= bit_index + 1; end if;
                    end if;
                end if;
                if rising_pending = '1' and locked = '1' then
                    if bit_index >= 1 and bit_index <= 24 then
                        capture := rx_shift; capture(24-bit_index) := rx_sync; rx_shift <= capture;
                        if bit_index = 24 then
                            if fs_sync = '1' then rx_left <= capture;
                            else rx_right <= capture; return_valid <= '1'; end if;
                        end if;
                    end if;
                end if;
            end if;
        end if;
    end process;
end architecture;
