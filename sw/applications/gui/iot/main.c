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
    timer_cycles_init();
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
        uint32_t *raw = iot_acquire(&p_hz);
        if (raw == NULL) {
            iot_update_settings();
            continue;
        }
        uint16_t *batch = iot_convert(raw, p_hz);
#if IOT_PROCESSING_LEVEL >= 1
        iot_decompose(batch, iot_batch_samples);
        iot_extract_features(batch, iot_batch_samples);
#endif
#if IOT_PROCESSING_LEVEL >= 2
        iot_classify();
#endif
        // Every batch announces its parameters (mode, current code, fs,
        // buffer size) before the conductance samples.
        iot_transmit_info();
        iot_transmit_batch(batch);
        // Apply a JTAG-requested batch size / current between batches.
        iot_update_settings();
    }
}
