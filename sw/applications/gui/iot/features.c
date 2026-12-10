// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
//
// Run-time processing settings (level >= 1) and the per-window features
// (level >= 2):
//
//   - tonic: the decomposition's tonic at the end of the window (nS).
//   - coastline: the length of the conductance trace over the window, the
//     sum of |g[i] - g[i-1]| (nS). It grows with phasic activity (more and
//     larger responses) without detecting peaks or using any threshold. The
//     tonic moves too slowly to contribute, so the raw conductance is used.
//   - ratios: each feature divided by the mean of its values in the previous
//     N windows, so the classifier sees changes relative to the subject's
//     recent state instead of absolute levels that depend on the person, the
//     electrodes and the decomposition settings.
//
// The history restarts at every settings change (batch size, current,
// processing parameters): windows of a different length or processing would
// not be comparable. An invalid window is skipped: it does not enter the
// history and the coastline restarts after it.

#include "iot_config.h"

#if IOT_PROCESSING_LEVEL >= 1

#include <stdbool.h>
#include <stdint.h>

#include "decompose.h"
#include "features.h"
#include "div64.h"

volatile uint32_t iot_requested_ses_shift_up = IOT_SES_SHIFT_UP;
volatile uint32_t iot_requested_ses_shift_down = IOT_SES_SHIFT_DOWN;
volatile uint32_t iot_requested_peak_delta_ns = IOT_PEAK_DELTA_NS;
volatile uint32_t iot_requested_history_n = IOT_FEATURE_HISTORY;

static bool report_pending = true; // announce startup and applied changes
static uint32_t history_n = IOT_FEATURE_HISTORY;

uint32_t iot_feature_history_n(void) {
    return history_n;
}

bool iot_feature_settings_pending(void) {
    return iot_requested_ses_shift_up != iot_decompose_shift_up() ||
           iot_requested_ses_shift_down != iot_decompose_shift_down() ||
           iot_requested_peak_delta_ns != iot_decompose_peak_delta() ||
           iot_requested_history_n != history_n;
}

#if IOT_PROCESSING_LEVEL >= 2
static void restart_history(void);
#endif

void iot_feature_settings_apply(void) {
    bool changed = iot_feature_settings_pending();
    iot_decompose_set_shifts(iot_requested_ses_shift_up, iot_requested_ses_shift_down);
    iot_decompose_set_peak_delta(iot_requested_peak_delta_ns);
    uint32_t n = iot_requested_history_n;
    history_n = n < 1 ? 1 : n > IOT_FEATURE_HISTORY_MAX ? IOT_FEATURE_HISTORY_MAX : n;
    // Commit the clamped values so the pending check settles.
    iot_requested_ses_shift_up = iot_decompose_shift_up();
    iot_requested_ses_shift_down = iot_decompose_shift_down();
    iot_requested_peak_delta_ns = iot_decompose_peak_delta();
    iot_requested_history_n = history_n;
#if IOT_PROCESSING_LEVEL >= 2
    restart_history(); // every DMA reload follows a settings change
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

// Previous windows' values (a ring; only the sum matters, not the order).
static uint32_t tonic_history[IOT_FEATURE_HISTORY_MAX];
static uint32_t coast_history[IOT_FEATURE_HISTORY_MAX];
static uint32_t history_count; // valid entries, <= history_n
static uint32_t history_next;  // slot the next window overwrites
// Last sample of the previous window, so the coastline is continuous.
static bool have_previous;
static uint16_t previous_sample;

static void restart_history(void) {
    history_count = 0;
    history_next = 0;
    have_previous = false;
}

// 1000 * (k * current + 1) / (sum + 1), saturated to uint32. The sum of at
// most 8 coastlines of 300 samples stays below 2^28, so it fits the 32-bit
// divisor; the numerator needs 64 bits.
static uint32_t ratio_milli(uint32_t current, const uint32_t *history) {
    if (history_count == 0) return 1000;
    uint32_t sum = 0;
    for (uint32_t i = 0; i < history_count; ++i) sum += history[i];
    uint64_t ratio = udiv64_32(1000ULL * ((uint64_t)history_count * current + 1), sum + 1, 0);
    return ratio > UINT32_MAX ? UINT32_MAX : (uint32_t)ratio;
}

void iot_extract_features(const uint16_t *conductance_nS, uint32_t samples) {
    if (samples == 0) {
        iot_features = (iot_features_t){ .status = IOT_STATUS_INVALID };
        have_previous = false; // do not measure across the gap
        return;
    }
    uint32_t coast = 0;
    uint16_t previous = have_previous ? previous_sample : conductance_nS[0];
    for (uint32_t i = 0; i < samples; ++i) {
        uint16_t sample = conductance_nS[i];
        coast += sample > previous ? sample - previous : previous - sample;
        previous = sample;
    }
    previous_sample = previous;
    have_previous = true;
    uint32_t tonic = iot_decomposition_tonic_end();

    iot_features.status = IOT_STATUS_VALID;
    iot_features.tonic_ns = tonic;
    iot_features.coast_ns = coast;
    iot_features.tonic_ratio_milli = ratio_milli(tonic, tonic_history);
    iot_features.coast_ratio_milli = ratio_milli(coast, coast_history);

    // This window becomes part of the history of the next ones.
    tonic_history[history_next] = tonic;
    coast_history[history_next] = coast;
    history_next = (history_next + 1) % history_n;
    if (history_count < history_n) ++history_count;
}

#endif // IOT_PROCESSING_LEVEL >= 2

#endif // IOT_PROCESSING_LEVEL >= 1
