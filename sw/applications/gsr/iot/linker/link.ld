/* Copyright 2026 EPFL contributors
 * SPDX-License-Identifier: Apache-2.0
 * Application-specific SRAM layout; no generated/shared linker changes.
 */
OUTPUT_ARCH(riscv)
ENTRY(_start)

MEMORY
{
    program (rwx) : ORIGIN = 0x00000000, LENGTH = 0x00003fe0
    parameters (rw) : ORIGIN = 0x00003fe0, LENGTH = 0x20
    acquisition (rw) : ORIGIN = 0x00004000, LENGTH = 0x4000
}

SECTIONS
{
    __boot_address = 0x180;
    .vectors 0 : { __vector_start = .; KEEP(*(.vectors)) } > program
    .init 0x180 : { KEEP(*(.init)) KEEP(*(.text.start)) } > program
    .text : { *(.text .text.*) *(.fini) } > program
    .rodata : { *(.rodata .rodata.* .srodata .srodata.*) } > program
    .preinit_array : ALIGN(4) {
        __preinit_array_start = .; KEEP(*(.preinit_array)) __preinit_array_end = .;
    } > program
    .init_array : ALIGN(4) {
        __init_array_start = .; KEEP(*(SORT_BY_INIT_PRIORITY(.init_array.*)))
        KEEP(*(.init_array)) __init_array_end = .;
    } > program
    .fini_array : ALIGN(4) {
        __fini_array_start = .; KEEP(*(SORT_BY_INIT_PRIORITY(.fini_array.*)))
        KEEP(*(.fini_array)) __fini_array_end = .;
    } > program
    .data : ALIGN(4) {
        *(.data .data.*) __global_pointer$ = . + 0x800;
        *(.sdata .sdata.*) *(.got .got.*)
    } > program
    .bss (NOLOAD) : ALIGN(4) {
        __bss_start = .; *(.sbss .sbss.* .bss .bss.* COMMON)
        . = ALIGN(4); __bss_end = .;
    } > program
    .heap (NOLOAD) : ALIGN(4) {
        __heap_start = .; . += 0x40; __heap_end = .;
    } > program
    .stack (NOLOAD) : ALIGN(16) {
        . += 0x400; _sp = .;
    } > program
    _end = .;
    ASSERT(_sp <= ORIGIN(parameters), "IoT firmware/stack overlaps SPI parameters")

    .gsr_parameters ORIGIN(parameters) : {
        KEEP(*(.gsr_parameters))
    } > parameters
    ASSERT(SIZEOF(.gsr_parameters) == 24, "SPI parameter block must contain six 32-bit words")

    .gsr_samples (NOLOAD) : ALIGN(4) { *(.gsr_samples) } > acquisition
    ASSERT(SIZEOF(.gsr_samples) <= LENGTH(acquisition), "Double buffer exceeds sample SRAM")
    /DISCARD/ : { *(.eh_frame .eh_frame.* .comment .note.*) }
}
