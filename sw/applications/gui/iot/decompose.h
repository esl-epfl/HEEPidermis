// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0

#ifndef DECOMPOSE_H_
#define DECOMPOSE_H_

#include <stdint.h>
#include "iot_config.h"

// Placeholder for tonic/phasic decomposition of one conductance batch (nS).
#if IOT_PROCESSING_LEVEL >= 1
void iot_decompose(uint16_t *conductance_nS, uint32_t samples);
#endif

#endif // DECOMPOSE_H_
