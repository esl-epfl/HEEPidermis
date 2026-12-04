"""Recording integrity and long-running disk-free preview regressions."""

from dataclasses import replace
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gui.common.session import metadata_path, read_session, write_session
from gui.common.preview import DisplayQueue, PreviewWriter, trim_recording
from gui.sdk.biopac.acquire import LiveBlock
from gui.sdk.biopac.controller import AcquisitionWorker
from gui.sdk.biopac.recording import Recording, Settings
from gui.sdk.biopac.test_controller import FakeClient
from gui.sdk.heepidermis.recording import read_recording


class SessionIntegrityTests(unittest.TestCase):
    def test_failed_overwrite_keeps_previous_snapshot_and_metadata_is_self_contained(self):
        configuration = {"version": 1, "workspace": {}, "devices": {}}
        native = {"heepidermis": {"count": 2, "columns": ["time_s", "vco_p_uV", "vco_n_uV"],
                                  "rows": lambda: iter([(0., 300000, 200000), (1., 310000, 200000)]),
                                  "sidecars": {}}}
        with tempfile.TemporaryDirectory(dir="/tmp/opencode") as folder:
            path = Path(folder) / "snapshot.csv"
            signals = [{"device": "classification", "signal": "margin", "unit": "1",
                        "data": {"times": [1.], "values": [.75]}}]
            write_session(path, configuration, native, signals)
            original, sidecar = path.read_bytes(), metadata_path(path).read_bytes()

            def failure():
                yield signals[0]
                raise OSError("injected export failure")

            with self.assertRaises(OSError):
                write_session(path, configuration, native, failure(), overwrite=True)
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(metadata_path(path).read_bytes(), sidecar)
            metadata_path(path).unlink()
            directory, config, files, notes = read_session(path, {"heepidermis": read_recording})
            try:
                self.assertEqual(config, configuration)
                self.assertEqual(notes["classification"]["margin"]["values"], [.75])
                self.assertEqual([sample.p_uv for sample in read_recording(files["heepidermis"])],
                                 [300000, 310000])
            finally:
                directory.cleanup()


class PreviewTests(unittest.TestCase):
    def test_hours_of_samples_keep_five_minutes_and_no_files(self):
        with tempfile.TemporaryDirectory(dir="/tmp/opencode") as folder:
            worker = AcquisitionWorker(poll_interval=0)
            worker.output_dir = Path(folder)
            worker.client = FakeClient()
            worker.device = worker.client.information()
            worker._command("preview", {"enabled": True})
            with patch.object(worker, "writer_factory", side_effect=AssertionError("Disk writer used")):
                worker._begin(Settings(rate=100, output_rate=10))
                self.assertIsNone(worker.client.trace)
                recording = Recording()
                recording.begin(replace(worker.segment))
                raw = struct.pack(">1000h", *([1000] * 1000))
                for first in range(0, 3 * 3600 * 100, 1000):
                    block = LiveBlock(first, raw)
                    worker._deliver(block)
                    recording.append(0, block)
                    trim_recording(recording)
                    self.assertLessEqual(len(recording.samples), 3001)
                    self.assertLessEqual(worker.events.qsize(), 256)
                worker._close_writer()
            self.assertGreater(recording.times[0], 10000)
            self.assertLessEqual(recording.times[-1] - recording.times[0], 300.)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_preview_queue_keeps_segment_controls_when_display_falls_behind(self):
        events = DisplayQueue()
        events.preview = True
        events.put(("segment", 42))
        for index in range(10000):
            events.put(("samples", index))
        self.assertEqual(events.qsize(), 256)
        self.assertEqual(events.get_nowait(), ("segment", 42))

    def test_shimmer_preview_counters_decode_without_files(self):
        from gui.sdk.shimmer.acquire import LiveBlock as ShimmerBlock
        from gui.sdk.shimmer.recording import Segment as ShimmerSegment, Settings as ShimmerSettings
        from gui.sdk.shimmer.recording import samples_from_block as decode
        writer = PreviewWriter(decode)
        segment = ShimmerSegment(0, 0., ShimmerSettings())
        writer.append(segment, ShimmerBlock(0, [(None, (2 << 14) | 3000)] * 100))
        writer.append(segment, ShimmerBlock(100, [(None, (2 << 14) | 3000)] * 100))
        self.assertEqual(segment.samples, 200)


if __name__ == "__main__":
    unittest.main()
