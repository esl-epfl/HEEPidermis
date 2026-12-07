# gui/iot — minimal always-sleeping GSR node

A very lightweight alternative to `gui/demo`: the MCU sleeps except when a
report buffer is full. Defines provide startup settings; batch size can also change live.

## Parameters (`iot_config.h`)

| Define | Meaning | Default |
|---|---|---|
| `SYS_FCLK_HZ` | MCU clock in Hz (also sets the UART baud, `SYS_FCLK_HZ/20`). | 10000000 |
| `IOT_FS_HZ` | Sampling frequency, integer Hz (VCO refresh rate). A rate change takes effect immediately: startup clears the VCO refresh counter before programming the new period (see "Sampling-rate changes"). | 10 |
| `IOT_REPORT_SAMPLES` | Startup samples per DMA half; GUI Build saves the selection; Apply batch size updates it live. Range 1–2048 with acquisition-only firmware, 1–256 (the decomposition capacity) from processing level 1 on. One-sample reports use a two-word hardware window (see "DMA window behavior"). | 10 |
| `INJECTED_CURRENT_NA` | Startup injected current in nA (multiple of 40, up to 10200); the current slider updates it live. | 280 |
| `IOT_PROCESSING_LEVEL` | `0` acquisition only, `1` + decomposition (D packets), `2` + features (F packets). The stages are compile-time: disabled ones compile to nothing. `3` (distance to inference boundary) and `4` (inference) are reserved and rejected by a `#error`. | 0 |
| `IOT_FEATURES_DEBUG` | Transmit mode at level ≥ 1: `0` emits only the selected payload (S at level 0, D at level 1, F at level 2); `1` emits the immediate predecessor first, then the selected payload (S / S,D / D,F) from the same acquisition batch. Metadata (C, and the one-shot X settings announcement) is emitted in both modes. | 1 |
| `IOT_LAMBDA` | Decomposition smoothing weight λ of the tonic solve `(I + λ²·D2ᵀD2)·tonic = g` (capped at 1000, 0 = tonic passthrough). GUI-updatable live. | 200 |
| `IOT_DECOMP_MAX_SAMPLES` | Largest batch the factorization is built for; larger (or < 4-sample) batches skip decomposition and features. | 256 |
| `IOT_PEAK_TH1` | Phasic peak statistical threshold in hundredths of a standard deviation (200 = 2σ above the ±5-sample window mean). GUI-updatable live. | 200 |
| `IOT_PEAK_TH2` | Phasic peak prominence threshold in nS above the nearest raw minimum within 10 samples. GUI-updatable live. | 10 |
| `IOT_PEAK_W1` | Statistical-filter half-window in samples (compile time only). | 5 |
| `IOT_PEAK_AMP` | Prominence search distance in samples (compile time only). | 10 |

A build fails on purpose if the DMA double buffer does not fit in the 16 KiB
SRAM1 bank. Raw samples are 32-bit words, so the maximum per half is
`IOT_BANK_BYTES / 2 / sizeof(uint32_t)` = 2048 samples. SRAM1 is reserved at
maximum capacity so resizing does not require rebuilding.

### Memory split (SRAM0 vs SRAM1)

The 32 KiB RAM is two 16 KiB banks, and the GSR linker config keeps them
separate: SRAM0 holds the firmware code, constants and the small runtime
state; SRAM1 (the `.gsr_dlc_buffer` section, NOLOAD) holds all large static
data — the DMA double buffer and, at level ≥ 1, every decomposition and
feature array. SRAM0 is far too small for the processing data (the
factorization and scratch arrays alone are ~14 KB at 256 samples), so they
would overflow it and the link would fail; hence the `IOT_SRAM1` attribute on
every processing array.

At level 0 the buffer keeps the whole bank (2048 samples per half). At
level ≥ 1 the processing data shares the bank with the buffer, so the buffer
shrinks to `IOT_BUFFER_SAMPLES = IOT_DECOMP_MAX_SAMPLES`: a batch larger than
the factorization capacity would skip processing anyway. The budget is 63
bytes per sample (DMA 8, stable converted-input snapshot 2, factorization 24,
substitution scratch 16, tonic + phasic 6, detector scratch 7 — the last only
from level 2), so 256 samples need 16,128 of the 16,384 bytes; a compile-time
`#error` fires if `IOT_DECOMP_MAX_SAMPLES` is raised beyond what fits, and
another caps `IOT_REPORT_SAMPLES` at the decomposition capacity. Requests
above the capacity are clamped at run time.

