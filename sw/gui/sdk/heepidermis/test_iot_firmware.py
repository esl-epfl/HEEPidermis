"""Exercise the real IoT DMA state machine with host-side peripheral stubs."""
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

IOT_DIR = Path(__file__).resolve().parents[3] / "applications/gui/iot"


def patched_config(level, debug=None):
    """The repository iot_config.h with IOT_PROCESSING_LEVEL pinned to *level*
    (and IOT_FEATURES_DEBUG to *debug* unless None).

    The repository default follows the last GUI build, so every host
    compilation pins the level it tests instead of relying on it.
    """
    config = (IOT_DIR / "iot_config.h").read_text()
    pins = {"IOT_PROCESSING_LEVEL": level}
    if debug is not None:
        pins["IOT_FEATURES_DEBUG"] = debug
    for name, value in pins.items():
        config, count = re.subn(r"#define %s \d+" % name, "#define %s %d" % (name, value), config)
        assert count == 1, "%s define not found" % name
    return config


def config_define(name):
    """Integer value of a define in the repository iot_config.h."""
    match = re.search(r"^#define %s (\d+)" % name, (IOT_DIR / "iot_config.h").read_text(), re.M)
    return int(match.group(1))

# Host test for decompose.c + features.c at the feature level with the
# decomposition packet enabled (level 2, debug): exponential smoothing, the
# asymmetric windows, restarts, the peak detector across batches, and the
# coastline/tonic ratios against the previous N windows.
DECOMPOSE_TEST_C = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <string.h>
#include "decompose.h"
#include "features.h"

static void run(const uint16_t *x, uint32_t n) {
    iot_decompose(x, n);
    iot_extract_features(x, n);
}

static void set(uint32_t up, uint32_t down, uint32_t delta, uint32_t history) {
    iot_requested_ses_shift_up = up;
    iot_requested_ses_shift_down = down;
    iot_requested_peak_delta_ns = delta;
    iot_requested_history_n = history;
    iot_feature_settings_apply();
}

