// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0

#ifndef DECOMPOSE_H_
#define DECOMPOSE_H_

#include <stdint.h>
#include "iot_config.h"

// Tonic/phasic decomposition of one conductance batch (nS): fixed-point port
// of the smoothness-prior solvers of Blanca's tfg_blanca (cvxEDA-style
// (I + lambda^2 D2^T D2) tonic estimate; phasic = conductance - tonic).
#if IOT_PROCESSING_LEVEL >= 1

// Split one batch into tonic/phasic. Batches larger than
// IOT_DECOMP_MAX_SAMPLES or shorter than 4 samples are skipped (the
// component pointers then refer to the previous decomposition, and
// iot_decomposition_samples() returns 0 so callers can tell).
void iot_decompose(uint16_t *conductance_nS, uint32_t samples);

// Commit a new decomposition weight (JTAG-applied between DMA
// transactions); invalidates the cached factorization.
void iot_decompose_set_lambda(uint32_t lambda);

// Currently active decomposition weight (startup default IOT_LAMBDA until a
// requested change is applied at a DMA boundary).
uint32_t iot_decompose_lambda(void);

// Components of the last decomposition, valid for
// iot_decomposition_samples() entries. Tonic in nS, phasic signed nS
// (conductance - tonic).
const uint16_t *iot_decomposition_tonic(void);
const int32_t *iot_decomposition_phasic(void);
uint32_t iot_decomposition_samples(void);

#endif

#endif // DECOMPOSE_H_
