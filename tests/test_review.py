# -*- coding: utf-8 -*-
"""人工剪辑成品 AI 终审（方案 B）单元测试与 HTTP 联调测试。"""
from __future__ import annotations

import json
import math
import os
import struct
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import wave
from pathlib import Path
from unittest.mock import patch

from agent_video.review.jianying_rebuild import build_jianying_rebuild_draft
from agent_video.review.rebuild_align import (
    compute_rms_from_pcm,
    extract_audio_rms,
    plan_aligned_spans,
)
from agent_video.review.prompt import build_review_prompt, normalize_rebuild_plan, parse_review_response
from agent_video.review.service import (
    NO_SUBTITLE_ASR_DISABLED_MSG,
    ReviewService,
    run_compliance_sweep,
)
from agent_video.review.store import ReviewStore, compute_file_fingerprint
from agent_video.review.subtitle import (
    find_matching_subtitle,
    find_matching_video,
    parse_subtitle_file,
)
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
                "allow_asr_fallback": True,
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
            payload={
                "watch_dir": str(self.video_dir),
                "watch_enabled": False,
                "enable_compliance": True,
                "allow_asr_fallback": True,
            },
        ) as resp:
            updated = json.load(resp)
            self.assertEqual(updated["watch_dir"], str(self.video_dir))
            self.assertTrue(updated["allow_asr_fallback"])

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

    def test_subtitle_submit_bind_video_rebuild_draft_and_config_api(self):
        # 1. GET/POST config with allow_asr_fallback
        with self._req("/api/review/config") as resp:
            cfg = json.load(resp)
            self.assertFalse(cfg["allow_asr_fallback"])

        with self._req(
            "/api/review/config",
            method="POST",
            payload={"allow_asr_fallback": True},
        ) as resp:
            cfg_on = json.load(resp)
            self.assertTrue(cfg_on["allow_asr_fallback"])

        with self._req(
            "/api/review/config",
            method="POST",
            payload={"allow_asr_fallback": False},
        ) as resp:
            cfg_off = json.load(resp)
            self.assertFalse(cfg_off["allow_asr_fallback"])

        # 2. Submit pure subtitle (no sibling video)
        sub_only_dir = self.root / "sub_only"
        sub_only_dir.mkdir()
        sub_file = sub_only_dir / "pure_clip.srt"
        sub_file.write_text(
            "1\n00:00:00,000 --> 00:00:03,000\n姐妹们看这件羊毛大衣的显瘦版型\n\n"
            "2\n00:00:03,000 --> 00:00:07,500\n上身完全不压个子通勤约会都百搭\n",
            encoding="utf-8",
        )
        with self._req("/api/review/submit", method="POST", payload={"path": str(sub_file)}) as resp:
            self.assertEqual(resp.status, 201)
            sub_res = json.load(resp)
            self.assertEqual(len(sub_res["submitted"]), 1)
            item_id = sub_res["submitted"][0]["id"]

        self.assertTrue(self.service.wait_idle(timeout=5.0))
        with self._req(f"/api/review/detail/{item_id}") as resp:
            detail = json.load(resp)
            self.assertEqual(detail["status"], "done")
            self.assertEqual(detail["transcript_source"], "subtitle")
            self.assertEqual(detail["video_path"], "")

        # 3. Bind video via HTTP
        with self._req(
            f"/api/review/bind-video/{item_id}",
            method="POST",
            payload={"video_path": str(self.video_a)},
        ) as resp:
            self.assertEqual(resp.status, 200)
            bound = json.load(resp)
            self.assertEqual(Path(bound["video_path"]).resolve(), self.video_a.resolve())

        # 4. Rebuild Jianying draft via HTTP
        draft_root = self.root / "jy_drafts"
        with self._req(
            f"/api/review/rebuild-draft/{item_id}",
            method="POST",
            payload={
                "draft_root": str(draft_root),
                "draft_name": "HTTP端到端重构",
            },
        ) as resp:
            self.assertEqual(resp.status, 200)
            receipt = json.load(resp)
            self.assertEqual(receipt["draft_name"], "HTTP端到端重构")
            self.assertGreaterEqual(receipt["clip_count"], 1)
            draft_dir = Path(receipt["draft_dir"])
            self.assertTrue((draft_dir / "draft_content.json").is_file())
            self.assertTrue((draft_dir / "draft_meta_info.json").is_file())
            self.assertTrue((draft_dir / "draft_virtual_store.json").is_file())
            self.assertFalse((draft_dir / "crypto_key_store.dat").exists())


class SubtitleParserTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_parse_srt_bom_multiline_html_tags(self):
        srt_path = self.root / "sample.srt"
        content = (
            "\ufeff1\n"
            "00:00:00,500 --> 00:00:03,200\n"
            "<b>第一行</b>\n"
            "<i>第二行补充</i>\n\n"
            "2\n"
            "00:00:03,500 --> 00:00:07,000\n"
            "<font color=\"#fff\">显瘦羊毛大衣</font>\n"
        )
        srt_path.write_bytes(content.encode("utf-8"))
        parsed = parse_subtitle_file(srt_path)
        self.assertTrue(parsed["has_timestamps"])
        self.assertEqual(parsed["subtitle_format"], "srt")
        self.assertEqual(len(parsed["segments"]), 2)
        self.assertEqual(parsed["segments"][0]["start_ms"], 500)
        self.assertEqual(parsed["segments"][0]["end_ms"], 3200)
        self.assertEqual(parsed["segments"][0]["text"], "第一行 第二行补充")
        self.assertEqual(parsed["segments"][1]["text"], "显瘦羊毛大衣")

    def test_parse_vtt_and_ass(self):
        vtt_path = self.root / "sample.vtt"
        vtt_path.write_text(
            "WEBVTT\n\n"
            "00:01.000 --> 00:04.500 align:center\n"
            "<u>VTT 第一句</u>\n\n"
            "00:05.000 --> 00:09.250\n"
            "VTT 第二句\n",
            encoding="utf-8",
        )
        vtt = parse_subtitle_file(vtt_path)
        self.assertTrue(vtt["has_timestamps"])
        self.assertEqual(vtt["subtitle_format"], "vtt")
        self.assertEqual(len(vtt["segments"]), 2)
        self.assertEqual(vtt["segments"][0]["start_ms"], 1000)
        self.assertEqual(vtt["segments"][0]["end_ms"], 4500)
        self.assertEqual(vtt["segments"][0]["text"], "VTT 第一句")

        ass_path = self.root / "sample.ass"
        ass_path.write_text(
            "[Script Info]\nTitle: Demo\n\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:01.20,0:00:04.80,Default,,0,0,0,,{\\an2\\fs28}ASS 第一行\\N第二行\n",
            encoding="utf-8",
        )
        ass = parse_subtitle_file(ass_path)
        self.assertTrue(ass["has_timestamps"])
        self.assertEqual(ass["subtitle_format"], "ass")
        self.assertEqual(len(ass["segments"]), 1)
        self.assertEqual(ass["segments"][0]["start_ms"], 1200)
        self.assertEqual(ass["segments"][0]["end_ms"], 4800)
        self.assertEqual(ass["segments"][0]["text"], "ASS 第一行 第二行")

    def test_parse_txt_timed_untimed_and_gb18030(self):
        timed_txt = self.root / "timed.txt"
        timed_txt.write_text(
            "[00:00-00:03] 开场钩子句\n"
            "[00:03-00:08] 面料实测卖点\n",
            encoding="utf-8",
        )
        res_timed = parse_subtitle_file(timed_txt)
        self.assertTrue(res_timed["has_timestamps"])
        self.assertEqual(len(res_timed["segments"]), 2)
        self.assertEqual(res_timed["segments"][1]["start_ms"], 3000)
        self.assertEqual(res_timed["segments"][1]["end_ms"], 8000)

        plain_txt = self.root / "plain.txt"
        plain_txt.write_text("纯文本第一句\n纯文本第二句\n", encoding="utf-8")
        res_plain = parse_subtitle_file(plain_txt)
        self.assertFalse(res_plain["has_timestamps"])
        self.assertEqual(len(res_plain["segments"]), 2)
        self.assertEqual(res_plain["segments"][0]["start_ms"], 0)

        gb_srt = self.root / "gb18030.srt"
        gb_srt.write_bytes(
            "1\n00:00:00,000 --> 00:00:02,500\n这是GB18030编码的中文台词\n".encode("gb18030")
        )
        res_gb = parse_subtitle_file(gb_srt)
        self.assertEqual(res_gb["segments"][0]["text"], "这是GB18030编码的中文台词")


class ReviewSubtitleDirectAndFallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.media_dir = self.root / "media"
        self.media_dir.mkdir()
        self.asr_calls = 0

        def fake_transcribe(_media: str, _workdir: str):
            self.asr_calls += 1
            return _make_fake_transcript(None)

        def fake_ai(_model: str, _prompt: str, _schema: dict, _timeout: int):
            return {
                "verdict": "pass",
                "overall_score": 88,
                "one_line_summary": "节奏紧凑",
                "dimension_scores": {
                    "structure": {"score": 88, "comment": "好"},
                    "order": {"score": 88, "comment": "好"},
                    "copywriting": {"score": 88, "comment": "好"},
                    "compliance": {"score": 95, "comment": "合规"},
                },
                "hook_analysis": {
                    "current_hook_comment": "开头好",
                    "better_hook_candidate": {"timecode": "", "quote": "", "reason": ""},
                },
                "action_items": [],
                "reorder_suggestion": "当前顺序顺畅",
            }

        self.service = ReviewService(
            self.root / "data",
            transcriber=fake_transcribe,
            duration_prober=lambda _m: 12.0,
            ai_caller=fake_ai,
            start_worker=True,
            start_watcher=False,
        )

    def tearDown(self):
        self.service.close()
        self.tmp.cleanup()

    def test_pure_srt_and_mp4_with_sibling_srt_zero_asr_calls(self):
        mp4 = self.media_dir / "demo.mp4"
        mp4.write_bytes(b"FAKE_MP4_DATA")
        srt = self.media_dir / "demo.srt"
        srt.write_text(
            "1\n00:00:00,000 --> 00:00:03,000\n姐妹们看这件羊毛大衣\n\n"
            "2\n00:00:03,000 --> 00:00:06,500\n版型显瘦不压个子\n",
            encoding="utf-8",
        )
        self.assertEqual(find_matching_video(srt), mp4.resolve())
        self.assertEqual(find_matching_subtitle(mp4), srt.resolve())

        # 1) 提交纯 .srt → 零 ASR 调用，自动匹配同名 .mp4
        res1 = self.service.submit([str(srt)])
        self.assertEqual(len(res1["submitted"]), 1)
        item1_id = res1["submitted"][0]["id"]
        self.assertTrue(self.service.wait_idle(timeout=5.0))
        detail1 = self.service.get_detail(item1_id)
        self.assertEqual(detail1["status"], "done")
        self.assertEqual(detail1["transcript_source"], "subtitle")
        self.assertEqual(Path(detail1["video_path"]).resolve(), mp4.resolve())
        self.assertEqual(self.asr_calls, 0)

        # 2) 提交 .mp4 且同目录存在同名 .srt → 优先直读字幕，零 ASR 调用
        res2 = self.service.submit([str(mp4)], force=True)
        item2_id = res2["submitted"][0]["id"]
        self.assertTrue(self.service.wait_idle(timeout=5.0))
        detail2 = self.service.get_detail(item2_id)
        self.assertEqual(detail2["status"], "done")
        self.assertEqual(detail2["transcript_source"], "subtitle")
        self.assertEqual(self.asr_calls, 0)

    def test_mp4_without_subtitle_respects_allow_asr_fallback(self):
        only_mp4 = self.media_dir / "only.mp4"
        only_mp4.write_bytes(b"NO_SUBTITLE_MP4")

        # allow_asr_fallback=False（默认）→ 拒绝跑 ASR 并给出明确提示
        res_off = self.service.submit([str(only_mp4)])
        item_off_id = res_off["submitted"][0]["id"]
        self.assertTrue(self.service.wait_idle(timeout=5.0))
        detail_off = self.service.get_detail(item_off_id)
        self.assertEqual(detail_off["status"], "failed")
        self.assertIn("未找到同名字幕文件", detail_off["error"])
        self.assertEqual(detail_off["error"], NO_SUBTITLE_ASR_DISABLED_MSG)
        self.assertEqual(self.asr_calls, 0)

        # allow_asr_fallback=True → 正常回退 ASR
        self.service.update_config({"allow_asr_fallback": True})
        res_on = self.service.submit([str(only_mp4)], force=True)
        item_on_id = res_on["submitted"][0]["id"]
        self.assertTrue(self.service.wait_idle(timeout=5.0))
        detail_on = self.service.get_detail(item_on_id)
        self.assertEqual(detail_on["status"], "done")
        self.assertEqual(detail_on["transcript_source"], "asr")
        self.assertEqual(self.asr_calls, 1)


class ReviewWatcherAndScanDedupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.watch_dir = self.root / "exports"
        self.watch_dir.mkdir()
        self.store = ReviewStore(self.root / "data")

    def tearDown(self):
        self.tmp.cleanup()

    def test_watcher_and_scan_folder_dedup_and_no_subtitle_skip(self):
        # 同目录同时有 demo.mp4 + demo.srt，以及无字幕 only.mp4
        enqueued: list[str] = []
        watcher = ReviewFolderWatcher(
            self.store,
            on_ready_file=lambda p: enqueued.append(p),
            required_stable_checks=1,
        )
        watcher.apply_config(
            {
                "watch_enabled": True,
                "watch_dir": str(self.watch_dir),
                "watch_only_new": False,
                "allow_asr_fallback": False,
                "poll_interval_sec": 1,
            },
            start_thread=False,
        )

        (self.watch_dir / "demo.mp4").write_bytes(b"DEMO_VIDEO")
        (self.watch_dir / "demo.srt").write_text(
            "1\n00:00:00,000 --> 00:00:03,000\n合并去重测试\n",
            encoding="utf-8",
        )
        (self.watch_dir / "only.mp4").write_bytes(b"ONLY_VIDEO_NO_SUB")

        self.assertEqual(watcher.poll_once(), [])  # 首次发现
        ready = watcher.poll_once()                # 稳定 1 次触发
        self.assertEqual(len(ready), 1)
        self.assertEqual(Path(ready[0]).name, "demo.srt")
        self.assertEqual(len(enqueued), 1)

        # scan_folder(auto_enqueue=True) 且 allow_asr_fallback=False：
        # demo.mp4 + demo.srt 合并为 1 条入队，only.mp4 不误报入队
        svc = ReviewService(
            self.root / "svc_data",
            transcriber=lambda _m, _w: (_ for _ in ()).throw(AssertionError("ASR 不应被调用")),
            duration_prober=lambda _m: 10.0,
            ai_caller=lambda _m, _p, _s, _t: {"verdict": "pass", "overall_score": 90},
            start_worker=False,
            start_watcher=False,
        )
        try:
            scan = svc.scan_folder(str(self.watch_dir), auto_enqueue=True)
            self.assertEqual(scan["total"], 2)
            self.assertEqual(len(scan["enqueued"]), 1)
            self.assertEqual(Path(scan["enqueued"][0]["subtitle_path"]).name, "demo.srt")
            self.assertEqual(Path(scan["enqueued"][0]["video_path"]).name, "demo.mp4")
            self.assertEqual(len(scan["skipped"]), 1)
            self.assertIn("only.mp4", scan["skipped"][0]["path"])
        finally:
            svc.close()


