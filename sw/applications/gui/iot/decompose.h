// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0

#ifndef DECOMPOSE_H_
#define DECOMPOSE_H_

#include <stdint.h>
#include "iot_config.h"

// Tonic/phasic decomposition of the conductance stream (nS): the tonic is an
// exponential moving mean (simple exponential smoothing, optionally with
// different rise/fall windows), the phasic is conductance - tonic. When a D
// packet is sent, the phasic peaks are detected as well.
#if IOT_PROCESSING_LEVEL >= 1

// Run one batch of conductance samples through the smoother (and the peak
// detector). The state carries over from the previous batch, so the tonic is
// continuous across batches. samples == 0 marks an invalid batch: nothing is
// processed and the next valid batch restarts the tonic from its first
// sample (and the peak detector from scratch).
void iot_decompose(const uint16_t *conductance_nS, uint32_t samples);

// Commit new smoothing windows (2^shift samples, clamped to 0..15). Applied
// at DMA boundaries; the filter state is kept, so the tonic just starts
// moving at the new rate.
void iot_decompose_set_shifts(uint32_t shift_up, uint32_t shift_down);
uint32_t iot_decompose_shift_up(void);
uint32_t iot_decompose_shift_down(void);

// Peak threshold delta in nS (>= 1; 0 is raised to 1). Only used when the
// peaks are detected (IOT_STORE_TONIC), but always kept so the setting and
// its announcement are the same in every build.
void iot_decompose_set_peak_delta(uint32_t delta_ns);
uint32_t iot_decompose_peak_delta(void);

// Samples processed by the last call (0 when it was skipped).
uint32_t iot_decomposition_samples(void);

// Tonic at the end of the last processed batch, in nS.
uint16_t iot_decomposition_tonic_end(void);

#if IOT_STORE_TONIC
// Per-sample tonic of the last batch (iot_decomposition_samples() entries).
// Phasic = conductance - tonic.
const uint16_t *iot_decomposition_tonic(void);

// Phasic peaks confirmed in the last batch: a peak counts when the phasic
// rises delta above the preceding valley and then falls delta below the
// peak. For each, the sample index of its maximum relative to the batch
// start (0 = first sample of this batch); negative when the maximum lies in
// an earlier batch (the confirming fall can arrive in the next batch). A
// confirmation needs a rise and a fall, so n samples confirm at most n/2 + 1.
#define IOT_MAX_PEAKS_PER_BATCH (IOT_PROCESSING_MAX_SAMPLES / 2 + 1)
uint32_t iot_decomposition_peak_count(void);
const int32_t *iot_decomposition_peak_indices(void);
#endif

#endif

#endif // DECOMPOSE_H_
