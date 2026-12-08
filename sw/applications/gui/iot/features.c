// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
//
// Run-time processing settings (level >= 1) and the per-batch features
// (level >= 2), computed while the samples stream through the decomposition:
//
//   - phasic peaks: a valley/peak tracker with hysteresis delta (nS). While
//     looking for a valley it follows the minimum; once the phasic rises
//     delta above it, it follows the maximum; once the phasic falls delta
//     below that maximum, the peak is confirmed and its valley-to-peak rise
//     is added up. One threshold, no arrays, no division.
//   - peak_count and amplitude_sum_ns: the confirmed peaks of the batch and
//     the sum of their rises (the receiver divides for the mean).
//   - tonic_delta_ns: tonic at the end of the batch minus tonic at the end of
//     the previous one (a slope proxy; the receiver divides by the duration).
//
// The tracker state carries over between batches, so a peak that straddles a
// batch boundary is counted once, in the batch where its fall confirms it.
// An invalid batch restarts the tracker.

#include "iot_config.h"

#if IOT_PROCESSING_LEVEL >= 1

#include <stdbool.h>
#include <stdint.h>

#include "decompose.h"
#include "features.h"

volatile uint32_t iot_requested_ses_shift_up = IOT_SES_SHIFT_UP;
volatile uint32_t iot_requested_ses_shift_down = IOT_SES_SHIFT_DOWN;
volatile uint32_t iot_requested_peak_delta_ns = IOT_PEAK_DELTA_NS;

static bool report_pending = true; // announce startup and applied changes
static uint32_t active_delta = IOT_PEAK_DELTA_NS; // only read at level 2

bool iot_feature_settings_pending(void) {
    if (iot_requested_ses_shift_up != iot_decompose_shift_up() ||
        iot_requested_ses_shift_down != iot_decompose_shift_down()) return true;
#if IOT_PROCESSING_LEVEL >= 2
    if (iot_requested_peak_delta_ns != active_delta) return true;
#endif
    return false;
}

void iot_feature_settings_apply(void) {
    bool changed = false;
    if (iot_requested_ses_shift_up != iot_decompose_shift_up() ||
        iot_requested_ses_shift_down != iot_decompose_shift_down()) {
        iot_decompose_set_shifts(iot_requested_ses_shift_up, iot_requested_ses_shift_down);
        // Commit the clamped values so the pending check settles.
        iot_requested_ses_shift_up = iot_decompose_shift_up();
        iot_requested_ses_shift_down = iot_decompose_shift_down();
        changed = true;
    }
#if IOT_PROCESSING_LEVEL >= 2
    if (iot_requested_peak_delta_ns != active_delta) {
        if (iot_requested_peak_delta_ns < 1) iot_requested_peak_delta_ns = 1;
        active_delta = iot_requested_peak_delta_ns;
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

uint32_t iot_feature_peak_delta(void) {
    return active_delta;
}

// Detector state (survives batch boundaries).
static bool tracking;     // false until the first sample after a restart
static bool rising;       // following a maximum (true) or a valley (false)
static int32_t valley_ns, peak_ns;
// Accumulators of the current batch.
static uint32_t peak_count, amplitude_sum_ns;

void iot_feature_sample(int32_t phasic_ns) {
    if (!tracking) {
        valley_ns = phasic_ns;
        rising = false;
        tracking = true;
        return;
    }
    int32_t delta = (int32_t)active_delta;
    if (!rising) {
        if (phasic_ns < valley_ns) {
            valley_ns = phasic_ns;
        } else if (phasic_ns - valley_ns >= delta) {
            rising = true;
            peak_ns = phasic_ns;
        }
    } else if (phasic_ns > peak_ns) {
        peak_ns = phasic_ns;
    } else if (peak_ns - phasic_ns >= delta) {
        // Confirmed: the signal fell delta below the peak.
        ++peak_count;
        amplitude_sum_ns += (uint32_t)(peak_ns - valley_ns);
        rising = false;
        valley_ns = phasic_ns;
    }
}

void iot_extract_features(uint32_t samples) {
    if (samples == 0) {
        iot_features.status = IOT_STATUS_INVALID;
        iot_features.peak_count = 0;
        iot_features.amplitude_sum_ns = 0;
        iot_features.tonic_delta_ns = 0;
        tracking = false; // restart after the gap
    } else {
        iot_features.status = IOT_STATUS_VALID;
        iot_features.peak_count = peak_count;
        iot_features.amplitude_sum_ns = amplitude_sum_ns;
        iot_features.tonic_delta_ns = (int32_t)iot_decomposition_tonic_after()
                                      - (int32_t)iot_decomposition_tonic_before();
    }
    peak_count = 0;
    amplitude_sum_ns = 0;
}

#endif // IOT_PROCESSING_LEVEL >= 2

#endif // IOT_PROCESSING_LEVEL >= 1
