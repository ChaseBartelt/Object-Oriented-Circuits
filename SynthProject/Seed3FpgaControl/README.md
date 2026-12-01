# FPGA oscillators → Daisy Seed3 audio

The DE10-Lite generates the oscillators and streams stereo PCM to the Seed3 over SAI2. The Daisy supplies the audio clocks and passes the FPGA samples to its onboard DAC, your existing perfboard, and jack. The two-way **115200-baud UART** still acknowledges control commands. This includes pitch, waveform, level, and mute control, from the switches or from a **MIDI keyboard connected to the FPGA**. The serial command protocol can be extended to other Daisy functions; this version does not expose every peripheral or provide CPU debugging.

**Hardware status (2026-11-29):** you confirmed the switch-controlled link on the physical boards: LEDR9 on, switch changes audible on both channels. The new FPGA sample stream, MIDI input, and bootloader shortcuts below have simulation, host-test, and build evidence recorded in `manifest.json`; they still need testing on hardware. No board is programmed by the build scripts.

## Exact wiring

**Turn both boards off before adding wires. All numbers in this table are physical header pins.** All signal wires are 3.3 V logic. Keep +5 V on the supply connection only.

| DE10-Lite JP1 | Direction | Daisy Seed3 |
|---|:---:|---|
| **Pin 1**, GPIO0 / FPGA UART TX | → | **Pin 15**, D14 / USART1 RX (PB7) |
| **Pin 2**, GPIO1 / FPGA UART RX | ← | **Pin 14**, D13 / USART1 TX (PB6) |
| **Pin 4**, GPIO3 / bit clock input | ← | **Pin 35**, D28 / PA2 / SAI2 SCK B |
| **Pin 5**, GPIO4 / frame clock input | ← | **Pin 34**, D27 / PG9 / SAI2 FS B |
| **Pin 6**, GPIO5 / audio data output | → | **Pin 32**, D25 / PA0 / SAI2 SD B |
| Pin 7, GPIO6 / reserved audio input | ← | Pin 33, D26 / PD11 / SAI2 SD A (ADC return) |
| Pin 8, GPIO7 / optional master-clock input | ← | Pin 31, D24 / PA1 / SAI2 MCLK B |
| Existing **pin 11**, +5 V | → | Existing **pin 39**, VIN, and perfboard +5 V |
| Existing **pin 12**, GND | — | Existing **pins 40 DGND and 20 AGND**, perfboard ground, jack sleeve |

Keep Daisy physical **pin 18** connected to the left input capacitor bank and **pin 19** to the right input capacitor bank. Leave the working opamp and jack connections in place. As in the original working test, the right tone is one octave above the left: the FPGA controls their shared pitch, waveform, level, and mute.

