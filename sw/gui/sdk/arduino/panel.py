#!/usr/bin/env python3
"""Arduino Nano 33 BLE forwarder as a workspace signal source.

The Arduino (sw/arduino/forwarder) receives HEEPidermis UART packets,
encrypts every line with ChaCha20-Poly1305 and forwards it over BLE. This
panel connects to the board, reassembles and decrypts the frames with the
shared ``protocol.py``, and exposes the decrypted batch packets (``C``
metadata, ``S`` conductance and ``D`` tonic/phasic decomposition lines, same
format as the gui/iot firmware) as workspace signals plus optional batch
markers. It can also program the board with the forwarder's setup.sh/flash.sh
scripts.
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
from ...common.batch import Batch, BatchClock, parse_batch, sample_times

ROOT = Path(__file__).resolve().parents[3]
FORWARDER = ROOT / "arduino" / "forwarder"
DEFAULT_PORT = "/dev/ttyACM0"
# MAX_LINE in firmware/ble_forwarder/ble_forwarder.ino: the board buffers
# UART lines up to this many bytes (longer ones are dropped) and splits them
# over multiple encrypted frames, so this no longer limits the frame size.
# An S line of N samples needs up to 2 + 6·N bytes ("S," + uint16 values).
FORWARDER_MAX_LINE = 2048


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
                                self.panel._log(f"ENC {len(frame):3d} B  {hexed}")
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
                                            "UART lines (lines over 2048 bytes are dropped "
                                            "as oversized).")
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
        self.segments = []
        self.batch_markers = []
        # gui/iot decomposition packets (D, level 1): device tonic (nS) and
        # phasic (signed nS) components, one pair per processed sample.
        self.decomp_times = []
        self.decomp_tonic_ns = []
        self.decomp_phasic_ns = []
        self.decomp_clock = BatchClock()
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
        panes = ttk.Frame(log_host)
        panes.pack(fill="both", expand=True, padx=8, pady=(4, 8))
        panes.columnconfigure(0, weight=1)
        panes.columnconfigure(1, weight=1)
        panes.rowconfigure(1, weight=1)
        ttk.Label(panes, text="Encrypted (Arduino → BLE)").grid(row=0, column=0, sticky="w")
        ttk.Label(panes, text="Decrypted packets").grid(row=0, column=1, sticky="w", padx=(8, 0))
        self.log = tk.Text(panes, height=6, background=UI_PLOT, foreground=UI_MUTED,
                           state="disabled", wrap="word")
        self.log.grid(row=1, column=0, sticky="nsew")
        self.dec_log = tk.Text(panes, height=6, background=UI_PLOT, foreground=UI_MUTED,
                               state="disabled", wrap="word")
        self.dec_log.grid(row=1, column=1, sticky="nsew", padx=(8, 0))

    def _log(self, message, stream="enc"):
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
                    widget = self.dec_log if stream == "dec" else self.log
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
                self.segments = []
                self.batch_markers = []
                self.decomp_times = []
                self.decomp_tonic_ns = []
                self.decomp_phasic_ns = []
                self.decomp_clock = BatchClock()
                self.batch_spans = {}
                self.first_sample_clock = None
        elif action == "pause":
            self.recording_state = "paused"
        elif action == "stop":
            self.recording_state = "stopped"
            with self.lock:
                self.times = []
                self.conductance = []
                self.segments = []
                self.batch_markers = []
                self.decomp_times = []
                self.decomp_tonic_ns = []
                self.decomp_phasic_ns = []
                self.decomp_clock = BatchClock()
                self.batch_spans = {}
                self.first_sample_clock = None

    def transport_state(self):
        if self.state == "connecting":
            return "busy"
        return "running" if self.recording_state == "running" else "idle"

    # ------------------------------------------------------- packet input

    def _handle_line(self, line):
        """Parse one decrypted packet; same C/S/D format as the heepidermis source."""
        if self.recording_state != "running":
            return
        fields = line.split(",")
        now = time.monotonic()
        try:
            if fields[0] == "C" and len(fields) in (5, 9):
                mode, current_code, fs_hz, report_samples = map(int, fields[1:5])
                if fs_hz <= 0 or report_samples <= 0 or not 0 <= current_code <= 255:
                    raise ValueError("invalid batch metadata")
                with self.lock:
                    self.fs_hz = float(fs_hz)
                self._log(f"Batch: mode {mode} · {fs_hz} Hz · {report_samples} samples/batch · code {current_code}", "dec")
                if len(fields) == 9:
                    # Optional gui/iot diagnostics: chained coarse deltas and
                    # the P/N curve rates they imply (PROTOCOL.md).
                    p_cycles, n_cycles, p_hz, n_hz = map(int, fields[5:9])
                    self._log(f"diagnostics: P {p_hz} Hz · N {n_hz} Hz "
                              f"(chains {p_cycles}/{n_cycles})", "dec")
                needed = 64 + 6 * report_samples  # Timing header + uint16 values
                if needed > FORWARDER_MAX_LINE:
                    self._log(f"WARNING: {report_samples} samples per batch makes an S line "
                              f"up to {needed} bytes; the board buffers lines up to "
                              f"{FORWARDER_MAX_LINE} B and drops longer ones, so these "
                              f"batches may be dropped. Use ~{(FORWARDER_MAX_LINE - 64) // 6} "
                              "samples or fewer.", "dec")
            elif fields[0] == "D" and len(fields) > 1 and fields[1] == "@1":
                # gui/iot decomposition packet (level 1): interleaved tonic
                # (uint16 nS) and phasic (int32 nS) components; the header
                # count is twice the number of processed samples.
                if len(fields) < 7:
                    raise ValueError("Bad decomposition packet")
                batch_id, end_ms, rate, code, count = map(int, fields[2:7])
                values = [int(value) for value in fields[7:]]
                if (not 0 <= batch_id <= 0xffffffff or end_ms < 0 or rate <= 0
                        or not 0 <= code <= 255 or count != len(values)
                        or count % 2):
                    raise ValueError("Invalid decomposition packet")
                if not all(0 <= values[i] <= 65535 if i % 2 == 0
                           else -0x80000000 <= values[i] <= 0x7fffffff
                           for i in range(len(values))):
                    raise ValueError("Invalid decomposition component")
                samples = count // 2
                # D uses its own clock: in a debug stream its packet shares
                # the S batch id, which the S clock would reject as a duplicate.
                clock = getattr(self, "decomp_clock", None)
                if clock is None:
                    clock = self.decomp_clock = BatchClock()
                with self.lock:
                    if clock.origin is None:
                        clock.origin = self.first_sample_clock
                    placement = clock.place(
                        Batch(values, float(rate), batch_id, end_ms, code,
                              duration_s=samples / rate), now)
                    if placement is None:
                        return
                    end, _gap = placement
                    start = clock.start
                    # Debug stream: reuse the span the S packet of the same
                    # batch was placed on, so S and D samples coincide.
                    span = getattr(self, "batch_spans", {}).get(batch_id)
                    if span is not None:
                        start, end = span
                    if self.first_sample_clock is None:
                        self.first_sample_clock = clock.origin
                    # A skipped/invalid decomposition arrives with count 0: its
                    # header still advances the clock, but there is nothing to plot.
                    # Samples spread evenly over the measured batch interval.
                    for index, stamp in enumerate(sample_times(start, end, samples)):
                        self.decomp_times.append(stamp)
                        self.decomp_tonic_ns.append(float(values[2 * index]))
                        self.decomp_phasic_ns.append(float(values[2 * index + 1]))
            elif fields[0] == "S" and len(fields) > 1:
                batch = parse_batch(line, self.fs_hz or 10.0)
                values, rate = batch.values, batch.rate
                with self.lock:
                    if self.first_sample_clock is None or not hasattr(self, "batch_clock"):
                        self.batch_clock = BatchClock()
                        self.batch_clock.origin = self.first_sample_clock
                    placement = self.batch_clock.place(batch, now)
                    if placement is None:
                        return
                    end, gap = placement
                    start = self.batch_clock.start
                    if batch.batch_id is not None:
                        spans = self.__dict__.setdefault("batch_spans", {})
                        spans[batch.batch_id] = (start, end)
                        for stale in list(spans)[:-64]:
                            del spans[stale]
                    self.first_sample_clock = self.batch_clock.origin
                    self.fs_hz = rate  # Timed S works even when C was lost.
                    segment = (self.segments[-1] if self.segments else 0) + int(gap)
                    if gap:
                        self._log(f"Capture gap before batch {batch.batch_id}; preserving device timing.", "dec")
                    self.batch_markers.append(end)  # one marker per completed batch
                    # Samples spread evenly over the reporting window that
                    # just ended (the device rate may differ from nominal).
                    stamps = sample_times(start, end, len(values))
                    for index, conductance_ns in enumerate(values):
                        self.times.append(stamps[index])
                        self.conductance.append(conductance_ns / 1000.0)
                        self.segments.append(segment)
            elif fields[0].startswith("[i]"):
                # Informational firmware message, e.g. the forwarder's
                # "[i] EncryptedUART FW x.y" version line sent once per session.
                self._log(f"Info: {line}", "dec")
            else:
                self._log(f"Ignored packet: {line[:60]}", "dec")
        except ValueError as error:
            self._log(f"Invalid packet: {error}", "dec")

    # ---------------------------------------------------- workspace hooks

    def signals(self):
        return {
            "conductance_uS": {"label": "Skin conductance", "unit": "µS", "primary": True},
            "batch_marker": {"label": "Batch marker", "unit": "", "kind": "markers", "group": "batch"},
            # gui/iot decomposition packets (D, level 1): the device's own
            # tonic/phasic split, one point per processed sample.
            "device_tonic_ns": {"label": "Device tonic component", "unit": "nS"},
            "device_phasic_ns": {"label": "Device phasic component", "unit": "nS"},
        }

    def get_series(self, low=None, high=None):
        with self.lock:
            times, values = list(self.times), list(self.conductance)
            segments = list(self.segments)
            decomp_times = list(self.decomp_times)
            decomp_tonic = list(self.decomp_tonic_ns)
            decomp_phasic = list(self.decomp_phasic_ns)
        return self._series(times, values, low, high, segments,
                            decomp_times, decomp_tonic, decomp_phasic)

    @staticmethod
    def _series(times, values, low, high, segments=None,
                decomp_times=(), decomp_tonic=(), decomp_phasic=()):
        segments = [0] * len(times) if segments is None else segments
        if low is not None:
            first = max(0, bisect_left(times, low))
            last = len(times) if high is None else max(first, bisect_left(times, high))
            times, values = times[first:last], values[first:last]
            segments = segments[first:last]
            first = max(0, bisect_left(decomp_times, low))
            last = (len(decomp_times) if high is None
                    else max(first, bisect_left(decomp_times, high)))
            decomp_times = decomp_times[first:last]
            decomp_tonic = decomp_tonic[first:last]
            decomp_phasic = decomp_phasic[first:last]
        series = {"conductance_uS": {"times": times, "values": values, "segments": segments}}
        if decomp_times:
            series["device_tonic_ns"] = {"times": decomp_times, "values": decomp_tonic,
                                         "segments": None}
            series["device_phasic_ns"] = {"times": decomp_times, "values": decomp_phasic,
                                          "segments": None}
        return series

    def invalid_spans(self, low=None, high=None):
        return []

    def plot_snapshot(self, requested=()):
        with self.lock:
            times, values = list(self.times), list(self.conductance)
            segments = list(self.segments)
            decomp_times = list(self.decomp_times)
            decomp_tonic = list(self.decomp_tonic_ns)
            decomp_phasic = list(self.decomp_phasic_ns)
            # The optional "batch marker" signal row overlays one event line
            # per C packet; hidden rows request nothing and get no markers.
            markers = tuple(self.batch_markers) if "batch_marker" in set(requested) else ()
            first_sample_clock = self.first_sample_clock

        def get_markers(low, high):
            return [(stamp, "batch", "blue")
                    for stamp in markers[bisect_left(markers, low):bisect_right(markers, high)]]

        def get_series(low=None, high=None):
            return ArduinoGUI._series(times, values, low, high, segments,
                                      decomp_times, decomp_tonic, decomp_phasic)

        latest = max(times[-1] if times else 0.0,
                     decomp_times[-1] if decomp_times else 0.0)
        return SimpleNamespace(get_series=get_series, get_markers=get_markers,
                               invalid_spans=lambda *_args: [],
                               signals=self.signals,
                               revision=(len(times), len(markers), len(decomp_times)),
                               clock_origin=first_sample_clock,
                               latest=latest)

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
