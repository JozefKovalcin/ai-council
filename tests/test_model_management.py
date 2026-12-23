import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_council.model_management import ModelActionError, ModelManager, ModelSettings, SMOKE_PROMPT, _change_model
from ai_council.providers import Generation, ProviderCapabilities, ProviderError, ProviderHealth
from ai_council.workload import WorkloadBusy, local_workload


MODEL = "fixture:1b"
DIGEST = "1" * 64


class FixtureOllama:
    def __init__(self):
        self.installed = [
            {"name": MODEL, "digest": DIGEST, "size": 1_000_000, "details": {
                "family": "fixture", "quantization_level": "Q4", "secret": "credential",
            }},
            {"name": "example:cloud", "size": 100},
            {"name": "alias:latest", "remote_model": "remote"},
        ]
        self.resident = []
        self.available = True
        self.generated = []
        self.unloaded = []
        self.model = ""
        self.context = None

    def __call__(self, model="", *, timeout, context=None):
        self.model = model
        self.context = context
        return self

    def health(self):
        if not self.available:
            raise ProviderError("private diagnostic detail", code="provider_unavailable")
        return ProviderHealth("0.40.21")

    def models(self):
        self.health()
        return self.installed

    def running_models(self):
        return self.resident

    def unload(self):
        self.unloaded.append(self.model)
        self.resident = [row for row in self.resident if row["name"] != self.model]

    def capabilities(self):
        return ProviderCapabilities(True, True, True, ("context", "options", "keep_alive"), 16384)

    def generate(self, prompt, *, options, keep_alive):
        self.generated.append((self.model, self.context, prompt, options, keep_alive))
        return Generation("OK", self.model, {"prompt_eval_count": 8, "eval_count": 1})


class ModelManagerTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(TemporaryDirectory(dir=Path.cwd()))
        self.database = Path(temporary) / "council.sqlite3"
        self.ollama = FixtureOllama()
        self.space = 100_000_000_000
        self.operations = []
        self.manager = self.service()

    def service(self):
        return ModelManager(
            self.database, ollama=self.ollama,
            codex_health=lambda: ProviderHealth("0.172.0", True),
            hardware=lambda: {"cpu": "fixture", "ram_bytes": 17},
            free_space=lambda: self.space, change_model=self.change,
        )

    def change(self, action, model):
        self.operations.append((action, model))
        if action == "remove":
            self.ollama.installed = [row for row in self.ollama.installed if row["name"] != model]
        else:
            self.ollama.installed.append({"name": model, "digest": DIGEST})

    def test_inventory_filters_remote_models_and_separates_disk_and_residency(self):
        self.ollama.resident = [{"name": MODEL, "size_vram": 650_000, "context_length": 8192}]
        result = self.manager.inventory()
        self.assertEqual([row["name"] for row in result["models"]], [MODEL])
        self.assertEqual(result["models"][0]["disk_bytes"], 1_000_000)
        self.assertEqual(result["models"][0]["resident_vram_bytes"], 650_000)
        self.assertEqual(result["hardware"]["ram_bytes"], 17)
        self.assertNotIn("credential", json.dumps(result))
        self.assertFalse(self.manager.settings_path.exists())

    def test_provider_outage_redacts_diagnostics_and_disables_downloads(self):
        self.ollama.available = False
        result = self.manager.inventory()
        self.assertEqual(result["providers"][0]["status"], "provider_unavailable")
        self.assertEqual(result["downloadable"], [])
        self.assertNotIn("private diagnostic", json.dumps(result))

    def test_smoke_uses_persisted_settings_and_the_shared_workload_lock(self):
        settings = ModelSettings(context=16384, temperature=0.25, top_p=0.75, seed=7, keep_alive=10)
        self.manager.save_settings(MODEL, settings)
        reloaded = self.service()
        self.assertEqual(reloaded.details(MODEL)["settings"]["seed"], 7)
        with local_workload(self.database.with_suffix(".lock")), self.assertRaises(WorkloadBusy):
            reloaded.smoke(MODEL)
        result = reloaded.smoke(MODEL)
        self.assertTrue(result["passed"])
        self.assertEqual(result["usage"], {"input_tokens": 8, "output_tokens": 1})
        self.assertEqual(self.ollama.generated, [(
            MODEL, 16384, SMOKE_PROMPT, {"temperature": 0.25, "top_p": 0.75, "seed": 7}, 10,
        )])

    def test_download_confirms_exact_local_tag_and_checks_disk_again(self):
        target = "gemma4:12b"
        pending = self.manager.prepare_change("pull", target)
        self.assertEqual(self.operations, [])
        self.assertGreater(pending["download_bytes_estimate"], 0)
        self.space = 1
        with self.assertRaisesRegex(ModelActionError, "free space"):
            self.manager.confirm_change(pending["token"])
        self.assertEqual(self.operations, [])
        self.space = 100_000_000_000
        pending = self.manager.prepare_change("pull", target)
        self.assertTrue(self.manager.confirm_change(pending["token"])["installed"])
        with self.assertRaisesRegex(ModelActionError, "already used"):
            self.manager.confirm_change(pending["token"])
        self.assertEqual(self.operations, [("pull", target)])

    def test_removal_requires_current_digest_and_no_loaded_model(self):
        pending = self.manager.prepare_change("remove", MODEL)
        self.ollama.installed[0]["digest"] = "2" * 64
        with self.assertRaisesRegex(ModelActionError, "changed"):
            self.manager.confirm_change(pending["token"])
        self.ollama.resident = [{"name": MODEL}]
        pending = self.manager.prepare_change("remove", MODEL)
        with self.assertRaisesRegex(ModelActionError, "unload"):
            self.manager.confirm_change(pending["token"])
        self.assertEqual(self.operations, [])
        self.ollama.resident = []
        pending = self.manager.prepare_change("remove", MODEL)
        self.assertFalse(self.manager.confirm_change(pending["token"])["installed"])
        self.assertEqual(self.operations, [("remove", MODEL)])

    def test_unload_requires_fresh_residency_confirmation_and_leaves_installation(self):
        resident = {"name": MODEL, "digest": DIGEST, "context_length": 8192, "expires_at": "first-lease"}
        self.ollama.resident = [resident, {"name": "unrelated:1b"}]
        plan = self.manager.prepare_change("unload", MODEL)
        self.assertEqual(self.ollama.unloaded, [])
        resident["expires_at"] = "renewed-lease"
        with self.assertRaisesRegex(ModelActionError, "loaded model changed"):
            self.manager.confirm_change(plan["token"])
        self.assertEqual(self.ollama.unloaded, [])

        plan = self.manager.prepare_change("unload", MODEL)
        with local_workload(self.database.with_suffix(".lock")), self.assertRaises(WorkloadBusy):
            self.manager.confirm_change(plan["token"])
        result = self.manager.confirm_change(plan["token"])
        self.assertEqual(result, {"action": "unload", "model": MODEL, "installed": True})
        self.assertEqual(self.ollama.unloaded, [MODEL])
        self.assertEqual(self.ollama.resident, [{"name": "unrelated:1b"}])
        self.assertEqual(self.operations, [])

    def test_unsuitable_tags_cannot_request_a_download(self):
        for value in ("example:cloud", "alias:latest", "unknown:1b", "registry.invalid/user/example:1b", "gemma4"):
            with self.subTest(value=value), self.assertRaises(ModelActionError):
                self.manager.prepare_change("pull", value)
        self.assertEqual(self.operations, [])

    def test_local_mutation_transport_uses_fixed_endpoints(self):
        with patch("ai_council.model_management.http.client.HTTPConnection") as connect:
            connection = connect.return_value
            response = connection.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"status":"success"}'
            _change_model("pull", "gemma4:12b")
            pull = connection.request.call_args.args
            self.assertEqual(pull[:2], ("POST", "/api/pull"))
            self.assertEqual(json.loads(pull[2]), {"model": "gemma4:12b", "stream": False})
            _change_model("remove", MODEL)
            remove = connection.request.call_args.args
            self.assertEqual(remove[:2], ("DELETE", "/api/delete"))
            self.assertEqual(json.loads(remove[2]), {"model": MODEL})
            self.assertEqual(connect.call_args.args, ("127.0.0.1", 11434))

    def test_inventory_lists_all_supported_cloud_providers_and_fast_fails_missing_cli(self):
        from ai_council.providers import CLOUD_PROVIDERS

        with patch("ai_council.model_management.check_cloud_provider_health",
                   side_effect=ProviderError("not installed", code="provider_unavailable")):
            result = self.manager.inventory()
        ids = [entry["id"] for entry in result["providers"]]
        self.assertEqual(ids, ["ollama", *CLOUD_PROVIDERS])
        by_id = {entry["id"]: entry for entry in result["providers"]}
        self.assertEqual(by_id["codex"]["status"], "available")
        for pid in ("claude", "gemini", "kimi"):
            self.assertEqual(by_id[pid]["status"], "provider_unavailable")
            self.assertTrue(by_id[pid]["models"])
