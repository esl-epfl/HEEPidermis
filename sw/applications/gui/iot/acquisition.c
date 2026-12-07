// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
//
// See acquisition.h. The conversion math matches the GUI's mode-0 decode:
// the CNT register holds signed P-N phase counts per refresh, so
// diff_Hz = diff_count * fs / 62, and the coarse P counter holds VCO
// cycles, so a batch of N samples spans (delta cycles) * fs / N Hz of
// average P frequency.

#include "iot_config.h"
#include "acquisition.h"
#include "div64.h"

#include <stdbool.h>
#include <stdint.h>

#if IOT_PROCESSING_LEVEL >= 1
#include "features.h"
#endif

#include "dma.h"
#include "core_v_mini_mcu.h"
#include "cheep.h"
#include "iDAC_ctrl.h"
#include "csr.h"
#include "hart.h"
#include "syscalls.h"
#include "timer_sdk.h"
#include "VCO_decoder.h"
#include "VCO_sdk.h"

#define P_COARSE_MASK 0x3ffffffu // 26-bit coarse counters
#define VCO_PHASES 62u           // phases per VCO cycle

// Raw samples are the 32-bit CNT register. The differential decoder
// accumulates 62*|dF|/fs phase counts per refresh (vco_decoder.sv:
// decoder_cnt = p_cnt - n_cnt), so at low sampling rates one sample easily
// exceeds 16 bits: at fs = 10 Hz a 16 kHz difference is ~99k counts.
// iot_convert writes the 16-bit conductance back over each raw word in place.
// At level >= 1 the buffer shares SRAM1 with the processing arrays (see
// IOT_BUFFER_SAMPLES in iot_config.h); at level 0 it reserves the whole bank.
static volatile uint32_t buffer[2 * IOT_BUFFER_SAMPLES]
    __attribute__((section(".gsr_dlc_buffer"), aligned(4)));
#if IOT_PROCESSING_LEVEL >= 1
// DMA can reuse its half during decomposition/UART. Keep the converted input
// stable through the whole processing chain and the S,D debug pair.
static uint16_t conductance_snapshot[IOT_BUFFER_SAMPLES] IOT_SRAM1;
#endif

static dma_target_t src_target;
static dma_target_t dst_target;
static dma_trans_t trans;

static volatile uint32_t windows_done; // incremented by the window ISR
static uint32_t windows_read;
static volatile uint32_t capture_id;
static volatile uint32_t half_id[2];
static volatile uint64_t half_end_cycles[2];
uint32_t iot_batch_id;
uint64_t iot_batch_end_cycles;
uint32_t iot_batch_status;
volatile uint32_t iot_requested_samples = IOT_REPORT_SAMPLES;
volatile uint32_t iot_requested_current_na = INJECTED_CURRENT_NA;
uint32_t iot_batch_samples = IOT_REPORT_SAMPLES;
uint32_t iot_current_na = INJECTED_CURRENT_NA;
static bool stopping;
static bool reload_reported; // only warn once about a failing settings reload
static uint32_t p_prev;                // coarse P counter at the previous wake
static uint32_t n_prev;                // coarse N counter at the previous wake
uint32_t iot_diag_p_cycles, iot_diag_n_cycles; // raw coarse deltas over the batch
uint32_t iot_diag_p_hz, iot_diag_n_hz;         // frequencies derived from them

static uint32_t dma_half_samples(uint32_t samples) {
    // WINDOW_SIZE is a zero-based terminal count, but zero disables it.
    // For one-sample reports capture two words and report only the last one.
    // Capture timestamps retain the resulting gap; never invent a second sample.
    return samples < 2 ? 2 : samples;
}

// The window ISR wakes the CPU once per report buffer. The transaction-done
// interrupt fires at each circular wrap; it needs no software action, so the
// override is empty (the driver loops through the channels either way).
void dma_intr_handler_window_done(uint8_t channel) {
    if (channel != 0) return;
    uint64_t cycles;
    // The hardware timer keeps running during WFI. Read all 64 bits so long
    // batches and long recordings do not wrap the 32-bit cycle counter.
    rv_timer_counter_read(&timer, 0, &cycles);
    uint32_t half = windows_done & 1U;
    half_end_cycles[half] = cycles;
    half_id[half] = capture_id++;
    windows_done++;
}

void dma_intr_handler_trans_done(uint8_t channel) {
}

