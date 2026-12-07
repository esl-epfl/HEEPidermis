#!/usr/bin/env python3
#In[]:
"""Memory/compute trade-offs of the gui/iot processing chain.

The device has two 16 KiB RAM banks with a fixed split: SRAM0 holds the
firmware code, constants and the small runtime state, SRAM1 holds every
large static array — the DMA double buffer with the raw samples and, when
features are compiled in, the decomposition and detector scratch too. What
is left in SRAM1 for the buffer decides the batch size range; the CPU
frequency decides how small a batch can still be processed inside its own
acquisition deadline. This script draws that trade-off for the three chain
configurations we care about:

    1. acquisition only
    2. acquisition + tonic/phasic decomposition (banded solve, refactorized
       whenever the batch size or lambda changes)
    3. acquisition + decomposition + the three features (phasic peak
       detection, peak rate + average amplitude, tonic slope)

All cost numbers are engineering estimates of the fixed-point ports (see the
constants below); they are deliberately kept in one place so measured
values from sw/build/main.map and cycle counts from a logic-analyzer
capture can replace them without touching the rest of the script.

Run:  python tradeoffs.py [output_dir]

Or open it in VS Code and run the cells in the interactive window
("Run Current File in Interactive Window"): the last cells draw each
figure without saving it to disk.
"""

# %% [markdown]
# # gui/iot processing chain: memory/compute trade-offs
#
# Run this file as a script (`python tradeoffs.py [output_dir]`) to save the
# two plots as PNGs, or run the cells below in the VS Code interactive
# window to see each figure directly. The last cells draw the figures
# without saving them to disk.

# %%
import math
import os
import sys

import matplotlib.pyplot as plt

# ---------------------------------------------------------------------------
# Device model
#
# Two 16 KiB banks: SRAM0 carries code + stack (checked once, it does not
# scale with the batch size); SRAM1 carries the DMA double buffer plus all
# processing data (the .gsr_dlc_buffer linker section). Only the SRAM1
# budget decides how large a batch can be.
# ---------------------------------------------------------------------------
SRAM0_BYTES = 16 * 1024        # code + constants + runtime state + stack
SRAM1_BYTES = 16 * 1024        # .gsr_dlc_buffer: DMA buffer + processing data
STACK_MARGIN = 2 * 1024        # stack + heap margin reserved by the linker
RAW_BYTES_PER_SAMPLE = 4       # DMA stores 32-bit VCO counter words
CPU_HZ = (10e6,)               # CPU clocks compared by the plots (10 MHz only)
FS_HZ = 10                     # fixed sampling frequency (Hz)
DECOMP_MAX = 256               # IOT_DECOMP_MAX_SAMPLES: factorization sized here
UART_BITS_PER_CHAR = 10        # 8N1 framing on the wire
UART_OVERSAMPLE = 20           # baud = SYS_FCLK_HZ / 20 (iot_config.h)
VCO_MIN_PERIOD_CYCLES = 100    # sampling period >= 100 MCU cycles (iot_config.h)

# %%
# ---------------------------------------------------------------------------
# Stage cost model (estimated cycles; replace with measurements when available)
#
# "fixed" runs once per batch, "per_sample" once per sample. Memory entries
# are bytes; N is the compiled maximum (arrays are static, not per batch).
# ---------------------------------------------------------------------------
STAGES = {
    "acquire+convert": dict(fixed=400, per_sample=120,      # ISR, double-tap
                                                       # reference, LUT division
                            data=lambda n: 0),   # the DMA buffer is sized in
                                                 # max_batch(), not here
    "decomposition (banded)": dict(          # option 0: refactorize on change
        fixed=900,                          # per-batch call + b rebuild checks
        per_sample=70,                      # forward/back substitution (mul+shift)
        factorize_per_sample=420,           # one-off: banded LU with 64-bit div
        # factorization: l1/l2/u1/u2 i32 (16n) + inverted diagonal i64 (8n);
        # tonic u16 (2n) + phasic i32 (4n); two i64 solve vectors (16n).
        data=lambda n: 16 * n + 8 * n + 2 * n + 4 * n + 16 * n),
    "peaks (detection)": dict(               # derivative, sign, candidates,
        fixed=100, per_sample=60,            # statistical + prominence filters
        data=lambda n: 4 * n + 1 * n + 2 * n),  # fd i32, sign i8, cand u16
    "peaks (rate+amplitude)": dict(          # accumulators over detected peaks
        fixed=50, per_sample=6,
        data=lambda n: 0),                   # the candidate array doubles as
                                             # the filtered maxima list
    "tonic slope": dict(                     # mean of sample-to-sample deltas
        fixed=30, per_sample=8,
        data=lambda n: 0),                   # accumulated in registers
}

