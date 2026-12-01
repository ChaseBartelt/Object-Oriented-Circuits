library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use std.env.all;
use work.control_protocol.all;

entity tb_seed3_startup is end entity;
architecture test of tb_seed3_startup is
    constant BIT_PERIOD : time := 8680 ns;
    signal clk : std_logic := '0';
    signal keys : std_logic_vector(1 downto 0) := "11";
    signal switches : std_logic_vector(9 downto 0) := (others => '1');
    signal leds : std_logic_vector(9 downto 0);
    signal rx : std_logic := '1';
    signal tx : std_logic;
begin
    clk <= not clk after 10 ns;
    dut : entity work.seed3_fpga_control
        port map (MAX10_CLK1_50 => clk, KEY => keys, SW => switches,
                  LEDR => leds, UART_TX => tx, UART_RX => rx);
    stimulus : process
        procedure receive_frame(variable result : out frame_t) is
        begin
            for i in 0 to 9 loop
                wait until falling_edge(tx) for 25 ms;
                assert tx = '0' report "Missing top-level UART command" severity failure;
                wait for BIT_PERIOD*3/2;
                for bit_index in 0 to 7 loop
                    result(i)(bit_index) := tx; wait for BIT_PERIOD;
                end loop;
                assert tx = '1' severity failure;
                wait for BIT_PERIOD/2;
            end loop;
        end procedure;
        procedure send_frame(data : frame_t) is
        begin
            for i in data'range loop
                rx <= '0'; wait for BIT_PERIOD;
                for bit_index in 0 to 7 loop rx <= data(i)(bit_index); wait for BIT_PERIOD; end loop;
                rx <= '1';
                -- The FPGA may start its next command as soon as it samples
                -- the ACK stop-bit center. Start listening before that edge;
                -- RX stays high for the remainder of the stop bit naturally.
                if i = data'high then wait for BIT_PERIOD/2;
                else wait for BIT_PERIOD; end if;
            end loop;
        end procedure;
        variable result : frame_t;
        variable expected : word_t;
    begin
        -- Power-on with the physical mute switch already UP must never send
        -- an all-down/default gate-on burst during the first 10 ms debounce.
        wait for 9 ms;
        assert tx = '1' and leds(8) = '0' and leds(9) = '0' report "Controller ran before initial switches were valid" severity failure;
        for command_index in 0 to 3 loop
            receive_frame(result);
            expected := control_value("1111111111", command_index);
            assert result = packet(to_unsigned(command_index,8),std_logic_vector(to_unsigned(command_index+1,8)),expected)
                report "Startup sent defaults instead of the physical switch snapshot" severity failure;
            send_frame(packet(to_unsigned(command_index,8),std_logic_vector(to_unsigned(command_index+129,8)),expected));
        end loop;
        wait for 1 us;
        assert leds(8) = '0' and leds(9) = '1' report "Initial mute or link status wrong" severity failure;

        keys(0) <= '0'; switches <= (others => '0'); wait for 200 ns;
        assert tx = '1' and leds(9) = '0' report "KEY0 failed to reset controller" severity failure;
        keys(0) <= '1'; wait for 9 ms;
        assert tx = '1' report "KEY0 release bypassed initial debounce" severity failure;
        receive_frame(result);
        assert result = packet(to_unsigned(0,8),x"01",to_unsigned(110,32)) report "Reset did not restart sequence and default pitch" severity failure;
        report "PASS: real top-level power-on/KEY0 reset waits for physical switches; startup mute is preserved" severity note;
        stop;
    end process;
    watchdog : process begin wait for 100 ms; assert false report "Startup watchdog" severity failure; end process;
end architecture;