bool iot_acquire_start(void) {
    // Bring the DMA driver up before any transaction call: without it the
    // driver's channel pointers are NULL and the first DMA access would trap.
    dma_init(NULL);

    if (vco_set_clock_config(SYS_FCLK_HZ, 1U) != VCO_STATUS_OK) {
        _writestr("[i] VCO clock setup failed: check MCU frequency and rebuild.\n");
        return false;
    }
    // Clear the refresh counter before programming the new period. The VCO
    // decoder's counter_trigger only resets when it reaches its (32-bit) limit,
    // so if the previous image left the counter above the new limit (for
    // example after running at a higher sampling rate), the first refresh would
    // wait about 2^32 cycles (~430 s at 10 MHz). A refresh limit of zero makes
    // the counter reset on the next clock, so the new period starts from zero.
    // This also makes a debugger/warm reset behave like a power-on reset.
    VCO_set_refresh_rate(0);
    if (vco_initialize(VCO_CHANNEL_DIFFERENTIAL, IOT_FS_HZ) != VCO_STATUS_OK) {
        _writestr("[i] VCO initialization failed: check sampling frequency.\n");
        return false;
    }

    // One circular transaction: 2N words, window interrupt every N.
    src_target.ptr = (uint8_t *)(volatile uint32_t *)(VCO_DECODER_START_ADDRESS +
                                                      VCO_DECODER_VCO_DECODER_CNT_REG_OFFSET);
    src_target.trig = DMA_TRIG_SLOT_EXT_RX; // paced by the VCO refresh
    src_target.inc_d1_du = 0;               // always the same register
    src_target.type = DMA_DATA_TYPE_WORD;

    dst_target.ptr = (uint8_t *)buffer;
    dst_target.trig = DMA_TRIG_MEMORY;
    dst_target.inc_d1_du = 1;
    dst_target.type = DMA_DATA_TYPE_WORD;

    trans.src = &src_target;
    trans.dst = &dst_target;
    trans.dim = DMA_DIM_CONF_1D;
    trans.channel = 0; // only channel 0 receives the VCO trigger
    trans.size_d1_du = 2 * dma_half_samples(IOT_REPORT_SAMPLES);
    trans.win_du = dma_half_samples(IOT_REPORT_SAMPLES) - 1;
    trans.end = DMA_TRANS_END_INTR;
    trans.mode = DMA_TRANS_MODE_CIRCULAR;
    trans.hw_fifo_en = false; // Direct register-to-SRAM transfer, bypass dLC.

    windows_done = windows_read = 0;
    if (dma_validate_transaction(&trans, DMA_ENABLE_REALIGN, DMA_PERFORM_CHECKS_INTEGRITY) != DMA_CONFIG_OK ||
        dma_load_transaction(&trans) != DMA_CONFIG_OK) {
        _writestr("[i] DMA setup failed.\n");
        return false;
    }

    // Seed the P reference from a settled counter, like vco_dlc_initialize:
    // wait two refresh periods so the latched coarse counter is valid.
    uint32_t settle_start = timer_get_cycles();
    uint32_t settle_cycles = 2U * (SYS_FCLK_HZ / IOT_FS_HZ);
    while ((uint32_t)(timer_get_cycles() - settle_start) < settle_cycles) {
        __asm__ volatile ("nop");
    }
    p_prev = VCOp_get_coarse();
    n_prev = VCOn_get_coarse();
    dma_launch(&trans);
    return true;
}

// Double-tap P reference: two reads of the latched coarse counter straddling
// one refresh. The register only updates at refreshes, so the poll waits for
// the next refresh latch and the delta spans exactly one refresh period —
// the same integration time as every sample, independent of the batch size.
// Returns cycles * fs in Hz, or 0 if the counter did not change within three
// refresh periods (caller falls back to the chained diagnostic value).
static uint32_t iot_double_tap_p_hz(void) {
    uint32_t before = VCOp_get_coarse();
    uint32_t start = timer_get_cycles();
    uint32_t timeout = 3U * (SYS_FCLK_HZ / IOT_FS_HZ);
    uint32_t after;
    do {
        after = VCOp_get_coarse();
        if (after != before) break;
        if ((uint32_t)(timer_get_cycles() - start) > timeout) return 0U;
    } while (true);
    return ((after - before) & P_COARSE_MASK) * IOT_FS_HZ;
}

