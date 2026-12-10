"""Who uses each RAM bank in the last firmware build (the panel's memory bars).

The linker map (sw/build/main.map) holds the exact size and address of every
section. ld writes it even when the link fails, so it also shows how much does
not fit. The map alone cannot say which source file each byte belongs to: the
x-heep build links every source except main.c with LTO (link-time
optimisation), which merges them into a single "ltrans" object. So
index_symbols() also compiles each source of the link command on its own
(compile only, no link, into a temporary folder) and reads its symbol table:
a function or array name then identifies its file. This changes nothing in the
build output.

Categories: application files by name (e.g. "features", "decompose", "main"),
"drivers" (drivers, SDKs, BSP), "runtime" (startup, interrupt handlers,
syscalls, power-manager save area), "libs" (precompiled libc/libgcc),
"stack", "heap", "linker" (alignment and holes the linker script leaves, e.g.
between the interrupt vectors and the startup code) and "other" (anything not
identified).

Command line: python -m gui.sdk.heepidermis.memory_map [build_dir]  (from sw/)
"""
from __future__ import annotations

import collections
import re
import shlex
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[4]
BUILD_DIR = ROOT / "sw" / "build"
RECIPE = Path("CMakeFiles") / "main.elf.dir"

STACK, HEAP, LINKER, RUNTIME, DRIVERS, LIBS, OTHER = (
    "stack", "heap", "linker", "runtime", "drivers", "libs", "other")
# Sections that never occupy target RAM (debug info, attributes).
NOT_IN_RAM = (".debug", ".comment", ".riscv.attributes", ".stab", ".gnu.attributes", "/DISCARD/")


@dataclass
class SymbolIndex:
    source_of: Dict[str, str] = field(default_factory=dict)  # symbol -> source file
    # Input section -> [(source file, bytes)], to split sections the map shows
    # as one block without names (e.g. all .gsr_dlc_buffer arrays together).
    section_parts: Dict[str, List[Tuple[str, int]]] = field(default_factory=dict)


@dataclass
class Bank:
    name: str
    origin: int
    length: int  # usable bytes (the linker-script region length)
    parts: Dict[str, int] = field(default_factory=collections.Counter)  # category -> bytes

    @property
    def used(self) -> int:
        return sum(self.parts.values())

    @property
    def overflow(self) -> int:
        return max(0, self.used - self.length)

    @property
    def free(self) -> int:
        return max(0, self.length - self.used)


def category_of(path: str) -> str:
    """Category of a source/object path."""
    path = path.replace("\\", "/")
    if ".a(" in path:
        return LIBS
    name = Path(path).name
    for suffix in (".obj", ".o"):
        if name.endswith(suffix):
            name = name[:-len(suffix)]
    if "/sw/applications/" in path:
        return Path(name).stem  # e.g. "features" for features.c
    if "/runtime/" in path or "/crt/" in path:
        return RUNTIME
    if any(part in path for part in ("/drivers/", "/sdk/", "/bsp/", "/base/")):
        return DRIVERS
    return OTHER


