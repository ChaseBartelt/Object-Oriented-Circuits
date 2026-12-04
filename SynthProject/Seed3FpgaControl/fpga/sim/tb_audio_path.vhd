library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use std.env.all;
use work.audio_waveforms.all;

entity tb_audio_path is
    generic (ENABLE_FM : boolean := false);
end entity;
architecture test of tb_audio_path is
    constant HALF_BIT : time := 162760416 fs;
    signal clk : std_logic := '0';
    signal reset : std_logic := '1';
    signal bclk : std_logic := '1';
    signal frame_sync, tx, tick, framed, ready, dds_reset : std_logic := '0';
    signal l,r : sample_t;
    signal shape : unsigned(1 downto 0) := "00";
begin
    clk <= not clk after 10 ns;
    dds_reset <= reset or not framed;
    dds : entity work.audio_dds
        generic map (ENABLE_FM => ENABLE_FM, FM_DEPTH_HZ => 100)
        port map (clk=>clk,reset=>dds_reset,frame_tick=>tick,enabled=>'1',gate=>'1',
                  frequency=>to_unsigned(440,16),shape=>shape,level=>to_unsigned(500,10),
                  left_sample=>l,right_sample=>r,samples_valid=>ready);
    serial : entity work.audio_serializer
        port map (clk=>clk,reset=>reset,bclk=>bclk,fs=>frame_sync,data_in=>'0',
                  enabled=>'1',samples_valid=>ready,left_sample=>l,right_sample=>r,
                  data_out=>tx,frame_tick=>tick,framed=>framed,
                  return_left=>open,return_right=>open,return_valid=>open);
    stimulus : process
        procedure slot(left_channel : boolean; expected : sample_t) is
            variable decoded : signed(31 downto 0) := (others=>'0');
        begin
            for i in 0 to 31 loop
                bclk<='0';
                if i=0 then
                    if left_channel then frame_sync<='1'; else frame_sync<='0'; end if;
                end if;
                wait for HALF_BIT; decoded:=shift_left(decoded,1); decoded(0):=tx;
                bclk<='1'; wait for HALF_BIT;
            end loop;
            assert decoded(31 downto 8)=expected and decoded(7 downto 0)=0
                report "Actual DDS sample did not survive the stereo wire path" severity failure;
        end procedure;
        variable expected_l,expected_r : sample_t;
        variable positive,negative,distinct : boolean := false;
    begin
        wait for 200 ns; reset<='0'; slot(false,to_signed(0,24));
        for i in 0 to 199 loop
            expected_l:=l; expected_r:=r;
            if ready/='1' then expected_l:=(others=>'0'); expected_r:=(others=>'0'); end if;
            slot(true,expected_l); slot(false,expected_r);
            if expected_l>0 then positive:=true; end if;
            if expected_l<0 then negative:=true; end if;
            if expected_l/=expected_r then distinct:=true; end if;
            if i=100 then shape<="11"; end if;
        end loop;
        assert positive and negative and distinct report "Wire integration never carried real bipolar stereo DDS audio" severity failure;
        wait for 110 us;
        assert tx='0' and framed='0' and l=0 and r=0 report "Stalled wire did not reset the DSP safely" severity failure;
        report "PASS: realDDS-to-serializer signedstereo samples, sine/square change, framepipeline and stall-safeDSP reset" severity note;
        stop;
    end process;
end architecture;
