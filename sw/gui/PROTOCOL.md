# HEEPidermis packet format

This document describes the packets sent by HEEPidermis firmware to the GUI:
the transmission modes, packet fields, and rules for reconstructing the signal.
P and N are the two VCO channels; the measured voltage drop is P minus N.

## Authoritative gui/iot contract (revision 3)

This section supersedes older gui/iot descriptions below; demo packets retain
their layouts. All packets are newline-terminated ASCII decimal fields.

| Processing level | Normal payload | Debug payloads, in order |
|---|---|---|
| 0 acquisition | S | S |
| 1 acquisition + decomposition | D | S, D |
| 2 acquisition + decomposition + features | F | D, F |
| 3 distance to inference boundary | M | F, M |
| 4 acquisition + decomposition + features + inference | I | M, I |

C metadata is emitted per batch in both modes. Settings are announced at
startup and after an applied change, before payload selection, as
`X,@3,level,shift_up,shift_down,peak_delta,history_n`. The shifts (0–15) set
the tonic windows, 2^shift samples, while rising/falling; peak_delta is in nS;
history_n is the number of previous windows the level-2 ratios compare with
(1–8); all are uint32. Demo `X,cycle_count,buffer_events` has no version
marker. Demo D has a numeric second field, never `@1`.

```
S,@1,batch_id,end_ms,fs_hz,current_code,value_count,g0,...
D,@2,batch_id,end_ms,fs_hz,current_code,value_count,t0,p0,...[,peak_count,i0,...]
F,@4,batch_id,end_ms,fs_hz,current_code,sample_count,status,value_count[,tonic_ratio_milli,coast_ratio_milli,tonic_ns,coast_ns]
I,@5,batch_id,end_ms,fs_hz,current_code,sample_count,status,value_count[,class]
```

- S layout is unchanged. S values and D tonic are uint16 nS; D phasic is
  int32 nS (conductance minus saturated tonic). S value_count equals
  acquisition samples; D value_count is twice the processed sample count.
  An invalid/skipped S or D has value_count 0 and no values: it is not an
  empty successful batch. C supplies its acquisition count. A valid D also
  carries the batch's confirmed phasic peaks: their count, then one signed
  batch-relative sample index per peak maximum (negative = an earlier batch).
- F is explicitly **@4** (per-window device features; it replaced `F,@3`'s
  raw peak sums, which receivers no longer accept). sample_count is the
  acquisition length, not the number of feature values. All header numbers
  except end_ms are uint32; end_ms is uint64 milliseconds since device timer
  startup, truncated from capture cycles at DMA completion ISR (interrupt
  latency applies), never processing/transmission/arrival time.
- batch_id increments per observed DMA completion, wraps modulo 2^32, resets
  on boot and continues across settings changes. Missing IDs are gaps, not
  zero results. Receivers start a new timing segment after restart. Debug
  pairs carry identical batch_id/end_ms/fs_hz/current_code. Sample i's time
  is end_ms/1000 - (sample_count-1-i)/fs_hz; inter-device clocks are not synced.
- fs_hz is integer Hz; current_code is the iDAC setting (40 nA per step).
- F status: **0 valid**, **3 invalid processing/input** (including
  conversion failure), **4 capture overwritten**; 1 (too short) and 2 (over
  capacity) are reserved from earlier firmware and no longer produced.
  Nonzero status requires value_count=0 and no feature values. Status 0
  requires value_count=4: uint32 tonic ratio and uint32 coastline ratio, both
  in thousandths (1000 = unchanged) against the mean of the previous
  history_n windows, then the raw window values they were computed from —
  uint16 tonic (nS) and uint32 coastline (nS, the window's sum of
  |g[i] − g[i−1]|). The ratio history restarts whenever the processing
  settings change or a batch is invalid.
- Exactly one F result is emitted for each batch handled at level 2, even
  when processing is skipped. DMA completions lost before the CPU handles
  them are represented by ID gaps; firmware cannot reconstruct their data.
  Invalid acquisitions must not be plotted as valid S/D samples.
- One-sample reports use a two-word hardware DMA window and retain its last
  sample (zero disables the window interrupt). Their cadence is at most fs/2;
  timestamp gaps are intentional. For N >= 2, the terminal count is N-1.
- Receivers must validate version, exact payload count, status and signed
  ranges. Unknown versions/statuses are not valid feature results. Legacy
  unversioned F may be accepted only as legacy data without capture identity.

