// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0

#ifndef DECOMPOSE_H_
#define DECOMPOSE_H_

#include <stdint.h>
#include "iot_config.h"

// Tonic/phasic decomposition of the conductance stream (nS): the tonic is an
// exponential moving mean (simple exponential smoothing, optionally with
// different rise/fall windows), the phasic is conductance - tonic.
#if IOT_PROCESSING_LEVEL >= 1

// Run one batch of conductance samples through the smoother. The filter
// state carries over from the previous batch, so the tonic is continuous
// across batches. samples == 0 marks an invalid batch: nothing is processed
// and the next valid batch restarts the tonic from its first sample. At
// level 2 every sample's phasic value is passed on to the peak detector
// (features.h).
void iot_decompose(const uint16_t *conductance_nS, uint32_t samples);

// Commit new smoothing windows (2^shift samples, clamped to 0..15). Applied
// at DMA boundaries; the filter state is kept, so the tonic just starts
// moving at the new rate.
void iot_decompose_set_shifts(uint32_t shift_up, uint32_t shift_down);
uint32_t iot_decompose_shift_up(void);
uint32_t iot_decompose_shift_down(void);

// Samples processed by the last call (0 when it was skipped).
uint32_t iot_decomposition_samples(void);

// Tonic just before and at the end of the last processed batch, in nS
// (before = previous batch end, or the restart value after a gap). Their
// difference is the tonic change over the batch.
uint16_t iot_decomposition_tonic_before(void);
uint16_t iot_decomposition_tonic_after(void);

#if IOT_STORE_TONIC
// Per-sample tonic of the last batch (iot_decomposition_samples() entries),
// only kept when a D packet is sent. Phasic = conductance - tonic.
const uint16_t *iot_decomposition_tonic(void);
#endif

#endif

#endif // DECOMPOSE_H_