Why 32-bit raw samples: the differential decoder register accumulates
`62 × |Δf| / fs` phase counts per refresh period (`vco_decoder.sv` computes
`decoder_cnt = p_cnt − n_cnt` over one refresh). At low sampling rates this
easily exceeds 16 bits — at `fs = 10 Hz` a 16 kHz difference is ~99k counts —
so 16-bit capture would wrap and corrupt the data. `iot_convert` compacts each
half in place to packed uint16_t conductance in nS (saturated at 65535 nS);
everything downstream — decomposition, features, UART — operates on the packed
16-bit values only.

After each transmission the CPU checks the JTAG-writable `iot_requested_samples`,
`iot_requested_current_na`, `iot_requested_lambda`, `iot_requested_peak_th1` and
`iot_requested_peak_th2`. On a change it calls `dma_stop_circular(0)`,
transmits remaining completed halves, reprograms the iDAC if the current
changed (with a 10 ms settle wait), then reloads and restarts DMA with the new
size. Feature parameters (λ, peak thresholds) are committed at the same DMA
boundary, never mid-transaction, and the one-shot X packet announces the new
values before the next F packet. Every batch is acquired and converted with
one consistent current and
size; metadata reports the active values. Two hardware details make the drain
safe: the final window interrupt of a drained transaction coincides with the
transaction-done interrupt and is swallowed by it, so `iot_acquire` returns
NULL in that state and the main loop applies the settings instead of sleeping;
and a failed DMA reload is reported on the UART and retried instead of
silently leaving the DMA idle.

## Pipeline

- **acquisition** (`acquisition.c`): one circular DMA transaction on channel 0
  copies the hardware differential counter (`VCO_DECODER_CNT`) into a
  double buffer in `.gsr_dlc_buffer` (SRAM1). The window interrupt fires every
  `IOT_REPORT_SAMPLES` samples; the CPU wakes, measures the P reference with
  a double-tap (two latched coarse reads straddling one refresh, so the
  reference integration equals a single sample's) and converts the completed
  half to conductance with the stored VCO LUT (`G_nS = I_nA × 10^6 / ΔµV`).
  From level 1 on the converted half is copied to a stable SRAM1 snapshot
  before the DMA can reuse the buffer, so decomposition, features and a
  debug S/D pair all see the same input. The DMA window terminal count is
  zero-based but zero disables the interrupt, so firmware programs
  `win_du = samples - 1`; a one-sample report uses a two-word hardware half
  and keeps only its last sample (its cadence is therefore at most fs/2).
  A completed next half before conversion is flagged as an overwritten
  capture, and conversion range/zero-delta failures are flagged invalid;
  neither is reported as a valid numeric batch (see the packet status codes
  below).
- **decompose** (`decompose.c`, level ≥ 1): fixed-point tonic/phasic
  decomposition of the packed conductance, a port of the smoothness-prior
  solvers of Blanca's tfg_blanca application. The tonic solves the
  pentadiagonal system `(I + λ²·D2ᵀD2)·tonic = g` (cvxEDA-style second-
  difference smoothness prior) in Q28 fixed point with 64-bit intermediates;
  phasic = conductance − tonic. Before solving, the batch's affine baseline
  (straight line through the first and last sample) is removed and added back
  afterwards: it lies exactly in the nullspace of `D2ᵀD2`, so this preserves
  the ramp/DC behaviour while keeping the large absolute conductance values
  out of the fixed-point solver. The factorization (banded LU with the
  inverted diagonal folded in, so the per-batch solve is division-free) is
  cached and rebuilt only when λ or the batch size changes. λ = 0 passes the
  signal through as tonic. Batches shorter than four samples or above the
  factorization capacity are skipped and marked invalid.
- **features** (`features.c`): the run-time settings symbols (requested λ and
  peak thresholds, applied by `iot_update_settings` at DMA boundaries) exist
  from level 1 on — the decomposition weight matters already at the
  decomposition-only level, while the thresholds exist so a JTAG write never
  fails but stay inert until the feature level. From level 2 on the file
  also computes, per decomposed batch,
  a) phasic peak detection (port of tfg_blanca's peak.c: derivative sign
  changes → statistical filter at th1/100 σ of the ±`IOT_PEAK_W1` window →
  binary prominence filter against the nearest raw minimum within
  `IOT_PEAK_AMP` samples), reporting the peak rate (mHz) and the mean phasic
  height at the detected peaks (nS, the same definition as
  `phasic_peak_amplitude_S` in `sw/classification/features/gui_eda_to_features.py`);
  b) the average tonic slope: mean of the sample-to-sample tonic
  differences divided by the sampling period, sent in 0.01 nS/s.
  Exactly one F result is emitted per completed batch. Batches the
  decomposition skipped (fewer than four samples or above the capacity), or
  whose acquisition was invalid or overwritten, produce an F with a nonzero
  status and zero values instead of a plausible-looking zero-feature result.
