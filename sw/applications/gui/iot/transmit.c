// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
//
// Minimal UART packets, built with _writestr only (no printf, no format
// machinery). GPIO 0 marks every transmission on a logic analyzer: high
// from before the first byte until after the last one.

#include "iot_config.h"
#include "transmit.h"
#include "acquisition.h"

#include <stdint.h>

#include "gpio.h"
#include "mmio.h"
#include "syscalls.h"
#include "uart_regs.h"
#include "core_v_mini_mcu.h"

// Diagnostics appended to the C packet while the batch-size dependence of the
// conductance is under investigation: raw coarse deltas and derived
// frequencies for both VCO channels over the reported batch.
#define IOT_DIAG_FIELDS 1

#define GPIO_TRANSMIT 0
// UART STATUS.TXEMPTY: set once the FIFO and the shift register are done.
#define UART_STATUS_TXEMPTY (1U << UART_STATUS_TXEMPTY_BIT)

// Digit conversion without printf, shared by every field.
static char *append_u32(char *out, uint32_t value) {
    char digits[10];
    uint8_t count = 0U;
    do {
        digits[count++] = (char)('0' + (value % 10U));
        value /= 10U;
    } while (value != 0U);
    while (count != 0U) *out++ = digits[--count];
    return out;
}

static void number(uint32_t value) {
    char text[11];
    *append_u32(text, value) = '\0';
    _writestr(text);
}

static void field(uint32_t value) {
    _writestr(",");
    number(value);
}

void iot_transmit_info(void) {
    gpio_write(GPIO_TRANSMIT, true);
    _writestr("C,");
    number(IOT_PROCESSING_LEVEL);              // mode
    field(iot_current_na / IDAC_LSB_NA);       // current code
    field(IOT_FS_HZ);                          // sampling frequency in Hz
    field(iot_batch_samples);                 // active samples per report buffer
#if IOT_DIAG_FIELDS
    field(iot_diag_p_cycles);                  // chained coarse P delta over the batch
    field(iot_diag_n_cycles);                  // chained coarse N delta over the batch
    field(iot_diag_p_hz);                      // chained P frequency (diagnostic; the
                                               // conversion uses the double-tap value)
    field(iot_diag_n_hz);                      // chained N frequency (diagnostic)
#endif
    _writestr("\n");
    while (!(mmio_region_read32(mmio_region_from_addr((uintptr_t)UART_START_ADDRESS),
                                UART_STATUS_REG_OFFSET) & UART_STATUS_TXEMPTY)) {
    }
    gpio_write(GPIO_TRANSMIT, false);
}

void iot_transmit_batch(const uint16_t *conductance_nS) {
    gpio_write(GPIO_TRANSMIT, true);
    _writestr("S");
    for (uint32_t i = 0; i < iot_batch_samples; ++i) {
        field(conductance_nS[i]);
    }
    _writestr("\n");
    // _writestr writes into the UART FIFO; drop the marker once the last
    // byte has actually left the shift register.
    while (!(mmio_region_read32(mmio_region_from_addr((uintptr_t)UART_START_ADDRESS),
                                UART_STATUS_REG_OFFSET) & UART_STATUS_TXEMPTY)) {
    }
    gpio_write(GPIO_TRANSMIT, false);
}
