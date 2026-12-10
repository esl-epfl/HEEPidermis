# gui/iot — minimal always-sleeping GSR node

A very lightweight alternative to `gui/demo`: the MCU sleeps except when a
report buffer is full. Defines provide startup settings; batch size can also change live.

## Parameters (`iot_config.h`)

| Define | Meaning | Default |
|---|---|---|
| `SYS_FCLK_HZ` | MCU clock in Hz (also sets the UART baud, `SYS_FCLK_HZ/20`). | 10000000 |
| `IOT_FS_HZ` | Sampling frequency, integer Hz (VCO refresh rate). A rate change takes effect immediately: startup clears the VCO refresh counter before programming the new period (see "Sampling-rate changes"). | 10 |
| `IOT_REPORT_SAMPLES` | Startup samples per DMA half (= the feature window); GUI Build saves the selection; Apply batch size updates it live. Range 1–2048 with acquisition-only firmware, 1–`IOT_PROCESSING_MAX_SAMPLES` (300) from processing level 1 on. One-sample reports use a two-word hardware window (see "DMA window behavior"). | 10 |
| `INJECTED_CURRENT_NA` | Startup injected current in nA (multiple of 40, up to 10200); the current slider updates it live. | 280 |
| `IOT_PROCESSING_LEVEL` | `0` acquisition only, `1` + decomposition (D), `2` + features (F), `3` distance to the boundary (M), `4` inference (I). Disabled stages compile to nothing. | 0 |
| `IOT_FEATURES_DEBUG` | `0` emits only the selected payload (S/D/F/M/I); `1` emits the immediate predecessor first, then the selected payload (S / S,D / D,F / F,M / M,I) from the same acquisition batch. Metadata is emitted in both modes. | 1 |
| `IOT_SES_SHIFT_UP` | Tonic window while the signal is above the tonic: 2^n samples (2^n / fs seconds; 7 = 12.8 s at 10 Hz), 0–15, 0 = tonic is the signal. GUI-updatable live. | 7 |
| `IOT_SES_SHIFT_DOWN` | Tonic window while the signal is below the tonic, same units. Equal to `IOT_SES_SHIFT_UP` = plain moving mean; a smaller value makes the tonic follow the baseline. GUI-updatable live. | 7 |
| `IOT_PEAK_DELTA_NS` | Phasic peak threshold Δ in nS (≥ 1): a peak counts when the phasic rises Δ above the preceding valley and then falls Δ below the peak. GUI-updatable live. | 7 |
| `IOT_PROCESSING_MAX_SAMPLES` | Largest batch (DMA half, feature window) from level 1 on. | 300 |

A build fails on purpose if the DMA double buffer does not fit in the 16 KiB
SRAM1 bank. Raw samples are 32-bit words, so the maximum per half is
`IOT_BANK_BYTES / 2 / sizeof(uint32_t)` = 2048 samples. SRAM1 is reserved at
maximum capacity so resizing does not require rebuilding.

### Memory split (SRAM0 vs SRAM1)

The 32 KiB RAM is two 16 KiB banks, and the GSR linker config keeps them
separate: SRAM0 holds the firmware code, constants and the small runtime
state; SRAM1 (the `.gsr_dlc_buffer` section, NOLOAD) holds the large static
data — the DMA double buffer and, when a D packet is sent (level 1, or
level 2 in debug mode), the per-sample uint16 tonic (`IOT_SRAM1` attribute).

At level 0 the buffer keeps the whole bank (2048 samples per half). From
level 1 on the batch is capped at `IOT_PROCESSING_MAX_SAMPLES` = 300 samples,
so SRAM1 holds 2 × 300 × 4 B = 2,400 B of DMA buffer plus 600 B of tonic.
Decomposition and features stream through each batch with a few words of
state, so nothing else scales with the batch size. `IOT_REPORT_SAMPLES` is
capped by a compile-time `#error`; larger run-time requests are clamped.
Measured with the real link (level 2 + debug): SRAM0 14,512 / 16,380 B
(1,868 B free), SRAM1 3,000 / 16,384 B. The GUI's **Plot memory** option shows
the same breakdown after every Build.

Why 32-bit raw samples: the differential decoder register accumulates
`62 × |Δf| / fs` phase counts per refresh period (`vco_decoder.sv` computes
`decoder_cnt = p_cnt − n_cnt` over one refresh). At low sampling rates this
easily exceeds 16 bits — at `fs = 10 Hz` a 16 kHz difference is ~99k counts —
so 16-bit capture would wrap and corrupt the data. `iot_convert` compacts each
half in place to packed uint16_t conductance in nS (saturated at 65535 nS);
everything downstream — decomposition, features, UART — operates on the packed
16-bit values only.

