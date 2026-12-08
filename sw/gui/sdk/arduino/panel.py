#!/usr/bin/env python3
"""Arduino Nano 33 BLE forwarder as a workspace signal source.

The Arduino (sw/arduino/forwarder) receives HEEPidermis UART packets,
encrypts every line with ChaCha20-Poly1305 and forwards it over BLE. This
panel connects to the board, reassembles and decrypts the frames with the
shared ``protocol.py``, and hands each decrypted line to the same decoder as the
heepidermis UART source, so both offer the same workspace signals. It can also program the board with the forwarder's setup.sh/flash.sh
scripts.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import importlib.util
import queue
import subprocess
import threading
import time
import tkinter as tk
from tkinter import ttk

from ...common.theme import UI_PLOT, UI_MUTED, configure_style
from ..heepidermis.panel import PacketHistory, VCOGui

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
        try:
            protocol = load_protocol()
            key = bytes.fromhex((FORWARDER / "shared_key.hex").read_text().strip())
            from bleak import BleakClient, BleakScanner  # needs bleak + cryptography
        except Exception as error:
            # Without this, a broken environment kills the thread silently.
            self.panel._log(f"Cannot start the BLE worker: {error}")
            self.panel._set_state("disconnected")
            return
        scan_failures = 0
        while not self.stop_requested.is_set() and not self.panel.closing:
            try:
                self.panel._set_state("connecting")
                self.panel._log("Scanning for EncryptedUART…")
                device = await BleakScanner.find_device_by_filter(
                    lambda _device, ad: protocol.SERVICE_UUID in
                    [uuid.lower() for uuid in ad.service_uuids], timeout=10.0)
                if device is None:
                    scan_failures += 1
                    if scan_failures == 3:
                        # A client that died without disconnecting (crash, kill)
                        # leaves the link up: the board then stops advertising
                        # and every scan times out until the link is cleared.
                        self.panel._log("Still not found. If a program that used "
                                        "the board crashed, its BLE link is stuck: "
                                        "run `bluetoothctl disconnect` on the board "
                                        "or press the board's reset button once, "
                                        "then Connect again.")
                    self.panel._log("Board not found; retrying in 2 s.")
                    await asyncio.sleep(2.0)
                    continue
                scan_failures = 0
                async with BleakClient(device, timeout=10.0) as client:
                    self.panel._log(f"Connected to {device.name or 'EncryptedUART'} ({device.address}).")
                    self.panel._set_state("connected")
                    fragments = protocol.Reassembler()
                    stream = protocol.LineStream()
                    last_rx = time.monotonic()
                    last_idle_log = 0.0

                    def notification(_characteristic, data):
                        nonlocal last_rx
                        last_rx = time.monotonic()
                        try:
                            frame = fragments.feed(bytes(data))
                            if frame is not None:
                                # One reassembled frame = one encrypted piece of
                                # a UART line (version | nonce | ct | Poly1305 tag).
                                hexed = frame.hex()
                                if len(hexed) > 64:
                                    hexed = hexed[:64] + "…"
                                self.panel._log(f"ENC {len(frame):3d} B  {hexed}", "enc")
                                plaintext = protocol.decrypt_frame(key, frame)
                                # The forwarder splits long UART lines across
                                # frames and re-adds the line's newline to the
                                # last piece, so the decrypted bytes concatenate
                                # back into newline-delimited lines.
                                nonce = int.from_bytes(frame[1:13], "big")
                                for line in stream.feed(plaintext, nonce):
                                    text = line.decode("utf-8", "replace").rstrip("\r")
                                    shown = text if len(text) <= 120 else text[:120] + "…"
                                    self.panel._log(f"DEC {shown}", "dec")
                                    self.panel._handle_line(text)
                        except Exception as error:
                            stream.lost()
                            self.panel._log(f"Rejected frame: {error}")

                    await client.write_gatt_char(protocol.MODE_UUID, bytes([protocol.MODE_ENCRYPTED]), response=True)
                    await client.start_notify(protocol.DATA_UUID, notification)
                    while client.is_connected and not self.stop_requested.is_set() and not self.panel.closing:
                        await asyncio.sleep(0.2)  # polled so Stop always responds
                        # Idle heartbeat: as long as these keep appearing, the
                        # worker loop and the BLE link are alive and the board
                        # simply forwards no complete UART lines. If they stop,
                        # the link or the worker really is stuck.
                        idle = time.monotonic() - last_rx
                        if idle > 3.0 and time.monotonic() - last_idle_log > 10.0:
                            last_idle_log = time.monotonic()
                            self.panel._log(f"No data for {int(idle)} s — connected and "
                                            "subscribed; the board is sending no complete "
                                            "UART lines.")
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
        self.new_recording = False  # Stop was pressed: next Start clears
        configure_style(root)
        self.events = queue.Queue()
        self.lock = threading.Lock()
        self.decoder = PacketHistory(self._log)  # parsed data of this recording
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
        panes = ttk.Frame(log_host)
        panes.pack(fill="both", expand=True, padx=8, pady=(4, 8))
        panes.rowconfigure(1, weight=1)
        monitors = []
        titles = ("Encrypted (Arduino → BLE)", "Decrypted packets", "Notes and status")
        for column, title in enumerate(titles):
            padx = (8 if column else 0, 0)
            panes.columnconfigure(column, weight=1, uniform="monitor")
            ttk.Label(panes, text=title).grid(row=0, column=column, sticky="w", padx=padx)
            # A small requested width lets the three columns share narrow windows.
            monitor = tk.Text(panes, width=20, height=6, background=UI_PLOT,
                              foreground=UI_MUTED, state="disabled", wrap="word")
            monitor.grid(row=1, column=column, sticky="nsew", padx=padx)
            monitors.append(monitor)
        self.log, self.dec_log, self.info_log = monitors

    def _log(self, message, stream="info"):
        """Queue a line for one monitor: "enc" frames, "dec" packets or "info"."""
        self.events.put(("log", (stream, f"[{time.strftime('%H:%M:%S')}] {message}")))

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
                    stream, text = payload
                    widget = {"enc": self.log, "dec": self.dec_log}.get(stream, self.info_log)
                    widget.configure(state="normal")
                    widget.insert("end", text + "\n")
                    # Bound each monitor: keep roughly the last 1000 lines so a
                    # continuous packet stream cannot grow the widget forever.
                    line_count = int(float(widget.index("end-1c")))
                    if line_count > 1000:
                        widget.delete("1.0", f"{line_count - 800}.0")
                    widget.see("end")
                    widget.configure(state="disabled")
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
                return "ok", f"Recording · {self.decoder.applied_sampling_hz:g} Hz"
            return "ok", "Connected · ready"
        return "off", "Disconnected"

    def connect_toggle(self):
        if self.worker is None or not self.worker.is_alive():
            self.worker = _BleWorker(self)
            self.worker.start()
        else:
            self.worker.request_stop()

    def transport(self, action):
        # Same as the heepidermis source: Pause and Stop both keep the data,
        # Start continues after Pause and begins anew after Stop or a load.
        if action == "start" and self.recording_state != "running":
            if self.new_recording or self.decoder.loaded_recording is not None:
                self.clear_recording()
            with self.lock:
                self.decoder.segment_id += 1  # do not draw across the pause
                self.recording_state = "running"
        elif action in ("pause", "stop"):
            self.recording_state = "stopped"
            if action == "stop":
                self.new_recording = True

    def clear_recording(self):
        with self.lock:
            self.decoder = PacketHistory(self._log)
        self.new_recording = False

    def load_prepared_recording(self, path, prepared):
        """Show a saved recording; ``prepared`` as for the heepidermis source."""
        self.clear_recording()
        with self.lock:
            self.decoder.__dict__.update(vars(prepared[0]))
            self.decoder.loaded_recording = Path(path)
        return path

    def restore_device_signals(self, signals, offset_s):
        with self.lock:
            self.decoder.restore_device_signals(signals, offset_s)
            self.decoder.loaded_recording = self.decoder.loaded_recording or True

    def transport_state(self):
        if self.state == "connecting":
            return "busy"
        return "running" if self.recording_state == "running" else "idle"

    # ------------------------------------------------------- packet input

    def _handle_line(self, line):
        """Decode one decrypted packet with the heepidermis packet decoder."""
        if self.recording_state != "running":
            return
        with self.lock:
            handled = self.decoder.feed(line, time.monotonic())
        if line.startswith("[i]"):
            # Informational firmware message, e.g. the forwarder's
            # "[i] EncryptedUART FW x.y" version line sent once per session.
            self._log(f"Info: {line}")
        elif not handled:
            self._log(f"Ignored packet: {line[:60]}")

    # ---------------------------------------------------- workspace hooks

    def signals(self):
        return VCOGui.signals(None)  # same catalogue as the heepidermis source

    def plot_snapshot(self, requested=()):
        with self.lock:
            return self.decoder.plot_snapshot(requested)

    def get_series(self, low=None, high=None):
        return self.plot_snapshot().get_series(low, high)

    def invalid_spans(self, low=None, high=None):
        return self.plot_snapshot().invalid_spans(low, high)

    def recording_snapshot(self):
        with self.lock:
            recording = self.decoder.recording_snapshot()
        recording["sidecars"] = {}
        return recording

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
                        self._log(line.rstrip())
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
