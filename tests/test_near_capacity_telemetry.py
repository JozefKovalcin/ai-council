import unittest

from scripts.near_capacity_benchmark import _sample_windows


_MIB = 1024**2


def _sample(ms, first, second=0):
    return {"unix_ms": ms, "dedicated_bytes_by_adapter": {"adapter-a": first * _MIB, "adapter-b": second * _MIB}}


class NearCapacityTelemetryTests(unittest.TestCase):
    def setUp(self):
        self.report = {"trials": [
            {"kind": "calibration", "start_ms": 4000, "finish_ms": 6000},
            {"kind": "cold", "start_ms": 7000, "finish_ms": 10000},
            {"kind": "warm", "start_ms": 11000, "finish_ms": 13000},
        ]}
        self.telemetry = {
            "counter": "Dedicated Usage",
            "idle": [_sample(1000, 1000), _sample(2000, 1008), _sample(3000, 1024)],
            "samples": [
                _sample(5500, 9000), _sample(7000, 8000, 1), _sample(10000, 8100),
                _sample(11000, 8080), _sample(13000, 8060, 2), _sample(14000, 10000),
            ],
        }

    def test_selects_one_adapter_from_both_exact_trial_windows(self):
        _sample_windows(self.report, self.telemetry)
        self.assertEqual(self.report["dedicated_vram"]["adapter_instance"], "adapter-a")
        self.assertEqual(self.report["peak_vram_bytes"], 8100 * _MIB)
        cold, warm = self.report["trials"][1:]
        self.assertEqual(cold["dedicated_vram_samples"], 2)
        self.assertEqual(warm["peak_vram_bytes"], 8080 * _MIB)
        self.assertNotIn("peak_vram_bytes", self.report["trials"][0])

    def test_abstains_when_two_adapters_increase_or_windows_disagree(self):
        for replacements in (
            {7000: _sample(7000, 8000, 1000)},
            {11000: _sample(11000, 1000, 7900), 13000: _sample(13000, 1000, 8000)},
        ):
            with self.subTest(replacements=replacements):
                samples = [replacements.get(item["unix_ms"], item) for item in self.telemetry["samples"]]
                _sample_windows(self.report, {**self.telemetry, "samples": samples})
                self.assertEqual(self.report["dedicated_vram"]["status"], "ambiguous_adapter")
                self.assertIsNone(self.report["peak_vram_bytes"])
                self.assertTrue(all(trial["peak_vram_bytes"] is None for trial in self.report["trials"][1:]))

    def test_missing_counters_or_window_samples_do_not_become_zero(self):
        _sample_windows(self.report, {**self.telemetry, "idle": []})
        self.assertEqual(self.report["dedicated_vram"]["status"], "counter_unavailable")
        _sample_windows(self.report, {**self.telemetry, "samples": []})
        self.assertEqual(self.report["dedicated_vram"]["status"], "insufficient_samples")
        self.assertIsNone(self.report["trials"][-1]["peak_vram_bytes"])

    def test_partial_run_keeps_only_the_well_sampled_trial_peak(self):
        samples = [sample for sample in self.telemetry["samples"] if sample["unix_ms"] < 11000]
        _sample_windows(self.report, {**self.telemetry, "samples": samples})
        self.assertEqual(self.report["dedicated_vram"]["status"], "partial")
        self.assertEqual(self.report["dedicated_vram"]["adapter_instance"], "adapter-a")
        self.assertIsNone(self.report["peak_vram_bytes"])
        cold, warm = self.report["trials"][1:]
        self.assertEqual(cold["peak_vram_bytes"], 8100 * _MIB)
        self.assertEqual(warm["dedicated_vram_samples"], 0)
        self.assertIsNone(warm["peak_vram_bytes"])
