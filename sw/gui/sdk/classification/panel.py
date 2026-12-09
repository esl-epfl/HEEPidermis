"""Live EDA classification device: SVM inference over any workspace signal.

The panel loads a sw/classification ``.joblib`` model — the pipeline's current
trained model (``sw/classification/outputs/svm.joblib``) by default — consumes
one selected "device:signal" conductance series, and exposes as device
signals:

* one signal per model feature (display units),
* the raw SVM ``margin`` plus a per-window ``margin threshold`` signal, so
  the operating point is visible where the margin crosses it,
* the ``decision`` — drawn as a red full-height area wherever the margin is
  POSITIVE (the device only knows POSITIVE/NEGATIVE, whatever the training
  called the classes).

Its configuration pane gathers every post-training tuning knob (decision
threshold, adaptive threshold window and sigmas, live windowing) right above
the status line. The summary under the model path states exactly what the
loaded model was trained with — feature vector, decomposition/extractor,
windowing and kernel — which is the same pipeline compute_outputs() applies
live. The Training section can refit the SVM from a prepared dataset folder
(sw/classification datasets) with all training-affecting parameters exposed;
the result is saved to ``outputs/svm_retrained.joblib`` and loaded. All
algorithmic work happens in ``inference.py``, which delegates to
``sw/classification``.
"""

import bisect
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, ttk
from types import SimpleNamespace

from . import inference

ROOT = Path(__file__).resolve().parents[4]
DEFAULT_MODEL_DIR = ROOT / "sw/classification/outputs"
DEFAULT_MODEL_PATH = DEFAULT_MODEL_DIR / "svm.joblib"
TRAINED_MODEL_PATH = DEFAULT_MODEL_DIR / "svm_retrained.joblib"
DEFAULT_DATASET_DIR = ROOT / "sw/classification/datasets/training"
MODEL_FILETYPES = [("SVM models", "*.joblib"), ("All files", "*")]
TRAIN_KERNELS = ("linear", "quadratic", "poly", "rbf")

POLL_MS = 150          # Tk-side pickup of worker results and pane refresh.


def validate_configuration(values):
    """Validate a saved Classification configuration (raises ValueError)."""
    if not isinstance(values, dict):
        raise ValueError("Invalid Classification configuration")
    for key in ("model_path", "source"):
        if key in values and not isinstance(values[key], str):
            raise ValueError(f"Invalid Classification {key}")
    if "threshold" in values:
        try:
            float(values["threshold"])
        except (TypeError, ValueError):
            raise ValueError("Invalid Classification threshold") from None
    if "adaptive_window_min" in values:
        try:
            value = float(values["adaptive_window_min"])
        except (TypeError, ValueError):
            raise ValueError("Invalid Classification adaptive_window_min") from None
        if not value >= 0:
            raise ValueError("Invalid Classification adaptive_window_min")
    if "adaptive_sigmas" in values:
        try:
            value = float(values["adaptive_sigmas"])
        except (TypeError, ValueError):
            raise ValueError("Invalid Classification adaptive_sigmas") from None
        if not value >= 0:
            raise ValueError("Invalid Classification adaptive_sigmas")
    for key in ("window_s", "step_s", "sample_rate_Hz"):
        if key in values:
            try:
                value = float(values[key])
            except (TypeError, ValueError):
                raise ValueError(f"Invalid Classification {key}") from None
            if not value > 0:
                raise ValueError(f"Invalid Classification {key}")
    # Training-section settings: refitting parameters, persisted like the rest.
    if "dataset_path" in values and not isinstance(values["dataset_path"], str):
        raise ValueError("Invalid Classification dataset_path")
    if "training_features" in values and not isinstance(values["training_features"], str):
        raise ValueError("Invalid Classification training_features")
    if "train_kernel" in values and values["train_kernel"] not in TRAIN_KERNELS:
        raise ValueError("Invalid Classification train_kernel")
    for key, low, high in (("train_window_s", 1., 3600.), ("train_step_s", .1, 600.),
                           ("train_min_coverage", 0., 1.), ("train_max_gap_s", 0., 600.),
                           ("train_smoothing", 0., 1000.), ("train_prominence_uS", 0., 100.),
                           ("train_C", 0., 1e6)):
        if key in values:
            try:
                value = float(values[key])
            except (TypeError, ValueError):
                raise ValueError(f"Invalid Classification {key}") from None
            if not low <= value <= high:
                raise ValueError(f"Invalid Classification {key}")
    if "train_normalized" in values and not isinstance(values["train_normalized"], bool):
        raise ValueError("Invalid Classification train_normalized")
    return values


