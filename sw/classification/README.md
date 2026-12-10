# EDA classification: conductance → features → SVM

A modular pipeline for electroderal-activity classification. It implements the
16 EDA features and the linear-SVM model of:

> C. Setz, B. Arnrich, J. Schumm, R. La Marca, G. Tröster and U. Ehlert,
> "Discriminating Stress From Cognitive Load Using a Wearable EDA Device,"
> *IEEE Transactions on Information Technology in Biomedicine*, 14(2), 2010,
> [doi:10.1109/TITB.2009.2036164](https://doi.org/10.1109/TITB.2009.2036164)

and, alternatively, a three-feature set computed from the measurement GUI's
own tonic/phasic decomposition (see "Feature sets" below). The pipeline is
currently configured and trained for that GUI-decomposition set (features
`phasic_peak_rate_per_min`, `phasic_peak_amplitude_S`, `tonic_slope_S_per_s`;
decomposition λ = 200, peak prominence 0.01 µS, 60 s windows / 15 s step).

Everything that flows through the pipeline is a `Timeseries` instance (the
class bundled in `tools/timeseries.py`): the raw recording, the converted
conductance, every extracted feature, the annotations, the decomposition and
the classification output. Magnitudes and units travel in the `params`
dictionary (`tools/ts_params.py`), so a stage can verify what it receives.

## Pipeline

`main.py` contains five `# In[]:` cells:

1. **Configuration** — `TRAIN` and `TEST` are independent switches; both can
   be `True`. `VALIDATION` optionally points at one recording for inference.
   Plotting options: `N_PLOT_SAMPLES`, `PLOT_FEATURES` and `PLOT_TIME_RANGE`.
2. **Training** — loads `datasets/training`, converts every recording to
   conductance in siemens, extracts features and fits the SVM.
3. **Testing** — loads `datasets/test`, runs the same stages with the fitted
   model's settings, and scores against annotations when present. Each test
   recording also gets a figure: conductance, the per-window prediction and
   the ground-truth stress spans.
4. **Sample plots** — one figure per recording for the first `N_PLOT_SAMPLES`
   recordings (by name) of the training and testing datasets. Each figure has
   the conductance row (tall) plus one short scatter row per selected
   `PLOT_FEATURES` feature, with the annotation spans drawn as background
   bands across all rows.
5. **Validation** — one recording goes through conversion, feature extraction
   and the fitted SVM; stage-by-stage and feature-space figures are saved.

Each stage lives in its own module and has a single Timeseries interface:

| Stage | Module | Input | Output |
| --- | --- | --- | --- |
| Conversion | `conversion/data_to_conductance_S.py` | Timeseries, any magnitude/units declared in `params` | Timeseries, conductance in S |
| Features | `features/extract.py` (dispatch) → `features/conductance_S_to_features.py`, `features/gui_eda_to_features.py` or `features/device_features.py` | Timeseries, conductance in S | dictionary `{name: Timeseries}`, one entry per feature |
| Classification | `classification/features_to_classification.py` | feature dictionary + `ann_<name>` annotations | dictionary of Timeseries with class indices |

Annotations are Timeseries objects named `ann_<recording name>`. Their data
hold class indices per timestamp (`-1` means unannotated) and the
`Class index` parameter maps indices to class names. The agreed classification
target is `stress` versus `not stress` (everything else): every annotated
non-stress condition is class `not stress`. An annotation timestamp starts a
class that holds until the next timestamp; interval end markers restore `-1`,
giving half-open intervals.

The `Discard intervals (s)` parameter (`TSP_DISCARD` in `tools/ts_params.py`,
a list of half-open `(start, end)` pairs in the recording's time units) marks
intervals that must never contribute to training, testing or scoring, such as
artifacts, electrode movement or interruptions. The conversion stage marks the
samples inside them invalid, feature extraction never interpolates gaps across
them (a Discard boundary always splits the processing, so no window combines
data from both sides), windows overlapping them get `Valid = 0` and label `-1`,
and the SzCORE scoring removes them from the reference and hypothesis durations
so they count neither as detections nor as false alarms.

### Scoring

`classification/scoring.py` computes the performance metrics of the
[SzCORE framework](https://eslweb.epfl.ch/epilepsybenchmarks/framework/#performance)
(Epilepsia, doi:10.1111/epi.18113), which complement the window-level
`accuracy`/`balanced_accuracy` of `evaluate_test` with time-axis metrics:

- **Sample based** (`sample_scoring`): stress labels are sampled at 1 Hz from
  the annotated stress intervals and from the predicted stress spans, and
  compared sample by sample into TP/FP/FN seconds.
- **Event based** (`event_scoring`): contiguous stress spans are matched as
  events. Reference and hypothesis events are first merged (gaps below 90 s)
  and split (longer than 5 min); a reference event is detected when the
  hypothesis overlaps it at all, with 30 s of tolerance at its start and 60 s
  at its end. Hypothesis events touching no detected reference event are
  false positives.

Both report `sensitivity`, `precision`, `f1` and `false_alarms_per_day`
(FP/24 h); accuracy and specificity are deliberately omitted, following the
framework. `evaluate_szcore` aggregates both scorings over the test
recordings (counts summed before computing the metrics) and is included in
`metrics.json` under `szcore` by `main.py`. Two differences with respect to
`evaluate_test`: scoring happens on the time axis (overlapping windows do not
multiply votes), and unannotated time (`-1`) is background, so a stress
prediction there counts as a false alarm instead of being skipped. The
implementation follows the semantics of the official `timescoring` package,
which cannot be installed in the Python 3.8 project environments.

### Plotting options

- `PLOT_FEATURES` selects which feature Timeseries are drawn in the per-recording
  sample plots and in the feature-space figure. Any extracted feature can be
  plotted per recording; the feature-space figure is restricted to the model's
  own features. With exactly two selected features it shows the direct feature
  plane (omitted model features fixed to their training medians); with more, a
  training-only PCA projection. The second panel always shows the actual
  full-dimensional SVM decision per window.
- `PLOT_TIME_RANGE = (start_s, end_s)` crops every figure to that time span of
  the recording, so startup and shutdown artifacts can be excluded from the
  plots. `None` shows the complete recordings.

To replace a stage, keep its signature: a function that consumes and produces
the Timeseries structures above. Feature names are looked up by name, never
by column position. Feature extraction accepts keyword options
(`sample_rate_Hz`, `window_s`, `step_s`, filtering and peak-detector
parameters, see `DEFAULTS` in `conductance_S_to_features.py`).

The feature names themselves are defined once in `features/features.py`: each
possible feature is a string constant there, the extractors label their
outputs with those constants, and `main.py` builds the `FEATURES`
list it passes to the extractor (and to the SVM) from those constants.

### Feature sets

The extractor is chosen automatically from the requested feature names
(`features/extract.py`), so a saved model always re-extracts with its own
extractor — in `main.py`, in the validation cell and in the GUI's live
inference alike. Mixing features from different extractors in one model is
rejected.

- **Setz features** (`FEATURE_NAMES`, `features/conductance_S_to_features.py`):
  the 16 features of the paper, from the pipeline's own conductance
  decomposition. The extractor linearly interpolates invalid conductance
  samples between their nearest valid neighbours (`interpolate_gaps`), so the
  features are continuous across short artifacts; only large time gaps and
  segment boundaries still split the processing. The input `NORMALIZATION`
  (below) is only supported by this set.
- **GUI-decomposition features** (`GUI_DECOMPOSITION_FEATURES`,
  `features/gui_eda_to_features.py`): reuses the measurement GUI's own
  tonic/phasic decomposition (`sw/gui/common/eda.py`, smoothness-prior solver,
  peak detection with the configured `smoothing` and `prominence_uS`) so that
  training features and the live workspace view agree. `smoothing` is the λ of
  the prior `(I + lambda**2 D2.T D2) tonic = conductance`: the GUI default is
  1.0 (a very flexible tonic); larger values give a stiffer tonic and push
  more of the signal into the phasic driver (the pipeline trains with 200).
  Three features per
  window: `phasic_peak_rate_per_min` (detected phasic peaks per minute),
  `phasic_peak_amplitude_S` (mean phasic amplitude at the detected peaks) and
  `tonic_slope_S_per_s` (tonic level slope). This extractor is stricter about
  continuity than the live GUI: the processing splits at gaps larger than
  `max_gap_s` (default 1 s) and at Discard boundaries, so no training window
  combines samples from separate acquisition segments. It always runs on
  conductance in siemens.
- **Device features** (`DEVICE_RATIO_FEATURES`,
  `features/device_features.py`): the gui/iot firmware's own per-window
  features — `tonic_ratio` and `coastline_ratio`, each value compared with
  the mean of the previous `history_n` windows (unit ×, 1 = unchanged). The
  device computes these itself at processing level 2 and reports them in its
  F packets; this extractor does not re-implement the algorithm but drives
  the firmware's actual C code (`sw/applications/gui/iot/decompose.c` +
  `features.c`) compiled once on the host through ctypes, so training and
  offline analysis produce bit-exact the values the device computes live
  (host GCC required). Windows are the device's fixed batches of
  `batch_samples` samples, timestamped at the batch's last sample; excluded
  time (NaN, Discard) belongs to no window, and segment changes or time gaps
  larger than `max_gap_s` restart the device state like an invalid batch.
  The extractor's options must match the device's live configuration
  (`iot_config.h`: shifts, history, `IOT_REPORT_SAMPLES`); the GUI's live
  inference checks the device's announced configuration against the model
  and refuses to classify a mismatch.

  The same script also writes the decision boundary of the
  `FIRMWARE_MODEL` (default `device_ratios_30s.joblib`, 300-sample batches at 10 Hz) as
  fixed-point constants to `sw/applications/gui/iot/svm_model.h`, which the
  firmware's inference level (`IOT_PROCESSING_LEVEL 4`) compiles in.
  The header also exports normalized coefficients for Distance (level 3):
  signed Euclidean distance in the raw two-ratio plane, positive toward stress.

  Train these features with `tools/train_device_ratios.py` (LOPO over the
  training subjects, held-out evaluation on the test subjects, models saved
  to `models/`): the device is authoritative, so training adapts to the
  device's features/units/windows, never the reverse.

The SVM kernel and hyperparameters are set through
`SVM_OPTIONS` in `main.py` (`linear`, `quadratic`, `poly` or `rbf`), and
`COMPARE_KERNELS` prints a leave-one-person-out comparison of all of them.

`FEATURE_OPTIONS` also accepts `relative_windows`: the amplitude features
(`level_*`, `peak_height_*`) are then divided by the mean conductance of
their own window, so a 25% rise reads as 1.25 independently of the baseline
SCL and of the measurement set-up (`level_mean_S` becomes exactly 1 and the
units become relative); the rate features stay absolute. This is usually the
right choice when recordings from different set-ups must be comparable, and
it makes the whole-recording input `NORMALIZATION` largely redundant. Caveat:
peak detection keeps the absolute `min_peak_height_S` floor, so at very small
absolute levels the detected peak set (and the peak-rate/height features) can
differ from a scaled copy of the signal.

Per-recording input normalization is optional (`NORMALIZATION` in `main.py`):
when enabled, the conductance is first scaled by its mean + 3 sigma amplitude
— never by the maximum, which single artifacts would dominate — and clipped
to 0–1, and the features are computed from that normalized signal. This
removes the absolute set-up level and scale, so recordings become portable
between set-ups; amplitude-like features then lose their physical meaning
(e.g. `level_mean_S` becomes near-constant), so `FEATURES` must be chosen to
match. The input representation is recorded in the model (`input_units`), so
inference always follows the model, not the switch, and mismatches are
rejected. For display, the conductance row can be shown in the same
normalized units via `PLOT_NORMALIZED` in `main.py` and `viewer.py`. The SVM
feature map (`svm_trajectory.png`) shows the plane of the two features
selected in `FEATURE_MAP`, labeled with their feature names.

`SVM_OPTIONS` also accepts `decision_threshold`: the SVM margin a window must
exceed to be predicted as stress (default 0). Raising it reduces stress
over-prediction at the cost of missed stress windows; the
leave-one-person-out kernel comparison uses the same threshold, and
`decision_threshold_sweep` (same module) reports the threshold trade-off as a
table. The threshold is also an inference-time parameter
(`classify_features(model, features, decision_threshold)`): `main.py` passes
the configured threshold (`THRESHOLD`) to every inference cell, so the
operating point can be tuned without retraining — only kernel, C/gamma/degree
and `FEATURES` changes require `TRAIN = True`. The sample plots show the
per-window raw margin as the prediction confidence: its magnitude is the
distance to the decision boundary, and the drawn threshold line is the
operating point (windows above it are stress; dotted line: the fitted
margin-zero boundary). The feature map (`svm_trajectory.png`) shows one panel
per feature pair — the selected pair plus, for three-feature models, the pair
sharing the first selected feature with the remaining one — with the effective
boundary at the applied threshold (solid) against the raw margin-zero boundary
the SVM was fitted to (dotted). Training windows and support vectors are open
circles (no filling) in their class colors, the support vectors fainter and
larger; the recording trajectory is drawn in the plasma colormap by window time
with red square markers on the windows annotated as stress — a square on the
decision side opposite to the stress region is a missed stress window. Overlapping windows
(60 s window, 15 s step) are merged into disjoint predicted regions in the
plots, so a time stretch is never shaded twice. The recording view
(`plot_recording`, used for the training/test samples and for the validation
recording) shades annotated stress in red and, outside the training set,
stress-predicted windows in blue. When the plotted features come from the
GUI-decomposition extractor, it also adds two rows right below the
conductance: the tonic level and the phasic driver (both in µS) of the very
decomposition behind the feature values (using the extractor's stored
settings), with the detected phasic peaks marked as stars on the phasic row.

Instead of the constant cut, `classify_features` accepts `adaptive_window_s`
and `adaptive_sigmas`: each window is then predicted as stress when its raw
margin exceeds the mean plus `adaptive_sigmas` standard deviations of the raw
margins of the trailing `adaptive_window_s` seconds (valid windows with
`time >= t - window_s` and strictly before `t`, so a window never counts
itself). Windows without enough
history — the first ones after start-up — fall back to the constant
`decision_threshold`. This adapts the operating point to the local margin
level, which suppresses stress over-prediction on recordings whose margins
drift away from the training distribution; more sigmas demand a stronger
stand-out (fewer stress detections), 0 compares against the trailing mean
alone. It is an inference-time parameter
only (no retraining); `main.py` exposes the window as `ADAPTIVE_THRESHOLD_MIN`
(minutes, `None` for the constant cut) and the sigma count as
`ADAPTIVE_SIGMAS`, and the applied per-window cuts are
stored with the prediction (`TSP_ADAPTIVE_THRESHOLD`), so `plot_recording`
draws the operating point as it moves instead of a fixed threshold line. The
GUI's Classification device has the same controls (see below).

## Data preparation

`datasets/raw/` stores original downloads; `datasets/training`, `datasets/test`
and `datasets/validation` store only Timeseries pickles. The downloaders fetch
the PhysioNet wearable-device subset and the CASE dataset (figshare); the
converters turn raw CSVs into subject-named Timeseries files. Dataset
provenance, license and labeling: `datasets/README.md`. Algorithm and library
references: `REFERENCES.md`.

```sh
python -m sw.classification.datasets.download_physionet
python -m sw.classification.datasets.raw_to_timeseries physionet
python -m sw.classification.datasets.download_case
python -m sw.classification.datasets.raw_to_timeseries case [--arousal-threshold 5.0]
python -m sw.classification.datasets.raw_to_timeseries gui <recording.csv> --name <subject> [--device heepidermis|biopac|shimmer]
```

The `gui` converter imports a workspace CSV saved by the measurement GUI.
The source device is taken from the CSV's `workspace_device` column:
HEEPidermis is preferred when present, otherwise the single device found is
used, and a multi-device recording requires `--device heepidermis|biopac|shimmer`
to pick one. GUI region
annotations drive the labels: **Positive** regions become the `stress` class,
unmarked time stays `not stress` baseline, and **Discard** regions are
excluded from processing through `Discard intervals (s)` as described above.
When a recording carries no regions, the automatic MIST `stress start/end`
event labels are used instead.

Model persistence: `save_model`/`load_model` in
`classification/features_to_classification.py` store the fitted pipeline
together with the Timeseries feature dictionaries used for training, so the
feature-space plot and the processing settings survive a reload.

Saved `.joblib` models are also consumed live by the measurement GUI: the
workspace's **Classification** device is stage-aware — it performs only the
steps the device does not already provide. When the gui/iot firmware runs at
processing level 2 and reports its own features (F packets: the tonic and
coastline ratios), a model trained on those features classifies them as-is:
no host extraction at all. At level 1 (D decomposition packets) the GUI
reconstructs the conductance as tonic + phasic and runs the model's extractor
over it — for device-ratio models that is the host mirror of the firmware's
own C, bit-identical to the device. With raw samples (level 0 or another
device) it converts any selected device signal with the same conversion chain
(`data_to_conductance_S`, `normalized_conductance` when the model expects
normalized input), extracts the model's features with the extractor that
defines them (chosen from the stored feature names, so Setz,
GUI-decomposition and device-ratio models all work) and `extraction_options`,
and classifies each window with `classify_features`, a live-tunable
inference-time threshold and an optional adaptive-threshold window. Changes
here (features, thresholds, conversion) are therefore reflected in the GUI
without GUI-side re-implementations; see `sw/gui/README.md` and
`sw/gui/sdk/classification/`. The GUI can also refit the SVM itself (feature
set, extraction options, kernel/C, with leave-one-person-out metrics) and
saves such models to `outputs/svm_retrained.joblib`.

## Inspecting recordings

`viewer.py` plots prepared recordings together with their annotations, in the
same notebook-cell format as `main.py`. Set `TARGET` to a dataset folder
(`datasets/training`, `datasets/test`, `datasets/validation`) or to a single
`<name>.pkl`; every selected recording is drawn in its entirety with the
annotation bands across all rows. Optionally set `PLOT_FEATURES` (for example
`MIST_LINEAR_FEATURES`) to add one row per extracted feature.

## Checks

```sh
python -m unittest discover -s sw/classification/tests -v
```

The tests cover unit conversion, the feature statistics of the paper, the
GUI-decomposition features, the adaptive threshold, gap handling, annotation
semantics, training-fold isolation in leave-one-person-out and model
persistence.

`main.py` and `viewer.py` are notebook-cell scripts (`# In[]:` cells with an
optional `%matplotlib inline` magic): run them cell by cell in Jupyter
(or an interactive window), not with plain `python`. For non-interactive runs
set a non-GUI backend, e.g. `MPLBACKEND=Agg`.
