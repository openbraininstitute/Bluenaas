import os
import unittest
from unittest.mock import patch

os.environ.setdefault("ACCOUNTING_DISABLED", "1")

from fastapi.testclient import TestClient

from app.app import app

SIMULATION_TASKS = (
    '"circuit_simulation"',
    '"single_neuron_synaptome_simulation_execution"',
    '"single_neuron_simulation_execution"',
    '"ion_channel_model_simulation_execution"',
)

DISABLED = (
    ("POST", "/circuit/simulation/run", SIMULATION_TASKS),
    ("POST", "/circuit/simulation/run-batch", SIMULATION_TASKS),
    ("POST", "/ion-channel/build/run", ('"ion_channel_fitting"',)),
    (
        "GET",
        "/ion-channel/build/jobs/11111111-1111-1111-1111-111111111111",
        ("GET /task-activity/{execution_id}", "GET /declared/task/{job_id}"),
    ),
    ("POST", "/single-neuron", ('"memodel_build"',)),
    ("POST", "/single-neuron/build/run", ('"memodel_build"',)),
)

KEPT = (
    ("post", "/single-neuron/simulation/run"),
    ("post", "/single-neuron/compatibility/run"),
    ("post", "/single-neuron/current-clamp-plot-data"),
    ("get", "/single-neuron/morphology"),
    ("post", "/single-neuron/synaptome"),
    ("post", "/single-neuron/synaptome/generate"),
    ("post", "/single-neuron/synaptome/validate-placement-formula"),
)


class TestDisabledEndpoints(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_launches_answer_gone_and_queue_nothing(self):
        for method, path, replacements in DISABLED:
            with self.subTest(method=method, path=path), patch("rq.Queue.enqueue") as enqueue:
                response = self.client.request(method, path)

                self.assertEqual(response.status_code, 410)
                self.assertEqual(response.json()["error_code"], "ENDPOINT_DISABLED")
                for replacement in replacements:
                    self.assertIn(replacement, response.json()["message"])
                enqueue.assert_not_called()

    def test_the_other_single_neuron_routes_stay(self):
        paths = app.openapi()["paths"]
        for method, path in KEPT:
            with self.subTest(method=method, path=path):
                self.assertFalse(paths[path][method].get("deprecated", False))