Ratios compare each window with the mean of the previous history_n windows as
1000·(k·current + 1)/(sum + 1) (k = history_n, the +1 keeps an all-zero
coastline at 1000). The first window after a restart reports 1000/1000. The
tonic is the device's dual-rate exponential mean (SES, Q16 fixed point); the
coastline is continuous across batches except across restarts and invalid
batches. These are the classifier's features: the GUI plots them directly and
its live inference classifies them as-is (no host re-extraction) when a model
trained on them is loaded. See the firmware README for fixed-point
approximation and hardware diagnostic procedures.

## 1. Transmission modes

### Raw samples or dLC events

| Transmission | What is sent | How the GUI obtains the signal |
|---|---|---|
| **Raw** (`dlc_enabled = 0`) | An `A` configuration packet, followed by `R` sample packets. | Decode each sample independently using its frequencies and, in modes 0/1, its differential count. |
| **Digital level crossing (dLC)** (`dlc_enabled = 1`) | `A` configuration, `B` decoder initialization, then `D` event packets. `R` samples are sent only when **Compare raw conductance** is checked; `H` reports liveness and `X` reports buffer loss. | Start from the level in `B` and accumulate the signed level changes in `D`. This requires an uninterrupted event sequence. |

With dLC, a sample can produce no events, one event, or several events. One
`D` packet contains a burst of event bytes; it is not necessarily one crossing.

The GUI sends `C=0\n` / `C=1\n` over UART to disable/enable raw comparison
without resetting the dLC decoder. Firmware acknowledges with
`[i] dLC raw comparison: 0` / `1`. The build default is
`GSR_DLC_COMPARE_RAW=0`; the GUI saves the checkbox into this define when
building and reapplies it when acquisition starts. Raw mode always sends `R`.

### Where P−N is calculated

The `mode` field selects where the difference is formed. This is separate from
the raw/dLC transmission choice above.

| `mode` | GUI name | How the difference is formed | Supported transmission |
|---|---|---|---|
| `0` | Hardware P−N | Read the hardware differential-counter register. P and N use the same sampling rate. | Raw or dLC |
| `1` | Chip software P−N | Firmware computes the difference from P/N frequencies and expresses it in phase counts. P may use an independent integration rate. | Raw or dLC |
| `2` | GUI P−N | Transmit both frequencies; the GUI converts them to voltages and subtracts them. | Raw only |

In modes 0 and 1, enabling dLC sends the selected differential count through
the hardware dLC encoder. In mode 2, the differential-count field in `R` is
zero and is ignored by the GUI.

## 2. How a packet is formed

Each UART packet is **one ASCII line**:

```text
TYPE,field_1,field_2,...,field_n\n
```

- `TYPE` is one letter: `A`, `R`, `B`, `D`, `H`, `X` (demo) or `C`, `S`, `D`, `F`, `X` (gui/iot). IoT D/X carry `@1`; demo D/X have numeric second fields. IoT F carries `@2`.
- Fields are comma-separated decimal integers or explicit version markers,
  including a leading minus sign for signed values. The final field of demo
  `D` is the exception: hexadecimal bytes.
- `\n` terminates the packet. There is no length prefix or packet checksum.
- Numbers are text, so there is no multi-byte integer endianness to decode.
- In a `D` payload, each pair of hex characters represents one event byte,
  in transmission order: `2501` means bytes `0x25`, then `0x01`.
- Firmware messages beginning with `[i]` are informational text, not sample packets.

The tables below describe the **current firmware format**. All listed fields
are present. Field positions start at 1, immediately after the type letter.

### Packet overview

