#include <Arduino.h>
#include <nrf.h>
#include <nrf_gpio.h>
#include <nrfx_ppi.h>
#include "UartDmaRx.h"

namespace {
constexpr size_t BANK_SIZE = 4096;
constexpr size_t BUFFER_SIZE = BANK_SIZE * 2;
alignas(4) volatile uint8_t buffer[2][BANK_SIZE];
volatile uint8_t nextBank = 1;
volatile uint32_t errors = 0;
uint32_t consumed = 0;
uint32_t dropped = 0;

void uartInterrupt() {
  if (NRF_UARTE1->EVENTS_RXSTARTED) {
    NRF_UARTE1->EVENTS_RXSTARTED = 0;
    // EasyDMA latches the current pointer on STARTRX; queue the other bank
    // immediately. ENDRX -> STARTRX then changes banks without a software gap.
    NRF_UARTE1->RXD.PTR = reinterpret_cast<uintptr_t>(buffer[nextBank]);
    NRF_UARTE1->RXD.MAXCNT = BANK_SIZE;
    nextBank ^= 1;
  }
  if (NRF_UARTE1->EVENTS_ERROR) {
    NRF_UARTE1->EVENTS_ERROR = 0;
    const uint32_t source = NRF_UARTE1->ERRORSRC;
    NRF_UARTE1->ERRORSRC = source;
    ++errors;
  }
  __DSB();
}
}

bool UartDmaRx::begin(uint32_t rxPin) {
  if (NRF_UARTE1->ENABLE != 0) {
    return false;
  }
  nrf_ppi_channel_t channel;
  if (nrfx_ppi_channel_alloc(&channel) != NRFX_SUCCESS) {
    return false;
  }

  // Count RXDRDY in hardware so short bursts/partial DMA banks are visible
  // immediately, without an interrupt for every byte or waiting for a newline.
  NRF_TIMER4->TASKS_STOP = 1;
  NRF_TIMER4->MODE = TIMER_MODE_MODE_Counter;
  NRF_TIMER4->BITMODE = TIMER_BITMODE_BITMODE_32Bit;
  NRF_TIMER4->SHORTS = 0;
  NRF_TIMER4->INTENCLR = 0xffffffff;
  NRF_TIMER4->TASKS_CLEAR = 1;
  NRF_TIMER4->TASKS_START = 1;
  if (nrfx_ppi_channel_assign(channel,
        reinterpret_cast<uintptr_t>(&NRF_UARTE1->EVENTS_RXDRDY),
        reinterpret_cast<uintptr_t>(&NRF_TIMER4->TASKS_COUNT)) != NRFX_SUCCESS ||
      nrfx_ppi_channel_enable(channel) != NRFX_SUCCESS) {
    nrfx_ppi_channel_free(channel);
    NRF_TIMER4->TASKS_STOP = 1;
    return false;
  }

  nrf_gpio_cfg_input(rxPin, NRF_GPIO_PIN_NOPULL);
  NRF_UARTE1->INTENCLR = 0xffffffff;
  NRF_UARTE1->PSEL.RXD = rxPin;
  NRF_UARTE1->PSEL.TXD = 0xffffffff;
  NRF_UARTE1->PSEL.CTS = 0xffffffff;
  NRF_UARTE1->PSEL.RTS = 0xffffffff;
  NRF_UARTE1->CONFIG = 0;  // 8N1, no hardware flow control.
  NRF_UARTE1->BAUDRATE = 0x08000000UL;  // Exact 500000 baud, no Mbed rounding.
  NRF_UARTE1->SHORTS = UARTE_SHORTS_ENDRX_STARTRX_Msk;
  NRF_UARTE1->EVENTS_ENDRX = 0;
  NRF_UARTE1->EVENTS_RXDRDY = 0;
  NRF_UARTE1->EVENTS_RXSTARTED = 0;
  NRF_UARTE1->EVENTS_ERROR = 0;
  NRF_UARTE1->ERRORSRC = NRF_UARTE1->ERRORSRC;
  NRF_UARTE1->RXD.PTR = reinterpret_cast<uintptr_t>(buffer[0]);
  NRF_UARTE1->RXD.MAXCNT = BANK_SIZE;
  NRF_UARTE1->ENABLE = UARTE_ENABLE_ENABLE_Enabled;
  NVIC_DisableIRQ(UARTE1_IRQn);
  NVIC_SetVector(UARTE1_IRQn, reinterpret_cast<uintptr_t>(uartInterrupt));
  NVIC_ClearPendingIRQ(UARTE1_IRQn);
  NVIC_SetPriority(UARTE1_IRQn, 2);
  NRF_UARTE1->INTENSET = UARTE_INTENSET_RXSTARTED_Msk | UARTE_INTENSET_ERROR_Msk;
  NVIC_EnableIRQ(UARTE1_IRQn);
  NRF_UARTE1->TASKS_STARTRX = 1;
  return true;
}

size_t UartDmaRx::read(uint8_t *output, size_t capacity) {
  NRF_TIMER4->TASKS_CAPTURE[0] = 1;
  const uint32_t produced = NRF_TIMER4->CC[0];
  if (produced == consumed) {
    return 0;
  }
  // RXDRDY precedes the EasyDMA RAM write. Let the last captured byte reach
  // memory before reading; later bytes remain for the next call.
  delayMicroseconds(2);
  __DMB();
  uint32_t available = produced - consumed;
  if (available > BUFFER_SIZE) {
    dropped += available - BUFFER_SIZE;
    consumed = produced - BUFFER_SIZE;
    available = BUFFER_SIZE;
  }
  const size_t count = available < capacity ? available : capacity;
  for (size_t i = 0; i < count; ++i) {
    const size_t offset = consumed % BUFFER_SIZE;
    output[i] = buffer[offset / BANK_SIZE][offset % BANK_SIZE];
    ++consumed;
  }
  return count;
}

uint32_t UartDmaRx::droppedBytes() { return dropped; }
uint32_t UartDmaRx::errorEvents() { return errors; }
