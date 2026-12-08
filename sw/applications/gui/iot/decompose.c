// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
//
// Tonic/phasic decomposition by simple exponential smoothing (SES), the
// algorithm of the SES_filter IP (hw/ip/cheep-peripherals/SES_filter,
// ses_stage.sv: m = m + (s - m) / 2^Ww), computed in C:
//
//     tonic += (g - tonic) >> shift      phasic = g - tonic
//
// i.e. an exponential moving mean with weight 2^-shift (window of about
// 2^shift samples). The shift depends on the direction: shift_up while the
// signal is above the tonic, shift_down while it is below. Equal shifts give
// the plain moving mean; a slower rise than fall makes the tonic follow the
// signal's baseline instead of being pulled up by each phasic response.
//
// Fixed point: the tonic is kept in Q16 (nS * 65536) in a uint32, so the
// largest conductance (65535 nS) still fits and the update resolves steps
// well below 1 nS for every shift up to 15 (no dead band). Both branches
// subtract the smaller value from the larger one, so nothing overflows and
// no 64-bit arithmetic or division is needed.

#include "iot_config.h"

#if IOT_PROCESSING_LEVEL >= 1

#include <stdbool.h>
#include <stdint.h>

#include "decompose.h"
#include "features.h"

#define SHIFT_MAX 15u

static uint32_t shift_up = IOT_SES_SHIFT_UP;
static uint32_t shift_down = IOT_SES_SHIFT_DOWN;
static uint32_t tonic_q16;          // filter state, carried across batches
static bool restart = true;         // seed the state from the next sample
static uint32_t last_n;
static uint16_t tonic_before, tonic_after;

#if IOT_STORE_TONIC
static uint16_t tonic_buf[IOT_PROCESSING_MAX_SAMPLES] IOT_SRAM1;

// Address of tonic_buf. GCC 11/binutils can relax this cross-bank address
// (SRAM1, close to the global pointer) into a gp-relative reference that ends
// up out of range ("relocation truncated to fit: R_RISCV_GPREL_I"). Loading
// it with relaxation disabled for this one instruction avoids that; disabling
// relaxation for the whole image would cost about 1.3 KB of SRAM0.
static uint16_t *tonic_array(void) {
#ifdef __riscv
    uint16_t *address;
    __asm__ volatile (".option push\n.option norelax\nla %0, %1\n.option pop"
                      : "=r"(address) : "i"(tonic_buf));
    return address;
#else
    return tonic_buf;
#endif
}
#endif

static uint16_t tonic_ns(void) {
    // Round to the nearest nS; tonic_q16 <= 65535 << 16, so this cannot wrap.
    return (uint16_t)((tonic_q16 + 0x8000u) >> 16);
}

void iot_decompose(const uint16_t *conductance_nS, uint32_t samples) {
    last_n = samples;
    if (samples == 0) {
        restart = true; // invalid batch: do not smooth across the gap
        return;
    }
    if (restart) {
        // Start the tonic at the first sample instead of ramping up from 0.
        tonic_q16 = (uint32_t)conductance_nS[0] << 16;
        restart = false;
    }
    tonic_before = tonic_ns();
#if IOT_STORE_TONIC
    uint16_t *tonic_out = tonic_array();
#endif
    for (uint32_t i = 0; i < samples; ++i) {
        uint32_t signal_q16 = (uint32_t)conductance_nS[i] << 16;
        if (signal_q16 > tonic_q16) {
            tonic_q16 += (signal_q16 - tonic_q16) >> shift_up;
        } else {
            tonic_q16 -= (tonic_q16 - signal_q16) >> shift_down;
        }
        uint16_t tonic = tonic_ns();
#if IOT_STORE_TONIC
        tonic_out[i] = tonic;
#endif
#if IOT_PROCESSING_LEVEL >= 2
        iot_feature_sample((int32_t)conductance_nS[i] - (int32_t)tonic);
#endif
    }
    tonic_after = tonic_ns();
}

void iot_decompose_set_shifts(uint32_t up, uint32_t down) {
    shift_up = up > SHIFT_MAX ? SHIFT_MAX : up;
    shift_down = down > SHIFT_MAX ? SHIFT_MAX : down;
}

uint32_t iot_decompose_shift_up(void) {
    return shift_up;
}

uint32_t iot_decompose_shift_down(void) {
    return shift_down;
}

uint32_t iot_decomposition_samples(void) {
    return last_n;
}

uint16_t iot_decomposition_tonic_before(void) {
    return tonic_before;
}

uint16_t iot_decomposition_tonic_after(void) {
    return tonic_after;
}

#if IOT_STORE_TONIC
const uint16_t *iot_decomposition_tonic(void) {
    return tonic_array();
}
#endif

#endif // IOT_PROCESSING_LEVEL >= 1
