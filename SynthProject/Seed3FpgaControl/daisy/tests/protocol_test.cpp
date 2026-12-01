// SDK-free host test: c++ -std=c++14 protocol_test.cpp -o protocol_test
#include "../protocol.hpp"

using namespace seed3control;

static int RunTests()
{
    // Independent published CRC-8/ATM check vector.
    const uint8_t check[] = {'1','2','3','4','5','6','7','8','9'};
    if(Crc8(check, sizeof(check)) != 0xF4) return __LINE__;

    // Golden frames shared with the independently generated FPGA vectors.
    const uint8_t golden_command[] = {0xA5,0x5A,1,0,1,0x6E,0,0,0,0x2C};
    const uint8_t golden_ack[] = {0xA5,0x5A,1,0,0x81,0x6E,0,0,0,0xBB};
    uint8_t golden_encoded[kPacketSize];
    Encode({1,0,1,110}, golden_encoded);
    for(size_t i = 0; i < kPacketSize; ++i)
        if(golden_encoded[i] != golden_command[i]) return __LINE__;
    Encode({1,0,0x81,110}, golden_encoded);
    for(size_t i = 0; i < kPacketSize; ++i)
        if(golden_encoded[i] != golden_ack[i]) return __LINE__;

    ControlState state;
    if(state.gate != 0) return __LINE__;
    Packet reply, decoded;
    Packet command = {1, 0xFE, 1, 1000};
    uint8_t bytes[kPacketSize];
    Encode(command, bytes);
    if(bytes[0] != 0xA5 || bytes[1] != 0x5A || bytes[5] != 0xE8
       || bytes[6] != 3 || bytes[7] || bytes[8]) return __LINE__;
    Receiver receiver;
    for(size_t i = 0; i < kPacketSize; ++i)
        if(receiver.Push(bytes[i], static_cast<uint32_t>(i), decoded)
           != (i == kPacketSize - 1)) return __LINE__;
    if(decoded.sequence != 0xFE || decoded.value != 1000) return __LINE__;
    if(!Apply(decoded, state, reply) || state.frequency_hz != 1000
       || reply.opcode != 0x81 || reply.value != 1000) return __LINE__;

    for(uint8_t opcode = 1; opcode <= 4; ++opcode)
    {
        const uint32_t good[] = {0, 20000, 3, 500, 1};
        command = {1, opcode, opcode, good[opcode]};
        if(!Apply(command, state, reply) || reply.opcode != (opcode | 0x80))
            return __LINE__;
        const uint32_t bad[] = {0, 20001, 4, 501, 2};
        command.value = bad[opcode];
        if(Apply(command, state, reply) || reply.opcode != 0xFF || reply.value != 3)
            return __LINE__;
    }
    if(state.frequency_hz != 20000 || state.waveform != 3
       || state.amplitude_permille != 500 || state.gate != 1) return __LINE__;
    if(MuteExpired(state, 100, 1099) || state.gate != 1) return __LINE__;
    if(!MuteExpired(state, 100, 1100) || state.gate != 0) return __LINE__;
    state.gate = 1;
    if(!MuteExpired(state, 0xFFFFFF00u, 744) || state.gate != 0) return __LINE__;
    command = {1, 7, 1, 19};
    if(Apply(command, state, reply) || reply.value != 3) return __LINE__;
    command = {2, 8, 1, 440};
    if(Apply(command, state, reply) || reply.value != 1 || reply.sequence != 8)
        return __LINE__;
    command = {1, 9, 6, 0};
    if(Apply(command, state, reply) || reply.value != 2) return __LINE__;

    // Opcode 05 accepts only the "BOOT" value; anything else changes nothing.
    state.gate = 1;
    command = {1, 10, kEnterBootloader, 0};
    if(Apply(command, state, reply) || reply.opcode != 0xFF || reply.value != 3
       || state.enter_bootloader || state.gate != 1) return __LINE__;
    command = {1, 10, kEnterBootloader, kBootloaderMagic ^ 1u};
    if(Apply(command, state, reply) || state.enter_bootloader) return __LINE__;
    const uint8_t golden_boot[] = {0xA5,0x5A,1,0,5,'B','O','O','T',0x77};
    const uint8_t golden_boot_ack[] = {0xA5,0x5A,1,0,0x85,'B','O','O','T',0xE0};
    Encode({1,0,kEnterBootloader,kBootloaderMagic}, golden_encoded);
    for(size_t i = 0; i < kPacketSize; ++i)
        if(golden_encoded[i] != golden_boot[i]) return __LINE__;
    Receiver boot_receiver;
    for(size_t i = 0; i < kPacketSize; ++i)
        if(boot_receiver.Push(golden_boot[i], 60, decoded) != (i == kPacketSize - 1))
            return __LINE__;
    if(!Apply(decoded, state, reply) || !state.enter_bootloader || state.gate != 0)
        return __LINE__;
    Encode(reply, golden_encoded);
    for(size_t i = 0; i < kPacketSize; ++i)
        if(golden_encoded[i] != golden_boot_ack[i]) return __LINE__;
    state.enter_bootloader = 0;

    // Bad CRC must not emit a packet, then a valid frame must resynchronize.
    command = {1, 0, 3, 250};
    Encode(command, bytes);
    bytes[9] ^= 1;
    for(size_t i = 0; i < kPacketSize; ++i)
        if(receiver.Push(bytes[i], 30, decoded)) return __LINE__;
    bytes[9] ^= 1;
    for(size_t i = 0; i < kPacketSize; ++i)
        if(receiver.Push(bytes[i], 31, decoded) != (i == kPacketSize - 1))
            return __LINE__;
    for(unsigned bit = 0; bit < kPacketSize * 8; ++bit)
    {
        Receiver damaged;
        for(size_t i = 0; i < kPacketSize; ++i)
        {
            const uint8_t byte = static_cast<uint8_t>(bytes[i]
                                 ^ (i == bit / 8 ? (1u << (bit % 8)) : 0));
            if(damaged.Push(byte, 32, decoded)) return __LINE__;
        }
    }

    const unsigned sequence_values[] = {255, 0};
    for(unsigned sequence : sequence_values)
    {
        command = {1, static_cast<uint8_t>(sequence), 4, 1};
        Encode(command, bytes);
        for(size_t i = 0; i < kPacketSize; ++i)
            if(receiver.Push(bytes[i], 40, decoded) != (i == kPacketSize - 1))
                return __LINE__;
        if(!Apply(decoded, state, reply) || reply.sequence != sequence
           || reply.opcode != 0x84 || reply.value != 1) return __LINE__;
    }

    // Expiry and repeated sync must not turn stale bytes into commands.
    Receiver timeout;
    if(timeout.Push(0xA5, 0, decoded) || timeout.Push(0x5A, 20, decoded))
        return __LINE__;
    if(timeout.Push(0xA5, 21, decoded) || timeout.Push(0xA5, 21, decoded))
        return __LINE__;
    for(size_t i = 1; i < kPacketSize; ++i)
        if(timeout.Push(bytes[i], 21, decoded) != (i == kPacketSize - 1))
            return __LINE__;

    // An invalid frame containing the beginning of a valid one retains it.
    Receiver overlap;
    const uint8_t broken[] = {0xA5,0x5A,0xF0,0x33,0x12};
    for(uint8_t value : broken)
        if(overlap.Push(value, 50, decoded)) return __LINE__;
    for(size_t i = 0; i < kPacketSize; ++i)
        if(overlap.Push(bytes[i], 50, decoded) != (i == kPacketSize - 1))
            return __LINE__;

    // Unsigned timer arithmetic handles the millisecond counter wrapping.
    Receiver wrapping;
    for(size_t i = 0; i < kPacketSize; ++i)
        if(wrapping.Push(bytes[i], 0xFFFFFFFCu + static_cast<uint32_t>(i), decoded)
           != (i == kPacketSize - 1)) return __LINE__;
    return 0;
}

#ifdef SEED3_TEST_NO_CRT
extern "C" { int _fltused = 0; }
extern "C" __declspec(dllimport) void __stdcall ExitProcess(unsigned long);
extern "C" void mainCRTStartup() { ExitProcess(RunTests()); }
#else
int main() { return RunTests(); }
#endif