After each transmission the CPU checks the JTAG-writable `iot_requested_samples`,
`iot_requested_current_na`, `iot_requested_ses_shift_up`,
`iot_requested_ses_shift_down` and `iot_requested_peak_delta_ns`. On a change
it calls `dma_stop_circular(0)`,
transmits remaining completed halves, reprograms the iDAC if the current
changed (with a 10 ms settle wait), then reloads and restarts DMA with the new
size. Processing parameters (tonic windows, peak threshold) are committed at
the same DMA boundary, never mid-transaction, and the one-shot X packet
announces the new values before the next payload packet. Every batch is acquired and converted with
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
  Conversion compacts the half in place; it stays untouched while the DMA
  fills the other half (a whole batch duration, far longer than processing
  and UART output), so no copy is made. The DMA window terminal count is
  zero-based but zero disables the interrupt, so firmware programs
  `win_du = samples - 1`; a one-sample report uses a two-word hardware half
  and keeps only its last sample (its cadence is therefore at most fs/2).
  A completed next half before conversion is flagged as an overwritten
  capture, and conversion range/zero-delta failures are flagged invalid;
  neither is reported as a valid numeric batch (see the packet status codes
  below).
- **decompose** (`decompose.c`, level ≥ 1): the tonic is an exponential
  moving mean of the conductance — simple exponential smoothing, the
  algorithm of the SES_filter IP's `ses_stage.sv`, computed in C:
  `tonic += (g − tonic) >> shift`, i.e. weight 2^−shift, a window of about
  2^shift samples. `shift` is `IOT_SES_SHIFT_UP` while the signal is above
  the tonic and `IOT_SES_SHIFT_DOWN` while it is below: equal values give the
  plain moving mean; a slower rise than fall makes the tonic follow the
  baseline instead of being pulled up by every skin-conductance response.
  Phasic = conductance − tonic. The tonic is kept in Q16 fixed point (uint32,
  no dead band up to shift 15, no 64-bit maths or division). The filter state
  carries over between batches, so the tonic is continuous; it starts at the
  first sample (no ramp from 0) and restarts the same way after an invalid
  batch. The per-sample tonic is stored only when a D packet is sent.
- **features** (`features.c`): the run-time settings symbols (requested tonic
  windows, peak threshold and feature history, applied by
  `iot_update_settings` at DMA boundaries) exist from level 1 on; the
  threshold exists so a JTAG write never fails but stays inert until the
  feature level. From level 2 on every phasic sample also feeds a valley/peak
  detector with hysteresis Δ (`IOT_PEAK_DELTA_NS`): while looking for a valley
  it follows the minimum; once the phasic rises Δ above it, it follows the
  maximum; once the phasic falls Δ below that maximum the peak is confirmed
  and its valley-to-peak rise is added up; the peak's batch-relative sample
  index is recorded for the D packet. Per window the device also computes the
  classifier's two features, each as a ratio against the mean of the previous
  `IOT_FEATURE_HISTORY` windows (thousandths, 1000 = unchanged): the tonic at
  the window's end, and the window's **coastline** — the sum of |g[i] − g[i−1]|
  in nS, a motion/integration-free complexity measure. The ratio is
  1000·(k·current + 1)/(sum + 1), so an all-zero coastline still reads 1000.
  The history (circular buffers of the last k tonics and coastlines) restarts
  whenever the processing settings change or a batch is invalid; the first
  window after a restart reports 1000/1000.
  Exactly one F result is emitted per completed batch; batches
  whose acquisition was invalid or overwritten produce an F with a nonzero
  status and zero values (and restart the tonic, the detector and the
  history). These two ratios are the features the classifier is trained on
  (`sw/classification/features/device_features.py` runs this exact C on the
  host to train); the coastline/peak detector chain is diagnostic, not part
  of the feature vector.
- **classify** (`classify.c`, level 4): a linear SVM over the window's two
  ratios, in integer arithmetic only:
  `margin = BIAS + W_TONIC·tonic_ratio_milli + W_COAST·coast_ratio_milli`
  (int64; features clamped to 1000× first so the sum cannot overflow);
  margin > 0 is class 1 (stress), otherwise 0. The constants live in
  `svm_model.h`, generated by `sw/classification/tools/train_device_ratios.py`
  (StandardScaler folded into the weights, scaled by 2^`IOT_SVM_SHIFT`; the
  script checks that the integer decision matches the model on every training
  window). The header also records the batch size, shifts and history the
  model was trained with: run the device with the same settings, and retrain
  (rerun the script) after changing them. Invalid windows keep the feature
  status and get no class.
  The exported model is trained on 30 s windows (300 samples at 10 Hz).
  Shorter windows, such as 1 s, remain available for testing/demonstration,
  but their inference results are not validated. Match the model's 10 Hz
  sampling rate as well as its window length for normal inference.
