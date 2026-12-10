// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0

#ifndef TRANSMIT_H_
#define TRANSMIT_H_

#include <stdint.h>
#include "iot_config.h"

// Metadata followed by the selected stage and optional immediate predecessor.
// All payloads share the current capture identity. See sw/gui/PROTOCOL.md.
void iot_transmit_selected(const uint16_t *conductance_nS);

// Batch packet: batch parameters (mode, current code, fs in Hz, samples
// per batch). Sent before every data batch.
void iot_transmit_info(void);

// One line per report buffer: "S,<g0_nS>,<g1_nS>,...". GPIO 0 is raised
// before the first byte and dropped after the last one.
void iot_transmit_batch(const uint16_t *conductance_nS);

#if IOT_PROCESSING_LEVEL >= 1
// One-shot processing identifier:
// "X,@3,<level>,<shift_up>,<shift_down>,<peak_delta_nS>,<history_n>", sent at
// startup and before the next data packet after any run-time parameter was
// applied at a DMA boundary. Same GPIO 0 framing as the other packets.
void iot_transmit_feature_info(void);
#endif

#if IOT_STORE_TONIC
// Per-batch decomposition: "D,@2,<id>,<end_ms>,<fs>,<cur>,<count>" followed
// by count interleaved "<tonic_nS>,<phasic_nS>" values (count is twice the
// decomposed sample count; phasic = conductance - tonic, signed), then
// "<peak_count>" and that many signed peak indices (sample index of each
// peak's maximum relative to the batch start). Same capture header and
// GPIO 0 framing as the S batch packet.
void iot_transmit_decomposition(const uint16_t *conductance_nS);
#endif

#if IOT_PROCESSING_LEVEL >= 2
// Per-batch F,@4: capture header, sample count, status, value count, then
// for valid batches <tonic_ratio>,<coast_ratio>,<tonic_nS>,<coast_nS> (ratios
// to the mean of the previous N windows, in thousandths). Invalid results
// have zero values.
void iot_transmit_features(void);
#endif // IOT_PROCESSING_LEVEL >= 2

#if IOT_PROCESSING_LEVEL >= 3
// Per-batch I,@5: the F,@4 header (capture identity, sample count, status,
// value count), then for valid batches the class: 0 = not stress,
// 1 = stress. Invalid results have zero values.
void iot_transmit_inference(void);
// M,@6: same header, one signed geometric distance in thousandths of a
// raw feature-ratio unit (positive = stress side).
void iot_transmit_distance(void);
#endif // IOT_PROCESSING_LEVEL >= 3

#endif // TRANSMIT_H_
