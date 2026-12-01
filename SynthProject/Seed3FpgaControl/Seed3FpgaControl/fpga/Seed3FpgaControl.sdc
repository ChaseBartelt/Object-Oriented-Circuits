create_clock -name clock_50 -period 20.000 [get_ports MAX10_CLK1_50]
derive_clock_uncertainty

# Switches, buttons and UART RX are asynchronous. RTL uses synchronizers;
# there is no external synchronous clock against which to constrain them.
set_false_path -from [get_ports {SW[*] KEY[*] UART_RX MIDI_RX}]
# LEDs, displays and the UART waveform have no external synchronous capture clock.
set_false_path -to [get_ports {LEDR[*] UART_TX HEX0[*] HEX1[*] HEX2[*] HEX3[*] HEX4[*] HEX5[*]}]

# SAI pins are sampled by the 50 MHz domain, never used as FPGA clocks.
# Constrain pad-to-first-capture routing; because clock insertion contributes
# to this relative constraint, audio_timing.tcl + validate_audio.py also check
# the measured absolute ingress data delay <=8 ns. Subsequent synchronizer/FSM
# paths remain ordinary 20 ns timed paths. No false path masks AUDIO_TX.
set_max_delay 5.000 -from [get_ports {AUDIO_BCLK AUDIO_FS AUDIO_RX AUDIO_MCLK}] -to [get_registers {*serializer*|*_meta}]
set_min_delay 0.000 -from [get_ports {AUDIO_BCLK AUDIO_FS AUDIO_RX AUDIO_MCLK}] -to [get_registers {*serializer*|*_meta}]
# This is the 50 MHz launch-to-pad budget, NOT a claim of a synchronous
# relationship with Daisy BCLK. External half-cycle closure is separately
# checked from the <=4-clock event latency plus measured pad paths.
set_output_delay -clock clock_50 -max 0.000 [get_ports AUDIO_TX]
set_output_delay -clock clock_50 -min 0.000 [get_ports AUDIO_TX]
set_max_delay 20.000 -from [get_registers {*serializer*|tx_bit}] -to [get_ports AUDIO_TX]
set_min_delay 0.000 -from [get_registers {*serializer*|tx_bit}] -to [get_ports AUDIO_TX]
