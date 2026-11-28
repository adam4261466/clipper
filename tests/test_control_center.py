import inspect
import os
import unittest
from unittest import mock

import pipeline
import scout
import webui


class FakeThread:
    def __init__(self) -> None:
        self.alive = True
        self.joined = False

    def is_alive(self) -> bool:
        return self.alive

    def join(self, timeout: float | None = None) -> None:
        self.joined = True
        self.alive = False


class FakeScoutHandler:
    def settings(self, account_id: str) -> dict:
        return {"scout_enabled": True}

    def start_scout_task(self, body, *, dry_run, force):
        self.scout_call = (body, dry_run, force)
        return {"started": True}, None

    def send_json(self, payload):
        self.payload = payload


class PinnedHandler:
    def pinned_account_id(self) -> str:
        return "clipper-gaming-youtube"


class ControlCenterTests(unittest.TestCase):
    def tearDown(self) -> None:
        pipeline._worker_stop.clear()
        pipeline._downloader_stop.clear()
        pipeline._scheduler_stop.clear()
        pipeline._upload_force_pass.clear()
        scout._scheduler_stop.clear()

    def test_webui_starts_idle_by_default(self) -> None:
        default = inspect.signature(webui.serve).parameters["start_worker"].default
        self.assertFalse(default)

    def test_stop_clip_worker_ends_without_waiting(self) -> None:
        with mock.patch.object(pipeline, "_worker_thread", FakeThread()):
            self.assertTrue(pipeline.stop_clip_worker())
            self.assertTrue(pipeline._worker_stop.is_set())
            self.assertFalse(pipeline.worker_alive())
            self.assertFalse(pipeline.worker_stopping())

    def test_stop_downloader_ends_without_waiting(self) -> None:
        with mock.patch.object(pipeline, "_downloader_thread", FakeThread()):
            self.assertTrue(pipeline.stop_downloader())
            self.assertTrue(pipeline._downloader_stop.is_set())
            self.assertFalse(pipeline.downloader_alive())
            self.assertFalse(pipeline.downloader_stopping())

    def test_stop_upload_scheduler_ends_without_waiting(self) -> None:
        with mock.patch.object(pipeline, "_scheduler_thread", FakeThread()):
            self.assertTrue(pipeline.stop_scheduler())
            self.assertTrue(pipeline._scheduler_stop.is_set())
            self.assertFalse(pipeline.scheduler_alive())
            self.assertFalse(pipeline.scheduler_stopping())

    def test_request_upload_pass_wakes_only_an_active_scheduler(self) -> None:
        pipeline._upload_force_pass.clear()
        self.assertFalse(pipeline.request_upload_pass())
        with mock.patch.object(pipeline, "_scheduler_thread", FakeThread()):
            self.assertTrue(pipeline.request_upload_pass())
            self.assertTrue(pipeline._upload_force_pass.is_set())

    def test_stop_scout_scheduler_ends_without_waiting(self) -> None:
        with mock.patch.object(scout, "_scheduler_thread", FakeThread()):
            self.assertTrue(scout.stop_scheduler())
            self.assertTrue(scout._scheduler_stop.is_set())
            self.assertFalse(scout.scheduler_alive())
            self.assertFalse(scout.scheduler_stopping())

    def test_stopping_a_stage_cancels_its_active_job(self) -> None:
        with mock.patch.object(pipeline, "_downloader_thread", FakeThread()), \
                mock.patch.object(pipeline, "_cancel_active_jobs", return_value=["story"]) as cancel:
            pipeline.stop_downloader()
        cancel.assert_called_once_with("download")

    def test_scheduled_uploads_stay_inside_pinned_brand(self) -> None:
        registry = [
            {"id": "clipper-gaming-youtube", "brand": "gaming", "enabled": True},
            {"id": "clipper-gaming-tiktok", "brand": "gaming", "enabled": True},
            {"id": "clipper-podcast-youtube", "brand": "podcast", "enabled": True},
            {"id": "clipper-podcast-tiktok", "brand": "podcast", "enabled": True},
        ]
        with mock.patch.dict(os.environ, {"CLIPPER_ACCOUNT_ID": "clipper-podcast-youtube"}), \
                mock.patch.object(pipeline.accounts, "list_accounts", return_value=registry), \
                mock.patch.object(pipeline.accounts, "get", return_value={"brand": "podcast"}):
            ids = [str(a["id"]) for a in pipeline.scheduled_accounts()]
        self.assertEqual(ids, ["clipper-podcast-youtube"])

    def test_scheduler_uses_one_account_per_brand(self) -> None:
        registry = [
            {"id": "clipper-gaming-youtube", "brand": "gaming", "enabled": True},
            {"id": "clipper-gaming-tiktok", "brand": "gaming", "enabled": True},
            {"id": "clipper-podcast-youtube", "brand": "podcast", "enabled": True},
            {"id": "clipper-podcast-tiktok", "brand": "podcast", "enabled": True},
        ]
        with mock.patch.dict(os.environ, {"CLIPPER_ACCOUNT_ID": ""}), \
                mock.patch.object(pipeline.accounts, "list_accounts", return_value=registry):
            ids = [str(a["id"]) for a in pipeline.scheduled_accounts()]
        self.assertEqual(ids, ["clipper-gaming-youtube", "clipper-podcast-youtube"])

    def test_scheduled_uploads_cancel_before_any_upload(self) -> None:
        with mock.patch.object(pipeline.upload, "run_uploads") as run:
            summary = pipeline.run_scheduled_uploads({}, should_cancel=lambda: True)
        self.assertTrue(summary["cancelled"])
        run.assert_not_called()

    def test_upload_scheduler_start_queues_work_now(self) -> None:
        handler = FakeScoutHandler()
        with mock.patch.object(pipeline, "start_scheduler", return_value=True) as start:
            webui.Handler.api_worker(
                handler,
                {
                    "component": "upload_scheduler",
                    "action": "start",
                    "account_id": "podcast",
                },
            )
        self.assertTrue(start.call_args.kwargs["run_now"])

    def test_upload_run_now_while_scheduler_is_active(self) -> None:
        handler = FakeScoutHandler()
        with mock.patch.object(pipeline, "start_scheduler", return_value=False) as start, \
                mock.patch.object(pipeline, "request_upload_pass", return_value=True) as request, \
                mock.patch.object(pipeline, "status_summary", return_value={"controls": {}}):
            webui.Handler.api_worker(
                handler,
                {
                    "component": "upload_scheduler",
                    "action": "start",
                    "account_id": "podcast",
                },
            )
        self.assertTrue(start.call_args.kwargs["run_now"])
        request.assert_called_once_with()
        self.assertTrue(handler.payload["upload_ran_now"])
        self.assertNotIn("upload_note", handler.payload)

    def test_upload_run_now_is_not_requested_when_disabled(self) -> None:
        handler = FakeScoutHandler()
        handler.settings = lambda account_id: {"auto_schedule_uploads": False}
        with mock.patch.object(pipeline, "start_scheduler", return_value=False), \
                mock.patch.object(pipeline, "request_upload_pass") as request, \
                mock.patch.object(pipeline, "status_summary", return_value={"controls": {}}):
            webui.Handler.api_worker(
                handler,
                {
                    "component": "upload_scheduler",
                    "action": "start",
                    "account_id": "podcast",
                },
            )
        request.assert_not_called()
        self.assertFalse(handler.payload["upload_ran_now"])
        self.assertIn("disabled", handler.payload["upload_note"])

    def test_scout_start_runs_a_search_now(self) -> None:
        handler = FakeScoutHandler()
        with mock.patch.object(scout, "start_scheduler", return_value=True), \
                mock.patch.object(pipeline, "status_summary", return_value={"controls": {}}):
            webui.Handler.api_worker(
                handler,
                {"component": "scout_scheduler", "action": "start", "account_id": "podcast"},
            )
        self.assertEqual(handler.scout_call, ({"account_id": "podcast"}, False, True))
        self.assertTrue(handler.payload["scout_started"])

    def test_pinned_process_refuses_another_brand(self) -> None:
        handler = PinnedHandler()
        self.assertEqual(
            webui.Handler.settings(handler, "clipper-gaming-youtube")["account_id"],
            "clipper-gaming-youtube",
        )
        with self.assertRaises(ValueError):
            webui.Handler.settings(handler, "clipper-podcast-youtube")


if __name__ == "__main__":
    unittest.main()
