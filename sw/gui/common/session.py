"""One workspace CSV and JSON sidecar, preserving native samples and signal rows.

CSV uses a union of native device columns. `workspace_kind` distinguishes native
samples from calculated signals, which keep their own timestamps (no resampling),
and from user annotations (vertical markers with label/color/description).
All functions here run without Tk or acquisition-worker access.
"""

import csv
import json
import math
import os
from pathlib import Path
import tempfile


FORMAT = "heepidermis-workspace-recording"
PREFIX = ("workspace_kind", "workspace_device", "workspace_signal", "workspace_row",
          "workspace_value", "workspace_unit", "workspace_segment")
# Columns written for workspace_kind == "annotation" rows. Older GUI versions
# simply ignore them; newer versions tolerate files where they are missing.
ANNOTATION_COLUMNS = ("annotation_color", "annotation_description", "annotation_end_s", "annotation_category")
# Computed on the device and absent from the native sample columns, so they are
# restored from their exported signal rows.
DEVICE_SIGNALS = ("device_tonic_ns", "device_phasic_ns",
                  "tonic_ratio", "coastline_ratio", "window_tonic_ns",
                  "window_coastline_ns", "device_inference", "device_distance")


def metadata_path(path):
    return Path(str(path) + ".workspace.json")


def write_session(path, configuration, recordings, signals, annotations=(), overwrite=False):
    """Stage a complete snapshot before atomic publication.

    ``annotations`` is an optional iterable of plain dicts with the keys
    ``time``, ``label``, ``description``, ``color`` and ``signal`` (an empty
    ``signal`` means the annotation belongs to the timestamp only).
    """
    path = Path(path)
    sidecar = metadata_path(path)
    if not overwrite and (path.exists() or sidecar.exists()):
        raise FileExistsError("Choose a new filename; a workspace recording already exists there.")
    columns = [*PREFIX, "workspace_label", *ANNOTATION_COLUMNS]
    for recording in recordings.values():
        columns.extend(name for name in recording["columns"] if name not in columns)
    if "time_s" not in columns:
        columns.append("time_s")
    metadata = {"format": FORMAT, "version": 2, "configuration": configuration,
                "recordings": {key: {name: value for name, value in recording.items() if name != "rows"}
                               for key, recording in recordings.items()}}
    # Stage both files before publishing either. Hard links provide no-clobber
    # publication even if another save chooses the same destination concurrently.
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".workspace-") as folder:
        staged_csv, staged_json = Path(folder) / "data.csv", Path(folder) / "data.json"
        staged_json.write_text(json.dumps(metadata, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
                               encoding="utf-8")
        with staged_csv.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=columns)
            writer.writeheader()
            # The CSV is authoritative: metadata and samples are committed by
            # one rename, so a crash cannot pair new data with old settings.
            writer.writerow({"workspace_kind": "metadata", "workspace_value":
                             json.dumps(metadata, ensure_ascii=False, allow_nan=False)})
            for device, recording in recordings.items():
                for values in recording["rows"]():
                    writer.writerow({**dict(zip(recording["columns"], values)),
                                     "workspace_kind": "sample", "workspace_device": device})
            for annotation in annotations:
                if not isinstance(annotation, dict):
                    continue  # Never let one malformed annotation sink the save.
                signal = str(annotation.get("signal") or "")
                device, _, name = signal.partition(":")
                writer.writerow({"workspace_kind": "annotation",
                                 "workspace_device": device if signal else "",
                                 "workspace_signal": name if signal else "",
                                 "time_s": annotation.get("time", ""),
                                 "workspace_label": str(annotation.get("label") or ""),
                                 "workspace_value": "", "workspace_unit": "",
                                 "annotation_color": str(annotation.get("color") or ""),
                                 "annotation_description": str(annotation.get("description") or ""),
                                 "annotation_end_s": annotation.get("end", ""),
                                 "annotation_category": annotation.get("category", "")})
            for signal in signals:
                data = signal["data"]
                segments = data.get("segments")
                labels = data.get("labels")
                for index, (stamp, value) in enumerate(zip(data["times"], data["values"])):
                    writer.writerow({"workspace_kind": "signal", "workspace_device": signal["device"],
                                     "workspace_signal": signal["signal"], "workspace_row": signal.get("row", ""),
                                     "time_s": stamp, "workspace_value": value,
                                      "workspace_unit": signal.get("unit", ""),
                                      "workspace_label": labels[index] if labels is not None else "",
                                     "workspace_segment": segments[index] if segments is not None else ""})
            stream.flush()
            os.fsync(stream.fileno())
        if overwrite:
            # Publish the self-contained CSV first. The sidecar is a convenient
            # mirror only; readers prefer the committed embedded metadata.
            os.replace(staged_csv, path)
            os.replace(staged_json, sidecar)
        else:
            os.link(staged_json, sidecar)
            try:
                os.link(staged_csv, path)
            except BaseException:
                sidecar.unlink()
                raise
    return path