| Type | Purpose | Fields after the type, in wire order |
|---|---|---|
| `A` | Acquisition configuration | `mode, MCU_Hz, signal_rate_mHz, supply_rate_mHz, current_nA, idac_code, cycle_count, dlc_enabled` |
| `R` | Raw/reference sample | `sample_number, cycle_count, current_nA, idac_code, P_Hz, N_Hz, P_coarse, N_coarse, P_fine, N_fine, difference_phase_counts, difference_rate_Hz, valid` |
| `B` | Initialize/reseed dLC decoding | `MCU_Hz, signal_rate_mHz, log2_width, time_bits, discard_bits, initial_signed_level, P_Hz, current_nA, idac_code, cycle_count, mode, supply_rate_mHz, buffer_events` |
| `D` | dLC event burst | `packet_sequence, cycle_count, current_nA, idac_code, P_Hz, N_Hz, event_bytes_in_hex` |
| `H` | dLC heartbeat/reference update | `cycle_count, P_Hz, N_Hz, current_nA, idac_code` |
| `X` | dLC buffer-loss notification | `cycle_count, buffer_events` |
| `C` | Batch metadata (gui/iot) | `mode, current_code, fs_hz, report_samples[, p_cycles, n_cycles, p_hz, n_hz]` |
| `S` | Conductance batch (gui/iot) | `@1,batch_id,end_ms,fs_hz,current_code,count,g0_nS,...` (legacy value-only lines also accepted) |
| `D` | Decomposition batch (gui/iot, level 1) | `@2,batch_id,end_ms,fs_hz,current_code,count,t0_nS,p0_nS,...[,peak_count,i0,...]` — interleaved tonic/phasic, count = 2× samples, then the batch's confirmed peaks |
| `F` | Window features (gui/iot, level 2) | `@4,batch_id,end_ms,fs_hz,current_code,sample_count,status,value_count[,tonic_ratio_milli,coast_ratio_milli,tonic_ns,coast_ns]` |
| `I` | Window inference (gui/iot, level 4) | `@5,batch_id,end_ms,fs_hz,current_code,sample_count,status,value_count[,class]` (0 = not stress, 1 = stress) |
| `X` | Processing settings identifier (gui/iot) | `@3,level,shift_up,shift_down,peak_delta,history_n` — startup/change announcement |

## 3. Packet fields

### A — Acquisition configuration

Sent when acquisition is configured, including startup and configuration changes.
The GUI uses it to establish the mode, rates, current, and cycle-counter timebase.

| Position | Entry | Meaning / units |
|---|---|---|
| 1 | `mode` | `0` hardware, `1` chip software, `2` GUI P−N. |
| 2 | `MCU_Hz` | MCU clock frequency, in Hz. Used to convert cycle counts to seconds. |
| 3 | `signal_rate_mHz` | Signal/N sampling rate, in millihertz; divide by 1000 for Hz. |
| 4 | `supply_rate_mHz` | Effective P integration rate, in millihertz. |
| 5 | `current_nA` | Injected current, in nA. |
| 6 | `idac_code` | Hardware current-register readback; expected to equal `current_nA / 40`. |
| 7 | `cycle_count` | Unsigned 32-bit MCU cycle timestamp. |
| 8 | `dlc_enabled` | `0` raw transmission; `1` dLC enabled. |

Example: mode 1, 10 MHz MCU, 10 Hz N and P sampling, 120 nA current, dLC enabled:

```text
A,1,10000000,10000,10000,120,3,1000000,1
```

### R — Raw/reference sample

Carries both channel readings and the differential count. With dLC enabled,
this packet updates the reference readings; it does not reset the dLC level.

| Position | Entry | Meaning / units |
|---|---|---|
| 1 | `sample_number` | Acquisition sample index; may skip while dLC raw comparison is disabled. |
| 2 | `cycle_count` | MCU cycle timestamp for this sample. |
| 3 | `current_nA` | Injected current, in nA. |
| 4 | `idac_code` | Hardware current-register readback. |
| 5 | `P_Hz` | P frequency calculated by firmware, in Hz. |
| 6 | `N_Hz` | N frequency calculated by firmware, in Hz. |
| 7 | `P_coarse` | Raw P coarse-counter register reading. |
| 8 | `N_coarse` | Raw N coarse-counter register reading. |
| 9 | `P_fine` | Raw P fine-phase register bit pattern, printed as a decimal integer. |
| 10 | `N_fine` | Raw N fine-phase register bit pattern, printed as a decimal integer. |
| 11 | `difference_phase_counts` | Signed P−N phase count in modes 0/1; zero placeholder in mode 2. |
| 12 | `difference_rate_Hz` | Rate used to scale the differential count into Hz; at least 1 Hz, including sub-Hz transmission. |
| 13 | `valid` | `1` if both reported frequencies are within the firmware's valid VCO band; otherwise `0`. |

The coarse/fine fields preserve the register readings for inspection. They are
not voltages; in particular, the fine register is not a decimal fractional part.
The GUI uses the already-decoded `P_Hz` and `N_Hz` fields.

