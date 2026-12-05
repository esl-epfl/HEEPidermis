# Minimal GSR IoT acquisition

Hardware P−N acquisition, no dLC, integer LUT conversion to nS, and ASCII UART
batches. Processing level `0` is acquisition; levels `1` (features) and `2`
(inference) are reserved and deliberately fail compilation until implemented.
No request validation, range checks, clamping, retries, or acquisition diagnostics.

## Build and load

From the repository root, with the RISC-V toolchain configured:

```sh
make app PROJECT=gsr/iot BOOT_MODE=jtag RISCV_XHEEP="$HOME/tools/riscv/2022.01.17/rv32imc"
```

The app has its own `linker/link.ld` and small `app.mk`, reading the existing
X-HEEP runtime/drivers without building or generating anything inside
`hw/vendor/`. Outputs are in `build/gsr-iot/` and copied to `build/sw/app/`.
Load `build/gsr-iot/main.elf` through JTAG, or load the SRAM image through SPI.
The normal `sw/build` symlink and other applications' linkers are not touched.
This linker is for SRAM execution, not flash boot. Set the physical chip clock
to **10 MHz**; UART is **500000 baud, 8N1**.

Build overrides use the existing space-separated `CDEFS` argument, for example:

```sh
make app PROJECT=gsr/iot BOOT_MODE=jtag RISCV_XHEEP="$HOME/tools/riscv/2022.01.17/rv32imc" \
  CDEFS="GSR_DEFAULT_IDAC_CODE=20 GSR_DEFAULT_SAMPLING_FREQUENCY_HZ=1000 GSR_DEFAULT_REPORTING_SAMPLES=1000 GSR_BUFFER_CAPACITY_SAMPLES=4096"
```

Defaults: current code **20** (800 nA), **1000 Hz**, **1000 samples/report**.
`GSR_SYSTEM_CLOCK_HZ` and `GSR_PROCESSING_LEVEL` are also compile-time settings.
Calibration defaults match the demo: IREF1 255, VREF 1023, iDAC1 15.

## Fixed SPI memory interface

Six little-endian, aligned **volatile 32-bit words** are defined in
`gsr_parameters`. The linker reserves the entire `0x3fe0..0x3fff` block.

| Address | C member | Unit / ownership |
| --- | --- | --- |
| `0x00003fe0` | `requested.idac_code` | 40 nA/code; SPI writes |
| `0x00003fe4` | `requested.sampling_frequency_Hz` | integer Hz; SPI writes |
| `0x00003fe8` | `requested.reporting_samples` | samples per half/window; SPI writes |
| `0x00003fec` | `current.idac_code` | applied code; CPU writes, SPI reads |
| `0x00003ff0` | `current.sampling_frequency_Hz` | applied Hz; CPU writes, SPI reads |
| `0x00003ff4` | `current.reporting_samples` | applied samples/window; CPU writes, SPI reads |

The CPU rereads requests at window boundaries; it updates current words after
issuing the corresponding hardware writes. There is no readback verification
or atomic multiword commit protocol. The SPI master owns request validity and
write timing; keep requests stable until the corresponding current words agree.
Write only requested words. Packets use the completed half's saved configuration,
never a newly requested configuration.

Current/rate changes briefly pause refresh and seed a new decoder baseline without
notifying DMA. The next integration interval uses only the new settings; these
changes do not rearm DMA. Changes must be serviced before the next sample trigger.

## DMA and sleep

Channel 0 reads the low **16 bits** of the hardware P−N register, triggered by VCO
data-ready, into contiguous `uint16_t` storage at `0x4000`. Circular transaction
length is `2 * current.reporting_samples`, with a window interrupt every
`current.reporting_samples` writes. Only window interrupts are enabled normally.
The vendored DMA compares a zero-based counter before incrementing, so its
`WINDOW_SIZE` register is programmed with **samples − 1**. Zero disables windows,
so the SPI master must supply at least **2 samples/window**.

The CPU converts/transmits the completed half while DMA fills the other, then
uses race-safe `WFI`. It stays awake during the existing blocking `_writestr`.
This is CPU sleep, not power-gating: acquisition peripherals and RAM stay active.

A size request is examined after the first half, when there is still time to
switch circular mode to linear. DMA finishes the second half at the old length.
The CPU sends that final old half, then starts a new circular transaction with
the latest requests. A transaction-done interrupt is enabled only while draining,
so completion waits can sleep. Size changes may therefore be delayed by several
windows and insert an acquisition gap. Other requests are deferred while draining.

Both buffers reserve `2 * GSR_BUFFER_CAPACITY_SAMPLES * sizeof(uint16_t)` bytes;
default capacity is **4096 samples/half**, using the full 16 KiB SRAM1. Compilation
fails if the reservation exceeds the bank or the default reporting count exceeds
one half. Runtime size requests are **not checked**. SRAM0 holds code, LUT, runtime
state, a 1 KiB stack and a 64-byte runtime heap reservation; the app allocates no
dynamic memory and creates no separate converted-data buffer.

## Conversion assumptions: the SPI master is responsible

- Both VCOs are enabled: the decoder performs P−N in hardware.
- P is assumed to be **800000 uV**, whose nominal LUT frequency is **1051710 Hz**.
- The stored 25-point VCO table matches `sw/external/lib/sdk/VCO/VCO_sdk.c`.
- Sampling Hz must divide `GSR_SYSTEM_CLOCK_HZ`; refresh uses clock/Hz − 1.
- The **full differential count must fit unsigned 16 bits**. Halfword DMA truncates
  the 32-bit decoder register; it does not rescale it. The 1000 Hz default permits
  the nominal nonnegative differential range; do not reuse the demo's 10 Hz
  blindly with this 16-bit format.
- Reconstructed N must lie inside the LUT and produce a nonzero voltage drop.
  Current code must be a valid iDAC code. No lead-off/overflow/division checks.
- Conversion plus UART transmission must finish before DMA returns to that half.
  The master must choose rates compatible with CPU/serial throughput. No overrun
  detection or recovery is added.

The conversion is integer arithmetic:

```text
difference_frequency_Hz = difference_counts * sampling_frequency_Hz / 62
n_frequency_Hz = 1051710 - difference_frequency_Hz
voltage_drop_uV = 800000 - interpolate_LUT(n_frequency_Hz)
conductance_nS = idac_code * 40 * 1000000 / voltage_drop_uV
```

Only calculation temporaries widen; acquired storage stays 16-bit. The current
numerator uses 64 bits because valid iDAC codes can exceed a 32-bit product.

## UART

Each batch is a header, then exactly `sample_count` decimal integer-nS lines:

```text
mode,idac_code,sampling_frequency_Hz,sample_count
conductance_nS
conductance_nS
...
```

`mode` is the processing level (`0`); P−N hardware mode is fixed. Report period
in seconds is `sample_count / sampling_frequency_Hz`, not an extra stored control.
GPIO **0** goes high before the header and stays high through the last newline's
physical transmission. There are no startup banners, checksums or end markers.

Run the single sniffer with the project's conda interpreter (pyserial is already
listed in `sw/gui/requirements.txt`):

```sh
~/anaconda3/envs/heepidermis/bin/python sw/applications/gsr/iot/sniff_uart.py /dev/ttyUSB2
```

It synchronizes to the next comma-separated header if attached mid-batch, prints
the original packet format to stdout, and exits with Ctrl+C. Use `--baud` if the
compiled clock differs. No GUI integration or extra analysis dependencies.