int main(void) {
    assert(iot_feature_config_take()); // startup announcement
    // Constant signal: the tonic starts at the first sample (no ramp from 0);
    // the first window has no history (ratios 1000), no coastline.
    const uint16_t flat[4] = {1000, 1000, 1000, 1000};
    run(flat, 4);
    assert(iot_decomposition_samples() == 4);
    for (int i = 0; i < 4; ++i) assert(iot_decomposition_tonic()[i] == 1000);
    assert(iot_features.status == IOT_STATUS_VALID && iot_features.tonic_ns == 1000 &&
           iot_features.coast_ns == 0 && iot_features.tonic_ratio_milli == 1000 &&
           iot_features.coast_ratio_milli == 1000);

    // Step response with shift 1 (weight 1/2): the tonic halves the gap each
    // sample, and the state carries over from the previous batch. The
    // settings change restarted the feature history.
    set(1, 1, 10, 8);
    const uint16_t step[4] = {2000, 2000, 2000, 2000};
    run(step, 4);
    const uint16_t expected[4] = {1500, 1750, 1875, 1938}; // 1937.5 rounds up
    assert(memcmp(iot_decomposition_tonic(), expected, sizeof expected) == 0);
    assert(iot_features.tonic_ns == 1938 && iot_features.tonic_ratio_milli == 1000);
    assert(iot_features.coast_ns == 0); // the coastline also restarted at the change
    // Next window: the tonic closes the remaining 62.5 nS gap by halves to
    // 1996.1 (rounds to 1996), compared with the previous window's 1938;
    // coastline 0 vs 0.
    run(step, 4);
    assert(iot_features.tonic_ns == 1996);
    assert(iot_features.tonic_ratio_milli == 1000ULL * (1996 + 1) / (1938 + 1));
    assert(iot_features.coast_ratio_milli == 1000);

    // Coastline: |steps| over the window, continuing from the previous
    // window's last sample (2000): 1000 + 0 + 500 + 500 = 2000 nS.
    const uint16_t zigzag[4] = {1000, 1000, 1500, 1000};
    run(zigzag, 4);
    assert(iot_features.coast_ns == 2000);
    // History of 2 windows (coast 0, 0): ratio = 1000 * (2 * 2000 + 1) / 1.
    assert(iot_features.coast_ratio_milli == 1000UL * 4001);

    // History N = 1: the ratio only compares with the previous window.
    set(1, 1, 10, 1);
    const uint16_t ramp[3] = {1000, 1100, 1200};
    run(ramp, 3);                                  // restart: coast 200, ratio 1000
    assert(iot_features.coast_ns == 200 && iot_features.coast_ratio_milli == 1000);
    const uint16_t ramp2[3] = {1300, 1400, 1500};
    run(ramp2, 3);                                 // coast 300 vs 200
    assert(iot_features.coast_ns == 300 && iot_features.coast_ratio_milli == 1000 * 301 / 201);

    // Asymmetric: shift 0 while falling follows the signal down at once,
    // shift 15 while rising barely moves.
    set(15, 0, 10, 8);
    const uint16_t dip_and_rise[3] = {1200, 3000, 3000};
    run(dip_and_rise, 3);
    assert(iot_decomposition_tonic()[0] == 1200);
    assert(iot_decomposition_tonic()[2] == 1200);           // +1800/32768 per sample

    // An invalid batch: INVALID status, no values, and the tonic restarts at
    // the next valid batch's first sample.
    run(ramp, 0);
    assert(iot_features.status == IOT_STATUS_INVALID && iot_decomposition_samples() == 0 &&
           iot_features.coast_ns == 0 && iot_features.tonic_ratio_milli == 0);
    set(15, 15, 10, 8);
    const uint16_t restart[2] = {5000, 5000};
    run(restart, 2);
    assert(iot_decomposition_tonic()[0] == 5000 && iot_features.tonic_ns == 5000);

    // Peaks (decomposition stage): the tonic stays at 1000 (shift 15), so
    // phasic = x - 1000. Two peaks of 100 and 40 nS; a 5 nS wiggle (< delta
    // 10) is ignored. The second peak's fall arrives in the next batch: it is
    // counted there, once, with its maximum one sample before that batch.
    run(ramp, 0); // restart at 1000
    const uint16_t a[10] = {1000, 1050, 1100, 1060, 1000, 1005, 1000, 990, 1010, 1030};
    run(a, 10);
    assert(iot_decomposition_peak_count() == 1);
    assert(iot_decomposition_peak_indices()[0] == 2);  // maximum 1100 at a[2]
    const uint16_t b[3] = {1015, 1000, 1000};
    run(b, 3);
    assert(iot_decomposition_peak_count() == 1);
    assert(iot_decomposition_peak_indices()[0] == -1); // maximum at a[9]
    run(flat, 4);
    assert(iot_decomposition_peak_count() == 0);

    // Run-time settings: shifts are clamped to 15, delta to >= 1, N to 1..8;
    // the identifier packet is flagged once per applied change.
    assert(iot_feature_config_take());
    iot_requested_ses_shift_up = 99;
    iot_requested_peak_delta_ns = 0;
    iot_requested_history_n = 20;
    assert(iot_feature_settings_pending());
    iot_feature_settings_apply();
    assert(iot_decompose_shift_up() == 15 && iot_requested_ses_shift_up == 15);
    assert(iot_decompose_peak_delta() == 1 && iot_requested_peak_delta_ns == 1);
    assert(iot_feature_history_n() == 8 && iot_requested_history_n == 8);
    assert(!iot_feature_settings_pending());
    assert(iot_feature_config_take());
    assert(!iot_feature_config_take());
    return 0;
}
'''


class IoTFirmwareTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("gcc"), "host GCC required")
    def test_complete_mode_debug_matrix(self):
        """Run real processing and selection/serialization for all six builds."""
        for level in range(3):
            for debug in range(2):
                with self.subTest(level=level, debug=debug), tempfile.TemporaryDirectory(
                        prefix="iot-matrix-", dir="/tmp/opencode") as directory:
                    directory = Path(directory)
                    fw = directory / "fw"
                    fw.mkdir()
                    for path in IOT_DIR.glob("*.[ch]"):
                        shutil.copy(path, fw / path.name)
                    config = re.sub(r"#define IOT_FEATURES_DEBUG \d+",
                                    "#define IOT_FEATURES_DEBUG %d" % debug,
                                    patched_config(level))
                    (fw / "iot_config.h").write_text(config)
                    for name in ("gpio.h", "mmio.h", "syscalls.h", "uart_regs.h",
                                 "core_v_mini_mcu.h"):
                        (fw / name).write_text("")
                    (directory / "test.c").write_text(r'''
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#define UART_START_ADDRESS 0
#define UART_STATUS_REG_OFFSET 0
#define UART_STATUS_TXEMPTY_BIT 0
static void _writestr(const char *s) { fputs(s, stdout); }
static void gpio_write(unsigned p, bool v) {}
static uintptr_t mmio_region_from_addr(uintptr_t a) { return a; }
static unsigned mmio_region_read32(uintptr_t a, unsigned o) { return 1; }
#include "fw/transmit.c"
uint32_t iot_batch_id = UINT32_MAX, iot_batch_samples = 4;
uint32_t iot_current_na = 320, iot_batch_status;
uint64_t iot_batch_end_cycles = 50000000000000ULL;
uint32_t iot_diag_p_cycles, iot_diag_n_cycles, iot_diag_p_hz, iot_diag_n_hz;
int main(void) {
    uint16_t input[] = {1000, 1000, 1000, 1000};
    for (unsigned n = 4; n != 2; --n) {
        iot_batch_samples = n;
#if IOT_PROCESSING_LEVEL >= 1
        iot_decompose(input, n);
#endif
#if IOT_PROCESSING_LEVEL >= 2
        iot_extract_features(input, n);
#endif
        iot_transmit_selected(input);
        ++iot_batch_id;
    }
#if IOT_PROCESSING_LEVEL == 2
    // uint32 boundaries, explicit status encoding, no stale values.
    iot_features.status = 0;
    iot_features.tonic_ratio_milli = UINT32_MAX;
    iot_features.coast_ratio_milli = 0;
    iot_features.tonic_ns = 65535;
    iot_features.coast_ns = UINT32_MAX;
    iot_transmit_features();
    for (unsigned status = 1; status <= 4; ++status) {
        iot_features.status = status;
        iot_transmit_features();
    }
#endif
}
''')
                    executable = directory / "test"
                    subprocess.run(["gcc", "-O2", "-fsanitize=undefined",
                                    "-fno-sanitize-recover=all", str(directory / "test.c"),
                                    str(fw / "decompose.c"), str(fw / "features.c"),
                                    "-o", str(executable)], check=True, capture_output=True)
                    lines = subprocess.check_output([str(executable)], text=True).splitlines()
                    payloads = {0: ["S"], 1: ["S", "D"] if debug else ["D"],
                                2: ["D", "F"] if debug else ["F"]}[level]
                    cursor = 0
                    for index, n in enumerate((4, 3)):
                        self.assertTrue(lines[cursor].startswith("C,%d,8,10,%d," % (level, n)))
                        cursor += 1
                        if level and index == 0:
                            expected = "X,@3,%d,%d,%d,%d,%d" % (
                                level, config_define("IOT_SES_SHIFT_UP"),
                                config_define("IOT_SES_SHIFT_DOWN"),
                                config_define("IOT_PEAK_DELTA_NS"),
                                config_define("IOT_FEATURE_HISTORY"))
                            self.assertEqual(lines[cursor], expected)
                            cursor += 1
                        for kind in payloads:
                            fields = lines[cursor].split(",")
                            cursor += 1
                            self.assertEqual(fields[:6], [kind, {"S": "@1", "D": "@2", "F": "@4"}[kind],
                                str(4294967295 if index == 0 else 0), "5000000000", "10", "8"])
                            if kind == "F":
                                # Constant input: valid, ratios 1 (1000), tonic
                                # 1000 nS, flat coastline.
                                self.assertEqual(fields[6:], [str(n), "0", "4", "1000", "1000", "1000", "0"])
                            elif kind == "S":
                                self.assertEqual(int(fields[6]), n)
                                self.assertEqual(len(fields[7:]), n)
                            else:  # D: tonic 1000, phasic 0, then no peaks
                                self.assertEqual(int(fields[6]), 2 * n)
                                self.assertEqual(fields[7:], ["1000", "0"] * n + ["0"])
                    if level == 2:
                        self.assertEqual(lines[cursor].split(",")[7:],
                                         ["0", "4", "4294967295", "0", "65535", "4294967295"])
                        cursor += 1
                        for status in range(1, 5):
                            self.assertEqual(lines[cursor].split(",")[7:], [str(status), "0"])
                            cursor += 1
                    self.assertEqual(cursor, len(lines))

    @unittest.skipUnless(shutil.which("gcc"), "host GCC required")
    def test_reserved_levels_are_build_errors(self):
        # All five processing stages are implemented; reject out-of-range values.
        for level in (-1, 5):
            result = subprocess.run(["gcc", "-x", "c", "-fsyntax-only", "-"],
                                    input=patched_config(level), text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("must be 0..4", result.stderr)

    # Host stubs for the acquisition firmware's peripherals, shared by the
    # level-0 and level-1 DMA tests.
    DMA_STUBS_C = r'''