uint32_t *iot_acquire(uint32_t *p_hz) {
    // Sleep until the window ISR fires. Each pass re-checks the flag with
    // interrupts masked, sleeps, and re-enables them so a pending interrupt
    // is taken right after the sleep returns.
    do {
        CSR_CLEAR_BITS(CSR_REG_MSTATUS, 0x8);
        if (windows_done == windows_read) {
            // A settings change drained the DMA with no half left: hand
            // control back so the caller applies the new settings. Without
            // this the final (swallowed) window would sleep us forever.
            if (stopping && dma_is_ready(0)) {
                CSR_SET_BITS(CSR_REG_MSTATUS, 0x8);
                return NULL;
            }
            wait_for_interrupt();
        }
        CSR_SET_BITS(CSR_REG_MSTATUS, 0x8);
    } while (windows_done == windows_read);

    // Chained batch references (diagnostic only): the coarse counters count
    // VCO cycles across the whole batch, with wrap disambiguated by the
    // unique multiple that keeps the average P frequency inside the VCO
    // operating range. Reported in the C packet for comparison with the
    // double-tap reference below.
    uint32_t now = VCOp_get_coarse();
    uint32_t now_n = VCOn_get_coarse();
    iot_diag_p_cycles = (uint32_t)((now - p_prev) & P_COARSE_MASK);
    iot_diag_n_cycles = (uint32_t)((now_n - n_prev) & P_COARSE_MASK);
    p_prev = now;
    n_prev = now_n;
    uint64_t cycles = iot_diag_p_cycles;
    uint32_t chain_hz = udiv64_32(cycles * IOT_FS_HZ, iot_batch_samples, 0);
    while (chain_hz < VCO_MIN_FREQUENCY_HZ) {
        cycles += 1ULL << 26;
        chain_hz = udiv64_32(cycles * IOT_FS_HZ, iot_batch_samples, 0);
    }
    iot_diag_p_hz = chain_hz;
    iot_diag_n_hz = iot_diag_n_cycles * IOT_FS_HZ / iot_batch_samples;
    // Double-tap reference: the conversion uses a P frequency measured over
    // exactly one refresh period, the same integration as every sample,
    // instead of the batch-chained value. Falls back to the chained value if
    // the counter stalls.
    uint32_t tapped = iot_double_tap_p_hz();
    *p_hz = tapped != 0U ? tapped : chain_hz;
    // The reference wait can itself span a whole half (especially N=1).
    // Select the latest completed half AFTER that wait, with coherent ID/time.
    CSR_CLEAR_BITS(CSR_REG_MSTATUS, 0x8);
    uint32_t done = windows_done;
    windows_read = done;
    uint32_t half = (done - 1U) & 1U;
    iot_batch_id = half_id[half];
    iot_batch_end_cycles = half_end_cycles[half];
    CSR_SET_BITS(CSR_REG_MSTATUS, 0x8);
    uint32_t stride = dma_half_samples(iot_batch_samples);
    return (uint32_t *)&buffer[half * stride + stride - iot_batch_samples];
}

void iot_update_settings(void) {
    // Any requested change stops the circular mode; the new settings only
    // take effect once the transfer has drained and every completed half has
    // been processed, so each batch is acquired and converted with one
    // consistent current and size. Feature parameters (lambda, peak
    // thresholds) follow the same rule: they are only committed at a DMA
    // boundary, never mid-transaction.
    if (!stopping && (iot_requested_samples != iot_batch_samples ||
                      iot_requested_current_na != iot_current_na
#if IOT_PROCESSING_LEVEL >= 1
                      || iot_feature_settings_pending()
#endif
                      )) {
        dma_stop_circular(0); // Finish the current transaction, then stop.
        stopping = true;
    }
    if (!stopping || !dma_is_ready(0) || windows_read != windows_done) return;
    bool current_changed = iot_requested_current_na != iot_current_na;
    // Clamp the request to what the SRAM1 bank actually holds (at level >= 1
    // the DMA buffer shares the bank with the processing arrays). Committing
    // the clamp keeps the pending check from retriggering forever.
    uint32_t requested = iot_requested_samples;
    if (requested < 1) requested = 1;
    if (requested > IOT_BUFFER_SAMPLES) requested = IOT_BUFFER_SAMPLES;
    trans.size_d1_du = 2 * dma_half_samples(requested);
    trans.win_du = dma_half_samples(requested) - 1;
    windows_done = windows_read = 0;
    // Check every step: a silently failed reload would leave the DMA idle
    // with no interrupts to ever wake the CPU again. The active settings are
    // only committed once the reload succeeded, so a retry repeats the iDAC
    // programming.
    if (dma_validate_transaction(&trans, DMA_ENABLE_REALIGN, DMA_PERFORM_CHECKS_INTEGRITY) != DMA_CONFIG_OK ||
        dma_load_transaction(&trans) != DMA_CONFIG_OK) {
        if (!reload_reported) {
            _writestr("[i] DMA settings reload failed.\n");
            reload_reported = true;
        }
        return; // keep stopping; retried from the main loop
    }
    reload_reported = false;
    iot_batch_samples = requested;
    iot_requested_samples = requested; // the clamped value becomes the request
#if IOT_PROCESSING_LEVEL >= 1
    // Commit the requested feature parameters now that the old transaction
    // is fully drained; the next batch is decomposed with them and the X
    // identifier packet announces the change before its F packet.
    iot_feature_settings_apply();
#endif
    if (current_changed) {
        iDACs_set_currents(iot_requested_current_na / IDAC_LSB_NA, 0);
        // Let the iDAC and the measured cell settle before sampling again.
        uint32_t start = timer_get_cycles();
        while ((uint32_t)(timer_get_cycles() - start) < IOT_CURRENT_SETTLE_CYCLES) {
        }
        iot_current_na = iot_requested_current_na;
    }
    p_prev = VCOp_get_coarse();
    n_prev = VCOn_get_coarse();
    dma_launch(&trans);
    stopping = false;
}