### B — dLC initialization

Establishes the absolute starting level and the event-byte layout. A new `B`
resets the decoder's accumulated ticks and expected `D` sequence number to zero.

| Position | Entry | Meaning / units |
|---|---|---|
| 1 | `MCU_Hz` | MCU clock frequency, in Hz. |
| 2 | `signal_rate_mHz` | Signal sampling rate, in millihertz. |
| 3 | `log2_width` | Level width exponent, 0–15: one level is `2^log2_width` scaled counts. |
| 4 | `time_bits` | Number of event-byte bits allocated to elapsed ticks, 1–6. |
| 5 | `discard_bits` | Number of low input bits discarded before encoding, 0–15. |
| 6 | `initial_signed_level` | Signed absolute level from which event changes accumulate. |
| 7 | `P_Hz` | Initial P reference frequency. Subsequent `R`, `D`, and `H` packets update it. Hardware-mode initialization can report zero before a reading is available. |
| 8 | `current_nA` | Injected current, in nA. |
| 9 | `idac_code` | Hardware current-register readback. |
| 10 | `cycle_count` | MCU timestamp anchoring this decoder initialization. |
| 11 | `mode` | `0` hardware or `1` chip software; `2` is not allowed. |
| 12 | `supply_rate_mHz` | Effective P integration rate, in millihertz. |
| 13 | `buffer_events` | Maximum event bytes buffered for one input, 1–1024. |

### D — dLC event burst

| Position | Entry | Meaning / units |
|---|---|---|
| 1 | `packet_sequence` | Starts at zero after `B`; increments once per `D` packet, not per event byte. |
| 2 | `cycle_count` | MCU timestamp. Chip-software mode uses the corresponding `R` sample's timestamp; hardware mode timestamps the completed burst at output. |
| 3 | `current_nA` | Injected current, in nA. |
| 4 | `idac_code` | Hardware current-register readback. |
| 5 | `P_Hz` | P reference frequency, in Hz. |
| 6 | `N_Hz` | Measured N frequency, in Hz, retained for comparison with the reconstructed value. |
| 7 | `event_bytes_in_hex` | Consecutive two-character hex bytes, without `0x` prefixes or separators. One to `buffer_events` bytes. |

The event-byte layout is defined in section 4. Missing or out-of-order sequence
numbers invalidate reconstruction: later deltas cannot recover the missing level.

### H — Heartbeat

Updates the reference frequencies and reports liveness without changing the
accumulated dLC level. Firmware emits these approximately once per second while
dLC is active and usable fresh readings are available.

| Position | Entry | Meaning / units |
|---|---|---|
| 1 | `cycle_count` | MCU cycle timestamp. |
| 2 | `P_Hz` | Latest P reference frequency, in Hz. |
| 3 | `N_Hz` | Latest measured N frequency, in Hz. |
| 4 | `current_nA` | Injected current, in nA. |
| 5 | `idac_code` | Hardware current-register readback. |

### X — Event-buffer loss

Sent when one input produces more events than the configured buffer can hold.
The GUI marks the affected reference sample as lost and discards its decoder;
firmware reconfigures and sends a new initialization before decoding resumes.

| Position | Entry | Meaning / units |
|---|---|---|
| 1 | `cycle_count` | MCU timestamp associated with the overflow. |
| 2 | `buffer_events` | Buffer capacity that was exceeded, **not** the number of lost events. |

### C — Batch metadata (gui/iot)

The `gui/iot` application sends one `C` packet before every data batch,
independently of debug selection. S, D or F capture headers identify the batch;
receivers must not require S for batch markers. A `C` *packet* starts with `C,`; it is
unrelated to the `C=<0/1>` command the GUI sends *to* the device.

| Position | Entry | Meaning / units |
|---|---|---|
| 1 | `mode` | Processing level: `0` acquisition, `1` + decomposition, `2` + features. Levels 3 (distance to inference boundary) and 4 (inference) are reserved. |
| 2 | `current_code` | iDAC code; current in nA is `code × 40`. |
| 3 | `fs_hz` | Sampling frequency, integer Hz. |
| 4 | `report_samples` | Samples per report buffer (one `S` batch). |
| 5 | `p_cycles` | Chained coarse P counter delta across the batch (read at consecutive batch boundaries). Diagnostic. |
| 6 | `n_cycles` | Chained coarse N counter delta across the batch. Diagnostic. |
| 7 | `p_hz` | P reference frequency used by the conversion, measured with a double-tap: two latched reads straddling one refresh, so its integration time equals a single sample's. Diagnostic. |
| 8 | `n_hz` | Frequency derived from `n_cycles` alone (no wrap disambiguation). Diagnostic. |