# The three chain configurations the plots compare, as stage lists.
CONFIGS = (
    ("Acquisition only", ("acquire+convert",)),
    ("Acq + decomposition (banded)", ("acquire+convert", "decomposition (banded)")),
    ("Acq + decomp + features", ("acquire+convert", "decomposition (banded)",
                                 "peaks (detection)", "peaks (rate+amplitude)",
                                 "tonic slope")),
)

# Code footprints (bytes of .text + .rodata + .data attributed to each stage).
# Estimates until the first firmware builds; update from sw/build/main.map.
CODE_BYTES = {
    "acquire+convert": 2600,             # main + acquisition + LUT + UART base
    "decomposition (banded)": 1400,
    "peaks (detection)": 1100,
    "peaks (rate+amplitude)": 150,
    "tonic slope": 120,
}
# UART payload per batch (characters): C packet (~45) + S packet (7/sample)
# + payload packet — D (45 + 13/sample: 6-char tonic field, 7-char signed
# phasic field) at the decomposition-only level, F (~30) from the feature
# level on; payload-only mode sends just the payload packet.
# Note for the BLE path: the Arduino forwarder keeps at most MAX_LINE = 2048
# characters per line, so a debug-mode D batch exceeds it above roughly
# (2048 - 92) / 20 ~= 97 samples per half and is dropped by the forwarder
# (the direct FTDI path in the GUI has no such limit).
def uart_chars(config, n, debug_mode=True):
    if len(config) == 1:
        return 47 + 7 * n                    # C + S as today
    if "peaks (detection)" not in config:
        # Decomposition-only level: the D packet is the payload.
        return (87 + 20 * n) if debug_mode else (45 + 13 * n)
    return (47 + 7 * n + 30) if debug_mode else 30


def config_memory(stages):
    """(code_bytes, sram1_data_bytes) for one chain configuration.

    code lives in SRAM0 (fixed cost, does not scale with the batch);
    data lives in SRAM1 next to the DMA double buffer.
    """
    code = sum(CODE_BYTES[s] for s in stages)
    data = sum(STAGES[s]["data"](DECOMP_MAX) for s in stages)
    return code, data


def max_batch(stages):
    """Largest batch the SRAM1 budget allows with this configuration.

    The DMA double buffer gets whatever SRAM1 is left after the processing
    data: it holds 2 x RAW_BYTES_PER_SAMPLE x N bytes, so the bank decides N.
    Configurations with decomposition are additionally capped at the
    compiled factorization size: larger batches fall back to
    acquisition-only behavior (the decomposition stage skips them), so the
    plotted window is the range in which the full chain actually runs.
    Acquisition only has no processing data, so it keeps the whole bank
    (2048 samples per half).
    """
    code, data = config_memory(stages)
    assert code + STACK_MARGIN <= SRAM0_BYTES, "code must fit SRAM0"
    memory_limit = (SRAM1_BYTES - data) // (2 * RAW_BYTES_PER_SAMPLE)
    if any("decomposition" in s for s in stages):
        memory_limit = min(memory_limit, DECOMP_MAX)
    return max(0, memory_limit)


def batch_cycles(stages, n):
    """Estimated CPU cycles to process one batch (steady state)."""
    return sum(STAGES[s]["fixed"] + STAGES[s]["per_sample"] * n for s in stages)


def factorize_cycles(stages, n=DECOMP_MAX):
    """One-off cost paid after a lambda or batch-size change."""
    return sum(STAGES[s].get("factorize_per_sample", 0) * n for s in stages)


