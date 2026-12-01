# Seed3 stereo connection test

This standalone C++ program generates a quiet **440 Hz left tone** and **880 Hz right tone**. It starts at 5% of digital full scale, fades in over 100 ms, and blinks the onboard USER LED once per second. No audio input is required. The DE10-Lite supplies power; no FPGA bitstream is needed for this test.

The corrected build uses matching enum sizes in the application and libDaisy. The USER LED now blinks only while audio callbacks fill the output buffers. A steady USER LED means the main loop is running but audio callbacks are not advancing; blinking still does not verify the analog output or external wiring.

## Load the supplied firmware later

1. Connect the Seed3 using a USB-C **data** cable.
2. Hold **BOOT**, tap and release **RESET**, then release **BOOT**.
3. In Chrome or Edge, open the [official Daisy uploader](https://flash.daisy.audio/), choose **File Upload**, select `firmware/Seed3ToneTest.bin`, and flash the STM32 DFU device.
4. Tap RESET if the program does not start automatically.

The supplied image targets **internal flash at 0x08000000** (`APP_TYPE=BOOT_NONE`). Loading it replaces the existing internal-flash program, including a Daisy bootloader if one was installed. It can be restored later with the official uploader. This project does not flash anything automatically.

The `firmware` folder also contains the ELF/debug image and a build manifest with checksums. The supplied binary was built against official **libDaisy v9.0.0**, which supports Seed3. Compilation and the flash layout were checked; the hardware audio test has not been run.

## Your existing hookup

| Connection | Destination |
|---|---|
| Daisy physical pin 18, Audio Out 1 | Perfboard A1 / left input capacitor bank |
| Daisy physical pin 19, Audio Out 2 | Perfboard A24 / right input capacitor bank |
| Daisy pins 20 AGND and 40 DGND | Common GND / perfboard I3 |
| Daisy pin 39 VIN | FPGA +5 V / perfboard E14 |
| DE10-Lite JP1 physical pin 11 | +5 V net |
| DE10-Lite JP1 physical pin 12 | Common GND |

The capacitor outputs remain connected to the jack tip/ring, and the sleeve to common ground. Keep the perfboard's other power, ground, and 2.5 V reference connections as shown in your layout. For a scope check, probe after the left and right output capacitors: expect 440 Hz and 880 Hz respectively. Start your downstream listening level low.

## Rebuild

Install [Daisy's toolchain](https://docs.daisy.audio/tutorials/cpp-dev-env/), then obtain the Seed3-compatible SDK:

```powershell
git clone --branch v9.0.0 --depth 1 --recurse-submodules --shallow-submodules https://github.com/daisyaudio/libDaisy.git libDaisy
./build.ps1
```

For an existing SDK checkout, use `./build.ps1 -LibDaisy C:/path/to/libDaisy`. The installed SDK must contain `DAISY_SEED_3` and its build submodules.

The normal Makefile produces `build/Seed3ToneTest.bin`, `.elf`, and `.hex`. Change `kLeftHz`, `kRightHz`, or `kAmplitude` in `main.cpp` to adjust the test. No board was programmed while preparing these files.