#include <assert.h>
#include <stdint.h>
#include <stdbool.h>
#include <stddef.h>
typedef struct { uint8_t *ptr; int trig, inc_d1_du, type; } dma_target_t;
typedef struct { dma_target_t *src, *dst; unsigned dim, channel, size_d1_du,
    win_du, end, mode, hw_fifo_en; } dma_trans_t;
#define VCO_DECODER_START_ADDRESS 0
#define VCO_DECODER_VCO_DECODER_CNT_REG_OFFSET 0
#define DMA_TRIG_SLOT_EXT_RX 1
#define DMA_TRIG_MEMORY 0
#define DMA_DATA_TYPE_HALF_WORD 1
#define DMA_DATA_TYPE_WORD 2
#define DMA_DIM_CONF_1D 0
#define DMA_TRANS_END_INTR 1
#define DMA_TRANS_MODE_CIRCULAR 1
#define DMA_ENABLE_REALIGN 0
#define DMA_PERFORM_CHECKS_INTEGRITY 0
#define DMA_CONFIG_OK 0
#define VCO_STATUS_OK 0
#define VCO_CHANNEL_DIFFERENTIAL 0
#define VCO_MIN_FREQUENCY_HZ 24000
#define VCO_MAX_FREQUENCY_HZ 1051710
#define CSR_CLEAR_BITS(...) ((void)0)
#define CSR_SET_BITS(...) ((void)0)
static bool ready;
static unsigned launches, stops, coarse, n_frequency, idac_writes, idac_code;
static void dma_init(void *p) {}
static int vco_set_clock_config(unsigned a, unsigned b) { return 0; }
static void VCO_set_refresh_rate(unsigned v) { (void)v; }
static int vco_initialize(unsigned a, unsigned b) { return 0; }
static void _writestr(const char *s) { assert(0); }
static int dma_validate_transaction(dma_trans_t *t, int a, int b) { return 0; }
static int dma_load_transaction(dma_trans_t *t) { return 0; }
static int dma_launch(dma_trans_t *t) { ++launches; ready = false; return 0; }
static void dma_stop_circular(unsigned c) { ++stops; }
static bool dma_is_ready(unsigned c) { return ready; }
static unsigned timer_get_cycles(void) { static unsigned t; return t += 10000000; }
static int timer;
static unsigned long long capture_cycles;
static int rv_timer_counter_read(const void *t, unsigned hart, uint64_t *value) {
    *value = (capture_cycles += 10000000);
    return 0;
}
static unsigned VCOp_get_coarse(void) { return coarse += 100000; }
static unsigned n_coarse;
static unsigned VCOn_get_coarse(void) { return n_coarse += 60000; }static void wait_for_interrupt(void) { assert(0); }
static unsigned interpolate_Vin_uV(unsigned f) { n_frequency = f; return f; }
static void iDACs_set_currents(unsigned code, unsigned channel) { ++idac_writes; idac_code = code; }
'''

    @unittest.skipUnless(shutil.which("gcc"), "host GCC required")
    def test_transmitted_batch_contains_capture_identity_and_timing(self):
        """Wire format of the S batch packet and the D decomposition packet.

        transmit.c is compiled with a level-1 config (the decomposition
        level): the S packet keeps its @1 header, the one-shot X identifier
        carries the processing settings, and D interleaves the stored tonic
        with the phasic recomputed as conductance - tonic (signed), followed
        by the peak count and the peak indices.
        """
        with tempfile.TemporaryDirectory(prefix="iot-wire-", dir="/tmp/opencode") as directory:
            directory = Path(directory)
            fw = directory / "fw"
            fw.mkdir()
            for name in ("gpio.h", "mmio.h", "syscalls.h", "uart_regs.h", "core_v_mini_mcu.h"):
                (fw / name).write_text("")
            (fw / "iot_config.h").write_text(patched_config(1))
            for name in ("transmit.c", "transmit.h", "acquisition.h", "decompose.h",
                         "features.h", "div64.h"):
                shutil.copy(IOT_DIR / name, fw / name)
            test = directory / "test.c"
            test.write_text(r'''
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <assert.h>
#define UART_START_ADDRESS 0
#define UART_STATUS_REG_OFFSET 0
#define UART_STATUS_TXEMPTY_BIT 0
static char output[256];
static void _writestr(const char *s) { strcat(output, s); }
static void gpio_write(unsigned pin, bool value) {}
static uintptr_t mmio_region_from_addr(uintptr_t addr) { return addr; }
static unsigned mmio_region_read32(uintptr_t addr, unsigned offset) { return 1; }
#include "fw/transmit.c"

