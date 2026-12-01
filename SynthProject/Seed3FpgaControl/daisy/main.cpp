#include "daisy_seed.h"
#include "protocol.hpp"
#include "bridge.hpp"

using namespace daisy;

namespace
{
DaisySeed hw;
UartHandler uart;
SaiHandle external_sai;
seed3control::ControlState controls[2];
volatile uint32_t active_control = 0;
volatile uint32_t audio_blocks = 0;

uint32_t gate_ramp_samples = 4800;
seed3control::BridgeGain bridge_gain;

void Publish(const seed3control::ControlState& next)
{
    const uint32_t inactive = active_control ^ 1u;
    controls[inactive] = next;
    __DMB();
    active_control = inactive;
}

bool ConfigureBridge()
{
    // SAI output timing at HIGH speed assumes an active I/O compensation cell.
    // hw.Init() uses VOS1; enabling CSI here does not change any PLL/source.
    // Use one 10 ms budget for both ready flags and leave UART available on failure.
    const uint32_t compensation_start = System::GetNow();
    __HAL_RCC_CSI_ENABLE();
    while(__HAL_RCC_GET_FLAG(RCC_FLAG_CSIRDY) == RESET)
    {
        if(static_cast<uint32_t>(System::GetNow() - compensation_start) >= 10)
            return false;
    }
    __HAL_RCC_SYSCFG_CLK_ENABLE();
    CLEAR_BIT(SYSCFG->CCCSR, SYSCFG_CCCSR_CS); // Automatic compensation codes.
    HAL_EnableCompensationCell();
    while((SYSCFG->CCCSR & SYSCFG_CCCSR_READY) == 0)
    {
        if(static_cast<uint32_t>(System::GetNow() - compensation_start) >= 10)
            return false;
    }

    // Seed3 and this external port derive their clocks from the same PLL3.
    // Block B generates SCK/FS while receiving FPGA PCM. A follows B and
    // transmits the onboard ADC return. SAI_24BIT is MSB-justified, no I2S delay.
    SaiHandle::Config sai;
    sai.periph = SaiHandle::Config::Peripheral::SAI_2;
    sai.sr = SaiHandle::Config::SampleRate::SAI_48KHZ;
    sai.bit_depth = SaiHandle::Config::BitDepth::SAI_24BIT;
    sai.a_sync = SaiHandle::Config::Sync::SLAVE;
    sai.b_sync = SaiHandle::Config::Sync::MASTER;
    sai.a_dir = SaiHandle::Config::Direction::TRANSMIT;
    sai.b_dir = SaiHandle::Config::Direction::RECEIVE;
    sai.pin_config.sck = seed::D28;  // Physical 35, clock out to FPGA.
    sai.pin_config.fs = seed::D27;   // Physical 34, frame sync out to FPGA.
    sai.pin_config.sb = seed::D25;   // Physical 32, PCM from FPGA.
    sai.pin_config.sa = seed::D26;   // Physical 33, ADC return to FPGA.
    sai.pin_config.mclk = seed::D24; // Physical 31, configured; wire optional.
    if(external_sai.Init(sai) != SaiHandle::Result::OK)
        return false;

    // Qualify the external clock/data output slew for the SAI timing budget.
    // Change only OSPEEDR: keep the SDK's AF, mode, pull and output type.
    MODIFY_REG(GPIOA->OSPEEDR,
               GPIO_OSPEEDR_OSPEED1_Msk | GPIO_OSPEEDR_OSPEED2_Msk,
               (GPIO_SPEED_FREQ_HIGH << GPIO_OSPEEDR_OSPEED1_Pos)
                   | (GPIO_SPEED_FREQ_HIGH << GPIO_OSPEEDR_OSPEED2_Pos));
    MODIFY_REG(GPIOG->OSPEEDR, GPIO_OSPEEDR_OSPEED9_Msk,
               GPIO_SPEED_FREQ_HIGH << GPIO_OSPEEDR_OSPEED9_Pos);
    MODIFY_REG(GPIOD->OSPEEDR, GPIO_OSPEEDR_OSPEED11_Msk,
               GPIO_SPEED_FREQ_HIGH << GPIO_OSPEEDR_OSPEED11_Pos);

    AudioHandle::Config audio;
    audio.blocksize = 48;
    audio.samplerate = SaiHandle::Config::SampleRate::SAI_48KHZ;
    audio.postgain = 1.0f;
    audio.output_compensation = 1.0f;
    return hw.audio_handle.Init(audio, hw.AudioSaiHandle(), external_sai)
           == AudioHandle::Result::OK;
}

void AudioCallback(AudioHandle::InputBuffer input, AudioHandle::OutputBuffer output,
                   size_t frames)
{
    const uint32_t index = active_control;
    __DMB();
    const auto state = controls[index];
    bridge_gain.Set(state.gate && !state.enter_bootloader ? 1.0f : 0.0f,
                    gate_ramp_samples);
    for(size_t i = 0; i < frames; ++i)
    {
        seed3control::RouteBridgeFrame(input, output, i, bridge_gain.Next());
    }
    ++audio_blocks;
}
} // namespace

