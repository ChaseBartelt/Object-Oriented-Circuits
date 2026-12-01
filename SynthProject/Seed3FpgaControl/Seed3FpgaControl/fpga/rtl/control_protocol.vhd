library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

package control_protocol is
    subtype byte_t is std_logic_vector(7 downto 0);
    subtype word_t is unsigned(31 downto 0);
    type frame_t is array (0 to 9) of byte_t;
    subtype note_t is unsigned(6 downto 0); -- MIDI note number 0..127.
    -- Opcode 05 value: ASCII "BOOT" little endian. The Daisy restarts into its
    -- USB DFU bootloader after acknowledging it.
    constant BOOTLOADER_MAGIC : word_t := x"544F4F42";
    function crc8(crc : byte_t; data : byte_t) return byte_t;
    function packet(sequence_id : unsigned(7 downto 0); opcode : byte_t;
                    value : word_t) return frame_t;
    function note_hz(note : note_t) return natural;
    -- Switch mode when midi_active = '0'; otherwise MIDI supplies pitch and
    -- note gate. SW6..SW8 always select waveform/level and SW9 always mutes.
    function state_value(switches : std_logic_vector(9 downto 0);
                         midi_active, midi_gate : std_logic; midi_note : note_t;
                         command_index : natural) return word_t;
    function control_value(switches : std_logic_vector(9 downto 0);
                           command_index : natural) return word_t;
end package;

package body control_protocol is
    function crc8(crc : byte_t; data : byte_t) return byte_t is
        variable result : unsigned(7 downto 0) := unsigned(crc xor data);
    begin
        for bit_index in 0 to 7 loop
            if result(7) = '1' then
                result := shift_left(result, 1) xor to_unsigned(7, 8);
            else
                result := shift_left(result, 1);
            end if;
        end loop;
        return std_logic_vector(result);
    end;

    function packet(sequence_id : unsigned(7 downto 0); opcode : byte_t;
                    value : word_t) return frame_t is
        variable result : frame_t := (others => (others => '0'));
        variable checksum : byte_t := x"00";
    begin
        result(0) := x"A5";
        result(1) := x"5A";
        result(2) := x"01";
        result(3) := std_logic_vector(sequence_id);
        result(4) := opcode;
        for i in 0 to 3 loop
            result(5 + i) := std_logic_vector(value(8*i + 7 downto 8*i));
        end loop;
        for i in 2 to 8 loop checksum := crc8(checksum, result(i)); end loop;
        result(9) := checksum;
        return result;
    end;

    function note_hz(note : note_t) return natural is
        type notes_t is array (0 to 127) of natural;
        -- 440 * 2^((n - 69) / 12), rounded to the nearest whole Hz; no
        -- real-valued RTL. Notes 0..15 are below the Daisy's 20 Hz minimum
        -- and are clamped to 20. Entries 45..108 equal the original v1 table.
        constant notes : notes_t := (
            20,20,20,20,20,20,20,20,20,20,20,20,20,20,20,20,
            21,22,23,24,26,28,29,31,33,35,37,39,41,44,46,49,
            52,55,58,62,65,69,73,78,82,87,92,98,104,110,117,123,
            131,139,147,156,165,175,185,196,208,220,233,247,262,277,294,311,
            330,349,370,392,415,440,466,494,523,554,587,622,659,698,740,784,
            831,880,932,988,1047,1109,1175,1245,1319,1397,1480,1568,1661,1760,1865,1976,
            2093,2217,2349,2489,2637,2794,2960,3136,3322,3520,3729,3951,4186,4435,4699,4978,
            5274,5588,5920,6272,6645,7040,7459,7902,8372,8870,9397,9956,10548,11175,11840,12544);
    begin
        return notes(to_integer(note));
    end;

    function state_value(switches : std_logic_vector(9 downto 0);
                         midi_active, midi_gate : std_logic; midi_note : note_t;
                         command_index : natural) return word_t is
    begin
        case command_index is
            when 0 =>
                if midi_active = '1' then return to_unsigned(note_hz(midi_note), 32); end if;
                -- SW0..SW5 offset from MIDI note 45 (A2 = 110 Hz).
                return to_unsigned(note_hz(to_unsigned(45, 7) + unsigned(switches(5 downto 0))), 32);
            when 1 => return resize(unsigned(switches(7 downto 6)), 32);
            when 2 =>
                if switches(8) = '1' then return to_unsigned(500, 32); end if;
                return to_unsigned(250, 32);
            when others =>
                if switches(9) = '1' then return to_unsigned(0, 32); end if;
                if midi_active = '1' and midi_gate = '0' then return to_unsigned(0, 32); end if;
                return to_unsigned(1, 32);
        end case;
    end;

    function control_value(switches : std_logic_vector(9 downto 0);
                           command_index : natural) return word_t is
    begin
        return state_value(switches, '0', '0', to_unsigned(0, 7), command_index);
    end;
end package body;
