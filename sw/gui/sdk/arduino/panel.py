#!/usr/bin/env python3
"""The kHEEP node (Arduino Nano 33 BLE in front of the HEEPidermis) as a workspace source.

The board (sw/arduino/forwarder) is a kHEEP Calm node: it forwards the
HEEPidermis' UART lines in frames sealed with the node's keys, and checks
every command. This panel holds the BLE connection and, with the node's key
file (kHEEP Calm ``keys/node/<id>.json``, chosen under "Node keys"):

- shows the device's lines (the same decoder as the heepidermis UART source)
  and autosaves them (``outs/arduino_last_output.csv`` and its sidecars,
  ``.frames.csv`` holding every frame encrypted and decrypted);
- is the kHEEP gateway's node link (TCP 127.0.0.1:7733; ``node_link.py``):
  frames to the dashboard, its commands to the board, and the commands for the
  chip run on the HEEPidermis panel over JTAG (``device_commands.py``);
- without a dashboard, opens a session itself so the board streams anyway.

It also programs the board (``flash.sh``) with the selected keys.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import importlib.util
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, ttk

from ...common.theme import UI_PLOT, UI_MUTED, configure_style
from ..heepidermis.panel import OUT_DIR, PacketHistory, VCOGui
from .device_commands import DeviceCommands
from .node_link import DEFAULT_PORT, GatewayServer, NodeHost

ROOT = Path(__file__).resolve().parents[3]
FORWARDER = ROOT / "arduino" / "forwarder"
DEFAULT_PORT_SERIAL = "/dev/ttyACM0"
DEFAULT_KEYS = ROOT.parents[1].parent / "kheep-calm" / "keys" / "node" / "00000001.json"
AUTOSAVE = OUT_DIR / "arduino_last_output.csv"
LOCAL_SESSION_AFTER_S = 3.0  # quiet this long after connecting, no gateway: open a local session


def load_protocol():
    """Import the forwarder's protocol module (the node's wire format)."""
    name = "arduino_forwarder_protocol"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, FORWARDER / "protocol.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # its dataclasses look themselves up there
    spec.loader.exec_module(module)
    return module


class _BleWorker(threading.Thread):
    """Background thread owning the asyncio loop, the BLE connection and the gateway link."""

    def __init__(self, panel, keys, gateway_port):
        super().__init__(daemon=True)
        self.panel = panel
        self.keys = keys
        self.gateway_port = gateway_port  # None: no gateway link
        self.stop_requested = threading.Event()
        self.loop = None
        self.client = None
        self.write_lock = None
        self.message_id = 0

    def request_stop(self):
        self.stop_requested.set()
        loop = self.loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(lambda: None)  # wake pending waits

    def run(self):
        asyncio.run(self._main())

    async def _main(self):
        self.loop = asyncio.get_running_loop()
        self.write_lock = asyncio.Lock()
        try:
            protocol = load_protocol()
            from bleak import BleakClient, BleakScanner  # needs bleak + cryptography
        except Exception as error:
            # Without this, a broken environment kills the thread silently.
            self.panel._log(f"Cannot start the BLE worker: {error}")
            self.panel._set_state("disconnected")
            return
        host = NodeHost(protocol, self.keys)
        scan_failures = 0
        while not self.stop_requested.is_set() and not self.panel.closing:
            gateway = None
            try:
                self.panel._set_state("connecting")
                self.panel._log(f"Scanning for kHEEP node {self.keys.node_id_hex}…")
                address = self.panel.address.get().strip()
                if address:
                    device = await BleakScanner.find_device_by_address(address, timeout=10.0)
                else:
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
                    self.client = client
                    self.panel._log(f"Connected to {device.name or 'kHEEP node'} ({device.address}).")
                    self.panel._set_state("connected")
                    fragments = protocol.Reassembler()
                    last_rx = time.monotonic()
                    connected_at = time.monotonic()
                    last_idle_log = 0.0
                    received = 0

                    async def forward(routed):
                        if routed.forward and gateway is not None:
                            await gateway.send(routed.frame)

                    def notification(_characteristic, data):
                        nonlocal last_rx, received
                        last_rx = time.monotonic()
                        try:
                            frame = fragments.feed(bytes(data))
                        except protocol.ProtocolError as error:
                            self.panel._log(f"Rejected chunk: {error}")
                            return
                        if frame is None:
                            return
                        received += 1
                        routed = host.from_node(frame)
                        self.panel._node_frame(routed)
                        self.loop.create_task(forward(routed))
                        if routed.opened_local:
                            self.loop.create_task(self._local("START", host))
                        for name_value in [routed.execute] if routed.execute else []:
                            self.panel.events.put(("device_command", name_value))

                    async def from_gateway(frame):
                        try:
                            text = host.from_gateway(frame)
                        except protocol.ProtocolError as error:
                            self.panel._log(f"Gateway sent no command frame: {error}")
                            return
                        self.panel._command_frame("gateway→node", text, frame)
                        await self._write(frame)

                    await client.start_notify(protocol.DATA_UUID, notification)
                    if self.gateway_port is not None:
                        gateway = GatewayServer(self.gateway_port, from_gateway, self.panel._log)
                        if not await gateway.start():
                            gateway = None
                    while client.is_connected and not self.stop_requested.is_set() and not self.panel.closing:
                        await asyncio.sleep(0.2)  # polled so Stop always responds
                        quiet = time.monotonic() - connected_at
                        if (host.operator.session is None and quiet > LOCAL_SESSION_AFTER_S
                                and received == 0 and not (gateway and gateway.connected)):
                            self.panel._log("No dashboard: opening a local session.")
                            await self._write(host.local_start(), "pc→node",
                                              "SESSION_START (local)")
                        idle = time.monotonic() - last_rx
                        if idle > 3.0 and time.monotonic() - last_idle_log > 10.0:
                            last_idle_log = time.monotonic()
                            self.panel._log(f"No frames for {int(idle)} s: connected; the node "
                                            "has no session, is stopped, or the device is silent.")
                    if host.local_open and client.is_connected:
                        await self._local("SESSION_STOP", host)  # leave the board idle
            except Exception as error:
                if self.stop_requested.is_set() or self.panel.closing:
                    break
                self.panel._log(f"Bluetooth: {error}; retrying in 2 s.")
                await asyncio.sleep(2.0)
            finally:
                self.client = None
                if gateway is not None:
                    await gateway.stop()
            self.panel._set_state("connecting")
        self.panel._set_state("disconnected")

    async def _local(self, name, host):
        frame = host.local_command(name)
        if frame is not None:
            await self._write(frame, "pc→node", f"{name} (local)")

    async def _write(self, frame, direction=None, text=""):
        """One command frame to the board, chunk by chunk, each acknowledged."""
        protocol = load_protocol()
        if direction is not None:
            self.panel._command_frame(direction, text, frame)
        client = self.client
        if client is None:
            self.panel._log("Command dropped: the board is not connected.")
            return
        async with self.write_lock:
            self.message_id = (self.message_id + 1) & 0xFFFF
            for chunk in protocol.split(frame, self.message_id):
                await client.write_gatt_char(protocol.COMMAND_UUID, chunk, response=True)


class ArduinoGUI:
    """Device panel: BLE connect, decrypt, plot, gateway link, program."""

    connect_labels = ("Connect", "Disconnect")

    def __init__(self, root, host=None, reports=None, on_closed=None):
        self.root = root
        self.host, self.reports, self.on_closed = host, reports, on_closed
        self.closing = False
        self.state = "disconnected"
        self.recording_state = "stopped"
        self.new_recording = False  # Stop was pressed: next Start clears
        self.preview = False  # Demo mode: nothing is saved
        configure_style(root)
        self.events = queue.Queue()
        self.lock = threading.Lock()
        self.decoder = self._decoder()  # parsed data of this recording
        self.worker = None
        self.flash_process = None
        self.workspace_panels = {}
        self.device_commands = DeviceCommands(
            root, lambda: self.workspace_panels.get("heepidermis"),
            lambda message: self._log(f"Dashboard command · {message}"))
        self._build(host, reports)
        root.after(100, self._poll)

    # ------------------------------------------------------------- layout

    def _build(self, host, reports):
        parent = host if host is not None else self.root
        frame = ttk.Frame(parent)
        frame.pack(fill="x", padx=8, pady=4)
        frame.columnconfigure(1, weight=1)
        ttk.Label(frame, text="Node keys").grid(row=0, column=0, sticky="w")
        self.key_file = tk.StringVar(value=str(DEFAULT_KEYS))
        keys_row = ttk.Frame(frame)
        keys_row.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        keys_row.columnconfigure(0, weight=1)
        ttk.Entry(keys_row, textvariable=self.key_file, width=18).grid(row=0, column=0, sticky="ew")
        ttk.Button(keys_row, text="Browse…", command=self._choose_keys).grid(row=0, column=1, padx=(4, 0))
        self.key_status = tk.StringVar()
        ttk.Label(frame, textvariable=self.key_status, wraplength=520).grid(
            row=1, column=1, sticky="w", padx=(8, 0))
        self.key_file.trace_add("write", lambda *_: self._show_keys())
        ttk.Label(frame, text="BLE address (optional)").grid(row=2, column=0, sticky="w")
        self.address = tk.StringVar()
        ttk.Entry(frame, textvariable=self.address, width=18).grid(row=2, column=1, sticky="ew", padx=(8, 0))
        ttk.Label(frame, text="Gateway link").grid(row=3, column=0, sticky="w")
        gateway_row = ttk.Frame(frame)
        gateway_row.grid(row=3, column=1, sticky="ew", padx=(8, 0))
        self.serve_gateway = tk.BooleanVar(value=True)
        ttk.Checkbutton(gateway_row, text="serve the kHEEP gateway on 127.0.0.1:",
                        variable=self.serve_gateway).pack(side="left")
        self.gateway_port = tk.StringVar(value=str(DEFAULT_PORT))
        ttk.Entry(gateway_row, textvariable=self.gateway_port, width=6).pack(side="left")
        ttk.Label(frame, text="Serial port").grid(row=4, column=0, sticky="w")
        self.port = tk.StringVar(value=DEFAULT_PORT_SERIAL)
        ttk.Entry(frame, textvariable=self.port, width=18).grid(row=4, column=1, sticky="ew", padx=(8, 0))
        self.program_button = ttk.Button(frame, text="Program node (with these keys)", command=self.program)
        self.program_button.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.notice = tk.StringVar(value="Disconnected")
        ttk.Label(frame, textvariable=self.notice, wraplength=520).grid(row=6, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        self._show_keys()
        log_host = reports if reports is not None else parent
        panes = ttk.Frame(log_host)
        panes.pack(fill="both", expand=True, padx=8, pady=(4, 8))
        panes.rowconfigure(1, weight=1)
        monitors = []
        titles = ("Encrypted frames (node ⇄ PC)", "Decrypted", "Notes and status")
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

    def _choose_keys(self):
        current = Path(self.key_file.get()).expanduser()
        path = filedialog.askopenfilename(
            parent=self.root, title="kHEEP Calm node keys",
            initialdir=str(current.parent if current.parent.is_dir() else ROOT),
            filetypes=[("kHEEP node keys", "*.json *.h"), ("All files", "*")])
        if path:
            self.key_file.set(path)

    def _keys(self):
        """The selected node keys; ProtocolError / OSError if the file is not usable."""
        return load_protocol().load_node_keys(Path(self.key_file.get()).expanduser())

    def _show_keys(self):
        try:
            self.key_status.set(f"Node {self._keys().fingerprint()}")
        except Exception as error:
            self.key_status.set(f"No usable keys: {error}")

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
                elif kind == "device_command":
                    name, value = payload
                    self.device_commands.run(name, value)
        except queue.Empty:
            pass
        self.root.after(100, self._poll)

    # --------------------------------------------------------- connection

    def connection(self):
        if self.state == "connecting":
            return "warning", "Scanning for the kHEEP node…"
        if self.state == "connected":
            if self.recording_state == "running":
                return "ok", f"Recording · {self.decoder.applied_sampling_hz:g} Hz"
            return "ok", "Connected · ready"
        return "off", "Disconnected"

    def connect_toggle(self):
        if self.worker is None or not self.worker.is_alive():
            try:
                keys = self._keys()
                port = int(self.gateway_port.get()) if self.serve_gateway.get() else None
            except Exception as error:
                self._log(f"Cannot connect: {error}")
                return
            self.worker = _BleWorker(self, keys, port)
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
            with self.lock:
                self.decoder.sync()
            if action == "stop":
                self.new_recording = True

    def _decoder(self):
        return PacketHistory(self._log, path=None if self.preview else AUTOSAVE)

    @property
    def session_path(self):
        """The autosave file while it is written (the workspace must not overwrite it)."""
        decoder = self.decoder
        return None if decoder.preview or decoder.csv_file is None else decoder.path

    def clear_recording(self):
        with self.lock:
            self.decoder.close()
            self.decoder = self._decoder()
        self.new_recording = False

    def set_preview(self, enabled):
        self.preview = enabled
        self.clear_recording()

    def attach_workspace(self, panels):
        """The workspace's panels (live dict): the dashboard's commands run on the HEEPidermis."""
        self.workspace_panels = panels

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

    # ------------------------------------------------------- frame input

    def _node_frame(self, routed):
        """A frame from the board (BLE thread): logged, recorded, its lines decoded."""
        where = "→ gateway" if routed.forward else "local"
        number = "" if routed.seq is None else f"#{routed.seq}"
        hexed = routed.frame.hex()
        self._log(f"{routed.type:5s} {number:>6s} {len(routed.frame):3d} B {where}  "
                  f"{hexed[:64] + ('…' if len(hexed) > 64 else '')}", "enc")
        if routed.note:
            self._log(f"{routed.type} {number}: {routed.note}")
        if routed.type != "DATA" and routed.decrypted:
            self._log(f"{routed.type} {number} [{routed.session}] {routed.decrypted}", "dec")
        if self.recording_state == "running":
            with self.lock:
                self.decoder.record_frame("node→pc", routed.type, routed.seq, routed.session,
                                          routed.frame, routed.decrypted)
        for _node_time, line in routed.lines:
            text = line.decode("utf-8", "replace").rstrip("\r")
            shown = text if len(text) <= 120 else text[:120] + "…"
            self._log(f"DEC {shown}", "dec")
            self._handle_line(text)

    def _command_frame(self, direction, text, frame):
        """A command frame going to the board (BLE thread): logged and recorded."""
        self._log(f"CMD {direction} {len(frame):3d} B  {text}", "enc")
        if self.recording_state == "running":
            with self.lock:
                self.decoder.record_frame(direction, "CMD", None, "", frame, text)

    def _handle_line(self, line):
        """Decode one device line with the heepidermis packet decoder."""
        if self.recording_state != "running":
            return
        with self.lock:
            handled = self.decoder.feed(line, time.monotonic())
        if line.startswith("[i]"):
            # Informational message, e.g. the node's "[i] kHEEP node FW x.y" at START.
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
        port = self.port.get().strip() or DEFAULT_PORT_SERIAL
        try:
            keys = self._keys()
        except Exception as error:
            self._log(f"Choose the node's key file first: {error}")
            return
        key_file = str(Path(self.key_file.get()).expanduser())
        self._log(f"Programming node {keys.fingerprint()}.")

        def run():
            try:
                # setup.sh installs the Arduino CLI and core; skip it once present.
                steps = [] if (FORWARDER / ".tools" / "arduino-cli").exists() else [["./setup.sh"]]
                steps.append(["./flash.sh", port, key_file])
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
        return {"address": self.address.get(), "port": self.port.get(),
                "key_file": self.key_file.get(), "serve_gateway": self.serve_gateway.get(),
                "gateway_port": self.gateway_port.get()}

    def apply_configuration(self, values):
        if not isinstance(values, dict):
            return
        if isinstance(values.get("address"), str):
            self.address.set(values["address"])
        if isinstance(values.get("port"), str) and values["port"]:
            self.port.set(values["port"])
        if isinstance(values.get("key_file"), str) and values["key_file"]:
            self.key_file.set(values["key_file"])
        if isinstance(values.get("serve_gateway"), bool):
            self.serve_gateway.set(values["serve_gateway"])
        if isinstance(values.get("gateway_port"), str) and values["gateway_port"]:
            self.gateway_port.set(values["gateway_port"])

    def close(self):
        if self.closing:
            return
        self.closing = True
        if self.worker is not None:
            self.worker.request_stop()
            self.worker.join(timeout=5.0)
        with self.lock:
            self.decoder.close()
        if self.on_closed:
            self.root.after(0, self.on_closed)


def main():
    root = tk.Tk()
    root.title("kHEEP node source")
    ArduinoGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
