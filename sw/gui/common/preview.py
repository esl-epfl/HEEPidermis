"""Disk-free acquisition and bounded display history for the rolling demo."""

import bisect
import queue

WINDOW_S = 300.0


class DisplayQueue(queue.Queue):
    """Drop old display packets in preview if Tk cannot keep up.

    Lifecycle messages stay ordered. Recording mode remains lossless; its
    acquisition writer is independent of this display queue.
    """
    preview = False

    def _put(self, item):
        if self.preview and len(self.queue) >= 256:
            for index, pending in enumerate(self.queue):
                if pending[0] in ("samples", "sample", "serial_output", "output", "log"):
                    del self.queue[index]
                    break
            else:
                if item[0] in ("samples", "sample", "serial_output", "output", "log"):
                    return
        self.queue.append(item)


class PreviewWriter:
    """Worker writer interface, keeping counters but no samples or files."""

    def __init__(self, decode):
        self.decode = decode
        self.metadata = {}

    def begin(self, segment):
        pass

    def append(self, segment, block):
        kept = len(self.decode(segment, block))
        count = block.count if hasattr(block, "count") else len(block.samples)
        segment.samples = block.first_sample + count
        segment.kept_samples += kept

    def finish(self, segment, error=None):
        segment.ended, segment.verified, segment.error = True, error is None, error

    def close(self):
        pass


def trim_recording(recording):
    """Replace lists, rather than mutate lists held by background snapshots."""
    if not recording.times:
        return
    first = bisect.bisect_left(recording.times, recording.times[-1] - WINDOW_S)
    if first:
        recording.times = recording.times[first:]
        recording.samples = recording.samples[first:]
        keep = {sample.segment.number for sample in recording.samples}
        recording.segments = {number: segment for number, segment in recording.segments.items()
                              if number in keep or not segment.ended}
