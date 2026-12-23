import unittest

from ai_council.capacity import assess_capacity, is_oom_error, select_smaller_fallback
from ai_council.providers import ProviderError


GIB = 2 ** 30
RX9070XT = {
    "ram_bytes": 32 * GIB,
    "available_ram_bytes": 24 * GIB,
    "display_adapters": [{"name": "AMD Radeon RX 9070 XT", "dedicated_vram_bytes": 16 * GIB}],
}
INSTALLED = [
    {"name": "qwen3.8:27b", "size": int(16.52 * GIB)},
    {"name": "gpt-oss:20b", "size": int(12.85 * GIB)},
    {"name": "gemma4:12b", "size": int(7.47 * GIB)},
    {"name": "qwen3.5:9b", "size": int(6.10 * GIB)},
]


class CapacityTests(unittest.TestCase):
    def test_uses_measured_rx9070xt_profiles_and_detects_offload(self):
        qwen = assess_capacity("qwen3.8:27b", 8192, installed_models=INSTALLED, hardware=RX9070XT)
        self.assertEqual(qwen["measurement_basis"], "measured_rx9070xt_baseline")
        self.assertEqual(qwen["status"], "gpu_cpu_offload")
        self.assertIn("gemma4:12b", qwen["fallback_candidates"])

        too_big = assess_capacity("qwen3.8:27b", 8192, installed_models=INSTALLED, hardware={
            "ram_bytes": 16 * GIB,
            "display_adapters": [{"name": "Small GPU", "dedicated_vram_bytes": 8 * GIB}],
        })
        self.assertEqual(too_big["status"], "exceeds_capacity")

        gemma = assess_capacity("gemma4:12b", 8192, installed_models=INSTALLED, hardware=RX9070XT)
        self.assertEqual(gemma["status"], "fits")
        self.assertEqual(gemma["fallback_candidates"], ["qwen3.5:9b"])

        gpt_oss = assess_capacity("gpt-oss:20b", 8192, installed_models=INSTALLED, hardware=RX9070XT)
        self.assertEqual(gpt_oss["status"], "gpu_cpu_offload")

    def test_handles_missing_hardware_counters_and_estimates_unmeasured_tags(self):
        unknown_hw = assess_capacity("gemma4:12b", 8192, installed_models=INSTALLED, hardware={"cpu": "fixture"})
        self.assertEqual(unknown_hw["status"], "unknown")
        self.assertEqual(unknown_hw["fallback_candidates"], [])

        custom = [{"name": "custom:7b", "disk_bytes": 4 * GIB}]
        estimated = assess_capacity("custom:7b", 8192, installed_models=custom, hardware=RX9070XT)
        self.assertEqual(estimated["measurement_basis"], "estimated_from_disk_size")
        self.assertEqual(estimated["status"], "fits")
        self.assertIn("not guarantees", estimated["uncertainty_note"])

    def test_select_smaller_fallback_keeps_same_context_and_respects_exclusions(self):
        fallback = select_smaller_fallback("qwen3.8:27b", 16384, installed_models=INSTALLED, hardware=RX9070XT)
        self.assertEqual(fallback, "gemma4:12b")
        second = select_smaller_fallback(
            "qwen3.8:27b", 16384, installed_models=INSTALLED, hardware=RX9070XT, excluded=("gemma4:12b",),
        )
        self.assertEqual(second, "qwen3.5:9b")
        self.assertIsNone(select_smaller_fallback(
            "qwen3.5:9b", 8192, installed_models=INSTALLED, hardware=RX9070XT,
        ))

    def test_is_oom_error_matches_only_resource_exhausted(self):
        self.assertTrue(is_oom_error(ProviderError("oom", code="resource_exhausted", outcome="failed")))
        self.assertFalse(is_oom_error(ProviderError("down", code="provider_unavailable", outcome="failed")))
        self.assertFalse(is_oom_error(ValueError("out of memory")))