uint16_t *iot_convert(uint32_t *batch, uint32_t p_hz) {
#if IOT_PROCESSING_LEVEL >= 1
    uint16_t *out;
#ifdef __riscv
    // GCC 11/binutils can relax this cross-bank address into an out-of-range
    // gp-relative reference. Disable relaxation for this address only; doing
    // so for the whole image would overflow SRAM0 with the 1216-byte stack.
    __asm__ volatile (".option push\n.option norelax\nla %0, %1\n.option pop"
                      : "=r"(out) : "i"(conductance_snapshot));
#else
    out = conductance_snapshot;
#endif
#else
    uint16_t *out = (uint16_t *)batch; // compact in place: out[i] lands at
    // byte offset 2*i, which never overtakes the raw word at 4*i it replaces.
#endif
    iot_batch_status = IOT_STATUS_VALID;
#if IOT_FIXED_P_HZ
    p_hz = IOT_FIXED_P_HZ; // diagnostic: decouple the conversion from the
                           // batch-level coarse-counter measurement.
#endif
    for (uint32_t i = 0; i < iot_batch_samples; ++i) {
        // CNT holds signed P-N phase counts: f = counts * fs / 62.
        int32_t diff_hz = sdiv64_32((int64_t)(int32_t)batch[i] * IOT_FS_HZ,
                                    VCO_PHASES);
        int64_t n_frequency = (int64_t)p_hz - diff_hz; // N = P - (P - N)
        uint32_t n_hz = (uint32_t)n_frequency;
        if (p_hz < VCO_MIN_FREQUENCY_HZ || p_hz > VCO_MAX_FREQUENCY_HZ ||
            n_frequency < VCO_MIN_FREQUENCY_HZ || n_frequency > VCO_MAX_FREQUENCY_HZ) {
            iot_batch_status = IOT_STATUS_INVALID;
        }
        // Conductance from the LUT: G_nS = I_nA * 1e6 / delta_uV. The delta is
        // signed (N may sit above P); conductance uses its magnitude, and the
        // ternary only avoids a division by zero when the two are equal.
        int32_t signed_delta_uv = (int32_t)interpolate_Vin_uV(p_hz) - (int32_t)interpolate_Vin_uV(n_hz);
        uint32_t delta_uv = signed_delta_uv < 0 ? (uint32_t)-signed_delta_uv : (uint32_t)signed_delta_uv;
        if (delta_uv == 0U) iot_batch_status = IOT_STATUS_INVALID;
        uint32_t conductance = delta_uv != 0U
                                   ? udiv64_32((uint64_t)iot_current_na * 1000000U, delta_uv, 0)
                                   : 0U;
        // Everything downstream (processing, UART) only sees packed uint16_t.
        out[i] = conductance > UINT16_MAX ? UINT16_MAX : conductance;
    }
    // A completed next half means DMA has started reusing the input half.
    // Do not present a potentially mixed capture as a valid processing batch.
    if (windows_done != windows_read) iot_batch_status = IOT_STATUS_OVERWRITTEN;
    return out;
}
