import base64
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import os
from pathlib import Path
from unittest.mock import patch

from agent_video.server import Application, Server


class FilePickerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.video = self.root / "中文素材.mp4"
        self.video.write_bytes(b"video")
        self.app = Application(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_queue_http_pagination_and_legacy_response(self):
        for i in range(3):
            self.app.store.create_job(title=f"队列 {i}", source_path=str(self.video), workspace=str(self.root / f"job{i}"))
        server = Server(("127.0.0.1", 0), self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        def get(query):
            request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/api/jobs{query}",
                headers={"X-LiveCut-Desktop": os.environ.get("LIVECUT_DESKTOP_TOKEN", "")})
            with urllib.request.urlopen(request) as response:
                return json.load(response)
        try:
            result = get("?page=2&page_size=2")
            self.assertEqual((result["total"], result["page"], len(result["jobs"])), (3, 2, 1))
            self.assertEqual(result["counts"], {"queued": 3})
            self.assertEqual(get("?page=1&status=failed")["total"], 0)
            self.assertEqual(len(get("")["jobs"]), 3)
            with self.assertRaises(urllib.error.HTTPError) as error:
                get("?page=bad")
            self.assertEqual(error.exception.code, 400)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()

    def test_windows_picker_returns_unicode_video_path(self):
        encoded = base64.b64encode(str(self.video).encode("utf-8")).decode("ascii")
        completed = subprocess.CompletedProcess([], 0, stdout=encoded + "\n", stderr="")
        with patch("agent_video.server.sys.platform", "win32"), \
             patch("agent_video.server.shutil.which", return_value="powershell.exe"), \
             patch("agent_video.server.subprocess.run", return_value=completed) as run:
            result = self.app.pick_video_file()

        self.assertFalse(result["cancelled"])
        self.assertEqual(result["path"], str(self.video.resolve()))
        self.assertEqual(result["name"], "中文素材")
        self.assertIn("-STA", run.call_args.args[0])
        self.assertIn("$owner.TopMost = $true", run.call_args.args[0][-1])
        self.assertIn("ShowDialog($owner)", run.call_args.args[0][-1])

    def test_windows_defaults_use_windows_virtualenv_layout(self):
        with patch("agent_video.server.sys.platform", "win32"), \
             patch("agent_video.server.shutil.which", return_value=None):
            app = Application(self.root / "windows-defaults")

        settings = app.settings()
        self.assertEqual(Path(settings["engine_python"]).name, "python.exe")
        self.assertEqual(Path(settings["engine_python"]).parent.name, "Scripts")
        self.assertTrue(settings["engine_bundled"])
        self.assertTrue(settings["engine_path"].endswith("engine"))

    def test_windows_picker_can_be_cancelled(self):
        completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with patch("agent_video.server.sys.platform", "win32"), \
             patch("agent_video.server.shutil.which", return_value="powershell.exe"), \
             patch("agent_video.server.subprocess.run", return_value=completed):
            self.assertEqual(self.app.pick_video_file(), {"cancelled": True})

    def test_windows_folder_picker_returns_directory(self):
        encoded = base64.b64encode(str(self.root).encode("utf-8")).decode("ascii")
        completed = subprocess.CompletedProcess([], 0, stdout=encoded + "\n", stderr="")
        with patch("agent_video.server.sys.platform", "win32"), \
             patch("agent_video.server.shutil.which", return_value="powershell.exe"), \
             patch("agent_video.server.subprocess.run", return_value=completed) as run:
            result = self.app.pick_file("dir")

        self.assertFalse(result["cancelled"])
        self.assertEqual(Path(result["path"]), self.root.resolve())
        self.assertIn("FolderBrowserDialog", run.call_args.args[0][-1])

    def test_macos_picker_still_returns_video_path(self):
        completed = subprocess.CompletedProcess([], 0, stdout=str(self.video) + "\n", stderr="")
        with patch("agent_video.server.sys.platform", "darwin"), \
             patch("agent_video.server.subprocess.run", return_value=completed):
            result = self.app.pick_video_file()

        self.assertEqual(result["path"], str(self.video.resolve()))
        self.assertEqual(result["name"], "中文素材")

    def test_other_platforms_get_a_clear_error(self):
        with patch("agent_video.server.sys.platform", "linux"):
            with self.assertRaisesRegex(ValueError, "Windows 和 macOS"):
                self.app.pick_video_file()


class JobApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.video = self.root / "demo.mp4"
        self.video.write_bytes(b"data")
        self.app = Application(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_job_defaults_title_and_enqueues(self):
        job = self.app.create_job({"source_path": str(self.video)})
        self.assertEqual(job["title"], "demo")
        self.assertEqual(job["status"], "queued")
        self.assertEqual(job["target_seconds"], "70-90")
        self.assertEqual([stage["stage_id"] for stage in job["stages"]],
                         ["asr", "filter", "judge", "order", "render"])

    def test_create_job_stores_custom_target_seconds(self):
        job = self.app.create_job({"source_path": str(self.video), "target_min": 60, "target_max": 80})
        self.assertEqual(job["target_seconds"], "60-80")

    def test_create_job_validates_target_seconds(self):
        with self.assertRaisesRegex(ValueError, "最长时长不能小于最短时长"):
            self.app.create_job({"source_path": str(self.video), "target_min": 100, "target_max": 50})

    def test_create_job_requires_existing_source(self):
        with self.assertRaisesRegex(ValueError, "素材文件不存在"):
            self.app.create_job({"source_path": str(self.root / "missing.mp4")})

    def test_legacy_fields_are_ignored(self):
        job = self.app.create_job({"source_path": str(self.video), "products": ["衣服"],
                                   "brief": "x", "delivery_mode": "segments"})
        self.assertEqual(job["title"], "demo")
        self.assertEqual(job["target_seconds"], "70-90")

    def test_deliverable_folder_opened_when_present(self):
        job = self.app.create_job({"title": "成片文件夹", "source_path": str(self.video)})
        job_id = job["id"]
        stored = self.app.store.get_job(job_id)
        folder = Path(stored["workspace"]) / "deliverables"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "final.mp4").write_bytes(b"mp4")

        info = self.app.deliverable_info(stored)
        self.assertTrue(info["exists"])
        self.assertEqual(Path(info["folder"]), folder)
        target_mock = (patch("agent_video.server.os.startfile", create=True)
                       if sys.platform == "win32" else patch("agent_video.server.subprocess.run"))
        with target_mock as opener:
            result = self.app.open_deliverable_folder(job_id)

        self.assertTrue(result["opened"])
        self.assertEqual(Path(result["folder"]), folder)
        if sys.platform == "win32":
            opener.assert_called_once_with(str(folder))
        else:
            opener.assert_called_once()

    def test_deliverable_info_matches_custom_and_legacy_names(self):
        job = self.app.create_job({"title": "伯恩夫人0926", "source_path": str(self.video)})
        stored = self.app.store.get_job(job["id"])
        folder = Path(stored["workspace"]) / "deliverables"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "伯恩夫人0926.mp4").write_bytes(b"new")
        (folder / "final.mp4").write_bytes(b"old")

        info = self.app.deliverable_info(stored)
        self.assertTrue(info["exists"])
        names = {Path(item["path"]).name for item in info["deliverables"]}
        self.assertIn("伯恩夫人0926.mp4", names)
        self.assertIn("final.mp4", names)

    def test_create_job_persists_export_dir_and_remembers_default(self):
        export_dir = self.root / "exports"
        job = self.app.create_job({"source_path": str(self.video), "title": "导出位置",
                                   "export_dir": str(export_dir)})
        stored = self.app.store.get_job(job["id"])
        self.assertEqual(stored["export_dir"], str(export_dir.resolve()))
        self.assertTrue(export_dir.is_dir())
        self.assertEqual(self.app.store.get_setting("export_dir"),
                         str(export_dir.resolve()))
        self.assertEqual(self.app.settings()["export_dir"], str(export_dir.resolve()))

    def test_create_job_uses_remembered_export_dir_when_unspecified(self):
        export_dir = self.root / "remembered"
        self.app.create_job({"source_path": str(self.video), "export_dir": str(export_dir)})
        job = self.app.create_job({"source_path": str(self.video)})
        stored = self.app.store.get_job(job["id"])
        self.assertEqual(stored["export_dir"], str(export_dir.resolve()))

    def test_create_job_rejects_export_path_that_is_a_file(self):
        with self.assertRaisesRegex(ValueError, "不是文件夹"):
            self.app.create_job({"source_path": str(self.video),
                                 "export_dir": str(self.video)})

    def test_deliverable_info_reports_export_folder(self):
        export_dir = self.root / "exports"
        job = self.app.create_job({"source_path": str(self.video), "title": "导出",
                                   "export_dir": str(export_dir)})
        stored = self.app.store.get_job(job["id"])
        export_dir.mkdir(parents=True, exist_ok=True)
        (export_dir / "导出.mp4").write_bytes(b"mp4")

        info = self.app.deliverable_info(stored)
        self.assertEqual(Path(info["export_folder"]), export_dir.resolve())
        self.assertIn("导出.mp4",
                      {Path(item["path"]).name for item in info["exported"]})

    def test_create_job_stores_product_name_and_export_mode(self):
        job = self.app.create_job({"source_path": str(self.video), "title": "商品",
                                   "product_name": "毛衣", "export_mode": "segments"})
        stored = self.app.store.get_job(job["id"])
        self.assertEqual(stored["product_name"], "毛衣")
        self.assertEqual(stored["export_mode"], "segments")

    def test_create_job_defaults_export_mode_merge(self):
        job = self.app.create_job({"source_path": str(self.video)})
        stored = self.app.store.get_job(job["id"])
        self.assertEqual(stored["export_mode"], "merge")
        self.assertIsNone(stored["product_name"])

    def test_create_job_rejects_unknown_export_mode(self):
        with self.assertRaisesRegex(ValueError, "输出形态"):
            self.app.create_job({"source_path": str(self.video), "export_mode": "both"})

    def test_open_deliverable_folder_requires_existing_folder(self):
        job = self.app.create_job({"title": "未出片", "source_path": str(self.video)})
        target_mock = (patch("agent_video.server.os.startfile", create=True)
                       if sys.platform == "win32" else patch("agent_video.server.subprocess.run"))
        with target_mock as opener:
            with self.assertRaisesRegex(ValueError, "尚未生成"):
                self.app.open_deliverable_folder(job["id"])
        opener.assert_not_called()

    def test_job_clauses_merges_s2_and_s3_verdicts(self):
        job_id = self.app.create_job({"title": "核验", "source_path": str(self.video)})["id"]
        workspace = Path(self.app.store.get_job(job_id)["workspace"])
        timeline = [
            {"id": 0, "start": 0.0, "end": 1.0, "text": "第一句", "usable": False,
             "reason": "场控引导语", "order": None},
            {"id": 1, "start": 1.0, "end": 2.0, "text": "第二句", "usable": True,
             "reason": "mock", "order": 0},
            {"id": 2, "start": 2.0, "end": 3.0, "text": "上链接", "usable": False,
             "reason": "hard_vocab", "order": None},
        ]
        filtered = [
            {"id": 0, "start": 0.0, "end": 1.0, "text": "第一句", "usable": True, "reason": ""},
            {"id": 1, "start": 1.0, "end": 2.0, "text": "第二句", "usable": True, "reason": ""},
            {"id": 2, "start": 2.0, "end": 3.0, "text": "上链接", "usable": False,
             "reason": "hard_vocab"},
        ]
        (workspace / "timeline.json").write_text(
            json.dumps({"clauses": timeline}, ensure_ascii=False), encoding="utf-8")
        (workspace / "clauses.filtered.json").write_text(
            json.dumps({"clauses": filtered}, ensure_ascii=False), encoding="utf-8")

        data = self.app.job_clauses(job_id)
        self.assertTrue(data["ready"])
        self.assertEqual(data["counts"], {"total": 3, "s2_passed": 2, "s2_rejected": 1,
                                          "usable": 1, "rejected_by_s3": 1, "s3_pending": 0,
                                          "s4_selected": 1, "s4_rejected": 0})
        by_id = {c["id"]: c for c in data["clauses"]}
        self.assertTrue(by_id[0]["s2_usable"])
        self.assertFalse(by_id[0]["usable"])
        self.assertEqual(by_id[0]["reason"], "场控引导语")
        self.assertEqual(by_id[2]["s2_reason"], "hard_vocab")
        self.assertEqual(by_id[1]["order"], 0)

    def test_job_clauses_pending_partial_and_s4_results(self):
        from agent_video.pipeline.judge_progress import progress_writer
        job_id = self.app.create_job({"title": "实时核验", "source_path": str(self.video)})["id"]
        workspace = Path(self.app.store.get_job(job_id)["workspace"])
        rows = [{"id": i, "start": i, "end": i + 1, "text": f"句子{i}",
                 "usable": True, "reason": ""} for i in range(3)]
        (workspace / "clauses.filtered.json").write_text(json.dumps({"clauses": rows}), encoding="utf-8")
        (workspace / "timeline.json").write_text(json.dumps({"clauses": rows}), encoding="utf-8")
        data = self.app.job_clauses(job_id)
        self.assertEqual(data["counts"]["s3_pending"], 3)
        self.assertEqual(data["counts"]["rejected_by_s3"], 0)
        self.assertTrue(all(c["usable"] is None for c in data["clauses"]))
        publish = progress_writer(workspace)
        publish({1: {"id": 1, "usable": False, "reason": "场控"}})
        data = self.app.job_clauses(job_id)
        self.assertEqual(data["counts"]["s3_pending"], 2)
        self.assertEqual(data["counts"]["rejected_by_s3"], 1)
        publish({0: {"id": 0, "usable": True}, 2: {"id": 2, "usable": True}})
        rows[1].update(usable=False, reason="场控")
        rows[0]["order"] = 0
        (workspace / "timeline.json").write_text(json.dumps({"clauses": rows}), encoding="utf-8")
        (workspace / "order.json").write_text(json.dumps({"ordered_ids": [0]}), encoding="utf-8")
        data = self.app.job_clauses(job_id)
        self.assertEqual(data["counts"]["s4_selected"], 1)
        self.assertEqual(data["counts"]["s4_rejected"], 1)
        # Rerunning S3 must hide historical verdicts and S4 results.
        publish = progress_writer(workspace)
        data = self.app.job_clauses(job_id)
        self.assertEqual(data["counts"]["s3_pending"], 3)
        self.assertEqual(data["counts"]["rejected_by_s3"], 0)
        self.assertEqual(data["counts"]["s4_selected"], 0)

    def test_job_clauses_handles_missing_job_or_artifacts(self):
        with self.assertRaises(KeyError):
            self.app.job_clauses("does-not-exist")
        job_id = self.app.create_job({"title": "空", "source_path": str(self.video)})["id"]
        self.assertFalse(self.app.job_clauses(job_id)["ready"])

    def test_server_job_restart_and_delete(self):
        job_id = self.app.create_job({"title": "测试API", "source_path": str(self.video)})["id"]

        res_restart = self.app.invoke_tool("restart_video_job", {"job_id": job_id})
        self.assertTrue(res_restart["restarted"])
        self.assertEqual(self.app.store.get_job(job_id)["status"], "queued")

        res_delete = self.app.invoke_tool("delete_video_job", {"job_id": job_id})
        self.assertTrue(res_delete["deleted"])
        self.assertIsNone(self.app.store.get_job(job_id))

    def test_retry_tool_requeues_job(self):
        job_id = self.app.create_job({"title": "重试", "source_path": str(self.video)})["id"]
        result = self.app.invoke_tool("retry_video_job", {"job_id": job_id})
        self.assertTrue(result["queued"])
        self.assertEqual(self.app.store.get_job(job_id)["status"], "queued")

    def test_retry_preserves_s1_cache_while_restart_cleans_all(self):
        job = self.app.create_job({"title": "缓存测试", "source_path": str(self.video)})
        job_id = job["id"]
        workspace = Path(job["workspace"])
        clauses_file = workspace / "clauses.json"
        clauses_file.write_text("{}", encoding="utf-8")
        extra_file = workspace / "final.mp4"
        extra_file.write_text("dummy", encoding="utf-8")
        historical_video = workspace / "deliverables" / "final.mp4"
        historical_video.parent.mkdir(parents=True)
        historical_video.write_bytes(b"history")

        # retry: 保留 clauses.json，清理 final.mp4
        self.app.invoke_tool("retry_video_job", {"job_id": job_id})
        self.assertTrue(clauses_file.exists())
        self.assertFalse(extra_file.exists())
        self.assertEqual(historical_video.read_bytes(), b"history")

        # restart: 完全清空目录
        self.app.invoke_tool("restart_video_job", {"job_id": job_id})
        self.assertFalse(clauses_file.exists())
        self.assertFalse(extra_file.exists())

    def test_rerun_s2_preserves_s1_and_historical_video_but_clears_downstream(self):
        job = self.app.create_job({"title": "单节点", "source_path": str(self.video)})
        job_id = job["id"]
        workspace = Path(job["workspace"])
        files = {
            "clauses.json": "s1",
            "clauses.filtered.json": "s2",
            "clauses.judged.json": "s3",
            "order.json": "s4",
        }
        for name, value in files.items():
            (workspace / name).write_text(value, encoding="utf-8")
        video = workspace / "deliverables" / "final.mp4"
        video.parent.mkdir(parents=True)
        video.write_bytes(b"old-video")
        for stage_id in ("asr", "filter", "judge", "order", "render"):
            self.app.store.update_stage(job_id, stage_id, status="succeeded")
        self.app.store.update_job(job_id, status="completed")

        self.app.runner.rerun_stage(job_id, "filter")

        updated = self.app.store.get_job(job_id)
        self.assertEqual(updated["run_stage"], "filter")
        self.assertEqual(updated["status"], "queued")
        self.assertEqual(updated["stages"][0]["status"], "succeeded")
        self.assertTrue(all(stage["status"] == "pending" for stage in updated["stages"][1:]))
        self.assertEqual((workspace / "clauses.json").read_text(encoding="utf-8"), "s1")
        self.assertFalse((workspace / "clauses.filtered.json").exists())
        self.assertFalse((workspace / "clauses.judged.json").exists())
        self.assertFalse((workspace / "order.json").exists())
        self.assertEqual(video.read_bytes(), b"old-video")

    def test_cloud_server_persists_without_credentials(self):
        self.app.update_settings({"cloud_server": "http://192.168.1.240:8088/"})
        reopened = Application(self.root)
        self.assertEqual(reopened.settings()["cloud_server"], "http://192.168.1.240:8088")
        with self.assertRaises(ValueError):
            self.app.update_settings({"cloud_server": "file:///tmp/server"})

    def test_update_settings_validates_ai_engine(self):
        self.assertEqual(self.app.update_settings({"ai_engine": "jev"})["ai_engine"], "jev")
        with self.assertRaisesRegex(ValueError, "ai_engine"):
            self.app.update_settings({"ai_engine": "gpt"})

    def test_settings_exposes_models_by_ai_provider(self):
        models = self.app.settings()["ai_models"]

        self.assertEqual(models["auto"], [{"id": "auto", "name": "自动选择"}])
        self.assertIn({"id": "gpt-6-astra", "name": "GPT-6 Astra"}, models["codex"])
        self.assertIn("glm-5.1", {model["id"] for model in models["workbuddy"]})
        self.assertEqual(models["opencode"][0]["id"], "auto")
        opencode_ids = {model["id"] for model in models["opencode"]}
        self.assertIn("opencode/deepseek-v4.1-flash-free", opencode_ids)
        self.assertIn("opencode/glm-5.3-flash-free", opencode_ids)

    def test_settings_exposes_live_antigravity_models_and_refresh(self):
        live_v1 = [
            ("auto", "默认配置"),
            ("gemini-4-neon-high", "Gemini Neon (High)"),
            ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
        ]
        live_v2 = [
            *live_v1,
            ("gemini-5-preview", "Gemini 5 Preview"),
        ]
        info_v1 = {"source": "cli", "count": len(live_v1), "cli_found": True, "confirmed": True}
        info_v2 = {"source": "cli", "count": len(live_v2), "cli_found": True, "confirmed": True}
        with patch("agent_video.server.workbuddy_model_catalog", return_value=[("auto", "自动选择")]) as wb_cat, \
                patch("agent_video.server.workbuddy_catalog_info", return_value={"source": "cli", "count": 1, "confirmed": True}), \
                patch("agent_video.server.antigravity_model_catalog", side_effect=[live_v1, live_v2]) as agy_cat, \
                patch("agent_video.server.antigravity_catalog_info", side_effect=[info_v1, info_v2]):
            initial = self.app.settings()
            self.assertEqual(initial["ai_models"]["antigravity"], [
                {"id": "auto", "name": "默认配置"},
                {"id": "gemini-4-neon-high", "name": "Gemini Neon (High)"},
                {"id": "claude-opus-5-5-high", "name": "Claude Opus 5.5 (High)"},
            ])
            self.assertEqual(initial["ai_model_catalogs"]["antigravity"], info_v1)
            agy_cat.assert_called_with(refresh=False)
            wb_cat.assert_called_with(refresh=False)

            refreshed = self.app.settings(refresh_models=True, refresh_provider="antigravity")
            self.assertIn({"id": "gemini-5-preview", "name": "Gemini 5 Preview"},
                          refreshed["ai_models"]["antigravity"])
            self.assertEqual(refreshed["ai_model_catalogs"]["antigravity"], info_v2)
            self.assertEqual(agy_cat.call_args.kwargs, {"refresh": True})
            self.assertEqual(wb_cat.call_args.kwargs, {"refresh": False})

    def test_settings_http_supports_antigravity_refresh_and_skip_models(self):
        import threading
        import urllib.request

        server = Server(("127.0.0.1", 0), self.app)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        base = f"http://127.0.0.1:{server.server_port}"

        with patch("agent_video.server.workbuddy_model_catalog", return_value=[("auto", "自动选择")]) as wb_cat, \
                patch("agent_video.server.workbuddy_catalog_info", return_value={"source": "cli", "count": 1, "confirmed": True}), \
                patch("agent_video.server.antigravity_model_catalog", return_value=[
                    ("auto", "默认配置"), ("gemini-4-neon-high", "Gemini Neon (High)"),
                ]) as agy_cat, \
                patch("agent_video.server.antigravity_catalog_info", return_value={
                    "source": "cli", "count": 2, "cli_found": True, "confirmed": True,
                }):
            with urllib.request.urlopen(f"{base}/api/settings?refresh_models=1&provider=antigravity") as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data["ai_models"]["antigravity"][1]["id"], "gemini-4-neon-high")
            self.assertEqual(data["ai_model_catalogs"]["antigravity"]["source"], "cli")
            agy_cat.assert_called_once_with(refresh=True)
            wb_cat.assert_called_once_with(refresh=False)

            with urllib.request.urlopen(f"{base}/api/settings?include_models=0") as resp:
                lite = json.loads(resp.read().decode("utf-8"))
            self.assertNotIn("ai_models", lite)
            self.assertEqual(agy_cat.call_count, 1)

    def test_test_ai_model_delegates_api_provider(self):
        with patch.object(self.app.ai_access, "test",
                          return_value={"ok": True, "message": "连接成功"}) as probe:
            result = self.app.test_ai_model({"provider": "api", "model": "gpt-x"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "api")
        self.assertEqual(result["message"], "连接成功")
        probe.assert_called_once()

    def test_test_ai_model_surfaces_cli_probe_result(self):
        with patch("agent_video.pipeline.ai.probe_provider",
                   return_value={"ok": True, "provider": "opencode", "model": "auto",
                                 "message": "opencode · auto 调用成功（1.0s）"}) as probe:
            result = self.app.test_ai_model({"provider": "opencode", "model": "auto"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["provider"], "opencode")
        probe.assert_called_once_with(provider="opencode", model="auto")

    def test_test_ai_model_raises_readable_error(self):
        with patch("agent_video.pipeline.ai.probe_provider",
                   side_effect=RuntimeError("opencode 不可用")):
            with self.assertRaisesRegex(ValueError, "opencode 不可用"):
                self.app.test_ai_model({"provider": "opencode", "model": "auto"})

    def test_inspect_and_create_timeline_job(self):
        draft_file = self.root / "draft_content.json"
        draft_content = {
            "materials": {"videos": [{"id": "v1", "path": str(self.video)}]},
            "tracks": [{
                "type": "video",
                "segments": [{
                    "id": "s1",
                    "material_id": "v1",
                    "source_timerange": {"start": 0, "duration": 60000000},
                    "target_timerange": {"start": 0, "duration": 60000000},
                }]
            }]
        }
        draft_file.write_text(json.dumps(draft_content, ensure_ascii=False), encoding="utf-8")

        # Test inspect
        inspect_res = self.app.inspect_timeline(str(draft_file))
        self.assertEqual(inspect_res["segment_count"], 1)
        self.assertEqual(inspect_res["timeline_duration"], 60.0)
        self.assertEqual(inspect_res["source_duration"], 60.0)

        # Test create timeline job
        saved_export = self.root / "saved-default-exports"
        self.app.store.set_setting("export_dir", str(saved_export))
        job = self.app.create_job({
            "job_type": "timeline",
            "timeline_path": str(draft_file),
            "title": "F家限定 / 时间线01 · 约 1 分钟",
            "target_min": 90,
            "target_max": 120,
            "export_dir": "",
            "product_name": "限定款",
            "export_mode": "segments",
        })
        self.assertEqual(job["job_type"], "timeline")
        self.assertEqual(job["title"], "F家限定 / 时间线01 · 约 1 分钟-V1")
        self.assertIsNotNone(job.get("timeline_meta"))
        self.assertEqual(job["timeline_meta"]["segment_count"], 1)
        self.assertEqual(job["target_seconds"], "90-120")
        self.assertEqual(job["export_dir"], str(saved_export.resolve()))
        self.assertEqual(job["product_name"], "限定款")
        self.assertEqual(job["export_mode"], "segments")

        # Verify virtual_timeline.json in workspace
        ws = Path(job["workspace"])
        vt_path = ws / "virtual_timeline.json"
        self.assertTrue(vt_path.is_file())
        vt_data = json.loads(vt_path.read_text(encoding="utf-8"))
        self.assertEqual(vt_data["segments"][0]["segment_id"], "片段1")

    def test_create_direct_job_backward_compatibility(self):
        job = self.app.create_job({"source_path": str(self.video)})
        self.assertEqual(job["job_type"], "direct")
        self.assertEqual(job["source_path"], str(self.video))
        self.assertIsNone(job.get("timeline_meta"))

    def test_create_remix_job_has_text_only_config(self):
        draft_file = self.root / "remix_draft.json"
        draft_file.write_text(json.dumps({
            "timeline_id": "collection-1",
            "title": "同款集合",
            "segments": [{
                "segment_id": "clip-1", "timeline_start": 0, "timeline_end": 5,
                "source_path": str(self.video), "source_start": 0, "source_end": 5,
                "speed": 1,
            }],
        }, ensure_ascii=False), encoding="utf-8")

        job = self.app.create_job({
            "job_type": "remix", "draft_path": str(draft_file),
            "dedupe_strength": "strict",
        })

        self.assertEqual(job["job_type"], "remix")
        self.assertEqual(job["title"], "同款集合_成片重组")
        self.assertEqual(job["target_seconds"], "")
        self.assertIsNone(job["product_name"])
        self.assertEqual(job["timeline_meta"]["remix"]["dedupe_strength"], "strict")
        config = json.loads((Path(job["workspace"]) / "remix_config.json").read_text(
            encoding="utf-8"))
        self.assertTrue(config["text_only"])
        self.assertFalse(config["check_product"])
        self.assertFalse(config["check_compliance"])
        self.assertFalse(config["dedupe_visual"])

        self.app.runner.restart(job["id"])
        restored = json.loads((Path(job["workspace"]) / "remix_config.json").read_text(
            encoding="utf-8"))
        self.assertEqual(restored["dedupe_strength"], "strict")
        self.assertTrue((Path(job["workspace"]) / "virtual_timeline.json").is_file())

    def test_timeline_job_version_naming_single_batch_and_direct_isolation(self):
        draft_file = self.root / "draft_content.json"
        draft_content = {
            "materials": {"videos": [{"id": "v1", "path": str(self.video)}]},
            "tracks": [{
                "type": "video",
                "segments": [{
                    "id": "s1",
                    "material_id": "v1",
                    "source_timerange": {"start": 0, "duration": 60000000},
                    "target_timerange": {"start": 0, "duration": 60000000},
                }]
            }]
        }
        draft_file.write_text(json.dumps(draft_content, ensure_ascii=False), encoding="utf-8")
        export_dir = self.root / "draft-exports"

        # Single draft auto_title: V1 and pro_cut get version suffixes, repeated runs increment
        v1_first = self.app.create_job({
            "job_type": "timeline", "pipeline_version": "v1",
            "draft_path": str(draft_file), "draft_name": "【伊丽莎白】素材",
            "auto_title": True, "export_dir": str(export_dir),
        })
        v1_second = self.app.create_job({
            "job_type": "timeline", "pipeline_version": "v1",
            "draft_path": str(draft_file), "draft_name": "【伊丽莎白】素材",
            "auto_title": True, "export_dir": str(export_dir),
        })
        pro_first = self.app.create_job({
            "job_type": "timeline", "pipeline_version": "pro_cut",
            "draft_path": str(draft_file), "draft_name": "【伊丽莎白】素材",
            "auto_title": True, "export_dir": str(export_dir),
        })
        pro_second = self.app.create_job({
            "job_type": "timeline", "pipeline_version": "pro_cut",
            "draft_path": str(draft_file), "draft_name": "【伊丽莎白】素材",
            "auto_title": True, "export_dir": str(export_dir),
        })
        self.assertRegex(v1_first["title"], r"^【伊丽莎白】素材\d{4}-V1$")
        self.assertEqual(v1_second["title"], f"{v1_first['title']}-1")
        self.assertRegex(pro_first["title"], r"^【伊丽莎白】素材\d{4}-爆款精剪$")
        self.assertEqual(pro_second["title"], f"{pro_first['title']}-1")

        # Batch drafts under pro_cut and v1
        batch_pro = [
            self.app.create_job({
                "job_type": "timeline", "pipeline_version": "pro_cut",
                "draft_path": str(draft_file), "draft_name": name,
                "auto_title": True, "export_dir": str(export_dir),
            })["title"]
            for name in ("草稿甲", "草稿乙")
        ]
        self.assertTrue(all(t.endswith("-爆款精剪") for t in batch_pro))

        # Other versions remain unchanged (no version suffix)
        for ver in ("v2", "v3", "clean_cut"):
            other = self.app.create_job({
                "job_type": "timeline", "pipeline_version": ver,
                "draft_path": str(draft_file), "draft_name": f"其他版本_{ver}",
                "auto_title": True, "export_dir": str(export_dir),
            })
            self.assertRegex(other["title"], rf"^其他版本_{ver}\d{{4}}$")

        # Explicit title: no duplicate suffix, replaces opposite version suffix
        no_dup_v1 = self.app.create_job({
            "job_type": "timeline", "pipeline_version": "v1",
            "draft_path": str(draft_file), "title": "自定义素材V1",
            "export_dir": str(export_dir),
        })
        self.assertEqual(no_dup_v1["title"], "自定义素材V1")
        switched_to_pro = self.app.create_job({
            "job_type": "timeline", "pipeline_version": "pro_cut",
            "draft_path": str(draft_file), "title": "自定义素材-V1",
            "export_dir": str(export_dir),
        })
        self.assertEqual(switched_to_pro["title"], "自定义素材-爆款精剪")
        no_dup_pro = self.app.create_job({
            "job_type": "timeline", "pipeline_version": "pro_cut",
            "draft_path": str(draft_file), "title": "自定义素材爆款精剪",
            "export_dir": str(export_dir),
        })
        self.assertEqual(no_dup_pro["title"], "自定义素材爆款精剪")

        # Direct jobs are NOT given draft version suffixes
        direct_v1 = self.app.create_job({
            "source_path": str(self.video), "title": "直播直出", "pipeline_version": "v1",
        })
        direct_pro = self.app.create_job({
            "source_path": str(self.video), "title": "直播直出", "pipeline_version": "pro_cut",
        })
        self.assertEqual(direct_v1["title"], "直播直出")
        self.assertEqual(direct_pro["title"], "直播直出")


class JianyingDraftLibraryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.app = Application(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_update_requires_folder_or_note(self):
        with self.assertRaisesRegex(ValueError, "文件夹或备注"):
            self.app.update_jianying_draft("draft-a", {})

    def test_update_draft_persists_and_returns_folders(self):
        result = self.app.update_jianying_draft("draft-a", {"folder": "服装", "note": "已发布"})

        self.assertEqual(result["folder"], "服装")
        self.assertEqual(result["note"], "已发布")
        self.assertIn("服装", result["folders"])
        self.assertTrue(self.app.jianying_library_path.is_file())

    def test_listing_injects_folder_and_note(self):
        self.app.update_jianying_draft("draft-a", {"folder": "服装", "note": "已发布"})
        drafts = [{"id": "draft-a", "name": "米兰", "cover_path": None}]
        with patch("agent_video.jianying.list_jianying_drafts", return_value=drafts):
            payload = self.app.list_jianying_drafts()

        self.assertEqual(payload["folders"], ["服装"])
        self.assertEqual(payload["drafts"][0]["folder"], "服装")
        self.assertEqual(payload["drafts"][0]["note"], "已发布")

    def test_counts_outputs_by_source_across_versions_and_titles(self):
        draft_root = self.root / "draft-a"
        for version, count, status in [("v1", 2, "completed"), ("v2", 1, "completed"),
                                       ("v3", 0, "queued"), ("v1", 0, "failed")]:
            job_id = self.app.store.create_job(
                title="任意改名", source_path="时间线", workspace=str(self.root / version),
                job_type="timeline", pipeline_version=version,
                timeline_meta={"draft_path": str(draft_root / "Timelines" / version / "draft_content.json")})
            for _ in range(count):
                self.app.store.bump_edit_count(job_id)
            self.app.store.update_job(job_id, status=status)
            if count:
                self.app.store.delete_job(job_id)
        other = self.app.store.create_job(
            title="任意改名", source_path="时间线", workspace=str(self.root / "other"),
            job_type="timeline", timeline_meta={"draft_path": str(self.root / "draft-ab" / "draft_content.json")})
        self.app.store.bump_edit_count(other)
        drafts = [{"id": "a", "name": "改名后的素材", "path": str(draft_root), "cover_path": None},
                  {"id": "b", "name": "未剪辑素材", "path": str(self.root / "unused"), "cover_path": None}]
        with patch("agent_video.jianying.list_jianying_drafts", return_value=drafts):
            result = self.app.list_jianying_drafts()["drafts"]
        self.assertEqual(result[0]["edit_count"], 3)
        self.assertEqual(result[0]["active_job_count"], 1)
        self.assertEqual(result[1]["edit_count"], 0)

    def test_listing_defaults_blank_when_unassigned(self):
        drafts = [{"id": "draft-b", "name": "未整理", "cover_path": None}]
        with patch("agent_video.jianying.list_jianying_drafts", return_value=drafts):
            payload = self.app.list_jianying_drafts()

        self.assertEqual(payload["folders"], [])
        self.assertEqual(payload["drafts"][0]["folder"], "")
        self.assertEqual(payload["drafts"][0]["note"], "")

    def test_listing_provides_versioned_suggested_titles(self):
        drafts = [{"id": "draft-c", "name": "【伊丽莎白】素材", "cover_path": None}]
        with patch("agent_video.jianying.list_jianying_drafts", return_value=drafts):
            payload = self.app.list_jianying_drafts()
        item = payload["drafts"][0]
        self.assertTrue(item["suggested_title"].endswith("-V1"))
        self.assertEqual(item["suggested_titles"]["v1"], item["suggested_title"])
        self.assertTrue(item["suggested_titles"]["pro_cut"].endswith("-爆款精剪"))
        self.assertFalse(item["suggested_titles"]["v2"].endswith("-V1"))
        self.assertFalse(item["suggested_titles"]["v3"].endswith("-V1"))
        self.assertFalse(item["suggested_titles"]["clean_cut"].endswith("-V1"))


if __name__ == "__main__":
    unittest.main()

