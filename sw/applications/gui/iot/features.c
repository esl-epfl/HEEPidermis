// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
//
// Feature extraction over one decomposed conductance batch: fixed-point port
// of the phasic peak detector from Blanca's tfg_blanca (peak.c, with the
// mean/std helpers folded into a windowed sum-of-squares so no math library
// is needed), plus the three per-batch features:
//   a) phasic peak detection -> peak frequency in the batch (mHz) and peak
//      average amplitude (mean phasic height at the detected peaks, nS --
//      the same definition as phasic_peak_amplitude_S in
//      sw/classification/features/gui_eda_to_features.py);
//   b) average slope of the tonic component: the mean of the sample-to-
//      sample tonic differences divided by the sampling period, sent in
//      0.01 nS/s.
//
// The detector compiles in from IOT_PROCESSING_LEVEL 2; the run-time
// settings symbols and their apply path are kept from level 1 on, where the
// decomposition weight already matters (the thresholds exist so JTAG writes
// never fail but stay inert until the feature level).
//
// Everything reads the decomposition output via decompose.h; batches the
// decomposition skipped (fewer than 4 samples or above the factorization
// size) yield an explicit invalid status, with no feature values on the wire.

#include "iot_config.h"

#if IOT_PROCESSING_LEVEL >= 1

#include <stdbool.h>
#include <stdint.h>

#include "decompose.h"
#include "features.h"
#include "div64.h"

#define DC_N IOT_DECOMP_MAX_SAMPLES

volatile uint32_t iot_requested_lambda = IOT_LAMBDA;
volatile uint32_t iot_requested_peak_th1 = IOT_PEAK_TH1;
volatile uint32_t iot_requested_peak_th2 = IOT_PEAK_TH2;

static bool report_pending = true; // announce startup and applied changes
// Active peak thresholds (only read by the level-2 detector and X packet).
static uint32_t active_th1 = IOT_PEAK_TH1;
static uint32_t active_th2 = IOT_PEAK_TH2;

bool iot_feature_settings_pending(void) {
    if (iot_requested_lambda != iot_decompose_lambda()) return true;
#if IOT_PROCESSING_LEVEL >= 2
    if (iot_requested_peak_th1 != active_th1 ||
        iot_requested_peak_th2 != active_th2) return true;
#endif
    return false;
}

void iot_feature_settings_apply(void) {
    bool changed = false;
    if (iot_requested_lambda != iot_decompose_lambda()) {
        iot_decompose_set_lambda(iot_requested_lambda);
        iot_requested_lambda = iot_decompose_lambda(); // commit the clamped request
        changed = true;
    }
#if IOT_PROCESSING_LEVEL >= 2
    if (iot_requested_peak_th1 != active_th1) {
        active_th1 = iot_requested_peak_th1;
        changed = true;
    }
    if (iot_requested_peak_th2 != active_th2) {
        active_th2 = iot_requested_peak_th2;
        changed = true;
    }
#endif
    report_pending = report_pending || changed;
}

bool iot_feature_config_take(void) {
    bool pending = report_pending;
    report_pending = false;
    return pending;
}

#if IOT_PROCESSING_LEVEL >= 2

iot_features_t iot_features;

uint32_t iot_feature_th1(void) {
    return active_th1;
}

uint32_t iot_feature_th2(void) {
    return active_th2;
}

// Detector scratch, one entry per sample (static: sized for the largest
// decomposed batch). They share SRAM1 with the DMA buffer and the
// decomposition arrays (see IOT_SRAM1); the signs fit int8_t and the
// candidate indices uint16_t, which matters because every byte per sample
// counts against the 16 KiB bank.
static int32_t deriv[DC_N] IOT_SRAM1;      // first difference of the phasic driver
static int8_t deriv_sign[DC_N] IOT_SRAM1;  // sign of the derivative, zeros carried forward
static uint16_t cand_max[DC_N] IOT_SRAM1;  // raw maxima candidates (+ -> - sign change)

