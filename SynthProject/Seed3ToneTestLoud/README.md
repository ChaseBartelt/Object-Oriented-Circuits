# Seed3 loud stereo connection test

This version plays **440 Hz left / 880 Hz right at 50% digital peak level**, ten times the amplitude (+20 dB) of the original quiet test. It retains the 100 ms startup fade and the USER LED's one-second blink cycle. Start with the Scarlett's monitoring volume low.

**Use the corrected `firmware/Seed3ToneTestLoud_fixed.bin`.** It replaces the first build, whose application and libDaisy used incompatible enum sizes and different board-object layouts. Both now use the same layout. The USER LED now blinks only while audio callbacks fill the output buffers; a steady USER LED means the main loop is running but audio callbacks are not advancing. Blinking still does not verify the analog output or external wiring.

## Flash

1. Connect the Seed3 to your computer by USB.
2. Hold BOOT, press and release RESET, then release BOOT.
3. Open <https://flash.daisy.audio/> in Chrome, select **File Upload**, choose **firmware/Seed3ToneTestLoud_fixed.bin**, and flash **DFU in FS Mode**.
4. Tap RESET after completion if the application does not start automatically.

This image runs from internal flash at **0x08000000**, replacing the existing internal-flash program or installed Daisy bootloader. The WinUSB driver you installed for flashing also works for this upload.

## Existing hookup

The FPGA provides power; the Seed3 generates the audio. With power off, disconnect the Seed3 USB before returning to the FPGA-powered test.

| Connection | Destination |
|---|---|
| DE10-Lite JP1 physical pin 11, +5 V | Seed3 physical pin 39 VIN and perfboard +5 V |
| DE10-Lite JP1 physical pin 12, GND | Common circuit ground, Seed3 pins 20 AGND and 40 DGND, jack sleeve |
| Seed3 physical pin 18, Audio Out 1 | Left input capacitor bank |
| Seed3 physical pin 19, Audio Out 2 | Right input capacitor bank |
| Left output coupling capacitor | Jack tip |
| Right output coupling capacitor | Jack ring |

For a scope test, measure pin 18 relative to pin 20 for 440 Hz, then jack tip relative to sleeve. Pin 19 / jack ring carries 880 Hz. Digital level does not specify an exact physical output voltage, and a louder program does not verify the external circuit.

## Rebuild

Use the Daisy toolchain with a Seed3-compatible libDaisy v9.0.0 checkout and its submodules:

```powershell
./build.ps1 -LibDaisy C:/path/to/libDaisy
```

The source is `main.cpp`. The supplied binary was compiled and linked; the flash bounds and reset vectors were checked. No flashing or hardware audio validation was performed while preparing this version.
