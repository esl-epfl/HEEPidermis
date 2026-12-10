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
    """One F,@4 packet: self-contained per-window feature result.

    values (status 0 only): [tonic_ratio_milli, coast_ratio_milli, tonic_ns,
    coast_ns]. The ratios compare the window's value with the mean of the
    previous N windows, in thousandths (1000 = unchanged); the raw window
    values (nS) they were computed from follow.
    """

    batch_id: int
    end_ms: int
    rate: float
    current_code: int
    sample_count: int
    status: int
    values: list

    @property
    def tonic_ratio(self):
        """Tonic level relative to the previous N windows (1 = unchanged)."""
        return self.values[0] / 1000.0

    @property
    def coast_ratio(self):
        """Coastline relative to the previous N windows (1 = unchanged)."""
        return self.values[1] / 1000.0

    @property
    def tonic_ns(self):
        """Tonic at the end of the window (nS)."""
        return self.values[2]

    @property
    def coast_ns(self):
        """Coastline over the window: sum of |g[i] - g[i-1]| (nS)."""
        return self.values[3]


def parse_feature_batch(line):
    """Parse and validate F,@4,batch_id,end_ms,fs_hz,current_code,
    sample_count,status,value_count[,tonic_ratio_milli,coast_ratio_milli,
    tonic_ns,coast_ns].

    Valid batches (status 0) carry the four values above; the ratios are
    saturated uint32 thousandths and the tonic is a uint16 nS. Invalid
    batches (nonzero status) carry zero values — never placeholder zeros.
    Anything else raises ValueError.
    """
    fields = line.split(",")
    if len(fields) < 2 or fields[0] != "F" or fields[1] != "@4":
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
        if value_count != 4:
            raise ValueError("valid feature batch must carry four values")
        if sample_count < 1:
            raise ValueError("valid feature batch must cover at least one sample")
        tonic_ratio, coast_ratio, tonic_ns, coast_ns = values
        if (not 0 <= tonic_ratio <= 0xffffffff or not 0 <= coast_ratio <= 0xffffffff
                or not 0 <= tonic_ns <= 65535 or not 0 <= coast_ns <= 0xffffffff):
            raise ValueError("feature value out of range")
    elif value_count != 0:
        raise ValueError("invalid feature batch must carry zero values")
    return FeatureBatch(batch_id, end_ms, float(rate), code, sample_count, status, values)


@dataclass
class InferenceBatch:
    """One I,@5 packet: the device's per-window classification (level 4).

    Same header and status codes as F,@4. label (status 0 only) is 0 for
    not stress and 1 for stress; None for invalid windows.
    """

    batch_id: int
    end_ms: int
    rate: float
    current_code: int
    sample_count: int
    status: int
    label: int = None


def parse_inference_batch(line, distance=False):
    """Parse and validate I,@5,batch_id,end_ms,fs_hz,current_code,
    sample_count,status,value_count[,label].

    Status 0 carries exactly one value, the class (0 or 1); nonzero status
    carries none. Anything else raises ValueError.
    """
    fields = line.split(",")
    kind, version = ("M", "@6") if distance else ("I", "@5")
    if len(fields) < 2 or fields[0] != kind or fields[1] != version:
        raise ValueError("not a versioned inference batch")
    if len(fields) < 9:
        raise ValueError("incomplete inference batch")
    batch_id, end_ms, rate, code, sample_count, status, value_count = map(int, fields[2:9])
    values = [int(value) for value in fields[9:]]
    if (not 0 <= batch_id <= 0xffffffff or end_ms < 0 or rate <= 0
            or not 0 <= code <= 255 or sample_count < 0 or status < 0
            or len(values) != value_count):
        raise ValueError("invalid inference batch header")
    label = None
    if status == 0:
        if (value_count != 1 or sample_count < 1
                or (not distance and values[0] not in (0, 1))
                or (distance and not -0x80000000 <= values[0] <= 0x7fffffff)):
            raise ValueError("valid inference batch must carry one class (0 or 1)")
        label = values[0]
    elif value_count != 0:
        raise ValueError("invalid inference batch must carry zero values")
    return InferenceBatch(batch_id, end_ms, float(rate), code, sample_count, status, label)


def parse_distance_batch(line):
    """M,@6: same result header as I, signed int32 distance in thousandths.

    The returned label field holds the distance, not a binary class.
    """
    return parse_inference_batch(line, distance=True)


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
