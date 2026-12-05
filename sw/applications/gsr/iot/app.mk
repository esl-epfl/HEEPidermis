# Copyright 2026 EPFL contributors
# SPDX-License-Identifier: Apache-2.0
# Run from the repository root. Vendor sources are read-only; no sw/build link.
APP := sw/applications/gsr/iot
OUT := build/gsr-iot
DEVICE := hw/vendor/x-heep/sw/device/lib
CC := $(RISCV)/bin/riscv32-unknown-elf-gcc
OBJCOPY := $(RISCV)/bin/riscv32-unknown-elf-objcopy
SIZE := $(RISCV)/bin/riscv32-unknown-elf-size
ARCH ?= rv32imc

INCLUDES := $(APP) $(DEVICE)/runtime $(DEVICE)/base \
    $(DEVICE)/drivers/uart $(DEVICE)/drivers/soc_ctrl \
    $(DEVICE)/drivers/fast_intr_ctrl $(DEVICE)/drivers/gpio \
    $(DEVICE)/drivers/dma sw/external/lib/runtime \
    sw/external/lib/drivers/VCO_decoder sw/external/lib/drivers/iDAC_ctrl \
    sw/external/lib/drivers/REFs_ctrl
SOURCES := $(APP)/main.c $(DEVICE)/crt/crt0.S $(DEVICE)/crt/vectors.S \
    $(DEVICE)/runtime/init.c $(DEVICE)/runtime/handler.c \
    $(DEVICE)/runtime/syscalls.c $(DEVICE)/drivers/uart/uart.c \
    $(DEVICE)/drivers/soc_ctrl/soc_ctrl.c \
    $(DEVICE)/drivers/fast_intr_ctrl/fast_intr_ctrl.c
FLAGS := -march=$(ARCH) -mabi=ilp32 -Os -g -ffunction-sections -fdata-sections \
    -Wall -Wextra $(addprefix -I,$(INCLUDES)) $(addprefix -D,$(CDEFS)) $(COMPILER_FLAGS)

.PHONY: all
all:
	mkdir -p $(OUT) build/sw/app
	$(CC) $(FLAGS) -nostartfiles -specs=nano.specs $(SOURCES) \
	    -T $(APP)/linker/link.ld -Wl,--gc-sections,-Map=$(OUT)/main.map \
	    -Wl,--start-group -lc -lgcc -Wl,--end-group -o $(OUT)/main.elf
	$(OBJCOPY) -O verilog $(OUT)/main.elf $(OUT)/main.hex
	$(OBJCOPY) -O srec $(OUT)/main.elf $(OUT)/main.hex.srec
	$(SIZE) $(OUT)/main.elf
	cp $(OUT)/main.elf $(OUT)/main.hex $(OUT)/main.hex.srec $(OUT)/main.map build/sw/app/
