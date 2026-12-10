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

        feature = parse_feature_batch("F,@4,42,5000,10,8,10,0,4,1250,1830,9000,450")
        self.assertEqual(feature.batch_id, 42)
        self.assertEqual(feature.end_ms, 5000)
        self.assertEqual(feature.rate, 10.0)
        self.assertEqual(feature.current_code, 8)
        self.assertEqual(feature.sample_count, 10)
        self.assertEqual(feature.status, 0)
        self.assertEqual(feature.values, [1250, 1830, 9000, 450])
        # Ratios arrive in thousandths; the raw window values pass through.
        self.assertEqual(feature.tonic_ratio, 1.25)
        self.assertEqual(feature.coast_ratio, 1.83)
        self.assertEqual(feature.tonic_ns, 9000)
        self.assertEqual(feature.coast_ns, 450)

    def test_invalid_feature_batches_carry_zero_values(self):
        from .batch import parse_feature_batch

        feature = parse_feature_batch("F,@4,43,5100,10,8,10,1,0")
        self.assertEqual(feature.status, 1)
        self.assertEqual(feature.values, [])
        for bad in ("F,@4,43,5100,10,8,10,1,0,1000,1000,9000,450",  # values with status 1
                    "F,@4,43,5100,10,8,10,0,3,1000,1000,9000",      # valid with 3 values
                    "F,@4,43,5100,10,8,10,0,5,1000,1000,9000,450,1",  # valid with 5 values
                    "F,@4,43,5100,10,8,10,0,0",                     # status 0, no values
                    "F,625,405,-25",                                # legacy: no version
                    "F,@3,43,5100,10,8,10,0,3,0,0,0",               # previous format
                    "F,@4,-1,5100,10,8,10,0,0",                     # negative batch id
                    "F,@4,43,5100,0,8,10,0,0",                      # fs_hz <= 0
                    "F,@4,43,5100,10,300,10,0,0",                   # current code > 255
                    "F,@4,43,-5,10,8,10,0,0",                       # negative end_ms
                    "F,@4,43,5100,10,8,0,0,4,1000,1000,9000,450",   # valid but 0 samples
                    "F,@4,43,5100,10,8,10,0,4,-1,1000,9000,450",    # negative ratio
                    "F,@4,43,5100,10,8,10,0,4,1000,1000,65536,450",  # tonic > uint16
                    "F,@4,43,5100,10,8,10,0,4,1000,1000,-1,450"):   # negative tonic
            with self.assertRaises(ValueError):
                parse_feature_batch(bad)
        # An unknown status with zero values is structurally readable but is
        # never a valid feature result; the receiver logs and drops it.
        unknown = parse_feature_batch("F,@4,43,5100,10,8,10,7,0")
        self.assertEqual(unknown.status, 7)
        self.assertEqual(unknown.values, [])

    def test_inference_batches(self):
        from .batch import parse_inference_batch

        positive = parse_inference_batch("I,@5,42,5000,10,8,10,0,1,1")
        self.assertEqual((positive.batch_id, positive.end_ms, positive.label), (42, 5000, 1))
        self.assertEqual(parse_inference_batch("I,@5,42,5000,10,8,10,0,1,0").label, 0)
        invalid = parse_inference_batch("I,@5,43,5100,10,8,10,3,0")
        self.assertEqual((invalid.status, invalid.label), (3, None))
        for bad in ("I,@5,43,5100,10,8,10,0,1,2",   # class other than 0/1
                    "I,@5,43,5100,10,8,10,0,0",     # valid without a class
                    "I,@5,43,5100,10,8,10,3,1,1",   # invalid with a class
                    "I,@5,43,5100,10,8,0,0,1,1",    # valid but 0 samples
                    "I,@4,43,5100,10,8,10,0,1,1"):  # wrong version
            with self.assertRaises(ValueError):
                parse_inference_batch(bad)

    def test_distance_batches(self):
        from .batch import parse_distance_batch
        for value in (-2147483648, -1250, 0, 1250, 2147483647):
            self.assertEqual(parse_distance_batch("M,@6,1,1000,10,8,300,0,1," + str(value)).label, value)
        self.assertIsNone(parse_distance_batch("M,@6,2,2000,10,8,300,3,0").label)
        for bad in ("M,@6,1,1000,10,8,300,0,1,2147483648",
                    "M,@6,1,1000,10,8,300,0,0", "M,@6,1,1000,10,8,300,3,1,0"):
            with self.assertRaises(ValueError):
                parse_distance_batch(bad)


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