def min_batch(stages, cpu_hz, fs_hz, debug_mode=True):
    """Smallest batch that still fits its own acquisition deadline.

    The CPU must finish processing (and, in debug mode, the UART line time)
    within the N/fs seconds before the next window interrupt. Returns None
    when the per-sample work alone already exceeds the per-sample deadline.
    """
    fixed = sum(STAGES[s]["fixed"] for s in stages)
    per = sum(STAGES[s]["per_sample"] for s in stages)
    if len(stages) == 1:
        payload_fixed, payload_per = 0, 0
    elif "peaks (detection)" not in stages:
        payload_fixed, payload_per = 45, 13
    else:
        payload_fixed, payload_per = 30, 0
    # UART line time per batch: (fixed_chars + per-sample chars) * 10 bits /
    # baud, expressed in cycles: chars * 10 * UART_OVERSAMPLE
    # (baud = clock / 20). The payload packet's share follows uart_chars:
    # 30 chars for F, or 45 + 13/sample for D at the decomposition level.
    # Acquisition-only firmware always sends C + S (no payload-only mode).
    if len(stages) == 1 or debug_mode:
        uart_fixed = (47 + payload_fixed) * UART_BITS_PER_CHAR * UART_OVERSAMPLE
        uart_per = (7 + payload_per) * UART_BITS_PER_CHAR * UART_OVERSAMPLE
    else:
        uart_fixed = payload_fixed * UART_BITS_PER_CHAR * UART_OVERSAMPLE
        uart_per = payload_per * UART_BITS_PER_CHAR * UART_OVERSAMPLE
    fixed_cycles = fixed + uart_fixed
    per_cycles = per + uart_per
    slack = cpu_hz / fs_hz - per_cycles
    if slack <= 0:
        return None
    return int(math.ceil(fixed_cycles / slack))


def fs_limit(cpu_hz):
    """Highest sampling frequency the VCO pacing allows at this clock."""
    return cpu_hz // VCO_MIN_PERIOD_CYCLES


# %%
# ---------------------------------------------------------------------------
# Plots
# ---------------------------------------------------------------------------
STAGE_COLORS = ("#4477aa", "#66ccee", "#228833", "#ccbb44", "#aa3377")


def _finish(figure, out_dir, filename):
    """Save the figure when out_dir is given (script mode), otherwise keep it
    open so the VS Code interactive window can display it."""
    if out_dir is None:
        return figure
    path = os.path.join(out_dir, filename)
    figure.savefig(path, dpi=150)
    plt.close(figure)
    return path


def plot_memory(out_dir=None):
    """Stacked SRAM1 budget per configuration, annotated with the max batch.

    Firmware code lives in SRAM0 together with the stack, so it no longer
    competes with the sample buffer; only the SRAM1 bank is plotted.
    """
    figure, axis = plt.subplots(figsize=(8, 4.6))
    # max batch in the tick label: horizontal bars leave no free space above
    # each bar, and inside-bar text would collide with the segment labels
    names = [f"{name}\n(max batch {max_batch(stages)} samples)"
             for name, stages in CONFIGS]
    for index, (name, stages) in enumerate(CONFIGS):
        code, data = config_memory(stages)
        assert code + STACK_MARGIN <= SRAM0_BYTES  # code side stays fixed
        maximum = max_batch(stages)
        buffer_bytes = 2 * RAW_BYTES_PER_SAMPLE * maximum
        free = SRAM1_BYTES - data - buffer_bytes
        left = 0.0
        for value, label, color in ((data, "computation data", "#228833"),
                                    (buffer_bytes, "DMA buffer", "#ccbb44"),
                                    (free, "free", "#d9d9d9")):
            # label only on the first bar so the legend shows each color once
            axis.barh(index, value, left=left, height=0.62, color=color,
                      edgecolor="white", label=label if index == 0 else None)
            if value > 2500:
                axis.text(left + value / 2, index, f"{value / 1024:.1f}k",
                          ha="center", va="center", fontsize=8,
                          color="white" if color != "#d9d9d9" else "#444444")
            left += value
    axis.set_yticks(range(len(CONFIGS)))
    axis.set_yticklabels(names, fontsize=8)
    axis.invert_yaxis()                       # first configuration on top
    axis.set_xlim(0, SRAM1_BYTES)             # bars end exactly at the bank
    axis.set_ylim(len(CONFIGS) - 0.55, -0.75)  # margin above for the legend
    axis.set_xlabel("SRAM1 bytes")
    # legend takes the title's place above the axes
    axis.legend(fontsize=8, loc="lower left", bbox_to_anchor=(0.0, 1.0),
                ncol=3, frameon=False)
    figure.tight_layout()
    return _finish(figure, out_dir, "memory_breakdown.png")


