"""本地假数据回归。禁用外部推送，覆盖提交、重试、失败和风控隔离。"""
import asyncio
import io
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import HTTPException, UploadFile
from app import api, db, notify, stats, timetables
from app.config import Config


class SubmissionTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = Config(Path(folder.name))
        self.cfg.feedback_showdoc_token = "mock"
        db.init(self.cfg.db_path)
        self.db = db.DB(self.cfg.db_path)
        self.request = SimpleNamespace(
            app=SimpleNamespace(state=SimpleNamespace(config=self.cfg, db=self.db)),
            json=AsyncMock())
        self.device = dict(id=1, installation_id="dummy")
        self.jobs = []
        self.patch(notify, "_background", lambda *args: self.jobs.append(args))
        self.patch(api, "require_device", lambda *_: self.device)
        self.patch(timetables, "require_device", lambda *_: self.device)
        self.patch(api, "require_session", lambda *_: {"user_id": 1, "device_id": 1})

    def patch(self, obj, name, value):
        stub = patch.object(obj, name, value)
        stub.start()
        self.addCleanup(stub.stop)

    def submit(self, func, body, **kwargs):
        self.request.json.return_value = body
        return asyncio.run(func(self.request, **kwargs))

    def test_resource_saved_then_notified_and_duplicate_report_skipped(self):
        def upload(name):
            return self.submit(api.create_resource_upload, {}, area="textbook",
                               course_name="private text", book_name="", note="",
                               contributor="", files=[UploadFile(io.BytesIO(b"%PDF-test"), filename=name)],
                               answer_files=[])
        with self.assertRaises(HTTPException):
            upload("broken.invalid")
        self.assertFalse(self.jobs)
        upload_id = upload("test.pdf")["id"]
        with self.db as conn:
            self.assertEqual(stats.overview(conn, self.cfg.content_dir)["pending"]["resources"], 1)
            conn.execute("UPDATE resource_uploads SET status='approved' WHERE id=?", (upload_id,))
        body = {"uploadId": upload_id, "reason": "broken", "detail": "private text"}
        self.assertFalse(self.submit(api.create_resource_report, body)["duplicate"])
        self.assertTrue(self.submit(api.create_resource_report, body)["duplicate"])
        self.assertEqual([job[0] for job in self.jobs], ["resource", "report"])
        self.assertNotIn("private text", str(self.jobs))
        self.assertIn("#reports", self.jobs[-1][-1])

    def test_timetable_and_resubmit(self):
        course = dict(name="private title", weekday=1, startSlot=1, endSlot=2)
        body = dict(xnm="2026", xqm="3", jgmc="A", zymc="B", bj="C",
                    source="local_table", uploaderName="dummy", courses=[course])
        upload_id = self.submit(timetables.create_upload, body)["data"]["id"]
        with self.db as conn:
            conn.execute("UPDATE timetable_uploads SET status='rejected' WHERE id=?", (upload_id,))
        self.submit(timetables.resubmit_upload, body, upload_id=upload_id)
        course["teacher"] = "12345678"
        self.assertTrue(self.submit(timetables.create_upload, body)["data"]["personal_flag"])
        self.assertEqual([job[0] for job in self.jobs], ["timetable", "resubmit"])
        self.assertNotIn("private title", str(self.jobs))

    def test_rating_changes_only(self):
        for rating in [4, 4, 5]:
            self.submit(api.submit_app_rating, {"rating": rating, "app_version": "mock"})
        self.assertEqual([job[0] for job in self.jobs], ["rating", "rating"])
        self.assertIn("5 星", self.jobs[-1][-1])

    def test_no_risk_or_token(self):
        for kind in ["risk", "audit", "unknown"]:
            notify.submission("mock", kind, number=1, stamp="test")
        notify.submission("", "resource", number=1, stamp="test")
        with self.db as conn:
            api._risk(conn, "login_burst", device_id=1)
        self.assertFalse(self.jobs)

    def test_original_feedback(self):
        self.patch(api, "optional_device", lambda *_: None)
        self.submit(api.submit_feedback, {"content": "test"})
        self.assertEqual([job[0] for job in self.jobs], ["feedback"])


class DeliveryTest(unittest.TestCase):
    def test_delivery_and_transport_failure_do_not_touch_network(self):
        with patch.object(notify, "_post", return_value=(True, "ok")) as post:
            notify._send_submission("mock", "resource", "title", "body")
            self.assertEqual(post.call_args.args[1], {"title": "title", "content": "body"})
        with patch.object(notify.threading.Thread, "start", side_effect=RuntimeError):
            with self.assertLogs(notify.logger, level="WARNING"):
                notify.submission("mock", "resource", number=1, stamp="test")


if __name__ == "__main__":
    unittest.main()
