#pragma once

#include <stddef.h>
#include <stdint.h>

namespace seed3control
{
// Only the safety gate is ramped here. FPGA PCM already includes its level.
struct BridgeGain
{
    float value = 0.0f;
    float target = 0.0f;
    float increment = 0.0f;
    uint32_t remaining = 0;

    void Set(float next, uint32_t samples)
    {
        if(next == target)
            return;
        target = next;
        remaining = samples;
        if(samples == 0)
            value = target;
        else
            increment = (target - value) / static_cast<float>(samples);
    }

    float Next()
    {
        if(remaining)
        {
            value += increment;
            if(--remaining == 0)
                value = target;
        }
        return value;
    }
};

inline void RouteBridgeFrame(const float* const* input, float** output,
                             size_t frame, float gate_gain)
{
    // FPGA SAI2 input -> onboard codec DAC. Independent channels stay intact.
    output[0][frame] = input[2][frame] * gate_gain;
    output[1][frame] = input[3][frame] * gate_gain;
    // Onboard codec ADC -> SAI2 return to FPGA; never feed it into our DAC.
    output[2][frame] = input[0][frame] * gate_gain;
    output[3][frame] = input[1][frame] * gate_gain;
}
} // namespace seed3control