// Integer square root (bit-by-bit, no division): std of the filter windows.
static uint32_t isqrt64(uint64_t value) {
    uint64_t result = 0;
    uint64_t bit = 1ULL << 62;
    while (bit > value) bit >>= 2;
    while (bit != 0) {
        if (value >= result + bit) {
            value -= result + bit;
            result = (result >> 1) + bit;
        } else {
            result >>= 1;
        }
        bit >>= 2;
    }
    return (uint32_t)result;
}

// Statistical filter of tfg_blanca's peak.c: keep the candidates that stand
// at least th1/100 standard deviations above the mean of their +/- IOT_PEAK_W1
// window. Filters in place; returns the number of kept candidates.
static uint32_t statistical_filter(const int32_t *values, uint32_t n,
                                   uint16_t *cand, uint32_t cand_count,
                                   uint32_t th1) {
    uint32_t kept = 0;
    for (uint32_t c = 0; c < cand_count; ++c) {
        uint32_t index = cand[c];
        uint32_t lo = index > IOT_PEAK_W1 ? index - IOT_PEAK_W1 : 0;
        uint32_t hi = index + IOT_PEAK_W1 < n ? index + IOT_PEAK_W1 : n - 1;
        uint32_t count = hi + 1 - lo;
        int64_t sum = 0, sum_sq = 0;
        for (uint32_t i = lo; i <= hi; ++i) {
            sum += values[i];
            sum_sq += (int64_t)values[i] * values[i];
        }
        int64_t mean = sdiv64_32(sum, (int32_t)count);
        int64_t variance = udiv64_32((uint64_t)sum_sq, count, 0) - mean * mean;
        int64_t deviation = values[index] - mean;
        // deviation >= th1/100 * std, compared without any division:
        // 100 * deviation >= th1 * std.
        if (deviation * 100 >= (int64_t)th1 * (int64_t)isqrt64((uint64_t)variance)) {
            cand[kept++] = index;
        }
    }
    return kept;
}

// Binary prominence filter of tfg_blanca's peak.c: a kept maximum survives
// only if the nearest raw minimum on at least one side (found by scanning
// the unfiltered derivative signs for a - -> + change, within IOT_PEAK_AMP
// samples) lies more than th2 nS below it. Filters the maxima list in place.
static uint32_t prominence_filter(const int32_t *phasic, const int8_t *sign,
                                  uint32_t n, uint16_t *maxima,
                                  uint32_t max_count, uint32_t th2) {
    uint32_t kept = 0;
    for (uint32_t c = 0; c < max_count; ++c) {
        uint32_t index = maxima[c];
        bool found_prev = false, found_next = false;
        int32_t prev_min = 0, next_min = 0;
        // Nearest previous minimum: m >= 1 so the sign change test can read
        // sign[m - 1], exactly like the reference (a minimum at sample 0 is
        // out of reach there too).
        for (int32_t m = (int32_t)index - 1; m >= 1 && index - (uint32_t)m <= IOT_PEAK_AMP; --m) {
            if (sign[m - 1] < 0 && sign[m] > 0) {
                prev_min = phasic[m];
                found_prev = true;
                break;
            }
        }
        for (uint32_t m = index + 1; m < n && m - index <= IOT_PEAK_AMP; ++m) {
            if (sign[m - 1] < 0 && sign[m] > 0) {
                next_min = phasic[m];
                found_next = true;
                break;
            }
        }
        if ((found_prev && (int64_t)phasic[index] - prev_min > th2) ||
            (found_next && (int64_t)phasic[index] - next_min > th2)) {
            maxima[kept++] = index;
        }
    }
    return kept;
}

