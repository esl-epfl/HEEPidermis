#!/usr/bin/env python3
"""Gateway: where the HEEPidermis' UART goes, sealed, and the kHEEP Calm side around it.

To the HEEPidermis, this is something that listens to its UART, seals its
packets and sends them somewhere: it does not care where. Here, that is
kHEEP Calm (its folder is a setting; ``services.py`` runs its ``make`` targets):

    HEEPidermis ─UART─► node (Arduino, the node's keys) ══BLE══► this panel ─TCP 7733─► gateway ─► cloud ─► dashboard

The panel:

- **Node:** picks the node (kHEEP Calm ``keys/node/<id>.json``), makes a new one,
  programs the board with its keys, connects over BLE;
- **Services:** starts and stops the cloud, the gateway and the dashboard of
  kHEEP Calm, each button active once what it needs is up; **Go** does it all;
- shows the device's lines (the heepidermis decoder) and autosaves them, with
  every frame encrypted and decrypted (``outs/gateway_last_output.csv``);
- runs the dashboard's commands on the HEEPidermis panel (``device_commands.py``),
  whose controls then show the new values;
- posts the relevant events to the workspace's message log.

Closing it stops the gateway and the dashboard it started; the cloud (Floci)
keeps running.
"""

from __future__ import annotations

import asyncio
import atexit
from pathlib import Path
import importlib.util
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, simpledialog, ttk
import webbrowser

from ...common import messages
from ...common.theme import UI_PLOT, UI_MUTED, configure_style
from ..heepidermis.panel import OUT_DIR, PacketHistory, VCOGui
from . import services
from .device_commands import DeviceCommands
from .node_link import DEFAULT_PORT, GatewayServer, NodeHost

ROOT = Path(__file__).resolve().parents[3]  # sw/
FORWARDER = ROOT / "arduino" / "forwarder"
DEFAULT_KHEEP = ROOT.parents[2] / "kheep-calm"
DEFAULT_PORT_SERIAL = "/dev/ttyACM0"
DEFAULT_URL = "http://127.0.0.1:8080"
AUTOSAVE = OUT_DIR / "gateway_last_output.csv"
LOCAL_SESSION_AFTER_S = 3.0  # quiet this long after connecting, no gateway: open a local session
SOURCE = "Gateway"
COLORS = {"on": "#2fa36b", "external": "#2f8fa3", "starting": "#d08a00", "failed": "#d0453c",
          "off": "#8a94a6", "unknown": "#8a94a6"}
STATE_TEXT = {"on": "running", "external": "running (started elsewhere)", "starting": "starting…",
              "failed": "failed", "off": "stopped", "unknown": "…"}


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
            self.panel._log(f"Cannot start the BLE worker: {error}", post="error")
            self.panel._set_state("disconnected")
            return
        host = NodeHost(protocol, self.keys)
        scan_failures = 0
        while not self.stop_requested.is_set() and not self.panel.closing:
            gateway = None
            try:
                self.panel._set_state("connecting")
                self.panel._log(f"Scanning for node {self.keys.node_id_hex}…")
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
                        # A client that died without disconnecting leaves the
                        # link up: the board stops advertising until it clears.
                        self.panel._log("Node still not found. If a program that used it crashed, "
                                        "run `bluetoothctl disconnect` or press the board's reset "
                                        "button once.", post="warning")
                    self.panel._log("Node not found; retrying in 2 s.")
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
                        if routed.execute:
                            self.panel.events.put(("device_command", routed.execute))

                    async def from_gateway(frame):
                        try:
                            text = host.from_gateway(frame)
                        except protocol.ProtocolError as error:
                            self.panel._log(f"Gateway sent no command frame: {error}", post="warning")
                            return
                        self.panel._command_frame("gateway→node", text, frame)
                        await self._write(frame)

                    def link_state(connected):
                        self.panel.events.put(("link", connected))

                    await client.start_notify(protocol.DATA_UUID, notification)
                    if self.gateway_port is not None:
                        gateway = GatewayServer(self.gateway_port, from_gateway, self.panel._log,
                                                link_state)
                        if not await gateway.start():
                            self.panel._log(f"Cannot serve the gateway on port {self.gateway_port}: "
                                            "is the kHEEP emulator running?", post="error")
                            gateway = None
                    while client.is_connected and not self.stop_requested.is_set() and not self.panel.closing:
                        await asyncio.sleep(0.2)  # polled so Stop always responds
                        quiet = time.monotonic() - connected_at
                        if (host.operator.session is None and quiet > LOCAL_SESSION_AFTER_S
                                and received == 0 and not (gateway and gateway.connected)):
                            self.panel._log("No dashboard: opening a local session.", post="info")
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
                self.panel._log(f"Bluetooth: {error}; retrying in 2 s.", post="warning")
                await asyncio.sleep(2.0)
            finally:
                self.client = None
                if gateway is not None:
                    await gateway.stop()
                    self.panel.events.put(("link", False))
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
            self.panel._log("Command dropped: the node is not connected.", post="warning")
            return
        async with self.write_lock:
            self.message_id = (self.message_id + 1) & 0xFFFF
            for chunk in protocol.split(frame, self.message_id):
                await client.write_gatt_char(protocol.COMMAND_UUID, chunk, response=True)


