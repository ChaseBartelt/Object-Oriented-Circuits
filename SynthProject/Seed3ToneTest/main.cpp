#include "daisy_seed.h"
#include <cmath>
#include <cstdint>

using namespace daisy;

namespace
{
DaisySeed hw;

constexpr float kTwoPi = 6.2831853071795864769f;
constexpr float kLeftHz = 440.0f;
constexpr float kRightHz = 880.0f;
// Start quietly: 5% of digital full scale, with a 100 ms fade-in.
constexpr float kAmplitude = 0.05f;
constexpr float kFadeSeconds = 0.1f;

float left_phase = 0.0f;
float right_phase = 0.0f;
float left_step;
float right_step;
float fade_step;
float fade = 0.0f;
volatile uint32_t audio_blocks = 0;

void AudioCallback(AudioHandle::InputBuffer,
                   AudioHandle::OutputBuffer output,
                   size_t frames)
{
    for(size_t i = 0; i < frames; ++i)
    {
        fade += fade_step;
        if(fade > 1.0f)
            fade = 1.0f;

        const float level = kAmplitude * fade;
        output[0][i] = level * sinf(left_phase);  // Physical pin 18: left.
        output[1][i] = level * sinf(right_phase); // Physical pin 19: right.

        left_phase += left_step;
        right_phase += right_step;
        if(left_phase >= kTwoPi)
            left_phase -= kTwoPi;
        if(right_phase >= kTwoPi)
            right_phase -= kTwoPi;
    }
    ++audio_blocks;
}
} // namespace

int main()
{
    hw.Init(); // libDaisy v9+ detects the Seed3 and initializes its audio hardware.
    hw.SetAudioSampleRate(SaiHandle::Config::SampleRate::SAI_48KHZ);
    hw.SetAudioBlockSize(48);

    const float sample_rate = hw.AudioSampleRate();
    left_step = kTwoPi * kLeftHz / sample_rate;
    right_step = kTwoPi * kRightHz / sample_rate;
    fade_step = 1.0f / (kFadeSeconds * sample_rate);
    hw.StartAudio(AudioCallback);

    // Blink only while audio callbacks are filling the output buffer.
    // A steady LED means the main loop is alive but callbacks are not running.
    for(;;)
    {
        const uint32_t before = audio_blocks;
        hw.SetLed(true);
        System::Delay(500);
        if(audio_blocks == before)
            continue;
        hw.SetLed(false);
        System::Delay(500);
    }
}
