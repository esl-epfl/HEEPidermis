// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
//
// Minimal UART packets, built with _writestr only (no printf, no format
// machinery). GPIO 0 marks every transmission on a logic analyzer: high
// from before the first byte until after the last one.

#include "iot_config.h"
#include "transmit.h"
#include "acquisition.h"
#include "decompose.h"
#include "features.h"
#include "div64.h"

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

static void timestamp_ms(uint64_t cycles) {
    uint64_t ms = udiv64_32(cycles, SYS_FCLK_HZ / 1000U, 0);
    char digits[21];
    char *out = digits + sizeof(digits) - 1;
    *out = '\0';
    do {
        uint32_t digit;
        ms = udiv64_32(ms, 10U, &digit);
        *--out = (char)('0' + digit);
    } while (ms != 0U);
    _writestr(out);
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
    // Explicit version marker distinguishes timing headers from legacy
    // S,<conductance...>. Every S is self-contained even if its C is lost.
    _writestr("S,@1");
    field(iot_batch_id);
    _writestr(",");
    timestamp_ms(iot_batch_end_cycles);
    field(IOT_FS_HZ);
    field(iot_current_na / IDAC_LSB_NA);
    uint32_t n = iot_batch_status == IOT_STATUS_VALID ? iot_batch_samples : 0;
    field(n);
    for (uint32_t i = 0; i < n; ++i) {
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

#if IOT_PROCESSING_LEVEL >= 1

void iot_transmit_feature_info(void) {
    gpio_write(GPIO_TRANSMIT, true);
    _writestr("X,@2");
    field(IOT_PROCESSING_LEVEL);
    field(iot_decompose_shift_up());   // tonic window 2^n samples while rising
    field(iot_decompose_shift_down()); // tonic window 2^n samples while falling
#if IOT_PROCESSING_LEVEL >= 2
    field(iot_feature_peak_delta());   // peak hysteresis threshold, nS
#endif
    _writestr("\n");
    while (!(mmio_region_read32(mmio_region_from_addr((uintptr_t)UART_START_ADDRESS),
                                UART_STATUS_REG_OFFSET) & UART_STATUS_TXEMPTY)) {
    }
    gpio_write(GPIO_TRANSMIT, false);
}

// Signed decimal without printf: emit the sign before the magnitude.
static void signed_field(int32_t value) {
    if (value < 0) {
        _writestr(",-");
        number(0U - (uint32_t)value); // also handles INT32_MIN
    } else {
        field((uint32_t)value);
    }
}

#endif // IOT_PROCESSING_LEVEL >= 1

#if IOT_STORE_TONIC

void iot_transmit_decomposition(const uint16_t *conductance_nS) {
    gpio_write(GPIO_TRANSMIT, true);
    // Same self-contained @1 header as the S batch packet; count is the
    // number of component values that follow, twice the decomposed sample
    // count because tonic and phasic are interleaved.
    _writestr("D,@1");
    field(iot_batch_id);
    _writestr(",");
    timestamp_ms(iot_batch_end_cycles);
    field(IOT_FS_HZ);
    field(iot_current_na / IDAC_LSB_NA);
    uint32_t n = iot_decomposition_samples();
    field(2 * n);
    const uint16_t *tonic = iot_decomposition_tonic();
    for (uint32_t i = 0; i < n; ++i) {
        field(tonic[i]); // nS, fits the S packet's 0..65535 range
        // Phasic is not stored: recompute it (nS, signed).
        signed_field((int32_t)conductance_nS[i] - (int32_t)tonic[i]);
    }
    _writestr("\n");
    while (!(mmio_region_read32(mmio_region_from_addr((uintptr_t)UART_START_ADDRESS),
                                UART_STATUS_REG_OFFSET) & UART_STATUS_TXEMPTY)) {
    }
    gpio_write(GPIO_TRANSMIT, false);
}

#endif // IOT_STORE_TONIC

#if IOT_PROCESSING_LEVEL >= 2

void iot_transmit_features(void) {
    gpio_write(GPIO_TRANSMIT, true);
    _writestr("F,@3");
    field(iot_batch_id);
    _writestr(",");
    timestamp_ms(iot_batch_end_cycles);
    field(IOT_FS_HZ);
    field(iot_current_na / IDAC_LSB_NA);
    field(iot_batch_samples);
    field(iot_features.status);
    bool valid = iot_features.status == IOT_STATUS_VALID;
    uint32_t peaks = valid ? iot_features.peak_count : 0;
    if (peaks > IOT_MAX_PEAKS_PER_BATCH) peaks = IOT_MAX_PEAKS_PER_BATCH; // never in practice
    field(valid ? 3 + peaks : 0); // value count
    if (valid) {
        // Raw sums; the receiver divides (see features.h).
        field(peaks);
        field(iot_features.amplitude_sum_ns);
        signed_field(iot_features.tonic_delta_ns);
        // Peak markers: batch-relative sample index of each peak's maximum
        // (signed: negative = in an earlier batch).
        const int32_t *index = iot_feature_peak_indices();
        for (uint32_t i = 0; i < peaks; ++i) {
            signed_field(index[i]);
        }
    }
    _writestr("\n");
    while (!(mmio_region_read32(mmio_region_from_addr((uintptr_t)UART_START_ADDRESS),
                                UART_STATUS_REG_OFFSET) & UART_STATUS_TXEMPTY)) {
    }
    gpio_write(GPIO_TRANSMIT, false);
}

#endif // IOT_PROCESSING_LEVEL >= 2

void iot_transmit_selected(const uint16_t *conductance_nS) {
    (void)conductance_nS;
    iot_transmit_info();
#if IOT_PROCESSING_LEVEL >= 1
    if (iot_feature_config_take()) iot_transmit_feature_info();
#endif
#if IOT_PROCESSING_LEVEL == 0 || (IOT_PROCESSING_LEVEL == 1 && IOT_FEATURES_DEBUG)
    iot_transmit_batch(conductance_nS);
#endif
#if IOT_STORE_TONIC // level 1, or level 2 in debug mode
    iot_transmit_decomposition(conductance_nS);
#endif
#if IOT_PROCESSING_LEVEL == 2
    iot_transmit_features();
#endif
}
