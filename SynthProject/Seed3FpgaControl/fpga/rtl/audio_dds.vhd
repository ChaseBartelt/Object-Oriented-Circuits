library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use work.audio_waveforms.all;

entity audio_dds is
    generic (
        ENABLE_FM : boolean := false;
        FM_DEPTH_HZ : natural range 0 to 2000 := 100
    );
    port (
        clk, reset, frame_tick : in std_logic;
        enabled, gate : in std_logic;
        frequency : in unsigned(15 downto 0);
        shape : in unsigned(1 downto 0);
        level : in unsigned(9 downto 0); -- 0..500 permille, controller commits 250/500.
        left_sample, right_sample : out sample_t := (others => '0');
        samples_valid : out std_logic := '0'
    );
end entity;

architecture rtl of audio_dds is
    -- Same rounded 48 kHz phase conversion as phase_step, with zero and
    -- sub-20 Hz modulation depths allowed (the carrier's clamp is unchanged).
    function depth_phase_step(hz : natural) return phase_t is
        constant SCALE : unsigned(35 downto 0) := x"15D867C3F";
        variable product : unsigned(51 downto 0);
    begin
        product := to_unsigned(hz,16) * SCALE + to_unsigned(32768,52);
        return product(47 downto 16);
    end;
    constant FM_ACTIVE : boolean := ENABLE_FM and FM_DEPTH_HZ /= 0;
    constant FM_DEPTH_STEP : phase_t := depth_phase_step(FM_DEPTH_HZ);
    signal phase_left, phase_right : phase_t := (others => '0');
    signal step_left, step_right : phase_t := (others => '0');
    signal target_left : phase_t := phase_step(to_unsigned(110,16));
    signal target_right : phase_t := phase_step(to_unsigned(220,16));
    signal frequency_seen : unsigned(15 downto 0) := (others => '1');
    signal gain : signed(31 downto 0) := (others => '0'); -- Q24, <= 0.5.
    signal raw_left, raw_right : sample_t := (others => '0');
    signal gain_latched : signed(24 downto 0) := (others => '0');
    signal product_left, product_right : signed(48 downto 0) := (others => '0');
    signal shape_latched : unsigned(1 downto 0) := (others => '0');
    signal stage : natural range 0 to 3 := 0;
    signal mod_phase : phase_t := (others => '0');
    signal mod_raw : sample_t := (others => '0');
    signal mod_product : signed(56 downto 0) := (others => '0');
    signal fm_delta : signed(33 downto 0) := (others => '0');
    function slew_step(current, target : phase_t) return phase_t is
        variable difference, result : signed(33 downto 0);
    begin
        difference := signed("00" & target) - signed("00" & current);
        if abs(difference) < 1024 then return target; end if;
        result := signed("00" & current) + shift_right(difference,10);
        return unsigned(result(31 downto 0));
    end;
begin
    process(clk)
        variable right_hz : unsigned(16 downto 0);
        variable bounded_level : unsigned(9 downto 0);
        variable target_gain, difference, change : signed(31 downto 0);
        variable next_left_phase, next_right_phase : signed(33 downto 0);
    begin
        if rising_edge(clk) then
            -- Calculate expensive Hz-to-phase targets only when the committed
            -- pitch changes, retaining a registered target timing stage.
            if frequency /= frequency_seen then
                target_left <= phase_step(frequency);
                right_hz := shift_left(resize(frequency,17),1);
                if right_hz > 20000 then right_hz := to_unsigned(20000,17); end if;
                target_right <= phase_step(resize(right_hz,16));
                frequency_seen <= frequency;
            end if;
            if reset = '1' then
                phase_left <= (others => '0'); phase_right <= (others => '0');
                step_left <= target_left; step_right <= target_right;
                gain <= (others => '0'); stage <= 0; samples_valid <= '0';
                left_sample <= (others => '0'); right_sample <= (others => '0');
                mod_phase <= (others => '0'); mod_raw <= (others => '0');
                mod_product <= (others => '0'); fm_delta <= (others => '0');
            else
                if enabled = '0' then
                    gain <= (others => '0');
                    left_sample <= (others => '0'); right_sample <= (others => '0');
                end if;
                if frame_tick = '1' then
                    if FM_ACTIVE then
                        -- Independent sine modulator at one quarter of the
                        -- smoothed left pitch. The prior completed frame's
                        -- signed delta changes frequency, not lookup phase.
                        mod_phase <= mod_phase + shift_right(step_left,2);
                        next_left_phase := signed("00" & phase_left)
                                           + signed("00" & step_left) + fm_delta;
                        next_right_phase := signed("00" & phase_right)
                                            + signed("00" & step_right)
                                            + shift_left(fm_delta,1);
                        -- Low 32 bits retain phase wrap, including through-zero FM.
                        phase_left <= unsigned(next_left_phase(31 downto 0));
                        phase_right <= unsigned(next_right_phase(31 downto 0));
                    else
                        phase_left <= phase_left + step_left;
                        phase_right <= phase_right + step_right;
                    end if;
                    -- One-pole pitch tau 1024/48000 = 21.3 ms.
                    step_left <= slew_step(step_left,target_left);
                    step_right <= slew_step(step_right,target_right);
                    bounded_level := level;
                    if bounded_level > 500 then bounded_level := to_unsigned(500,10); end if;
                    target_gain := (others => '0');
                    if gate = '1' and enabled = '1' then
                        -- Exact gains for the panel's 25/50% settings.
                        if bounded_level = 250 then target_gain := to_signed(4194304,32);
                        elsif bounded_level = 500 then target_gain := to_signed(8388608,32);
                        else target_gain := signed(resize(bounded_level * to_unsigned(16777,15),32)); end if;
                    end if;
                    difference := target_gain - gain;
                    -- (1/4096 - 1/32768) gives a 97.5 ms envelope tau.
                    if abs(difference) < 4096 then change := difference;
                    else change := shift_right(difference,12) - shift_right(difference,15); end if;
                    if enabled = '1' then gain <= gain + change; end if;
                    gain_latched <= resize(gain,25);
                    shape_latched <= shape; stage <= 1;
                elsif stage = 1 then
                    raw_left <= waveform_sample(phase_left,shape_latched);
                    raw_right <= waveform_sample(phase_right,shape_latched);
                    if FM_ACTIVE then
                        mod_raw <= waveform_sample(mod_phase,"00");
                    end if;
                    stage <= 2;
                elsif stage = 2 then
                    product_left <= raw_left * gain_latched;
                    product_right <= raw_right * gain_latched;
                    if FM_ACTIVE then
                        mod_product <= mod_raw * signed('0' & FM_DEPTH_STEP);
                    end if;
                    stage <= 3;
                elsif stage = 3 then
                    if enabled = '1' then
                        left_sample <= product_left(47 downto 24);
                        right_sample <= product_right(47 downto 24);
                    end if;
                    if FM_ACTIVE then
                        -- Signed sine is Q23; register the next frame's delta.
                        fm_delta <= resize(shift_right(mod_product,23),fm_delta'length);
                    end if;
                    samples_valid <= '1'; stage <= 0;
                end if;
            end if;
        end if;
    end process;
end architecture;
