"""IoT batch wire format and independent per-receiver capture clocks."""

from dataclasses import dataclass


@dataclass
class Batch:
    values: list
    rate: float
    batch_id: int = None
    end_ms: int = None
    current_code: int = None
    # Seconds of acquisition the batch covers. Defaults to len(values)/rate,
    # which is only correct when one value represents one sample: a D
    # decomposition batch carries two component values (tonic/phasic) per
    # sample, so its callers pass duration_s = sample_count / rate.
    duration_s: float = None


def parse_batch(line, legacy_rate):
    fields = line.split(",")
    if fields[0] != "S":
        raise ValueError("not a conductance batch")
    if len(fields) > 1 and fields[1] == "@1":
        if len(fields) < 7:
            raise ValueError("incomplete timed batch")
        batch_id, end_ms, rate, code, count = map(int, fields[2:7])
        values = [int(value) for value in fields[7:]]
        if (not 0 <= batch_id <= 0xffffffff or end_ms < 0 or rate <= 0
                or not 0 <= code <= 255 or count != len(values)):
            raise ValueError("invalid timed batch header or sample count")
        batch = Batch(values, float(rate), batch_id, end_ms, code)
    else:
        batch = Batch([int(value) for value in fields[1:]], max(1.0, legacy_rate))
    if any(not 0 <= value <= 65535 for value in batch.values):
        raise ValueError("invalid conductance batch")
    # A timed batch with zero values is an invalid acquisition (status not
    # VALID): the header is still real capture identity, so receivers must
    # observe it on the clock and plot nothing. Legacy lines without values
    # carry no information at all and stay invalid.
    if not batch.values and batch.batch_id is None:
        raise ValueError("invalid conductance batch")
    return batch


FEATURE_STATUS_NAMES = {
    1: "too short",
    2: "over capacity",
    3: "invalid processing/input",
    4: "capture overwritten",
}


@dataclass
class FeatureBatch:
    """One F,@3 packet: self-contained per-batch feature result.

    values (status 0 only): [peak_count, amplitude_sum_ns, tonic_delta_ns,
    index_0, ..., index_{peak_count-1}], raw sums over the batch plus the
    sample index of each peak's maximum; the derived properties do the
    divisions the device leaves to the receiver.
    """

    batch_id: int
    end_ms: int
    rate: float
    current_code: int
    sample_count: int
    status: int
    values: list

    @property
    def peak_rate_hz(self):
        """Confirmed phasic peaks per second over the batch."""
        return self.values[0] * self.rate / self.sample_count

    @property
    def peak_amplitude_ns(self):
        """Mean valley-to-peak rise of the batch's peaks (0 without peaks)."""
        return self.values[1] / self.values[0] if self.values[0] else 0.0

    @property
    def tonic_slope_ns_s(self):
        """Tonic change over the batch divided by its duration."""
        return self.values[2] * self.rate / self.sample_count

    @property
    def peak_indices(self):
        """Sample index of each peak's maximum, relative to the batch start
        (0 = first sample of this batch, negative = an earlier batch)."""
        return self.values[3:]

    def peak_times(self, end, step=None):
        """Peak times for a batch whose last sample is at *end* seconds,
        with *step* seconds between samples (default 1/fs)."""
        step = 1.0 / self.rate if step is None else step
        return [end - (self.sample_count - 1 - index) * step for index in self.peak_indices]


