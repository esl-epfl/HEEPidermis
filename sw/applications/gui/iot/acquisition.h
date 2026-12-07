// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
//
// Circular-DMA acquisition of the VCO differential counter in hardware
// P-N mode. Only DMA channel 0 receives the VCO refresh trigger
// (cheep_top.sv: ext_dma_slot_rx[0]), so double buffering is done with a
// single circular transaction of two 32-bit-word halves: the window
// interrupt fires every half buffer and the CPU converts the completed
// half in place (compacting it to packed uint16_t conductance) while the
// DMA keeps filling the other one.

#ifndef ACQUISITION_H_
#define ACQUISITION_H_

#include <stdbool.h>
#include <stdint.h>
#include "iot_config.h"

// Configure the VCO, seed the P reference and launch the circular DMA.
// Returns false (with an [i] message) if the setup failed.
bool iot_acquire_start(void);

// Sleep until the DMA has filled the next half buffer. Returns a pointer
// to the completed half (raw 32-bit differential counts, compacted in place
// by iot_convert) and stores the batch P reference frequency in *p_hz.
// Returns NULL when a settings change has drained the DMA and no half is
// pending: the caller must then call iot_update_settings. This bail-out is
// required because the final window interrupt of a drained transaction
// coincides with the transaction-done interrupt, which swallows it
// (see the DMA driver's interrupt-collision note).
uint32_t *iot_acquire(uint32_t *p_hz);
extern volatile uint32_t iot_requested_samples; // GUI writes via JTAG.
extern volatile uint32_t iot_requested_current_na; // GUI writes via JTAG.
extern uint32_t iot_batch_samples; // Active size; changes only at a DMA boundary.
extern uint32_t iot_current_na; // Active injected current in nA; constant within a batch.
extern uint32_t iot_batch_id; // DMA-completion sequence, persists across size changes.
extern uint64_t iot_batch_end_cycles; // Timer at completion, before conversion/UART.
extern uint32_t iot_batch_status; // IOT_STATUS_*; invalid batches have no payload values.
void iot_update_settings(void); // Call after transmitting each batch.

// Diagnostics for the batch-size-dependent conductance investigation, updated
// at each completed batch: chained coarse counter deltas over the whole batch
// for both VCO channels and the frequencies derived from them. The conversion
// itself uses the double-tap P reference (two latched reads one refresh
// apart), so iot_diag_p_hz is reported for comparison but no longer feeds
// iot_convert. The C packet carries them so a capture at several batch sizes
// shows whether the chained reference or the per-sample path carries the
// batch-size dependence.
extern uint32_t iot_diag_p_cycles;
extern uint32_t iot_diag_n_cycles;
extern uint32_t iot_diag_p_hz;
extern uint32_t iot_diag_n_hz;

// Convert one batch in place from 32-bit differential counts to packed
// uint16_t conductance in nS, using the stored VCO transfer-function LUT and
// the batch P reference. Returns the compacted batch for downstream use.
uint16_t *iot_convert(uint32_t *batch, uint32_t p_hz);

#endif // ACQUISITION_H_