// Decomposition output stubs: 3 samples, phasic of both signs.
static uint16_t tonic[3] = {65535, 1234, 0};
static int32_t peaks[2] = {-1, 2};
uint32_t iot_decompose_shift_up(void) { return 7; }
uint32_t iot_decompose_shift_down(void) { return 5; }
uint32_t iot_decompose_peak_delta(void) { return 9; }
uint32_t iot_feature_history_n(void) { return 4; }
uint32_t iot_decomposition_samples(void) { return 3; }
const uint16_t *iot_decomposition_tonic(void) { return tonic; }
uint32_t iot_decomposition_peak_count(void) { return 2; }
const int32_t *iot_decomposition_peak_indices(void) { return peaks; }
static bool pending_config;
bool iot_feature_config_take(void) { bool p = pending_config; pending_config = false; return p; }

uint32_t iot_batch_samples = 3, iot_current_na = 320, iot_batch_id = 42;
uint32_t iot_batch_status;
uint64_t iot_batch_end_cycles;
uint32_t iot_diag_p_cycles, iot_diag_n_cycles, iot_diag_p_hz, iot_diag_n_hz;
int main(void) {
    const uint16_t values[] = {0, 1234, 65535};
    // Beyond the 32-bit millisecond range: no wrap after 49 days.
    iot_batch_end_cycles = 5000000000ULL * (SYS_FCLK_HZ / 1000U);
    iot_transmit_batch(values);
    assert(strcmp(output, "S,@1,42,5000000000,10,8,3,0,1234,65535\n") == 0);
    // No configuration change pending: the D packet alone. Phasic is
    // recomputed from the conductance: 0-65535, 1234-1234, 65535-0.
    output[0] = '\0';
    iot_transmit_decomposition(values);
    assert(strcmp(output, "D,@2,42,5000000000,10,8,6,65535,-65535,1234,0,0,65535,2,-1,2\n") == 0);
    // A pending change prepends the one-shot X identifier and is consumed
    // by it.
    output[0] = '\0';
    pending_config = true;
    iot_transmit_feature_info();
    iot_transmit_decomposition(values);
    assert(strcmp(output, "X,@3,1,7,5,9,4\nD,@2,42,5000000000,10,8,6,65535,-65535,1234,0,0,65535,2,-1,2\n") == 0);
    pending_config = true;
    assert(iot_feature_config_take());
    assert(!iot_feature_config_take());
    return 0;
}
''')
            executable = directory / "test"
            subprocess.run(["gcc", "-std=gnu11", "-I", str(directory), str(test),
                            "-o", str(executable)], check=True, capture_output=True)
            subprocess.run([str(executable)], check=True, capture_output=True)

    def compile_processing(self, directory, level=2, source=None, debug=1):
        """Compile decompose.c + features.c with IOT_PROCESSING_LEVEL *level*.

        The sources are copied next to a patched iot_config.h so the
        quoted includes pick up the patched copy rather than the
        repository default (which follows the last GUI build). Debug is
        pinned on so the per-sample tonic is stored and can be checked.
        """
        directory = Path(directory)
        for name in ("decompose.c", "decompose.h", "features.c", "features.h", "div64.h"):
            shutil.copy(IOT_DIR / name, directory / name)
        (directory / "iot_config.h").write_text(patched_config(level, debug))
        test = directory / "test.c"
        test.write_text(source if source is not None else DECOMPOSE_TEST_C)
        executable = directory / "test"
        subprocess.run(["gcc", "-std=gnu11", "-Wall", "-Wextra",
                        str(test), str(directory / "decompose.c"),
                        str(directory / "features.c"), "-o", str(executable)],
                       check=True, capture_output=True)
        return executable

    @unittest.skipUnless(shutil.which("gcc"), "host GCC required")
    def test_halves_and_deferred_resize(self):
        source = IOT_DIR / "acquisition.c"
        with tempfile.TemporaryDirectory(prefix="iot-", dir="/tmp/opencode") as directory:
            directory = Path(directory)
            # The firmware sources and their stub headers live in a fw/
            # subdirectory (quoted includes resolve there; glibc's own
            # <features.h> must not pick up the firmware's features.h), and
            # the processing level is pinned to 0: acquisition-only firmware.
            fw = directory / "fw"
            fw.mkdir()
            for name in ("dma.h", "core_v_mini_mcu.h", "cheep.h", "csr.h", "hart.h",
                         "syscalls.h", "timer_sdk.h", "VCO_decoder.h", "VCO_sdk.h",
                         "iDAC_ctrl.h"):
                (fw / name).write_text("")
            (fw / "iot_config.h").write_text(patched_config(0))
            for name in ("acquisition.c", "acquisition.h", "div64.h"):
                shutil.copy(IOT_DIR / name, fw / name)
            test = directory / "test.c"
            test.write_text(self.DMA_STUBS_C + '\n#include "fw/acquisition.c"\n' + r'''