- **transmit** (`transmit.c`): GPIO 0 goes high before the first byte of every
  transmission and drops after the last one. Each batch sends
  `C,<mode>,<current_code>,<fs_hz>,<report_samples>,<diag...>` and then the
  selected payload (see `sw/gui/PROTOCOL.md`). The ID and 64-bit timer are
  captured at the DMA completion interrupt, before conversion/transmission.
  IDs continue across live size changes; receivers preserve gaps if UART/BLE
  batches are lost. The payload layouts are:
  - `S,@1,<batch_id>,<end_ms>,<fs_hz>,<current_code>,<count>,<g0_nS>,...`
    (level 0; `count` = acquisition samples).
  - `D,@1,...,<count>,<t0_nS>,<p0_nS>,...` (level 1; `count` = 2× the
    decomposed sample count, interleaved tonic (uint16 nS) and phasic
    (signed nS)).
  - `F,@2,<batch_id>,<end_ms>,<fs_hz>,<current_code>,<sample_count>,<status>,<value_count>[,<rate_mHz>,<amplitude_nS>,<slope_cns>]`
    (level 2). `sample_count` is the acquisition length, not the number of
    feature values. Status 0 carries the three signed feature values;
    status 1–4 carry `value_count = 0` and no values (1 too short, 2 over
    capacity, 3 invalid processing/input, 4 capture overwritten). A valid
    no-peak batch has rate and amplitude zero but can have a nonzero slope.

  The one-shot settings identifier is `X,@1,<level>,<lambda>` at level 1 or
  `X,@1,<level>,<lambda>,<th1>,<th2>` at level 2; it is sent at startup and
  after an applied change, before the next payload, in both transmit modes.
  `IOT_FEATURES_DEBUG 0` suppresses the predecessor payload (S at level 1,
  D at level 2) while keeping C and X; `1` emits the predecessor and the
  selected payload from the same batch (S,D or D,F). The `C` packet also
  carries four diagnostic fields (chained coarse P/N counter deltas over the
  batch and the frequencies derived from them; conversion uses the
  double-tap reference instead). Output uses `_writestr` only — no printf,
  no runtime sanity checks.
- **trade-offs** (`tradeoffs.py`, host side): estimates RAM budget and
  per-batch compute time for the three chain configurations (acquisition
  only, + banded decomposition, + the three features) against CPU clock
  and sampling frequency, and writes
  memory/compute plots to a directory given as the first argument
  (default `/tmp/opencode/iot_tradeoffs`). Run with the project
  environment's Python; the stage costs are engineering estimates meant to
  be replaced by measured values. The file is also split into `# %%` cells:
  running it in the VS Code interactive window draws each figure directly
  without saving it.

## Build and run

The normal target is

```sh
make jtag_build PROJECT=gui/iot
```

In this working tree `sw/build` resolves through to
`hw/vendor/x-heep/sw/build`, so that target writes generated objects and
linker files inside `hw/vendor/`. When those paths are read-only, build a
snapshot without running any generator or make target:

```sh
~/anaconda3/envs/heepidermis/bin/python sw/applications/gui/iot/safe_build.py \
    /tmp/opencode/iot-build --level 2 --debug 1 --samples 256
```

