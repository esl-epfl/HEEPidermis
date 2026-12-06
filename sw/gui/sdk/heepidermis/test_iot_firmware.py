"""Exercise the real IoT DMA state machine with host-side peripheral stubs."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class IoTFirmwareTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("gcc"), "host GCC required")
    def test_halves_and_deferred_resize(self):
        source = Path(__file__).resolve().parents[3] / "applications/gui/iot/acquisition.c"
        with tempfile.TemporaryDirectory(prefix="iot-", dir="/tmp/opencode") as directory:
            directory = Path(directory)
            for name in ("dma.h", "core_v_mini_mcu.h", "cheep.h", "csr.h", "hart.h",
                         "syscalls.h", "timer_sdk.h", "VCO_decoder.h", "VCO_sdk.h",
                         "iDAC_ctrl.h"):
                (directory / name).write_text("")
            test = directory / "test.c"
            test.write_text(r'''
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
#define CSR_CLEAR_BITS(...) ((void)0)
#define CSR_SET_BITS(...) ((void)0)
static bool ready;
static unsigned launches, stops, coarse, n_frequency, idac_writes, idac_code;
static void dma_init(void *p) {}
static int vco_set_clock_config(unsigned a, unsigned b) { return 0; }
static int vco_initialize(unsigned a, unsigned b) { return 0; }
static void _writestr(const char *s) { assert(0); }
static int dma_validate_transaction(dma_trans_t *t, int a, int b) { return 0; }
static int dma_load_transaction(dma_trans_t *t) { return 0; }
static int dma_launch(dma_trans_t *t) { ++launches; ready = false; return 0; }
static void dma_stop_circular(unsigned c) { ++stops; }
static bool dma_is_ready(unsigned c) { return ready; }
static unsigned timer_get_cycles(void) { static unsigned t; return t += 10000000; }
static unsigned VCOp_get_coarse(void) { return coarse += 100000; }
static unsigned n_coarse;
static unsigned VCOn_get_coarse(void) { return n_coarse += 60000; }static void wait_for_interrupt(void) { assert(0); }
static unsigned interpolate_Vin_uV(unsigned f) { n_frequency = f; return f; }
static void iDACs_set_currents(unsigned code, unsigned channel) { ++idac_writes; idac_code = code; }
''' + '\n#include "' + str(source) + '"\n' + r'''
int main(void) {
    assert(iot_acquire_start());
    assert(sizeof(buffer) == IOT_BANK_BYTES);
    assert(!trans.hw_fifo_en && src_target.type == DMA_DATA_TYPE_WORD);
    unsigned p, old_size = iot_batch_samples;
    dma_intr_handler_window_done(0);
    assert(iot_acquire(&p) == (uint32_t *)buffer);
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
    assert(trans.win_du == 7 && trans.size_d1_du == 14);
    // Same flow when the drain does deliver its mid-transaction window.
    iot_requested_samples = 9;
    iot_update_settings();
    assert(stops == 2 && launches == 2);
    dma_intr_handler_window_done(0);
    assert(iot_acquire(&p) == (uint32_t *)buffer); // mid-drain half
    iot_update_settings(); // DMA still draining: no apply yet
    assert(launches == 2);
    ready = true;
    assert(iot_acquire(&p) == NULL); // final window swallowed
    iot_update_settings();
    assert(launches == 3 && iot_batch_samples == 9);
    assert(trans.win_du == 9 && trans.size_d1_du == 18);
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
    return 0;
}
''')
            executable = directory / "test"
            subprocess.run(["gcc", "-std=gnu11", "-I", str(directory), str(test),
                            "-o", str(executable)], check=True, capture_output=True)
            subprocess.run([str(executable)], check=True, capture_output=True)