int main(void) {
    assert(iot_acquire_start());
    assert(sizeof(buffer) == IOT_BANK_BYTES);
    assert(!trans.hw_fifo_en && src_target.type == DMA_DATA_TYPE_WORD);
    unsigned p, old_size = iot_batch_samples;
    dma_intr_handler_window_done(0);
    assert(iot_acquire(&p) == (uint32_t *)buffer);
    assert(iot_batch_id == 0 && iot_batch_end_cycles == 10000000);
    // Diagnostics: chained coarse deltas and derived frequencies for both
    // chains, plus the double-tap reference the conversion actually uses
    // (stub counter advances one step per read, so the two taps differ by
    // one step and the tap frequency is delta * fs).
    assert(iot_diag_p_cycles == 100000 && iot_diag_n_cycles == 60000);
    assert(iot_diag_p_hz == 100000U * IOT_FS_HZ / old_size);
    assert(iot_diag_n_hz == 60000U * IOT_FS_HZ / old_size);
    assert(p == 100000U * IOT_FS_HZ);
    // Batch-size change: request stop, drain, apply between batches.
    iot_requested_samples = 7;
    iot_update_settings();
    assert(stops == 1 && launches == 1 && iot_batch_samples == old_size);
    // The drained transaction ends on a window boundary, where the DMA
    // swallows the window interrupt (transaction-done wins): iot_acquire
    // must bail out instead of sleeping forever.
    ready = true;
    assert(iot_acquire(&p) == NULL);
    iot_update_settings();
    assert(launches == 2 && iot_batch_samples == 7);
    assert(trans.win_du == 6 && trans.size_d1_du == 14);
    // Same flow when the drain does deliver its mid-transaction window.
    iot_requested_samples = 9;
    iot_update_settings();
    assert(stops == 2 && launches == 2);
    dma_intr_handler_window_done(0);
    assert(iot_acquire(&p) == (uint32_t *)buffer); // mid-drain half
    assert(iot_batch_id == 1 && iot_batch_end_cycles == 20000000);
    iot_update_settings(); // DMA still draining: no apply yet
    assert(launches == 2);
    ready = true;
    assert(iot_acquire(&p) == NULL); // final window swallowed
    iot_update_settings();
    assert(launches == 3 && iot_batch_samples == 9);
    assert(trans.win_du == 8 && trans.size_d1_du == 18);
    // A current request follows the same request-stop-drain-apply path and is
    // only programmed (with its settle wait) at the DMA boundary.
    iot_requested_current_na = 40;
    iot_update_settings();
    assert(stops == 3 && idac_writes == 0);
    dma_intr_handler_window_done(0);
    assert(iot_acquire(&p) == (uint32_t *)buffer);
    iot_update_settings();
    assert(launches == 3 && idac_writes == 0); // still draining
    ready = true;
    assert(iot_acquire(&p) == NULL);
    iot_update_settings();
    assert(launches == 4 && iot_current_na == 40 && idac_writes == 1 && idac_code == 1);
    // Signed 32-bit decoding, rather than interpreting -62 as 4294967234, and
    // in-place compaction to packed uint16_t conductance. A negative delta
    // (N above P) yields the conductance magnitude, not an unsigned wrap.
    uint32_t values[9] = {0};
    values[8] = (uint32_t)-62; // last element: it drives the final n_hz call
    uint16_t *packed = iot_convert(values, 100000);
    assert(packed == (uint16_t *)values);
    assert(n_frequency == 100000 + IOT_FS_HZ);
    assert(packed[8] == UINT16_MAX); // |delta| = 10 uV -> far above 65.535 uS
    // Conversion scales with the active current: count 4000 -> 645 Hz
    // -> |delta| = 645 uV -> 40 nA * 1e6 / 645 = 62015 nS.
    values[0] = 4000;
    iot_convert(values, 100000);
    assert(packed[0] == 62015);
    // Slow processing: skip the half DMA is already overwriting; its missing
    // ID remains visible rather than attaching a new timestamp to old data.
    dma_intr_handler_window_done(0);
    dma_intr_handler_window_done(0);
    assert(iot_acquire(&p) == (uint32_t *)&buffer[iot_batch_samples]);
    assert(iot_batch_id == 4 && iot_batch_end_cycles == 50000000);
    return 0;
}
''')
            executable = directory / "test"
            subprocess.run(["gcc", "-std=gnu11", "-I", str(directory), str(test),
                            "-o", str(executable)], check=True, capture_output=True)
            subprocess.run([str(executable)], check=True, capture_output=True)

    @unittest.skipUnless(shutil.which("gcc"), "host GCC required")
    def test_level1_dma_buffer_shrinks_and_clamps_requests(self):
        """With processing enabled the batch is capped.

        From IOT_PROCESSING_LEVEL 1 on the double buffer shrinks from the
        full bank to IOT_PROCESSING_MAX_SAMPLES per half, a batch-size request
        above that is clamped (and the clamp committed back into the request
        symbol, so the pending check does not retrigger), and the conversion
        compacts the batch in place.
        """
        with tempfile.TemporaryDirectory(prefix="iot-l1-", dir="/tmp/opencode") as directory:
            directory = Path(directory)
            # The firmware sources and their stub headers live in a fw/
            # subdirectory: quoted includes resolve there, while glibc's own
            # <features.h> (pulled in by assert.h) must not pick up the
            # firmware's features.h through the include path.
            fw = directory / "fw"
            fw.mkdir()
            for name in ("dma.h", "core_v_mini_mcu.h", "cheep.h", "csr.h", "hart.h",
                         "syscalls.h", "timer_sdk.h", "VCO_decoder.h", "VCO_sdk.h",
                         "iDAC_ctrl.h"):
                (fw / name).write_text("")
            (fw / "iot_config.h").write_text(patched_config(1))
            for name in ("decompose.c", "decompose.h", "features.c", "features.h",
                         "div64.h", "acquisition.c", "acquisition.h"):
                shutil.copy(IOT_DIR / name, fw / name)
            test = directory / "test.c"
            test.write_text(self.DMA_STUBS_C
                            + '\n#include "fw/acquisition.c"\n'
                            + r'''