def read_session(path, validators, aliases=None, preparers=None):
    """Extract and validate every native recording before any panel is changed.

    ``aliases`` renames legacy device keys while reading (e.g.
    ``{"stroop": "tests"}``) so old workspace CSVs load into renamed panels.
    The caller owns the returned TemporaryDirectory while panels use its files.
    """
    path = Path(path)
    aliases = aliases or {}
    with path.open(newline="", encoding="utf-8-sig") as stream:
        first = next(csv.DictReader(stream), {})
    metadata = (json.loads(first["workspace_value"]) if first.get("workspace_kind") == "metadata"
                else json.loads(metadata_path(path).read_text(encoding="utf-8")))
    if not isinstance(metadata, dict) or metadata.get("format") != FORMAT or metadata.get("version") not in (1, 2):
        raise ValueError("Unsupported workspace recording format")
    configuration, recordings = metadata.get("configuration"), metadata.get("recordings")
    if (not isinstance(configuration, dict) or configuration.get("version") != 1 or
            not isinstance(configuration.get("workspace"), dict) or not isinstance(recordings, dict)):
        raise ValueError("Missing workspace configuration or device recordings")
    recordings = {aliases.get(key, key): value for key, value in recordings.items()}
    if not recordings or any(key not in validators for key in recordings):
        raise ValueError("The workspace contains an unsupported device recording")
    directory = tempfile.TemporaryDirectory(prefix="heepidermis-workspace-")
    files, streams, writers, counts = {}, {}, {}, {}
    try:
        for device, recording in recordings.items():
            columns = recording["columns"]
            if not isinstance(columns, list) or not columns or any(not isinstance(c, str) for c in columns):
                raise ValueError(f"Invalid native columns for {device}")
            target = Path(directory.name) / f"{device}.csv"
            files[device], counts[device] = target, 0
            streams[device] = target.open("w", newline="", encoding="utf-8")
            writers[device] = csv.writer(streams[device])
            writers[device].writerow(columns)
            for suffix, values in recording.get("sidecars", {}).items():
                if suffix not in (".json", ".configuration.json"):
                    raise ValueError("Unsupported recording sidecar")
                Path(str(target) + suffix).write_text(json.dumps(values), encoding="utf-8")
        with path.open(newline="", encoding="utf-8-sig") as stream:
            reader = csv.reader(stream)
            columns = next(reader, [])
            if not set(PREFIX).issubset(columns):
                raise ValueError("Not a workspace CSV")
            positions = {name: index for index, name in enumerate(columns)}
            native_columns = {device: [positions[name] for name in recording["columns"]]
                              for device, recording in recordings.items()}
            # Recordings may come from other GUI versions with unknown or
            # missing columns; unreadable rows are skipped and counted so the
            # rest of the workspace still loads.
            annotations, saved_signals, skipped_rows = [], {}, 0
            device_signals = {}
            for values in reader:
                if not values:
                    continue
                if len(values) < len(columns):
                    values += [None] * (len(columns) - len(values))
                kind = values[positions["workspace_kind"]] or ""
                if kind == "metadata":
                    continue
                device = values[positions["workspace_device"]] or ""
                device = aliases.get(device, device)
                if kind == "sample" and device in writers:
                    # Native rows need only their own columns. Most other rows
                    # are recomputable signals: avoid a wide dict allocation
                    # for every sample of every exported trace.
                    writers[device].writerow([values[index] for index in native_columns[device]])
                    counts[device] += 1
                    continue
                if (kind == "signal" and not values[positions["workspace_row"]]
                        and values[positions["workspace_signal"]] in DEVICE_SIGNALS):
                    row = dict(zip(columns, values))
                    entry = device_signals.setdefault(device, {}).setdefault(
                        row["workspace_signal"], {"times": [], "values": [], "segments": []})
                    try:
                        sample = (float(row["time_s"]), float(row["workspace_value"]),
                                  int(row["workspace_segment"] or 0))
                    except (TypeError, ValueError):
                        skipped_rows += 1
                        continue
                    for name, value in zip(("times", "values", "segments"), sample):
                        entry[name].append(value)
                    continue
                if kind == "signal" and (device != "classification" or values[positions["workspace_row"]]):
                    continue
                row = dict(zip(columns, values))
                if kind == "annotation":
                    try:
                        annotation = {
                            "time": float(row.get("time_s")),
                            "label": row.get("workspace_label") or "",
                            "color": row.get("annotation_color") or "#ffffff",
                            "description": row.get("annotation_description") or "",
                            "signal": (f"{row.get('workspace_device')}:{row.get('workspace_signal')}"
                                       if row.get("workspace_signal") else ""),
                            "end": float(row["annotation_end_s"]) if row.get("annotation_end_s") else None,
                            "category": row.get("annotation_category") or "",
                        }
                        if (not math.isfinite(annotation["time"]) or annotation["time"] < 0
                                or (annotation["end"] is not None and
                                    (not math.isfinite(annotation["end"]) or annotation["end"] <= annotation["time"]
                                     or annotation["category"] not in ("Discard", "Positive")))):
                            raise ValueError("Invalid annotation interval")
                        annotations.append(annotation)
                    except (TypeError, ValueError):
                        skipped_rows += 1  # Annotation without a usable timestamp.
                    continue
                if kind == "signal":
                    # Classification is model-derived, not a native recording.
                    # Keep its saved outputs even if the model has moved away.
                    if row.get("workspace_device") == "classification" and not row.get("workspace_row"):
                        try:
                            stamp, value = float(row["time_s"]), float(row["workspace_value"])
                            entry = saved_signals.setdefault(row["workspace_signal"],
                                {"times": [], "values": [], "unit": row.get("workspace_unit", "")})
                            entry["times"].append(stamp)
                            entry["values"].append(value)
                        except (KeyError, TypeError, ValueError):
                            skipped_rows += 1
                    continue  # Recomputed from native samples and the restored signal table.
                skipped_rows += 1  # Unknown record kind or device: keep what we can.
        for stream in streams.values():
            stream.close()
        prepared = {}
        for device, target in files.items():
            if counts[device] != recordings[device]["count"]:
                raise ValueError(f"Incomplete recording for {device}")
            data = validators[device](target)
            prepare = (preparers or {}).get(device)
            prepared[device] = (prepare(target, data, configuration.get("devices", {}).get(device, {}))
                                if prepare else data)
        return directory, configuration, files, {"annotations": annotations,
                                                  "classification": saved_signals,
                                                  "device_signals": device_signals,
                                                  "prepared": prepared,
                                                 "skipped_rows": skipped_rows}
    except BaseException:
        for stream in streams.values():
            stream.close()
        directory.cleanup()
        raise
