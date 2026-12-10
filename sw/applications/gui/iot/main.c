// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
//
// gui/iot: minimal always-sleeping GSR node. A circular DMA fills a double
// buffer with VCO differential counts at IOT_FS_HZ; the CPU wakes once per
// IOT_REPORT_SAMPLES samples, converts the batch to conductance with the
// stored VCO LUT, optionally runs the processing chain, and sends one short
// UART line. All parameters live in iot_config.h.

#include <stdint.h>

#include "iot_config.h"

#include "soc_ctrl.h"
#include "uart.h"
#include "uart_regs.h"
#include "syscalls.h"
#include "timer_sdk.h"
#include "REFs_ctrl.h"
#include "iDAC_ctrl.h"
#include "gpio.h"
#include "hart.h"
#include "core_v_mini_mcu.h"

#include "acquisition.h"
#include "decompose.h"
#include "features.h"
#include "classify.h"
#include "transmit.h"

#define GPIO_TRANSMIT 0

// JTAG progress: 1 waiting, 2 conversion, 3 decomposition (+ peak detection),
// 4 features,
// 5 transmission, 6 settings, 7 inference. Timer deltas include ISR time, exclude WFI.
volatile uint32_t iot_progress;
volatile uint32_t iot_processing_cycles, iot_transmit_cycles;

// timer_cycles_init() computes its tick parameters with a 64-bit gcd, which
// pulls the libgcc 64-bit division helpers into this size-constrained image.
// This firmware only counts CPU cycles, so clock and counter frequencies are
// equal: one tick per clock cycle (prescale 0) and a counter step of 1 are
// exact.
static void iot_timer_cycles_init(void) {
    rv_timer_config_t config = {
        .hart_count = RV_TIMER_PARAM_N_HARTS,
        .comparator_count = RV_TIMER_PARAM_N_TIMERS,
    };
    mmio_region_t base = {
        .base = (void *)RV_TIMER_AO_START_ADDRESS,
    };
    rv_timer_init(base, config, &timer);
    rv_timer_set_tick_params(&timer, 0,
                             (rv_timer_tick_params_t){ .prescale = 0,
                                                       .tick_step = 1 });
}

int main(void) {
    soc_ctrl_t soc_ctrl;
    soc_ctrl.base_addr = mmio_region_from_addr((uintptr_t)SOC_CTRL_START_ADDRESS);
    soc_ctrl_set_frequency(&soc_ctrl, SYS_FCLK_HZ);

    uart_t uart = {
        .base_addr = mmio_region_from_addr((uintptr_t)UART_START_ADDRESS),
        .baudrate = SYS_FCLK_HZ / 20U,
        .clk_freq_hz = SYS_FCLK_HZ,
        .nco = ((uint64_t)(SYS_FCLK_HZ / 20U) << (NCO_WIDTH + 4)) / SYS_FCLK_HZ,
    };
    if (uart_init(&uart) != kErrorOk) return 1;
    _writestr("\n"); // terminate any partial UART line left by the previous image

    REFs_calibrate(IREF_DEFAULT_CAL, IREF1);
    REFs_calibrate(VREF_DEFAULT_CAL, VREF);
    iDAC1_calibrate(IDAC_DEFAULT_CAL);
    iDACs_enable(true, false);
    iDACs_set_currents(iot_current_na / IDAC_LSB_NA, 0);
    _writestr("[i] gui/iot starting.\n");

    // The cycle timer times the P-reference settle wait in acquisition.
    iot_timer_cycles_init();
    timer_start();

    gpio_cfg_t pin_cfg = {
        .pin = GPIO_TRANSMIT,
        .mode = GpioModeOutPushPull
    };
    gpio_config(pin_cfg);
    gpio_write(GPIO_TRANSMIT, false);

    if (!iot_acquire_start()) {
        // Setup already printed the reason; idle instead of waiting on a
        // transaction that will never report data.
        while (1) wait_for_interrupt();
    }
    _writestr("[i] gui/iot ready.\n");

    while (1) {
        uint32_t p_hz;
        // Acquire raw 32-bit counts, then compact the half in place into
        // packed 16-bit conductance; everything downstream reads uint16_t.
        // NULL means a settings change drained the DMA: apply it and sleep
        // again (no batch to report for that interval).
        iot_progress = 1;
        uint32_t *raw = iot_acquire(&p_hz);
        if (raw == NULL) {
            iot_update_settings();
            continue;
        }
        iot_progress = 2;
        uint32_t started = timer_get_cycles();
        uint16_t *batch = iot_convert(raw, p_hz);
#if IOT_PROCESSING_LEVEL >= 1
        // Invalid batches are not processed (0 samples): the tonic and the
        // peak detector restart with the next valid batch.
        uint32_t valid_samples = iot_batch_status == IOT_STATUS_VALID ? iot_batch_samples : 0;
        iot_progress = 3; // the peak detector runs inside the decomposition loop
        iot_decompose(batch, valid_samples);
#endif
#if IOT_PROCESSING_LEVEL >= 2
        iot_progress = 4;
        iot_extract_features(batch, valid_samples);
        if (iot_batch_status != IOT_STATUS_VALID) iot_features.status = iot_batch_status;
#endif
#if IOT_PROCESSING_LEVEL >= 3
        iot_progress = 7;
        iot_classify(); // inherits the feature status
#endif
        iot_processing_cycles = timer_get_cycles() - started;
        iot_progress = 5;
        started = timer_get_cycles();
        iot_transmit_selected(batch);
        iot_transmit_cycles = timer_get_cycles() - started;
        // Apply a JTAG-requested batch size / current between batches.
        iot_progress = 6;
        iot_update_settings();
    }
}
