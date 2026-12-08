#pragma once

#include <stddef.h>
#include <stdint.h>

// nRF52840-only RX driver. Owns UARTE1 and TIMER4; uses one allocated PPI
// channel. Do not start Serial1 or another user of these peripherals.
namespace UartDmaRx {
bool begin(uint32_t rxPin);
size_t read(uint8_t *output, size_t capacity);
uint32_t droppedBytes();
uint32_t errorEvents();
}