class ClassificationPanel:
    """Addable like a device; computes the model's features + SVM inference live."""

    # The workspace hands this panel a series provider on creation (see
    # Workspace._enable_device): a callable returning ({device_key: snapshot},
    # {"device:signal": unit}) for the current workspace state.
    WORKSPACE_HOOKS = True

    def __init__(self, root, *, host, reports, on_closed=None,
                 series_provider=None, on_change=None):
        self.root, self.host, self.on_closed = root, host, on_closed
        self.series_provider = series_provider
        self.on_change = on_change
        self.connected, self.closed = False, False
        # Attributes the workspace's load/save paths probe directly.
        self.recording_state, self.operation, self.save_future = "stopped", None, None
        self.clock_origin = None   # Outputs already sit on the workspace clock.

        self._model = None
        self._model_version = 0
        self._outputs = {}         # Latest applied compute_outputs() result.
        self._revision = 0
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._results = queue.Queue()
        self._worker = None
        self._fingerprint = None   # Last computed source fingerprint.
        self._training = None      # Background retrain thread, when running.

        self.model_path = tk.StringVar(value="")
        self.threshold_text = tk.StringVar(value="0")
        self.adaptive_text = tk.StringVar(value="2")
        self.sigmas_text = tk.StringVar(value="1")
        self.window_text = tk.StringVar(value="60")
        self.step_text = tk.StringVar(value="15")
        self.rate_text = tk.StringVar(value="4")
        self.source = tk.StringVar(value="")
        # Training (retrain) settings; read when the Retrain button is pressed.
        # Defaults mirror sw/classification main.py (FEATURE_OPTIONS, SVM_OPTIONS).
        self.dataset_text = tk.StringVar(
            value=str(DEFAULT_DATASET_DIR) if DEFAULT_DATASET_DIR.is_dir() else "")
        self.training_features_text = tk.StringVar(value="")
        self.train_window_text = tk.StringVar(value="60")
        self.train_step_text = tk.StringVar(value="15")
        self.train_coverage_text = tk.StringVar(value="0.9")
        self.train_gap_text = tk.StringVar(value="1")
        self.train_smoothing_text = tk.StringVar(value="200")
        self.train_prominence_text = tk.StringVar(value="0.01")
        self.kernel_text = tk.StringVar(value="linear")
        self.C_text = tk.StringVar(value="1")
        self.train_normalized = tk.BooleanVar(value=False)
        self.status = tk.StringVar(value="No model loaded")
        self.summary = tk.StringVar(value="")
        self.training_note = tk.StringVar(value="")
        self.hint = tk.StringVar()
        # Plain mirrors of the Tk variables for the worker thread: Tk variable
        # access is only safe on the main thread, so the traces below (which
        # run there) keep these copies current.
        self._threshold_value = 0.
        self._adaptive_value = 2.   # Adaptive-threshold window, minutes (0 = fixed cut).
        self._sigmas_value = 1.     # Standard deviations added to the trailing mean.
        self._window_value = 60.
        self._step_value = 15.
        self._rate_value = 4.
        self._source_value = ""
        self._model_path_value = ""

        self._build_pane(host)
        self._build_report(reports)
        self._poller = root.after(POLL_MS, self._poll)
        self.threshold_text.trace_add("write", self._on_threshold)
        self.adaptive_text.trace_add("write", self._on_adaptive)
        self.sigmas_text.trace_add("write", self._on_sigmas)
        self.window_text.trace_add("write", self._on_window)
        self.step_text.trace_add("write", self._on_step)
        self.rate_text.trace_add("write", self._on_rate)
        self.source.trace_add("write", self._on_source)
        self._update_hint()
        self._load_default_model()

    def _load_default_model(self):
        """Take the pipeline's current trained model unless a saved config overrides it.

        apply_configuration runs after creation for restored workspaces and
        loads (or clears) whatever model path was saved there; this default
        only fills the fresh-panel case.
        """
        if self.model_path.get():
            return
        if DEFAULT_MODEL_PATH.is_file():
            self.set_model(str(DEFAULT_MODEL_PATH))

    # --------------------------------------------------------- Tk mirrors

    def _on_threshold(self, *_args):
        try:
            value = float(self.threshold_text.get())
        except (TypeError, ValueError):
            return
        self._threshold_value = value
        self._nudge()

    def _on_adaptive(self, *_args):
        """Adaptive-threshold window in minutes; 0 disables the adaptive cut."""
        try:
            value = float(self.adaptive_text.get())
        except (TypeError, ValueError):
            return
        if value == value and value >= 0:   # Reject NaN from partial edits.
            self._adaptive_value = value
            self._nudge()

    def _on_sigmas(self, *_args):
        """Standard deviations added to the adaptive cut's trailing mean."""
        try:
            value = float(self.sigmas_text.get())
        except (TypeError, ValueError):
            return
        if value == value and value >= 0:   # Reject NaN from partial edits.
            self._sigmas_value = value
            self._nudge()

    def _on_window(self, *_args):
        self._update_positive("_window_value", self.window_text)

    def _on_step(self, *_args):
        self._update_positive("_step_value", self.step_text)

    def _on_rate(self, *_args):
        self._update_positive("_rate_value", self.rate_text)

    def _update_positive(self, mirror, variable):
        """Mirror a positive-number field; ignore partial/invalid edits."""
        try:
            value = float(variable.get())
        except (TypeError, ValueError):
            return
        if value > 0:
            setattr(self, mirror, value)
        self._update_hint()
        self._nudge()

    def _update_hint(self, *_args):
        with self._lock:
            options = dict(self._model.get("feature_options", {})) if self._model else {}
        deviation = ""
        if options:
            trained = (float(options.get("window_s", self._window_value)),
                       float(options.get("step_s", self._step_value)))
            if any(abs(live - value) > 1e-9
                   for live, value in zip((self._window_value, self._step_value), trained)):
                deviation = ("\nNote: live windowing "
                             f"({self._window_value:g} s / {self._step_value:g} s) differs from "
                             f"the trained windowing ({trained[0]:g} s / {trained[1]:g} s); "
                             "features are computed over different windows than in training.")
        self.hint.set(
            "The device adds one signal per model feature, the raw SVM "
            "margin with a constant margin-threshold signal, and the decision: a red\n"
            "area wherever the margin is POSITIVE. Windows (%g s, %g step) need "
            "covered data before the first margin appears.%s"
            % (self._window_value, self._step_value, deviation))

    def _on_source(self, *_args):
        self._source_value = self.source.get()
        self._nudge()

    # ------------------------------------------------------------ the pane

    def _build_pane(self, host):
        frame = ttk.Frame(host, padding=8)
        frame.pack(fill="x")
        ttk.Label(frame, text="Model (.joblib from sw/classification)").pack(anchor="w")
        model_row = ttk.Frame(frame)
        model_row.pack(fill="x", pady=(3, 0))
        ttk.Button(model_row, text="Load…", command=self.load_model_dialog).pack(side="left")
        ttk.Label(model_row, textvariable=self.model_path, foreground="#8ab4c8",
                  wraplength=420).pack(side="left", padx=(8, 0))
        ttk.Label(frame, textvariable=self.summary, wraplength=520).pack(anchor="w", pady=(2, 0))
        ttk.Label(frame, text="Decision threshold (margin cut; inference-time)").pack(anchor="w", pady=(6, 0))
        self.threshold_box = ttk.Spinbox(frame, from_=-50., to=50., increment=.1,
                                         textvariable=self.threshold_text, width=9)
        self.threshold_box.pack(anchor="w")
        ttk.Label(frame, text="Adaptive threshold window (min; 0 = fixed cut)").pack(anchor="w", pady=(6, 0))
        self.adaptive_box = ttk.Spinbox(frame, from_=0., to=120., increment=.5,
                                        textvariable=self.adaptive_text, width=9)
        self.adaptive_box.pack(anchor="w")
        ttk.Label(frame, text="Adaptive threshold sigmas (mean + N·std)").pack(anchor="w", pady=(6, 0))
        self.sigmas_box = ttk.Spinbox(frame, from_=0., to=10., increment=.5,
                                      textvariable=self.sigmas_text, width=9)
        self.sigmas_box.pack(anchor="w")
        ttk.Label(frame, text="Windowing (inference-time; defaults follow the loaded model)").pack(
            anchor="w", pady=(6, 0))
        windowing = ttk.Frame(frame)
        windowing.pack(fill="x")
        for label, variable, width, low, high, increment in (
                ("Window (s)", self.window_text, 6, 5., 600., 5.),
                ("Step (s)", self.step_text, 5, 1., 120., 1.),
                ("Rate (Hz)", self.rate_text, 5, .5, 100., .5)):
            ttk.Label(windowing, text=label).pack(side="left", padx=(0, 3))
            ttk.Spinbox(windowing, from_=low, to=high, increment=increment,
                        textvariable=variable, width=width).pack(side="left", padx=(0, 10))
        ttk.Label(frame, text="Training (refit the SVM from a prepared dataset)").pack(
            anchor="w", pady=(6, 0))
        dataset_row = ttk.Frame(frame)
        dataset_row.pack(fill="x")
        self.dataset_entry = ttk.Entry(dataset_row, textvariable=self.dataset_text)
        self.dataset_entry.pack(side="left", fill="x", expand=True)
        ttk.Button(dataset_row, text="Browse…", command=self._dataset_dialog).pack(
            side="left", padx=(6, 0))
        sets = self._training_sets()
        self.training_features_box = ttk.Combobox(
            frame, state="readonly", textvariable=self.training_features_text,
            values=[label for label, _names in sets], width=52)
        if sets:
            self.training_features_box.set(sets[0][0])   # GUI decomposition first.
        self.training_features_box.pack(anchor="w", pady=(3, 0))
        training_row = ttk.Frame(frame)
        training_row.pack(fill="x")
        for label, variable, width, low, high, increment in (
                ("Window (s)", self.train_window_text, 6, 5., 600., 5.),
                ("Step (s)", self.train_step_text, 5, 1., 120., 1.),
                ("Coverage", self.train_coverage_text, 5, .1, 1., .05),
                ("Max gap (s)", self.train_gap_text, 4, .1, 60., .5),
                ("λ", self.train_smoothing_text, 5, .1, 1000., 1.),
                ("Prominence (µS)", self.train_prominence_text, 6, .001, 10., .005)):
            ttk.Label(training_row, text=label).pack(side="left", padx=(0, 2))
            ttk.Spinbox(training_row, from_=low, to=high, increment=increment,
                        textvariable=variable, width=width).pack(side="left", padx=(0, 8))
        svm_row = ttk.Frame(frame)
        svm_row.pack(fill="x")
        ttk.Label(svm_row, text="Kernel").pack(side="left", padx=(0, 2))
        ttk.Combobox(svm_row, state="readonly", textvariable=self.kernel_text,
                     values=list(TRAIN_KERNELS), width=9).pack(side="left", padx=(0, 10))
        ttk.Label(svm_row, text="C").pack(side="left", padx=(0, 2))
        ttk.Spinbox(svm_row, from_=.01, to=100., increment=.5,
                    textvariable=self.C_text, width=5).pack(side="left", padx=(0, 10))
        ttk.Checkbutton(svm_row, text="Normalized conductance (Setz only)",
                        variable=self.train_normalized).pack(side="left")
        self.training_button = ttk.Button(frame, text="Retrain SVM", command=self._start_training)
        self.training_button.pack(anchor="w", pady=(4, 0))
        ttk.Label(frame, textvariable=self.training_note, foreground="#8ab4c8",
                  wraplength=520).pack(anchor="w", pady=(2, 0))
        ttk.Label(frame, text="Source signal (conductance)").pack(anchor="w", pady=(6, 0))
        self.source_box = ttk.Combobox(frame, textvariable=self.source, state="readonly",
                                       postcommand=self._refresh_sources)
        self.source_box.pack(fill="x")
        ttk.Label(frame, textvariable=self.status, foreground="#8ab4c8",
                  wraplength=520).pack(anchor="w", pady=(4, 0))
        ttk.Label(frame, textvariable=self.hint,
                  style="Muted.TLabel", wraplength=520).pack(anchor="w", pady=4)

    def _build_report(self, reports):
        report = ttk.Frame(reports, padding=8)
        report.grid(row=0, column=0, columnspan=2, sticky="nsew")
        ttk.Label(report, textvariable=self.status).pack(anchor="w")
        ttk.Label(report, textvariable=self.summary, style="Muted.TLabel",
                  wraplength=620).pack(anchor="w")
        self.log = tk.Text(report, height=6, state="disabled", wrap="word")
        self.log.pack(fill="both", expand=True)

    # ------------------------------------------------------- configuration

    def _refresh_sources(self):
        """Source choices: every device signal the pipeline can convert."""
        choices = self._source_choices()
        self.source_box.configure(values=choices)
        if self.source.get() not in choices and choices:
            self.source.set(choices[0])

    def _source_choices(self):
        if self.series_provider is None:
            return []
        try:
            _snapshots, units = self.series_provider()
        except Exception:
            return []
        return sorted(key for key in units
                      if not key.startswith("classification:"))

    def load_model_dialog(self):
        initial = Path(self.model_path.get() or DEFAULT_MODEL_DIR)
        path = filedialog.askopenfilename(
            parent=self.root, title="Load SVM model",
            initialdir=str(initial.parent if initial.is_file() else DEFAULT_MODEL_DIR),
            filetypes=MODEL_FILETYPES)
        if path:
            self.set_model(path)

    def set_model(self, path):
        """Load a model on the Tk thread (joblib loads are quick)."""
        try:
            model = inference.load_model(path)
        except ImportError as error:
            self.status.set(f"Could not load the model: {error}. The Python "
                            "environment running the GUI is missing scikit-learn/joblib "
                            "(pip install -r sw/gui/requirements.txt).")
            self._log(f"Model load failed: {error}")
            return
        except Exception as error:
            self.status.set(f"Could not load the model: {error}")
            return
        self._apply_model(str(path), model)

    def _apply_model(self, path, model):
        with self._lock:
            self._model, self._model_version = model, self._model_version + 1
            self._outputs, self._fingerprint = {}, None
        stored = float(model.get("decision_threshold", 0.) or 0.)
        self._model_path_value = str(path)
        self.model_path.set(path)
        self.threshold_text.set(f"{stored:g}")
        # Windowing follows the model's trained options until tuned by hand.
        options = model.get("feature_options", {})
        for key, variable in (("window_s", self.window_text), ("step_s", self.step_text),
                              ("sample_rate_Hz", self.rate_text)):
            if key in options:
                variable.set(f"{float(options[key]):g}")
        try:
            self.summary.set(inference.model_summary(model))
        except Exception as error:
            names = ", ".join(model["feature_names"])
            self.summary.set(f"SVM · features: {names} · threshold {stored:g} "
                             f"(summary unavailable: {error})")
        self._update_hint()
        self.status.set(f"Model loaded: {Path(path).name}")
        self._log(f"Loaded {path}")
        self._nudge()
        if self.on_change is not None:
            try:
                self.on_change()   # The signal catalogue just grew feature rows.
            except Exception:
                pass

    def current_threshold(self):
        try:
            value = float(self.threshold_text.get())
        except (TypeError, ValueError):
            return None
        return value if value == value else None   # Reject NaN from partial edits.

    def _current_positive(self, variable):
        """Value of a positive-number field, or None while invalid/empty."""
        try:
            value = float(variable.get())
        except (TypeError, ValueError):
            return None
        return value if value == value and value > 0 else None

    # ------------------------------------------------------------ training

    def _training_sets(self):
        """(label, feature names) choices; empty when sw/classification is unavailable."""
        try:
            return list(inference.feature_sets_catalogue())
        except Exception as error:
            self.training_note.set(f"Training unavailable: {error}")
            return []

    def _dataset_dialog(self):
        path = filedialog.askdirectory(parent=self.root, title="Training dataset folder",
                                       initialdir=self.dataset_text.get() or str(ROOT))
        if path:
            self.dataset_text.set(path)

    def _training_numbers(self):
        """Parse the training fields; returns (options, error message)."""
        options = {}
        for key, variable, default in (
                ("window_s", self.train_window_text, 60.), ("step_s", self.train_step_text, 15.),
                ("min_coverage", self.train_coverage_text, .9), ("max_gap_s", self.train_gap_text, 1.),
                ("smoothing", self.train_smoothing_text, 200.),
                ("prominence_uS", self.train_prominence_text, .01)):
            try:
                options[key] = float(variable.get())
            except (TypeError, ValueError):
                return None, f"Invalid training {key.replace('_', ' ')}"
        return options, None

    def _start_training(self):
        """Refit the SVM from the configured dataset on a background thread."""
        if self._training is not None and self._training.is_alive():
            return
        dataset = self.dataset_text.get().strip()
        if not dataset or not Path(dataset).is_dir():
            self.status.set(f"Training dataset folder not found: {dataset or '—'}")
            return
        sets = dict(self._training_sets())
        names = sets.get(self.training_features_text.get())
        if not names:
            self.status.set("Pick a training feature set.")
            return
        options, error = self._training_numbers()
        if options is None:
            self.status.set(error)
            return
        kernel = self.kernel_text.get()
        try:
            C = float(self.C_text.get())
            assert C > 0
        except (TypeError, ValueError, AssertionError):
            self.status.set("Invalid training C")
            return
        threshold = self.current_threshold() or 0.
        self.training_button.configure(state="disabled")
        self.status.set("Training SVM …")
        self._log(f"Retraining from {dataset} · {len(names)} feature(s) · "
                  f"kernel {kernel} · C {C:g} · threshold {threshold:g}")
        self._training = threading.Thread(
            target=self._train_work,
            args=(dataset, names, options, kernel, C, threshold,
                  bool(self.train_normalized.get()), str(TRAINED_MODEL_PATH)),
            name="classification-training", daemon=True)
        self._training.start()

    def _train_work(self, dataset, names, options, kernel, C, threshold, normalized, path):
        """Worker side of _start_training; progress and results via the queue."""
        try:
            model, lopo = inference.train_model(
                dataset, names, options, kernel=kernel, C=C, threshold=threshold,
                normalized=normalized, model_path=path,
                progress=lambda message: self._results.put(("status", message)))
        except Exception as error:
            self._results.put(("train_error", f"Training failed: {error}"))
            return
        self._results.put(("trained", (path, lopo)))

    # ------------------------------------------------------------- worker

    def _nudge(self):
        self._wake.set()

    def connect(self):
        if self.connected:
            return
        self.connected = True
        if self._worker is None:
            self._stop.clear()
            self._worker = threading.Thread(target=self._work, name="classification", daemon=True)
            self._worker.start()
        self.status.set("Computing classification")
        self._nudge()

    def disconnect(self):
        self.connected = False
        self.status.set("Stopped" if self._model is not None else "No model loaded")

    def connect_toggle(self):
        self.disconnect() if self.connected else self.connect()

    def transport(self, action):
        self.connect() if action == "start" else self.disconnect()

    def transport_state(self):
        return "running" if self.connected else "stopped"

    def connection(self):
        if self.connected and self._model is not None:
            source = f" · source {self.source.get()}" if self.source.get() else ""
            return ("ok", f"Computing{source}")
        if self._model is not None:
            return ("off", "Stopped")
        return ("off", "No model loaded")

    def _work(self):
        """Background inference: latest-wins, throttled by input changes."""
        while not self._stop.is_set():
            self._wake.wait(.5)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                if not self._update_once():
                    break
            except Exception as error:   # The worker must survive any failure.
                self._results.put(("error", f"Classification worker error: {error}"))

    def _update_once(self):
        if not self.connected or self.closed:
            return True
        if self.series_provider is None:
            self._results.put(("status", "No workspace series provider."))
            return True
        threshold = self._threshold_value
        if threshold is None:
            return True
        adaptive_min = self._adaptive_value
        adaptive_window_s = adaptive_min * 60. if adaptive_min > 0 else None
        sigmas = self._sigmas_value
        with self._lock:
            model, version = self._model, self._model_version
        if model is None:
            self._results.put(("status", "Load a model (.joblib) to start inference."))
            return True
        source = self._source_value
        if not source:
            self._results.put(("status", "Pick a source signal."))
            return True
        device, _, signal = source.partition(":")
        try:
            snapshots, units = self.series_provider()
        except Exception as error:
            self._results.put(("status", f"Series provider failed: {error}"))
            return True
        snapshot = snapshots.get(device)
        window, step, rate = self._window_value, self._step_value, self._rate_value
        revision = getattr(snapshot, "revision", None)
        fingerprint = (source, revision, threshold, adaptive_min, sigmas, version,
                       self._model_path_value, window, step, rate, units.get(source, ""))
        # Reconstructing all source samples can itself be expensive. Check the
        # snapshot revision before requesting them, including processing and
        # alignment changes, rather than redoing this work every idle poll.
        with self._lock:
            if revision is not None and fingerprint == self._fingerprint:
                return True
        data = None
        series_map = {}
        try:
            if snapshot is not None:
                series_map = snapshot.get_series() or {}
                data = series_map.get(signal)
        except Exception as error:
            self._results.put(("status", f"Source series failed: {error}"))
            return True
        if not data or not data.get("times"):
            self._results.put(("status", f"Waiting for source data: {source}"))
            return True
        times = data["times"]
        if revision is None:
            fingerprint += (len(times), round(float(times[-1]), 6))
        with self._lock:
            unchanged = fingerprint == self._fingerprint
        if unchanged:
            return True
        try:
            outputs = self._stage_aware_outputs(
                model, source, series_map, data, units, threshold,
                adaptive_window_s, sigmas, window, step, rate)
        except ValueError as error:
            self._results.put(("status", f"Waiting: {error}"))
            return True
        except Exception as error:
            self._results.put(("error", f"Inference failed: {error}"))
            return True
        with self._lock:
            if version != self._model_version or not self.connected:
                return True  # A clear/load/model change invalidated this worker result.
            self._fingerprint = fingerprint
        self._results.put(("outputs", (version, outputs)))
        return True

    # ------------------------------------------------------------- poller

    def _stage_aware_outputs(self, model, source, series_map, data, units, threshold,
                             adaptive_window_s, adaptive_sigmas, window, step, rate):
        """Whatever the device provides, the GUI only performs the missing steps.

        - The device reported the features itself (processing level 2, F
          packets): classify them directly — no host extraction at all.
        - The device reported its decomposition (level 1, D packets): the
          conductance is reconstructed as tonic + phasic (nS) and the model's
          features are extracted from it with the host mirror of the
          firmware's own code.
        - Raw samples (level 0 or another device): extract the model's
          features from the source series, as before.
        """
        try:
            names = tuple(model["feature_names"])
        except Exception:   # model stubs without a feature list: plain path
            names = ()
        device, _, signal = source.partition(":")
        if names == inference.classification_modules().device_features:
            # The X packet announces the device's processing configuration; a
            # model trained on different settings classifies garbage, so the
            # mismatch is an error, never a silent result.
            config = getattr(self, "applied_feature_config", None)
            processing = model["feature_options"]
            if config is not None and tuple(config[0:2]) + (config[3],) != (
                    processing.get("shift_up"), processing.get("shift_down"),
                    processing.get("history_n")):
                raise ValueError(
                    f"the device runs SES shifts {config[0]}/{config[1]} with history "
                    f"{config[3]}, but the model was trained with "
                    f"{processing.get('shift_up')}/{processing.get('shift_down')} and "
                    f"history {processing.get('history_n')}; retrain the model or set "
                    "the device to the trained configuration")
            device_features = inference.device_feature_series(series_map, names)
            if device_features is not None:
                return inference.compute_outputs_from_features(
                    model, threshold, device_features,
                    adaptive_window_s=adaptive_window_s, adaptive_sigmas=adaptive_sigmas)
            if (device, signal) == ("heepidermis", "device_phasic_ns"):
                tonic = series_map.get("device_tonic_ns")
                if not tonic or tonic.get("times") != data.get("times"):
                    raise ValueError("tonic and phasic series are not aligned; "
                                     "reconstruction needs both D lanes")
                values = [t + p for t, p in zip(tonic["values"], data["values"])]
                return inference.compute_outputs(
                    model, threshold, data["times"], values, "nS",
                    adaptive_window_s=adaptive_window_s, adaptive_sigmas=adaptive_sigmas)
        return inference.compute_outputs(model, threshold, data["times"], data["values"],
                                         units.get(source, ""), window_s=window,
                                         step_s=step, sample_rate_Hz=rate,
                                         adaptive_window_s=adaptive_window_s,
                                         adaptive_sigmas=adaptive_sigmas)

    def _poll(self):
        """Tk-thread pickup: apply worker results, refresh pane and status."""
        if self.closed:
            return
        try:
            while True:
                kind, payload = self._results.get_nowait()
                if kind == "outputs":
                    version, payload = payload
                    with self._lock:
                        if version != self._model_version or not self.connected:
                            continue
                        self._outputs = payload
                        self._revision += 1
                    windows = payload.get("windows_valid", 0)
                    self.status.set(f"Classified {windows} window(s) · threshold {payload['threshold']:g}")
                elif kind == "status":
                    self.status.set(payload)
                elif kind == "trained":
                    path, lopo = payload
                    self.training_button.configure(state="normal")
                    windows = lopo.get("scored_windows", 0)
                    self._log(f"Retrained model saved to {path} · LOPO "
                              f"accuracy {lopo.get('accuracy', float('nan')):.3f}, "
                              f"balanced {lopo.get('balanced_accuracy', float('nan')):.3f} "
                              f"over {windows} window(s)")
                    self.set_model(path)   # Loads + full summary + nudges inference.
                elif kind == "train_error":
                    self.training_button.configure(state="normal")
                    self.status.set(payload)
                    self._log(payload)
                elif kind == "error":
                    self.status.set(payload)
                    self._log(payload)
        except queue.Empty:
            pass
        self._poller = self.root.after(POLL_MS, self._poll)

    # ------------------------------------------------- signals & snapshots

    def decision_boundary(self):
        """(w_x, w_y, b) of the loaded model's boundary in feature space.

        For the workspace's feature map: a 2-feature model on the device
        ratio features draws its boundary as w_x*tonic + w_y*coast + b = 0
        (units of the raw features, i.e. ×). The three evaluations through
        the model's full preprocessing make this correct for any affine
        pipeline (imputer, scaler, linear SVM); models on other features
        (or non-linear kernels) return None — the map then shows points only.
        """
        with self._lock:
            model = self._model
        if model is None:
            return None
        names = tuple(model["feature_names"])
        if names != ("tonic_ratio", "coastline_ratio"):
            return None
        try:
            import numpy as np
            mods = inference.classification_modules()
            margins = [float(mods.plane_margins(model, names, np.array([x]), np.array([y]))[0])
                       for x, y in ((0., 0.), (1., 0.), (0., 1.))]
        except Exception:
            return None
        m00, m10, m01 = margins
        return (m10 - m00, m01 - m00, m00)

    def signals(self):
        with self._lock:
            model, outputs = self._model, self._outputs
        if model is None and not outputs:
            return {}
        catalogue = {}
        features = outputs.get("features", {})
        for name in (model["feature_names"] if model is not None else features):
            catalogue[name] = {"label": name, "unit": features.get(name, {}).get("unit", "")}
        catalogue["margin"] = {"label": "SVM margin", "unit": "1"}
        catalogue["margin threshold"] = {"label": "Margin threshold", "unit": "1"}
        catalogue["decision"] = {"label": "Decision (POSITIVE = red area)", "unit": "class index"}
        return catalogue

    @staticmethod
    def _trim(entry, low, high):
        times = entry.get("times")
        if not times:
            return entry
        if low is None and high is None:
            return entry
        first = 0 if low is None else bisect.bisect_left(times, low)
        last = len(times) if high is None else bisect.bisect_right(times, high)
        if first <= 0 and last >= len(times):
            return entry
        trimmed = {key: value for key, value in entry.items() if key not in ("times", "values")}
        trimmed["times"] = times[first:last]
        if "values" in entry:
            trimmed["values"] = entry["values"][first:last]
        return trimmed

    def get_series(self, low=None, high=None):
        with self._lock:
            outputs = self._outputs
        return self._series_from_outputs(outputs, low, high)

    @classmethod
    def _series_from_outputs(cls, outputs, low=None, high=None):
        series = {}
        for name, entry in outputs.get("features", {}).items():
            series[name] = cls._trim(entry, low, high)
        series["margin"] = cls._trim(outputs.get("margin", {"times": [], "values": []}), low, high)
        series["margin threshold"] = cls._trim(
            outputs.get("margin_threshold", {"times": [], "values": []}), low, high)
        decision = dict(cls._trim(outputs.get("decision", {"times": [], "values": []}), low, high))
        decision["kind"] = "decision"
        spans = outputs.get("decision", {}).get("spans", [])
        if low is not None or high is not None:
            spans = [(max(a, low if low is not None else a), min(b, high if high is not None else b))
                     for a, b in spans
                     if (low is None or b >= low) and (high is None or a <= high)]
        decision["spans"] = spans
        series["decision"] = decision
        return series

    def plot_snapshot(self, requested=()):
        with self._lock:
            outputs = dict(self._outputs)
            revision = self._revision
        times = outputs.get("window_times", [])
        catalogue = self.signals()

        def get_series(low=None, high=None):
            return self._series_from_outputs(outputs, low, high)

        return SimpleNamespace(
            get_series=get_series, signals=lambda: catalogue,
            invalid_spans=lambda *_args: [],
            revision=(revision,),
            clock_origin=self.clock_origin,
            latest=times[-1] if times else 0.0)

    def recording_snapshot(self):
        return {"columns": [], "rows": lambda: iter(()), "count": 0, "sidecars": {}}

    # ------------------------------------------- configuration persistence

    def configuration_snapshot(self):
        threshold = self.current_threshold()
        values = {"model_path": self.model_path.get(), "source": self.source.get()}
        if threshold is not None:
            values["threshold"] = threshold
        try:
            adaptive = float(self.adaptive_text.get())
        except (TypeError, ValueError):
            adaptive = None
        if adaptive is not None and adaptive == adaptive and adaptive >= 0:
            values["adaptive_window_min"] = adaptive
        try:
            sigmas = float(self.sigmas_text.get())
        except (TypeError, ValueError):
            sigmas = None
        if sigmas is not None and sigmas == sigmas and sigmas >= 0:
            values["adaptive_sigmas"] = sigmas
        for key, variable in (("window_s", self.window_text), ("step_s", self.step_text),
                              ("sample_rate_Hz", self.rate_text)):
            value = self._current_positive(variable)
            if value is not None:
                values[key] = value
        # Training-section settings: restored so a retrain reproduces the
        # same fit after loading a workspace.
        values["dataset_path"] = self.dataset_text.get()
        values["training_features"] = self.training_features_text.get()
        values["train_kernel"] = self.kernel_text.get()
        values["train_normalized"] = bool(self.train_normalized.get())
        for key, variable, default in (
                ("train_window_s", self.train_window_text, 60.),
                ("train_step_s", self.train_step_text, 15.),
                ("train_min_coverage", self.train_coverage_text, .9),
                ("train_max_gap_s", self.train_gap_text, 1.),
                ("train_smoothing", self.train_smoothing_text, 200.),
                ("train_prominence_uS", self.train_prominence_text, .01),
                ("train_C", self.C_text, 1.)):
            value = self._current_positive(variable)
            values[key] = default if value is None else value
        return values

    def apply_configuration(self, values):
        values = validate_configuration(values)
        source = values.get("source", "")
        if source and source != self.source.get():
            self.source.set(source)
        path = values.get("model_path", "")
        if path != self.model_path.get():
            if path and Path(path).is_file():
                self.set_model(path)   # Resets the numeric fields to the model's values.
            else:
                # Never classify a loaded recording with a previous workspace's
                # model just because the requested model file has moved.
                self.clear_recording()
                with self._lock:
                    self._model = None
                self.model_path.set(path)
                self._model_path_value = path
                self.summary.set("Model unavailable; saved outputs can still be viewed" if path else "")
        # Numeric fields after the model load, so saved values win over the
        # model's trained defaults.
        if "threshold" in values:
            text = f"{float(values['threshold']):g}"
            if text != self.threshold_text.get():
                self.threshold_text.set(text)
        if "adaptive_window_min" in values:
            text = f"{float(values['adaptive_window_min']):g}"
            if text != self.adaptive_text.get():
                self.adaptive_text.set(text)
        if "adaptive_sigmas" in values:
            text = f"{float(values['adaptive_sigmas']):g}"
            if text != self.sigmas_text.get():
                self.sigmas_text.set(text)
        for key, variable in (("window_s", self.window_text), ("step_s", self.step_text),
                              ("sample_rate_Hz", self.rate_text)):
            if key in values:
                text = f"{float(values[key]):g}"
                if text != variable.get():
                    variable.set(text)
        # Training-section settings last; they never touch live inference.
        if "dataset_path" in values:
            self.dataset_text.set(values["dataset_path"])
        if "training_features" in values and values["training_features"]:
            known = [label for label, _names in self._training_sets()]
            if values["training_features"] in known:
                self.training_features_text.set(values["training_features"])
        if "train_kernel" in values:
            self.kernel_text.set(values["train_kernel"])
        if "train_normalized" in values:
            self.train_normalized.set(bool(values["train_normalized"]))
        for key, variable in (("train_window_s", self.train_window_text),
                              ("train_step_s", self.train_step_text),
                              ("train_min_coverage", self.train_coverage_text),
                              ("train_max_gap_s", self.train_gap_text),
                              ("train_smoothing", self.train_smoothing_text),
                              ("train_prominence_uS", self.train_prominence_text),
                              ("train_C", self.C_text)):
            if key in values:
                text = f"{float(values[key]):g}"
                if text != variable.get():
                    variable.set(text)

    # --------------------------------------------------------- housekeeping

    def clear_recording(self):
        self.disconnect()
        with self._lock:
            self._outputs, self._fingerprint = {}, None
            self._model_version += 1
            self._revision += 1

    def load_signals(self, series):
        """Restore saved derived data without needing the original model file."""
        self.clear_recording()
        outputs = {"features": {key: value for key, value in series.items()
                                if key not in ("margin", "margin threshold", "decision")},
                   "threshold": self.current_threshold() or 0.0}
        for name, key in (("margin", "margin"), ("margin threshold", "margin_threshold"),
                          ("decision", "decision")):
            outputs[key] = series.get(name, {"times": [], "values": []})
        outputs["window_times"] = outputs["margin"]["times"]
        decision = outputs["decision"]
        decision["spans"] = [(stamp - self._window_value, stamp)
                             for stamp, value in zip(decision["times"], decision["values"]) if value == 1]
        with self._lock:
            self._outputs = outputs
            self._revision += 1
        if self._model is not None:
            self.connect()  # Re-analyze loaded samples and subsequent setting edits.
        else:
            self.status.set("Saved classification restored · load a model to recompute")

    def load_recording(self, path):
        return None   # Nothing native to load; outputs are recomputed from sources.

    def _log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        if int(self.log.index("end-1c").split(".")[0]) > 200:
            self.log.delete("1.0", "80.0")
        self.log.see("end")
        self.log.configure(state="disabled")

    def close(self):
        self.closed = True
        self._stop.set()
        self._wake.set()
        if self.root is not None:
            try:
                self.root.after_cancel(self._poller)
            except Exception:
                pass
        for child in self.host.winfo_children():
            child.destroy()
