#pragma once

#include <stddef.h>
#include <stdint.h>

// SDK-independent implementation of ../PROTOCOL.md.
namespace seed3control
{
constexpr size_t kPacketSize = 10;
constexpr uint8_t kVersion = 1;
// Opcode 05 restarts into the STM32 USB DFU bootloader. The value must be the
// ASCII bytes "BOOT" (little endian), so no other value can trigger it.
constexpr uint8_t kEnterBootloader = 5;
constexpr uint32_t kBootloaderMagic = 0x544F4F42u;

struct Packet
{
    uint8_t version;
    uint8_t sequence;
    uint8_t opcode;
    uint32_t value;
};

struct ControlState
{
    uint32_t frequency_hz = 440;
    uint32_t waveform = 0;
    uint32_t amplitude_permille = 250;
    uint32_t gate = 0;
    // Set by a valid opcode 05; the main loop replies, fades out and resets.
    uint32_t enter_bootloader = 0;
};

inline bool MuteExpired(ControlState& state, uint32_t last_command_ms,
                        uint32_t now_ms)
{
    if(state.gate && static_cast<uint32_t>(now_ms - last_command_ms) >= 1000)
    {
        state.gate = 0;
        return true;
    }
    return false;
}

inline uint8_t Crc8(const uint8_t* data, size_t size)
{
    uint8_t crc = 0;
    for(size_t i = 0; i < size; ++i)
    {
        crc ^= data[i];
        for(unsigned bit = 0; bit < 8; ++bit)
            crc = static_cast<uint8_t>((crc << 1) ^ ((crc & 0x80) ? 0x07 : 0));
    }
    return crc;
}

inline void Encode(const Packet& packet, uint8_t* bytes)
{
    bytes[0] = 0xA5;
    bytes[1] = 0x5A;
    bytes[2] = packet.version;
    bytes[3] = packet.sequence;
    bytes[4] = packet.opcode;
    for(unsigned i = 0; i < 4; ++i)
        bytes[5 + i] = static_cast<uint8_t>(packet.value >> (8 * i));
    bytes[9] = Crc8(bytes + 2, 7);
}

class Receiver
{
  public:
    // Returns a packet only after complete framing and CRC validation.
    bool Push(uint8_t byte, uint32_t now_ms, Packet& packet)
    {
        if(used_ && static_cast<uint32_t>(now_ms - last_byte_ms_) >= 20)
            used_ = 0;
        last_byte_ms_ = now_ms;
        if(used_ == 0)
        {
            if(byte == 0xA5)
                bytes_[used_++] = byte;
            return false;
        }
        if(used_ == 1)
        {
            if(byte == 0x5A)
                bytes_[used_++] = byte;
            else if(byte != 0xA5)
                used_ = 0;
            return false;
        }
        bytes_[used_++] = byte;
        if(used_ != kPacketSize)
            return false;
        used_ = 0;
        if(Crc8(bytes_ + 2, 7) != bytes_[9])
        {
            // Recover a possible next header inside a damaged frame.
            for(size_t i = 1; i + 1 < kPacketSize; ++i)
            {
                if(bytes_[i] == 0xA5 && bytes_[i + 1] == 0x5A)
                {
                    used_ = kPacketSize - i;
                    for(size_t j = 0; j < used_; ++j)
                        bytes_[j] = bytes_[i + j];
                    return false;
                }
            }
            if(bytes_[kPacketSize - 1] == 0xA5)
            {
                bytes_[0] = 0xA5;
                used_ = 1;
            }
            return false;
        }
        packet = {bytes_[2], bytes_[3], bytes_[4], 0};
        for(unsigned i = 0; i < 4; ++i)
            packet.value |= static_cast<uint32_t>(bytes_[5 + i]) << (8 * i);
        return true;
    }

  private:
    uint8_t bytes_[kPacketSize] = {};
    size_t used_ = 0;
    uint32_t last_byte_ms_ = 0;
};

// Valid packets always get a reply. Only successful commands update state.
inline bool Apply(const Packet& command, ControlState& state, Packet& reply)
{
    uint32_t error = 0;
    if(command.version != kVersion)
        error = 1;
    else
    {
        switch(command.opcode)
        {
            case 1:
                if(command.value < 20 || command.value > 20000)
                    error = 3;
                else
                    state.frequency_hz = command.value;
                break;
            case 2:
                if(command.value > 3)
                    error = 3;
                else
                    state.waveform = command.value;
                break;
            case 3:
                if(command.value > 500)
                    error = 3;
                else
                    state.amplitude_permille = command.value;
                break;
            case 4:
                if(command.value > 1)
                    error = 3;
                else
                    state.gate = command.value;
                break;
            case kEnterBootloader:
                if(command.value != kBootloaderMagic)
                    error = 3;
                else
                {
                    state.gate = 0;
                    state.enter_bootloader = 1;
                }
                break;
            default: error = 2; break;
        }
    }
    reply = {kVersion, command.sequence,
             static_cast<uint8_t>(error ? 0xFF : (command.opcode | 0x80)),
             error ? error : command.value};
    return error == 0;
}
} // namespace seed3control
