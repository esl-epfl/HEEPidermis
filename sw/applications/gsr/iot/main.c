// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
// Hardware P-N -> halfword DMA -> LUT -> conductance -> UART.

#include <stdint.h>

#include "x-heep.h"
#include "syscalls.h"
#include "csr.h"
#include "hart.h"
#include "VCO_decoder.h"
#include "REFs_ctrl.h"
#include "iDAC_ctrl.h"
#include "dma_regs.h"
#include "fast_intr_ctrl.h"
#include "gpio_regs.h"

#define REG32(base, offset) (*(volatile uint32_t *)((uintptr_t)(base) + (offset)))
#define DMA_REG(offset) REG32(DMA_START_ADDRESS, offset)

typedef struct {
    uint32_t idac_code;
    uint32_t sampling_frequency_Hz;
    uint32_t reporting_samples;
} configuration_t;

// The linker fixes these six words at 0x3fe0..0x3ff4, requested then current.
volatile struct {
    configuration_t requested;
    configuration_t current;
} gsr_parameters __attribute__((section(".gsr_parameters"), aligned(4), used)) = {
    .requested = {GSR_DEFAULT_IDAC_CODE, GSR_DEFAULT_SAMPLING_FREQUENCY_HZ,
                  GSR_DEFAULT_REPORTING_SAMPLES},
};

// The active ring occupies 2 * current.reporting_samples contiguous halfwords.
static volatile uint16_t samples[2U * GSR_BUFFER_CAPACITY_SAMPLES]
    __attribute__((section(".gsr_samples"), aligned(4)));
static volatile configuration_t completed_configuration[2];
static volatile uint32_t completed_half, window_ready, dma_finished, ring_finished;
static uint32_t next_half, ring_draining;

// Same nominal transfer function as sdk/VCO/VCO_sdk.c; no SDK state or checks.
static const uint32_t vco_voltage_uV[25] = {
    330000, 340000, 360000, 380000, 400000,
    420000, 440000, 460000, 480000, 500000,
    520000, 540000, 560000, 580000, 600000,
    620000, 640000, 660000, 680000, 700000,
    720000, 740000, 760000, 780000, 800000,
};
static const uint32_t vco_frequency_Hz[25] = {
    24000, 26130, 31330, 37320, 45270,
    55150, 67270, 82680, 99870, 121190,
    146020, 175270, 208990, 247770, 291780,
    341260, 396650, 457900, 525140, 598560,
    677660, 762750, 853760, 950200, 1051710,
};

static uint32_t voltage_from_frequency_uV(uint32_t frequency_Hz) {
    uint32_t low = 0, high = 24;
    while (high - low > 1U) {
        uint32_t middle = (low + high) / 2U;
        if (vco_frequency_Hz[middle] < frequency_Hz) low = middle;
        else high = middle;
    }
    return vco_voltage_uV[low] +
        (frequency_Hz - vco_frequency_Hz[low]) *
        (vco_voltage_uV[high] - vco_voltage_uV[low]) /
        (vco_frequency_Hz[high] - vco_frequency_Hz[low]);
}

static uint32_t conductance_nS(uint16_t difference_counts,
                               const configuration_t *configuration) {
    uint32_t difference_frequency_Hz =
        (uint32_t)difference_counts * configuration->sampling_frequency_Hz / 62U;
    uint32_t n_frequency_Hz = vco_frequency_Hz[24] - difference_frequency_Hz;
    uint32_t voltage_drop_uV = 800000U - voltage_from_frequency_uV(n_frequency_Hz);
    // iDAC: 40 nA/code. nA / uV * 10^6 gives nS; the numerator needs 64 bits.
    return (uint32_t)((uint64_t)configuration->idac_code * 40000000ULL / voltage_drop_uV);
}

static void number(uint32_t value) {
    char text[11];
    char *end = text + sizeof(text) - 1U;
    *end = '\0';
    do {
        *--end = (char)('0' + value % 10U);
        value /= 10U;
    } while (value);
    _writestr(end);
}

static void seed_decoder(void) {
    // Latch a new P/N baseline without train 2, which would notify the DMA.
    // MMIO writes separate the latch stages by more than one system clock.
    VCO_set_manual_refresh_train(0, 1);
    VCO_set_manual_refresh_train(0, 0);
    VCO_set_manual_refresh_train(1, 1);
    VCO_set_manual_refresh_train(1, 0);
}

