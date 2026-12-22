# -*- coding: utf-8 -*-
"""纯净粗剪（clean_cut）管线、阶段安全、S1 缓存共享、区间合并与导出单元测试。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_video.db import Store
from agent_video.pipeline import clean_cut
from agent_video.pipeline.errors import PipelineError
from agent_video.pipeline_versions import normalize_version, stages_for
from agent_video.runner import JobRunner
from agent_video.s1_cache import input_key, prepare, save
from agent_video.server import Application
from agent_video.timeline import TimelineSegment, VirtualTimeline
from agent_video import vocab_rules


class CleanCutVersionAndStoreTest(unittest.TestCase):
    def test_pipeline_version_registration_and_stages(self):
        self.assertEqual(normalize_version("clean_cut"), "clean_cut")
        self.assertEqual(normalize_version("CLEAN_CUT"), "clean_cut")
        stages = stages_for("clean_cut", [("asr", "A", 10), ("filter", "F", 20), ("judge", "J", 50), ("order", "O", 80), ("render", "R", 100)])
        self.assertEqual([s[0] for s in stages], ["asr", "filter", "render"])
        with self.assertRaises(ValueError):
            normalize_version("unknown_mode")
        with self.assertRaises(ValueError):
            normalize_version("v9")

    def test_store_clean_cut_stages_and_rerun_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "agent.db")
            job_id = store.create_job(
                title="纯净粗剪测试",
                source_path="demo.mp4",
                workspace=str(Path(tmp) / "ws"),
                pipeline_version="clean_cut",
            )
            job = store.get_job(job_id)
            self.assertEqual(job["pipeline_version"], "clean_cut")
            self.assertEqual([s["stage_id"] for s in job["stages"]], ["asr", "filter", "render"])

            store.prepare_stage_rerun(job_id, "filter")
            self.assertEqual(store.get_job(job_id)["run_stage"], "filter")
            store.prepare_stage_rerun(job_id, "render")
            self.assertEqual(store.get_job(job_id)["run_stage"], "render")

            for forbidden in ("asr", "judge", "order", "review"):
                with self.assertRaises(ValueError):
                    store.prepare_stage_rerun(job_id, forbidden)


class CleanCutS1CacheTest(unittest.TestCase):
    def test_clean_cut_shares_s1_cache_with_v1(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media = root / "clip.mp4"
            media.write_bytes(b"fake-video-bytes")
            vt = VirtualTimeline(
                timeline_id="tl-shared",
                title="测试草稿",
                segments=[TimelineSegment(
                    segment_id="seg-1",
                    source_path=str(media),
                    source_start=0.0,
                    source_end=10.0,
                    timeline_start=0.0,
                    timeline_end=10.0,
                    speed=1.0,
                )],
            )
            with mock.patch("agent_video.s1_cache.validate_audio_timeline"):
                k_v1 = input_key(vt, "v1")
                k_clean = input_key(vt, "clean_cut")
                self.assertEqual(k_v1, k_clean)

                ws_v1 = root / "edits" / "job-v1"
                ws_clean = root / "edits" / "job-clean"
                ws_v1.mkdir(parents=True)
                ws_clean.mkdir(parents=True)
                payload = {
                    "source": vt.title,
                    "duration": 10.0,
                    "virtual_timeline": vt.to_dict(),
                    "clauses": [{"id": 0, "start": 0.0, "end": 3.0, "text": "这件毛衣版型非常显瘦"}],
                    "words": [{"w": "这", "s": 0.0, "e": 0.5}],
                }
                (ws_v1 / "timeline.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                (ws_v1 / "clauses.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                save(ws_v1, k_v1)

                key, reused_from = prepare(ws_clean, vt, "clean_cut")
                self.assertEqual(key, k_v1)
                self.assertEqual(reused_from, ws_v1)
                self.assertTrue((ws_clean / "clauses.json").is_file())


class CleanCutCoalesceAndSubtitleTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.vocab_file = Path(self._tmp.name) / "vocab_rules.json"
        vocab_rules.ensure_initialized(self.vocab_file)
        self.bundle = vocab_rules.load_vocab_rules(self.vocab_file)
        self.empty_pinyin = {"revision": "test", "rules": []}

    def tearDown(self):
        self._tmp.cleanup()

    def test_sandwich_rescue_and_adjacent_merge_and_boundaries(self):
        clauses = [
            {"id": 0, "start": 0.0, "end": 2.0, "text": "这件大衣版型非常挺括", "usable": True, "reason": "", "source_path": "a.mp4", "segment_id": "s1"},
            # 单字夹心：gap = 0.05s / 0.05s <= 0.1s -> 应回捞
            {"id": 1, "start": 2.05, "end": 2.25, "text": "嗯", "usable": False, "reason": "too_short", "source_path": "a.mp4", "segment_id": "s1"},
            {"id": 2, "start": 2.30, "end": 4.20, "text": "上身特别修饰肩颈线条", "usable": True, "reason": "", "source_path": "a.mp4", "segment_id": "s1"},
            # 与前句间隔 0.45s <= 0.5s -> 应并入同一 block
            {"id": 3, "start": 4.65, "end": 6.50, "text": "面料手感柔软有垂坠感", "usable": True, "reason": "", "source_path": "a.mp4", "segment_id": "s1"},
            # 与前句间隔 0.80s > 0.5s -> 应拆分为新 block
            {"id": 4, "start": 7.30, "end": 9.00, "text": "日常通勤搭配半裙很利落", "usable": True, "reason": "", "source_path": "a.mp4", "segment_id": "s1"},
            # 夹心间隔 0.20s > 0.1s -> 不回捞
            {"id": 5, "start": 9.20, "end": 9.35, "text": "对", "usable": False, "reason": "too_short", "source_path": "a.mp4", "segment_id": "s1"},
            {"id": 6, "start": 9.40, "end": 11.00, "text": "侧边走线也非常工整", "usable": True, "reason": "", "source_path": "a.mp4", "segment_id": "s1"},
            # 不同物理源视频，即使 gap <= 0.5s 也不能合并
            {"id": 7, "start": 11.10, "end": 13.00, "text": "换个角度看下背面廓形", "usable": True, "reason": "", "source_path": "b.mp4", "segment_id": "s2"},
        ]
        result = clean_cut.coalesce_clauses(
            clauses,
            merge_gap=0.5,
            sandwich_gap=0.1,
            pinyin_rules=self.empty_pinyin,
            vocab_bundle=self.bundle,
        )
        self.assertEqual(result["rescued_ids"], [1])
        blocks = result["blocks"]
        # Block 0: [0, 1, 2, 3], Block 1: [4, 6] (gap 9.40 - 9.00 = 0.40 <= 0.5s), Block 2: [7] (diff source)
        self.assertEqual(len(blocks), 3)
        self.assertEqual(blocks[0]["clause_ids"], [0, 1, 2, 3])
        self.assertAlmostEqual(blocks[0]["start"], 0.0, places=3)
        self.assertAlmostEqual(blocks[0]["end"], 6.5, places=3)
        self.assertEqual(blocks[1]["clause_ids"], [4, 6])
        self.assertEqual(blocks[2]["clause_ids"], [7])

    def test_sandwich_with_blocked_word_is_not_rescued(self):
        vocab_rules.add_blocked_terms("绝", self.vocab_file)
        bundle = vocab_rules.load_vocab_rules(self.vocab_file)
        clauses = [
            {"id": 0, "start": 0.0, "end": 2.0, "text": "这件毛衣手感很细腻", "usable": True, "reason": ""},
            {"id": 1, "start": 2.04, "end": 2.18, "text": "绝", "usable": False, "reason": "too_short"},
            {"id": 2, "start": 2.22, "end": 4.0, "text": "穿着透气还不扎皮肤", "usable": True, "reason": ""},
        ]
        res = clean_cut.coalesce_clauses(
            clauses, pinyin_rules=self.empty_pinyin, vocab_bundle=bundle
        )
        self.assertEqual(res["rescued_ids"], [])

    def test_subtitle_srt_and_txt_timeline_alignment(self):
        clauses = [
            {"id": 0, "start": 10.0, "end": 12.0, "text": "第一句面料很柔软", "usable": True, "reason": ""},
            {"id": 1, "start": 12.05, "end": 12.15, "text": "啊", "usable": False, "reason": "too_short"},
            {"id": 2, "start": 12.20, "end": 14.0, "text": "第二句版型很利落", "usable": True, "reason": ""},
            {"id": 3, "start": 20.0, "end": 23.0, "text": "第三句秋冬百搭", "usable": True, "reason": ""},
        ]
        coalesced = clean_cut.coalesce_clauses(
            clauses, pinyin_rules=self.empty_pinyin, vocab_bundle=self.bundle
        )
        blocks = coalesced["blocks"]
        segments = [
            {"id": 0, "start": 10.0, "end": 14.0, "speed": 1.0},
            {"id": 1, "start": 20.0, "end": 23.0, "speed": 1.0},
        ]
        artifacts = clean_cut.build_subtitle_artifacts(blocks, segments)
        self.assertAlmostEqual(artifacts["total_seconds"], 7.0, places=3)
        cues = artifacts["cues"]
        # Rescued single char "啊" merged into cue 0 ("第一句面料很柔软啊")
        self.assertEqual(len(cues), 3)
        self.assertEqual(cues[0]["text"], "第一句面料很柔软啊")
        self.assertAlmostEqual(cues[0]["start"], 0.0, places=3)
        self.assertAlmostEqual(cues[2]["start"], 4.0, places=3)
        self.assertAlmostEqual(cues[2]["end"], 7.0, places=3)
        self.assertIn("00:00:00,000 --> 00:00:02,150", artifacts["srt"])
        self.assertIn("00:00:04,000 --> 00:00:07,000", artifacts["srt"])
        self.assertIn("[00:00 - 00:04] 第一句面料很柔软啊第二句版型很利落", artifacts["txt"])
        self.assertIn("[00:04 - 00:07] 第三句秋冬百搭", artifacts["txt"])


class CleanCutPipelineAndRunnerTest(unittest.TestCase):
    def test_end_to_end_pipeline_and_stage_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            vocab_path = root / "vocab_rules.json"
            pinyin_path = root / "pinyin_rules.json"
            rule_pipe_path = root / "rule_pipeline.json"
            vocab_rules.ensure_initialized(vocab_path)
            pinyin_path.write_text(json.dumps({"rules": []}), encoding="utf-8")
            rule_pipe_path.write_text(json.dumps({"features": {
                "pinyin": {"enabled": False, "stage": "S2"},
                "repetition": {"enabled": False, "stage": "S2"},
                "semantic_groups": {"enabled": False, "stage": "S3–S4"},
                "filler": {"enabled": False, "stage": "S4"},
                "breath": {"enabled": False, "stage": "S4"},
            }}), encoding="utf-8")

            media = root / "source.mp4"
            media.write_bytes(b"source-video")
            workdir = root / "work"
            workdir.mkdir()

            sentences = [
                {"text": "这件大衣万元级别穿进专柜毫无压力。", "s": 0.0, "e": 3.0},
                {"text": "穿进专柜毫无压力但是1比1。", "s": 4.0, "e": 7.0},
                {"text": "秋冬搭配半身裙特别显气质。", "s": 8.0, "e": 11.0},
            ]
            words = [
                {"w": "这件大衣万元级别穿进专柜毫无压力。", "s": 0.0, "e": 3.0},
                {"w": "穿进专柜毫无压力但是1比1。", "s": 4.0, "e": 7.0},
                {"w": "秋冬搭配半身裙特别显气质。", "s": 8.0, "e": 11.0},
            ]

            def fake_render(src, segs, out_path, wd, **kwargs):
                Path(out_path).parent.mkdir(parents=True, exist_ok=True)
                Path(out_path).write_bytes(b"rendered-mp4")
                return out_path

            env = {
                "LIVECUT_VOCAB_RULES": str(vocab_path),
                "LIVECUT_PINYIN_RULES": str(pinyin_path),
                "LIVECUT_RULE_PIPELINE": str(rule_pipe_path),
            }
            with mock.patch.dict(os.environ, env), mock.patch.object(clean_cut, "render_video", side_effect=fake_render):
                manifest = clean_cut.run_clean_cut_pipeline(
                    str(media),
                    str(workdir),
                    transcript=(sentences, words),
                    output_stem="纯净示例",
                )
                self.assertEqual(manifest["pipeline_version"], "clean_cut")
                self.assertEqual(manifest["ai_calls"], 0)
                self.assertEqual(manifest["usable_clauses"], 2)
                mp4 = workdir / manifest["output"]
                srt = workdir / manifest["subtitle_output"]
                txt = workdir / manifest["transcript_output"]
                self.assertTrue(mp4.is_file())
                self.assertTrue(srt.is_file())
                self.assertTrue(txt.is_file())
                srt_content = srt.read_text(encoding="utf-8")
                self.assertIn("万元级别", srt_content)
                self.assertIn("半身裙", srt_content)
                self.assertNotIn("1比1", srt_content)

                # Hot-add custom block word and rerun filter stage only
                vocab_rules.add_blocked_terms("半身裙", vocab_path)
                stage_res = clean_cut.run_clean_cut_stage(str(media), str(workdir), "filter")
                self.assertEqual(stage_res["usable"], 1)

                # Rerun render stage only (consumes updated clauses.filtered.json)
                manifest2 = clean_cut.run_clean_cut_stage(str(media), str(workdir), "render", output_stem="纯净示例")
                self.assertEqual(manifest2["usable_clauses"], 1)
                self.assertNotIn("半身裙", (workdir / manifest2["subtitle_output"]).read_text(encoding="utf-8"))

                with self.assertRaises(PipelineError):
                    clean_cut.run_clean_cut_stage(str(media), str(workdir), "judge")

    def test_runner_export_sidecars_and_rerun_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = Application(Path(__file__).resolve().parents[1], data_root=root)
            media = root / "sample.mp4"
            media.write_bytes(b"video")
            export_dir = root / "exported"

            # Create job with clean_cut + segments -> must force export_mode="merge"
            created = app.create_job({
                "job_type": "direct",
                "pipeline_version": "clean_cut",
                "source_path": str(media),
                "title": "纯净导出测试",
                "export_mode": "segments",
                "export_dir": str(export_dir),
            })
            self.assertEqual(created["pipeline_version"], "clean_cut")
            self.assertEqual(created["export_mode"], "merge")
            self.assertEqual([s["stage_id"] for s in created["stages"]], ["asr", "filter", "render"])

            ws = Path(created["workspace"])
            deliv = ws / "deliverables"
            deliv.mkdir(parents=True, exist_ok=True)
            (deliv / "out.mp4").write_bytes(b"mp4-data")
            (deliv / "out.srt").write_text("1\n00:00:00,000 --> 00:00:02,000\n你好\n", encoding="utf-8")
            (deliv / "out.txt").write_text("[00:00 - 00:02] 你好\n", encoding="utf-8")
            manifest = {
                "pipeline_version": "clean_cut",
                "output": "deliverables/out.mp4",
                "subtitle_output": "deliverables/out.srt",
                "transcript_output": "deliverables/out.txt",
            }
            runner = JobRunner(app.store, root)
            exported = runner._export_outputs(ws, manifest, str(export_dir), "segments", "纯净导出测试", str(media))
            suffixes = sorted(p.suffix for p in exported)
            self.assertEqual(suffixes, [".mp4", ".srt", ".txt"])
            stems = {p.stem for p in exported}
            self.assertEqual(len(stems), 1)

            # Verify rerun_stage guard and filter -> render chaining
            with self.assertRaises(ValueError):
                runner.rerun_stage(created["id"], "judge")
            with self.assertRaises(ValueError):
                runner.rerun_stage(created["id"], "render")  # missing clauses.filtered.json

            (ws / "clauses.filtered.json").write_text(
                json.dumps({"clauses": [{"id": 0, "start": 0.0, "end": 2.0, "text": "测试", "usable": True}]}, ensure_ascii=False),
                encoding="utf-8",
            )
            runner._enqueue = mock.Mock()
            runner._succeed_stage(created["id"], ws, "filter", {"usable": 1}, app.store.get_job(created["id"]))
            self.assertEqual(app.store.get_job(created["id"])["run_stage"], "render")
            runner._enqueue.assert_called_once()

            clauses_view = app.job_clauses(created["id"])
            self.assertEqual(clauses_view["pipeline_version"], "clean_cut")
            self.assertEqual(clauses_view["counts"]["s2_passed"], 1)
            self.assertEqual(clauses_view["counts"]["rejected_by_s3"], 0)


if __name__ == "__main__":
    unittest.main()
