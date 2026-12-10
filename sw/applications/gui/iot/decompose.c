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
//
// When a D packet is sent (IOT_STORE_TONIC) the phasic also feeds a
// valley/peak detector with hysteresis delta (nS): while looking for a valley
// it follows the minimum; once the phasic rises delta above it, it follows
// the maximum; once the phasic falls delta below that maximum the peak is
// confirmed and the index of its maximum recorded. One threshold, no
// division. Its state carries over between batches, so a peak straddling a
// boundary is counted once, in the batch where its fall confirms it.

#include "iot_config.h"

#if IOT_PROCESSING_LEVEL >= 1

#include <stdbool.h>
#include <stdint.h>

#include "decompose.h"

#define SHIFT_MAX 15u

static uint32_t shift_up = IOT_SES_SHIFT_UP;
static uint32_t shift_down = IOT_SES_SHIFT_DOWN;
static uint32_t peak_delta = IOT_PEAK_DELTA_NS;
static uint32_t tonic_q16;          // filter state, carried across batches
static bool restart = true;         // seed the state from the next sample
static uint32_t last_n;

static uint16_t tonic_ns(void) {
    // Round to the nearest nS; tonic_q16 <= 65535 << 16, so this cannot wrap.
    return (uint16_t)((tonic_q16 + 0x8000u) >> 16);
}

#if IOT_STORE_TONIC
static uint16_t tonic_buf[IOT_PROCESSING_MAX_SAMPLES] IOT_SRAM1;
static int32_t peak_index_buf[IOT_MAX_PEAKS_PER_BATCH] IOT_SRAM1;

// Addresses of the SRAM1 arrays (see IOT_SRAM1_ADDRESS in iot_config.h).
static uint16_t *tonic_array(void) {
    uint16_t *address;
    IOT_SRAM1_ADDRESS(address, tonic_buf);
    return address;
}

static int32_t *peak_index_array(void) {
    int32_t *address;
    IOT_SRAM1_ADDRESS(address, peak_index_buf);
    return address;
}

// Peak detector state (survives batch boundaries).
static bool tracking;          // false until the first sample after a restart
static bool rising;            // following a maximum (true) or a valley (false)
static int32_t valley_ns, peak_ns;
static int32_t peak_position;  // batch-relative sample index of the followed maximum
static uint32_t peak_count;    // peaks confirmed in the last batch

static void detect_peak(int32_t phasic, int32_t position, int32_t *indices) {
    int32_t delta = (int32_t)peak_delta;
    if (!tracking) {
        valley_ns = phasic;
        rising = false;
        tracking = true;
    } else if (!rising) {
        if (phasic < valley_ns) {
            valley_ns = phasic;
        } else if (phasic - valley_ns >= delta) {
            rising = true;
            peak_ns = phasic;
            peak_position = position;
        }
    } else if (phasic > peak_ns) {
        peak_ns = phasic;
        peak_position = position;
    } else if (peak_ns - phasic >= delta) {
        // Confirmed: the phasic fell delta below the peak. The bound always
        // holds (see IOT_MAX_PEAKS_PER_BATCH); the check only keeps a
        // corrupted state from writing past the array.
        if (peak_count < IOT_MAX_PEAKS_PER_BATCH) indices[peak_count++] = peak_position;
        rising = false;
        valley_ns = phasic;
    }
}
#endif

void iot_decompose(const uint16_t *conductance_nS, uint32_t samples) {
    last_n = samples;
#if IOT_STORE_TONIC
    peak_count = 0;
#endif
    if (samples == 0) {
        restart = true; // invalid batch: do not smooth across the gap
#if IOT_STORE_TONIC
        tracking = false;
#endif
        return;
    }
    if (restart) {
        // Start the tonic at the first sample instead of ramping up from 0.
        tonic_q16 = (uint32_t)conductance_nS[0] << 16;
        restart = false;
    }
#if IOT_STORE_TONIC
    uint16_t *tonic_out = tonic_array();
    int32_t *indices = peak_index_array();
#endif
    for (uint32_t i = 0; i < samples; ++i) {
        uint32_t signal_q16 = (uint32_t)conductance_nS[i] << 16;
        if (signal_q16 > tonic_q16) {
            tonic_q16 += (signal_q16 - tonic_q16) >> shift_up;
        } else {
            tonic_q16 -= (tonic_q16 - signal_q16) >> shift_down;
        }
#if IOT_STORE_TONIC
        uint16_t tonic = tonic_ns();
        tonic_out[i] = tonic;
        detect_peak((int32_t)conductance_nS[i] - (int32_t)tonic, (int32_t)i, indices);
#endif
    }
#if IOT_STORE_TONIC
    // A maximum still being followed belongs to this batch: express its
    // index relative to the next batch's start.
    if (rising) peak_position -= (int32_t)samples;
#endif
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

void iot_decompose_set_peak_delta(uint32_t delta_ns) {
    peak_delta = delta_ns < 1 ? 1 : delta_ns;
}

uint32_t iot_decompose_peak_delta(void) {
    return peak_delta;
}

uint32_t iot_decomposition_samples(void) {
    return last_n;
}

uint16_t iot_decomposition_tonic_end(void) {
    return tonic_ns();
}

#if IOT_STORE_TONIC
const uint16_t *iot_decomposition_tonic(void) {
    return tonic_array();
}

uint32_t iot_decomposition_peak_count(void) {
    return peak_count;
}

const int32_t *iot_decomposition_peak_indices(void) {
    return peak_index_array();
}
#endif

#endif // IOT_PROCESSING_LEVEL >= 1