- **transmit** (`transmit.c`): GPIO 0 goes high before the first byte of every
  transmission and drops after the last one. Each batch sends
  `C,<mode>,<current_code>,<fs_hz>,<report_samples>,<diag...>` and then the
  selected payload (see `sw/gui/PROTOCOL.md`). The ID and 64-bit timer are
  captured at the DMA completion interrupt, before conversion/transmission.
  IDs continue across live size changes; receivers preserve gaps if UART/BLE
  batches are lost. The payload layouts are:
  - `S,@1,<batch_id>,<end_ms>,<fs_hz>,<current_code>,<count>,<g0_nS>,...`
    (level 0; `count` = acquisition samples).
  - `D,@2,...,<count>,<t0_nS>,<p0_nS>,...,<peak_count>,<i0>,...` (level 1;
    `count` = 2× the decomposed sample count, interleaved tonic (uint16 nS)
    and phasic (signed nS, recomputed as conductance − tonic); then the
    batch's confirmed peaks: their count and one signed batch-relative
    sample index per peak maximum, negative = an earlier batch).
  - `F,@4,<batch_id>,<end_ms>,<fs_hz>,<current_code>,<sample_count>,<status>,<value_count>[,<tonic_ratio_milli>,<coast_ratio_milli>,<tonic_ns>,<coast_ns>]`
    (level 2). `sample_count` is the acquisition length, not the number of
    feature values. Status 0 carries the four values: the tonic and coastline
    ratios in thousandths (1000 = unchanged) against the mean of the previous
    `history_n` windows, then the raw window values they were computed from
    (uint16 tonic nS, uint32 coastline nS = the window's sum of
    |g[i] − g[i−1]|). Status 3 (invalid processing/input) and 4 (capture
    overwritten) carry `value_count = 0` and no values. Codes 1 (too short)
    and 2 (over capacity) are no longer produced. The ratio history restarts
    whenever the processing settings change or a batch is invalid; the first
    window after a restart reports 1000/1000.

  - `I,@5,<batch_id>,<end_ms>,<fs_hz>,<current_code>,<sample_count>,<status>,<value_count>[,<class>]`
    (level 4). Same header and status codes as F; status 0 carries one
    value, the class: 0 = not stress, 1 = stress.

  The one-shot settings identifier is
  `X,@3,<level>,<shift_up>,<shift_down>,<peak_delta_nS>,<history_n>`;
  it is sent at startup and after an applied change, before the next
  payload, in both transmit modes.
  `IOT_FEATURES_DEBUG 0` suppresses the predecessor payload (S at level 1,
  D at level 2) while keeping C and X; `1` emits the predecessor and the
  selected payload from the same batch (S,D or D,F). The `C` packet also
  carries four diagnostic fields (chained coarse P/N counter deltas over the
  batch and the frequencies derived from them; conversion uses the
  double-tap reference instead). Output uses `_writestr` only — no printf,
  no runtime sanity checks.
- **trade-offs** (`tradeoffs.py`, host side): estimates RAM budget and
  per-batch compute time for the three chain configurations (acquisition
  only, + decomposition, + the features) against CPU clock
  and sampling frequency, and writes
  memory/compute plots to a directory given as the first argument
  (default `/tmp/opencode/iot_tradeoffs`). Run with the project
  environment's Python; the stage costs are engineering estimates meant to
  be replaced by measured values. The file is also split into `# %%` cells:
  running it in the VS Code interactive window draws each figure directly
  without saving it.

## Distance mode (level 3)

Select **Distance** to report signed geometric distance to the same 30 s
SVM boundary: `(w·x+b)/||w||` in the raw tonic/coastline ratio plane.
Positive is the stress side. `M,@6` packets use the I/F capture header and
status rules, with one signed distance in thousandths for valid windows.
The GUI displays **Device boundary distance**. Debug sends F then M
(inference debug sends M then I). Normalization is exported into integer
coefficients in `svm_model.h`, with no firmware floating point or square root.
All processing levels 0–4 are now implemented. The 30 s training settings
and the demonstration-only caveat for 1 s windows apply to Distance too.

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
offered as workspace signals, plus the peaks as markers) and the F feature
packets (level 2+: the device's own tonic and coastline ratios, in ×, offered
in the workspace signal table and drawn in the feature map at the bottom of
the plot column). Receivers accept the versioned `F,@4`/`X,@3` forms only.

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
(10 MHz core clock), **with the previous decomposition** (banded
`(I + λ²·D2ᵀD2)` solve and statistical peak filters, since replaced):

| Level | Batch | Processing | Transmission (normal mode) |
|---|---|---|---|
| 0 acquisition | 256 samples | 1.33 M cycles (133 ms) | 0.58 M cycles (58 ms) |
| 1 + decomposition | 256 samples | 3.48 M cycles (348 ms) | 1.02 M cycles (102 ms) |
| 2 + features | 256 samples | 3.79 M cycles (379 ms) | 0.04 M cycles (4.4 ms) |

The exponential smoothing and the peak detector only add a few shifts,
additions and comparisons per sample to the acquisition cost; they have not
been re-measured on the board yet (`iot_processing_cycles` /
`iot_transmit_cycles` hold the values over JTAG). Transmission dominates only
in debug mode, where the D packet carries two values per sample.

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
tonic/phasic components, batches up to 300 samples) or 'Feature extraction'
(level 2: F packets), 'Distance' (level 3: M packets, **Device boundary distance**)
or 'Inference' (level 4: I packets, **Device inference**).
A Debug checkbox also sends the previous
stage's packet. Only the parameters of the selected stages are shown (the
rising and falling tonic windows from Decomposition on, the peak threshold Δ
from Feature extraction on); Build writes them into `iot_config.h` and Apply
writes them to the running firmware between DMA transactions. See
`sw/gui/README.md` for the full group list.
