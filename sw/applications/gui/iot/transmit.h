// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0

#ifndef TRANSMIT_H_
#define TRANSMIT_H_

#include <stdint.h>
#include "iot_config.h"

// Batch packet: batch parameters (mode, current code, fs in Hz, samples
// per batch). Sent before every data batch.
void iot_transmit_info(void);

// One line per report buffer: "S,<g0_nS>,<g1_nS>,...". GPIO 0 is raised
// before the first byte and dropped after the last one.
void iot_transmit_batch(const uint16_t *conductance_nS);

#endif // TRANSMIT_H_
