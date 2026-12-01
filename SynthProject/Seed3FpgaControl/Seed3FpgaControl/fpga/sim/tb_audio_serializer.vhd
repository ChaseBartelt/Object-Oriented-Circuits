library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use std.env.all;
use work.audio_waveforms.all;

entity tb_audio_serializer is end entity;
architecture test of tb_audio_serializer is
    signal clk : std_logic := '0';
    signal reset : std_logic := '1';
    signal bclk : std_logic := '1';
    signal frame_sync, rx, tx : std_logic := '0';
    signal bclk_at_pin, fs_at_pin, rx_at_pin : std_logic;
    signal enabled : std_logic := '1';
    signal l, r, returned_l, returned_r : sample_t := (others => '0');
    signal tick, framed, returned : std_logic;
    signal tick_count : natural := 0;
begin
    clk <= not clk after 10 ns;
    bclk_at_pin <= transport bclk after 8 ns;
    fs_at_pin <= transport frame_sync after 8 ns;
    rx_at_pin <= transport rx after 8 ns;
    dut : entity work.audio_serializer
        port map (clk => clk, reset => reset, bclk => bclk_at_pin, fs => fs_at_pin,
                  data_in => rx_at_pin, mclk => '0', enabled => enabled, samples_valid => '1',
                  left_sample => l, right_sample => r, data_out => tx, frame_tick => tick,
                  framed => framed, return_left => returned_l, return_right => returned_r,
                  return_valid => returned);
    process(clk)
    begin
        if rising_edge(clk) and tick = '1' then tick_count <= tick_count + 1; end if;
    end process;
    stimulus : process
        variable half : time := 162760416 fs;
        variable fs_lag : time := 0 ns;
        procedure slot(left_channel : boolean; expected, input_word : sample_t;
                       bits : positive := 32; check : boolean := true) is
            variable fs_value, expected_bit : std_logic;
        begin
            if left_channel then fs_value := '1'; else fs_value := '0'; end if;
            for i in 0 to bits-1 loop
                bclk <= '0';
                if i = 0 then frame_sync <= fs_value after fs_lag; end if;
                if i < 24 then rx <= input_word(23-i); else rx <= '0'; end if;
                if i < 24 then expected_bit := expected(23-i); else expected_bit := '0'; end if;
                -- Leave 20 ns fitted egress, 20 ns wire/skew and 20 ns receiver
                -- setup before the real Daisy rising capture edge.
                wait for half - 60 ns;
                if check then assert tx = expected_bit report "MSB/slot/pad/setup mismatch at bit " & integer'image(i) severity failure; end if;
                wait for 60 ns; bclk <= '1';
                if check then assert tx = expected_bit report "TX changed before rising capture" severity failure; end if;
                wait for half;
            end loop;
        end procedure;
        procedure pair(left_word, right_word : sample_t) is
        begin
            l <= left_word; r <= right_word;
            slot(true,left_word,to_signed(-7654321,24));
            slot(false,right_word,to_signed(6543210,24));
            assert returned_l = -7654321 and returned_r = 6543210 report "ADC return word/channel ordering mismatch" severity failure;
        end procedure;
        variable ticks_before : natural;
    begin
        -- Full clock-phase sweep and 3.0/3.072/3.2 MHz BCLK, each with FS
        -- zero delay and the H750's conservative maximum 20 ns FS delay.
        for rate in 0 to 2 loop
            case rate is
                when 0 => half := 166666667 fs;
                when 1 => half := 162760416 fs;
                when others => half := 156250000 fs;
            end case;
            for lag in 0 to 1 loop
                fs_lag := lag * 20 ns;
                for phase in 0 to 19 loop
                    reset <= '1'; bclk <= '1'; frame_sync <= '0'; enabled <= '1';
                    wait until rising_edge(clk);
                    wait for 200 ns + phase*1 ns;
                    reset <= '0'; ticks_before := tick_count;
                    slot(false,to_signed(0,24),to_signed(0,24));
                    pair(to_signed(-8388608,24),to_signed(8388607,24));
                    pair(to_signed(-1,24),to_signed(0,24));
                    pair(signed'(x"123456"),signed'(x"FEDCBA"));
                    assert tick_count = ticks_before + 3 report "DDS frame tick count is not one per stereo frame" severity failure;
                end loop;
            end loop;
        end loop;

        -- A pair is held through both slots, despite producer changes mid-frame.
        l <= to_signed(123,24); r <= to_signed(-456,24);
        slot(true,to_signed(123,24),to_signed(0,24));
        l <= to_signed(789,24); r <= to_signed(-987,24);
        slot(false,to_signed(-456,24),to_signed(0,24));
        pair(to_signed(789,24),to_signed(-987,24));
        enabled <= '0'; pair(to_signed(0,24),to_signed(0,24));
        enabled <= '1';

        -- Malformed 16-bit slot must unlock, then clean framing must recover.
        slot(true,to_signed(0,24),to_signed(0,24),16,false);
        slot(false,to_signed(0,24),to_signed(0,24),32,false);
        assert framed = '0' report "Malformed slot did not invalidate framing" severity failure;
        pair(to_signed(-1234,24),to_signed(5678,24));
        -- Clock stall forces zero and a fresh right->left acquisition.
        wait for 110 us;
        assert framed = '0' and tx = '0' report "Clock stall left stale audio active" severity failure;
        slot(false,to_signed(0,24),to_signed(0,24));
        pair(to_signed(-8388608,24),to_signed(8388607,24));
        report "PASS: 120 phase/rate/FS-lag cases, signed24+8 framing, stereo atomicity, ADCreturn, enable, malformed-slot and clock-stall recovery" severity note;
        stop;
    end process;
end architecture;
