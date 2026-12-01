FPGA audio stream and bootloader controls verified on 2026-11-30.

The FPGA now generates sine/triangle/saw/square samples with 32-bit DDS phases
and a signed 24-bit sine lookup table. It follows Daisy frame boundaries;
there is no independent sample timer. Left is the committed command pitch,
right is min(2 * pitch, 20000 Hz). Pitch slew is about 21 ms; gain/gate slew is
about 98 ms. The acknowledged four-command snapshot publishes atomically to
the DSP. Startup, lost ACK link, clock-stall recovery and boot handoff are muted.

The external bus is MSB-justified signed 24-bit PCM plus eight zero pad bits
per 32-bit slot, FS high for left. TX changes after falling BCLK and the Daisy
samples on rising BCLK. This is not the one-bit-delayed I2S format. Optional
MCLK is observed but not required; ADC return words are captured without an
audible feedback path. UART, MIDI note priority and the HEX displays remain.

Hold BOTH KEY0+KEY1 for three seconds to request USB DFU. The chord forces a
muted control snapshot even with SW9 down. Both press/release orders are tested,
with a stable-release guard against contact bounce. A new standalone KEY0
press still resets. The older KEY1 hold with SW9 up remains available. No MIDI
boot shortcut was added. Opcode 05 still waits for its matching ACK and latches
`dFU`, then stops UART traffic until an explicit later reset.

GHDL 6.0.0 passed all twelve self-checking VHDL-2008 testbenches:

* UART controller: independent CRC/golden packets; bad ACK rejection; exact
  retries; immutable snapshots; atomic DSP commit; refresh and link timeout.
* UART and inputs: debounce, start glitches, stop errors, parser timeout and
  synchronization recovery.
* Top-level startup: initial physical mute and KEY0 reset/debounce.
* MIDI input, MIDI controller and MIDI top level: wire protocol, running
  status, held-note priority, note-off/CC reset, pitch switching and HEX values.
* Bootloader controller and original top-level shortcut: golden opcode 05,
  error fallback, ACK handoff and UART silence afterwards.
* Both-button chord: short holds ignored, either press/release order, release
  bounce, automatic mute with SW9 down and subsequent standalone KEY0 reset.
* Serializer: 120 deterministic phase/rate/FS-lag cases (all 20 offsets of the
  50 MHz clock, 3.0/3.072/3.2 MHz BCLK, 0/20 ns FS lag), 8 ns modeled ingress,
  negative/extreme PCM, all pad bits, stereo atomicity, return capture, enable,
  malformed frames and clock-stall reacquisition. TX is checked 60 ns before
  the receiving rising edge for egress/wiring/setup reserves.
* DDS: sine-ROM/sign/extrema, 440/880 Hz zero crossings, frame-only advance,
  all waveforms, bounded level, pitch/envelope slew and forced disable.
* DDS-to-serializer: actual bipolar stereo samples survive the entire wire
  path, including waveform changes, pipeline latency and stalled-clock reset.

The final machine-readable build evidence is
`../validation/fpga_audio.json`: SOF/POF hashes, RTL hashes, fitted resources,
internal timing slacks and actual ingress/egress pad-path measurements. Build
validation rejects missing pins, stale RTL images, timing violations or an
incomplete test run. Daisy firmware evidence is `../validation/daisy_bridge.json`.

External timing is a bounded engineering budget, not a fictitious synchronous
relationship between the independent 50 MHz and Daisy clocks. The measured
input pad data delays must fit 8 ns; event latency is at most 80 ns; the timed
TX path must fit 20 ns. Reserving another 20 ns for board wiring/skew and 20 ns
for receiver setup leaves 8.25 ns at 3.2 MHz BCLK (14.76 ns nominal). FS must
arrive no more than 30 ns after BCLK, including its specified source skew.
The real output path is timed and is never hidden behind a false-path exception.
These bounds assume short common-ground 3.3 V digital interconnects; simulation
and fitted timing do not establish measured hardware signal integrity.

Run `./simulate.ps1 -Ghdl <path-to-ghdl.exe>`, then `./build.ps1`. After a clean
run logged in `build/simulation.log`, run `validate_audio.py` to regenerate the
validation record. Quartus notices for constant display segments, intentionally
reserved receive/MCLK signals, LogicLock licensing and MAX 10 I/O requirements
are retained in that record; they are not hidden as a zero-warning build.

No FPGA/Daisy programming was performed by this verification. Previously
working UART-only firmware remains backed up in `../firmware/v2_uart_midi_oscillator/`.
The new sample stream and button chord still require a physical hardware test.
