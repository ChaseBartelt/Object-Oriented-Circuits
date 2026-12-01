# FPGA / Seed3 oscillator control link, version 1

UART: **115200 baud, 8 data bits, no parity, 1 stop bit**, 3.3 V logic, idle high, full duplex. FPGA TX is JP1 physical pin 1 (GPIO0 / PIN_V10) to Seed3 physical pin 15 (D14 / PB7 / USART1 RX). Seed3 physical pin 14 (D13 / PB6 / USART1 TX) returns to FPGA JP1 physical pin 2 (GPIO1 / PIN_W10). Both boards share ground.

Each packet is exactly 10 bytes:

| Offset | Meaning |
|---|---|
| 0, 1 | Sync bytes `A5 5A` |
| 2 | Version `01` |
| 3 | Sequence, unsigned 8-bit |
| 4 | Opcode |
| 5..8 | Unsigned 32-bit value, little endian |
| 9 | CRC-8/ATM over bytes 2..8: polynomial `07`, initial value 0, MSB first, no reflection or final XOR |

| Command | Opcode | Accepted value |
|---|---|---|
| Set oscillator frequency | `01` | 20..20000, whole Hz |
| Set waveform | `02` | 0 sine, 1 triangle, 2 saw, 3 square |
| Set amplitude | `03` | 0..500 permille (0..50% digital peak) |
| Set gate | `04` | 0 muted, 1 sounding |
| Enter USB bootloader | `05` | exactly `0x544F4F42` (bytes `42 4F 4F 54`, ASCII "BOOT") |

**Opcode `05`:** golden command with sequence 0 is `A5 5A 01 00 05 42 4F 4F 54 77`; its ACK is `A5 5A 01 00 85 42 4F 4F 54 E0`. On success the Daisy sets gate 0 and sends the ACK. It then waits 150 ms so the ~100 ms fade completes, stops audio, and calls libDaisy `System::ResetToBootloader(STM)`. That raises BOOT0 through PG3 and resets into the STM32 system USB DFU bootloader, the same mode BOOT+RESET selects. Any other value is error 3 and changes nothing. The FPGA sends `05` once, after **KEY0 + KEY1 are held together for 3 s**, or the earlier **KEY1 held for 3 s with SW9 up (muted)**. After its matching ACK the FPGA transmits nothing until KEY0 or power-on reset. An error reply to `05` (firmware that predates it) makes the FPGA give up and resume with a full state burst.

Success reply: same version, sequence and value; opcode is command opcode OR `80`. Error reply: opcode `FF`, same sequence, value 1 for unsupported version, 2 for unknown opcode, or 3 for invalid value. Bad CRC packets are discarded without changing state or replying. A partial frame expires after 20 ms without a byte.

The FPGA sends one packet, waits for a matching sequence/opcode/value ACK, then advances to the next command. ACK timeout is 20 ms. Retry the same packet/sequence until acknowledged; then increment sequence modulo 256. A fresh state burst sends frequency, waveform, amplitude and gate, in that order, with one snapshot of all switches. Refresh the entire state at least every 100 ms; changes may start a burst sooner after debounce. Show a valid return link on LEDR9 and clear it after 500 ms without a valid ACK. KEY0 resets the FPGA controller; it is active low.

The Daisy starts muted and returns to muted after 1000 ms without a successfully applied command. The FPGA now owns oscillator phases and smoothing: pitch over approximately 20 ms and amplitude/gate over approximately 100 ms. Its DSP consumes a consistent four-command snapshot only after the matching gate ACK. The Daisy routes SAI2 PCM to the onboard DAC with a separate startup/watchdog/bootloader fade, without applying frequency, waveform, or amplitude again. The left test tone uses the commanded frequency; the right test tone is one octave above it, capped at 20000 Hz. Both use the commanded waveform and level. This preserves the original audible test's distinct left/right tones, including when a stereo cable is adapted to one balanced mono input. USER LED blinks only while audio callbacks advance.

## DE10-Lite controls

* SW0..SW5 form a binary semitone offset 0..63 from MIDI note 45 (A2 = 110 Hz). SW0 is the least significant bit. The FPGA sends the nearest whole-Hz frequency from its note table. All pitch switches down gives 110 Hz.
* SW6..SW7 form waveform number 0..3, with SW6 the least significant bit.
* SW8 down = 250 permille (25% peak); up = 500 permille (50% peak).
* SW9 down = sound; up = mute. Thus all switches down plays 110 Hz left / 220 Hz right after the link is established.

## MIDI input (FPGA side; the UART protocol is unchanged)

MIDI IN enters the FPGA on JP1 physical pin 3 (GPIO2 / PIN_V9): 31250 baud, 8N1, 3.3 V logic, idle high, with a weak pull-up. The FPGA parses Note On/Off on every channel. It handles running status, real-time bytes between data bytes, SysEx, and Note On with velocity 0. CC 120, CC 123 and System Reset release all notes. The first Note On enters MIDI mode. In MIDI mode the FPGA sends command `01` with the note's whole-Hz frequency (`note_hz`, 20..12544) and command `04` = 1 only while a key is held and SW9 is down. Last-note priority applies; releasing the sounding key falls back to the highest key still held. SW6..SW8 still set waveform and level. Changing SW0..SW5, or KEY0, returns to switch mode. A MIDI change starts a full four-command burst after any burst already in progress. In switch mode, MIDI data does not start bursts.

This interface controls the implemented oscillator parameters. More command opcodes can be added for other Daisy functions; version 1 does not implement arbitrary peripheral access or CPU debugging.

## Audio sample link

The command protocol remains version 1. Samples travel on the separate SAI2 link specified in [AUDIO_STREAM.md](AUDIO_STREAM.md). The new Daisy firmware is a PCM bridge; load its matching FPGA sample-generator build. The FPGA gates audio when ACKs become stale and while handing off to the bootloader.

The two-button chord suppresses the normal KEY0 reset while held. Releasing either button after the handoff does not resume UART; release both, then press KEY0 to resume after uploading. The chord enters USB-DFU mode; a connected computer still transfers the firmware over USB.