Fields 5–8 instrument the batch-size-dependent conductance under
investigation. The conversion uses the double-tap `p_hz`, whose integration
is one refresh regardless of batch size, so a residual batch-size dependence
in the conductance cannot come from the P reference; `p_cycles`/`n_cycles`
report the chained batch-integrated view for comparison.

### S — Conductance batch (gui/iot)

One packet per report buffer, carrying the already-converted conductance of
each acquired sample in nanosiemens (uint16_t, saturated at 65535 nS).
Current firmware sends a self-contained timing header:

```text
S,@1,batch_id,end_ms,fs_hz,current_code,count,g0_nS,...\n
```

`@1` identifies this format. `batch_id` is a uint32 DMA-completion sequence
(wraps modulo 2^32, resets on boot, continues across batch-size changes).
`end_ms` is the 64-bit hardware timer captured by the DMA window interrupt,
converted to milliseconds since timer startup. It precedes conversion and
transmission; interrupt latency sets its timing accuracy. `fs_hz`, current
code (40 nA/step), and count are repeated so losing `C` cannot misinterpret `S`.
The received sample count must match `count` exactly.

Each GUI source independently anchors its first batch to its own receipt
time, then uses device capture-time differences. When a batch directly
follows the previous one (next `batch_id`, interval at most 1.5× the nominal
batch duration), its samples are spread evenly between the previous and the
current batch end, because the real sampling rate can differ slightly from
`fs_hz`; otherwise (first batch, after a gap) they use 1/fs spacing back from
the batch end. `D` samples of a debug batch reuse the span of its `S` packet.
Missing batches leave gaps; batch-size changes do not compress time. Arduino
never reads HEEPidermis panel data. Absolute cross-transport alignment still
has an initial latency offset (BLE buffering is not clock synchronization);
batch IDs identify matching acquisitions without assuming identical arrival
times. Firmware restarts start a new plot segment.

Legacy `S,g0,...` is still accepted. Without capture metadata its batches are
placed back to back, so lost batches are not visible.

| Position | Entry | Meaning / units |
|---|---|---|
| 1 | `@1` | Timing format marker. |
| 2 | `batch_id` | DMA completion sequence. |
| 3 | `end_ms` | Capture end, device milliseconds. |
| 4..6 | `fs_hz,current_code,count` | Sampling rate, current, batch length. |
| 7.. | `g_nS` | Sample conductance in nS, oldest first. |

### D — Decomposition batch (gui/iot, processing level 1)

One packet per decomposed batch. In debug transmit mode it follows the `S`
packet of the same batch; in payload-only mode the `D` header is the only
timing source. The header is the same `@1` capture format as `S`, but `count`
is the number of component values that follow — **twice** the decomposed
sample count, because tonic and phasic are interleaved (oldest sample first,
each pair `tonic_nS,phasic_nS`). A valid batch then carries the batch's
confirmed phasic peaks: their count, then one signed batch-relative sample
index per peak maximum (negative = the maximum lies in an earlier batch):

```text
D,@2,batch_id,end_ms,fs_hz,current_code,count,t0_nS,p0_nS,t1_nS,p1_nS,...,peak_count,i0,...
```

Tonic is the device's exponential moving mean of the conductance in nS
(2^shift-sample windows, see `X`), in the same 0–65535 range as `S`;
phasic = conductance − tonic is signed decimal
(e.g. `-42`). Skipped/invalid decomposition has count 0 and no components
(and no peaks). The GUI stamps each valid pair like an
`S` sample of the same batch and offers the components as the **Device tonic
component** / **Device phasic component** signals; the peak indices become
**Device peaks** markers on the same time axis.

BLE line length: a worst-case D line is approximately 64 + 13·N characters
(about 4 kB at N=300), and the longest S line (N=2048) about 12.4 kB. The
Arduino forwarder (FW 1.2) and its `protocol.py` accept lines up to 13312 bytes;
the direct UART serialization is streamed and has no fixed line buffer.

### F — Window features (gui/iot, processing level 2)

