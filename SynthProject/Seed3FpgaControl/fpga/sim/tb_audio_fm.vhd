library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use std.env.all;
use work.audio_waveforms.all;

entity tb_audio_fm is end entity;

architecture test of tb_audio_fm is
    signal clk : std_logic := '0';
    signal reset : std_logic := '1';
    signal tick : std_logic := '0';
    signal enabled, gate : std_logic := '1';
    signal frequency : unsigned(15 downto 0) := to_unsigned(440, 16);
    signal shape : unsigned(1 downto 0) := (others => '0');
    signal level : unsigned(9 downto 0) := to_unsigned(500, 10);
    signal plain_l, plain_r, zero_l, zero_r, fm_l, fm_r : sample_t;
    signal plain_valid, zero_valid, fm_valid : std_logic;
begin
    clk <= not clk after 10 ns;

    -- Omitted generics exercise the existing default-disabled contract.
    plain : entity work.audio_dds
        port map (clk, reset, tick, enabled, gate, frequency, shape, level,
                  plain_l, plain_r, plain_valid);
    depth_zero : entity work.audio_dds
        generic map (ENABLE_FM => true, FM_DEPTH_HZ => 0)
        port map (clk, reset, tick, enabled, gate, frequency, shape, level,
                  zero_l, zero_r, zero_valid);
    modulated : entity work.audio_dds
        generic map (ENABLE_FM => true, FM_DEPTH_HZ => 100)
        port map (clk, reset, tick, enabled, gate, frequency, shape, level,
                  fm_l, fm_r, fm_valid);

    -- Zero depth must preserve the legacy samples on every master-clock edge,
    -- including reset, inactive frames, changed waveforms, release, and disable.
    zero_depth_equivalence : process
    begin
        wait until rising_edge(clk);
        wait for 1 ns;
        assert zero_l = plain_l and zero_r = plain_r and zero_valid = plain_valid
            report "FM enabled at zero depth changed legacy DDS behavior"
            severity failure;
    end process;

    stimulus : process
        constant LEFT_STEP : phase_t := phase_step(to_unsigned(440, 16));
        constant RIGHT_STEP : phase_t := phase_step(to_unsigned(880, 16));
        -- Independent rounded phase excursion for 100 Hz at 48 kHz:
        -- round(100 * 2**32 / 48000) = 8947849.
        constant DEPTH_STEP : signed(32 downto 0) := to_signed(8947849, 33);
        variable reference_left, reference_right, reference_mod : phase_t := (others => '0');
        variable reference_delta : signed(33 downto 0) := (others => '0');
        variable reference_gain : integer := 0;
        variable reference_valid : std_logic := '0';
        variable checked_frames, different_left, different_right : natural := 0;
        variable held_l, held_r : sample_t;
        variable gain_before_release : integer;

        function floor_shift(value : integer; bits : natural) return integer is
            constant divisor : positive := 2 ** bits;
        begin
            if value >= 0 then return value / divisor; end if;
            return -((-value + divisor - 1) / divisor);
        end function;

        procedure reset_all is
        begin
            wait until falling_edge(clk);
            reset <= '1'; tick <= '0';
            -- Frequency-target calculation is registered. Several reset edges
            -- make the fixed 440/880 Hz phase steps fully established.
            for i in 1 to 4 loop
                wait until rising_edge(clk); wait for 1 ns;
                assert fm_l = 0 and fm_r = 0 and fm_valid = '0'
                    report "FM DDS reset did not clear samples/valid" severity failure;
            end loop;
            wait until falling_edge(clk);
            reset <= '0';
            reference_left := (others => '0');
            reference_right := (others => '0');
            reference_mod := (others => '0');
            reference_delta := (others => '0');
            reference_gain := 0; reference_valid := '0';
        end procedure;

        procedure check_frame is
            variable previous_l, previous_r, expected_l, expected_r : sample_t;
            variable left_wide, right_wide : signed(33 downto 0);
            variable old_gain, desired_gain, difference, change, bounded : integer;
            variable waveform_l, waveform_r, modulator : sample_t;
            variable output_product : signed(48 downto 0);
            variable modulation_product : signed(56 downto 0);
        begin
            wait until falling_edge(clk);
            previous_l := fm_l; previous_r := fm_r;
            tick <= '1';
            wait until rising_edge(clk); wait for 1 ns;

            -- Frame-level mathematical oracle, independent of the RTL's three
            -- pipeline registers. Frequency modulation changes the phase
            -- increment; the newly calculated modulation applies next frame.
            left_wide := signed("00" & reference_left) + signed("00" & LEFT_STEP) + reference_delta;
            right_wide := signed("00" & reference_right) + signed("00" & RIGHT_STEP)
                          + shift_left(reference_delta, 1);
            reference_left := unsigned(left_wide(31 downto 0));
            reference_right := unsigned(right_wide(31 downto 0));
            reference_mod := reference_mod + shift_right(LEFT_STEP, 2);
            waveform_l := waveform_sample(reference_left, shape);
            waveform_r := waveform_sample(reference_right, shape);
            modulator := waveform_sample(reference_mod, to_unsigned(0, 2));
            modulation_product := modulator * DEPTH_STEP;
            reference_delta := resize(shift_right(modulation_product, 23), 34);

            old_gain := reference_gain;
            bounded := to_integer(level);
            if bounded > 500 then bounded := 500; end if;
            desired_gain := 0;
            if gate = '1' and enabled = '1' then
                if bounded = 250 then desired_gain := 4194304;
                elsif bounded = 500 then desired_gain := 8388608;
                else desired_gain := bounded * 16777; end if;
            end if;
            difference := desired_gain - reference_gain;
            if abs(difference) < 4096 then change := difference;
            else change := floor_shift(difference, 12) - floor_shift(difference, 15); end if;
            if enabled = '1' then reference_gain := reference_gain + change;
            else reference_gain := 0; end if;

            expected_l := (others => '0'); expected_r := (others => '0');
            if enabled = '1' then
                output_product := waveform_l * to_signed(old_gain, 25);
                expected_l := output_product(47 downto 24);
                output_product := waveform_r * to_signed(old_gain, 25);
                expected_r := output_product(47 downto 24);
                assert fm_l = previous_l and fm_r = previous_r
                    report "FM DDS output changed on frame edge before pipeline completion" severity failure;
            else
                assert fm_l = 0 and fm_r = 0
                    report "Disabled FM DDS did not force silence" severity failure;
                previous_l := (others => '0'); previous_r := (others => '0');
            end if;
            assert fm_valid = reference_valid
                report "FM DDS valid changed before pipeline completion" severity failure;

            wait until falling_edge(clk); tick <= '0';
            for stage in 1 to 2 loop
                wait until rising_edge(clk); wait for 1 ns;
                assert fm_l = previous_l and fm_r = previous_r and fm_valid = reference_valid
                    report "FM DDS output/valid changed before third pipeline edge" severity failure;
            end loop;
            wait until rising_edge(clk); wait for 1 ns;
            assert fm_valid = '1' report "FM DDS sample did not become valid" severity failure;
            reference_valid := '1';
            assert fm_l = expected_l and fm_r = expected_r
                report "FM PCM differs from independent accumulated-frequency reference at frame "
                       & integer'image(checked_frames)
                severity failure;
            assert abs(to_integer(fm_l)) <= 4194304 and abs(to_integer(fm_r)) <= 4194304
                report "FM output exceeds 50 percent digital peak" severity failure;
            if fm_l /= plain_l then different_left := different_left + 1; end if;
            if fm_r /= plain_r then different_right := different_right + 1; end if;
            checked_frames := checked_frames + 1;
        end procedure;
    begin
        reset_all;
        for i in 1 to 2048 loop check_frame; end loop;
        assert different_left > 1000 and different_right > 1000
            report "Enabling 100 Hz FM failed to change both carrier streams" severity failure;

        held_l := fm_l; held_r := fm_r;
        wait for 1 us;
        assert fm_l = held_l and fm_r = held_r and fm_valid = '1'
            report "FM audio advanced without a frame tick or lost sticky valid" severity failure;

        -- The FM modulator remains sine while the carrier waveform changes.
        for wave in 1 to 3 loop
            shape <= to_unsigned(wave, 2);
            for i in 1 to 128 loop check_frame; end loop;
        end loop;
        level <= to_unsigned(250, 10);
        for i in 1 to 128 loop check_frame; end loop;
        level <= to_unsigned(1023, 10);
        for i in 1 to 64 loop check_frame; end loop;

        gate <= '0';
        gain_before_release := reference_gain;
        for i in 1 to 128 loop check_frame; end loop;
        assert reference_gain < gain_before_release and reference_gain > 0
            report "FM release reference did not fade" severity failure;

        -- Disable is immediate, but oscillator/modulator phase continues.
        enabled <= '0';
        wait until rising_edge(clk); wait for 1 ns;
        assert fm_l = 0 and fm_r = 0 report "FM disable was not immediate" severity failure;
        reference_gain := 0;
        for i in 1 to 16 loop check_frame; end loop;
        enabled <= '1'; gate <= '1'; level <= to_unsigned(500, 10); shape <= (others => '0');
        for i in 1 to 128 loop check_frame; end loop;

        reset_all;
        for i in 1 to 128 loop check_frame; end loop;
        report "PASS: default/zero-depth equivalence, exact stereo FM PCM, phase-increment modulation, pipeline timing, waveform/level/gate/reset/disable, and frame-only advancement"
            severity note;
        stop;
    end process;
end architecture;

