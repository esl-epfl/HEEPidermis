"""Run the firmware UART command/gating code on the host with MMIO stubs."""

from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


@unittest.skipUnless(shutil.which("gcc"), "Host GCC unavailable")
class DLCFirmwareTests(unittest.TestCase):
    def test_hysteresis_reaches_hardware_configuration_and_metadata(self):
        demo = Path(__file__).resolve().parents[3] / "applications" / "gsr" / "demo"
        dlc = (demo / "dlc_demo.h").read_text().replace('#include "VCO_dlc_sdk.h"', "")
        harness = r'''
#include <stdint.h>
#include <stdbool.h>
#include <stdio.h>
#include <assert.h>
#define GSR_DLC_BUFFER_EVENTS 16
#define SYS_FCLK_HZ 10000000
#define VCO_MAX_FREQUENCY_HZ 1051710
#define VCO_CHANNEL_DIFFERENTIAL 2
#define VCO_STATUS_OK 0
#define DLC_STATUS_OK 0
#define DMA_TRIG_MEMORY 0
#define DMA_DATA_TYPE_WORD 0
typedef struct {
    uint8_t log_level_width, dlvl_format, hysteresis_en, time_bits, discard_bits;
    bool single_shot, halfword_output;
} dlc_config_t;
static dlc_config_t applied;
static int vco_dlc_initialize(int channel, uint32_t rate, const dlc_config_t *config,
                            uint8_t *buffer, uint32_t size, uint32_t samples) {
    applied = *config; return 0;
}
static int dlc_init(const dlc_config_t *config, uint8_t *source, int trigger, int type,
                    uint8_t *buffer, uint32_t size, uint32_t samples) {
    applied = *config; return 0;
}
static int32_t vco_dlc_initial_level(void) { return 10; }
static void dlc_set_initial_level(uint16_t level) {}
static bool dma_is_ready(int channel) { return true; }
static int dlc_start_transaction(void) { return 0; }
static void _writestr(const char *text) { fputs(text, stdout); }
static void field(uint32_t value) { printf(",%u", value); }
static void signed_field(int32_t value) { printf(",%d", value); }
static uint32_t idac_current_code(void) { return 13; }
static uint32_t timer_get_cycles(void) { return 12345; }
''' + dlc + r'''
int main(void) {
    for (uint32_t hysteresis = 0; hysteresis <= 1; ++hysteresis) {
        assert(dlc_prepare(10000, 10000, 520, 700000, 620000, 7, 6, hysteresis) == 0);
        assert(applied.hysteresis_en == hysteresis);
        assert(applied.log_level_width == 7 && applied.time_bits == 6);
    }
    assert(dlc_prepare(10000, 10000, 520, 700000, 620000, 7, 6, 2) == 1);
    return 0;
}
'''
        with tempfile.TemporaryDirectory(prefix="dlc-hysteresis-") as directory:
            source, executable = Path(directory) / "test.c", Path(directory) / "test"
            source.write_text(harness)
            for mode in (0, 1):
                with self.subTest(mode=mode):
                    subprocess.run(["gcc", "-std=c11", f"-DGSR_DIFFERENTIAL_MODE={mode}",
                                    str(source), "-o", str(executable)], check=True, capture_output=True)
                    output = subprocess.run([str(executable)], check=True, capture_output=True, text=True)
                    packets = [line.split(",") for line in output.stdout.splitlines()]
                    self.assertEqual([len(fields) for fields in packets], [15, 15])
                    self.assertEqual([fields[-1] for fields in packets], ["0", "1"])
                    self.assertEqual([fields[11] for fields in packets], [str(mode)] * 2)

    def test_raw_transmission_control_in_all_difference_modes(self):
        demo = Path(__file__).resolve().parents[3] / "applications" / "gsr" / "demo"
        main = (demo / "main.c").read_text()
        acquisition = (demo / "acquisition_demo.h").read_text()
        commands = main[main.index("typedef struct {"):main.index('#include "acquisition_demo.h"')]
        raw_sample = acquisition[acquisition.index("static uint32_t raw_sample("):
                                 acquisition.index("static int run_acquisition(")]
        harness = r'''
#include <stdint.h>
#include <assert.h>
#define IDAC_LSB_NA 40U
#define IDAC_MAX_CODE 255U
#define UART_STATUS_REG_OFFSET 0
#define UART_RDATA_REG_OFFSET 1
#define UART_STATUS_RXEMPTY_BIT 0
#define UART_RDATA_RDATA_MASK 255
#define VCO_MIN_FREQUENCY_HZ 24000
#define VCO_MAX_FREQUENCY_HZ 1051710
typedef struct { int base_addr; } uart_t;
typedef struct { uint32_t p_Hz, n_Hz, p_count, n_count, p_fine, n_fine; } vco_pair_sample_t;
static const char *input;
static int raw_frames;
volatile uint32_t gsr_injected_current_nA = 520;
volatile uint32_t gsr_dlc_enabled = 1;
volatile uint32_t gsr_dlc_compare_raw = 0;
static uint32_t mmio_region_read32(int base, int reg) {
    (void)base;
    return reg == UART_STATUS_REG_OFFSET ? !*input : (uint8_t)*input++;
}
static void _writestr(const char *text) { if (*text == 'R') raw_frames++; }
static void field(uint32_t value) { (void)value; }
static void signed_field(int32_t value) { (void)value; }
static void print_setting(const char *name, uint32_t value, const char *unit) {
    (void)name; (void)value; (void)unit;
}
static uint32_t timer_get_cycles(void) { return 12345; }
static uint32_t idac_current_code(void) { return 13; }
''' + commands + raw_sample + r'''
int main(void) {
    uart_t uart = {0};
    current_command_t command = {0};
    vco_pair_sample_t pair = {700000, 600000, 70, 60, 0, 0};
    assert(raw_sample(0, &pair, 520, 1, 10) == 12345);
#ifdef GSR_USE_DLC
    assert(raw_frames == 0);
#else
    assert(raw_frames == 1);
#endif
    raw_frames = 0;
    input = "C=1\n"; poll_current_command(&uart, &command);
    assert(gsr_dlc_compare_raw == 1);
    assert(raw_sample(1, &pair, 520, 1, 10) == 12345);
    assert(raw_frames == 1);
    input = "C=0\n"; poll_current_command(&uart, &command);
    assert(gsr_dlc_compare_raw == 0);
    raw_frames = 0;
    raw_sample(2, &pair, 520, 1, 10);
#ifdef GSR_USE_DLC
    assert(raw_frames == 0);
#else
    assert(raw_frames == 1);
#endif
    gsr_dlc_enabled = 0; raw_frames = 0;
    raw_sample(3, &pair, 520, 1, 10);
    assert(raw_frames == 1);
    input = "C=2\nI=640\n"; poll_current_command(&uart, &command);
    assert(gsr_dlc_compare_raw == 0);
    assert(gsr_injected_current_nA == 640);
    return 0;
}
'''
        with tempfile.TemporaryDirectory(prefix="dlc-firmware-") as directory:
            source, executable = Path(directory) / "test.c", Path(directory) / "test"
            source.write_text(harness)
            for mode in (0, 1, 2):
                with self.subTest(mode=mode):
                    flags = [f"-DGSR_DIFFERENTIAL_MODE={mode}"]
                    if mode != 2:
                        flags.append("-DGSR_USE_DLC")
                    subprocess.run(["gcc", "-std=c11", *flags, str(source), "-o", str(executable)],
                                   check=True, capture_output=True)
                    subprocess.run([str(executable)], check=True, capture_output=True)