`safe_build.py` reuses the existing `sw/build/CMakeFiles/main.elf.dir/link.txt`
recipe and the generated `build/gsr-linker/link.ld` as read-only inputs, copies
the `gui/iot` sources to the output directory, and applies `--level`,
`--debug`, `--samples`, optional `--fs` and `--synthetic` overrides there.
The output directory must not exist and must not resolve into `hw/vendor`.
`--synthetic` replaces the converted conductance with a known pattern in the
snapshot only (never in the real firmware); it is what made the hardware
feature checks below independent of the analog front end.

The GSR linker config (small heap/stack, no debug memory, `.gsr_dlc_buffer`
in SRAM1) is generated for every `gui/*` project. The desktop GUI can build
this application and parse its packets as batch conductance plus optional
batch markers, the D decomposition packets (level 1: device tonic/phasic
offered as workspace signals) and the F feature packets (level 2+: peak rate
(mHz), peak amplitude (nS) and tonic slope (0.01 nS/s) plots are offered in
the workspace signal table). Receivers must accept the versioned
`F,@2`/`X,@1` forms; an unversioned F is legacy data with no capture identity.

## Sampling-rate changes and DMA window behavior

The VCO decoder's refresh counter only resets when it reaches its 32-bit
limit, and a debugger/warm reset does not necessarily clear it. If firmware
programs a smaller period than the counter's current value (for example after
running at a higher `IOT_FS_HZ`), the next refresh would be delayed by up to
2^32 cycles (about 430 s at 10 MHz). `iot_acquire_start` therefore writes a
refresh period of zero first, which makes the counter reset on the next clock,
then programs the real period. This is why a rate change — and a debugger load
after an image at another rate — takes effect immediately. It is also why a
board that appears to produce no windows at all is usually the stale-counter
case rather than a dead DMA: check `windows_done` and the VCO coarse counter
over a few seconds before suspecting the acquisition path.

For `IOT_REPORT_SAMPLES >= 2` the DMA window terminal count is `samples - 1`
(the hardware compares a zero-based counter with the register, and zero
disables the window interrupt). A one-sample report asks for a two-word
hardware half and keeps only the last word, so its report cadence is at most
fs/2 and the timestamp gaps are intentional.

Measured on the current board with the synthetic input at `fs = 10 Hz`
(10 MHz core clock):

| Level | Batch | Processing | Transmission (normal mode) |
|---|---|---|---|
| 0 acquisition | 256 samples | 1.33 M cycles (133 ms) | 0.58 M cycles (58 ms) |
| 1 + decomposition | 256 samples | 3.48 M cycles (348 ms) | 1.02 M cycles (102 ms) |
| 2 + features | 256 samples | 3.79 M cycles (379 ms) | 0.04 M cycles (4.4 ms) |

The processing time is roughly linear in the batch size because the banded
solve is O(N); at 256 samples it stays well below the 25.6 s acquisition
period at 10 Hz. Transmission dominates only in debug mode, where the D packet
carries two values per sample.

## GUI controls (`gui.json`)

`gui.json` next to this file tells the desktop panel which control groups the
application uses; the rest are hidden when `gui/iot` is selected. This
application declares `sampling`, `current`, `batch_buffer`, `visualization`,
`decomposition`, `feature_extraction` and `serial` — there is no dLC, no
separate P supply rate, no difference-mode
selector (hardware P−N only) and no P/N voltage stream for movement
screening. The PROCESSING section (iot only) selects the processing mode —
'Acquisition' (`IOT_PROCESSING_LEVEL 0`: C and S packets, batches up to 2048
samples), 'Decomposition' (level 1: D packets with the device's own
tonic/phasic components, batches up to 256 samples) or 'Feature extraction'
(level 2: F packets). 'Distance' and 'Inference' are listed but not
implemented yet; Build refuses them. A Debug checkbox also sends the previous
stage's packet. Only the parameters of the selected stages are shown (λ from
Decomposition on, peak thresholds from Feature extraction on);
Build writes them into `iot_config.h` and Apply writes the λ/thresholds to
the running firmware between DMA transactions. See `sw/gui/README.md` for
the full group list.