int main()
{
    hw.Init();
    const bool bridge_ready = ConfigureBridge();
    gate_ramp_samples = static_cast<uint32_t>(hw.AudioSampleRate() * 0.1f);

    UartHandler::Config config;
    config.periph = UartHandler::Config::Peripheral::USART_1;
    config.mode = UartHandler::Config::Mode::TX_RX;
    config.baudrate = 115200;
    config.pin_config.tx = seed::D13; // Physical pin 14, PB6.
    config.pin_config.rx = seed::D14; // Physical pin 15, PB7.
    const bool uart_ready = uart.Init(config) == UartHandler::Result::OK;
    if(bridge_ready)
        hw.StartAudio(AudioCallback);

    seed3control::Receiver receiver;
    seed3control::ControlState state;
    uint32_t last_command_ms = System::GetNow();
    uint32_t led_ms = last_command_ms;
    uint32_t previous_blocks = audio_blocks;
    bool led_on = true;
    hw.SetLed(true);
    for(;;)
    {
        const uint32_t now = System::GetNow();
        uint8_t byte;
        // A 1 ms timeout lets the ST HAL clear an overrun while waiting;
        // timeout zero returns before that recovery path. IRQs stay enabled.
        if(uart_ready && uart.BlockingReceive(&byte, 1, 1) == UartHandler::Result::OK)
        {
            seed3control::Packet command, reply;
            if(receiver.Push(byte, now, command))
            {
                if(seed3control::Apply(command, state, reply))
                {
                    last_command_ms = now;
                    Publish(state);
                }
                uint8_t bytes[seed3control::kPacketSize];
                seed3control::Encode(reply, bytes);
                // Stop-and-wait peer sends nothing until this ACK completes.
                // Audio interrupts remain enabled during the sub-millisecond TX.
                uart.BlockingTransmit(bytes, sizeof(bytes), 5);
                if(state.enter_bootloader)
                {
                    // The ACK above has finished sending, and the FPGA stays
                    // silent after it. Let the ~100 ms bridge gate ramp reach
                    // silence, stop audio, then restart into the STM32 USB DFU
                    // bootloader (libDaisy raises BOOT0 through PG3 and resets).
                    System::Delay(150);
                    hw.StopAudio();
                    System::ResetToBootloader(System::BootloaderMode::STM);
                }
            }
        }
        if(seed3control::MuteExpired(state, last_command_ms, now))
            Publish(state);
        if(static_cast<uint32_t>(now - led_ms) >= 500)
        {
            const uint32_t blocks = audio_blocks;
            led_on = blocks == previous_blocks ? true : !led_on;
            hw.SetLed(led_on);
            previous_blocks = blocks;
            led_ms = now;
        }
    }
}
