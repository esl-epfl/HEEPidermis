"""Capture timestamps remain independent of radio/USB delivery timing."""
import unittest

from .batch import BatchClock, parse_batch, sample_times


class BatchClockTests(unittest.TestCase):
    def test_id_wrap_and_long_timestamp(self):
        clock = BatchClock()
        first = parse_batch("S,@1,4294967295,4294967296,10,8,1,1000", 1)
        second = parse_batch("S,@1,0,4294967396,10,8,1,1000", 1)
        end, _ = clock.place(first, 100)
        later, gap = clock.place(second, 120)  # Arrival latency must not stretch time.
        self.assertAlmostEqual(later - end, 0.1)
        self.assertFalse(gap)

    def test_restart_reanchors_and_breaks_segment(self):
        clock = BatchClock()
        clock.place(parse_batch("S,@1,90,30000,10,8,1,1000", 1), 100)
        later, gap = clock.place(parse_batch("S,@1,0,1000,10,8,1,1000", 1), 105)
        self.assertAlmostEqual(later, 5.1)
        self.assertTrue(gap)

    def test_duplicate_and_stale_batch_do_not_advance_clock(self):
        clock = BatchClock()
        line = "S,@1,90,30000,10,8,1,1000"
        clock.place(parse_batch(line, 1), 100)
        self.assertIsNone(clock.place(parse_batch(line, 1), 101))
        # Older ID with a later timestamp is inconsistent, not a restart.
        self.assertIsNone(clock.place(parse_batch("S,@1,89,30100,10,8,1,1000", 1), 102))

    def test_restart_after_only_one_batch_is_not_a_duplicate(self):
        clock = BatchClock()
        clock.place(parse_batch("S,@1,0,5000,10,8,1,1000", 1), 100)
        later, gap = clock.place(parse_batch("S,@1,0,1000,10,8,1,1000", 1), 105)
        self.assertAlmostEqual(later, 5.1)
        self.assertTrue(gap)

    def test_decomposition_duration_counts_two_values_as_one_sample(self):
        """A D batch covers sample_count seconds, not value_count/rate.

        Two interleaved component values represent one sample: six values at
        10 Hz span 0.3 s, and a later batch must start after that span, not
        after 0.6 s.
        """
        from .batch import Batch

        clock = BatchClock()
        decomp = Batch([1000, -5, 1000, 5, 1000, 0], 10.0, 7, 1000, 4, duration_s=3 / 10)
        end, _ = clock.place(decomp, 100.5)
        self.assertAlmostEqual(end, 0.3)
        # The next batch (one sample further on in device time) must not be
        # pushed 0.3 s into the future by phantom component samples.
        later, gap = clock.place(
            Batch([1000, 0, 1000, 0], 10.0, 8, 1100, 4, duration_s=2 / 10), 100.9)
        self.assertAlmostEqual(later, 0.4)
        self.assertFalse(gap)

    def test_invalid_timed_batch_is_observed_without_values(self):
        """Invalid acquisitions arrive as timed batches with zero values.

        The clock must still record their capture identity (batch id and end
        time) so the following batch is not mistaken for a gap, while a
        legacy line without any values stays invalid.
        """
        from .batch import parse_batch

        clock = BatchClock()
        end, _ = clock.place(parse_batch("S,@1,90,30000,10,8,0", 1), 100)
        self.assertAlmostEqual(end, 0.0)
        later, gap = clock.place(parse_batch("S,@1,91,30100,10,8,1,1000", 1), 101)
        self.assertAlmostEqual(later, 0.1)
        self.assertFalse(gap)  # id 90 was observed: id 91 is contiguous.
        with self.assertRaises(ValueError):
            parse_batch("S", 1)


