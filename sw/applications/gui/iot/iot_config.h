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
#define IOT_REPORT_SAMPLES 300
// Injected current in nA (multiple of IDAC_LSB_NA). Startup value only: the
// GUI updates the current at run time through the iot_requested_current_na
// JTAG symbol, applied between batches.
#define INJECTED_CURRENT_NA 240
// Processing ladder: 0 = acquisition only, 1 = + tonic/phasic decomposition
// and phasic peaks (D packets), 2 = + feature extraction (F packets: tonic
// and coastline ratios), 4 = + inference (I packets: linear SVM class,
// 0 = not stress, 1 = stress, boundary from svm_model.h).
// 3 = signed geometric distance to the boundary (M packets, thousandths).
#define IOT_PROCESSING_LEVEL 0
// Diagnostic: freeze the P reference used by the LUT conversion to a fixed
// frequency (Hz) instead of measuring it from the coarse counter each batch.
// 0 = measure normally. With a nonzero value the absolute conductance is
// wrong, but it no longer depends on the coarse-counter readout: if the
// batch-size dependence of the conductance disappears with a frozen
// reference, the reference measurement carried it; if it persists, the
// per-sample decoder CNT path does.
#define IOT_FIXED_P_HZ 0
// 0 = selected payload only (S/D/F/M/I); 1 = add acquisition inputs for
// decomposition or the preceding stage (S / S,D / D,F / F,M / M,I).
// Metadata is independent of this selection.
#define IOT_FEATURES_DEBUG 1
// Tonic = exponential moving mean of the conductance (simple exponential
// smoothing, the algorithm of the SES_filter IP's ses_stage, done in C):
// tonic += (g - tonic) / 2^shift, so the window is 2^shift samples (time
// constant 2^shift / IOT_FS_HZ seconds; 7 = 12.8 s at 10 Hz). Two shifts make
// it optionally asymmetric: SHIFT_UP applies while the signal is above the
// tonic, SHIFT_DOWN while it is below. Equal shifts = plain moving mean; a
// larger UP than DOWN makes the tonic follow the baseline (valleys) instead
// of being pulled up by each skin-conductance response. Range 0..15
// (0 = the tonic is the signal itself). Startup values only: the GUI updates
// them at run time through iot_requested_ses_shift_up / _down, applied
// between DMA transactions.
#define IOT_SES_SHIFT_UP 3
#define IOT_SES_SHIFT_DOWN 3
// Phasic peak detector threshold in nS (decomposition stage, reported in the
// D packet): a peak counts when the phasic rises at least this much above the
// preceding valley and then falls at least this much below the peak
// (hysteresis). Minimum 1. Startup value only: the GUI updates it at run time
// through iot_requested_peak_delta_ns, applied between DMA transactions.
#define IOT_PEAK_DELTA_NS 20
// Feature history (level 2): each feature is reported as the ratio of this
// window's value to the mean of the previous N windows. 1..8. Startup value
// only: the GUI updates it at run time through iot_requested_history_n,
// applied between DMA transactions (which also restarts the history).
#define IOT_FEATURE_HISTORY 8
#define IOT_FEATURE_HISTORY_MAX 8
// Largest batch (samples per DMA half) when processing is enabled.
#define IOT_PROCESSING_MAX_SAMPLES 300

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
// output section, NOLOAD): the DMA double buffer, and the tonic array when a
// D packet is sent. SRAM0 only holds firmware code and the small runtime
// state. NOLOAD arrays must be written before being read.
#define IOT_SRAM1 __attribute__((section(".gsr_dlc_buffer"), aligned(8)))

