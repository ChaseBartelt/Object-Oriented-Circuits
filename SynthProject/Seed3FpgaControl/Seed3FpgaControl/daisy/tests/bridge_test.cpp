// SDK-free host test: c++ -std=c++14 bridge_test.cpp -o bridge_test
#include "../bridge.hpp"
#include "../protocol.hpp"

using namespace seed3control;

static int RunTests()
{
    const float adc_left[] = {0.125f, -0.5f};
    const float adc_right[] = {-0.25f, 0.125f};
    const float fpga_left[] = {0.25f, -0.125f};
    const float fpga_right[] = {-0.5f, 0.25f};
    const float* input[] = {adc_left, adc_right, fpga_left, fpga_right};
    float a[2], b[2], c[2], d[2];
    float* output[] = {a, b, c, d};

    ControlState state;
    BridgeGain gain;
    RouteBridgeFrame(input, output, 0, gain.Next());
    for(unsigned channel = 0; channel < 4; ++channel)
        if(output[channel][0] != 0.0f) return __LINE__;
    RouteBridgeFrame(input, output, 1, 1.0f);
    if(a[1] != fpga_left[1] || b[1] != fpga_right[1]
       || c[1] != adc_left[1] || d[1] != adc_right[1]) return __LINE__;

    // 48 kHz / 100 ms gate: monotonic, reaches unity, no level applied twice.
    gain.Set(1.0f, 4800);
    float previous = 0.0f;
    for(unsigned sample = 0; sample < 4800; ++sample)
    {
        const float value = gain.Next();
        if(value < previous || value > 1.0f) return __LINE__;
        previous = value;
        // Repeated gate commands do not restart an in-progress fade.
        if(sample == 100) gain.Set(1.0f, 4800);
    }
    if(gain.value != 1.0f || gain.remaining != 0) return __LINE__;
    RouteBridgeFrame(input, output, 0, gain.Next());
    if(a[0] != 0.25f || b[0] != -0.5f || c[0] != 0.125f || d[0] != -0.25f)
        return __LINE__;

    state.gate = 1;
    if(MuteExpired(state, 0, 999)) return __LINE__;
    if(!MuteExpired(state, 0, 1000)) return __LINE__;
    gain.Set(state.gate ? 1.0f : 0.0f, 4800);
    for(unsigned sample = 0; sample < 4800; ++sample) gain.Next();
    RouteBridgeFrame(input, output, 0, gain.Next());
    for(unsigned channel = 0; channel < 4; ++channel)
        if(output[channel][0] != 0.0f) return __LINE__;

    // A valid DFU request closes the same gate before the 150 ms handoff.
    state.gate = 1;
    gain.Set(1.0f, 0);
    Packet reply;
    if(!Apply({1, 0, kEnterBootloader, kBootloaderMagic}, state, reply))
        return __LINE__;
    gain.Set(state.gate && !state.enter_bootloader ? 1.0f : 0.0f, 4800);
    for(unsigned sample = 0; sample < 7200; ++sample) gain.Next();
    if(gain.value != 0.0f) return __LINE__;
    return 0;
}

#ifdef SEED3_TEST_NO_CRT
extern "C" { int _fltused = 0; }
extern "C" __declspec(dllimport) void __stdcall ExitProcess(unsigned long);
extern "C" void mainCRTStartup() { ExitProcess(RunTests()); }
#else
int main() { return RunTests(); }
#endif
