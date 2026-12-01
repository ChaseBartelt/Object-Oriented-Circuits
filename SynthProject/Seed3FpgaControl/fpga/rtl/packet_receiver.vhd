library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;
use work.control_protocol.all;

entity packet_receiver is
    generic (TIMEOUT_CYCLES : positive := 1000000);
    port (
        clk, reset : in std_logic;
        data : in byte_t;
        data_valid, framing_error : in std_logic;
        frame_valid, frame_error : out std_logic := '0';
        version, sequence_id, opcode : out byte_t := (others => '0');
        value : out word_t := (others => '0')
    );
end entity;

architecture rtl of packet_receiver is
    signal position : natural range 0 to 9 := 0;
    signal age : natural range 0 to TIMEOUT_CYCLES - 1 := 0;
    signal checksum : byte_t := x"00";
    signal received : frame_t := (others => (others => '0'));
begin
    process(clk)
    begin
        if rising_edge(clk) then
            frame_valid <= '0'; frame_error <= '0';
            if reset = '1' then
                position <= 0; age <= 0; checksum <= x"00";
                version <= x"00"; sequence_id <= x"00"; opcode <= x"00"; value <= (others => '0');
            elsif framing_error = '1' then position <= 0; frame_error <= '1';
            elsif data_valid = '1' then
                age <= 0;
                case position is
                    when 0 => if data = x"A5" then position <= 1; end if;
                    when 1 =>
                        if data = x"5A" then position <= 2; checksum <= x"00";
                        elsif data /= x"A5" then position <= 0; end if;
                    when 9 =>
                        position <= 0;
                        if data = checksum then
                            version <= received(2); sequence_id <= received(3); opcode <= received(4);
                            for i in 0 to 3 loop
                                value(8*i + 7 downto 8*i) <= unsigned(received(5 + i));
                            end loop;
                            frame_valid <= '1';
                        else
                            frame_error <= '1';
                            if data = x"A5" then position <= 1; end if;
                        end if;
                    when others =>
                        received(position) <= data;
                        checksum <= crc8(checksum, data); position <= position + 1;
                end case;
            elsif position /= 0 then
                if age = TIMEOUT_CYCLES - 1 then position <= 0; frame_error <= '1'; age <= 0;
                else age <= age + 1; end if;
            end if;
        end if;
    end process;
end architecture;
