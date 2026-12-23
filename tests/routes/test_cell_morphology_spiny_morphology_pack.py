import hashlib
import os
from http import HTTPStatus
from unittest.mock import patch
from uuid import uuid4

os.environ.setdefault("ACCOUNTING_DISABLED", "1")

from fastapi.testclient import TestClient

from app.app import app
from app.constants import READY_MARKER_FILE_NAME
from app.core.exceptions import AppError
from app.domains.cell_morphology.spiny_morphology_pack import SPINY_MORPHOLOGY_PACK_VERSION
from app.infrastructure.rq import JobQueue
from app.infrastructure.storage.spiny_morphology_pack import (
    PACK_FILE_NAME,
    PackInfo,
    build_job_id,
    write_pack_info,
)
from app.services.api.cell_morphology import spiny_morphology_pack as service
from tests.infrastructure.storage.spiny_morphology_pack_case import (
    SpinyMorphologyPackTestCase,
    spines_asset_of,
)

CONTENT = bytes(range(100))
PARTS = {"morphology": [0, 40], "view": [40, 80], "full": [80, 100]}


class TestSpinyMorphologyPackRoutes(SpinyMorphologyPackTestCase):
    def setUp(self):
        super().setUp()
        self.client = TestClient(app)
        self.morphology_id = uuid4()
        self.asset = spines_asset_of()
        self.headers = {
            "Authorization": "Bearer token",
            "project-id": str(self.project_context.project_id),
            "virtual-lab-id": str(self.project_context.virtual_lab_id),
        }

        patcher = patch("app.infrastructure.kc.auth.kc_auth")
        kc_auth = patcher.start()
        self.addCleanup(patcher.stop)
        kc_auth.decode_token.return_value = {
            "exp": 1234567890,
            "iss": "http://localhost:9090/",
            "sub": "user-123",
            "preferred_username": "user",
            "email": "user@example.com",
        }

        patcher = patch.object(service, "_get_spines_asset", return_value=self.asset)
        self.get_asset = patcher.start()
        self.addCleanup(patcher.stop)

    def url(self) -> str:
        return f"/cell-morphology/{self.morphology_id}/spiny-morphology-pack"

    def post(self, version: int = SPINY_MORPHOLOGY_PACK_VERSION):
        return self.client.post(self.url(), params={"version": version}, headers=self.headers)

    def get(self, sha256: str, headers: dict | None = None):
        return self.client.get(
            self.url(), params={"sha256": sha256}, headers={**self.headers, **(headers or {})}
        )

    def build(self) -> str:
        directory = self.pack_dir_of(self.asset)
        sha256 = hashlib.sha256(CONTENT).hexdigest()
        (directory / PACK_FILE_NAME).write_bytes(CONTENT)
        write_pack_info(directory, PackInfo(size=len(CONTENT), sha256=sha256, parts=PARTS))
        (directory / READY_MARKER_FILE_NAME).touch()
        return sha256

    def test_post_queues_the_build(self):
        response = self.post()

        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.json()["state"], "building")
        self.assertEqual(
            self.queued_ids(JobQueue.INTERACTIVE),
            [build_job_id(self.epoch(), self.asset.id, JobQueue.INTERACTIVE)],
        )

    def test_post_of_a_ready_pack(self):
        sha256 = self.build()

        response = self.post()

        self.assertEqual(
            response.json(),
            {
                "state": "ready",
                "size": len(CONTENT),
                "sha256": sha256,
                "parts": PARTS,
                "queue_position": None,
                "reason": None,
            },
        )

    def test_post_without_spines(self):
        self.get_asset.return_value = None

        response = self.post()

        self.assertEqual(response.json()["state"], "refused")
        self.assertEqual(response.json()["reason"], "no_spines")
        self.assertEqual(self.queued_ids(JobQueue.INTERACTIVE), [])

    def test_post_of_another_version(self):
        response = self.post(SPINY_MORPHOLOGY_PACK_VERSION + 1)

        self.assertEqual(response.status_code, HTTPStatus.CONFLICT)
        self.assertIn(f"version {SPINY_MORPHOLOGY_PACK_VERSION}", response.json()["message"])
        self.assertEqual(self.queued_ids(JobQueue.INTERACTIVE), [])

    def test_post_without_a_version(self):
        response = self.client.post(self.url(), headers=self.headers)

        self.assertEqual(response.status_code, HTTPStatus.UNPROCESSABLE_ENTITY)

    def test_get_before_it_is_built(self):
        response = self.get("0" * 64)

        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)
        self.assertEqual(self.queued_ids(JobQueue.INTERACTIVE), [])

    def test_get_of_another_sha256(self):
        self.build()

        response = self.get("0" * 64)

        self.assertEqual(response.status_code, HTTPStatus.CONFLICT)
        self.assertNotEqual(response.content, CONTENT)

    def test_get_checks_access_before_it_serves(self):
        sha256 = self.build()
        self.get_asset.side_effect = AppError(
            message="Cell morphology not found",
            error_code=None,
            http_status_code=HTTPStatus.NOT_FOUND,
        )

        response = self.get(sha256)

        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)
        self.assertNotEqual(response.content, CONTENT)

    def test_get_the_whole_pack(self):
        sha256 = self.build()

        response = self.get(sha256)

        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertEqual(response.content, CONTENT)
        self.assertEqual(response.headers["etag"], f'"{sha256}"')
        self.assertEqual(response.headers["content-type"], "application/octet-stream")

    def test_get_a_part_by_its_range(self):
        sha256 = self.build()
        start, end = PARTS["view"]

        response = self.get(sha256, {"Range": f"bytes={start}-{end - 1}"})

        self.assertEqual(response.status_code, HTTPStatus.PARTIAL_CONTENT)
        self.assertEqual(response.content, CONTENT[start:end])
        self.assertEqual(response.headers["content-range"], f"bytes {start}-{end - 1}/100")
        self.assertEqual(response.headers["etag"], f'"{sha256}"')

    def test_unknown_morphology(self):
        self.get_asset.side_effect = AppError(
            message="Cell morphology not found",
            error_code=None,
            http_status_code=HTTPStatus.NOT_FOUND,
        )

        response = self.post()

        self.assertEqual(response.status_code, HTTPStatus.NOT_FOUND)
        self.assertEqual(self.queued_ids(JobQueue.INTERACTIVE), [])