class ReviewRebuildPlanTest(unittest.TestCase):
    def test_compliance_excluded_fallback_and_script_generation(self):
        clauses = [
            {"id": 0, "start_ms": 0, "end_ms": 3000, "timecode": "00:00-00:03", "text": "开场展示羊毛大衣版型"},
            {"id": 1, "start_ms": 3000, "end_ms": 6500, "timecode": "00:03-00:06", "text": "全网最低199元赶紧拍"},
            {"id": 2, "start_ms": 6500, "end_ms": 11000, "timecode": "00:06-00:11", "text": "上身显瘦不压个子通勤百搭"},
        ]
        compliance_hits = [
            {"clause_id": 1, "start_ms": 3000, "end_ms": 6500, "text": "全网最低199元赶紧拍", "words": ["全网最低"]},
        ]

        # 即使 AI 错误把违规句 [2] 放进 clips，normalize_rebuild_plan 也必须强制剔除
        raw_plan = {
            "summary": "把第3句提前当钩子",
            "clips": [
                {"clause_index": 3, "role": "钩子开头", "note": "强卖点前置"},
                {"clause_index": 2, "role": "价格促单", "note": "违规句"},
                {"clause_index": 1, "role": "卖点承接", "note": "展示版型"},
            ],
            "dropped": [],
        }
        plan = normalize_rebuild_plan(
            raw_plan,
            clauses=clauses,
            compliance_hits=compliance_hits,
            enable_compliance=True,
        )
        kept_indices = [c["clause_index"] for c in plan["clips"]]
        self.assertEqual(kept_indices, [3, 1])
        dropped_indices = [d["clause_index"] for d in plan["dropped"]]
        self.assertIn(2, dropped_indices)
        self.assertEqual(plan["estimated_duration_ms"], (11000 - 6500) + (3000 - 0))
        self.assertIn("上身显瘦不压个子通勤百搭", plan["reordered_script"])
        self.assertNotIn("全网最低", plan["reordered_script"])

        # 缺失 rebuild_plan 时自动降级兜底（剔除违规句，保留其余安全句）
        fallback_plan = normalize_rebuild_plan(
            None,
            clauses=clauses,
            compliance_hits=compliance_hits,
            enable_compliance=True,
        )
        self.assertEqual([c["clause_index"] for c in fallback_plan["clips"]], [1, 3])
        self.assertEqual(fallback_plan["estimated_duration_ms"], 7500)
        self.assertTrue(bool(fallback_plan["reordered_script"]))

    def test_legacy_done_record_backfills_rebuild_plan_video_path_and_rebuilds_draft(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / "legacy_clip.mp4"
            video.write_bytes(b"LEGACY_VIDEO_PAYLOAD_123456")
            size, mtime_ns, fp = compute_file_fingerprint(video)

            svc = ReviewService(
                root / "data",
                start_worker=False,
                start_watcher=False,
            )
            try:
                clauses = [
                    {"id": 0, "start_ms": 0, "end_ms": 3000, "timecode": "00:00-00:03", "text": "开场展示羊毛大衣版型"},
                    {"id": 1, "start_ms": 3000, "end_ms": 6500, "timecode": "00:03-00:06", "text": "全网最低199元赶紧拍"},
                    {"id": 2, "start_ms": 6500, "end_ms": 11000, "timecode": "00:06-00:11", "text": "上身显瘦不压个子通勤百搭"},
                ]
                compliance_hits = [
                    {"clause_id": 1, "start_ms": 3000, "end_ms": 6500, "text": "全网最低199元赶紧拍", "words": ["全网最低"]},
                ]
                item = svc.store.create_item(
                    file_path=video,
                    fingerprint=fp,
                    file_size=size,
                    file_mtime_ns=mtime_ns,
                    source="manual",
                    enable_compliance=True,
                    status="done",
                )
                # 模拟升级前旧记录：无 rebuild_plan、无 video_path
                svc.store.update_item(
                    item["id"],
                    video_path="",
                    clauses=clauses,
                    compliance_hits=compliance_hits,
                    result={
                        "verdict": "minor_fix",
                        "overall_score": 72,
                        "one_line_summary": "存在违规句需删除",
                    },
                )

                detail = svc.get_detail(item["id"])
                self.assertEqual(Path(detail["video_path"]).resolve(), video.resolve())
                plan = detail["result"].get("rebuild_plan")
                self.assertIsInstance(plan, dict)
                self.assertTrue(plan.get("is_legacy_fallback"))
                self.assertEqual([c["clause_index"] for c in plan["clips"]], [1, 3])
                self.assertEqual([d["clause_index"] for d in plan["dropped"]], [2])

                draft_root = root / "jy_drafts"
                receipt = svc.rebuild_jianying_draft(
                    item["id"],
                    draft_root=str(draft_root),
                    draft_name="旧记录重构草稿",
                )
                self.assertEqual(receipt["draft_name"], "旧记录重构草稿")
                self.assertEqual(receipt["clip_count"], 2)
                draft_dir = Path(receipt["draft_dir"])
                self.assertTrue((draft_dir / "draft_content.json").is_file())
            finally:
                svc.close()


class JianyingRebuildDraftTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_build_jianying_plaintext_draft_and_non_overwrite(self):
        video = self.root / "成片A.mp4"
        video.write_bytes(b"FAKE_VIDEO_PAYLOAD_123456")
        draft_root = self.root / "JianyingPro Drafts"
        clips = [
            {"start_ms": 6500, "end_ms": 11000, "text": "高光钩子先出场"},
            {"start_ms": 0, "end_ms": 3000, "text": "版型细节承接"},
        ]

        receipt1 = build_jianying_rebuild_draft(
            video_path=video,
            clips=clips,
            draft_name="成片A-AI重构",
            draft_root=draft_root,
            video_meta={"width": 1080, "height": 1920, "fps": 30.0, "duration_us": 15_000_000},
        )
        draft_dir1 = Path(receipt1["draft_dir"])
        self.assertTrue(draft_dir1.is_dir())
        self.assertFalse((draft_dir1 / "crypto_key_store.dat").exists())
        self.assertTrue((draft_dir1 / "draft_meta_info.json").is_file())
        self.assertTrue((draft_dir1 / "draft_virtual_store.json").is_file())

        content = json.loads((draft_dir1 / "draft_content.json").read_text(encoding="utf-8"))
        self.assertEqual(content["duration"], 7_500_000)
        video_track = next(t for t in content["tracks"] if t["type"] == "video")
        text_track = next(t for t in content["tracks"] if t["type"] == "text")

        # 主视频轨微秒级无缝衔接
        v_segs = video_track["segments"]
        self.assertEqual(len(v_segs), 2)
        self.assertEqual(v_segs[0]["source_timerange"], {"start": 6_500_000, "duration": 4_500_000})
        self.assertEqual(v_segs[0]["target_timerange"], {"start": 0, "duration": 4_500_000})
        self.assertEqual(v_segs[1]["source_timerange"], {"start": 0, "duration": 3_000_000})
        self.assertEqual(v_segs[1]["target_timerange"], {"start": 4_500_000, "duration": 3_000_000})

        # 同步字幕轨与主视频轨精确对齐
        t_segs = text_track["segments"]
        self.assertEqual(len(t_segs), 2)
        self.assertEqual(t_segs[0]["target_timerange"], v_segs[0]["target_timerange"])
        self.assertEqual(t_segs[1]["target_timerange"], v_segs[1]["target_timerange"])

        meta_info = json.loads((draft_dir1 / "draft_meta_info.json").read_text(encoding="utf-8"))
        self.assertEqual(meta_info["draft_name"], "成片A-AI重构")
        self.assertEqual(meta_info["tm_duration"], 7_500_000)

        # 同名不覆盖
        receipt2 = build_jianying_rebuild_draft(
            video_path=video,
            clips=clips,
            draft_name="成片A-AI重构",
            draft_root=draft_root,
            video_meta={"width": 1080, "height": 1920, "fps": 30.0, "duration_us": 15_000_000},
        )
        self.assertNotEqual(receipt2["draft_name"], receipt1["draft_name"])
        self.assertNotEqual(receipt2["draft_dir"], receipt1["draft_dir"])
        self.assertTrue(Path(receipt1["draft_dir"]).is_dir())
        self.assertTrue(Path(receipt2["draft_dir"]).is_dir())


def _synth_pcm_segments(segments: list[tuple[int, float]], sample_rate: int = 8000) -> bytes:
    """合成指定毫秒段与幅值（0..1，440Hz 正弦）的 s16le mono PCM 数据。"""
    buf = bytearray()
    phase_step = 2.0 * math.pi * 440.0 / sample_rate
    phase = 0.0
    for dur_ms, amp in segments:
        n = int(round(sample_rate * dur_ms / 1000.0))
        scale = int(round(max(0.0, min(1.0, amp)) * 30000))
        for _ in range(n):
            val = int(round(scale * math.sin(phase))) if scale > 0 else 0
            buf += struct.pack("<h", val)
            phase += phase_step
    return bytes(buf)


def _write_wav(path: Path, pcm_bytes: bytes, sample_rate: int = 8000) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)


class RebuildAlignAndServiceDurationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_contiguous_merge_head_snap_and_subtitle_relative_offsets(self):
        video = self.root / "merged.mp4"
        video.write_bytes(b"FAKE_VIDEO_NO_AUDIO")
        source_clauses = [
            {"id": 0, "start_ms": 120, "end_ms": 1500, "text": "第一句"},
            {"id": 1, "start_ms": 1650, "end_ms": 3000, "text": "第二句"},
            {"id": 2, "start_ms": 3000, "end_ms": 4200, "text": "被删第三句"},
            {"id": 3, "start_ms": 4200, "end_ms": 5800, "text": "第四句"},
            {"id": 4, "start_ms": 5900, "end_ms": 7200, "text": "第五句"},
        ]
        # 删除第 3 句：第 1-2 句合并为 span 0，第 4-5 句合并为 span 1
        clips = [
            {"clause_index": 1, "start_ms": 120, "end_ms": 1500, "text": "第一句"},
            {"clause_index": 2, "start_ms": 1650, "end_ms": 3000, "text": "第二句"},
            {"clause_index": 4, "start_ms": 4200, "end_ms": 5800, "text": "第四句"},
            {"clause_index": 5, "start_ms": 5900, "end_ms": 7200, "text": "第五句"},
        ]
        receipt = build_jianying_rebuild_draft(
            video_path=video,
            clips=clips,
            draft_name="合并对齐测试",
            draft_root=self.root / "drafts",
            video_meta={"width": 1080, "height": 1920, "fps": 30.0, "duration_us": 7_450_000},
            source_clauses=source_clauses,
        )
        self.assertEqual(receipt["clip_count"], 4)
        self.assertEqual(receipt["video_segment_count"], 2)

        dc = json.loads((Path(receipt["draft_dir"]) / "draft_content.json").read_text(encoding="utf-8"))
        v_segs = next(t for t in dc["tracks"] if t["type"] == "video")["segments"]
        t_segs = next(t for t in dc["tracks"] if t["type"] == "text")["segments"]
        self.assertEqual(len(v_segs), 2)
        self.assertEqual(len(t_segs), 4)

        # 首端 120ms 吸附至 0ms，保留句间 150ms 自然气口
        self.assertEqual(v_segs[0]["source_timerange"], {"start": 0, "duration": 3_000_000})
        self.assertEqual(v_segs[0]["target_timerange"], {"start": 0, "duration": 3_000_000})
        # 末端无音频但距片尾 250ms <= 350ms 且为原片末句 -> 拉满到 7450ms
        self.assertEqual(v_segs[1]["source_timerange"], {"start": 4_200_000, "duration": 3_250_000})
        self.assertEqual(v_segs[1]["target_timerange"], {"start": 3_000_000, "duration": 3_250_000})

        # 字幕精确相对偏移（首句向后补偿 +120ms，末句同步延展到 7450ms 对应位置）
        self.assertEqual(t_segs[0]["target_timerange"], {"start": 120_000, "duration": 1_380_000})
        self.assertEqual(t_segs[1]["target_timerange"], {"start": 1_650_000, "duration": 1_350_000})
        self.assertEqual(t_segs[2]["target_timerange"], {"start": 3_000_000, "duration": 1_600_000})
        self.assertEqual(t_segs[3]["target_timerange"], {"start": 4_700_000, "duration": 1_550_000})

    def test_no_clause_index_gap_merge_respects_intervening_source_clause(self):
        source_clauses = [
            {"id": 0, "start_ms": 0, "end_ms": 1000, "text": "A"},
            {"id": 1, "start_ms": 1000, "end_ms": 1200, "text": "被删短句"},
            {"id": 2, "start_ms": 1200, "end_ms": 2400, "text": "B"},
            {"id": 3, "start_ms": 2550, "end_ms": 3600, "text": "C"},
        ]
        # 无 clause_index：A->B 间隔 200ms 但中间有被删句不可合并；B->C 间隔 150ms 且无中间句应合并
        clips = [
            {"start_ms": 0, "end_ms": 1000, "text": "A"},
            {"start_ms": 1200, "end_ms": 2400, "text": "B"},
            {"start_ms": 2550, "end_ms": 3600, "text": "C"},
        ]
        spans, clip_count = plan_aligned_spans(
            video_path=None,
            clips=clips,
            probed_dur_ms=3600,
            source_clauses=source_clauses,
        )
        self.assertEqual(clip_count, 3)
        self.assertEqual(len(spans), 2)
        self.assertEqual((spans[0]["src_start_ms"], spans[0]["src_end_ms"]), (0, 1000))
        self.assertEqual((spans[1]["src_start_ms"], spans[1]["src_end_ms"]), (1200, 3600))

    def test_tail_voice_snap_and_deleted_tail_guard(self):
        # 合成 5000ms PCM：0..3000 说话，3000..4100 尾句延续人声，4100..5000 静音
        pcm = _synth_pcm_segments([
            (3000, 0.25),
            (1100, 0.20),
            (900, 0.0),
        ])
        rms = compute_rms_from_pcm(pcm)
        self.assertIsNotNone(rms)

        # 场景 A：原片末句保留（字幕提前在 3000ms 结束）-> 应延伸到 ~4100 + 200 = ~4300ms 且同步延展字幕
        clauses_full = [
            {"id": 0, "start_ms": 0, "end_ms": 1500, "text": "第一句"},
            {"id": 1, "start_ms": 1500, "end_ms": 3000, "text": "末句字幕偏短"},
        ]
        clips_keep_tail = [
            {"clause_index": 1, "start_ms": 0, "end_ms": 1500, "text": "第一句"},
            {"clause_index": 2, "start_ms": 1500, "end_ms": 3000, "text": "末句字幕偏短"},
        ]
        spans_keep, _ = plan_aligned_spans(
            video_path=None,
            clips=clips_keep_tail,
            probed_dur_ms=5000,
            source_clauses=clauses_full,
            audio_rms=rms,
        )
        self.assertEqual(len(spans_keep), 1)
        self.assertGreaterEqual(spans_keep[0]["src_end_ms"], 4250)
        self.assertLessEqual(spans_keep[0]["src_end_ms"], 4400)
        self.assertEqual(spans_keep[0]["clips"][-1]["end_ms"], spans_keep[0]["src_end_ms"])

        # 场景 B：原片末句被删（只留第 1 句，第 2 句在 3000..5000 被删）-> 绝不向后延展！
        clauses_with_deleted_tail = [
            {"id": 0, "start_ms": 0, "end_ms": 3000, "text": "第一句"},
            {"id": 1, "start_ms": 3000, "end_ms": 5000, "text": "被删催单末句"},
        ]
        clips_drop_tail = [
            {"clause_index": 1, "start_ms": 0, "end_ms": 3000, "text": "第一句"},
        ]
        spans_drop, _ = plan_aligned_spans(
            video_path=None,
            clips=clips_drop_tail,
            probed_dur_ms=5000,
            source_clauses=clauses_with_deleted_tail,
            audio_rms=rms,
        )
        self.assertEqual(len(spans_drop), 1)
        self.assertLessEqual(spans_drop[0]["src_end_ms"], 3000)

    def test_acoustic_silence_valley_cut_refinement_and_degradation(self):
        # 合成 5000ms WAV：
        # 0..1400 保留句 1 人声，1400..1500 静音谷，1500..2600 被删句 2 人声（含 2520..2600 响亮尾音），
        # 2600..2660 轻度过渡，2660..2740 静音谷，2740..5000 保留句 3 人声
        pcm = _synth_pcm_segments([
            (1380, 0.25),  # 0..1380 保留句 1
            (100, 0.0),    # 1380..1480 静音谷（原切点 1500 在人声起头）
            (1080, 0.30),  # 1480..2560 被删句 2 强人声
            (80, 0.08),    # 2560..2640 原切点 2600 仍在中等能量
            (90, 0.0),     # 2640..2730 静音谷（在保留句 3 侧）
            (2270, 0.25),  # 2730..5000 保留句 3
        ])
        wav_path = self.root / "synth_cut.wav"
        _write_wav(wav_path, pcm)

        rms_from_wav = extract_audio_rms(wav_path, duration_ms=5000)
        self.assertIsNotNone(rms_from_wav)
        self.assertGreater(rms_from_wav.db_at(1500), -30.0)
        self.assertLess(rms_from_wav.db_at(1420), -50.0)
        self.assertGreater(rms_from_wav.db_at(2600), -35.0)
        self.assertLess(rms_from_wav.db_at(2680), -50.0)

        source_clauses = [
            {"id": 0, "start_ms": 0, "end_ms": 1500, "text": "保留句1"},
            {"id": 1, "start_ms": 1500, "end_ms": 2600, "text": "被删句2"},
            {"id": 2, "start_ms": 2600, "end_ms": 5000, "text": "保留句3"},
        ]
        clips = [
            {"clause_index": 1, "start_ms": 0, "end_ms": 1500, "text": "保留句1"},
            {"clause_index": 3, "start_ms": 2600, "end_ms": 5000, "text": "保留句3"},
        ]
        spans, _ = plan_aligned_spans(
            video_path=wav_path,
            clips=clips,
            probed_dur_ms=5000,
            source_clauses=source_clauses,
        )
        self.assertEqual(len(spans), 2)
        # 切点 1 应前移至 1380..1480 静音谷，避开 1500ms 人声正中
        self.assertLess(rms_from_wav.db_at(spans[0]["src_end_ms"]), -42.0)
        self.assertGreaterEqual(spans[0]["src_end_ms"], 1380)
        self.assertLessEqual(spans[0]["src_end_ms"], 1480)
        # 切点 2 应后移至 2640..2730 静音谷，且绝不向左侵入被删句 2 的强人声
        self.assertLess(rms_from_wav.db_at(spans[1]["src_start_ms"]), -42.0)
        self.assertGreaterEqual(spans[1]["src_start_ms"], 2640)
        self.assertLessEqual(spans[1]["src_start_ms"], 2730)

        # 优雅降级：超 180s、无 ffmpeg、坏文件/无音轨均返回 None 且不抛异常
        self.assertIsNone(extract_audio_rms(wav_path, duration_ms=181_000))
        bad_file = self.root / "no_audio.mp4"
        bad_file.write_bytes(b"NOT_A_REAL_MEDIA")
        self.assertIsNone(extract_audio_rms(bad_file, duration_ms=5000))
        with patch("agent_video.review.rebuild_align.shutil.which", return_value=None):
            self.assertIsNone(extract_audio_rms(wav_path, duration_ms=5000))

    def test_service_subtitle_probes_video_duration_and_passes_source_clauses(self):
        media_dir = self.root / "media"
        media_dir.mkdir()
        mp4 = media_dir / "tail_short.mp4"
        mp4.write_bytes(b"FAKE_VIDEO_PAYLOAD")
        srt = media_dir / "tail_short.srt"
        srt.write_text(
            "1\n00:00:00,100 --> 00:00:02,000\n第一句开场\n\n"
            "2\n00:00:02,000 --> 00:00:04,500\n末句字幕比视频短\n",
            encoding="utf-8",
        )
        svc = ReviewService(
            self.root / "svc_data",
            duration_prober=lambda _m: 6.2,
            ai_caller=lambda _m, _p, _s, _t: {
                "verdict": "pass",
                "overall_score": 90,
                "one_line_summary": "不错",
                "dimension_scores": {
                    "structure": {"score": 90, "comment": "好"},
                    "order": {"score": 90, "comment": "好"},
                    "copywriting": {"score": 90, "comment": "好"},
                    "compliance": {"score": 100, "comment": "合规"},
                },
                "hook_analysis": {
                    "current_hook_comment": "好",
                    "better_hook_candidate": {"timecode": "", "quote": "", "reason": ""},
                },
                "action_items": [],
                "reorder_suggestion": "保持顺序",
            },
            start_worker=True,
            start_watcher=False,
        )
        try:
            res = svc.submit([str(srt)])
            item_id = res["submitted"][0]["id"]
            self.assertTrue(svc.wait_idle(timeout=5.0))
            detail = svc.get_detail(item_id)
            # 直读字幕关联视频时取 max(subtitle_dur=4.5, video_dur=6.2) == 6.2
            self.assertEqual(detail["transcript_source"], "subtitle")
            self.assertEqual(detail["duration_sec"], 6.2)

            captured: dict[str, object] = {}

            def spy_rebuild(**kwargs):
                captured.update(kwargs)
                return build_jianying_rebuild_draft(**kwargs)

            with patch("agent_video.review.service.build_jianying_rebuild_draft", side_effect=spy_rebuild):
                receipt = svc.rebuild_jianying_draft(
                    item_id,
                    draft_root=str(self.root / "out_drafts"),
                    draft_name="透传校验",
                )
            self.assertIsInstance(captured.get("source_clauses"), list)
            self.assertEqual(len(captured["source_clauses"]), 2)
            self.assertEqual(receipt["video_segment_count"], 1)
            self.assertEqual(receipt["clip_count"], 2)
        finally:
            svc.close()


