# -*- coding: utf-8 -*-
"""人工剪辑成品 AI 终审（方案 B）单元测试与 HTTP 联调测试。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from agent_video.review.prompt import parse_review_response
from agent_video.review.service import ReviewService, run_compliance_sweep
from agent_video.review.store import ReviewStore, compute_file_fingerprint
from agent_video.review.watcher import ReviewFolderWatcher, is_supported_video
from agent_video.server import Application, Server


def _make_fake_transcript(compliance_text: str | None = None):
    sentences = [
        {"start": 0.0, "end": 3.0, "text": "姐妹们看这件羊毛大衣的显瘦版型"},
        {"start": 3.0, "end": 14.5, "text": "这个面料质感特别细腻上身完全不压个子而且通勤约会都很百搭大家一定要仔细看细节"},
    ]
    words = [
        {"s": 0.0, "e": 1.5, "w": "姐妹们看这件"},
        {"s": 1.5, "e": 3.0, "w": "羊毛大衣的显瘦版型"},
        {"s": 3.0, "e": 8.5, "w": "这个面料质感特别细腻上身完全不压个子，"},
        {"s": 8.5, "e": 14.5, "w": "而且通勤约会都很百搭大家一定要仔细看细节"},
    ]
    if compliance_text:
        sentences.append({"start": 14.5, "end": 18.0, "text": compliance_text})
        words.append({"s": 14.5, "e": 18.0, "w": compliance_text})
    return sentences, words


class ReviewStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = ReviewStore(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_config_persistence_and_defaults(self):
        cfg = self.store.load_config()
        self.assertFalse(cfg["watch_enabled"])
        self.assertEqual(cfg["watch_dir"], "")
        self.assertTrue(cfg["watch_only_new"])
        self.assertTrue(cfg["enable_compliance"])

        saved = self.store.save_config({
            "watch_enabled": True,
            "watch_dir": str(self.root),
            "watch_only_new": False,
            "enable_compliance": False,
            "poll_interval_sec": 5,
        })
        self.assertTrue(saved["watch_enabled"])
        self.assertFalse(saved["watch_only_new"])
        self.assertFalse(saved["enable_compliance"])
        self.assertEqual(saved["poll_interval_sec"], 5)

        reloaded = ReviewStore(self.root).load_config()
        self.assertEqual(reloaded, saved)

    def test_history_fingerprint_dedup_and_asr_cache(self):
        video = self.root / "成品A.mp4"
        video.write_bytes(b"0123456789abcdef")
        size, mtime_ns, fp = compute_file_fingerprint(video)

        item = self.store.create_item(
            file_path=video,
            fingerprint=fp,
            file_size=size,
            file_mtime_ns=mtime_ns,
            source="manual",
            enable_compliance=True,
            status="done",
        )
        self.assertTrue(self.store.has_reviewed_fingerprint(video, fp))
        found = self.store.find_by_fingerprint(video, fp)
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], item["id"])

        # 失败记录不应阻止再次提交
        self.store.update_item(item["id"], status="failed", error="boom")
        self.assertFalse(self.store.has_reviewed_fingerprint(video, fp))
        self.assertIsNotNone(self.store.find_by_fingerprint(video, fp, include_failed=True))

        # 修改文件内容后指纹变化，不再命中旧指纹
        video.write_bytes(b"0123456789abcdef_v2")
        _, _, fp2 = compute_file_fingerprint(video)
        self.assertNotEqual(fp, fp2)
        self.assertFalse(self.store.has_reviewed_fingerprint(video, fp2))

        # ASR 缓存按指纹存取
        self.store.save_asr_cache(
            video,
            fp2,
            duration_sec=18.5,
            clauses=[{"id": 0, "start_ms": 0, "end_ms": 3000, "text": "测试句子"}],
            long_segments=[],
        )
        cached = self.store.get_asr_cache(video, fp2)
        self.assertIsNotNone(cached)
        self.assertEqual(cached["duration_sec"], 18.5)
        self.assertIsNone(self.store.get_asr_cache(video, fp))

        # 删除历史记录
        self.assertTrue(self.store.delete_item(item["id"]))
        self.assertIsNone(self.store.get_item(item["id"]))


class ReviewWatcherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.watch_dir = self.root / "exports"
        self.watch_dir.mkdir()
        self.store = ReviewStore(self.root / "data")

    def tearDown(self):
        self.tmp.cleanup()

    def test_baseline_filter_and_stabilization_checks(self):
        existing = self.watch_dir / "old_export.mp4"
        existing.write_bytes(b"old-video-data")
        temp_file = self.watch_dir / "writing.mp4.part"
        temp_file.write_bytes(b"partial")
        hidden = self.watch_dir / ".hidden.mp4"
        hidden.write_bytes(b"hidden")

        self.assertTrue(is_supported_video(existing))
        self.assertFalse(is_supported_video(temp_file))
        self.assertFalse(is_supported_video(hidden))

        enqueued: list[str] = []
        watcher = ReviewFolderWatcher(
            self.store,
            on_ready_file=lambda p: enqueued.append(p),
            required_stable_checks=2,
        )
        watcher.apply_config(
            {
                "watch_enabled": True,
                "watch_dir": str(self.watch_dir),
                "watch_only_new": True,
                "poll_interval_sec": 1,
            },
            start_thread=False,
        )

        # 基线里的旧文件不应触发入队
        self.assertEqual(watcher.poll_once(), [])
        self.assertEqual(enqueued, [])

        # 新导出视频仍在写入（大小持续增长）→ 不应提前触发
        new_video = self.watch_dir / "new_export.mp4"
        new_video.write_bytes(b"chunk1")
        self.assertEqual(watcher.poll_once(), [])  # 首次发现，stable=0
        new_video.write_bytes(b"chunk1-chunk2")
        self.assertEqual(watcher.poll_once(), [])  # 大小变化，重置 stable=0
        self.assertEqual(watcher.poll_once(), [])  # 稳定第 1 次，stable=1
        ready = watcher.poll_once()                # 稳定第 2 次，达到阈值触发入队
        self.assertEqual(len(ready), 1)
        self.assertEqual(Path(ready[0]).name, "new_export.mp4")
        self.assertEqual(len(enqueued), 1)

        # 再次轮询同一未变文件不应重复触发
        self.assertEqual(watcher.poll_once(), [])
        self.assertEqual(len(enqueued), 1)


class ReviewComplianceAndPromptTest(unittest.TestCase):
    def test_compliance_hits_force_non_pass_and_merge_action_items(self):
        clauses = [
            {
                "id": 0,
                "start": 0.0,
                "end": 3.0,
                "start_ms": 0,
                "end_ms": 3000,
                "duration_sec": 3.0,
                "timecode": "00:00-00:03",
                "text": "这件羊毛大衣版型非常显瘦",
                "is_long": False,
            },
            {
                "id": 1,
                "start": 3.0,
                "end": 6.5,
                "start_ms": 3000,
                "end_ms": 6500,
                "duration_sec": 3.5,
                "timecode": "00:03-00:06",
                "text": "今天直播间全网最低只要199元拍一发二赶紧去抢",
                "is_long": False,
            },
        ]
        hits = run_compliance_sweep(clauses)
        self.assertGreaterEqual(len(hits), 1)
        self.assertEqual(hits[0]["start_ms"], 3000)

        # 即使 AI 误判为 pass 高分，确定性规则护栏也必须降级并合并合规 critical 修改项
        ai_pass_payload = {
            "verdict": "pass",
            "overall_score": 95,
            "one_line_summary": "整体节奏很好",
            "dimension_scores": {
                "structure": {"score": 92, "comment": "开头抓人"},
                "order": {"score": 90, "comment": "顺序自然"},
                "copywriting": {"score": 94, "comment": "卖点紧凑"},
                "compliance": {"score": 96, "comment": "无问题"},
            },
            "hook_analysis": {
                "current_hook_comment": "开头明确",
                "better_hook_candidate": {"timecode": "", "quote": "", "reason": ""},
            },
            "action_items": [],
            "reorder_suggestion": "当前顺序顺畅",
        }
        parsed = parse_review_response(
            ai_pass_payload,
            clauses=clauses,
            compliance_hits=hits,
            long_segments=[],
            enable_compliance=True,
        )
        self.assertNotEqual(parsed["verdict"], "pass")
        self.assertLessEqual(parsed["overall_score"], 75)
        self.assertLessEqual(parsed["dimension_scores"]["compliance"]["score"], 45)
        comp_actions = [a for a in parsed["action_items"] if a["category"] == "合规" and a["severity"] == "critical"]
        self.assertGreaterEqual(len(comp_actions), 1)
        self.assertEqual(comp_actions[0]["start_ms"], 3000)

    def test_prompt_parser_markdown_fence_and_fallback(self):
        clauses = [
            {
                "id": 0,
                "start_ms": 0,
                "end_ms": 4000,
                "duration_sec": 4.0,
                "timecode": "00:00-00:04",
                "text": "第一句台词",
            },
            {
                "id": 1,
                "start_ms": 4000,
                "end_ms": 16000,
                "duration_sec": 12.0,
                "timecode": "00:04-00:16",
                "text": "超长第二句台词",
            },
        ]
        long_segments = [
            {
                "start_ms": 4000,
                "end_ms": 16000,
                "duration_sec": 12.0,
                "timecode": "00:04-00:16",
                "text": "超长第二句台词",
                "clause_ids": [1],
            }
        ]

        fenced = """这里是终审说明：