def _read_symbols(objdump: str, obj: Path, source: str, index: SymbolIndex) -> None:
    """Add the defined symbols of one object file to *index*."""
    try:
        table = subprocess.run([objdump, "-t", str(obj)], capture_output=True, text=True,
                               check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return
    # e.g. "00000000 l     O .gsr_dlc_buffer	00000800 buffer"
    for match in re.finditer(r"^[0-9a-f]+ .{7} (\S+)\s+([0-9a-f]+) (\S+)$", table, re.M):
        section, size, name = match.group(1), int(match.group(2), 16), match.group(3)
        if section.startswith("*") or name == section:  # *UND*, *ABS*, section symbols
            continue
        index.source_of.setdefault(name, source)
        if size and not section.startswith(".text"):
            index.section_parts.setdefault(section, []).append((source, size))


def index_symbols(build_dir: Path = BUILD_DIR) -> SymbolIndex:
    """Symbol -> source file for the sources of the last build's link command."""
    recipe = shlex.split((build_dir / RECIPE / "link.txt").read_text())
    flags = dict(re.findall(r"^(\w+) = ?(.*)$", (build_dir / RECIPE / "flags.make").read_text(), re.M))
    gcc = recipe[0]
    objdump = gcc[:-len("gcc")] + "objdump" if gcc.endswith("gcc") else "objdump"
    compile_flags = shlex.split(flags.get("C_FLAGS", "")) + shlex.split(flags.get("C_INCLUDES", ""))
    sources = sorted({arg for arg in recipe if arg.endswith((".c", ".cpp"))})
    # Objects CMake compiled separately (main.c) are already in the build dir.
    prebuilt = [build_dir / arg for arg in recipe if arg.endswith(".obj")]
    index = SymbolIndex()
    with tempfile.TemporaryDirectory(prefix="memory-map-") as tmp:
        def compile_one(numbered):
            number, source = numbered
            obj = Path(tmp) / ("%03d.o" % number)
            result = subprocess.run([gcc, *compile_flags, "-c", source, "-o", str(obj)],
                                    stdin=subprocess.DEVNULL, capture_output=True)
            return source, obj if result.returncode == 0 else None

        with ThreadPoolExecutor(max_workers=8) as pool:
            compiled = list(pool.map(compile_one, enumerate(sources)))
        for source, obj in compiled:
            if obj is not None:  # a failing file only leaves its bytes in "other"
                _read_symbols(objdump, obj, source, index)
    for obj in prebuilt:
        _read_symbols(objdump, obj, str(obj), index)
    return index


def _owner_parts(section: str, obj: str, symbol: str, size: int,
                 index: SymbolIndex) -> List[Tuple[str, int]]:
    """Split one input section of the map into (category, bytes)."""
    if ".a(" in obj:
        return [(LIBS, size)]
    if "ltrans" not in obj:
        # Assembled startup files (crt0.S, vectors.S, ...) appear as /tmp/cc*.o.
        if re.search(r"/cc[^/]*\.o$", obj) and "/tmp" in obj:
            return [(RUNTIME, size)]
        return [(category_of(obj), size)]
    # LTO object: the function/variable name is in the section name
    # (".text.iot_decompose.constprop.0", ".rodata.main.str1.4") or is the
    # first symbol the map lists under it.
    for name in [symbol] + section.split(".")[2:]:
        if name and name in index.source_of:
            return [(category_of(index.source_of[name]), size)]
    # A nameless block (all .gsr_dlc_buffer arrays together): split it like
    # the separately compiled objects split that section.
    shares = index.section_parts.get(section, [])
    total = sum(share for _, share in shares)
    if not total:
        return [(OTHER, size)]
    parts = [(category_of(source), share * size // total) for source, share in shares]
    parts.append((OTHER, size - sum(part for _, part in parts)))  # rounding / unknown
    return parts


def parse_map(text: str, index: SymbolIndex) -> List[Bank]:
    """Bytes per category for every memory region of a GNU ld map."""
    regions = text[text.index("Memory Configuration"):text.index("Linker script and memory map")]
    banks = [Bank(m.group(1), int(m.group(2), 16), int(m.group(3), 16))
             for m in re.finditer(r"^(\w+)\s+0x([0-9a-f]+)\s+0x([0-9a-f]+)", regions, re.M)]
    banks.sort(key=lambda bank: bank.origin)
    body = text[text.index("Linker script and memory map"):]

    bank = None
    ends: Dict[str, int] = {}          # bank name -> end of its last section
    out_name, out_pending = "", False  # current output section
    in_name = None                     # input section whose address line follows
    entry = None                       # last input section: [bank, section, obj, symbol, size]
    entries = []

    def start_output(name, address, size):
        nonlocal bank
        if size == 0 or name.startswith(NOT_IN_RAM):
            return
        # The linker script fills one region after the other, so a section
        # only changes bank when it starts exactly at another bank's origin;
        # otherwise it stays in the current one. This keeps an overflowing
        # section (e.g. a stack running past SRAM0's end) in its own bank.
        at_origin = [b for b in banks if b.origin == address]
        inside = [b for b in banks if b.origin <= address < b.origin + b.length]
        if at_origin:
            bank = at_origin[0]
        elif bank is None and inside:
            bank = inside[0]
        if bank is not None:
            ends[bank.name] = max(ends.get(bank.name, 0), address + size)

    for line in body.splitlines():
        header = re.match(r"^([._A-Za-z/][^\s]*)(?:\s+0x([0-9a-f]+)\s+0x([0-9a-f]+))?", line)
        if header:
            out_name, in_name, entry = header.group(1), None, None
            out_pending = header.group(2) is None
            if not out_pending:
                start_output(out_name, int(header.group(2), 16), int(header.group(3), 16))
            continue
        if out_pending:
            m = re.match(r"^\s+0x([0-9a-f]+)\s+0x([0-9a-f]+)\s*$", line)
            if m:
                start_output(out_name, int(m.group(1), 16), int(m.group(2), 16))
            out_pending = False
            continue
        if bank is None or out_name.startswith(NOT_IN_RAM):
            continue
        fill = re.match(r"^ \*fill\*\s+0x[0-9a-f]+\s+0x([0-9a-f]+)", line)
        if fill:
            size = int(fill.group(1), 16)
            category = {".stack": STACK, ".heap": HEAP,
                        # reserved block where the power manager saves CPU state
                        ".power_manager": RUNTIME}.get(out_name, LINKER)
            bank.parts[category] += size
            continue
        alone = re.match(r"^ (\.[^\s]+|COMMON)\s*$", line)
        if alone:
            in_name = alone.group(1)
            continue
        m = re.match(r"^ (\.[^\s]+|COMMON)?\s+0x([0-9a-f]+)\s+0x([0-9a-f]+)\s+(\S.*)$", line)
        if m and (m.group(1) or in_name):
            size = int(m.group(3), 16)
            entry = [bank, m.group(1) or in_name, m.group(4).strip(), None, size] if size else None
            if entry:
                entries.append(entry)
            in_name = None
            continue
        in_name = None
        symbol = re.match(r"^\s+0x[0-9a-f]+\s+([A-Za-z_][\w.$]*)\s*$", line)
        if symbol and entry is not None and entry[3] is None:
            entry[3] = symbol.group(1)

    for owner_bank, section, obj, symbol, size in entries:
        for category, part in _owner_parts(section, obj, symbol, size, index):
            if part:
                owner_bank.parts[category] += part
    for each in banks:
        # Holes between sections (e.g. 0x80-0x180 after the vector table).
        hole = ends.get(each.name, each.origin) - each.origin - each.used
        if hole > 0:
            each.parts[LINKER] += hole
    return banks


def analyze(build_dir: Path = BUILD_DIR) -> List[Bank]:
    """Banks of the last build; raises FileNotFoundError if it did not link."""
    text = (build_dir / "main.map").read_text(errors="replace")
    return parse_map(text, index_symbols(build_dir))


def main() -> None:
    build_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else BUILD_DIR
    for bank in analyze(build_dir):
        state = ("OVERFLOW %d B" % bank.overflow) if bank.overflow else ("%d B free" % bank.free)
        print("%s: %d / %d B (%s)" % (bank.name, bank.used, bank.length, state))
        for category, size in sorted(bank.parts.items(), key=lambda item: -item[1]):
            print("  %-12s %6d" % (category, size))


if __name__ == "__main__":
    main()
