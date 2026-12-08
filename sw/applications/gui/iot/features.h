// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0

#ifndef FEATURES_H_
#define FEATURES_H_

#include <stdbool.h>
#include <stdint.h>
#include "iot_config.h"

// Run-time processing settings (from level 1 on) and, from level 2 on, the
// per-batch features computed from the decomposition.
#if IOT_PROCESSING_LEVEL >= 1

// Run-time processing configuration (JTAG-writable requested symbols,
// applied by iot_update_settings at the DMA boundary, never
// mid-transaction). The peak threshold symbol always exists so a JTAG write
// never fails; it only takes effect from level 2 on.
extern volatile uint32_t iot_requested_ses_shift_up;   // tonic window 2^n, rising
extern volatile uint32_t iot_requested_ses_shift_down; // tonic window 2^n, falling
extern volatile uint32_t iot_requested_peak_delta_ns;  // peak hysteresis, nS

// True when a requested parameter differs from the active one (the
// DMA transaction must be drained before it takes effect).
bool iot_feature_settings_pending(void);

// Commit the requested parameters at a DMA boundary; flags the one-shot X
// identifier packet when anything changed.
void iot_feature_settings_apply(void);

// Returns and clears the "send the X identifier packet" flag.
bool iot_feature_config_take(void);

#if IOT_PROCESSING_LEVEL >= 2

// Per-batch features, sent as raw sums in the F packet; the receiver divides
// (mean amplitude = amplitude_sum / peak_count, rate = peak_count * fs / n,
// slope = tonic_delta * fs / n), so the device needs no division.
typedef struct {
    uint32_t status;           // IOT_STATUS_*; nonzero results have no values
    uint32_t peak_count;       // phasic peaks confirmed in this batch
    uint32_t amplitude_sum_ns; // sum of their valley-to-peak rises, nS
    int32_t tonic_delta_ns;    // tonic change over the batch, nS (signed)
} iot_features_t;

extern iot_features_t iot_features;

// Peak markers: for each peak counted in the batch, the sample index of its
// maximum relative to the batch start (0 = first sample of this batch). It
// is negative when the maximum lies in an earlier batch (the fall that
// confirms a peak can arrive in the next batch). A confirmation needs a rise
// and a fall, so a batch of n samples confirms at most n/2 + 1 peaks.
#define IOT_MAX_PEAKS_PER_BATCH (IOT_PROCESSING_MAX_SAMPLES / 2 + 1)

// Indices of the last closed batch, iot_features.peak_count entries.
const int32_t *iot_feature_peak_indices(void);

// Feed one phasic sample (nS) to the peak detector; called by
// iot_decompose for every sample of a valid batch.
void iot_feature_sample(int32_t phasic_ns);

// Close the batch: publish its counts and tonic change in iot_features and
// start the next batch from zero. samples == 0 marks an invalid batch: the
// status is INVALID and the detector restarts with the next valid sample.
void iot_extract_features(uint32_t samples);

// Active peak threshold, for the X packet.
uint32_t iot_feature_peak_delta(void);

#endif // IOT_PROCESSING_LEVEL >= 2

#endif // IOT_PROCESSING_LEVEL >= 1

#endif // FEATURES_H_
