// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
//
// Placeholder for the feature-extraction stage. When
// IOT_PROCESSING_LEVEL < 1 this file compiles to an empty translation unit.

#include "iot_config.h"

#if IOT_PROCESSING_LEVEL >= 1

#include <stdint.h>
#include "features.h"

void iot_extract_features(uint16_t *conductance_nS, uint32_t samples) {
    (void)conductance_nS;
    (void)samples;
    // TODO: extract features from the (decomposed) conductance batch.
}

#endif // IOT_PROCESSING_LEVEL >= 1
