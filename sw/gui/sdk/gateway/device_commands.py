"""Commands from the kHEEP dashboard, run on the HEEPidermis through its own panel.

The board checks every command (K_cmd, session, counter) and answers it; the
ones meant for the chip it cannot reach (its UART TX is not wired), so the GUI
runs them with the HEEPidermis panel's own controls, over the FTDI's JTAG,
exactly as if they were clicked (node_link.py decides when)::

    SET_CURRENT (nA)               -> iDAC code, written live (iot_requested_current_na)
    SET_RATE (Hz)                  -> IOT_FS_HZ: rebuild, reload, restart
    SET_PROCESSING (level, debug)  -> IOT_PROCESSING_LEVEL, IOT_FEATURES_DEBUG: rebuild ...
    SET_PROC (full_pc | edge_pc)   -> level acquisition | features: rebuild ...
    SET_MODE (gsr)                 -> nothing to do (eis: refused)

Which features the chip computes, and their parameters, stay in the GUI.

A rebuild is a sequence of the panel's own steps (``Rebuild``): Pause, set
the fields, Build, then Start again if it was running (Start loads the new
firmware over JTAG). Requests that arrive meanwhile wait their turn. The
dashboard sees the result in the device's ``C`` / ``X`` packets.
"""

from __future__ import annotations

import time
from typing import Callable, Dict, List, Optional

LEVEL_LABELS = {"acquisition": "Acquisition", "decomposition": "Decomposition",
                "features": "Feature extraction"}
PROC_LEVELS = {"full_pc": "acquisition", "edge_pc": "features"}
STEP_TIMEOUT_S = 120.0
POLL_MS = 250


class DeviceCommands:
    """Runs the dashboard's device commands on the HEEPidermis panel (Tk thread only)."""

    def __init__(self, root, panel_of: Callable[[], Optional[object]],
                 log: Callable[[str], None]) -> None:
        self.root = root
        self.panel_of = panel_of  # the HEEPidermis panel, if it is open
        self.log = log
        self.rebuilds: List[Dict[str, object]] = []
        self.active: Optional[Rebuild] = None

    def run(self, name: str, value) -> None:
        panel = self.panel_of()
        if panel is None:
            self.log(f"{name} {value}: open the HEEPidermis device to apply it")
            return
        try:
            changes = self._changes(panel, name, value)
        except ValueError as error:
            self.log(f"{name} {value} not applied: {error}")
            return
        if changes is None:
            return
        show(panel, changes)  # the controls show the request at once
        self.log(f"{name} {value}: rebuilding the firmware (data pauses meanwhile)")
        self.rebuilds.append(changes)
        self._next()

    def _changes(self, panel, name: str, value) -> Optional[Dict[str, object]]:
        if name == "SET_CURRENT":
            code = int(value) // 40
            if not 1 <= code <= 255:
                raise ValueError("the iDAC code must be 1-255 (40-10200 nA)")
            panel.current_code.set(code)
            panel._current_slider_changed(str(code))  # the slider's label follows
            panel.apply_iot_current()  # live, over JTAG
            self.log(f"SET_CURRENT: {code * 40} nA requested over JTAG")
            return None
        if name == "SET_MODE":
            if value != "gsr":
                raise ValueError("the HEEPidermis measures GSR only")
            return None
        self._need_iot(panel)
        if name == "SET_RATE":
            rates = list(self._rates())
            if float(value) not in rates:
                raise ValueError(f"{value} Hz is not on the GUI's rate grid")
            return {"sampling_index": rates.index(float(value))}
        if name == "SET_PROC":
            if value not in PROC_LEVELS:
                raise ValueError("full edge (inference) is not on the chip yet")
            return {"iot_processing": LEVEL_LABELS[PROC_LEVELS[value]]}
        if name == "SET_PROCESSING":
            level, debug = value
            return {"iot_processing": LEVEL_LABELS[level], "feature_debug": bool(debug)}
        raise ValueError("not a device command")

    @staticmethod
    def _rates():
        from ..heepidermis.panel import SAMPLING_RATES_HZ

        return SAMPLING_RATES_HZ

    @staticmethod
    def _need_iot(panel) -> None:
        if panel.project.get() != "gui/iot":
            raise ValueError("select the gui/iot application in the HEEPidermis panel")

    def _next(self) -> None:
        if self.active is not None or not self.rebuilds:
            return
        panel = self.panel_of()
        if panel is None:
            self.rebuilds.clear()
            return
        changes: Dict[str, object] = {}
        while self.rebuilds:  # several waiting requests: one rebuild
            changes.update(self.rebuilds.pop(0))
        self.active = Rebuild(self.root, panel, changes, self.log, self._done)

    def _done(self) -> None:
        self.active = None
        self._next()


def show(panel, changes: Dict[str, object]) -> None:
    """Set the HEEPidermis panel's controls, and the labels that follow them."""
    for name, value in changes.items():
        getattr(panel, name).set(value)
    if "sampling_index" in changes:
        panel._sampling_slider_changed(str(changes["sampling_index"]))
    if "iot_processing" in changes:
        panel._iot_processing_changed()


class Rebuild:
    """Pause -> set fields -> Build -> Start (if it was running), each step when the panel is idle."""

    def __init__(self, root, panel, changes: Dict[str, object], log: Callable[[str], None],
                 done: Callable[[], None]) -> None:
        self.root, self.panel, self.changes = root, panel, changes
        self.log, self.done = log, done
        self.resume = panel.transport_state() == "running"
        self.step = "pause"
        self.since = time.monotonic()
        if self.resume:
            panel.transport("pause")
        root.after(POLL_MS, self._poll)

    def _poll(self) -> None:
        panel = self.panel
        try:
            if time.monotonic() - self.since > STEP_TIMEOUT_S:
                raise RuntimeError(f"timed out at '{self.step}'")
            if self.step == "pause":
                if panel.transport_state() == "stopped" and panel.operation is None:
                    show(panel, self.changes)
                    panel.build()
                    if panel.operation is None:  # refused: the panel logged why
                        raise RuntimeError("the build did not start (see the HEEPidermis log)")
                    self._go("build")
            elif self.step == "build":
                if panel.operation is None:
                    if str(panel.memory.get()).startswith("Build failed"):
                        raise RuntimeError("the build failed (see the HEEPidermis log)")
                    if not self.resume:
                        return self._finish("built; press Start to load it")
                    panel.transport("start")
                    self._go("start")
            elif self.step == "start":
                state = panel.transport_state()
                if state == "running" and not getattr(panel, "run_pending", False):
                    return self._finish("built and loaded; acquisition restarted")
                if state == "stopped" and panel.operation is None:
                    raise RuntimeError("the device did not start again")
        except Exception as error:  # a broken step must not stall the next requests
            self.log(f"Rebuild stopped: {error}")
            self.done()
            return
        self.root.after(POLL_MS, self._poll)

    def _go(self, step: str) -> None:
        self.step, self.since = step, time.monotonic()

    def _finish(self, message: str) -> None:
        self.log(f"Rebuild ({', '.join(f'{k}={v}' for k, v in self.changes.items())}): {message}")
        self.done()
