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
// "X,@2,<level>,<shift_up>,<shift_down>[,<peak_delta_nS>]" (the threshold
// from level 2 on), sent at startup and before the next data packet after
// any run-time parameter was applied at a DMA boundary. Same GPIO 0 framing
// as the other packets.
void iot_transmit_feature_info(void);
#endif

#if IOT_STORE_TONIC
// Per-batch decomposition: "D,@1,<id>,<end_ms>,<fs>,<cur>,<count>" followed
// by count interleaved "<tonic_nS>,<phasic_nS>" values (count is twice the
// decomposed sample count; phasic = conductance - tonic, signed). Same @1
// header and GPIO 0 framing as the S batch packet.
void iot_transmit_decomposition(const uint16_t *conductance_nS);
#endif

#if IOT_PROCESSING_LEVEL >= 2
// Per-batch F,@3: capture header, sample count, status, value count, then
// for valid batches <peak_count>,<amplitude_sum_nS>,<tonic_delta_nS> followed
// by peak_count signed peak indices (sample index of each peak's maximum
// relative to the batch start). value_count = 3 + peak_count. Invalid results
// have zero values; the tonic delta and the indices are signed.
void iot_transmit_features(void);
#endif // IOT_PROCESSING_LEVEL >= 2

#endif // TRANSMIT_H_
