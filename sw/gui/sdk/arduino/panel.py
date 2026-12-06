#!/usr/bin/env python3
"""Arduino Nano 33 BLE forwarder as a workspace signal source.

The Arduino (sw/arduino/forwarder) receives HEEPidermis UART packets,
encrypts every line with ChaCha20-Poly1305 and forwards it over BLE. This
panel connects to the board, reassembles and decrypts the frames with the
shared ``protocol.py``, and exposes the decrypted batch packets (``C``
metadata and ``S`` conductance lines, same format as the gui/iot firmware)
as a conductance signal plus optional batch markers. It can also program
the board with the forwarder's setup.sh/flash.sh scripts.
"""

from __future__ import annotations

import asyncio
from bisect import bisect_left, bisect_right
from pathlib import Path
import importlib.util
import queue
import subprocess
import threading
import time
from types import SimpleNamespace
import tkinter as tk
from tkinter import ttk

from ...common.theme import UI_PLOT, UI_MUTED, configure_style

ROOT = Path(__file__).resolve().parents[3]
FORWARDER = ROOT / "arduino" / "forwarder"
DEFAULT_PORT = "/dev/ttyACM0"


def load_protocol():
    """Import the forwarder's protocol module (shared frame format)."""
    spec = importlib.util.spec_from_file_location(
        "arduino_forwarder_protocol", FORWARDER / "protocol.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _BleWorker(threading.Thread):
    """Background thread owning the asyncio loop and the BLE connection."""

    def __init__(self, panel):
        super().__init__(daemon=True)
        self.panel = panel
        self.stop_requested = threading.Event()

    def request_stop(self):
        self.stop_requested.set()
        loop = getattr(self, "loop", None)
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(lambda: None)  # wake pending waits

    def run(self):
        asyncio.run(self._main())

    async def _main(self):
        self.loop = asyncio.get_running_loop()
        protocol = load_protocol()
        key = bytes.fromhex((FORWARDER / "shared_key.hex").read_text().strip())
        from bleak import BleakClient, BleakScanner  # needs bleak + cryptography
        while not self.stop_requested.is_set() and not self.panel.closing:
            try:
                self.panel._set_state("connecting")
                self.panel._log("Scanning for EncryptedUART…")
                device = await BleakScanner.find_device_by_filter(
                    lambda _device, ad: protocol.SERVICE_UUID in
                    [uuid.lower() for uuid in ad.service_uuids], timeout=10.0)
                if device is None:
                    self.panel._log("Board not found; retrying in 2 s.")
                    await asyncio.sleep(2.0)
                    continue
                async with BleakClient(device, timeout=10.0) as client:
                    self.panel._log(f"Connected to {device.name or 'EncryptedUART'} ({device.address}).")
                    self.panel._set_state("connected")
                    fragments = protocol.Reassembler()
                    buffer = bytearray()

                    def notification(_characteristic, data):
                        try:
                            frame = fragments.feed(bytes(data))
                            if frame is not None:
                                plaintext = protocol.decrypt_frame(key, frame)
                                buffer.extend(plaintext)
                                while b"\n" in buffer:
                                    line, _, rest = buffer.partition(b"\n")
                                    buffer[:] = rest
                                    self.panel._handle_line(line.decode("utf-8", "replace"))
                        except Exception as error:
                            self.panel._log(f"Rejected frame: {error}")

                    await client.write_gatt_char(protocol.MODE_UUID, bytes([protocol.MODE_ENCRYPTED]), response=True)
                    await client.start_notify(protocol.DATA_UUID, notification)
                    while client.is_connected and not self.stop_requested.is_set() and not self.panel.closing:
                        await asyncio.sleep(0.2)  # polled so Stop always responds
            except Exception as error:
                if self.stop_requested.is_set() or self.panel.closing:
                    break
                self.panel._log(f"Bluetooth: {error}; retrying in 2 s.")
                await asyncio.sleep(2.0)
            self.panel._set_state("connecting")
        self.panel._set_state("disconnected")


class ArduinoGUI:
    """Minimal device panel: BLE connect, decrypt, plot, program."""

    connect_labels = ("Connect", "Disconnect")

    def __init__(self, root, host=None, reports=None, on_closed=None):
        self.root = root
        self.host, self.reports, self.on_closed = host, reports, on_closed
        self.closing = False
        self.state = "disconnected"
        self.recording_state = "stopped"
        configure_style(root)
        self.events = queue.Queue()
        self.lock = threading.Lock()
        # Frozen at the first decrypted sample; snapshots use it as clock origin.
        self.first_sample_clock = None
        self.times = []
        self.conductance = []  # µS
        self.batch_markers = []
        self.fs_hz = 0.0
        self.worker = None
        self.flash_process = None
        self._build(host, reports)
        root.after(100, self._poll)

    # ------------------------------------------------------------- layout

    def _build(self, host, reports):
        parent = host if host is not None else self.root
        frame = ttk.Frame(parent)
        frame.pack(fill="x", padx=8, pady=4)
        frame.columnconfigure(1, weight=1)
        ttk.Label(frame, text="BLE address (optional)").grid(row=0, column=0, sticky="w")
        self.address = tk.StringVar()
        ttk.Entry(frame, textvariable=self.address, width=18).grid(row=0, column=1, sticky="ew", padx=(8, 0))
        ttk.Label(frame, text="Serial port").grid(row=1, column=0, sticky="w")
        self.port = tk.StringVar(value=DEFAULT_PORT)
        ttk.Entry(frame, textvariable=self.port, width=18).grid(row=1, column=1, sticky="ew", padx=(8, 0))
        self.program_button = ttk.Button(frame, text="Program Arduino", command=self.program)
        self.program_button.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.notice = tk.StringVar(value="Disconnected")
        ttk.Label(frame, textvariable=self.notice, wraplength=520).grid(row=3, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        log_host = reports if reports is not None else parent
        self.log = tk.Text(log_host, height=6, background=UI_PLOT, foreground=UI_MUTED,
                           state="disabled", wrap="word")
        self.log.pack(fill="both", expand=True, padx=8, pady=(4, 8))

    def _log(self, message):
        self.events.put(("log", f"[{time.strftime('%H:%M:%S')}] {message}"))

    def _set_state(self, state):
        self.state = state
        self.events.put(("state", state))

    def _poll(self):
        if self.closing:
            return
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self.log.configure(state="normal")
                    self.log.insert("end", payload + "\n")
                    self.log.see("end")
                    self.log.configure(state="disabled")
                elif kind == "state":
                    self.state = payload
                    self.notice.set(self.connection()[1])
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    # --------------------------------------------------------- connection

    def connection(self):
        if self.state == "connecting":
            return "warning", "Scanning for EncryptedUART…"
        if self.state == "connected":
            if self.recording_state == "running":
                return "ok", f"Recording · {self.fs_hz:g} Hz"
            return "ok", "Connected · ready"
        return "off", "Disconnected"

    def connect_toggle(self):
        if self.worker is None or not self.worker.is_alive():
            self.worker = _BleWorker(self)
            self.worker.start()
        else:
            self.worker.request_stop()

    def transport(self, action):
        if action == "start":
            with self.lock:
                self.recording_state = "running"
                self.times = []
                self.conductance = []
                self.batch_markers = []
                self.first_sample_clock = None
        elif action == "pause":
            self.recording_state = "paused"
        elif action == "stop":
            self.recording_state = "stopped"
            with self.lock:
                self.times = []
                self.conductance = []
                self.batch_markers = []
                self.first_sample_clock = None

    def transport_state(self):
        if self.state == "connecting":
            return "busy"
        return "running" if self.recording_state == "running" else "idle"

    # ------------------------------------------------------- packet input

    def _handle_line(self, line):
        """Parse one decrypted packet; same C/S format as the heepidermis source."""
        if self.recording_state != "running":
            return
        fields = line.split(",")
        now = time.monotonic()
        try:
            if fields[0] == "C" and len(fields) == 5:
                mode, current_code, fs_hz, report_samples = map(int, fields[1:])
                if fs_hz <= 0 or report_samples <= 0 or not 0 <= current_code <= 255:
                    raise ValueError("invalid batch metadata")
                with self.lock:
                    self.fs_hz = float(fs_hz)
                self._log(f"Batch: mode {mode} · {fs_hz} Hz · {report_samples} samples/batch · code {current_code}")
            elif fields[0] == "S" and len(fields) > 1:
                values = [int(value) for value in fields[1:]]
                if any(value < 0 for value in values):
                    raise ValueError("negative conductance")
                with self.lock:
                    rate = max(1.0, self.fs_hz or 10.0)
                    if self.first_sample_clock is None:
                        # Anchor the clock at the start of this first window.
                        self.first_sample_clock = now - len(values) / rate
                    end = (self.times[-1] if self.times else 0.0) + len(values) / rate
                    self.batch_markers.append(end)  # one marker per completed batch
                    # Samples span the reporting window that just ended.
                    for index, conductance_ns in enumerate(values):
                        elapsed = max(0.0, end - (len(values) - 1 - index) / rate)
                        self.times.append(elapsed)
                        self.conductance.append(conductance_ns / 1000.0)
            else:
                self._log(f"Ignored packet: {line[:60]}")
        except ValueError as error:
            self._log(f"Invalid packet: {error}")

    # ---------------------------------------------------- workspace hooks

    def signals(self):
        return {
            "conductance_uS": {"label": "Skin conductance", "unit": "µS", "primary": True},
            "batch_marker": {"label": "Batch marker", "unit": "", "kind": "markers", "group": "batch"},
        }

    def get_series(self, low=None, high=None):
        with self.lock:
            times, values = list(self.times), list(self.conductance)
        return self._series(times, values, low, high)

    @staticmethod
    def _series(times, values, low, high):
        if low is not None:
            first = max(0, bisect_left(times, low))
            last = len(times) if high is None else max(first, bisect_left(times, high))
            times, values = times[first:last], values[first:last]
        return {"conductance_uS": {"times": times, "values": values, "segments": [0] * len(times)}}

    def invalid_spans(self, low=None, high=None):
        return []

    def plot_snapshot(self, requested=()):
        with self.lock:
            times, values = list(self.times), list(self.conductance)
            # The optional "batch marker" signal row overlays one event line
            # per C packet; hidden rows request nothing and get no markers.
            markers = tuple(self.batch_markers) if "batch_marker" in set(requested) else ()
            first_sample_clock = self.first_sample_clock

        def get_markers(low, high):
            return [(stamp, "batch", "blue")
                    for stamp in markers[bisect_left(markers, low):bisect_right(markers, high)]]

        def get_series(low=None, high=None):
            return ArduinoGUI._series(times, values, low, high)

        return SimpleNamespace(get_series=get_series, get_markers=get_markers,
                               invalid_spans=lambda *_args: [],
                               signals=self.signals,
                               revision=(len(times), len(markers)),
                               clock_origin=first_sample_clock,
                               latest=times[-1] if times else 0.0)

    def recording_snapshot(self):
        with self.lock:
            times, values = list(self.times), list(self.conductance)
        return {"count": len(times), "columns": ("time_s", "conductance_uS"),
                "rows": lambda: zip(times, values), "sidecars": {}}

    # ------------------------------------------------------- programming

    def program(self):
        if self.state != "disconnected":
            self._log("Disconnect before programming: the flasher needs the USB bootloader port.")
            return
        if self.flash_process is not None and self.flash_process.poll() is None:
            self._log("Programming already running.")
            return
        port = self.port.get().strip() or DEFAULT_PORT

        def run():
            try:
                # setup.sh installs the Arduino CLI and core; skip it once present.
                steps = [] if (FORWARDER / ".tools" / "arduino-cli").exists() else [["./setup.sh"]]
                steps.append(["./flash.sh", port])
                for command in steps:
                    self._log(f"$ {' '.join(command)}")
                    self.flash_process = subprocess.Popen(
                        command, cwd=FORWARDER, stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT, text=True, bufsize=1)
                    for line in self.flash_process.stdout:
                        self.events.put(("log", line.rstrip()))
                    if self.flash_process.wait() != 0:
                        self._log("Programming failed.")
                        return
                self._log("Programming finished; press reset if the board does not reboot on its own.")
            except OSError as error:
                self._log(f"Programming failed: {error}")

        threading.Thread(target=run, daemon=True).start()

    # ------------------------------------------------------ configuration

    def configuration_snapshot(self):
        return {"address": self.address.get(), "port": self.port.get()}

    def apply_configuration(self, values):
        if not isinstance(values, dict):
            return
        if isinstance(values.get("address"), str):
            self.address.set(values["address"])
        if isinstance(values.get("port"), str) and values["port"]:
            self.port.set(values["port"])

    def close(self):
        if self.closing:
            return
        self.closing = True
        if self.worker is not None:
            self.worker.request_stop()
            self.worker.join(timeout=5.0)
        if self.on_closed:
            self.root.after(0, self.on_closed)


def main():
    root = tk.Tk()
    root.title("Arduino BLE source")
    ArduinoGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
