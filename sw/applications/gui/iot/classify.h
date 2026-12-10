// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0

#ifndef CLASSIFY_H_
#define CLASSIFY_H_

#include <stdint.h>
#include "iot_config.h"

// Placeholder for classification over the extracted features.
#if IOT_PROCESSING_LEVEL >= 3
void iot_classify(void);
#endif

#endif // CLASSIFY_H_