Use the authoritative `F,@4` header/status/count contract above. Exactly one
result per handled batch, valid or invalid, follows D in debug mode; normal
mode emits F alone after metadata. Both modes use capture end, never receipt
time. Only status 0 has the following four payload values — the classifier's
features, computed by the device itself:

| Position | Entry | Meaning / units |
|---|---|---|
| 1 | `tonic_ratio_milli` | Tonic at the window's end divided by the mean of the previous `history_n` windows' tonics, in thousandths (1000 = unchanged; saturated uint32). |
| 2 | `coast_ratio_milli` | The same ratio for the coastline — the window's sum of \|g[i] − g[i−1]\| in nS — against the mean of the previous windows' coastlines. |
| 3 | `tonic_ns` | Tonic at the end of this window, nS (uint16). |
| 4 | `coast_ns` | Coastline over this window, nS (uint32). |

The history restarts whenever the processing settings change or a batch is
invalid; the first window after a restart reports 1000/1000. The GUI plots
the ratios directly (units ×, 1 = unchanged) and, when a classification model
trained on these two features is loaded, classifies them as-is: the device
computed the features, the GUI only runs the SVM. At levels 0/1 the GUI
performs the missing steps itself (raw samples or the D decomposition, using
a host mirror of the firmware's own code).

### M — Boundary distance (gui/iot, processing level 3)

`M,@6,<batch_id>,<end_ms>,<fs_hz>,<current_code>,<sample_count>,<status>,<value_count>[,<distance_milli>]`

Same capture header and status rules as I/F: status 0 carries one signed
int32 value, otherwise zero values. Distance is `(w·x+b)/||w||` in the raw
two-ratio feature plane (1 = unchanged), transmitted in thousandths.
Positive is the stress side, negative the not-stress side. Coefficients
include the fitted scaler and decision threshold, and inputs use the same
1000× cap as inference. Integer rounding may report zero very near the boundary.
The GUI offers **Device boundary distance**. Debug sends F then M at level 3,
and M then I at level 4, using the same capture identity for both packets.

### I — Window inference (gui/iot, processing level 4)

Same header, status codes and timing rules as `F,@4`. Exactly one result per
handled batch; in debug mode it follows the F packet of the same batch.
Status 0 carries value_count=1 and one value, the class computed on the
device by a linear SVM over the two F ratios: **0 = not stress**,
**1 = stress**. Nonzero status carries value_count=0 and no value.

```text
I,@5,<batch_id>,<end_ms>,<fs_hz>,<current_code>,<sample_count>,<status>,<value_count>[,<class>]
```

The decision boundary is compiled into the firmware from
`sw/applications/gui/iot/svm_model.h` (generated by
`sw/classification/tools/train_device_ratios.py`). The GUI offers the class
as the **Device inference** signal.

### X — Processing settings identifier (gui/iot, processing level ≥ 1)

One-shot packet sent at startup and before the first data packet computed with
new processing settings after a live (JTAG) parameter change, so the GUI can
attribute the following values to the right settings. Unrelated to the demo's
dLC buffer-loss `X` packet. The values mirror the applied configuration: the
rising and falling tonic window shifts (window 2^shift samples), the peak
threshold (nS), and the number of windows the level-2 ratios compare with:

```text
X,@3,<level>,<shift_up>,<shift_down>,<peak_delta>,<history_n>
```

## 4. How a dLC event byte is formed

Let `T = time_bits` from `B`. Each byte contains:

```text
Most significant bit                         Least significant bit
+-------------------+----------+----------------------------------+
| elapsed ticks: T  | sign: 1  | magnitude: 7 − T bits             |
+-------------------+----------+----------------------------------+
```

| Entry | Extraction from byte `b` | Interpretation |
|---|---|---|
| `dt` | `b >> (8 − T)` | Ticks added to the accumulated event clock. |
| `sign` | `(b >> (7 − T)) & 1` | `0` increases the level; `1` decreases it. |
| `magnitude` | `b & (2^(7 − T) − 1)` | Number of levels changed; this is sign-magnitude, not two's complement. |

For every byte, in order:

```text
ticks = ticks + dt
level = level + (magnitude if sign == 0 else −magnitude)
```

| Event | Encoding | Effect |
|---|---|---|
| Level crossing | Nonzero magnitude | Change the level by the signed magnitude. |
| Time overflow | Zero magnitude | Advance ticks without changing the level. Not an amplitude interpolation point. |
| Amplitude continuation | Nonzero magnitude with `dt = 0` | Continue a large change that did not fit in one byte, without advancing ticks. |

**Example with `time_bits = 4`:** the layout is `[dt:4][sign:1][magnitude:3]`.

| Hex byte | Bits | Decoded effect |
|---|---|---|
| `25` | `0010 0 101` | Advance 2 ticks, increase 5 levels. |
| `1b` | `0001 1 011` | Advance 1 tick, decrease 3 levels. |
| `f0` | `1111 0 000` | Advance 15 ticks, no level change (time overflow). |
| `07` | `0000 0 111` | Increase 7 levels at the same tick (amplitude continuation). |

Thus a `D` payload of `2501` increases the level by 5, then by 1, while
advancing only 2 ticks in total.

## 5. Reconstructing and interpreting the signal

### Raw transmission

Let `V(f)` be the GUI's inverse nominal VCO transfer curve: frequency in Hz
to voltage in µV.

| Mode | Reconstruction from an `R` packet |
|---|---|
| `0` or `1` | `difference_Hz = difference_phase_counts × difference_rate_Hz / 62`; `N_reconstructed = P_Hz − difference_Hz`; `delta_uV = V(P_Hz) − V(N_reconstructed)`. |
| `2` | `delta_uV = V(P_Hz) − V(N_Hz)`. No dLC decoding is involved. |

The factor 62 is the number of VCO phase counts per oscillator cycle.

### dLC transmission (modes 0 and 1)

Initialize `level` from `B`, then apply every event byte in each `D`:

```text
decoder_rate_Hz = max(1, signal_rate_mHz / 1000)
difference_Hz = level × 2^(log2_width + discard_bits) × decoder_rate_Hz / 62
P_reconstructed = P_Hz
N_reconstructed = P_Hz − difference_Hz
delta_uV = V(P_reconstructed) − V(N_reconstructed)
```

Current packets use **P as the reference**; there is no reference-selector bit
in `B`. The reported `N_Hz` remains a separate measured reading, rather than
replacing the reconstructed N value.

For display and analysis, amplitude changes provide the interpolation points:
ZOH holds each value, Linear joins points, Quadratic fits degree-two curves,
and Spline uses a natural cubic spline. Equal-time points keep the final
cumulative value. Time-overflow bytes do not add amplitude points.

### Time, conductance, and validity

- **Time:** `elapsed_s += ((cycle_count − previous_cycle) mod 2^32) / MCU_Hz`.
  `A`/`B` anchor the cycle timebase to host elapsed time. The current GUI stores
  decoded events at their enclosing `D` packet's timestamp; the event decoder
  also accumulates the `dt` ticks described above.
- **Conductance:** `G_uS = (current_nA / 1000) × 10^6 / (delta_uV − offset_uV)`.
  The optional offset is a measured voltage correction. A nonpositive current
  or corrected voltage drop produces no conductance value.
- **Validity:** respect `R.valid`, check `idac_code = current_nA / 40`, and
  require usable measured/reconstructed frequencies within 24,000–1,051,710 Hz.
  A buffer-loss notification or broken dLC sequence prevents continuous
  reconstruction until the decoder is initialized again.

## Compatibility and implementation references

Older recordings may omit `idac_code` or the trailing `B` configuration fields.
Early `B` formats use N as the reference instead of P. The GUI also accepts
the legacy four-number line `sample_number,P_Hz,N_Hz,current_nA`. These are
compatibility formats; the tables above specify what current firmware emits.

- Firmware packet generation: [`acquisition_demo.h`](../applications/gui/demo/acquisition_demo.h) and [`dlc_demo.h`](../applications/gui/demo/dlc_demo.h); the `C`/`S` batch packets come from [`transmit.c`](../applications/gui/iot/transmit.c).
- GUI packet parsing: [`sdk/heepidermis/panel.py`](sdk/heepidermis/panel.py), `_handle_acquisition_line` and `_handle_dlc_line`. The Arduino source decrypts the lines in [`sdk/arduino/panel.py`](sdk/arduino/panel.py) and decodes them with the same handlers (`PacketHistory`).
- Event-byte decoding: [`sdk/heepidermis/acquisition.py`](sdk/heepidermis/acquisition.py), `DLCDecoder`.