```json
{
  "verdict": "微调后发",
  "overall_score": 78,
  "one_line_summary": "中段偏长，剪掉铺垫即可发布",
  "dimension_scores": {
    "structure": {"score": 76, "comment": "中段超长"},
    "order": {"score": 80, "comment": "顺序顺畅"},
    "copywriting": {"score": 79, "comment": "卖点较密"},
    "compliance": {"score": 100, "comment": "无违规"}
  },
  "hook_analysis": {
    "current_hook_comment": "开场尚可",
    "better_hook_candidate": {"timecode": "00:08-00:10", "quote": "高光句", "reason": "更有冲击力"}
  },
  "action_items": [
    {"severity": "warning", "category": "节奏", "timecode": "00:04-00:16", "quote": "超长第二句台词", "issue": "超过10秒", "suggestion": "裁剪铺垫"}
  ],
  "reorder_suggestion": "将 00:08 提到开头"
}
```"""
        parsed = parse_review_response(
            fenced,
            clauses=clauses,
            compliance_hits=[],
            long_segments=long_segments,
        )
        self.assertEqual(parsed["verdict"], "minor_fix")
        self.assertEqual(parsed["overall_score"], 78)
        self.assertEqual(parsed["hook_analysis"]["better_hook_candidate"]["start_ms"], 8000)
        self.assertEqual(parsed["action_items"][0]["start_ms"], 4000)

        # 完全无法解析的垃圾输出应触发安全兜底而非抛异常
        fallback = parse_review_response(
            "not valid json at all!!!",
            clauses=clauses,
            compliance_hits=[],
            long_segments=long_segments,
        )
        self.assertTrue(fallback.get("degraded"))
        self.assertEqual(fallback["verdict"], "minor_fix")
        self.assertGreaterEqual(len(fallback["action_items"]), 1)
        self.assertEqual(fallback["action_items"][0]["category"], "节奏")


class ReviewHttpApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.video_dir = self.root / "clips"
        self.video_dir.mkdir()
        self.video_a = self.video_dir / "成品01.mp4"
        self.video_a.write_bytes(b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ" * 4)
        self.video_b = self.video_dir / "成品02.mp4"
        self.video_b.write_bytes(b"VIDEO_B_PAYLOAD_CONTENT_1234567890")

        self.app = Application(self.root)
        self.ai_calls = 0

        def fake_transcribe(media: str, _workdir: str):
            if "成品02" in media:
                return _make_fake_transcript("今天直播间全网最低只要99元赶紧拍")
            return _make_fake_transcript(None)

        def fake_ai(_model: str, _prompt: str, _schema: dict, _timeout: int):
            self.ai_calls += 1
            return {
                "verdict": "pass",
                "overall_score": 88,
                "one_line_summary": "成片卖点清晰，可直接发",
                "dimension_scores": {
                    "structure": {"score": 86, "comment": "前3秒抓人"},
                    "order": {"score": 88, "comment": "逻辑顺畅"},
                    "copywriting": {"score": 89, "comment": "信息密度高"},
                    "compliance": {"score": 95, "comment": "表达合规"},
                },
                "hook_analysis": {
                    "current_hook_comment": "开头直观展示版型卖点",
                    "better_hook_candidate": {"timecode": "", "quote": "", "reason": ""},
                },
                "action_items": [
                    {
                        "severity": "tip",
                        "category": "节奏",
                        "start_ms": 3000,
                        "end_ms": 14500,
                        "timecode": "00:03-00:14",
                        "quote": "这个面料质感特别细腻",
                        "issue": "中段略长",
                        "suggestion": "剪掉冗余连接词压缩到 8 秒内",
                    }
                ],
                "reorder_suggestion": "当前顺序顺畅",
            }

        self.service = ReviewService(
            self.app.data_dir,
            transcriber=fake_transcribe,
            duration_prober=lambda _m: 18.0,
            ai_caller=fake_ai,
            start_worker=True,
            start_watcher=False,
        )
        self.app._review = self.service

        self.server = Server(("127.0.0.1", 0), self.app)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.service.close()
        self.server.shutdown()
        self.thread.join(timeout=3)
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, path: str, method: str = "GET", payload: dict | None = None, headers: dict | None = None):
        req_headers = {"X-LiveCut-Desktop": os.environ.get("LIVECUT_DESKTOP_TOKEN", "")}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        if headers:
            req_headers.update(headers)
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=req_headers)
        return urllib.request.urlopen(request)

    def test_full_review_http_endpoints_and_range_stream(self):
        # 1. Config GET/POST
        with self._req("/api/review/config") as resp:
            cfg = json.load(resp)
            self.assertTrue(cfg["enable_compliance"])
            self.assertFalse(cfg["watch_enabled"])

        with self._req(
            "/api/review/config",
            method="POST",
            payload={"watch_dir": str(self.video_dir), "watch_enabled": False, "enable_compliance": True},
        ) as resp:
            updated = json.load(resp)
            self.assertEqual(updated["watch_dir"], str(self.video_dir))

        # 2. Submit single video
        with self._req("/api/review/submit", method="POST", payload={"path": str(self.video_a)}) as resp:
            self.assertEqual(resp.status, 201)
            sub = json.load(resp)
            self.assertEqual(len(sub["submitted"]), 1)
            item_a_id = sub["submitted"][0]["id"]

        self.assertTrue(self.service.wait_idle(timeout=5.0))

        # 3. Duplicate submit skipped by fingerprint
        with self._req("/api/review/submit", method="POST", payload={"path": str(self.video_a)}) as resp:
            dup = json.load(resp)
            self.assertEqual(len(dup["submitted"]), 0)
            self.assertEqual(len(dup["skipped"]), 1)
            self.assertEqual(dup["skipped"][0]["existing_id"], item_a_id)

        # 4. Scan folder auto_enqueue picks up only unreviewed video_b
        with self._req(
            "/api/review/scan-folder",
            method="POST",
            payload={"folder": str(self.video_dir), "auto_enqueue": True},
        ) as resp:
            scan = json.load(resp)
            self.assertEqual(scan["total"], 2)
            self.assertEqual(scan["unreviewed"], 1)
            self.assertEqual(len(scan["enqueued"]), 1)
            item_b_id = scan["enqueued"][0]["id"]

        self.assertTrue(self.service.wait_idle(timeout=5.0))

        # 5. List & Status
        with self._req("/api/review/list") as resp:
            listing = json.load(resp)
            self.assertEqual(listing["counts"]["all"], 2)
            self.assertEqual(listing["counts"]["pass"], 1)

        with self._req("/api/review/status") as resp:
            st = json.load(resp)
            self.assertEqual(st["counts"]["done"], 2)
            self.assertEqual(st["queue_length"], 0)

        # 6. Detail checks (item_b has compliance hit so verdict must NOT be pass)
        with self._req(f"/api/review/detail/{item_b_id}") as resp:
            detail_b = json.load(resp)
            self.assertEqual(detail_b["status"], "done")
            self.assertNotEqual(detail_b["result"]["verdict"], "pass")
            self.assertGreaterEqual(len(detail_b["compliance_hits"]), 1)

        # 7. Range video streaming (206 Partial Content + full 200)
        with self._req(f"/api/review/video/{item_a_id}", headers={"Range": "bytes=0-15"}) as resp:
            self.assertEqual(resp.status, 206)
            self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
            self.assertTrue((resp.headers.get("Content-Range") or "").startswith("bytes 0-15/"))
            body = resp.read()
            self.assertEqual(body, b"0123456789ABCDEF")

        with self._req(f"/api/review/video/{item_a_id}") as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(), self.video_a.read_bytes())

        # 8. Retry reuses ASR cache and reruns AI
        calls_before = self.ai_calls
        with self._req(f"/api/review/retry/{item_a_id}", method="POST", payload={}) as resp:
            self.assertEqual(resp.status, 200)
        self.assertTrue(self.service.wait_idle(timeout=5.0))
        self.assertEqual(self.ai_calls, calls_before + 1)

        # 9. Open folder (mocked OS launcher)
        with patch("agent_video.review.service.subprocess.Popen") as popen_mock, \
             patch("agent_video.review.service.subprocess.run") as run_mock:
            with self._req(f"/api/review/open-folder/{item_a_id}", method="POST", payload={}) as resp:
                opened = json.load(resp)
                self.assertTrue(opened["opened"])
            self.assertTrue(popen_mock.called or run_mock.called)

        # 10. Delete item & verify 404 afterwards
        with self._req(f"/api/review/item/{item_a_id}", method="DELETE") as resp:
            deleted = json.load(resp)
            self.assertTrue(deleted["deleted"])

        with self.assertRaises(urllib.error.HTTPError) as err:
            self._req(f"/api/review/detail/{item_a_id}")
        self.assertEqual(err.exception.code, 404)


if __name__ == "__main__":
    unittest.main()
