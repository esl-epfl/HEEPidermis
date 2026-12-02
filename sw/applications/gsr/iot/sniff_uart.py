#!/usr/bin/env python3
"""Print the IoT UART's batch headers and integer-nS samples as received."""

import argparse
import sys

import serial


def sniff(stream, output):
    """A comma-separated header is followed by exactly sample_count lines."""
    while True:
        header = stream.readline().decode("ascii").strip()
        # Allows attaching partway through a batch: find the next header.
        if header.count(",") != 3:
            continue
        mode, idac_code, sampling_frequency_hz, sample_count = map(int, header.split(","))
        output.write("{},{},{},{}\n".format(mode, idac_code, sampling_frequency_hz, sample_count))
        for _ in range(sample_count):
            output.write(stream.readline().decode("ascii").rstrip("\r\n") + "\n")
        output.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", help="UART device, e.g. /dev/ttyUSB2")
    parser.add_argument("--baud", type=int, default=500000, help="default: 500000 at a 10 MHz chip clock")
    args = parser.parse_args()
    try:
        with serial.Serial(args.port, args.baud) as uart:
            sniff(uart, sys.stdout)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
