// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
//
// Placeholder for the classification stage. When
// IOT_PROCESSING_LEVEL < 2 this file compiles to an empty translation unit.

#include "iot_config.h"

#if IOT_PROCESSING_LEVEL >= 2

#include "classify.h"

void iot_classify(void) {
    // TODO: run the classifier on the extracted features.
}

#endif // IOT_PROCESSING_LEVEL >= 2