int main(void) {
    assert(iot_acquire_start());
    // The double buffer holds two halves of IOT_BUFFER_SAMPLES 32-bit words;
    // with processing compiled in that is the processing cap, not the full
    // 16 KiB bank.
    assert(IOT_BUFFER_SAMPLES == IOT_PROCESSING_MAX_SAMPLES);
    assert(sizeof(buffer) == 2 * IOT_BUFFER_SAMPLES * sizeof(uint32_t));
    unsigned p;
    dma_intr_handler_window_done(0);
    uint32_t *raw = iot_acquire(&p);
    assert(raw == (uint32_t *)buffer);
    assert(iot_convert(raw, p) == (uint16_t *)raw); // in place, no copy
    // A request above the shared-bank capacity is clamped to it, applied,
    // and the clamp is committed back into the request symbol.
    iot_requested_samples = IOT_MAX_SAMPLES + 100;
    iot_update_settings();
    assert(stops == 1 && iot_batch_samples == IOT_REPORT_SAMPLES);
    ready = true;
    assert(iot_acquire(&p) == NULL); // drain boundary
    iot_update_settings();
    assert(launches == 2 && iot_batch_samples == IOT_BUFFER_SAMPLES);
    assert(iot_requested_samples == IOT_BUFFER_SAMPLES);
    assert(trans.win_du == IOT_BUFFER_SAMPLES - 1);
    assert(trans.size_d1_du == 2 * IOT_BUFFER_SAMPLES);
    return 0;
}
''')
            executable = directory / "test"
            subprocess.run(["gcc", "-std=gnu11", "-Wall", "-Wextra",
                            str(test), str(fw / "decompose.c"),
                            str(fw / "features.c"),
                            "-o", str(executable)], check=True, capture_output=True)
            subprocess.run([str(executable)], check=True, capture_output=True)

    @unittest.skipUnless(shutil.which("gcc"), "host GCC required")
    def test_decomposition_and_features_golden(self):
        """Smoothing, restarts and the peak detector at the feature level (IOT 2)."""
        with tempfile.TemporaryDirectory(prefix="iot-decomp0-", dir="/tmp/opencode") as d:
            executable = self.compile_processing(d)
            subprocess.run([str(executable)], check=True, capture_output=True)

    @unittest.skipUnless(shutil.which("gcc"), "host GCC required")
    def test_decomposition_only_build(self):
        """The decomposition-only level (IOT 1): tonic, peaks and settings.

        A level-1 build stores the tonic and detects the peaks for its D
        packet; any processing request (tonic windows, peak threshold, or the
        history N, which only matters at level 2) is committed at the DMA
        boundary and announced once with the X identifier.
        """
        decomp_only_test = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include "decompose.h"
#include "features.h"

int main(void) {
    assert(iot_feature_config_take()); // startup announcement
    iot_requested_ses_shift_up = iot_requested_ses_shift_down = 1;
    iot_requested_peak_delta_ns = 20;
    assert(iot_feature_settings_pending());
    iot_feature_settings_apply();
    assert(!iot_feature_settings_pending());
    assert(iot_feature_config_take());
    assert(!iot_feature_config_take());
    const uint16_t x[3] = {1000, 2000, 2000};
    iot_decompose(x, 3);
    assert(iot_decomposition_samples() == 3);
    assert(iot_decomposition_tonic()[0] == 1000 && iot_decomposition_tonic()[1] == 1500 &&
           iot_decomposition_tonic()[2] == 1750);
    // Phasic 0, 500, 250: rises 500 >= 20 then falls 250 >= 20 -> one peak at x[1].
    assert(iot_decomposition_peak_count() == 1 && iot_decomposition_peak_indices()[0] == 1);
    // The history request is accepted (and announced) even at this level.
    iot_requested_history_n = 3;
    assert(iot_feature_settings_pending());
    iot_feature_settings_apply();
    assert(iot_feature_history_n() == 3 && iot_feature_config_take());
    return 0;
}
'''
        with tempfile.TemporaryDirectory(prefix="iot-decomp1-", dir="/tmp/opencode") as d:
            executable = self.compile_processing(d, level=1, source=decomp_only_test)
            subprocess.run([str(executable)], check=True, capture_output=True)