static void apply_acquisition_requests(void) {
    uint32_t idac_code = gsr_parameters.requested.idac_code;
    uint32_t sampling_frequency_Hz = gsr_parameters.requested.sampling_frequency_Hz;
    if (idac_code != gsr_parameters.current.idac_code ||
        sampling_frequency_Hz != gsr_parameters.current.sampling_frequency_Hz) {
        // Pause and rebaseline between windows: no interval spans two settings.
        VCO_set_refresh_rate(0);
        iDACs_set_currents(idac_code, 0);
        iDACs_trigger();
        seed_decoder();
        // counter_trigger counts 0..limit inclusive. The master supplies a rate
        // dividing the system clock so both timing and conversion use this Hz.
        VCO_set_refresh_rate(GSR_SYSTEM_CLOCK_HZ / sampling_frequency_Hz - 1U);
        gsr_parameters.current.idac_code = idac_code;
        gsr_parameters.current.sampling_frequency_Hz = sampling_frequency_Hz;
    }
}

void fic_irq_dma_done(void) {
    (void)DMA_REG(DMA_TRANSACTION_IFR_REG_OFFSET); // Read-to-clear.
    dma_finished = 1;
}

void fic_irq_dma_window(void) {
    (void)DMA_REG(DMA_WINDOW_IFR_REG_OFFSET); // Read-to-clear.
    uint32_t half = next_half;
    next_half ^= 1U;
    completed_configuration[half] = gsr_parameters.current;

    if (ring_draining) {
        if (half == 1U) {
            VCO_set_refresh_rate(0);
            ring_finished = 1;
        }
    } else if (half == 0U && gsr_parameters.requested.reporting_samples !=
                                gsr_parameters.current.reporting_samples) {
        // Stop automatic relaunch, NOT this transaction. Its second half must
        // finish at the old length. Arm here, not at the already-wrapped end.
        ring_draining = 1;
        DMA_REG(DMA_INTERRUPT_EN_REG_OFFSET) =
            (1U << DMA_INTERRUPT_EN_WINDOW_DONE_BIT) |
            (1U << DMA_INTERRUPT_EN_TRANSACTION_DONE_BIT);
        DMA_REG(DMA_MODE_REG_OFFSET) = DMA_MODE_MODE_VALUE_LINEAR_MODE;
    } else {
        apply_acquisition_requests();
    }

    completed_half = half;
    window_ready = 1;
}

static void start_ring(void) {
    VCO_set_refresh_rate(0);
    next_half = ring_draining = 0;
    ring_finished = dma_finished = 0;
    uint32_t reporting_samples = gsr_parameters.requested.reporting_samples;
    uint32_t idac_code = gsr_parameters.requested.idac_code;
    uint32_t sampling_frequency_Hz = gsr_parameters.requested.sampling_frequency_Hz;

    DMA_REG(DMA_INTERRUPT_EN_REG_OFFSET) = 1U << DMA_INTERRUPT_EN_WINDOW_DONE_BIT;
    (void)DMA_REG(DMA_TRANSACTION_IFR_REG_OFFSET);
    DMA_REG(DMA_MODE_REG_OFFSET) = DMA_MODE_MODE_VALUE_CIRCULAR_MODE;
    DMA_REG(DMA_DST_PTR_REG_OFFSET) = (uintptr_t)samples;
    // This DMA compares the pre-increment write counter with WINDOW_SIZE:
    // N halfword writes per window require the register value N - 1.
    DMA_REG(DMA_WINDOW_SIZE_REG_OFFSET) = reporting_samples - 1U;
    DMA_REG(DMA_SIZE_D1_REG_OFFSET) = 2U * reporting_samples; // Starts DMA last.
    gsr_parameters.current.reporting_samples = reporting_samples;

    iDACs_set_currents(idac_code, 0);
    iDACs_trigger();
    gsr_parameters.current.idac_code = idac_code;
    seed_decoder();
    VCO_set_refresh_rate(GSR_SYSTEM_CLOCK_HZ / sampling_frequency_Hz - 1U);
    gsr_parameters.current.sampling_frequency_Hz = sampling_frequency_Hz;
}

