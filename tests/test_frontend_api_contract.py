import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from api import internal_sourcing
from api.main import app
from database.seed import seed_demo
from database.session import build_engine


class FrontendApiContractTests(unittest.TestCase):
    def setUp(self):
        # Plan Q1: /parse/* runs only for a resolved tenant with LLM consent (the seeded demo tenant).
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        engine = build_engine(f"sqlite:///{(Path(directory.name) / 'contract.db').as_posix()}")
        self.addCleanup(engine.dispose)
        config = Config("alembic.ini")
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
        with Session(engine) as session:
            tenant_id = seed_demo(session)["tenant_id"]
            session.commit()
        for patcher in (mock.patch.dict(os.environ, {"CARGOAI_LOCAL_DEMO": "1", "CARGOAI_DEMO_TENANT_ID": tenant_id}),
                        mock.patch.object(internal_sourcing, "get_engine", lambda: engine)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(app, base_url="http://127.0.0.1", client=("127.0.0.1", 50000))

    def test_health_returns_ok(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})

    def test_empty_and_oversized_text_return_400(self):
        empty = self.client.post("/parse/spot", json={"text": "  "})
        too_long = self.client.post("/parse/tender", json={"text": "x" * 20001})
        self.assertEqual(empty.status_code, 400)
        self.assertEqual(too_long.status_code, 400)

    def test_cors_allows_only_configured_frontend(self):
        allowed = self.client.options(
            "/parse/spot",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        denied = self.client.options(
            "/parse/spot",
            headers={
                "Origin": "http://example.invalid",
                "Access-Control-Request-Method": "POST",
            },
        )
        self.assertEqual(
            allowed.headers.get("access-control-allow-origin"),
            "http://localhost:3000",
        )
        self.assertNotIn("access-control-allow-origin", denied.headers)


if __name__ == "__main__":
    unittest.main()