This test keeps the tones distinct because a stereo-to-quarter-inch cable into one Scarlett balanced mono input measures the difference between its tip and ring; identical left/right tones could cancel there. For independent stereo recording, the left and right signals go to separate Scarlett inputs. [Focusrite's explanation](https://support.focusrite.com/hc/en-gb/articles/115005178585-Differences-between-balanced-and-unbalanced-audio).

[Full audio wiring PDF](WIRING_AUDIO_FULL.pdf) · [connection map](WIRING_AUDIO_FULL-1.png) · [physical pin positions](WIRING_AUDIO_FULL-2.png)

The three new signal wires **4→35, 5→34, 6→32** are required for playback. JP1 pin 3 remains MIDI. Pins 7/8 may be wired for development: the Daisy returns onboard ADC samples, but this FPGA build reserves its receive input and does not process it. FPGA playback does not require MCLK. The stream uses 48 kHz, signed 24-bit MSB-justified PCM in 32-bit slots, FS high for left, with no standard I2S one-bit delay. See [AUDIO_STREAM.md](AUDIO_STREAM.md).

[Printable wiring PDF](WIRING.pdf). With the DE10-Lite USB connector at the top and VGA at the bottom, JP1 pins 1/2 are the very top pair: pin 1 is the inner pin toward the FPGA, pin 2 is toward the outer board edge. Match the Seed3's physical pin-1 mark to the pin diagram; D14 is a GPIO name, while physical pin 15 is the header position.

### MIDI keyboard input (FPGA only)

MIDI goes to the FPGA, not the Daisy. The FPGA turns notes into the same pitch and gate commands it already sends over the UART, while the FPGA also uses the acknowledged control snapshot for its oscillator. Do not put MIDI on Daisy pins 14/15; the FPGA link uses them.

| From | To | Notes |
|---|---|---|
| Keyboard MIDI **TX** lead (its output) | **1 kΩ resistor**, then **JP1 pin 3** (GPIO2, PIN_V9) | The same TX-lead-through-1 kΩ hookup as the earlier HYBRID01 synth. The signal must be **3.3 V logic, idle high**. |
| Keyboard MIDI ground | JP1 pin 12 or pin 30 (GND) | Shared ground is required. |
| Keyboard MIDI **RX** lead | Leave unconnected | That lead is for sending MIDI to the keyboard; nothing uses it yet. |

JP1 pin 3 is right next to the pin 1 TX wire: the same column, one pair further along the header. **Never put 5 V on JP1 pin 3.** A 5 V MIDI output, or a standard 5-pin DIN MIDI OUT (a current loop, not a logic signal), needs an optocoupler MIDI-IN circuit powered from 3.3 V (JP1 pin 29) in front of the FPGA. `WIRING.png` shows only the UART wiring; it does not show the MIDI wire.

References: [Terasic DE10-Lite manual, page 30](https://fpgacademy.org/Downloads/DE10_Lite_User_Manual.pdf#page=31), [official Seed3 pinout](https://daisy.nyc3.cdn.digitaloceanspaces.com/products/seed3/Seed3-Pinout.pdf), and the libDaisy v9.0.0 USART1 PB6/PB7 pin map.

## Load both programs

1. Disconnect FPGA power from the Daisy while loading it over USB. In Chrome, open <https://flash.daisy.audio/>, select **File Upload**, and choose **firmware/DaisySeed3_FpgaControl.bin**. Use the same BOOT + RESET sequence and WinUSB driver that worked for the tone test. This replaces the internal-flash program at 0x08000000.
2. Power off, unplug the Seed3 USB, and connect the wires above. Power the DE10-Lite normally. It powers the Seed3 through VIN.
3. Connect the DE10-Lite's onboard USB-Blaster to the computer. Open **Quartus Programmer**, choose **USB-Blaster** in Hardware Setup, and use **JTAG** mode. Auto-detect if needed, select the MAX 10 device, add **firmware/DE10Lite_Seed3Control.sof**, check **Program/Configure**, and click **Start**.
4. Put all ten switches down. **LEDR9 should turn on**, confirming replies from the Daisy, and you should hear **110 Hz left / 220 Hz right**. The Daisy USER LED should blink, confirming that audio callbacks are running. Start with the Scarlett's monitoring volume low.

The supplied `.sof` programs FPGA RAM: **reload it after switching off or power-cycling the DE10-Lite**. The Daisy program remains in flash. No board is programmed automatically by the supplied build scripts.

**Load both new programs:** the FPGA now synthesizes audio and the Daisy now receives it. The old Daisy oscillator ignores the PCM wires. Previous binaries remain in `firmware/v1_switch_only/` and `firmware/v2_uart_midi_oscillator/`; the latter also preserves the pre-streaming UART/MIDI manifest.

For the FPGA to start this controller after power cycles, the package also contains **firmware/DE10Lite_Seed3Control.pof**. Once the `.sof` test works, load that `.pof` in Quartus Programmer using **JTAG**, select its **Program/Configure** box, and start programming. This replaces the FPGA's existing internal-flash configuration. [Altera's MAX 10 flash-programming instructions](https://docs.altera.com/r/docs/683865/current/max-10-fpga-configuration-user-guide/programming-.pof-into-internal-flash).

## Updating the Daisy without BOOT/RESET (for a sealed build)

1. **Once:** flash the new `firmware/DaisySeed3_FpgaControl.bin` the usual way, with BOOT + RESET. The previous Daisy program does not know the bootloader command; its copy is kept in `firmware/v1_switch_only/`.
2. **From then on:** connect the Seed's USB to the computer. **Hold KEY0 + KEY1 together for 3 seconds**. The earlier **SW9 up (mute) + KEY1 held 3 seconds** shortcut also remains. HEX5–HEX3 show **`dFU`**, the sound fades out, and LEDR9 goes off within half a second. The Seed restarts in USB flashing mode, exactly as if you had pressed BOOT + RESET. Flash it at <https://flash.daisy.audio/> as before.
3. Afterwards press **KEY0** on the DE10-Lite, or power-cycle and reload the `.sof`, to resume control. After `dFU` the FPGA deliberately sends nothing until KEY0.

With SW9 down, holding KEY1 alone only resends settings. Holding both KEY0 and KEY1 requests USB flashing mode regardless of SW9; the audio is muted for handoff. Release both buttons before pressing KEY0 again to resume after flashing. If the Daisy is still running the old program, the FPGA gives up and carries on normally.

**Caveats:**
* This needs the Seed's USB connected while the FPGA powers VIN. Step 1 of "Load both programs" below says to disconnect FPGA power during USB loading as a precaution. Before leaving both connected in a sealed build, confirm from the Seed3 schematic or datasheet that USB 5 V and VIN can be connected together.
* This relies on the Seed3 having the same PG3-to-BOOT0 circuit that libDaisy uses for every Seed. It hasn't been tried on your board.
* Software entry only works while a working program is running. For recovery from a bad flash, make the Seed's SWD debug connection (ST-Link) or the BOOT/RESET buttons reachable from outside the case.

## If there is no audio

* Daisy USER LED blinking but **LEDR9 off**: audio callbacks are running, but the return link is not confirmed. Check the crossed TX/RX wiring, shared ground, and that both new programs were loaded. The old fixed-tone program cannot acknowledge UART commands.
* **LEDR9 on** but no sound: put SW9 down. Check **4→35, 5→34, 6→32**, common ground, and that both new programs are loaded. A scope should see approximately 3.072 MHz bit clock and 48 kHz frame clock. Turn SW8 up for 50% peak, then check the existing analog path. ACKs and callback LED do not establish valid external PCM.
* After an FPGA power cycle, reload the `.sof`. Until commands arrive, this Daisy program intentionally remains muted.
* **MIDI:** HEX0's decimal point should flicker whenever the keyboard sends anything. If it never flickers, check the TX lead, the 1 kΩ resistor, the ground wire, and JP1 pin 3. If HEX1's decimal point stays lit, the FPGA is seeing bad MIDI bytes; check the signal is 3.3 V logic and idle high. Pressing KEY0 clears it.
* For an Analog Discovery logic check, connect DIO0 to JP1 pin 1, DIO1 to JP1 pin 2, and black GND to common ground. Decode UART at 115200 baud, 8N1, idle high. Leave waveform-generator and supply outputs disconnected. Commands and replies should appear in bursts roughly every 100 ms.

## Controls

| Control | Function |
|---|---|
| SW0..SW5 | Binary semitone offset, 0..63, starting at A2 / 110 Hz. SW0 adds 1 semitone, SW1 adds 2, then 4, 8, 16, and 32. Frequencies are rounded to whole Hz. |
| SW6 and SW7 | Both down: sine. SW6 only: triangle. SW7 only: saw. Both up: square. |
| SW8 | Down: 25% digital peak. Up: 50%. |
| SW9 | **Down: play. Up: mute.** |
| KEY0 | Alone: reset the FPGA control link; resume after `dFU`. With KEY1 held 3 seconds: request Daisy USB flashing mode. |
| KEY1 | Resend settings. **Hold with KEY0 for 3 s:** USB flashing mode (`dFU`). Existing **SW9 up + KEY1 held 3 s** also works. |

For the original **440 Hz left / 880 Hz right** test pair, turn **SW3 and SW4 up**, and leave the other pitch switches down. All pitch switches up gives about **4186 Hz left / 8372 Hz right**. Pitch and level changes are smoothed on the FPGA. Direct UART frequencies above 10000 Hz cap the right tone at 20000 Hz.

### MIDI control

* **The first MIDI Note On switches pitch to MIDI.** The tone then sounds only while a key is held: left plays the key's pitch and right plays one octave higher. MIDI notes 16–127 play at their true pitch (21 Hz to 12544 Hz). Notes 0–15 are clamped to the Daisy's 20 Hz minimum.
* **Every MIDI channel is accepted.** The most recent key sets the pitch. Releasing it falls back to the highest key still held.
* SW6/SW7 (waveform), SW8 (level) and SW9 (mute) keep working in MIDI mode.
* **Moving any pitch switch (SW0–SW5), or pressing KEY0, returns to switch control.** The next MIDI note switches back to MIDI.
* The FPGA smooths pitch over about 20 ms and level/gate over about 100 ms. Daisy adds a startup, watchdog, and bootloader fade without multiplying the requested amplitude again. Saw and square are simple test waveforms and can alias at high pitches.

### Status lights

LEDR0..5 show the pitch-switch snapshot. LEDR6 latches a malformed receive packet; KEY0 clears it. LEDR7 shows UART transmission activity. LEDR8 shows the requested sound gate: SW9 down and, in MIDI mode, a key held. **LEDR9 shows a matching acknowledgment within the last 500 ms**.

**HEX2..HEX0** show the requested note as a MIDI note number, for example `45` with all switches down and `60` for middle C. The decimal points show MIDI status: **HEX0** flickers when MIDI bytes arrive, **HEX1** lights after a MIDI framing error (KEY0 clears it), and **HEX2** is lit in MIDI mode. HEX5–HEX3 show `dFU` after the Daisy accepts the bootloader command, and are off otherwise. A blinking Daisy USER LED confirms audio callbacks, not the UART connection or analog wiring. A steady USER LED means callbacks are not advancing.

The Daisy starts muted and fades to silence if it receives no successfully applied command for one second. The FPGA also gates its stream when acknowledgments become stale. The FPGA periodically refreshes all settings and retries unacknowledged packets.

## Rebuild and inspect

* `fpga/Seed3FpgaControl.qpf`: Quartus project for MAX 10 10M50DAF484C7G; sources are VHDL-2008. Run `fpga/build.ps1` or compile the project in Quartus.
* `fpga/simulate.ps1`: self-checking GHDL simulation of UART packets, acknowledgments, retries, and controls. If GHDL is not on PATH, pass `-Ghdl C:/path/to/ghdl.exe`.
* `daisy/main.cpp`: dual-SAI audio bridge, UART handling, watchdog, DFU handoff, and callback heartbeat. With the Daisy toolchain and a libDaisy v9.0.0 checkout plus submodules, run `daisy/build.ps1 -LibDaisy C:/path/to/libDaisy`.
* `daisy/protocol.hpp`: SDK-independent framing, CRC validation, and command application; its host regression test is under `daisy/tests`. `daisy/bridge.hpp` contains SDK-independent sample routing and safety-fade helpers.
* `PROTOCOL.md`: exact command and reply format, timeouts, ranges, and switch behavior.
* `tools/protocol_reference.py`: independent packet encoder/decoder and corruption checks; writes the golden vectors used to cross-check both implementations.

`manifest.json` records the packaged binary checksums and completed validation. The earlier application/library enum-layout mismatch is corrected in this build; the supplied firmware is checked against the SDK's board-object layout. The UART switch-control link has been confirmed on the physical boards. The sample-streaming link requires both new programs and hardware testing. The keyboard power arrangement is unchanged.

## Full audio-stream wiring

[Full wiring PDF](WIRING_AUDIO_FULL.pdf) includes the [connection map](WIRING_AUDIO_FULL-1.png) and [physical pin locations](WIRING_AUDIO_FULL-2.png). JP1 pins 4/5 receive bit/frame clock, 6 sends audio to Daisy pin 32, 7 reserves return audio from Daisy pin 33, and optional 8 receives master clock from Daisy pin 31. UART, MIDI, power, and the working analog path keep their connections. The detailed serial format and FPGA/Daisy responsibilities are in [AUDIO_STREAM.md](AUDIO_STREAM.md).
