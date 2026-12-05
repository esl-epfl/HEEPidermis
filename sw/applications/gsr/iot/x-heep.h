// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
#ifndef X_HEEP
#define X_HEEP

// Application-local clock/UART settings, also used by the existing runtime.
#ifndef GSR_SYSTEM_CLOCK_HZ
#define GSR_SYSTEM_CLOCK_HZ 10000000
#endif
#define REFERENCE_CLOCK_Hz GSR_SYSTEM_CLOCK_HZ
#define UART_BAUDRATE (GSR_SYSTEM_CLOCK_HZ / 20)
#define UART_NCO 52428

#ifndef GSR_PROCESSING_LEVEL
#define GSR_PROCESSING_LEVEL 0
#endif
// 0: acquisition; 1: acquisition + features; 2: acquisition + features + inference.
#if GSR_PROCESSING_LEVEL != 0
#error "Only acquisition is implemented; feature extraction and inference are not available yet"
#endif

#ifndef GSR_DEFAULT_IDAC_CODE
#define GSR_DEFAULT_IDAC_CODE 20
#endif
#ifndef GSR_DEFAULT_SAMPLING_FREQUENCY_HZ
#define GSR_DEFAULT_SAMPLING_FREQUENCY_HZ 1000
#endif
#ifndef GSR_DEFAULT_REPORTING_SAMPLES
#define GSR_DEFAULT_REPORTING_SAMPLES 1000
#endif
#ifndef GSR_BUFFER_CAPACITY_SAMPLES
#define GSR_BUFFER_CAPACITY_SAMPLES 4096
#endif

// Two halfword buffers share the dedicated 16 KiB sample bank.
#if (2ULL * GSR_BUFFER_CAPACITY_SAMPLES * 2ULL) > 16384ULL
#error "The two acquisition buffers exceed the 16 KiB sample SRAM"
#endif
#if GSR_DEFAULT_REPORTING_SAMPLES > GSR_BUFFER_CAPACITY_SAMPLES
#error "The default reporting window exceeds one half of the acquisition buffer"
#endif
#endif
