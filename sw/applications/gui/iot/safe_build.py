"""Cross-build IoT snapshots without writing through sw/build into hw/vendor.

Uses the existing CMake link recipe and generated GSR linker script as read-only
inputs. No generators or make targets are run. Output must be a new directory.
"""
import argparse
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--level", type=int, choices=range(5), required=True)
    parser.add_argument("--debug", type=int, choices=(0, 1), default=0)
    parser.add_argument("--samples", type=int, default=10)
    parser.add_argument("--fs", type=int, default=None,
                        help="override IOT_FS_HZ for a timing benchmark")
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--synthetic", action="store_true",
                        help="benchmark known synthetic conductance on target (snapshot only)")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[4]
    output = args.output.resolve()
    protected = (root / "hw/vendor").resolve()
    if output == protected or protected in output.parents:
        parser.error("output resolves into protected hw/vendor")
    recipe = root / "sw/build/CMakeFiles/main.elf.dir/link.txt"
    command = shlex.split(recipe.read_text())
    original = str(root / "sw/applications/gui/iot")
    if original not in " ".join(command):
        parser.error("existing link recipe is not for gui/iot")
    output.mkdir(parents=True, exist_ok=False)
    source = output / "source"
    source.mkdir()
    for path in args.source.iterdir():
        if path.suffix in (".c", ".h"):
            shutil.copy2(str(path), str(source / path.name))
    config = (source / "iot_config.h").read_text()
    for name, value in (("IOT_PROCESSING_LEVEL", args.level),
                        ("IOT_FEATURES_DEBUG", args.debug),
                        ("IOT_REPORT_SAMPLES", args.samples)):
        config, count = re.subn(r"(#define " + name + r" )\d+",
                               r"\g<1>" + str(value), config)
        assert count == 1, name
    if args.fs is not None:
        config, count = re.subn(r"(#define IOT_FS_HZ )\d+", r"\g<1>" + str(args.fs), config)
        assert count == 1, "IOT_FS_HZ"
    (source / "iot_config.h").write_text(config)
    if args.synthetic:
        main_file = source / "main.c"
        text = main_file.read_text()
        marker = "uint16_t *batch = iot_convert(raw, p_hz);"
        assert text.count(marker) == 1
        text = text.replace(marker, marker + "\n"
            "        // SYNTHETIC BENCHMARK: these are not sensor readings.\n"
            "        for (uint32_t i = 0; i < iot_batch_samples; ++i)\n"
            "            batch[i] = 10000U + ((i * 997U) % 4000U);\n"
            "        iot_batch_status = IOT_STATUS_VALID;\n")
        text = text.replace("gui/iot starting.", "gui/iot SYNTHETIC BENCHMARK starting.")
        main_file.write_text(text)
    # The recipe compiles runtime/driver sources directly. Replace its one
    # prebuilt main object with the snapshot source, and keep all inputs read-only.
    command = [str(source / "main.c") if item.endswith("/main.c.obj")
               else item.replace(original, str(source)) for item in command]
    assert command[-2:] == ["-o", "main.elf"]
    assert "-Wl,-Map=main.map" in command
    for item in command:
        if item.startswith("-Wl,-Map=") and item != "-Wl,-Map=main.map":
            parser.error("unexpected map output in existing recipe")
    (output / "command.txt").write_text(shlex.join(command) + "\n")
    env = dict(os.environ, TMPDIR=str(output))
    with (output / "build.log").open("w") as log:
        result = subprocess.run(command, cwd=str(output), env=env, stdout=log,
                                stderr=subprocess.STDOUT)
    if result.returncode:
        parser.exit(result.returncode, "Build failed; see %s\n" % (output / "build.log"))
    size = command[0].replace("-gcc", "-size")
    result = subprocess.check_output([size, "-A", str(output / "main.elf")], text=True)
    (output / "size.txt").write_text(result)
    print(result)


if __name__ == "__main__":
    main()