class FeatureBatchTests(unittest.TestCase):
    def test_valid_feature_batch_parses(self):
        from .batch import parse_feature_batch

        feature = parse_feature_batch("F,@3,42,5000,10,8,10,0,5,2,300,-25,1,8")
        self.assertEqual(feature.batch_id, 42)
        self.assertEqual(feature.end_ms, 5000)
        self.assertEqual(feature.rate, 10.0)
        self.assertEqual(feature.current_code, 8)
        self.assertEqual(feature.sample_count, 10)
        self.assertEqual(feature.status, 0)
        self.assertEqual(feature.values, [2, 300, -25])
        # Derived values: 2 peaks in 1 s, 150 nS mean rise, -25 nS over 1 s.
        self.assertEqual(feature.peak_rate_hz, 2.0)
        self.assertEqual(feature.peak_amplitude_ns, 150.0)
        self.assertEqual(feature.tonic_slope_ns_s, -25.0)
        no_peaks = parse_feature_batch("F,@3,42,5000,10,8,10,0,3,0,0,0")
        self.assertEqual(no_peaks.peak_amplitude_ns, 0.0)
        self.assertEqual(no_peaks.peak_indices, [])

    def test_peak_indices_become_times(self):
        from .batch import parse_feature_batch

        # 10 samples at 10 Hz ending at 5.0 s: index 9 is the last sample,
        # index -1 the last sample of the previous batch.
        feature = parse_feature_batch("F,@3,42,5000,10,8,10,0,5,2,300,0,3,-1")
        self.assertEqual(feature.peak_indices, [3, -1])
        for got, wanted in zip(feature.peak_times(5.0), (4.4, 3.9)):
            self.assertAlmostEqual(got, wanted)
        # Measured spacing (device slightly slow): 0.11 s per sample.
        for got, wanted in zip(feature.peak_times(5.0, 0.11), (5.0 - 6 * 0.11, 5.0 - 10 * 0.11)):
            self.assertAlmostEqual(got, wanted)
        for bad in ("F,@3,42,5000,10,8,10,0,3,2,300,0",          # indices missing
                    "F,@3,42,5000,10,8,10,0,4,1,300,0,3,4",      # one index too many
                    "F,@3,42,5000,10,8,10,0,4,1,300,0,10"):      # index past the batch
            with self.assertRaises(ValueError):
                parse_feature_batch(bad)

    def test_invalid_feature_batches_carry_zero_values(self):
        from .batch import parse_feature_batch

        feature = parse_feature_batch("F,@3,43,5100,10,8,10,1,0")
        self.assertEqual(feature.status, 1)
        self.assertEqual(feature.values, [])
        for bad in ("F,@3,43,5100,10,8,10,1,0,5,4,3",      # values with status 1
                    "F,@3,43,5100,10,8,10,0,2,1,405",      # valid with 2 values
                    "F,@3,43,5100,10,8,10,0,5,1,405,0,9,9",  # 2 indices, 1 peak
                    "F,@3,43,5100,10,8,10,0,0",            # status 0, no values
                    "F,625,405,-25",                        # legacy: no version
                    "F,@2,43,5100,10,8,10,0,3,625,405,-25",  # previous format
                    "F,@3,-1,5100,10,8,10,0,0",             # negative batch id
                    "F,@3,43,5100,0,8,10,0,0",              # fs_hz <= 0
                    "F,@3,43,5100,10,300,10,0,0",           # current code > 255
                    "F,@3,43,-5,10,8,10,0,0",               # negative end_ms
                    "F,@3,43,5100,10,8,0,0,3,0,0,0",        # valid but 0 samples
                    "F,@3,43,5100,10,8,10,0,3,-1,405,-25",  # negative count
                    "F,@3,43,5100,10,8,10,0,3,11,405,-25",  # more peaks than samples
                    "F,@3,43,5100,10,8,10,0,4,1,-405,-25,0",  # negative amplitude sum
                    "F,@3,43,5100,10,8,10,0,4,1,405,-40500000000,0"):
            with self.assertRaises(ValueError):
                parse_feature_batch(bad)
        # An unknown status with zero values is structurally readable but is
        # never a valid feature result; the receiver logs and drops it.
        unknown = parse_feature_batch("F,@3,43,5100,10,8,10,7,0")
        self.assertEqual(unknown.status, 7)
        self.assertEqual(unknown.values, [])


class EvenSpreadTests(unittest.TestCase):
    def test_slow_device_rate_spreads_samples_without_gaps(self):
        # Real capture: 10 samples at nominal 10 Hz took 1.1 s.
        clock = BatchClock()
        clock.place(parse_batch("S,@1,0,1000," + "10,8,10" + ",1" * 10, 1), 100)
        end, gap = clock.place(parse_batch("S,@1,1,2100,10,8,10" + ",1" * 10, 1), 101)
        self.assertFalse(gap)
        times = sample_times(clock.start, end, 10)
        self.assertAlmostEqual(times[1] - times[0], 0.11)
        self.assertAlmostEqual(times[0] - clock.start, 0.11)
        self.assertAlmostEqual(times[-1], end)

    def test_missing_batch_still_breaks_the_line(self):
        clock = BatchClock()
        clock.place(parse_batch("S,@1,0,1000,10,8,10" + ",1" * 10, 1), 100)
        end, gap = clock.place(parse_batch("S,@1,2,3100,10,8,10" + ",1" * 10, 1), 102)
        self.assertTrue(gap)
        self.assertAlmostEqual(end - clock.start, 1.0)  # Nominal spacing after a gap.


if __name__ == "__main__":
    unittest.main()