def plot_compute_time(out_dir=None, fs_values=(FS_HZ,)):
    """Compute time per batch against batch size, stages stacked, deadlines drawn.

    Uses the heaviest chain (acquisition + decomposition + features) so the
    three features appear as separate stacked contributions.
    """
    stages = dict(CONFIGS)["Acq + decomp + features"]
    # squeeze=False keeps axes a 2-D array even with the single 10 MHz entry
    figure, axes = plt.subplots(1, len(CPU_HZ), figsize=(7.5, 4.2),
                                sharey=True, squeeze=False)
    sizes = list(range(4, DECOMP_MAX + 1, 4))
    for axis, cpu in zip(axes[0], CPU_HZ):
        bottoms = [0.0] * len(sizes)
        for stage, color in zip(stages, STAGE_COLORS):
            values = [(STAGES[stage]["fixed"] + STAGES[stage]["per_sample"] * n) / cpu * 1e3
                      for n in sizes]
            axis.fill_between(sizes, bottoms, [b + v for b, v in zip(bottoms, values)],
                              color=color, alpha=0.75, linewidth=0,
                              label=stage if cpu == CPU_HZ[0] else None)
            bottoms = [b + v for b, v in zip(bottoms, values)]
        for fs in fs_values:
            if fs > fs_limit(cpu):
                continue
            axis.plot(sizes, [n / fs * 1e3 for n in sizes], linestyle=":",
                      linewidth=1.1, color="#333333")
            axis.text(sizes[-1], sizes[-1] / fs * 1e3, f" {fs:g} Hz",
                      fontsize=6, va="center", color="#333333")
        axis.set_xscale("log")
        axis.set_yscale("log")
        axis.set_xlim(sizes[0], sizes[-1])
        axis.set_title(f"{cpu / 1e6:g} MHz", fontsize=10)
        axis.set_xlabel("Batch size (samples)")
        axis.grid(True, which="both", alpha=0.25)
    axes[0][0].set_ylabel("Compute time (ms)")
    axes[0][0].legend(fontsize=7, loc="upper left")
    figure.suptitle("Per-batch compute time, stages stacked "
                    "(acquisition + decomposition + the three features; "
                    f"dotted = batch deadline N/fs at fs = {FS_HZ:g} Hz)",
                    fontsize=9)
    figure.subplots_adjust(left=0.05, right=0.99, top=0.84, bottom=0.13, wspace=0.08)
    return _finish(figure, out_dir, "compute_time.png")


# %%
def main(out_dir=None):
    # In the VS Code interactive window sys.argv belongs to ipykernel (e.g.
    # ["ipykernel_launcher", "-f", ...]), so always pass out_dir explicitly there.
    if out_dir is None:
        out_dir = sys.argv[1] if len(sys.argv) > 1 else "/tmp/opencode/iot_tradeoffs"
    os.makedirs(out_dir, exist_ok=True)
    paths = [plot_memory(out_dir), plot_compute_time(out_dir)]
    print("Memory budget per configuration:")
    for name, stages in CONFIGS:
        code, data = config_memory(stages)
        print(f"  {name:32s} code {code:6d} B  data {data:6d} B  "
              f"max batch {max_batch(stages):4d}")
    print(f"\nBuffering duration at the maximum batch (fs = {FS_HZ:g} Hz);"
          "\nvalid while the chain still fits the batch deadline (see min_batch):")
    for name, stages in CONFIGS:
        maximum = max_batch(stages)
        print(f"  {name:32s} {maximum:5d} samples: "
              f"{maximum / FS_HZ:.1f} s of buffering")
    print("\nOne-off factorization cost (%d samples):" % DECOMP_MAX)
    for cpu in CPU_HZ:
        cycles = factorize_cycles(stages, DECOMP_MAX)
        print(f"  at {cpu / 1e6:g} MHz: {cycles / cpu * 1e3:.1f} ms")
    print("\nPlots written to:")
    for path in paths:
        print(" ", path)


# "ipykernel" in sys.modules means we are in the VS Code interactive window
# (where __name__ is also "__main__"); let the summary cell call main()
# explicitly instead of writing files with ipykernel's own argv.
if __name__ == "__main__" and "ipykernel" not in sys.modules:
    main()


# The cells below are for the VS Code interactive window, which loads
# ipykernel; a plain `python tradeoffs.py` run skips them.

# %% Interactive: static memory per processing chain
if "ipykernel" in sys.modules:
    plot_memory()

# %% Interactive: per-batch compute time, stages stacked
if "ipykernel" in sys.modules:
    plot_compute_time()

# %% Interactive: text summary (also saves the PNGs to /tmp/opencode/iot_tradeoffs)
if "ipykernel" in sys.modules:
    main(out_dir="/tmp/opencode/iot_tradeoffs")
