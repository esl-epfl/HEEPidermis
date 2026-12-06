// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0

#ifndef FEATURES_H_
#define FEATURES_H_

#include <stdint.h>
#include "iot_config.h"

// Placeholder for feature extraction over one conductance batch (nS).
#if IOT_PROCESSING_LEVEL >= 1
void iot_extract_features(uint16_t *conductance_nS, uint32_t samples);
#endif

#endif // FEATURES_H_