def parse_feature_batch(line):
    """Parse and validate F,@3,batch_id,end_ms,fs_hz,current_code,
    sample_count,status,value_count[,peak_count,amplitude_sum_ns,
    tonic_delta_ns,index_0,...].

    Valid batches (status 0) carry 3 + peak_count values: unsigned number of
    phasic peaks, unsigned sum of their valley-to-peak rises in nS, the
    signed tonic change over the batch in nS, then one signed sample index
    per peak (its maximum, relative to the batch start). Invalid batches
    (nonzero status) carry zero values — never placeholder zeros. Anything
    else raises ValueError.
    """
    fields = line.split(",")
    if len(fields) < 2 or fields[0] != "F" or fields[1] != "@3":
        raise ValueError("not a versioned feature batch")
    if len(fields) < 9:
        raise ValueError("incomplete feature batch")
    batch_id, end_ms, rate, code, sample_count, status, value_count = map(int, fields[2:9])
    values = [int(value) for value in fields[9:]]
    if (not 0 <= batch_id <= 0xffffffff or end_ms < 0 or rate <= 0
            or not 0 <= code <= 255 or sample_count < 0 or status < 0
            or len(values) != value_count):
        raise ValueError("invalid feature batch header")
    if status == 0:
        if value_count < 3 or value_count != 3 + values[0]:
            raise ValueError("valid feature batch must carry three values plus one index per peak")
        if sample_count < 1:
            raise ValueError("valid feature batch must cover at least one sample")
        peak_count, amplitude_sum_ns, tonic_delta_ns = values[:3]
        if (not 0 <= peak_count <= sample_count
                or not 0 <= amplitude_sum_ns <= 0xffffffff
                or not -0x80000000 <= tonic_delta_ns <= 0x7fffffff):
            raise ValueError("feature value out of range")
        # A peak's maximum lies in this batch or an earlier one.
        if any(not -0x80000000 <= index < sample_count for index in values[3:]):
            raise ValueError("peak index out of range")
    elif value_count != 0:
        raise ValueError("invalid feature batch must carry zero values")
    return FeatureBatch(batch_id, end_ms, float(rate), code, sample_count, status, values)


class BatchClock:
    """Anchor once to this receiver; subsequent timed batches use device time.

    No other panel's data or clock is consulted. The initial absolute offset
    includes transport latency; elapsed capture times and gaps do not.
    Legacy packets lack capture timing and use arrival time as a fallback.
    """

    def __init__(self):
        self.origin = None
        self.end = None
        self.last_id = None
        self.last_ms = None
        self.device_offset = None
        # Start of the most recently placed batch (see place()).
        self.start = None

    def place(self, batch, received_at):
        """Return (end, gap) for the batch; also sets self.start.

        The device's real sampling rate can differ slightly from the nominal
        fs (e.g. 10 Hz batches of 10 samples measured 1.0-1.1 s apart). When
        a batch directly follows the previous one (next batch_id), it covers
        the whole interval since the previous batch end, so self.start is
        that previous end and the caller spreads the samples evenly over
        [start, end] instead of assuming 1/fs spacing. That avoids artificial
        gaps between batches. Otherwise start = end - nominal duration.
        """
        duration = (batch.duration_s if batch.duration_s is not None
                    else len(batch.values) / batch.rate)
        if self.origin is None:
            self.origin = received_at - duration
        gap = False
        contiguous = False
        if batch.end_ms is not None:
            stamp = batch.end_ms / 1000.0
            if self.last_ms is not None:
                advance = (batch.batch_id - self.last_id) & 0xffffffff
                if batch.end_ms < self.last_ms and (batch.batch_id == 0 or advance > 0x80000000):
                    # Firmware restarted: start a new segment at arrival time.
                    self.device_offset = None
                    gap = True
                elif advance == 0:
                    return None  # Duplicate batch: never plot it twice.
                elif batch.end_ms <= self.last_ms or advance > 0x80000000:
                    return None  # Stale/out-of-order batch.
                else:
                    gap = advance != 1
                    contiguous = advance == 1
            if self.device_offset is None:
                end = max(duration, received_at - self.origin,
                          (self.end + duration) if self.end is not None else duration)
                self.device_offset = end - stamp
            end = stamp + self.device_offset
            self.last_ms, self.last_id = batch.end_ms, batch.batch_id
        else:
            end = max(received_at - self.origin,
                      self.end + duration if self.end is not None else duration)
        start = end - duration
        if self.end is not None:
            interval = end - self.end
            if contiguous and 0 < interval <= 1.5 * duration:
                # Next batch with a plausible length: no samples are missing,
                # only the real rate differs from the nominal one.
                start = self.end
            else:
                # Allow millisecond timestamp rounding and interrupt latency, but
                # break the plotted line across missing samples/reconfiguration gaps.
                gap |= end - duration - self.end > max(0.005, 0.5 / batch.rate)
        self.end = end
        self.start = start
        return end, gap


def sample_times(start, end, count):
    """Times of `count` samples spread evenly over (start, end].

    The last sample sits at the batch end, like the firmware's capture end.
    """
    if count <= 0:
        return []
    step = (end - start) / count
    return [max(0.0, end - (count - 1 - index) * step) for index in range(count)]
