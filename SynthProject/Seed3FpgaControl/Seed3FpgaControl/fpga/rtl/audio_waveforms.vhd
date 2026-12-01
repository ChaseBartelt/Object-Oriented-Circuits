library ieee;
use ieee.std_logic_1164.all;
use ieee.numeric_std.all;

package audio_waveforms is
    subtype sample_t is signed(23 downto 0);
    subtype phase_t is unsigned(31 downto 0);
    function phase_step(hz : unsigned(15 downto 0)) return phase_t;
    function waveform_sample(phase : phase_t; shape : unsigned(1 downto 0)) return sample_t;
end package;

package body audio_waveforms is
    type sine_rom_t is array (0 to 1023) of std_logic_vector(23 downto 0);
    -- Full-cycle signed 24-bit sine lookup, round(sin(2*pi*i/1024)*(2^23-1)).
    constant SINE_ROM : sine_rom_t := (
        x"000000", x"00C910", x"01921D", x"025B27", x"03242B", x"03ED27", x"04B619", x"057F00",
        x"0647D9", x"0710A3", x"07D95C", x"08A201", x"096A90", x"0A3309", x"0AFB68", x"0BC3AC",
        x"0C8BD3", x"0D53DB", x"0E1BC3", x"0EE387", x"0FAB27", x"1072A0", x"1139F1", x"120117",
        x"12C810", x"138EDC", x"145577", x"151BDF", x"15E214", x"16A813", x"176DDA", x"183367",
        x"18F8B8", x"19BDCC", x"1A82A0", x"1B4733", x"1C0B82", x"1CCF8C", x"1D9350", x"1E56CA",
        x"1F19F9", x"1FDCDC", x"209F70", x"2161B3", x"2223A5", x"22E541", x"23A688", x"246777",
        x"25280C", x"25E845", x"26A821", x"27679E", x"2826B9", x"28E571", x"29A3C4", x"2A61B1",
        x"2B1F35", x"2BDC4E", x"2C98FB", x"2D553B", x"2E110A", x"2ECC68", x"2F8752", x"3041C7",
        x"30FBC5", x"31B54A", x"326E54", x"3326E2", x"33DEF2", x"349682", x"354D90", x"36041A",
        x"36BA20", x"376F9E", x"382493", x"38D8FE", x"398CDD", x"3A402D", x"3AF2EE", x"3BA51E",
        x"3C56BA", x"3D07C1", x"3DB832", x"3E680B", x"3F1749", x"3FC5EC", x"4073F2", x"412158",
        x"41CE1E", x"427A41", x"4325C1", x"43D09A", x"447ACD", x"452456", x"45CD35", x"467568",
        x"471CEC", x"47C3C2", x"4869E6", x"490F57", x"49B415", x"4A581C", x"4AFB6C", x"4B9E03",
        x"4C3FDF", x"4CE100", x"4D8162", x"4E2105", x"4EBFE8", x"4F5E08", x"4FFB65", x"5097FC",
        x"5133CC", x"51CED4", x"526912", x"530284", x"539B2A", x"543302", x"54CA0A", x"556040",
        x"55F5A4", x"568A34", x"571DEE", x"57B0D2", x"5842DD", x"58D40E", x"596464", x"59F3DD",
        x"5A8279", x"5B1035", x"5B9D11", x"5C290A", x"5CB420", x"5D3E51", x"5DC79D", x"5E5001",
        x"5ED77C", x"5F5E0D", x"5FE3B3", x"60686C", x"60EC37", x"616F14", x"61F0FF", x"6271FA",
        x"62F201", x"637114", x"63EF32", x"646C59", x"64E888", x"6563BF", x"65DDFB", x"66573C",
        x"66CF80", x"6746C7", x"67BD0F", x"683257", x"68A69E", x"6919E2", x"698C24", x"69FD60",
        x"6A6D98", x"6ADCC9", x"6B4AF2", x"6BB812", x"6C2429", x"6C8F34", x"6CF934", x"6D6227",
        x"6DCA0C", x"6E30E2", x"6E96A9", x"6EFB5E", x"6F5F02", x"6FC193", x"702310", x"708378",
        x"70E2CB", x"714107", x"719E2C", x"71FA38", x"72552C", x"72AF05", x"7307C3", x"735F65",
        x"73B5EB", x"740B53", x"745F9D", x"74B2C8", x"7504D2", x"7555BC", x"75A585", x"75F42B",
        x"7641AE", x"768E0E", x"76D949", x"77235E", x"776C4E", x"77B417", x"77FAB9", x"784032",
        x"788483", x"78C7AB", x"7909A8", x"794A7B", x"798A23", x"79C89E", x"7A05EE", x"7A4210",
        x"7A7D04", x"7AB6CB", x"7AEF62", x"7B26CA", x"7B5D03", x"7B920B", x"7BC5E2", x"7BF887",
        x"7C29FB", x"7C5A3C", x"7C894B", x"7CB726", x"7CE3CE", x"7D0F41", x"7D3980", x"7D628A",
        x"7D8A5E", x"7DB0FD", x"7DD666", x"7DFA98", x"7E1D93", x"7E3F57", x"7E5FE4", x"7E7F38",
        x"7E9D55", x"7EBA39", x"7ED5E5", x"7EF057", x"7F0991", x"7F2191", x"7F3857", x"7F4DE3",
        x"7F6236", x"7F754E", x"7F872B", x"7F97CE", x"7FA736", x"7FB563", x"7FC255", x"7FCE0B",
        x"7FD887", x"7FE1C6", x"7FE9CB", x"7FF093", x"7FF621", x"7FFA72", x"7FFD87", x"7FFF61",
        x"7FFFFF", x"7FFF61", x"7FFD87", x"7FFA72", x"7FF621", x"7FF093", x"7FE9CB", x"7FE1C6",
        x"7FD887", x"7FCE0B", x"7FC255", x"7FB563", x"7FA736", x"7F97CE", x"7F872B", x"7F754E",
        x"7F6236", x"7F4DE3", x"7F3857", x"7F2191", x"7F0991", x"7EF057", x"7ED5E5", x"7EBA39",
        x"7E9D55", x"7E7F38", x"7E5FE4", x"7E3F57", x"7E1D93", x"7DFA98", x"7DD666", x"7DB0FD",
        x"7D8A5E", x"7D628A", x"7D3980", x"7D0F41", x"7CE3CE", x"7CB726", x"7C894B", x"7C5A3C",
        x"7C29FB", x"7BF887", x"7BC5E2", x"7B920B", x"7B5D03", x"7B26CA", x"7AEF62", x"7AB6CB",
        x"7A7D04", x"7A4210", x"7A05EE", x"79C89E", x"798A23", x"794A7B", x"7909A8", x"78C7AB",
        x"788483", x"784032", x"77FAB9", x"77B417", x"776C4E", x"77235E", x"76D949", x"768E0E",
        x"7641AE", x"75F42B", x"75A585", x"7555BC", x"7504D2", x"74B2C8", x"745F9D", x"740B53",
        x"73B5EB", x"735F65", x"7307C3", x"72AF05", x"72552C", x"71FA38", x"719E2C", x"714107",
        x"70E2CB", x"708378", x"702310", x"6FC193", x"6F5F02", x"6EFB5E", x"6E96A9", x"6E30E2",
        x"6DCA0C", x"6D6227", x"6CF934", x"6C8F34", x"6C2429", x"6BB812", x"6B4AF2", x"6ADCC9",
        x"6A6D98", x"69FD60", x"698C24", x"6919E2", x"68A69E", x"683257", x"67BD0F", x"6746C7",
        x"66CF80", x"66573C", x"65DDFB", x"6563BF", x"64E888", x"646C59", x"63EF32", x"637114",
        x"62F201", x"6271FA", x"61F0FF", x"616F14", x"60EC37", x"60686C", x"5FE3B3", x"5F5E0D",
        x"5ED77C", x"5E5001", x"5DC79D", x"5D3E51", x"5CB420", x"5C290A", x"5B9D11", x"5B1035",
        x"5A8279", x"59F3DD", x"596464", x"58D40E", x"5842DD", x"57B0D2", x"571DEE", x"568A34",
        x"55F5A4", x"556040", x"54CA0A", x"543302", x"539B2A", x"530284", x"526912", x"51CED4",
        x"5133CC", x"5097FC", x"4FFB65", x"4F5E08", x"4EBFE8", x"4E2105", x"4D8162", x"4CE100",
        x"4C3FDF", x"4B9E03", x"4AFB6C", x"4A581C", x"49B415", x"490F57", x"4869E6", x"47C3C2",
        x"471CEC", x"467568", x"45CD35", x"452456", x"447ACD", x"43D09A", x"4325C1", x"427A41",
        x"41CE1E", x"412158", x"4073F2", x"3FC5EC", x"3F1749", x"3E680B", x"3DB832", x"3D07C1",
        x"3C56BA", x"3BA51E", x"3AF2EE", x"3A402D", x"398CDD", x"38D8FE", x"382493", x"376F9E",
        x"36BA20", x"36041A", x"354D90", x"349682", x"33DEF2", x"3326E2", x"326E54", x"31B54A",
        x"30FBC5", x"3041C7", x"2F8752", x"2ECC68", x"2E110A", x"2D553B", x"2C98FB", x"2BDC4E",
        x"2B1F35", x"2A61B1", x"29A3C4", x"28E571", x"2826B9", x"27679E", x"26A821", x"25E845",
        x"25280C", x"246777", x"23A688", x"22E541", x"2223A5", x"2161B3", x"209F70", x"1FDCDC",
        x"1F19F9", x"1E56CA", x"1D9350", x"1CCF8C", x"1C0B82", x"1B4733", x"1A82A0", x"19BDCC",
        x"18F8B8", x"183367", x"176DDA", x"16A813", x"15E214", x"151BDF", x"145577", x"138EDC",
        x"12C810", x"120117", x"1139F1", x"1072A0", x"0FAB27", x"0EE387", x"0E1BC3", x"0D53DB",
        x"0C8BD3", x"0BC3AC", x"0AFB68", x"0A3309", x"096A90", x"08A201", x"07D95C", x"0710A3",
        x"0647D9", x"057F00", x"04B619", x"03ED27", x"03242B", x"025B27", x"01921D", x"00C910",
        x"000000", x"FF36F0", x"FE6DE3", x"FDA4D9", x"FCDBD5", x"FC12D9", x"FB49E7", x"FA8100",
        x"F9B827", x"F8EF5D", x"F826A4", x"F75DFF", x"F69570", x"F5CCF7", x"F50498", x"F43C54",
        x"F3742D", x"F2AC25", x"F1E43D", x"F11C79", x"F054D9", x"EF8D60", x"EEC60F", x"EDFEE9",
        x"ED37F0", x"EC7124", x"EBAA89", x"EAE421", x"EA1DEC", x"E957ED", x"E89226", x"E7CC99",
        x"E70748", x"E64234", x"E57D60", x"E4B8CD", x"E3F47E", x"E33074", x"E26CB0", x"E1A936",
        x"E0E607", x"E02324", x"DF6090", x"DE9E4D", x"DDDC5B", x"DD1ABF", x"DC5978", x"DB9889",
        x"DAD7F4", x"DA17BB", x"D957DF", x"D89862", x"D7D947", x"D71A8F", x"D65C3C", x"D59E4F",
        x"D4E0CB", x"D423B2", x"D36705", x"D2AAC5", x"D1EEF6", x"D13398", x"D078AE", x"CFBE39",
        x"CF043B", x"CE4AB6", x"CD91AC", x"CCD91E", x"CC210E", x"CB697E", x"CAB270", x"C9FBE6",
        x"C945E0", x"C89062", x"C7DB6D", x"C72702", x"C67323", x"C5BFD3", x"C50D12", x"C45AE2",
        x"C3A946", x"C2F83F", x"C247CE", x"C197F5", x"C0E8B7", x"C03A14", x"BF8C0E", x"BEDEA8",
        x"BE31E2", x"BD85BF", x"BCDA3F", x"BC2F66", x"BB8533", x"BADBAA", x"BA32CB", x"B98A98",
        x"B8E314", x"B83C3E", x"B7961A", x"B6F0A9", x"B64BEB", x"B5A7E4", x"B50494", x"B461FD",
        x"B3C021", x"B31F00", x"B27E9E", x"B1DEFB", x"B14018", x"B0A1F8", x"B0049B", x"AF6804",
        x"AECC34", x"AE312C", x"AD96EE", x"ACFD7C", x"AC64D6", x"ABCCFE", x"AB35F6", x"AA9FC0",
        x"AA0A5C", x"A975CC", x"A8E212", x"A84F2E", x"A7BD23", x"A72BF2", x"A69B9C", x"A60C23",
        x"A57D87", x"A4EFCB", x"A462EF", x"A3D6F6", x"A34BE0", x"A2C1AF", x"A23863", x"A1AFFF",
        x"A12884", x"A0A1F3", x"A01C4D", x"9F9794", x"9F13C9", x"9E90EC", x"9E0F01", x"9D8E06",
        x"9D0DFF", x"9C8EEC", x"9C10CE", x"9B93A7", x"9B1778", x"9A9C41", x"9A2205", x"99A8C4",
        x"993080", x"98B939", x"9842F1", x"97CDA9", x"975962", x"96E61E", x"9673DC", x"9602A0",
        x"959268", x"952337", x"94B50E", x"9447EE", x"93DBD7", x"9370CC", x"9306CC", x"929DD9",
        x"9235F4", x"91CF1E", x"916957", x"9104A2", x"90A0FE", x"903E6D", x"8FDCF0", x"8F7C88",
        x"8F1D35", x"8EBEF9", x"8E61D4", x"8E05C8", x"8DAAD4", x"8D50FB", x"8CF83D", x"8CA09B",
        x"8C4A15", x"8BF4AD", x"8BA063", x"8B4D38", x"8AFB2E", x"8AAA44", x"8A5A7B", x"8A0BD5",
        x"89BE52", x"8971F2", x"8926B7", x"88DCA2", x"8893B2", x"884BE9", x"880547", x"87BFCE",
        x"877B7D", x"873855", x"86F658", x"86B585", x"8675DD", x"863762", x"85FA12", x"85BDF0",
        x"8582FC", x"854935", x"85109E", x"84D936", x"84A2FD", x"846DF5", x"843A1E", x"840779",
        x"83D605", x"83A5C4", x"8376B5", x"8348DA", x"831C32", x"82F0BF", x"82C680", x"829D76",
        x"8275A2", x"824F03", x"82299A", x"820568", x"81E26D", x"81C0A9", x"81A01C", x"8180C8",
        x"8162AB", x"8145C7", x"812A1B", x"810FA9", x"80F66F", x"80DE6F", x"80C7A9", x"80B21D",
        x"809DCA", x"808AB2", x"8078D5", x"806832", x"8058CA", x"804A9D", x"803DAB", x"8031F5",
        x"802779", x"801E3A", x"801635", x"800F6D", x"8009DF", x"80058E", x"800279", x"80009F",
        x"800001", x"80009F", x"800279", x"80058E", x"8009DF", x"800F6D", x"801635", x"801E3A",
        x"802779", x"8031F5", x"803DAB", x"804A9D", x"8058CA", x"806832", x"8078D5", x"808AB2",
        x"809DCA", x"80B21D", x"80C7A9", x"80DE6F", x"80F66F", x"810FA9", x"812A1B", x"8145C7",
        x"8162AB", x"8180C8", x"81A01C", x"81C0A9", x"81E26D", x"820568", x"82299A", x"824F03",
        x"8275A2", x"829D76", x"82C680", x"82F0BF", x"831C32", x"8348DA", x"8376B5", x"83A5C4",
        x"83D605", x"840779", x"843A1E", x"846DF5", x"84A2FD", x"84D936", x"85109E", x"854935",
        x"8582FC", x"85BDF0", x"85FA12", x"863762", x"8675DD", x"86B585", x"86F658", x"873855",
        x"877B7D", x"87BFCE", x"880547", x"884BE9", x"8893B2", x"88DCA2", x"8926B7", x"8971F2",
        x"89BE52", x"8A0BD5", x"8A5A7B", x"8AAA44", x"8AFB2E", x"8B4D38", x"8BA063", x"8BF4AD",
        x"8C4A15", x"8CA09B", x"8CF83D", x"8D50FB", x"8DAAD4", x"8E05C8", x"8E61D4", x"8EBEF9",
        x"8F1D35", x"8F7C88", x"8FDCF0", x"903E6D", x"90A0FE", x"9104A2", x"916957", x"91CF1E",
        x"9235F4", x"929DD9", x"9306CC", x"9370CC", x"93DBD7", x"9447EE", x"94B50E", x"952337",
        x"959268", x"9602A0", x"9673DC", x"96E61E", x"975962", x"97CDA9", x"9842F1", x"98B939",
        x"993080", x"99A8C4", x"9A2205", x"9A9C41", x"9B1778", x"9B93A7", x"9C10CE", x"9C8EEC",
        x"9D0DFF", x"9D8E06", x"9E0F01", x"9E90EC", x"9F13C9", x"9F9794", x"A01C4D", x"A0A1F3",
        x"A12884", x"A1AFFF", x"A23863", x"A2C1AF", x"A34BE0", x"A3D6F6", x"A462EF", x"A4EFCB",
        x"A57D87", x"A60C23", x"A69B9C", x"A72BF2", x"A7BD23", x"A84F2E", x"A8E212", x"A975CC",
        x"AA0A5C", x"AA9FC0", x"AB35F6", x"ABCCFE", x"AC64D6", x"ACFD7C", x"AD96EE", x"AE312C",
        x"AECC34", x"AF6804", x"B0049B", x"B0A1F8", x"B14018", x"B1DEFB", x"B27E9E", x"B31F00",
        x"B3C021", x"B461FD", x"B50494", x"B5A7E4", x"B64BEB", x"B6F0A9", x"B7961A", x"B83C3E",
        x"B8E314", x"B98A98", x"BA32CB", x"BADBAA", x"BB8533", x"BC2F66", x"BCDA3F", x"BD85BF",
        x"BE31E2", x"BEDEA8", x"BF8C0E", x"C03A14", x"C0E8B7", x"C197F5", x"C247CE", x"C2F83F",
        x"C3A946", x"C45AE2", x"C50D12", x"C5BFD3", x"C67323", x"C72702", x"C7DB6D", x"C89062",
        x"C945E0", x"C9FBE6", x"CAB270", x"CB697E", x"CC210E", x"CCD91E", x"CD91AC", x"CE4AB6",
        x"CF043B", x"CFBE39", x"D078AE", x"D13398", x"D1EEF6", x"D2AAC5", x"D36705", x"D423B2",
        x"D4E0CB", x"D59E4F", x"D65C3C", x"D71A8F", x"D7D947", x"D89862", x"D957DF", x"DA17BB",
        x"DAD7F4", x"DB9889", x"DC5978", x"DD1ABF", x"DDDC5B", x"DE9E4D", x"DF6090", x"E02324",
        x"E0E607", x"E1A936", x"E26CB0", x"E33074", x"E3F47E", x"E4B8CD", x"E57D60", x"E64234",
        x"E70748", x"E7CC99", x"E89226", x"E957ED", x"EA1DEC", x"EAE421", x"EBAA89", x"EC7124",
        x"ED37F0", x"EDFEE9", x"EEC60F", x"EF8D60", x"F054D9", x"F11C79", x"F1E43D", x"F2AC25",
        x"F3742D", x"F43C54", x"F50498", x"F5CCF7", x"F69570", x"F75DFF", x"F826A4", x"F8EF5D",
        x"F9B827", x"FA8100", x"FB49E7", x"FC12D9", x"FCDBD5", x"FDA4D9", x"FE6DE3", x"FF36F0"
    );
    function phase_step(hz : unsigned(15 downto 0)) return phase_t is
        -- round(2^48 / 48000). Product >> 16 gives the 32-bit DDS step;
        -- rounding error is below one phase LSB over the supported Hz range.
        constant SCALE : unsigned(35 downto 0) := x"15D867C3F";
        variable bounded : unsigned(15 downto 0);
        variable product : unsigned(51 downto 0);
    begin
        bounded := hz;
        if hz < 20 then bounded := to_unsigned(20,16);
        elsif hz > 20000 then bounded := to_unsigned(20000,16); end if;
        product := bounded * SCALE + to_unsigned(32768,52);
        return product(47 downto 16);
    end;
    function waveform_sample(phase : phase_t; shape : unsigned(1 downto 0)) return sample_t is
        variable ramp : signed(24 downto 0);
    begin
        case to_integer(shape) is
            when 0 => return signed(SINE_ROM(to_integer(phase(31 downto 22))));
            when 1 =>
                ramp := signed(resize(phase(29 downto 7),25));
                case to_integer(phase(31 downto 30)) is
                    when 0 => return resize(ramp,24);
                    when 1 => return resize(to_signed(8388607,25) - ramp,24);
                    when 2 => return resize(-ramp,24);
                    when others => return resize(ramp - to_signed(8388608,25),24);
                end case;
            when 2 => return signed(phase(31 downto 8));
            when others =>
                if phase(31) = '0' then return to_signed(8388607,24); end if;
                return to_signed(-8388608,24);
        end case;
    end;
end package body;

