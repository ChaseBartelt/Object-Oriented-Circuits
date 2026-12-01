# FPGA / Seed3 sample-stream contract

The FPGA generates the oscillators. The Daisy supplies audio clocks, receives the
FPGA's stereo samples through SAI2, and sends them to its onboard audio DAC.
UART commands and acknowledgments remain version 1; MIDI still enters the FPGA.

## Connections

All header numbers below are physical pin positions. Signals use 3.3 V logic and
the existing shared ground.

| Signal | Daisy Seed3 | DE10-Lite JP1 | Direction |
|---|---|---|---|
| Bit clock | 35 / D28 / PA2 / SAI2 SCK B | 4 / GPIO3 / W9 | Daisy to FPGA |
| Frame clock | 34 / D27 / PG9 / SAI2 FS B | 5 / GPIO4 / V8 | Daisy to FPGA |
| FPGA stereo samples | 32 / D25 / PA0 / SAI2 SD B | 6 / GPIO5 / W8 | FPGA to Daisy |
| ADC return, reserved at FPGA | 33 / D26 / PD11 / SAI2 SD A | 7 / GPIO6 / V7 | Daisy to FPGA |
| Optional master clock | 31 / D24 / PA1 / SAI2 MCLK B | 8 / GPIO7 / W7 | Daisy to FPGA |

JP1 1/2 remain UART, 3 remains MIDI, 11 remains +5 V, and 12 remains ground.
Daisy 18/19 remain the analog outputs to the existing left/right capacitor banks.
MCLK is available for development; this FPGA program needs only BCLK and FS.

## Serial format

* Nominal 48,000 stereo frames/s; 64 bit clocks/frame (3.072 MHz).
* Two 32-bit slots, each containing signed 24-bit PCM followed by eight zero bits.
* Most significant bit first. FS high denotes left; FS low denotes right.
* **MSB-justified:** the first data bit is in the first clock of its slot. There
  is no standard I2S one-clock delay. This matches libDaisy v9's `SAI_24BIT` mode.
* FPGA changes TX after falling BCLK; the Daisy samples on rising BCLK.
* SAI2 B is master receive; SAI2 A is synchronous slave transmit. Both external
  SAI2 and onboard SAI1 use the same Daisy PLL and nominal sample rate.

The FPGA follows Daisy frames rather than an independent sample-rate timer.
It synchronizes BCLK/FS into its 50 MHz clock, acquires a clean frame before
playing, and reacquires after a stalled clock. External launch timing must fit
within the 162.76 ns half-bit interval, including synchronization, output path,
wiring, and receiver setup time; ordinary internal setup slack alone is not proof.

The Daisy application sets only its external SAI output pins to HIGH speed and
enables I/O compensation with a bounded 10 ms readiness wait. The simulated
20 ns FS-skew bound assumes the STM32 datasheet's output-load and voltage
conditions (including at most 30 pF). Fitted timing and these simulations do not
measure jumper capacitance or signal quality on the physical boards.

## Controls and routing

The FPGA uses an acknowledged four-command snapshot for pitch, waveform, level,
and gate. It generates sine, triangle, saw, or square; pitch transitions take
about 20 ms, and level/gate transitions about 100 ms. Left plays the requested
frequency; right plays `min(2 * frequency, 20000 Hz)`, preserving the earlier
test pair. Naive saw/square waveforms are test oscillators, without antialiasing.

The Daisy callback routes external input channels 2/3 to onboard outputs 0/1 at
unity gain, with a separate startup, link-loss, and bootloader safety fade. It
does not generate a second oscillator or apply the requested level again.
Onboard ADC inputs 0/1 are also routed to SAI2 outputs 2/3 while enabled, for
future FPGA input processing; this build reserves the FPGA receive pin.

The existing one-second UART watchdog and opcode 05 BOOT handoff remain. An
acknowledgment proves the control link; a blinking USER LED proves callbacks.
Neither proves valid external PCM or the analog output wiring. Hardware sample
streaming requires loading both new programs and checking the new signal wires.