// Load the address of an IOT_SRAM1 array into `pointer`. GCC 11/binutils can
// relax such a cross-bank address (SRAM1, close to the global pointer) into
// a gp-relative reference that ends up out of range ("relocation truncated
// to fit: R_RISCV_GPREL_I"); loading it with relaxation disabled for this one
// instruction avoids that. Disabling relaxation for the whole image would
// cost about 1.3 KB of SRAM0. Access SRAM1 arrays only through this pointer.
#ifdef __riscv
#define IOT_SRAM1_ADDRESS(pointer, array)                                      \
    __asm__ volatile (".option push\n.option norelax\nla %0, %1\n.option pop" \
                      : "=r"(pointer) : "i"(array))
#else
#define IOT_SRAM1_ADDRESS(pointer, array) ((pointer) = (array))
#endif

// Samples the DMA double buffer can hold per half. Acquisition only (level 0)
// reserves SRAM1 entirely for samples; with processing the batch (= feature
// window) is capped at IOT_PROCESSING_MAX_SAMPLES.
#if IOT_PROCESSING_LEVEL >= 1
#define IOT_BUFFER_SAMPLES IOT_PROCESSING_MAX_SAMPLES
#else
#define IOT_BUFFER_SAMPLES IOT_MAX_SAMPLES
#endif

// The D packet (tonic/phasic per sample and the phasic peaks) is sent at
// level 1, and at level 2 only in debug mode; only then are the per-sample
// tonic (uint16 in SRAM1) stored and the peaks detected. The phasic is
// recomputed as conductance - tonic when transmitting.
#define IOT_STORE_TONIC (IOT_PROCESSING_LEVEL == 1 || \
                         (IOT_PROCESSING_LEVEL == 2 && IOT_FEATURES_DEBUG))

#if IOT_FS_HZ < 1
#error "IOT_FS_HZ must be at least 1 Hz"
#endif
#if IOT_PROCESSING_LEVEL < 0 || IOT_PROCESSING_LEVEL > 4
#error "Processing level must be 0..4"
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
#if IOT_PROCESSING_MAX_SAMPLES < 1 || IOT_PROCESSING_MAX_SAMPLES > IOT_MAX_SAMPLES
#error "IOT_PROCESSING_MAX_SAMPLES must be between 1 and IOT_MAX_SAMPLES"
#endif
#if IOT_REPORT_SAMPLES > IOT_PROCESSING_MAX_SAMPLES
#error "IOT_REPORT_SAMPLES must not exceed IOT_PROCESSING_MAX_SAMPLES when processing is enabled"
#endif
#if IOT_SES_SHIFT_UP < 0 || IOT_SES_SHIFT_UP > 15 || IOT_SES_SHIFT_DOWN < 0 || IOT_SES_SHIFT_DOWN > 15
#error "IOT_SES_SHIFT_UP/DOWN must be 0..15"
#endif
#if IOT_PEAK_DELTA_NS < 1
#error "IOT_PEAK_DELTA_NS must be at least 1 nS"
#endif
#if IOT_FEATURE_HISTORY < 1 || IOT_FEATURE_HISTORY > IOT_FEATURE_HISTORY_MAX
#error "IOT_FEATURE_HISTORY must be 1..IOT_FEATURE_HISTORY_MAX"
#endif
// SRAM1 budget: the DMA double buffer (8 bytes per sample: two 32-bit
// halves) plus the optional uint16 tonic (2 bytes per sample) and int32
// peak indices (at most one peak per two samples: 2 bytes per sample).
#if (8 + 2 + 2) * IOT_PROCESSING_MAX_SAMPLES + 4 > IOT_BANK_BYTES
#error "DMA buffer, tonic and peak arrays must fit SRAM1 (12 bytes per sample)"
#endif
#endif

// F,@4 status codes. Nonzero status means no feature values on the wire.
// TOO_SHORT and CAPACITY are no longer produced (any batch length works);
// they keep their numbers so the codes stay unambiguous.
#define IOT_STATUS_VALID 0U
#define IOT_STATUS_TOO_SHORT 1U
#define IOT_STATUS_CAPACITY 2U
#define IOT_STATUS_INVALID 3U
#define IOT_STATUS_OVERWRITTEN 4U

#endif // IOT_CONFIG_H_