class GatewayGUI:
    """Device panel: node, kHEEP Calm services, BLE, decode, autosave, dashboard commands."""

    connect_labels = ("Connect", "Disconnect")
    debug = False  # debug mode: the decrypted lines are its signals
    paused = False  # the workspace's Pause / Stop (no Start is needed before the first data)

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
            lambda message: messages.post(
                "Dashboard → HEEPidermis", message,
                "warning" if re.search(r"not applied|stopped|open the", message) else "info"))
        self.services = {name: services.Service(name, target, self._service_line, self._service_exit)
                         for name, target in (("cloud", "stack-up"), ("gateway", "gateway"),
                                              ("dashboard", "dashboard"))}
        self.states = {"cloud": "unknown", "gateway": "off", "dashboard": "off"}
        self.stopping = set()
        self.link_connected = False
        self.dashboard_url = DEFAULT_URL
        self.env_shown = ""
        self.go_step = None
        self.busy = None  # a one-shot job (program, new node, cloud down) running
        self.last_tick = 0.0
        self._build(host, reports)
        atexit.register(self._stop_local_services)
        self._refresh_kheep()
        root.after(100, self._poll)

    # ------------------------------------------------------------- layout

    def _build(self, host, reports):
        parent = host if host is not None else self.root
        outer = ttk.Frame(parent)
        outer.pack(fill="x", padx=8, pady=4)
        outer.columnconfigure(0, weight=1)

        kheep = ttk.LabelFrame(outer, text="kHEEP Calm", padding=(6, 4))
        kheep.grid(row=0, column=0, sticky="ew")
        kheep.columnconfigure(1, weight=1)
        self.kheep_path = tk.StringVar(value=str(DEFAULT_KHEEP))
        self.python = tk.StringVar(value=services.default_python())
        self.kheep_status = tk.StringVar()
        ttk.Label(kheep, text="Folder").grid(row=0, column=0, sticky="w")
        row = ttk.Frame(kheep)
        row.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        row.columnconfigure(0, weight=1)
        ttk.Entry(row, textvariable=self.kheep_path, width=18).grid(row=0, column=0, sticky="ew")
        ttk.Button(row, text="Browse…", command=self._choose_kheep).grid(row=0, column=1, padx=(4, 0))
        ttk.Label(kheep, text="Python").grid(row=1, column=0, sticky="w")
        ttk.Entry(kheep, textvariable=self.python, width=18).grid(row=1, column=1, sticky="ew", padx=(8, 0))
        ttk.Label(kheep, text="Cloud target").grid(row=2, column=0, sticky="w")
        self.env = tk.StringVar()  # "": kHEEP Calm's own default (its .env)
        self.env_box = ttk.Combobox(kheep, textvariable=self.env, state="readonly", width=12)
        self.env_box.grid(row=2, column=1, sticky="w", padx=(8, 0))
        self.env_box.bind("<<ComboboxSelected>>", lambda _event: self._env_changed())
        ttk.Label(kheep, text="Gateway port").grid(row=5, column=0, sticky="w")
        port_row = ttk.Frame(kheep)
        port_row.grid(row=5, column=1, sticky="ew", padx=(8, 0))
        self.serve_gateway = tk.BooleanVar(value=True)
        self.gateway_port = tk.StringVar(value=str(DEFAULT_PORT))
        ttk.Entry(port_row, textvariable=self.gateway_port, width=6).pack(side="left")
        ttk.Checkbutton(port_row, text="serve the gateway", variable=self.serve_gateway).pack(side="left", padx=(6, 0))
        ttk.Label(kheep, textvariable=self.kheep_status, style="Muted.TLabel", wraplength=480).grid(
            row=6, column=0, columnspan=2, sticky="w")
        self.kheep_path.trace_add("write", lambda *_: self.root.after_idle(self._refresh_kheep))

        node = ttk.LabelFrame(outer, text="Node", padding=(6, 4))
        node.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        node.columnconfigure(1, weight=1)
        self.node = tk.StringVar()
        self.key_status = tk.StringVar()
        ttk.Label(node, text="Node").grid(row=0, column=0, sticky="w")
        row = ttk.Frame(node)
        row.grid(row=0, column=1, sticky="ew", padx=(8, 0))
        row.columnconfigure(0, weight=1)
        self.node_box = ttk.Combobox(row, textvariable=self.node, state="readonly", width=12)
        self.node_box.grid(row=0, column=0, sticky="ew")
        self.new_node_button = ttk.Button(row, text="New node…", command=self._new_node)
        self.new_node_button.grid(row=0, column=1, padx=(4, 0))
        ttk.Label(node, textvariable=self.key_status, style="Muted.TLabel").grid(
            row=1, column=1, sticky="w", padx=(8, 0))
        self.node.trace_add("write", lambda *_: self._show_keys())
        ttk.Label(node, text="BLE address").grid(row=2, column=0, sticky="w")
        self.address = tk.StringVar()
        ttk.Entry(node, textvariable=self.address, width=18).grid(row=2, column=1, sticky="ew", padx=(8, 0))
        ttk.Label(node, text="USB port").grid(row=3, column=0, sticky="w")
        row = ttk.Frame(node)
        row.grid(row=3, column=1, sticky="ew", padx=(8, 0))
        row.columnconfigure(0, weight=1)
        self.port = tk.StringVar(value=DEFAULT_PORT_SERIAL)
        ttk.Entry(row, textvariable=self.port, width=14).grid(row=0, column=0, sticky="ew")
        self.program_button = ttk.Button(row, text="Program node", command=self.program)
        self.program_button.grid(row=0, column=1, padx=(4, 0))
        self.debug_mode = tk.BooleanVar(value=False)
        ttk.Checkbutton(node, text="Debug: plot what the gateway decrypts (as a device's signals)",
                        variable=self.debug_mode, command=self._debug_toggled).grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(4, 0))

        box = ttk.LabelFrame(outer, text="Services", padding=(6, 4))
        box.grid(row=2, column=0, sticky="ew", pady=(6, 0))
        box.columnconfigure(2, weight=1)
        self.go_button = ttk.Button(box, text="▶ Go: cloud, node, gateway, dashboard",
                                    style="Accent.TButton", command=self.go)
        self.go_button.grid(row=0, column=0, columnspan=6, sticky="ew", pady=(0, 4))
        self.rows = {}
        for index, (name, title, actions) in enumerate((
                ("cloud", "Cloud", (("Start", lambda: self._start("cloud")),
                                    ("Stop", self._cloud_down))),
                ("node", "Node (BLE)", (("Connect", self._connect), ("Disconnect", self._disconnect))),
                ("gateway", "Gateway", (("Start", lambda: self._start("gateway")),
                                        ("Stop", lambda: self._stop("gateway")))),
                ("dashboard", "Dashboard", (("Start", lambda: self._start("dashboard")),
                                            ("Stop", lambda: self._stop("dashboard")),
                                            ("Open", self._open_dashboard))))):
            light = ttk.Label(box, text="●", foreground=COLORS["off"])
            light.grid(row=index + 1, column=0, sticky="w")
            ttk.Label(box, text=title, width=11).grid(row=index + 1, column=1, sticky="w")
            text = tk.StringVar(value="…")
            ttk.Label(box, textvariable=text, style="Muted.TLabel").grid(row=index + 1, column=2, sticky="w")
            buttons = {}
            for column, (label, command) in enumerate(actions):
                button = ttk.Button(box, text=label, width=9, command=command)
                button.grid(row=index + 1, column=3 + column, padx=(4, 0), pady=1)
                buttons[label] = button
            self.rows[name] = (light, text, buttons)

        log_host = reports if reports is not None else parent
        panes = ttk.Frame(log_host)
        panes.pack(fill="both", expand=True, padx=8, pady=(4, 8))
        panes.rowconfigure(1, weight=1)
        monitors = []
        titles = ("Encrypted frames (node ⇄ PC)", "Decrypted", "Node and kHEEP Calm output")
        for column, title in enumerate(titles):
            padx = (8 if column else 0, 0)
            panes.columnconfigure(column, weight=1, uniform="monitor")
            ttk.Label(panes, text=title).grid(row=0, column=column, sticky="w", padx=padx)
            monitor = tk.Text(panes, width=20, height=6, background=UI_PLOT,
                              foreground=UI_MUTED, state="disabled", wrap="word")
            monitor.grid(row=1, column=column, sticky="nsew", padx=padx)
            monitors.append(monitor)
        self.log, self.dec_log, self.info_log = monitors

    # --------------------------------------------------------- kHEEP Calm

    @property
    def kheep(self):
        return Path(self.kheep_path.get()).expanduser()

    def _kheep_ok(self):
        return services.is_kheep(self.kheep)

    def _choose_kheep(self):
        path = filedialog.askdirectory(parent=self.root, title="kHEEP Calm folder",
                                       initialdir=str(self.kheep if self.kheep.is_dir() else ROOT))
        if path:
            self.kheep_path.set(path)

    def _refresh_kheep(self):
        """New folder: its nodes, and (in the background) whether its cloud is up."""
        if not self._kheep_ok():
            self.kheep_status.set("Not a kHEEP Calm folder (no Makefile and kheep/).")
            self.node_box.configure(values=())
            self._update_rows()
            return
        ids = services.node_ids(self.kheep)
        self.node_box.configure(values=ids)
        if self.node.get() not in ids:
            self.node.set(ids[0] if ids else "")
        self._show_keys()
        self.kheep_status.set("Asking kHEEP Calm for its status…")
        kheep, python, env = self.kheep, self.python.get(), self.env.get()
        threading.Thread(
            target=lambda: self.events.put(("status", services.status(kheep, python, env))),
            daemon=True).start()

    def _env_vars(self):
        """``ENV=`` for the targets that touch the cloud ([]: kHEEP Calm's default)."""
        return [f"ENV={self.env.get()}"] if self.env.get() else []

    def _env_changed(self):
        """Another cloud target: what runs on the old one must stop first."""
        if any(self.services[name].running for name in self.services):
            self.env.set(self.env_shown)
            self._log("Stop the gateway and the dashboard before changing the cloud target.",
                      post="warning")
            return
        if self.env.get() == self.env_shown:
            return
        self.env_shown = self.env.get()
        self.states["cloud"] = "unknown"
        messages.post(SOURCE, f"cloud target: {self.env.get()}")
        self._refresh_kheep()

    def _apply_status(self, status):
        envs = [e for e in status.get("envs", "").split(",") if e]
        templates = [e for e in status.get("templates", "").split(",") if e]
        if envs or templates:
            self.env_box.configure(values=envs + templates)
        if not self.env.get() and status.get("env"):
            self.env.set(status["env"])  # kHEEP Calm's default, shown
        self.env_shown = self.env.get()
        if "error" in status or not status:
            if self.env.get() in templates:
                why = (f"no config/{self.env.get()}.toml yet: copy config/{self.env.get()}"
                       ".example.toml in kHEEP Calm and fill it in")
            else:
                why = status.get("error") or "kHEEP Calm did not answer `make status`: check the Python field"
            self.kheep_status.set(why)
            self.states["cloud"] = "failed" if status else "off"
            return
        self.dashboard_url = status.get("dashboard_url", DEFAULT_URL)
        self.kheep_status.set(f"Environment: {status.get('env', '?')} · {self.dashboard_url}")
        if not self.services["cloud"].running:
            self.states["cloud"] = "on" if status.get("cloud") == "up" else "off"

    def _key_file(self):
        return self.kheep / "keys" / "node" / f"{self.node.get()}.json"

    def _keys(self):
        """The selected node's keys; ProtocolError / OSError if not usable."""
        if not self.node.get():
            raise ValueError("no node: make one with New node…")
        return load_protocol().load_node_keys(self._key_file())

    def _show_keys(self):
        try:
            self.key_status.set(f"keys {self._keys().fingerprint()}")
        except Exception as error:
            self.key_status.set(f"no usable keys: {error}")

    def _new_node(self):
        node_id = simpledialog.askstring("New node", "Node id (8 hex digits):", parent=self.root)
        if not node_id:
            return
        node_id = node_id.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{8}", node_id):
            self._log(f"Node id {node_id!r} is not 8 hex digits.", post="warning")
            return
        self._job("New node", [["make", "--no-print-directory", "-C", str(self.kheep), "provision",
                                f"NODE={node_id}", f"PYTHON={self.python.get()}"]],
                  done=lambda: (self._refresh_kheep(), self.node.set(node_id)))

    # ------------------------------------------------------------ services

    def _service_line(self, name, line):
        self._log(f"[{name}] {line}")
        if name == "gateway" and re.search(r"\b(error|refused|failed)\b", line, re.IGNORECASE):
            messages.post("Gateway service", line[-160:], "warning")

    def _service_exit(self, name, code):
        self.events.put(("service_exit", name, code))

    def _start(self, name):
        if not self._kheep_ok():
            self._log("Set the kHEEP Calm folder first.", post="warning")
            return
        variables = self._env_vars()
        if name == "gateway":
            variables.append(f"ARGS=--port {self.gateway_port.get().strip() or DEFAULT_PORT}")
        try:
            self.services[name].start(self.kheep, self.python.get(), *variables)
        except OSError as error:
            self._log(f"Cannot start the {name}: {error}", post="error")
            self.states[name] = "failed"
            return
        self.stopping.discard(name)
        self.states[name] = "starting"
        messages.post(SOURCE, f"{name} starting")
        self._update_rows()

    def _stop(self, name):
        self.stopping.add(name)
        self.services[name].stop()

    def _cloud_down(self):
        self._job("Cloud stop", [["make", "--no-print-directory", "-C", str(self.kheep), "stack-down",
                                  f"PYTHON={self.python.get()}", *self._env_vars()]],
                  done=self._refresh_kheep)
        self.states["cloud"] = "starting"

    def _stop_local_services(self):
        """The gateway and the dashboard this panel started (never the cloud)."""
        for name in ("gateway", "dashboard"):
            if self.services[name].running:
                self._stop(name)

    def _open_dashboard(self):
        webbrowser.open(self.dashboard_url)

    def _dashboard_port(self):
        match = re.search(r":(\d+)", self.dashboard_url.split("//", 1)[-1])
        return int(match.group(1)) if match else 8080

    def _tick(self):
        """Once a second: what is running, which buttons apply, the next Go step."""
        dashboard_up = services.port_open(self._dashboard_port())
        for name in ("gateway", "dashboard"):
            ours = self.services[name].running
            up = self.link_connected if name == "gateway" else dashboard_up
            before = self.states[name]
            if ours:
                state = "on" if up else "starting"
            elif up:
                state = "external"
            else:
                state = "failed" if before == "failed" else "off"
            if state != before and state in ("on", "external"):
                messages.post(SOURCE, f"{name} running" + (" (started elsewhere)" if state == "external" else ""))
            self.states[name] = state
        self._go_step()
        self._update_rows()

    def _update_rows(self):
        kheep_ok = self._kheep_ok()
        try:
            self._keys()
            keys_ok = True
        except Exception:
            keys_ok = False
        cloud = self.states["cloud"] in ("on", "external")
        node = {"connected": "on", "connecting": "starting"}.get(self.state, "off")
        states = dict(self.states, node=node)
        allowed = {
            ("cloud", "Start"): kheep_ok and states["cloud"] in ("off", "failed", "unknown")
            and not self.services["cloud"].running,
            ("cloud", "Stop"): kheep_ok and cloud and not self.busy,
            ("node", "Connect"): keys_ok and self.state == "disconnected",
            ("node", "Disconnect"): self.state != "disconnected",
            ("gateway", "Start"): kheep_ok and cloud and states["gateway"] in ("off", "failed"),
            ("gateway", "Stop"): self.services["gateway"].running,
            ("dashboard", "Start"): kheep_ok and cloud and states["dashboard"] in ("off", "failed"),
            ("dashboard", "Stop"): self.services["dashboard"].running,
            ("dashboard", "Open"): states["dashboard"] in ("on", "external"),
        }
        for name, (light, text, buttons) in self.rows.items():
            state = states[name]
            light.configure(foreground=COLORS[state])
            label = STATE_TEXT[state]
            if name == "node":
                label = {"on": "connected", "starting": "scanning…", "off": "disconnected"}[state]
            elif name == "gateway" and state == "starting":
                label = "waiting for the node link…" if self.state != "connected" else "connecting…"
            text.set(label)
            for action, button in buttons.items():
                button.state(["!disabled" if allowed[(name, action)] else "disabled"])
        idle = self.busy is None
        ours = any(service.running for service in self.services.values())
        self.env_box.state(["!disabled" if kheep_ok and idle and not ours else "disabled"])
        self.go_button.state(["!disabled" if kheep_ok and keys_ok and self.go_step is None and idle
                              else "disabled"])
        self.program_button.state(["!disabled" if keys_ok and idle and self.state == "disconnected"
                                   else "disabled"])
        self.new_node_button.state(["!disabled" if kheep_ok and idle else "disabled"])

    def go(self):
        """Everything, in order: cloud up, then node, gateway and dashboard, then the page."""
        self.go_step = "cloud"
        messages.post(SOURCE, "Go: bringing everything up")
        self._go_step()

    def _go_step(self):
        step = self.go_step
        if step == "cloud":
            state = self.states["cloud"]
            if state in ("on", "external"):
                self.go_step = step = "rest"
            elif state == "failed":
                return self._go_failed("the cloud did not come up")
            elif not self.services["cloud"].running and state != "starting":
                self._start("cloud")
        if step == "rest":
            if self.state == "disconnected":
                self._connect()
            for name in ("gateway", "dashboard"):
                if self.states[name] in ("off", "failed"):
                    self._start(name)
            self.go_step = "open"
        elif step == "open":
            if self.states["dashboard"] in ("on", "external"):
                self._open_dashboard()
                self.go_step = None
                messages.post(SOURCE, "Go: ready, dashboard opened")
            elif self.states["dashboard"] == "failed":
                self._go_failed("the dashboard did not start")

    def _go_failed(self, why):
        self.go_step = None
        messages.post(SOURCE, f"Go stopped: {why} (see the Gateway output)", "error")

    def _job(self, title, commands, done=None):
        """One-shot commands in the background, one job at a time."""
        if self.busy is not None:
            self._log(f"Wait for {self.busy} to finish.", post="warning")
            return
        self.busy = title
        messages.post(SOURCE, f"{title}: started")

        def run():
            ok = True
            try:
                for command, cwd in ((c, None) if isinstance(c, list) else c for c in commands):
                    self._log(f"$ {' '.join(command)}")
                    process = subprocess.Popen(command, cwd=cwd, stdout=subprocess.PIPE,
                                               stderr=subprocess.STDOUT, text=True, bufsize=1,
                                               stdin=subprocess.DEVNULL)
                    self.flash_process = process
                    for line in process.stdout:
                        self._log(line.rstrip())
                    if process.wait() != 0:
                        ok = False
                        break
            except OSError as error:
                self._log(str(error))
                ok = False
            self.events.put(("job_done", title, ok, done))

        threading.Thread(target=run, daemon=True).start()
        self._update_rows()

    # ------------------------------------------------------- events, logs

    def _log(self, message, stream="info", post=None):
        """A line for one monitor ("enc", "dec" or "info"); ``post``: also in the workspace log."""
        self.events.put(("log", (stream, f"[{time.strftime('%H:%M:%S')}] {message}")))
        if post:
            messages.post(SOURCE, message, post)

    def _set_state(self, state):
        self.events.put(("state", state))

    def _poll(self):
        if self.closing:
            return
        try:
            while True:
                kind, *payload = self.events.get_nowait()
                if kind == "log":
                    stream, text = payload[0]
                    widget = {"enc": self.log, "dec": self.dec_log}.get(stream, self.info_log)
                    widget.configure(state="normal")
                    widget.insert("end", text + "\n")
                    line_count = int(float(widget.index("end-1c")))
                    if line_count > 1000:
                        widget.delete("1.0", f"{line_count - 800}.0")
                    widget.see("end")
                    widget.configure(state="disabled")
                elif kind == "state":
                    state = payload[0]
                    if state != self.state and state in ("connected", "disconnected"):
                        messages.post(SOURCE, f"node {state}",
                                      "info" if state == "connected" or self.closing else "warning")
                    self.state = state
                elif kind == "link":
                    if payload[0] != self.link_connected:
                        messages.post(SOURCE, "gateway " + ("connected to the node link"
                                                            if payload[0] else "left the node link"))
                    self.link_connected = payload[0]
                elif kind == "device_command":
                    name, value = payload[0]
                    self.device_commands.run(name, value)
                elif kind == "status":
                    self._apply_status(payload[0])
                elif kind == "service_exit":
                    name, code = payload
                    if name == "cloud":
                        self.states["cloud"] = "on" if code == 0 else "failed"
                        messages.post(SOURCE, "cloud ready" if code == 0 else
                                      f"cloud did not come up (exit {code})",
                                      "info" if code == 0 else "error")
                    elif name in self.stopping or code in (0, -15, 143):
                        self.states[name] = "off"
                        messages.post(SOURCE, f"{name} stopped")
                    else:
                        self.states[name] = "failed"
                        messages.post(SOURCE, f"{name} exited (code {code}): see the Gateway output",
                                      "error")
                    self.stopping.discard(name)
                elif kind == "job_done":
                    title, ok, done = payload
                    self.busy = None
                    messages.post(SOURCE, f"{title}: {'done' if ok else 'failed (see the Gateway output)'}",
                                  "info" if ok else "error")
                    if done is not None:
                        done()
        except queue.Empty:
            pass
        if time.monotonic() - self.last_tick >= 1.0:
            self.last_tick = time.monotonic()
            self._tick()
        self.root.after(100, self._poll)

    # --------------------------------------------------------- connection

    def connection(self):
        if self.state == "connecting":
            return "warning", "Scanning for the node…"
        if self.state == "connected":
            if self.recording_state == "running":
                return "ok", f"Recording · {self.decoder.applied_sampling_hz:g} Hz"
            return "ok", "Connected · ready"
        return "off", "Disconnected"

    def _connect(self):
        if self.worker is not None and self.worker.is_alive():
            return
        try:
            keys = self._keys()
            port = int(self.gateway_port.get()) if self.serve_gateway.get() else None
        except Exception as error:
            self._log(f"Cannot connect: {error}", post="warning")
            return
        self.worker = _BleWorker(self, keys, port)
        self.worker.start()
        self.state = "connecting"

    def _disconnect(self):
        if self.worker is not None:
            self.worker.request_stop()

    def connect_toggle(self):
        if self.worker is None or not self.worker.is_alive():
            self._connect()
        else:
            self._disconnect()

    def transport(self, action):
        # Same as the heepidermis source: Pause and Stop both keep the data,
        # Start continues after Pause and begins anew after Stop or a load.
        self.paused = action in ("pause", "stop")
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
        """A frame from the node (BLE thread): logged, recorded, its lines decoded."""
        where = "→ gateway" if routed.forward else "local"
        number = "" if routed.seq is None else f"#{routed.seq}"
        hexed = routed.frame.hex()
        self._log(f"{routed.type:5s} {number:>6s} {len(routed.frame):3d} B {where}  "
                  f"{hexed[:64] + ('…' if len(hexed) > 64 else '')}", "enc")
        if routed.note:
            self._log(f"{routed.type} {number}: {routed.note}")
        if routed.type != "DATA" and routed.decrypted:
            self._log(f"{routed.type} {number} [{routed.session}] {routed.decrypted}", "dec")
        if routed.forward and routed.type in ("OPEN", "CLOSE"):
            messages.post(SOURCE, f"dashboard session {routed.session} "
                                  f"{'opened' if routed.type == 'OPEN' else 'closed'}")
        if routed.answered:
            name, value, status = routed.answered
            shown = name if value is None else f"{name} {value}"
            messages.post("Dashboard → node", f"{shown}: {status}",
                          "info" if status == "OK" else "warning")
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
        """A command frame going to the node (BLE thread): logged and recorded."""
        self._log(f"CMD {direction} {len(frame):3d} B  {text}", "enc")
        if self.recording_state == "running":
            with self.lock:
                self.decoder.record_frame(direction, "CMD", None, "", frame, text)

    def _handle_line(self, line):
        """Decode one device line with the heepidermis packet decoder: debug mode only.

        A gateway forwards and has nothing to show; in debug mode the lines it
        decrypts become its signals, as soon as the node streams (no Start
        needed), until the workspace's Pause or Stop.
        """
        if not self.debug or self.paused:
            return
        with self.lock:
            handled = self.decoder.feed(line, time.monotonic())
        if line.startswith("[i]"):
            self._log(f"Info: {line}")
        elif not handled:
            self._log(f"Ignored packet: {line[:60]}")

    # --------------------------------------------------------- debug mode

    def _debug_toggled(self):
        """Debug on: the decrypted lines become the Gateway's signals in the workspace."""
        on = self.debug = self.debug_mode.get()  # a plain copy: read by the BLE thread
        messages.post(SOURCE, "debug mode " + ("on: its signals are in the signals pane"
                                               if on else "off: forwarding only"))
        on_change = getattr(self, "on_change", None)  # the workspace's signal choices
        if on_change is not None:
            self.root.after_idle(on_change)

    # ---------------------------------------------------- workspace hooks

    WORKSPACE_HOOKS = True  # gets on_change: debug mode adds / removes its signals

    def signals(self):
        """In debug mode, the heepidermis source's catalogue; otherwise none."""
        return VCOGui.signals(None) if self.debug else {}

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
        """The node's keys and the protocol constants into the firmware, then flash."""
        if self.state != "disconnected":
            self._log("Disconnect before programming: the flasher needs the USB port.", post="warning")
            return
        try:
            keys = self._keys()
        except Exception as error:
            self._log(f"Choose a node first: {error}", post="warning")
            return
        port = self.port.get().strip() or DEFAULT_PORT_SERIAL
        commands = [["make", "--no-print-directory", "-C", str(self.kheep), "node-firmware",
                     f"NODE={self.node.get()}", f"FORWARDER={FORWARDER}",
                     f"PYTHON={self.python.get()}"]]
        if not (FORWARDER / ".tools" / "arduino-cli").exists():
            commands.append((["./setup.sh"], FORWARDER))
        commands.append((["./flash.sh", port], FORWARDER))
        self._job(f"Program node {keys.fingerprint()}", commands)

    # ------------------------------------------------------ configuration

    def configuration_snapshot(self):
        return {"kheep_path": self.kheep_path.get(), "python": self.python.get(), "env": self.env.get(),
                "node": self.node.get(), "address": self.address.get(), "port": self.port.get(),
                "serve_gateway": self.serve_gateway.get(), "gateway_port": self.gateway_port.get(),
                "debug": self.debug_mode.get()}

    def apply_configuration(self, values):
        if not isinstance(values, dict):
            return
        if isinstance(values.get("env"), str) and values["env"] != self.env.get():
            self.env.set(values["env"])
            self.env_shown = values["env"]
            self.root.after_idle(self._refresh_kheep)
        for name in ("kheep_path", "python", "address", "port", "gateway_port"):
            if isinstance(values.get(name), str) and (values[name] or name == "address"):
                getattr(self, name).set(values[name])
        if isinstance(values.get("serve_gateway"), bool):
            self.serve_gateway.set(values["serve_gateway"])
        if isinstance(values.get("debug"), bool) and values["debug"] != self.debug_mode.get():
            self.debug_mode.set(values["debug"])
            self._debug_toggled()
        node = values.get("node")
        if not node and isinstance(values.get("key_file"), str):  # before the rename
            node = Path(values["key_file"]).stem.replace("_keys", "")
        if isinstance(node, str) and node:
            self.node.set(node)

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.go_step = None
        self._stop_local_services()
        if self.worker is not None:
            self.worker.request_stop()
            self.worker.join(timeout=5.0)
        with self.lock:
            self.decoder.close()
        if self.on_closed:
            self.root.after(0, self.on_closed)


def main():
    root = tk.Tk()
    root.title("Gateway")
    GatewayGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
