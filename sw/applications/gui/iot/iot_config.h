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
#define IOT_REPORT_SAMPLES 40
// Injected current in nA (multiple of IDAC_LSB_NA). Startup value only: the
// GUI updates the current at run time through the iot_requested_current_na
// JTAG symbol, applied between batches.
#define INJECTED_CURRENT_NA 880
// Processing ladder: 0 = acquisition only, 1 = + tonic/phasic decomposition
// (D packets), 2 = + feature extraction (F packets). Reserved: 3 = distance
// to inference boundary, 4 = inference. Neither is implemented.
#define IOT_PROCESSING_LEVEL 1
// Diagnostic: freeze the P reference used by the LUT conversion to a fixed
// frequency (Hz) instead of measuring it from the coarse counter each batch.
// 0 = measure normally. With a nonzero value the absolute conductance is
// wrong, but it no longer depends on the coarse-counter readout: if the
// batch-size dependence of the conductance disappears with a frozen
// reference, the reference measurement carried it; if it persists, the
// per-sample decoder CNT path does.
#define IOT_FIXED_P_HZ 0
// 0 = selected payload only (S/D/F); 1 = immediate predecessor then selected
// payload (S / S,D / D,F). Metadata is independent of this selection.
#define IOT_FEATURES_DEBUG 1
// Decomposition smoothing weight lambda (cvxEDA-style (I + lambda^2 D2^T D2)
// tonic solver). Startup value only: the GUI updates it at run time through
// the iot_requested_lambda JTAG symbol, applied between DMA transactions.
#define IOT_LAMBDA 200
// Largest batch the decomposition factorization is built for; batches above
// this skip decomposition and feature extraction (their arrays would not
// fit the RAM budget next to the DMA buffer).
#define IOT_DECOMP_MAX_SAMPLES 256
// Phasic peak detector defaults (port of tfg_blanca's peak.c). TH1 is the
// statistical threshold in hundredths of a standard deviation (200 = 2.0
// sigma above the window mean); TH2 is the binary prominence threshold in
// nS against the neighbouring detected minimum. Startup values only: the
// GUI updates them at run time through iot_requested_peak_th1 and
// iot_requested_peak_th2, applied between DMA transactions.
#define IOT_PEAK_TH1 200
#define IOT_PEAK_TH2 10
// Half-window of the statistical filter, in samples. Compile-time only.
#define IOT_PEAK_W1 5
// Maximum distance in samples to search for the neighbouring minimum of the
// prominence filter. Compile-time only.
#define IOT_PEAK_AMP 10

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

// Static objects in this section land in SRAM1 (the .gsr_dlc_buffer linker
// output section, NOLOAD): the DMA double buffer at level 0, and at level >= 1
// the processing arrays too, because SRAM0 only holds firmware code and the
// small runtime state. NOLOAD arrays must be written before being read.
#define IOT_SRAM1 __attribute__((section(".gsr_dlc_buffer"), aligned(8)))

// Samples the DMA double buffer can hold per half. Acquisition only (level 0)
// reserves SRAM1 entirely for samples, exactly as before; from level 1 on the
// processing arrays share the bank, so the buffer shrinks to the
// decomposition capacity (larger batches would skip processing anyway).
#if IOT_PROCESSING_LEVEL >= 1
#define IOT_BUFFER_SAMPLES IOT_DECOMP_MAX_SAMPLES
#else
#define IOT_BUFFER_SAMPLES IOT_MAX_SAMPLES
#endif

#if IOT_FS_HZ < 1
#error "IOT_FS_HZ must be at least 1 Hz"
#endif
#if IOT_PROCESSING_LEVEL < 0 || IOT_PROCESSING_LEVEL > 2
#error "Only levels 0..2 are implemented; 3 (distance to inference boundary) and 4 (inference) are reserved"
#endif
#if IOT_FEATURES_DEBUG != 0 && IOT_FEATURES_DEBUG != 1
#error "IOT_FEATURES_DEBUG must be 0 or 1"
#endif
#if SYS_FCLK_HZ < 1000 || SYS_FCLK_HZ % 1000 != 0
#error "Capture milliseconds require a clock divisible by 1000 Hz"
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

#if IOT_PROCESSING_LEVEL >= 1
#if IOT_DECOMP_MAX_SAMPLES < 4 || IOT_DECOMP_MAX_SAMPLES > IOT_MAX_SAMPLES
#error "IOT_DECOMP_MAX_SAMPLES must be between 4 and IOT_MAX_SAMPLES"
#endif
#if IOT_REPORT_SAMPLES > IOT_DECOMP_MAX_SAMPLES
#error "IOT_REPORT_SAMPLES must not exceed IOT_DECOMP_MAX_SAMPLES when processing is enabled"
#endif
// SRAM1 budget: the DMA double buffer (8 bytes per sample: two 32-bit halves)
// and the processing arrays must share the bank with nothing else. Worst-case
// processing storage is 53 bytes per sample (factorization 24 with the
// inverted diagonal, substitution scratch 16, tonic+phasic 6, feature
// detector scratch 7 — the last only from level 2); keeping the worst case
// at every level leaves the level-1 build extra margin. Keep a small margin
// for alignment and the runtime symbols.
#if (8 + 53 + 2) * IOT_DECOMP_MAX_SAMPLES > IOT_BANK_BYTES - 256
#error "DMA, stable conductance snapshot and processing arrays must fit SRAM1 (63 bytes/sample plus 256-byte margin)"
#endif
#endif

// F,@2 status codes. Nonzero status means no feature values on the wire.
#define IOT_STATUS_VALID 0U
#define IOT_STATUS_TOO_SHORT 1U
#define IOT_STATUS_CAPACITY 2U
#define IOT_STATUS_INVALID 3U
#define IOT_STATUS_OVERWRITTEN 4U

#endif // IOT_CONFIG_H_