class ReviewPrincipledPromptAndModelTest(unittest.TestCase):
    def test_build_review_prompt_removes_mechanical_precheck_and_uses_first_principles(self):
        clauses = [
            {
                "id": 0,
                "start_ms": 0,
                "end_ms": 3000,
                "duration_sec": 3.0,
                "timecode": "00:00-00:03",
                "text": "这件上身真的太显瘦了",
                "is_long": False,
                "compliance_hits": [],
            },
            {
                "id": 1,
                "start_ms": 3000,
                "end_ms": 7000,
                "duration_sec": 4.0,
                "timecode": "00:03-00:07",
                "text": "版型收腰不压个子",
                "is_long": False,
                "compliance_hits": [],
            },
        ]
        # 即使调用方传入旧版 quality_signals，也必须被完全忽略，绝不拼入 Prompt
        prompt = build_review_prompt(
            file_name="demo.srt",
            duration_sec=7.0,
            clauses=clauses,
            long_segments=[],
            compliance_hits=[],
            quality_signals={
                "opening_score": 10,
                "issues": [{"code": "dangling_reference", "detail": "开头悬空指代"}],
            },
            enable_compliance=True,
        )
        self.assertNotIn("dangling_reference", prompt)
        self.assertNotIn("opening_score", prompt)
        self.assertNotIn("质量预检辅助信号", prompt)
        self.assertNotIn("把第12句痛点反差挪到开头", prompt)
        self.assertIn("有主播实拍上身画面的抖音女装带货视频", prompt)
        self.assertIn("优先做减法，谨慎调顺序", prompt)
        self.assertIn("换开头的高门槛", prompt)
        self.assertIn("语义块完整与因果保护", prompt)
        self.assertIn("完整句保护", prompt)
        self.assertIn("输出前强制观众视角自检", prompt)

    def test_independent_model_config_priority_and_used_model_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            srt = root / "clip.srt"
            srt.write_text(
                "1\n00:00:00,000 --> 00:00:03,000\n姐妹们看这件版型非常显瘦\n\n"
                "2\n00:00:03,000 --> 00:00:06,500\n上身利落完全不压个子\n",
                encoding="utf-8",
            )
            captured: list[dict[str, str]] = []

            def fake_ai(model_arg: str, _prompt: str, _schema: dict, _timeout: int):
                captured.append({
                    "model_arg": model_arg,
                    "env_provider": os.environ.get("PIPELINE_AI_PROVIDER", ""),
                    "env_model": os.environ.get("PIPELINE_AI_MODEL", ""),
                    "env_fallbacks": os.environ.get("PIPELINE_AI_FALLBACKS", ""),
                })
                return {
                    "verdict": "pass",
                    "overall_score": 90,
                    "one_line_summary": "原开头顺畅，可直接发",
                    "dimension_scores": {
                        "structure": {"score": 90, "comment": "好"},
                        "order": {"score": 90, "comment": "好"},
                        "copywriting": {"score": 90, "comment": "好"},
                        "compliance": {"score": 100, "comment": "合规"},
                    },
                    "hook_analysis": {
                        "current_hook_comment": "开头自然抓人",
                        "better_hook_candidate": {"timecode": "", "quote": "", "reason": ""},
                    },
                    "action_items": [],
                    "reorder_suggestion": "当前顺序顺畅",
                }

            from contextlib import contextmanager

            @contextmanager
            def fake_env():
                old_p = os.environ.get("PIPELINE_AI_PROVIDER")
                old_m = os.environ.get("PIPELINE_AI_MODEL")
                old_fb = os.environ.get("PIPELINE_AI_FALLBACKS")
                os.environ["PIPELINE_AI_PROVIDER"] = "workbuddy"
                os.environ["PIPELINE_AI_MODEL"] = "hy4.1-flash"
                os.environ["PIPELINE_AI_FALLBACKS"] = "[]"
                try:
                    yield
                finally:
                    for k, v in (
                        ("PIPELINE_AI_PROVIDER", old_p),
                        ("PIPELINE_AI_MODEL", old_m),
                        ("PIPELINE_AI_FALLBACKS", old_fb),
                    ):
                        if v is None:
                            os.environ.pop(k, None)
                        else:
                            os.environ[k] = v

            svc = ReviewService(
                root / "data",
                ai_caller=fake_ai,
                ai_env_factory=fake_env,
                ai_models_provider=lambda: {
                    "ai_provider": "workbuddy",
                    "ai_model": "hy4.1-flash",
                    "ai_fallbacks": [],
                    "ai_models": {
                        "workbuddy": [{"id": "hy4.1-flash", "name": "HY 4.1 Flash"}],
                        "antigravity": [{"id": "gemini-3.8-flash-high", "name": "Gemini 3.8 Flash High"}],
                    },
                },
                start_worker=True,
                start_watcher=False,
            )
            try:
                models_info = svc.get_available_models()
                self.assertEqual(models_info["default_label"], "workbuddy / hy4.1-flash")
                self.assertEqual(models_info["options"][0]["provider"], "")
                self.assertIn("跟随系统设置", models_info["options"][0]["label"])

                # 配置独立终审模型
                updated = svc.update_config({
                    "review_ai_provider": "antigravity",
                    "review_ai_model": "gemini-3.8-flash-high",
                })
                self.assertEqual(updated["review_ai_provider"], "antigravity")
                self.assertEqual(updated["review_ai_model"], "gemini-3.8-flash-high")

                res = svc.submit([str(srt)])
                item_id = res["submitted"][0]["id"]
                self.assertTrue(svc.wait_idle(timeout=5.0))

                self.assertEqual(len(captured), 1)
                self.assertEqual(captured[0]["env_provider"], "antigravity")
                self.assertEqual(captured[0]["env_model"], "gemini-3.8-flash-high")
                self.assertIn("workbuddy", captured[0]["env_fallbacks"])

                detail = svc.get_detail(item_id)
                self.assertEqual(detail["used_ai_provider"], "antigravity")
                self.assertEqual(detail["used_ai_model"], "gemini-3.8-flash-high")
                self.assertEqual(detail["used_ai_label"], "antigravity / gemini-3.8-flash-high")

                listing = svc.list_reviews()
                self.assertEqual(listing["items"][0]["used_ai_label"], "antigravity / gemini-3.8-flash-high")
            finally:
                svc.close()

    def test_http_review_models_and_config_endpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = Application(root)
            server = Server(("127.0.0.1", 0), app)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                def _req(path: str, method: str = "GET", payload: dict | None = None):
                    headers = {"X-LiveCut-Desktop": os.environ.get("LIVECUT_DESKTOP_TOKEN", "")}
                    data = None
                    if payload is not None:
                        data = json.dumps(payload).encode("utf-8")
                        headers["Content-Type"] = "application/json"
                    request = urllib.request.Request(base + path, data=data, method=method, headers=headers)
                    return urllib.request.urlopen(request)

                with _req("/api/review/models") as resp:
                    self.assertEqual(resp.status, 200)
                    models_data = json.load(resp)
                    self.assertIn("default_label", models_data)
                    self.assertIn("options", models_data)
                    self.assertGreaterEqual(len(models_data["options"]), 1)
                    self.assertEqual(models_data["options"][0]["provider"], "")

                with _req(
                    "/api/review/config",
                    method="POST",
                    payload={
                        "review_ai_provider": "antigravity",
                        "review_ai_model": "gemini-3.8-flash-high",
                    },
                ) as resp:
                    self.assertEqual(resp.status, 200)
                    cfg = json.load(resp)
                    self.assertEqual(cfg["review_ai_provider"], "antigravity")
                    self.assertEqual(cfg["review_ai_model"], "gemini-3.8-flash-high")
                    self.assertIn("available_models", cfg)
            finally:
                if app._review is not None:
                    app._review.close()
                server.shutdown()
                thread.join(timeout=3)
                server.server_close()


if __name__ == "__main__":
    unittest.main()
