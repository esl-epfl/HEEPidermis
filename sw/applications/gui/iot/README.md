# gui/iot — minimal always-sleeping GSR node

A very lightweight alternative to `gui/demo`: the MCU sleeps except when a
report buffer is full. Defines provide startup settings; batch size can also change live.

## Parameters (`iot_config.h`)

| Define | Meaning | Default |
|---|---|---|
| `SYS_FCLK_HZ` | MCU clock in Hz (also sets the UART baud, `SYS_FCLK_HZ/20`). | 10000000 |
| `IOT_FS_HZ` | Sampling frequency, integer Hz (VCO refresh rate). | 10 |
| `IOT_REPORT_SAMPLES` | Startup samples per DMA half; GUI Build saves the selection; Apply batch size updates it live (1–2048). | 10 |
| `INJECTED_CURRENT_NA` | Startup injected current in nA (multiple of 40, up to 10200); the current slider updates it live. | 280 |
| `IOT_PROCESSING_LEVEL` | `0` acquisition only, `1` + decomposition/features, `2` + classification. Disabled stages compile to nothing. | 0 |

A build fails on purpose if `2 * IOT_REPORT_SAMPLES * 4` bytes do not fit in
the 16 KiB SRAM1 bank that holds the double buffer. Raw samples are 32-bit
words, so the maximum per half is `IOT_BANK_BYTES / 2 / sizeof(uint32_t)` =
2048 samples. SRAM1 is reserved at maximum capacity so resizing does not
require rebuilding.

Why 32-bit raw samples: the differential decoder register accumulates
`62 × |Δf| / fs` phase counts per refresh period (`vco_decoder.sv` computes
`decoder_cnt = p_cnt − n_cnt` over one refresh). At low sampling rates this
easily exceeds 16 bits — at `fs = 10 Hz` a 16 kHz difference is ~99k counts —
so 16-bit capture would wrap and corrupt the data. `iot_convert` compacts each
half in place to packed uint16_t conductance in nS (saturated at 65535 nS);
everything downstream — decomposition, features, UART — operates on the packed
16-bit values only.

After each transmission the CPU checks the JTAG-writable `iot_requested_samples`
and `iot_requested_current_na`. On a change it calls `dma_stop_circular(0)`,
transmits remaining completed halves, reprograms the iDAC if the current
changed (with a 10 ms settle wait), then reloads and restarts DMA with the new
size. Every batch is acquired and converted with one consistent current and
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
  half in place to conductance
  with the stored VCO LUT (`G_nS = I_nA × 10^6 / ΔµV`).
- **decompose / features / classify**: placeholders for the tonic/phasic
  decomposition, feature extraction and classification stages; each is its own
  module and is not compiled below its `IOT_PROCESSING_LEVEL`.
- **transmit** (`transmit.c`): GPIO 0 goes high before the first byte of every
  transmission and drops after the last one. Each batch sends
  `C,<mode>,<current_code>,<fs_hz>,<report_samples>` followed by
  `S,<g0_nS>,<g1_nS>,...` (see `sw/gui/PROTOCOL.md`). While the
  batch-size-dependent conductance is under investigation, the `C` packet
  also carries four diagnostic fields (chained coarse P/N counter deltas
  over the batch and the frequencies derived from them; the conversion uses
  the double-tap reference instead) so a capture at several batch sizes
  shows whether the chained reference or the decoder CNT
  path carries the dependence. Output uses `_writestr`
  only — no printf, no runtime sanity checks.

## Build and run

```sh
make jtag_build PROJECT=gui/iot
```

The GSR linker config (small heap/stack, no debug memory, `.gsr_dlc_buffer`
in SRAM1) is generated for every `gui/*` project. The desktop GUI can build
this application and parse its packets as batch conductance plus optional
batch markers.

## GUI controls (`gui.json`)

`gui.json` next to this file tells the desktop panel which control groups the
application uses; the rest are hidden when `gui/iot` is selected. This
application declares `sampling`, `current`, `batch_buffer`, `visualization`, `decomposition`
and `serial` — there is no dLC, no separate P supply rate, no difference-mode
selector (hardware P−N only) and no P/N voltage stream for movement
screening. See `sw/gui/README.md` for the full group list.
