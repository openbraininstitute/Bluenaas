import os
import unittest
from unittest.mock import patch

os.environ.setdefault("ACCOUNTING_DISABLED", "1")

from fastapi.testclient import TestClient


class TestVersion(unittest.TestCase):
    @patch.dict(os.environ, {"APP_VERSION": "2026.11.20.1", "COMMIT_SHA": "abc123"})
    def test_version_returns_app_name_version_and_commit(self):
        from importlib import reload
        from app.config import settings as settings_module
        from app import app as app_module

        reload(settings_module)
        reload(app_module)

        client = TestClient(app_module.app)
        response = client.get(f"{settings_module.settings.BASE_PATH}/version")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "app_name": settings_module.settings.APP_NAME,
                "app_version": "2026.11.20.1",
                "commit_sha": "abc123",
            },
        )

    @patch.dict(os.environ, {"APP_VERSION": "", "COMMIT_SHA": ""})
    def test_empty_build_values_are_none(self):
        """A Docker build without build args sets the variables to ""."""
        from app.config.settings import Settings

        fresh = Settings()

        self.assertIsNone(fresh.APP_VERSION)
        self.assertIsNone(fresh.COMMIT_SHA)


if __name__ == "__main__":
    unittest.main()
