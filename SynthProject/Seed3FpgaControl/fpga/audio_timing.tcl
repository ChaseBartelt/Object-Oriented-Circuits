# Run after the complete fitter/assembler flow; these are real pad paths.
project_open Seed3FpgaControl
create_timing_netlist
read_sdc
update_timing_netlist
set audio_inputs [get_ports {AUDIO_BCLK AUDIO_FS AUDIO_RX AUDIO_MCLK}]
set audio_meta [get_registers {*serializer*|*_meta}]
set audio_launch [get_registers {*serializer*|tx_bit}]
if {[get_collection_size $audio_inputs] != 4 || [get_collection_size $audio_meta] != 4 || [get_collection_size $audio_launch] != 1} {
    error "Audio timing endpoint collection is incomplete; refusing an unverified external timing budget."
}
report_timing -setup -from $audio_inputs -to $audio_meta -npaths 4 -detail full_path -file output_files/audio_input_paths.rpt
report_timing -setup -from $audio_launch -to [get_ports AUDIO_TX] -npaths 1 -detail full_path -file output_files/audio_tx_path.rpt
report_timing -hold -from $audio_launch -to [get_ports AUDIO_TX] -npaths 1 -detail full_path -file output_files/audio_tx_hold.rpt
delete_timing_netlist
project_close
