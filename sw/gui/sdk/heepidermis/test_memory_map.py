#!/usr/bin/env python3
"""Tests for the linker-map attribution behind the panel's memory bars.

Run from sw/: python -m unittest gui.sdk.heepidermis.test_memory_map
"""
import unittest

from gui.sdk.heepidermis.memory_map import SymbolIndex, category_of, parse_map

APP = "/repo/sw/applications/gui/iot/"
LTO = "/tmp/ccX.ltrans0.ltrans.o"

# Trimmed GNU ld map: SRAM0 = 0x100 bytes, SRAM1 = 0x100 bytes. The stack
# runs 0x10 bytes past SRAM0's end; vectors and .text leave a 0x10-byte hole.
MAP = """
Memory Configuration

Name             Origin             Length             Attributes
ram0             0x0000000000000000 0x0000000000000100 axrw
ram1             0x0000000000000100 0x0000000000000100 axrw
*default*        0x0000000000000000 0xffffffffffffffff

Linker script and memory map

.vectors        0x0000000000000000       0x10
 .vectors       0x0000000000000000       0x10 /tmp/ccA1b2.o

.text           0x0000000000000020       0x80
 .text.iot_decompose
                0x0000000000000020       0x30 {lto}
                0x0000000000000020                iot_decompose
 .text.helper.constprop.0
                0x0000000000000050       0x20 {lto}
 .text          0x0000000000000070       0x20 /lib/libgcc.a(_udivdi3.o)
 .text.main     0x0000000000000090       0x10 CMakeFiles/main.elf.dir{app}main.c.obj

.stack          0x00000000000000a0       0x70
 *fill*         0x00000000000000a0       0x70 

.gsr_dlc_buffer
                0x0000000000000100       0xc0
 .gsr_dlc_buffer
                0x0000000000000100       0xc0 {lto}

.debug_info     0x0000000000000000     0x9999
 .debug_info    0x0000000000000000     0x9999 {lto}
""".format(lto=LTO, app=APP)


class MemoryMapTest(unittest.TestCase):
    def setUp(self):
        self.index = SymbolIndex(
            source_of={"iot_decompose": APP + "decompose.c", "helper": APP + "features.c"},
            section_parts={".gsr_dlc_buffer": [(APP + "decompose.c", 0x80),
                                               (APP + "features.c", 0x40)]})

    def test_categories(self):
        self.assertEqual(category_of(APP + "features.c"), "features")
        self.assertEqual(category_of("CMakeFiles/main.elf.dir" + APP + "main.c.obj"), "main")
        self.assertEqual(category_of("/x/sw/device/lib/drivers/dma/dma.c"), "drivers")
        self.assertEqual(category_of("/x/sw/external/lib/sdk/VCO/VCO_sdk.c"), "drivers")
        self.assertEqual(category_of("/x/sw/device/lib/runtime/handler.c"), "runtime")
        self.assertEqual(category_of("/lib/libc_nano.a(lib_a-memset.o)"), "libs")

    def test_attribution_and_overflow(self):
        sram0, sram1 = parse_map(MAP, self.index)
        self.assertEqual(dict(sram0.parts), {
            "runtime": 0x10,     # assembled startup object
            "decompose": 0x30,   # LTO section named after the function
            "features": 0x20,    # LTO suffix .constprop.0 stripped
            "libs": 0x20, "main": 0x10,
            "stack": 0x70,       # stays in SRAM0 although it ends past it
            "linker": 0x10})     # hole between .vectors and .text
        self.assertEqual(sram0.used, 0x110)
        self.assertEqual(sram0.overflow, 0x10)
        self.assertEqual(sram0.free, 0)
        # Nameless SRAM1 block split as the separately compiled objects define it.
        self.assertEqual(dict(sram1.parts), {"decompose": 0x80, "features": 0x40})
        self.assertEqual((sram1.overflow, sram1.free), (0, 0x40))


if __name__ == "__main__":
    unittest.main()
