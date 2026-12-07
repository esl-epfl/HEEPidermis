// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0

#ifndef FEATURES_H_
#define FEATURES_H_

#include <stdbool.h>
#include <stdint.h>
#include "iot_config.h"

// Feature extraction over one decomposed conductance batch (nS). The
// run-time settings (requested lambda / peak thresholds, applied by
// iot_update_settings at the DMA boundary) exist from level 1 on — the
// decomposition weight matters already at the decomposition-only level —
// while the feature extraction itself compiles in from level 2.
#if IOT_PROCESSING_LEVEL >= 1

// Run-time processing configuration (JTAG-writable requested symbols,
// applied by iot_update_settings at the DMA boundary, never
// mid-transaction). The threshold symbols always exist so a JTAG write
// never fails; their values only take effect from level 2 on.
extern volatile uint32_t iot_requested_lambda;    // decomposition weight
extern volatile uint32_t iot_requested_peak_th1;  // statistical threshold,
                                                  // hundredths of a sigma
extern volatile uint32_t iot_requested_peak_th2;  // prominence threshold, nS

// True when a requested parameter differs from the active one (the
// DMA transaction must be drained before it takes effect).
bool iot_feature_settings_pending(void);

// Commit the requested parameters at a DMA boundary; flags the one-shot X
// identifier packet when anything changed.
void iot_feature_settings_apply(void);

// Returns and clears the "send the X identifier packet" flag.
bool iot_feature_config_take(void);

#if IOT_PROCESSING_LEVEL >= 2

// The three per-batch features, computed by iot_extract_features from the
// decomposition output (decompose.h) and sent in the F packet.
typedef struct {
    uint32_t status;           // IOT_STATUS_*; nonzero results have no values
    uint32_t peak_rate_millihz; // detected phasic peaks per second x 1000
    int32_t peak_amplitude_ns;  // mean phasic height at the detected peaks
    int32_t tonic_slope_cns;    // mean tonic delta per sampling period, in
                                // 0.01 nS/s (signed)
} iot_features_t;

extern iot_features_t iot_features;

// Run the phasic peak detector and the tonic slope on the last
// decomposition. Marks skipped/mismatched batches invalid; numeric storage
// is cleared but must not be transmitted as a valid zero-feature result.
void iot_extract_features(uint16_t *conductance_nS, uint32_t samples);

// Active peak thresholds, for the X packet.
uint32_t iot_feature_th1(void);
uint32_t iot_feature_th2(void);

#endif // IOT_PROCESSING_LEVEL >= 2

#endif // IOT_PROCESSING_LEVEL >= 1

#endif // FEATURES_H_