static void wait_for_flag(volatile uint32_t *flag) {
    // A pending enabled interrupt wakes WFI even with global MIE cleared.
    // Mask around the flag test so an interrupt cannot be lost before sleep.
    CSR_CLEAR_BITS(CSR_REG_MSTATUS, 0x8);
    while (!*flag) {
        wait_for_interrupt();
        CSR_SET_BITS(CSR_REG_MSTATUS, 0x8);
        CSR_CLEAR_BITS(CSR_REG_MSTATUS, 0x8);
    }
    CSR_SET_BITS(CSR_REG_MSTATUS, 0x8);
}

static void transmit(uint32_t half, const configuration_t *configuration) {
    volatile uint16_t *buffer = samples + half * configuration->reporting_samples;
    REG32(GPIO_AO_START_ADDRESS, GPIO_GPIO_OUT_REG_OFFSET) = 1;
    number(GSR_PROCESSING_LEVEL); _writestr(",");
    number(configuration->idac_code); _writestr(",");
    number(configuration->sampling_frequency_Hz); _writestr(",");
    number(configuration->reporting_samples); _writestr("\n");
    for (uint32_t i = 0; i < configuration->reporting_samples; ++i) {
        number(conductance_nS(buffer[i], configuration));
        _writestr("\n");
    }
    // Existing _writestr -> uart_putchar waits for TXIDLE for every byte.
    REG32(GPIO_AO_START_ADDRESS, GPIO_GPIO_OUT_REG_OFFSET) = 0;
}

int main(void) {
    REFs_calibrate(255, IREF1);
    REFs_calibrate(1023, VREF);
    iDAC1_calibrate(15);
    iDACs_enable(true, false);
    VCOp_enable(true);
    VCOn_enable(true);
    REG32(GPIO_AO_START_ADDRESS, GPIO_GPIO_OUT_REG_OFFSET) = 0;
    REG32(GPIO_AO_START_ADDRESS, GPIO_GPIO_MODE_0_REG_OFFSET) =
        GPIO_GPIO_MODE_0_MODE_0_VALUE_OUTPUT_ACTIVE;

    // DMA channel 0: fixed VCO P-N source, contiguous halfword destination,
    // paced by external RX slot 0 (bit 6 after the internal peripheral slots).
    DMA_REG(DMA_SRC_PTR_REG_OFFSET) = VCO_DECODER_START_ADDRESS + VCO_DECODER_VCO_DECODER_CNT_REG_OFFSET;
    DMA_REG(DMA_SRC_PTR_INC_D1_REG_OFFSET) = 0;
    DMA_REG(DMA_DST_PTR_INC_D1_REG_OFFSET) = 2;
    DMA_REG(DMA_SRC_DATA_TYPE_REG_OFFSET) = DMA_SRC_DATA_TYPE_DATA_TYPE_VALUE_DMA_16BIT_WORD;
    DMA_REG(DMA_DST_DATA_TYPE_REG_OFFSET) = DMA_DST_DATA_TYPE_DATA_TYPE_VALUE_DMA_16BIT_WORD;
    DMA_REG(DMA_SLOT_REG_OFFSET) = 1U << 6;
    DMA_REG(DMA_HW_FIFO_EN_REG_OFFSET) = 0;
    DMA_REG(DMA_DIM_CONFIG_REG_OFFSET) = 0;

    enable_fast_interrupt(kDma_window_fic_e, true);
    enable_fast_interrupt(kDma_done_fic_e, true);
    CSR_SET_BITS(CSR_REG_MIE, (1U << 30) | (1U << 19));
    start_ring();
    CSR_SET_BITS(CSR_REG_MSTATUS, 0x8);

    while (1) {
        wait_for_flag(&window_ready);
        CSR_CLEAR_BITS(CSR_REG_MSTATUS, 0x8);
        uint32_t half = completed_half;
        configuration_t configuration = completed_configuration[half];
        window_ready = 0;
        CSR_SET_BITS(CSR_REG_MSTATUS, 0x8);
        transmit(half, &configuration);
        if (ring_finished && half == 1U) {
            wait_for_flag(&dma_finished);
            // Send the final old half before a new ring layout can overlap it.
            CSR_CLEAR_BITS(CSR_REG_MSTATUS, 0x8);
            start_ring();
            CSR_SET_BITS(CSR_REG_MSTATUS, 0x8);
        }
    }
}
