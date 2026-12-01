library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use std.env.all;
use work.audio_waveforms.all;

entity tb_audio_dds is end entity;
architecture test of tb_audio_dds is
    signal clk : std_logic := '0';
    signal reset : std_logic := '1';
    signal tick, enabled, gate : std_logic := '0';
    signal frequency : unsigned(15 downto 0) := to_unsigned(440,16);
    signal shape : unsigned(1 downto 0) := (others => '0');
    signal level : unsigned(9 downto 0) := to_unsigned(500,10);
    signal l, r : sample_t;
    signal valid : std_logic;
begin
    clk <= not clk after 10 ns;
    dut : entity work.audio_dds
        port map (clk => clk, reset => reset, frame_tick => tick, enabled => enabled,
                  gate => gate, frequency => frequency, shape => shape, level => level,
                  left_sample => l, right_sample => r, samples_valid => valid);
    stimulus : process
        procedure sample is
        begin
            wait until falling_edge(clk); tick <= '1';
            wait until falling_edge(clk); tick <= '0'; wait for 100 ns;
        end procedure;
        variable previous_l, previous_r, frozen_l, frozen_r : sample_t := (others => '0');
        variable crossings_l, crossings_r : natural := 0;
        variable first_gate_peak, peak, muted_peak : natural := 0;
    begin
        -- Independent known waveform extrema and wrap/sign checks.
        assert waveform_sample(x"00000000","00") = 0 severity failure;
        assert waveform_sample(x"40000000","00") = 8388607 severity failure;
        assert waveform_sample(x"C0000000","00") = -8388607 severity failure;
        assert waveform_sample(x"40000000","01") = 8388607 severity failure;
        assert waveform_sample(x"C0000000","01") = -8388608 severity failure;
        assert waveform_sample(x"80000000","10") = -8388608 severity failure;
        assert waveform_sample(x"FFFFFFFF","11") = -8388608 severity failure;
        wait for 100 ns; reset <= '0'; enabled <= '1'; gate <= '1';
        -- Accelerate wall time only: every tick remains exactly one 48 kHz
        -- sample for phase/envelope math; no independent DDS timer is present.
        for i in 1 to 48000 loop
            sample;
            assert abs(to_integer(l)) <= 4194304 and abs(to_integer(r)) <= 4194304 report "Amplitude exceeds 50% digital peak" severity failure;
            if l >= 0 and previous_l < 0 then crossings_l := crossings_l + 1; end if;
            if r >= 0 and previous_r < 0 then crossings_r := crossings_r + 1; end if;
            if i <= 4800 and abs(to_integer(l)) > first_gate_peak then first_gate_peak := abs(to_integer(l)); end if;
            previous_l := l; previous_r := r;
        end loop;
        assert crossings_l >= 439 and crossings_l <= 440 and crossings_r >= 879 and crossings_r <= 880 report "DDS frequency/stereo octave wrong" severity failure;
        assert first_gate_peak > 2000000 and first_gate_peak < 3000000 report "Envelope does not slew over about 100 ms" severity failure;
        -- Outputs/phase must not free-run between Daisy frame ticks.
        frozen_l := l; frozen_r := r; wait for 10 us;
        assert l = frozen_l and r = frozen_r report "DDS advanced without a Daisy frame" severity failure;
        for wave in 1 to 3 loop
            shape <= to_unsigned(wave,2); peak := 0;
            for i in 1 to 2400 loop sample; if abs(to_integer(l)) > peak then peak := abs(to_integer(l)); end if; end loop;
            assert peak > 4000000 and peak <= 4194304 report "Waveform selection or gain wrong" severity failure;
        end loop;
        -- A pitch jump must not become the new phase step immediately.
        shape <= "11"; frequency <= to_unsigned(880,16); crossings_l := 0; previous_l := l;
        for i in 1 to 960 loop
            sample; if l >= 0 and previous_l < 0 then crossings_l := crossings_l + 1; end if; previous_l := l;
        end loop;
        assert crossings_l >= 10 and crossings_l <= 15 report "Pitch change did not slew over about 20 ms" severity failure;
        gate <= '0'; muted_peak := 0;
        for i in 1 to 4800 loop
            sample; if i > 4700 and abs(to_integer(l)) > muted_peak then muted_peak := abs(to_integer(l)); end if;
        end loop;
        assert muted_peak > 1000000 and muted_peak < 2000000 report "Gate release did not fade over about 100 ms" severity failure;
        enabled <= '0'; wait for 100 ns;
        assert l = 0 and r = 0 report "Link/boot disable failed to force silence" severity failure;
        report "PASS: sineROM/extrema, stereo440/880Hz, frame-onlyDDS, fourwaveforms, boundedgain, pitch and envelope slew, safe disable" severity note;
        stop;
    end process;
end architecture;
