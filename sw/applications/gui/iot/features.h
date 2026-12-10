// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0

#ifndef FEATURES_H_
#define FEATURES_H_

#include <stdbool.h>
#include <stdint.h>
#include "iot_config.h"

// Run-time processing settings (from level 1 on) and, from level 2 on, the
// per-window features.
#if IOT_PROCESSING_LEVEL >= 1

// Run-time processing configuration (JTAG-writable requested symbols,
// applied by iot_update_settings at the DMA boundary, never
// mid-transaction). Every symbol exists at every level so a JTAG write never
// fails; a value the build does not use (history N below level 2, the peak
// threshold without a D packet) is still committed and announced.
extern volatile uint32_t iot_requested_ses_shift_up;   // tonic window 2^n, rising
extern volatile uint32_t iot_requested_ses_shift_down; // tonic window 2^n, falling
extern volatile uint32_t iot_requested_peak_delta_ns;  // peak hysteresis, nS
extern volatile uint32_t iot_requested_history_n;      // feature history, windows

// True when a requested parameter differs from the active one (the
// DMA transaction must be drained before it takes effect).
bool iot_feature_settings_pending(void);

// Commit the requested parameters at a DMA boundary (called at every DMA
// reload, i.e. after any settings change). Restarts the feature history and
// flags the one-shot X identifier packet when anything changed.
void iot_feature_settings_apply(void);

// Returns and clears the "send the X identifier packet" flag.
bool iot_feature_config_take(void);

// Active feature history N (windows), for the X packet.
uint32_t iot_feature_history_n(void);

#if IOT_PROCESSING_LEVEL >= 2

// Per-window features. Each ratio is this window's value divided by the mean
// of the previous N windows' values, in thousandths (1000 = unchanged):
//     ratio = 1000 * (k * current + 1) / (sum of the previous k + 1)
// with k = min(N, windows seen so far); the +1 keeps a flat history (0/0)
// at 1000 instead of failing. The first window after a restart reports 1000.
typedef struct {
    uint32_t status;            // IOT_STATUS_*; nonzero results have no values
    uint32_t tonic_ratio_milli; // tonic level vs the previous N windows
    uint32_t coast_ratio_milli; // coastline vs the previous N windows
    uint32_t tonic_ns;          // tonic at the end of the window, nS
    uint32_t coast_ns;          // coastline: sum of |g[i] - g[i-1]| over the window, nS
} iot_features_t;

extern iot_features_t iot_features;

// Compute the window's features from its conductance (and the tonic the
// decomposition left at its end). samples == 0 marks an invalid window: the
// status is INVALID, nothing enters the history, and the coastline restarts.
void iot_extract_features(const uint16_t *conductance_nS, uint32_t samples);

#endif // IOT_PROCESSING_LEVEL >= 2

#endif // IOT_PROCESSING_LEVEL >= 1

#endif // FEATURES_H_
