"""赞助者公开名单与后台维护，仅使用临时目录。"""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import admin, api, content_store


class SponsorTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        app = FastAPI()
        app.state.config = SimpleNamespace(content_dir=self.path, admin_key="local-test")
        app.state.db = MagicMock()
        app.include_router(api.router)
        app.include_router(admin.router)
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.auth = {"Authorization": "Bearer local-test"}
        self.public = "/api/v1/sponsors"
        self.manage = "/admin/content/sponsors"

    def test_publish_and_withdraw(self):
        credits = [{"name": "贡献者甲"}]
        content_store.save(self.path, "contributors", credits)
        self.assertEqual(self.client.get(self.public).json()["items"], [])
        self.assertEqual(self.client.get(self.manage, headers=self.auth).json()["data"], [])
        people = [{"name": "甲"}, {"name": "乙", "note": "谢谢支持"}]
        for items in [people, []]:
            result = self.client.put(self.manage, headers=self.auth, json={"data": items})
            self.assertEqual(result.status_code, 200, result.text)
            current = self.client.get(self.public)
            self.assertEqual(current.headers["cache-control"], "no-store")
            self.assertEqual(current.json(), {"version": result.json()["version"], "items": items})
            self.assertEqual(content_store.read(self.path, "contributors"), credits)

    def test_access_and_privacy(self):
        self.assertEqual(self.client.put(self.manage, json={"data": []}).status_code, 401)
        for invalid in [{"name": "  "}, {"name": "甲", "amount": 10},
                        {"name": "乙", "openid": "private"}, {"name": "丙", "note": 1}]:
            result = self.client.put(self.manage, headers=self.auth, json={"data": [invalid]})
            self.assertEqual(result.status_code, 400)
        (self.path / "sponsors.json").write_text('[{"name":"X","private":1}]', encoding="utf8")
        result = self.client.get(self.public)
        self.assertEqual(result.status_code, 503)
        self.assertNotIn("private", result.text)