void iot_extract_features(uint16_t *conductance_nS, uint32_t samples) {
    (void)conductance_nS; // the decomposition output is read instead
    iot_features.status = samples < 4 ? IOT_STATUS_TOO_SHORT :
        samples > DC_N ? IOT_STATUS_CAPACITY : IOT_STATUS_INVALID;
    iot_features.peak_rate_millihz = 0;
    iot_features.peak_amplitude_ns = 0;
    iot_features.tonic_slope_cns = 0;

    uint32_t n = iot_decomposition_samples();
    if (n < 4 || n != samples) return; // skipped or stale decomposition
    iot_features.status = IOT_STATUS_VALID;
    const int32_t *phasic = iot_decomposition_phasic();
    const uint16_t *tonic = iot_decomposition_tonic();

    // First difference and its carried sign (peak.c first_derivate1): the
    // derivative at i is phasic[i + 1] - phasic[i], so a sign-change
    // candidate index is the true local extremum. The reference reads past
    // the array for the last entry; here the last derivative repeats the
    // previous one (it only feeds the carried sign). The fs factor of the
    // reference derivative is dropped: the detector only uses its sign.
    for (uint32_t i = 0; i + 1 < n; ++i) {
        deriv[i] = phasic[i + 1] - phasic[i];
    }
    deriv[n - 1] = deriv[n - 2];
    deriv_sign[0] = deriv[0] > 0 ? 1 : deriv[0] < 0 ? -1 : 0;
    for (uint32_t i = 1; i < n; ++i) {
        deriv_sign[i] = deriv[i] > 0 ? 1 : deriv[i] < 0 ? -1 : 0;
        if (deriv_sign[i] == 0) deriv_sign[i] = deriv_sign[i - 1];
    }
    uint32_t cand_max_count = 0;
    for (uint32_t i = 1; i + 1 < n; ++i) {
        if (deriv_sign[i - 1] > 0 && deriv_sign[i] < 0) cand_max[cand_max_count++] = i;
    }

    // Statistical filter of peak.c on the raw candidates; the surviving
    // peaks then go through the prominence filter, which searches the
    // unfiltered signs for the neighbouring minima. (The reference also
    // filters and reports the minima; those outputs are not used here.)
    uint32_t peak_count = statistical_filter(phasic, n, cand_max,
                                             cand_max_count, active_th1);
    peak_count = prominence_filter(phasic, deriv_sign, n, cand_max,
                                   peak_count, active_th2);

    if (peak_count != 0) {
        // Phasic lies within ±65535 nS (tonic is clamped to the signal's
        // uint16 range), so the running sum fits int32 and the mean is a
        // plain 32-bit division.
        int32_t amplitude_sum = 0;
        for (uint32_t c = 0; c < peak_count; ++c) {
            amplitude_sum += phasic[cand_max[c]];
        }
        iot_features.peak_amplitude_ns = amplitude_sum / (int32_t)peak_count;
        uint64_t rate = udiv64_32((uint64_t)peak_count * IOT_FS_HZ * 1000U, n, 0);
        if (rate > UINT32_MAX) {
            iot_features.status = IOT_STATUS_INVALID;
            return;
        }
        iot_features.peak_rate_millihz = (uint32_t)rate;
    }

    // Mean of the sample-to-sample tonic differences, divided by the
    // sampling period (multiplied by IOT_FS_HZ) to express it per second.
    // The running sum equals tonic[n-1] - tonic[0] (it telescopes), so it
    // stays within ±65535 and, scaled by fs x 100, within int32.
    int32_t delta_sum = 0;
    for (uint32_t i = 1; i < n; ++i) {
        delta_sum += (int32_t)tonic[i] - (int32_t)tonic[i - 1];
    }
    int64_t slope = sdiv64_32((int64_t)delta_sum * IOT_FS_HZ * 100, n - 1);
    if (slope < INT32_MIN || slope > INT32_MAX) {
        iot_features.status = IOT_STATUS_INVALID;
        return;
    }
    iot_features.tonic_slope_cns = (int32_t)slope;
}

#endif // IOT_PROCESSING_LEVEL >= 2

#endif // IOT_PROCESSING_LEVEL >= 1
