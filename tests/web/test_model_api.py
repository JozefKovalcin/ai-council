import unittest
from unittest.mock import Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from ai_council.model_management import ModelSettings
from ai_council.model_routes import create_model_router
from ai_council.providers import ProviderError
from ai_council.web import require_browser_origin, require_local_stream


ORIGIN = "http://127.0.0.1:8765"
URL = "/api/model-manager"
HEADERS = {"Origin": ORIGIN}
MODEL = "fixture:1b"


class ModelApiTests(unittest.TestCase):
    def setUp(self):
        manager = Mock()
        self.manager = manager
        app = FastAPI()
        app.include_router(create_model_router(
            None, require_origin=require_browser_origin, require_local=require_local_stream, manager=manager,
        ))
        self.client = TestClient(app, base_url=ORIGIN)
        self.addCleanup(self.client.close)

    def test_inventory_and_details_reject_cross_site_requests(self):
        self.manager.inventory.return_value = {"models": [{"name": MODEL}]}
        self.manager.details.return_value = {"settings": {"context": 8192}}
        self.assertEqual(self.client.get(URL).json(), {"models": [{"name": MODEL}]})
        self.assertEqual(self.client.get(URL + "/details", params={"model": MODEL}).status_code, 200)
        self.manager.details.assert_called_once_with(MODEL)
        for path in (URL, URL + "/details"):
            self.assertEqual(self.client.get(path, headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403)

    def test_prepare_and_confirm_require_exact_same_origin_separate_requests(self):
        token = "1" * 32
        self.manager.prepare_change.return_value = {"token": token}
        self.manager.confirm_change.return_value = {"model": MODEL, "installed": False}
        prepare = URL + "/prepare-change"
        confirm = URL + "/confirm-change"
        operation = {"model": MODEL, "action": "remove"}
        wrong_headers = {"Origin": "https://foreign.invalid"}
        self.assertEqual(self.client.post(prepare, headers=wrong_headers, json=operation).status_code, 403)
        self.assertEqual(self.client.post(confirm, headers=wrong_headers, json={"token": token}).status_code, 403)
        self.manager.prepare_change.assert_not_called()
        self.manager.confirm_change.assert_not_called()
        self.assertEqual(self.client.post(prepare, headers=HEADERS, json=operation).json(), {"token": token})
        self.manager.confirm_change.assert_not_called()
        self.assertEqual(self.client.post(
            confirm, headers=HEADERS, json={"token": token, "model": MODEL},
        ).status_code, 422)
        self.manager.confirm_change.assert_not_called()
        self.assertEqual(self.client.post(confirm, headers=HEADERS, json={"token": token}).status_code, 200)
        self.manager.confirm_change.assert_called_once_with(token)

    def test_settings_validate_values_and_body_limits(self):
        settings = {"model": MODEL, "context": 16384, "temperature": 0.3, "top_p": 0.6, "seed": 1, "keep_alive": 30}
        self.manager.save_settings.return_value = {"context": 16384}
        address = URL + "/settings"
        self.assertEqual(self.client.put(address, headers=HEADERS, json={**settings, "context": 30001}).status_code, 422)
        self.assertEqual(self.client.put(address, headers=HEADERS, json={**settings, "temperature": 3}).status_code, 422)
        self.assertEqual(self.client.put(address, headers=HEADERS, json={**settings, "model": "x" * 5000}).status_code, 413)
        self.manager.save_settings.assert_not_called()
        self.assertEqual(self.client.put(address, headers=HEADERS, json=settings).status_code, 200)
        self.manager.save_settings.assert_called_once_with(
            MODEL, ModelSettings(context=16384, temperature=0.3, top_p=0.6, seed=1, keep_alive=30),
        )

    def test_smoke_rejects_arbitrary_prompts_and_hides_provider_diagnostics(self):
        self.manager.smoke.side_effect = ProviderError("private diagnostic detail", code="provider_unavailable")
        smoke = URL + "/smoke"
        self.assertEqual(self.client.post(
            smoke, headers=HEADERS, json={"model": MODEL, "prompt": "not the fixed smoke prompt"},
        ).status_code, 422)
        self.manager.smoke.assert_not_called()
        response = self.client.post(smoke, headers=HEADERS, json={"model": MODEL})
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("private diagnostic", response.text)
        self.manager.smoke.assert_called_once_with(MODEL)

    def test_capacity_endpoint_validates_context_and_forwards_query(self):
        self.manager.capacity.return_value = {"model": MODEL, "context": 16384, "status": "fits"}
        self.assertEqual(
            self.client.get(URL + "/capacity", params={"model": MODEL, "context": 9999}).status_code, 422,
        )
        self.assertEqual(
            self.client.get(URL + "/capacity", params={"model": MODEL, "context": 16384},
                            headers={"Sec-Fetch-Site": "cross-site"}).status_code, 403,
        )
        response = self.client.get(URL + "/capacity", params={"model": MODEL, "context": 16384})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "fits")
        self.manager.capacity.assert_called_once_with(MODEL, 16384)
