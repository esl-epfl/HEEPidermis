// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
//
// Placeholder for the tonic/phasic decomposition stage. When
// IOT_PROCESSING_LEVEL < 1 this file compiles to an empty translation unit.

#include "iot_config.h"

#if IOT_PROCESSING_LEVEL >= 1

#include <stdint.h>
#include "decompose.h"

void iot_decompose(uint16_t *conductance_nS, uint32_t samples) {
    (void)conductance_nS;
    (void)samples;
    // TODO: split each batch into tonic and phasic components.
}

#endif // IOT_PROCESSING_LEVEL >= 1
