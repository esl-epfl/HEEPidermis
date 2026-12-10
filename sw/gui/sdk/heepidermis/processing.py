"""Workspace conductance reconstruction from decoded dLC event knots."""

import math

import numpy as np

from ...common.eda import interpolate_signal


def is_raw_comparison(sample):
    return (sample.source == "dlc" and sample.dlc_byte is None
            and sample.dlc_kind != "heartbeat" and sample.p_count is not None)


def reconstruct_conductance(samples, values, mode):
    """Densify dLC at up to 10 Hz, retaining exact crossing times for analysis.

    R comparisons never anchor reconstruction. Time overflows/heartbeats extend
    its duration, but only amplitude events anchor interpolation. Keep the last
    level after the final crossing; never extrapolate a spline into the future.
    """
    entries = [(sample, value) for sample, value in zip(samples, values)
               if not is_raw_comparison(sample)]
    result = {key: [] for key in ("times", "values", "segments")}
    analysis = {key: [] for key in ("sources", "sample_rates", "dlc_packets")}
    analysis["interpolation_mode"] = mode
    analysis["hold_last"] = True
    first = 0
    while first < len(entries):
        sample, value = entries[first]
        last = first + 1
        if sample.source == "dlc" and math.isfinite(value):
            while last < len(entries):
                other, other_value = entries[last]
                if (other.source != "dlc" or other.processing_start != sample.processing_start
                        or not math.isfinite(other_value)):
                    break
                last += 1
            block = entries[first:last]
            # A leading time-overflow/heartbeat carries the decoded initial level.
            knots = [block[0]] + [(s, v) for s, v in block[1:] if s.dlc_amplitude_knot]
            knot_t = [s.time_s for s, _ in knots]
            knot_y = [v for _, v in knots]
            end = block[-1][0].time_s
            rate = min(10.0, max(0.1, sample.sample_hz))
            grid = np.unique(np.r_[np.linspace(sample.time_s, end,
                                max(2, int((end - sample.time_s) * rate) + 1)), knot_t])
            reconstructed = interpolate_signal(knot_t, knot_y,
                                               np.clip(grid, knot_t[0], knot_t[-1]), mode)
            mask = np.isin(grid, knot_t).tolist()
        else:
            grid, reconstructed, mask = [sample.time_s], [value], [False]
        result["times"].extend(grid)
        result["values"].extend(reconstructed)
        result["segments"].extend([sample.processing_start] * len(grid))
        analysis["sources"].extend([sample.source] * len(grid))
        analysis["sample_rates"].extend([sample.sample_hz] * len(grid))
        analysis["dlc_packets"].extend(mask)
        first = last
    result["analysis"] = analysis
    return result
