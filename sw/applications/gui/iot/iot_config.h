// Copyright 2026 EPFL contributors
// SPDX-License-Identifier: Apache-2.0
//
// Every tunable of the gui/iot application lives here, as a compile-time
// define. The GUI's write_defines() targets this file (single-line
// "#define NAME <int>" entries).

#ifndef IOT_CONFIG_H_
#define IOT_CONFIG_H_

// MCU clock in Hz. Also sets the UART baud rate (SYS_FCLK_HZ / 20).
#define SYS_FCLK_HZ 10000000
// GSR sampling frequency in integer Hz: one VCO differential count per
// sample, refreshed by the VCO decoder at this rate.
#define IOT_FS_HZ 10
// Reporting frequency, in samples per DMA buffer half. The CPU wakes up,
// converts and transmits once per IOT_REPORT_SAMPLES samples.
#define IOT_REPORT_SAMPLES 10
// Injected current in nA (multiple of IDAC_LSB_NA). Startup value only: the
// GUI updates the current at run time through the iot_requested_current_na
// JTAG symbol, applied between batches.
#define INJECTED_CURRENT_NA 320
// Processing level: 0 = acquisition only, 1 = + decomposition and feature
// extraction, 2 = + classification. Disabled modules compile to nothing.
#define IOT_PROCESSING_LEVEL 0
// Diagnostic: freeze the P reference used by the LUT conversion to a fixed
// frequency (Hz) instead of measuring it from the coarse counter each batch.
// 0 = measure normally. With a nonzero value the absolute conductance is
// wrong, but it no longer depends on the coarse-counter readout: if the
// batch-size dependence of the conductance disappears with a frozen
// reference, the reference measurement carried it; if it persists, the
// per-sample decoder CNT path does.
#define IOT_FIXED_P_HZ 0

// Calibration defaults (same meaning as in gui/demo).
#define IDAC_LSB_NA 40
#define IDAC_MAX_CODE 255
#define IREF_DEFAULT_CAL 255
#define IDAC_DEFAULT_CAL 15
#define VREF_DEFAULT_CAL 1023

// SRAM1 size in bytes: the acquisition buffer lives in the .gsr_dlc_buffer
// linker section, which the gsr linker config places in SRAM1.
#define IOT_BANK_BYTES 16384
#define IOT_MAX_SAMPLES (IOT_BANK_BYTES / (2 * 4)) // raw samples are 32-bit

#if IOT_FS_HZ < 1
#error "IOT_FS_HZ must be at least 1 Hz"
#endif
#if (SYS_FCLK_HZ / IOT_FS_HZ) < 100
#error "Sampling period must be at least 100 MCU cycles"
#endif
#if INJECTED_CURRENT_NA < IDAC_LSB_NA || INJECTED_CURRENT_NA > (IDAC_LSB_NA * IDAC_MAX_CODE) || (INJECTED_CURRENT_NA % IDAC_LSB_NA) != 0
#error "Injected current must be a nonzero multiple of 40 nA, up to 10200 nA"
#endif
// Raw samples are 32-bit CNT words; reserve the bank at full size so runtime
// resizing never needs a rebuild.
#if IOT_REPORT_SAMPLES < 1 || IOT_REPORT_SAMPLES > IOT_MAX_SAMPLES
#error "Batch size must fit two 32-bit buffers in SRAM1"
#endif

// Wait after reprogramming the iDAC before sampling again (10 ms at 10 MHz).
#define IOT_CURRENT_SETTLE_CYCLES (SYS_FCLK_HZ / 100)

#endif // IOT_CONFIG_H_
