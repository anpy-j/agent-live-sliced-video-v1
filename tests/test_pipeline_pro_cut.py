# -*- coding: utf-8 -*-
"""Comprehensive tests for 爆款精剪 (pro_cut) 3-wash funnel (110-130s) and V1 zero-regression."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from agent_video import breath
from agent_video.db import Store
from agent_video.engine.scripts import render_multi
from agent_video.pipeline import render as pipeline_render
from agent_video.pipeline_pro_cut import cache as pro_cut_cache
from agent_video.pipeline_pro_cut import compliance as pro_cut_compliance
from agent_video.pipeline_pro_cut import history as pro_cut_history
from agent_video.pipeline_pro_cut import postprocess as pro_cut_postprocess
from agent_video.pipeline_pro_cut import prompts as pro_cut_prompts
from agent_video.pipeline_pro_cut import run as pro_cut_run
from agent_video.pipeline_pro_cut import selection as pro_cut_selection
from agent_video.pipeline_pro_cut import stage_order as pro_cut_order
from agent_video.pipeline_pro_cut import stages_prepare as pro_cut_prepare
from agent_video.pipeline_versions import (
    PRO_CUT_DEFAULT_TARGET,
    PRO_CUT_DEFAULT_TARGET_STR,
    normalize_version,
)
from agent_video.postprocess import PostprocessService
from agent_video.runner import JobRunner, _run_pipeline_child
from agent_video.server import Application


def _make_sample_video(path: Path, duration: float = 4.0) -> None:
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", f"color=c=navy:s=160x240:r=25:d={duration}",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-metadata", "title=SOURCE_SECRET_TAG",
            "-metadata", "comment=DO_NOT_LEAK",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-shortest", str(path),
        ],
        check=True,
        capture_output=True,
    )


def _sample_clauses() -> list[dict]:
    """Synthetic women's wear coat clauses with homophones, contiguous groups, and noise."""
    return [
        {"id": 0, "start": 0.0, "end": 2.5, "text": "这件黄氏婴驼大衣用的是秘鲁安迪斯高海拔头层绒毛", "usable": True},
        {"id": 1, "start": 2.7, "end": 5.5, "text": "手感软糯顺滑光泽像水波纹一样非常高级", "usable": True},
        {"id": 2, "start": 5.7, "end": 8.5, "text": "整件全手工双面呢缝制穿十年都不容易变形", "usable": True},
        {"id": 3, "start": 16.0, "end": 19.0, "text": "1米6以上穿长的159以下穿短的", "usable": True},
        {"id": 4, "start": 20.0, "end": 23.0, "text": "年纪小买灰的想显瘦买黑的", "usable": True},
        {"id": 5, "start": 27.0, "end": 31.0, "text": "经典直筒廓形落肩剪裁微胖梨形穿上直接藏胯显瘦", "usable": True},
        {"id": 6, "start": 31.2, "end": 35.5, "text": "姐妹们你看它腰线拉得很高小个子穿完全不压身高", "usable": True},
        {"id": 7, "start": 40.0, "end": 44.5, "text": "高支强年工艺抗皱不易起球冬天穿轻盈又保暖", "usable": True},
        {"id": 8, "start": 45.0, "end": 49.0, "text": "内搭针织裙或者羊绒衫出门气场直接拉满", "usable": True},
    ]


class Module0VersionAndDefaultsTest(unittest.TestCase):
    def test_pro_cut_defaults_55_120_and_v1_zero_regression(self):
        self.assertEqual(PRO_CUT_DEFAULT_TARGET, (55.0, 120.0))
        self.assertEqual(PRO_CUT_DEFAULT_TARGET_STR, "55-120")
        self.assertEqual(normalize_version(), "v1")
        for raw in ("pro_cut", "PRO_CUT", "pro-cut"):
            self.assertEqual(normalize_version(raw), "pro_cut")

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "clip.mp4"
            source.write_bytes(b"fake-video")
            rules_path = root / "data" / "rule_pipeline.json"
            rules_path.parent.mkdir(parents=True, exist_ok=True)
            original_rules = {
                "revision": "orig",
                "features": {
                    "semantic_groups": {"version": "v1", "stage": "S3–S4", "enabled": False},
                    "breath": {"version": "v1", "stage": "S4", "enabled": False},
                    "pinyin": {"version": "v1", "stage": "S2", "enabled": True},
                    "filler": {"version": "v1", "stage": "S4", "enabled": False},
                },
            }
            rules_path.write_text(json.dumps(original_rules), encoding="utf-8")
            with patch.dict(os.environ, {"LIVECUT_RULE_PIPELINE": str(rules_path)}):
                app = Application(root)
                v1_job = app.create_job({"source_path": str(source)})
                pro_cut_job = app.create_job({
                    "source_path": str(source),
                    "pipeline_version": "pro-cut",
                })
                self.assertEqual(v1_job["pipeline_version"], "v1")
                self.assertEqual(v1_job["target_seconds"], "70-90")
                self.assertEqual([s["stage_id"] for s in v1_job["stages"]],
                                 ["asr", "filter", "judge", "order", "render"])

                self.assertEqual(pro_cut_job["pipeline_version"], "pro_cut")
                self.assertEqual(pro_cut_job["target_seconds"], "55-120")
                # Custom target_seconds still honored without error
                custom_pro = app.create_job({
                    "source_path": str(source),
                    "pipeline_version": "pro_cut",
                    "target_min": 80,
                    "target_max": 110,
                })
                self.assertEqual(custom_pro["target_seconds"], "80-110")
                self.assertEqual([s["stage_id"] for s in pro_cut_job["stages"]],
                                 ["asr", "filter", "judge", "order", "render"])
                self.assertEqual(json.loads(rules_path.read_text(encoding="utf-8")), original_rules)
                with self.assertRaises(ValueError):
                    app.create_job({"job_type": "remix", "pipeline_version": "pro_cut"})

    def test_child_router_dispatches_pro_cut_full_and_stage(self):
        with tempfile.TemporaryDirectory() as temp:
            for stage in (None, "judge"):
                queue = Mock()
                with patch("agent_video.runner.os.setsid", create=True), \
                     patch("agent_video.pipeline_pro_cut.run.run_pipeline", return_value={"ok": True}) as full_fn, \
                     patch("agent_video.pipeline_pro_cut.run.run_pipeline_stage", return_value={"ok": True}) as stage_fn:
                    _run_pipeline_child(queue, "fixture.mp4", temp, (110.0, 130.0), stage, pipeline_version="pro_cut")
                if stage:
                    stage_fn.assert_called_once()
                    full_fn.assert_not_called()
                else:
                    full_fn.assert_called_once()
                    stage_fn.assert_not_called()
                self.assertEqual(queue.put.call_args.args[0][0], "success")


class Module1Wash1FormatChunkCacheAndFilterTest(unittest.TestCase):
    def test_compact_format_pause_gaps_and_chunking_with_overlap(self):
        clauses = _sample_clauses()
        compact = pro_cut_prompts.format_clauses_compact(clauses, pause_gap=3.0)
        self.assertIn("[0|2.5s]", compact)
        self.assertIn("\n\n[3|3.0s]", compact)  # gap 16.0 - 8.5 = 7.5s > 3.0s

        # Single pass when <= 28,000 chars
        single = pro_cut_prompts.split_clauses_into_chunks(clauses)
        self.assertEqual(len(single), 1)
        self.assertEqual(len(single[0]), len(clauses))

        # Super-long transcript (> single_pass_max_chars) splits into <= chunk_max_chars with overlap
        long_clauses = [
            {
                "id": i,
                "start": i * 5.0,
                "end": i * 5.0 + 1.5,  # gap 3.5s > 3.0s between clauses
                "text": f"皇室婴驼毛大衣核心工艺与面料讲解片段编号{i:03d}" * 4,
                "usable": True,
            }
            for i in range(60)
        ]
        chunks = pro_cut_prompts.split_clauses_into_chunks(
            long_clauses,
            single_pass_max_chars=2000,
            chunk_max_chars=1600,
            overlap_clauses=3,
        )
        self.assertGreater(len(chunks), 2)
        for ch in chunks:
            self.assertLessEqual(len(pro_cut_prompts.format_clauses_compact(ch)), 1600)
        # Adjacent chunks share overlap IDs
        overlap = set(c["id"] for c in chunks[0]).intersection(c["id"] for c in chunks[1])
        self.assertGreaterEqual(len(overlap), 1)
        # All original IDs covered
        covered = {c["id"] for ch in chunks for c in ch}
        self.assertEqual(covered, {c["id"] for c in long_clauses})

    def test_wash1_prompt_and_illegal_id_filtering_and_dedup(self):
        clauses = _sample_clauses()
        # Dynamic Wash 1 elastic pool cap scales cleanly (default 55-120s -> 160-200s, no inflated 208-286s!)
        self.assertEqual(pro_cut_prompts.resolve_wash1_pool_target((55.0, 120.0)), (160, 200))
        self.assertEqual(pro_cut_prompts.WASH1_POOL_TARGET_SECONDS, (160, 200))
        self.assertEqual(pro_cut_prompts.resolve_wash1_pool_target((80.0, 100.0)), (133, 173))
        self.assertEqual(pro_cut_prompts.resolve_wash1_pool_target((150.0, 180.0)), (239, 301))
        self.assertEqual(pro_cut_prompts.estimate_punchy_clip_range((110.0, 130.0)), (20, 35))

        prompt = pro_cut_prompts.build_wash1_prompt(clauses)
        for phrase in ("皇室婴驼", "安第斯", "驼绒", "强捻", "宋锦", "160–200", "不设硬下限", "宁缺毋滥", "1米6以上穿长的", "空泛夸赞与纯氛围水话", "直播间老客暖场", "同卖点反复车轱辘"):
            self.assertIn(phrase, prompt)
        self.assertNotIn("208–286", prompt)

        custom_prompt = pro_cut_prompts.build_wash1_prompt(clauses, target_seconds=(150.0, 180.0))
        self.assertIn("239–301", custom_prompt)
        self.assertIn("150 秒", custom_prompt)

        # Illegal IDs (999, -1, True, "bad") and duplicates (0, 2) must be stripped while preserving order
        raw = {
            "main_product": "皇室婴驼毛大衣",
            "core_selling_points": ["秘鲁安第斯皇室婴驼毛", "101801经典版型", "秘鲁安第斯皇室婴驼毛"],
            "selected_ids": [5, 999, 0, 1, 0, True, -1, 2, 777, 6],
            "summary": "捞出高价值面料与版型段",
        }
        validated = pro_cut_prompts.validate_wash1_response(raw, clauses)
        self.assertEqual(validated["selected_ids"], [0, 1, 2, 5, 6])
        self.assertEqual(validated["core_selling_points"], ["秘鲁安第斯皇室婴驼毛", "101801经典版型"])
        self.assertEqual(validated["dropped_invalid_ids"], [999, True, -1, 777])

    def test_wash1_chunked_merge_and_shared_cache_v1_reuse_and_force_refresh(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            media = root / "live.mp4"
            media.write_bytes(b"video-bytes-for-fingerprint" * 20)
            source_root = root / "workspaces" / "sources" / "live-abc"
            ws1 = source_root / "edits" / "job1"
            ws2 = source_root / "edits" / "job2"
            ws3 = source_root / "edits" / "job3"
            for ws in (ws1, ws2, ws3):
                ws.mkdir(parents=True)

            words = [
                {"w": "这件皇室婴驼毛大衣用的是安第斯头层绒毛", "s": 0.0, "e": 3.5},
                {"w": "整件全手工双面呢缝制穿十年不变形", "s": 3.7, "e": 7.5},
                {"w": "经典廓形剪裁微胖穿上直接藏胯显瘦", "s": 9.0, "e": 13.0},
            ]
            sentences = [{"t": w["w"], "s": w["s"], "e": w["e"]} for w in words]

            asr_calls: list[str] = []
            def fake_asr(m, wd, backend=None, model=None):
                asr_calls.append(wd)
                return sentences, words, 14.0

            wash1_calls: list[str] = []
            def fake_ai(model, prompt, schema, timeout):
                if schema is pro_cut_prompts.WASH1_SCHEMA:
                    wash1_calls.append(prompt)
                    return {
                        "main_product": "皇室婴驼毛大衣",
                        "core_selling_points": ["安第斯皇室婴驼毛", "手工双面呢", "经典显瘦廓形"],
                        "selected_ids": [0, 1, 2, 9999],  # 9999 filtered out
                        "summary": "高价值干货池",
                    }
                if schema is pro_cut_prompts.WASH2_SCHEMA:
                    return {
                        "main_product": "皇室婴驼毛大衣",
                        "hook_reason": "亮品+珍稀原料王炸开头",
                        "sections": [
                            {"role": "hook", "topic": "亮品王炸开头", "ids": [0]},
                            {"role": "selling_point", "topic": "工艺与版型", "ids": [1, 2]},
                        ],
                        "ordered_ids": [0, 1, 2],
                    }
                return {
                    "approved": True,
                    "verdict_summary": "无硬伤放行",
                    "issues": [],
                    "revised_sections": [],
                    "revised_ordered_ids": [],
                }

            def fake_render(m, segs, out, wd, **kwargs):
                Path(out).parent.mkdir(parents=True, exist_ok=True)
                Path(out).write_bytes(b"rendered-mp4")
                return out

            with patch.dict(os.environ, {"LIVECUT_PINYIN_RULES": str(root / "empty_pinyin.json"),
                                         "LIVECUT_FILLER_RULES": str(root / "empty_filler.json")}), \
                 patch("agent_video.pipeline_pro_cut.stages_prepare._default_asr", side_effect=fake_asr), \
                 patch("agent_video.pipeline_pro_cut.run.ai_call", side_effect=fake_ai), \
                 patch("agent_video.pipeline_pro_cut.stage_render.render_video", side_effect=fake_render), \
                 patch("agent_video.breath.pauses", return_value=[]):
                # Job 1: cold miss -> writes shared/s1 and shared/s3 (pro-cut-wash1-v1)
                m1 = pro_cut_run.run_pipeline(
                    str(media), str(ws1), product_name="皇室婴驼毛大衣", ai_model="test-model",
                    project_root=root, postprocess_enabled=False,
                )
                self.assertEqual(len(asr_calls), 1)
                self.assertEqual(len(wash1_calls), 1)
                self.assertFalse(m1["cache"]["s1"]["hit"])
                self.assertFalse(m1["cache"]["s3"]["hit"])
                self.assertEqual(m1["cache"]["s3"]["schema_version"], "pro-cut-wash1-v9")

                # Job 2: same source + product + model -> S1 & Wash 1 BOTH HIT!
                m2 = pro_cut_run.run_pipeline(
                    str(media), str(ws2), product_name="皇室婴驼毛大衣", ai_model="test-model",
                    project_root=root, postprocess_enabled=False,
                )
                self.assertEqual(len(asr_calls), 1)
                self.assertEqual(len(wash1_calls), 1)
                self.assertTrue(m2["cache"]["s1"]["hit"])
                self.assertTrue(m2["cache"]["s3"]["hit"])

                # Job 3: different product_name -> S1 hits, Wash 1 misses
                m3 = pro_cut_run.run_pipeline(
                    str(media), str(ws3), product_name="羊绒开衫", ai_model="test-model",
                    project_root=root, postprocess_enabled=False,
                )
                self.assertTrue(m3["cache"]["s1"]["hit"])
                self.assertFalse(m3["cache"]["s3"]["hit"])
                self.assertEqual(len(wash1_calls), 2)

                # Rerun judge via JobRunner -> forces Wash 1 refresh
                store = Store(root / "agent.db")
                jid = store.create_job(title="j2", source_path=str(media), workspace=str(ws2),
                                       pipeline_version="pro_cut", product_name="皇室婴驼毛大衣")
                JobRunner(store, root).rerun_stage(jid, "judge")
                res = pro_cut_run.run_pipeline_stage(
                    str(media), str(ws2), "judge", product_name="皇室婴驼毛大衣", ai_model="test-model",
                )
                self.assertEqual(len(wash1_calls), 3)
                self.assertFalse(res["s3_cache"]["hit"])
                self.assertTrue(res["s3_cache"]["refreshed"])

    def test_wash1_schema_invalidates_legacy_cache_and_merges_multi_chunk(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shared = root / "shared"
            ws = root / "edits" / "job1"
            ws.mkdir(parents=True)
            clauses = [
                {"id": i, "start": i * 5.0, "end": i * 5.0 + 2.0,
                 "text": f"皇室婴驼毛大衣核心面料工艺卖点段落{i:02d}" * 3, "usable": True}
                for i in range(12)
            ]
            pinyin = {"revision": "r1", "rules": []}
            ai_cfg = {"engine": "llm", "provider": "auto", "model": "test-model"}
            fp_old = pro_cut_cache.wash1_cache_key(
                clauses, pinyin, None, ai_cfg, vocab_fingerprint="v", schema_version="pro-cut-s3-v2",
            )
            fp_new = pro_cut_cache.wash1_cache_key(
                clauses, pinyin, None, ai_cfg, vocab_fingerprint="v",
            )
            self.assertEqual(pro_cut_cache.WASH1_SCHEMA_VERSION, "pro-cut-wash1-v9")
            fp_v8 = pro_cut_cache.wash1_cache_key(
                clauses, pinyin, None, ai_cfg, vocab_fingerprint="v", schema_version="pro-cut-wash1-v8",
            )
            fp_custom_pool = pro_cut_cache.wash1_cache_key(
                clauses, pinyin, None, ai_cfg, vocab_fingerprint="v", target_pool_seconds=(288, 396),
            )
            self.assertNotEqual(fp_v8, fp_new)
            self.assertNotEqual(fp_custom_pool, fp_new)
            self.assertNotEqual(fp_old, fp_new)
            loaded, hit_path = pro_cut_cache.load_wash1_cache(
                shared, fp_new, clauses, pro_cut_prompts.validate_wash1_response,
            )
            self.assertIsNone(loaded)
            self.assertIsNone(hit_path)

            chunk_calls = 0
            def fake_chunk_ai(model, prompt, schema, timeout):
                nonlocal chunk_calls
                chunk_calls += 1
                import re
                ids = [int(x) for x in re.findall(r"\[(\d+)\|", prompt)]
                # Return overlapping IDs plus an illegal ID 9999
                return {
                    "main_product": "皇室婴驼毛大衣",
                    "core_selling_points": ["安第斯皇室婴驼毛", f"工艺亮点{chunk_calls}"],
                    "selected_ids": ids[:2] + [9999],
                    "summary": f"第{chunk_calls}块",
                }

            judged, meta, calls, status = pro_cut_prepare.run_s3_wash1(
                clauses, str(ws), shared, "live.mp4", 60.0, pinyin,
                call_fn=fake_chunk_ai, model="test-model",
                single_pass_max_chars=300, chunk_max_chars=260, overlap_clauses=2,
            )
            self.assertGreater(chunk_calls, 1)
            self.assertEqual(meta["chunk_count"], chunk_calls)
            self.assertEqual(calls, chunk_calls)
            self.assertFalse(status["hit"])
            # Merged IDs are strictly unique, valid, and sorted chronologically
            ids_out = [c["id"] for c in judged]
            self.assertEqual(ids_out, sorted(set(ids_out)))
            self.assertNotIn(9999, ids_out)
            self.assertIn(9999, meta["dropped_invalid_ids"])


class Module2Wash2Wash3AndAntiCollisionTest(unittest.TestCase):
    def test_wash2_plan_b_anti_collision_and_wash3_approved_passthrough(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ws1 = root / "edits" / "job1"
            ws2 = root / "edits" / "job2"
            shared = root / "shared"
            ws1.mkdir(parents=True)
            ws2.mkdir(parents=True)

            # Wash 1 pool clauses (0, 1, 2 contiguous; 5, 6 contiguous; 7, 8 separate)
            clauses = [c for c in _sample_clauses() if c["id"] not in (3, 4)]
            wash1_meta = {
                "main_product": "皇室婴驼毛大衣",
                "core_selling_points": ["秘鲁安第斯皇室婴驼毛", "经典直筒廓形", "强捻抗皱手工双面呢"],
                "selected_ids": [c["id"] for c in clauses],
            }

            prompts_seen: list[str] = []
            def fake_ai_round1(model, prompt, schema, timeout):
                prompts_seen.append(prompt)
                if schema is pro_cut_prompts.WASH2_SCHEMA:
                    # Include illegal ID 888 and duplicate 1 to verify strict sanitization
                    return {
                        "main_product": "皇室婴驼毛大衣",
                        "hook_reason": "亮品+秘鲁安第斯皇室婴驼毛王炸开头",
                        "sections": [
                            {"role": "hook", "topic": "亮品王炸开头", "ids": [0]},
                            {"role": "selling_point", "topic": "珍稀面料工艺", "ids": [1, 2, 1, 888]},
                            {"role": "selling_point", "topic": "经典显瘦版型", "ids": [5, 6]},
                        ],
                        "ordered_ids": [0, 1, 2, 5, 6],
                    }
                # Wash 3 approves verbatim!
                return {
                    "approved": True,
                    "verdict_summary": "开头抓人且卖点连贯，无硬伤原样放行",
                    "issues": [],
                    "revised_sections": [],
                    "revised_ordered_ids": [],
                }

            with patch.dict(os.environ, {"LIVECUT_FILLER_RULES": str(root / "empty_filler.json")}):
                res1 = pro_cut_order.run_s4_order(
                    [dict(c) for c in clauses], str(ws1), shared, str(root / "dummy.mp4"), "dummy.mp4", 60.0,
                    call_fn=fake_ai_round1, model="test-model", target_seconds=(110.0, 130.0),
                    plugins={"filler": False, "breath": False}, wash1_meta=wash1_meta, job_id="job1",
                )
            # Round 1 must NOT lock "身材痛点" or push mechanical 20-35 clip KPI; must enforce story-flow + 110-130s + merged Wash 3 playback view
            self.assertEqual(res1["angle"], "自动选优")
            self.assertIn("110–130 秒", prompts_seen[0])
            self.assertIn("起 → 承 → 转 → 合", prompts_seen[0])
            self.assertIn("第 2 段必须直接紧扣 Hook", prompts_seen[0])
            self.assertIn("≤ 9.5 秒", prompts_seen[0])
            self.assertNotIn("20–35", prompts_seen[0])
            self.assertIn("宁缺毋滥", prompts_seen[0])
            self.assertNotIn("80–100", prompts_seen[0])
            self.assertIn("110–130s", prompts_seen[1])
            self.assertIn("【播放段 #1 | 合并 8.5s | 源 00:00–00:08", prompts_seen[1])
            self.assertIn("播放段 #2 有没有顺着 #1 往下接", prompts_seen[1])
            self.assertNotIn("20–35", prompts_seen[1])
            self.assertNotIn("80–100", prompts_seen[1])
            self.assertIn("不硬锁“身材痛点”", prompts_seen[0])
            self.assertEqual(res1["ordered_ids"], [0, 1, 2, 5, 6])
            self.assertEqual(res1["wash2"]["dropped_invalid_ids"], [888])
            self.assertTrue(res1["wash3"]["approved"])
            self.assertEqual(res1["wash3"]["status"], "approved")
            # Contiguous clauses [0, 1, 2] merged into 1 clip, [5, 6] merged into 1 clip!
            self.assertEqual(len(res1["selected_candidates"]), 2)
            self.assertEqual(res1["selected_candidates"][0]["members"], [0, 1, 2])
            self.assertEqual(res1["selected_candidates"][1]["members"], [5, 6])

            # Round 2 on same material: used_hook_ids=[0] injected, collides on attempt 1 -> retries to id=5!
            w2_calls = 0
            def fake_ai_round2(model, prompt, schema, timeout):
                nonlocal w2_calls
                if schema is pro_cut_prompts.WASH2_SCHEMA:
                    w2_calls += 1
                    self.assertIn("[0]", prompt)
                    self.assertIn("全新的高吸引力种草切入角度", prompt)
                    if w2_calls == 1:
                        return {
                            "main_product": "皇室婴驼毛大衣",
                            "hook_reason": "误复用旧开头",
                            "sections": [{"role": "hook", "topic": "旧开头", "ids": [0]},
                                         {"role": "selling_point", "topic": "卖点", "ids": [5, 6]}],
                            "ordered_ids": [0, 5, 6],
                        }
                    return {
                        "main_product": "皇室婴驼毛大衣",
                        "hook_reason": "换101801廓形显瘦新开头防撞车",
                        "sections": [
                            {"role": "hook", "topic": "经典廓形王炸开头", "ids": [5]},
                            {"role": "selling_point", "topic": "显瘦与工艺", "ids": [6, 7, 8]},
                        ],
                        "ordered_ids": [5, 6, 7, 8],
                    }
                return {
                    "approved": True, "verdict_summary": "放行", "issues": [],
                    "revised_sections": [], "revised_ordered_ids": [],
                }

            with patch.dict(os.environ, {"LIVECUT_FILLER_RULES": str(root / "empty_filler.json")}):
                res2 = pro_cut_order.run_s4_order(
                    [dict(c) for c in clauses], str(ws2), shared, str(root / "dummy.mp4"), "dummy.mp4", 60.0,
                    call_fn=fake_ai_round2, model="test-model", target_seconds=(80.0, 100.0),
                    plugins={"filler": False, "breath": False}, wash1_meta=wash1_meta, job_id="job2",
                )
            self.assertEqual(w2_calls, 2)
            self.assertEqual(res2["sections"][0]["ids"], [5])
            self.assertEqual(res2["edit_history"]["previous_count"], 1)
            self.assertEqual(res2["edit_history"]["used_hook_ids"], [0])

    def test_wash3_replaces_flaws_replenishes_duration_and_fallback_on_error(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ws_rev = root / "edits" / "job_rev"
            ws_fb = root / "edits" / "job_fb"
            shared = root / "shared"
            ws_rev.mkdir(parents=True)
            ws_fb.mkdir(parents=True)

            # Long synthetic pool (~130s) so replacing a flawed hook + replenishing hits 80-100s
            clauses = [
                {"id": 0, "start": 0.0, "end": 4.0, "text": "1米6以上穿长的159以下穿短的", "usable": True},
                {"id": 1, "start": 10.0, "end": 14.0, "text": "这件皇室婴驼毛大衣用的是安第斯头层绒毛", "usable": True},
                {"id": 2, "start": 20.0, "end": 55.0, "text": "手感软糯顺滑水波纹光泽手工双面呢工艺", "usable": True},
                {"id": 3, "start": 60.0, "end": 95.0, "text": "经典直筒廓形落肩剪裁微胖直接藏胯显瘦", "usable": True},
                {"id": 4, "start": 100.0, "end": 120.0, "text": "高支强捻抗皱不易起球穿十年不变形", "usable": True},
            ]
            wash1_meta = {"main_product": "皇室婴驼毛大衣", "core_selling_points": ["婴驼毛", "101801版型"]}

            def fake_ai_revise(model, prompt, schema, timeout):
                if schema is pro_cut_prompts.WASH2_SCHEMA:
                    return {
                        "main_product": "皇室婴驼毛大衣",
                        "hook_reason": "误选尺码答疑",
                        "sections": [
                            {"role": "hook", "topic": "误选开头", "ids": [0]},
                            {"role": "selling_point", "topic": "面料", "ids": [2]},
                            {"role": "selling_point", "topic": "版型", "ids": [3]},
                        ],
                        "ordered_ids": [0, 2, 3],
                    }
                # Wash 3 catches bad_opening (0), replaces with 1, and replenishes with 4 to reach 94s!
                return {
                    "approved": False,
                    "verdict_summary": "替换尺码答疑烂开头并补入工艺卖点保住94s容错体量",
                    "issues": [{"type": "bad_opening", "affected_ids": [0], "reason": "尺码身高答疑不能做开头"}],
                    "revised_sections": [
                        {"role": "hook", "topic": "亮品珍稀原料开头", "ids": [1]},
                        {"role": "selling_point", "topic": "面料工艺", "ids": [2]},
                        {"role": "selling_point", "topic": "经典版型", "ids": [3]},
                        {"role": "proof", "topic": "抗皱耐穿补足", "ids": [4, 7777]},  # 7777 filtered
                    ],
                    "revised_ordered_ids": [1, 2, 3, 4],
                }

            with patch.dict(os.environ, {"LIVECUT_FILLER_RULES": str(root / "empty_filler.json")}):
                res_rev = pro_cut_order.run_s4_order(
                    [dict(c) for c in clauses], str(ws_rev), shared, str(root / "dummy.mp4"), "dummy.mp4", 130.0,
                    call_fn=fake_ai_revise, model="test-model", target_seconds=(80.0, 100.0),
                    plugins={"filler": False, "breath": False}, wash1_meta=wash1_meta, job_id="job_rev",
                )
            self.assertEqual(res_rev["wash3"]["status"], "revised")
            self.assertEqual(res_rev["ordered_ids"], [1, 2, 3, 4])
            self.assertEqual(res_rev["wash3"]["removed_ids"], [0])
            self.assertEqual(res_rev["wash3"]["added_ids"], [1, 4])
            self.assertEqual(res_rev["wash3"]["dropped_invalid_ids"], [7777])
            self.assertGreaterEqual(res_rev["total_seconds"], 80.0)
            self.assertLessEqual(res_rev["total_seconds"], 100.0)

            # Exception during Wash 3 -> graceful fallback to Wash 2 without failing the job!
            def fake_ai_wash3_crash(model, prompt, schema, timeout):
                if schema is pro_cut_prompts.WASH2_SCHEMA:
                    return {
                        "main_product": "皇室婴驼毛大衣",
                        "hook_reason": "王炸开头",
                        "sections": [
                            {"role": "hook", "topic": "开头", "ids": [1]},
                            {"role": "selling_point", "topic": "正文", "ids": [2, 3]},
                        ],
                        "ordered_ids": [1, 2, 3],
                    }
                raise RuntimeError("simulated wash3 timeout")

            with patch.dict(os.environ, {"LIVECUT_FILLER_RULES": str(root / "empty_filler.json")}):
                res_fb = pro_cut_order.run_s4_order(
                    [dict(c) for c in clauses], str(ws_fb), root / "shared_fb", str(root / "dummy.mp4"), "dummy.mp4", 130.0,
                    call_fn=fake_ai_wash3_crash, model="test-model", target_seconds=(80.0, 100.0),
                    plugins={"filler": False, "breath": False}, wash1_meta=wash1_meta, job_id="job_fb",
                )
            self.assertTrue(res_fb["wash3"]["fallback"])
            self.assertEqual(res_fb["wash3"]["status"], "fallback")
            self.assertIn("simulated wash3 timeout", res_fb["wash3"]["error"])
            self.assertEqual(res_fb["ordered_ids"], [1, 2, 3])


class Module3ContiguousMergeAndRenderTest(unittest.TestCase):
    def test_contiguous_clause_natural_merge_respects_1s_gap_and_forbidden_barrier(self):
        all_clauses = [
            {"id": 10, "start": 10.0, "end": 12.0, "text": "这一件我们给到的全部产自于", "usable": True},
            {"id": 11, "start": 12.7, "end": 15.0, "text": "秘鲁安第斯山脉下面的皇室婴驼", "usable": True},  # gap 0.7s <= 1.0s -> merge!
            {"id": 12, "start": 16.3, "end": 18.5, "text": "手工双面呢缝制", "usable": True},               # gap 1.3s > 1.0s -> split
            {"id": 13, "start": 18.6, "end": 18.9, "text": "全网最低价买一送一", "usable": False},           # S2 forbidden barrier!
            {"id": 14, "start": 19.0, "end": 21.5, "text": "经典廓形穿二十年不变形", "usable": True},       # 12->14 gap 0.5s, MUST NOT merge across 13!
            {"id": 15, "start": 21.9, "end": 24.0, "text": "上身非常轻盈保暖", "usable": True},             # gap 0.4s -> merge with 14
        ]
        merged = pro_cut_selection.merge_contiguous_clauses([10, 11, 12, 14, 15], all_clauses)
        self.assertEqual(len(merged), 3)
        self.assertEqual(merged[0]["members"], [10, 11])
        self.assertEqual((merged[0]["start"], merged[0]["end"]), (10.0, 15.0))
        self.assertEqual(merged[1]["members"], [12])
        self.assertEqual((merged[1]["start"], merged[1]["end"]), (16.3, 18.5))
        self.assertEqual(merged[2]["members"], [14, 15])
        self.assertEqual((merged[2]["start"], merged[2]["end"]), (19.0, 24.0))

        # Reordered (non-increasing) adjacent IDs [14, 10] must NEVER merge
        reordered = pro_cut_selection.merge_contiguous_clauses([14, 10, 11], all_clauses)
        self.assertEqual([c["members"] for c in reordered], [[14], [10, 11]])

    def test_compliance_secondary_filter_blocks_leaks_and_preserves_whitelisted_and_specs(self):
        blocked_samples = [
            "它是Maslara的四大金刚之一的版型1018",
            "这一件衣服版型就是非常经典的Manuela",
            "进口源材料任何品牌直接给你卖到3900",
            "对平台有圈2819买到的是黄氏营图的长款",
            "原色是最贵的姐妹们",
            "你去罗尔平安娜专柜看一下",
            "这个款式是整个互联网的第一条",
            "今天有瞒减宝贝们赶快去凑单",
            "右上角有顶圈的话先去顶圈",
            "一个马甲我开了1000出头",
            "900多买送紧谁能给你做",
        ]
        for text in blocked_samples:
            self.assertIsNotNone(pro_cut_compliance.check_pro_cut_compliance(text), f"Must block: {text}")

        allowed_samples = [
            "穿进专柜毫无压力的万元级别质感",
            "毛的细度只有10微米左右光泽感特别好",
            "只有78/22这个黄金配比才是皇室婴驼",
            "120厘米长度穿起来气场非常足",
            "每年产量只有1%到5%非常稀缺",
            "零下30度去哈尔滨穿都完全不冷",
            "你买了一件能穿20年还可以传承",
            "这条裙子是2027年的春夏新款",
            "拿到手里一模一样的质感多元化单品",
        ]
        for text in allowed_samples:
            self.assertIsNone(pro_cut_compliance.check_pro_cut_compliance(text), f"Must NOT false-block: {text}")

        self.assertTrue(pro_cut_compliance.is_livestream_transition_opening("没有买双排扣的可以看一下这一件"))
        self.assertFalse(pro_cut_compliance.is_livestream_transition_opening("自带光感的皇室婴驼毛发光大衣"))

    def test_truncated_sentence_completion_and_drop_guard(self):
        all_clauses = [
            {"id": 1, "start": 0.0, "end": 3.5, "text": "自带光感的皇室婴驼毛大衣非常高级", "usable": True},
            # Truncated tail id=10 followed by compliant Wash1-unselected id=11 (gap 0.6s) -> auto-completed!
            {"id": 10, "start": 10.0, "end": 12.0, "text": "这一件我们给到的全部产自于", "usable": True},
            {"id": 11, "start": 12.6, "end": 15.0, "text": "秘鲁安第斯山脉高海拔幼驼绒", "usable": False,
             "reason": pro_cut_selection.WASH1_REJECT_REASON},
            # Truncated tail id=20 followed by non-compliant price clause id=21 -> MUST drop id=20, NEVER pull id=21!
            {"id": 20, "start": 20.0, "end": 22.0, "text": "高奢给不了你的原材料", "usable": True},
            {"id": 21, "start": 22.2, "end": 24.5, "text": "任何品牌直接卖到3900", "usable": False,
             "reason": pro_cut_selection.WASH1_REJECT_REASON},
        ]
        sections = [
            {"role": "hook", "topic": "发光大衣", "ids": [1]},
            {"role": "selling_point", "topic": "产地与工艺", "ids": [10, 20]},
        ]
        fixed_secs, fixed_ids, actions = pro_cut_selection.repair_truncated_run_tails(sections, all_clauses, max_gap=1.0)
        self.assertEqual(fixed_ids, [1, 10, 11])
        self.assertNotIn(20, fixed_ids)
        self.assertNotIn(21, fixed_ids)
        self.assertEqual([a["action"] for a in actions], ["completed", "dropped"])

    def test_wash3_guards_against_excessive_invalid_ids_and_abnormal_shrink(self):
        pool_by_id = {
            100: {"id": 100, "start": 0.0, "end": 4.0, "text": "小A版型宋锦马甲遮小腹显瘦"},
            101: {"id": 101, "start": 5.0, "end": 48.0, "text": "重锦四重纬织造丝光缎面细节"},
            102: {"id": 102, "start": 50.0, "end": 90.0, "text": "百分百桑蚕丝聚宝盆如意刺绣"},
        }
        wash2 = {
            "main_product": "国风宋锦小A马甲",
            "sections": [
                {"role": "hook", "topic": "小A遮小腹", "ids": [100]},
                {"role": "selling_point", "topic": "重锦工艺", "ids": [101, 102]},
            ],
            "ordered_ids": [100, 101, 102],
            "total_seconds": 87.0,
            "hook_seconds": 4.0,
        }
        # Wash 3 prompt must NOT prepend fake 01. 02. sequence numbers before [id|dur]
        w3_prompt = pro_cut_prompts.build_wash3_prompt(wash2, pool_by_id, [], (80.0, 100.0))
        self.assertNotIn("01. [100|", w3_prompt)
        self.assertIn("[100|4.0s]", w3_prompt)

        # Case 1: LLM hallucinates line numbers [1, 2, 3, 4, 5] -> falls back safely to Wash 2!
        secs1, ids1, rep1 = pro_cut_selection.apply_wash3_review(
            {
                "approved": False,
                "verdict_summary": "误用行号",
                "issues": [{"type": "repetition", "affected_ids": [2], "reason": "重复"}],
                "revised_sections": [{"role": "hook", "topic": "开头", "ids": [100, 1, 2, 3, 4, 5]}],
                "revised_ordered_ids": [100, 1, 2, 3, 4, 5],
            },
            wash2, pool_by_id, target_seconds=(80.0, 100.0),
        )
        self.assertTrue(rep1["fallback"])
        self.assertEqual(ids1, [100, 101, 102])

        # Case 2: Catastrophic truncation (120s -> 24s < 30s disaster floor) -> falls back safely to Wash 2!
        pool_disaster = {
            100: {"id": 100, "start": 0.0, "end": 24.0, "text": "小A版型宋锦马甲遮小腹显瘦"},
            101: {"id": 101, "start": 25.0, "end": 75.0, "text": "重锦四重纬织造丝光缎面细节"},
            102: {"id": 102, "start": 80.0, "end": 126.0, "text": "百分百桑蚕丝聚宝盆如意刺绣"},
        }
        wash2_120 = {
            "main_product": "国风宋锦小A马甲",
            "sections": [
                {"role": "hook", "topic": "小A遮小腹", "ids": [100]},
                {"role": "selling_point", "topic": "重锦工艺", "ids": [101, 102]},
            ],
            "ordered_ids": [100, 101, 102],
            "total_seconds": 120.0,
            "hook_seconds": 24.0,
        }
        secs2, ids2, rep2 = pro_cut_selection.apply_wash3_review(
            {
                "approved": False,
                "verdict_summary": "极端误删只剩24秒",
                "issues": [],
                "revised_sections": [{"role": "hook", "topic": "开头", "ids": [100]}],
                "revised_ordered_ids": [100],
            },
            wash2_120, pool_disaster, target_seconds=(55.0, 120.0),
        )
        self.assertTrue(rep2["fallback"])
        self.assertEqual(ids2, [100, 101, 102])

        # Case 3: Healthy de-fluffing (120s -> 60s) MUST be accepted, NOT reverted to bloated Wash 2!
        pool_slim = {
            100: {"id": 100, "start": 0.0, "end": 10.0, "text": "小A版型宋锦马甲遮小腹显瘦"},
            101: {"id": 101, "start": 15.0, "end": 65.0, "text": "重锦四重纬织造丝光缎面细节"},
            102: {"id": 102, "start": 70.0, "end": 130.0, "text": "重复车轱辘注水段落"},
        }
        secs3, ids3, rep3 = pro_cut_selection.apply_wash3_review(
            {
                "approved": False,
                "verdict_summary": "删掉60秒重复水话保留高密度60秒",
                "issues": [{"type": "repetition", "affected_ids": [102], "reason": "车轱辘复读"}],
                "revised_sections": [
                    {"role": "hook", "topic": "开头", "ids": [100]},
                    {"role": "selling_point", "topic": "核心工艺", "ids": [101]},
                ],
                "revised_ordered_ids": [100, 101],
            },
            wash2_120, pool_slim, target_seconds=(55.0, 120.0),
        )
        self.assertFalse(rep3["fallback"])
        self.assertEqual(rep3["status"], "revised")
        self.assertEqual(ids3, [100, 101])
        self.assertEqual(rep3["after_seconds"], 60.0)

    def test_category_keywords_and_local_chronology_restore(self):
        self.assertIn("大衣", pro_cut_selection.extract_category_keywords("皇室婴驼毛大衣"))
        self.assertIn("裙子", pro_cut_selection.extract_category_keywords("精纺羊毛刺绣A字半身裙"))
        self.assertIn("马甲", pro_cut_selection.extract_category_keywords("聚宝盆如意宋锦马甲"))

        clauses = [
            # Intra-section reversal in hook (<= 12s): 553 (1122.2s) placed before 552 (1119.8s) -> fixed!
            {"id": 552, "start": 1119.8, "end": 1122.2, "text": "整个侧腰位是做的一个钉珠刺绣的"},
            {"id": 553, "start": 1122.2, "end": 1124.0, "text": "大身做到的是50精纺羊毛半身裙"},
            # Intra-section > 12s gap: must NOT reorder
            {"id": 600, "start": 1200.0, "end": 1203.0, "text": "高腰A字版型拉长比例"},
            {"id": 610, "start": 1220.0, "end": 1223.0, "text": "垂坠感非常强不显胯"},
            # Cross-section clauses within 12s: MUST NEVER be pulled across sections!
            {"id": 25, "start": 71.5, "end": 74.1, "text": "而且这个细节我们做的是小葫芦"},
            {"id": 403, "start": 955.9, "end": 959.6, "text": "你们看侧腰位这里有两个小葫芦"},
            {"id": 404, "start": 959.6, "end": 962.0, "text": "寓意着葫芦整个大身面料聚宝盆"},
            {"id": 405, "start": 962.0, "end": 964.9, "text": "然后小钱币还有如意对不对"},
            {"id": 10, "start": 10.0, "end": 14.0, "text": "重锦四重纬高支高密织造"},
        ]
        sections = [
            {"role": "hook", "topic": "开头", "ids": [553, 552]},
            {"role": "selling_point", "topic": "聚宝盆", "ids": [404, 405]},
            {"role": "selling_point", "topic": "小葫芦", "ids": [25]},
            {"role": "selling_point", "topic": "侧腰葫芦", "ids": [403]},
            {"role": "proof", "topic": "版型工艺", "ids": [610, 600, 10]},
        ]
        fixed_secs, fixed_ids, fixes = pro_cut_selection.restore_local_chronology(sections, clauses)
        self.assertEqual(fixed_secs[0]["ids"], [552, 553])
        # Cross-section [403] stays in its own section (NOT pulled before [404, 405]); >12s [610, 600] untouched!
        self.assertEqual(fixed_ids, [552, 553, 404, 405, 25, 403, 610, 600, 10])
        self.assertEqual(len(fixes), 1)
        self.assertEqual(fixes[0]["scope"], "intra_section")

    def test_wash3_precheck_hints_catch_missing_category_care_stumble_fragmentation_and_redundancy(self):
        clauses = [
            {"id": 1, "start": 0.0, "end": 3.5, "text": "大身做到的是50精纺羊毛强捻工艺", "usable": True},
            {"id": 2, "start": 10.0, "end": 14.0, "text": "不是宋锦不是蜀锦是宋锦质感", "usable": True},
            {"id": 3, "start": 20.0, "end": 24.0, "text": "国产羊驼毛20微米我们10微米细度", "usable": True},
            {"id": 4, "start": 60.0, "end": 64.0, "text": "国产羊驼毛都是20到60微米我们10微米细度", "usable": True},
            {"id": 5, "start": 100.0, "end": 101.2, "text": "是同一种工艺的", "usable": True},
            {"id": 6, "start": 130.0, "end": 131.3, "text": "羊毛专用洗液不要机洗", "usable": True},
            {"id": 7, "start": 160.0, "end": 161.2, "text": "它大概有6个切缝", "usable": True},
            {"id": 8, "start": 190.0, "end": 192.0, "text": "来大衣给我一下你看我披在肩膀上", "usable": True},
            {"id": 9, "start": 220.0, "end": 223.5, "text": "这条半身裙比较显没有肚子超显瘦", "usable": True},
        ]
        wash2 = {
            "main_product": "羊毛刺绣半身裙",
            "sections": [
                {"role": "hook", "topic": "开头", "ids": [1]},
                {"role": "selling_point", "topic": "正文", "ids": [2, 3, 4, 5, 6, 7, 8]},
            ],
            "ordered_ids": [1, 2, 3, 4, 5, 6, 7, 8],
            "hook_ids": [1],
            "total_seconds": 21.2,
            "hook_seconds": 3.5,
        }
        hints = pro_cut_selection.build_wash3_precheck_hints(wash2, clauses, clauses)
        hint_types = {h["type"] for h in hints}
        # Literal category lock removed; flat manual spec opening triggers bad_opening instead!
        self.assertNotIn("missing_product_in_opening", hint_types)
        self.assertIn("bad_opening", hint_types)
        self.assertIn("fragmented_or_disordered", hint_types)  # 3 consecutive <1.6s clips: 5, 6, 7
        self.assertIn("bloated_or_live_filler", hint_types)    # id=8 assistant direction
        self.assertIn("fluff_or_qa", hint_types)
        self.assertIn("repetition", hint_types)
        open_hint = next(h for h in hints if h["type"] == "bad_opening")
        self.assertIn("[9|", open_hint["message"])

        # Clean opening with punch + coherent body -> 0 hints!
        clean_w2 = {
            "main_product": "羊毛刺绣半身裙",
            "sections": [{"role": "hook", "topic": "开头", "ids": [9]}],
            "ordered_ids": [9],
            "hook_ids": [9],
            "total_seconds": 3.5,
            "hook_seconds": 3.5,
        }
        self.assertEqual(pro_cut_selection.build_wash3_precheck_hints(clean_w2, clauses, clauses), [])

    def test_killer_hook_unbound_from_literal_category_and_blocks_connectors_and_manual_specs(self):
        clauses = [
            {"id": 1, "start": 0.0, "end": 3.6, "text": "红色的想买到一件高级且好看的真的很少但这一件完全可以", "usable": True},
            {"id": 2, "start": 10.0, "end": 13.5, "text": "这件红衣服我怕你买回去你女儿给你抢着穿", "usable": True},
            {"id": 3, "start": 20.0, "end": 23.2, "text": "这款似红色位移里面真算天花板了没有太好看的", "usable": True},
            {"id": 4, "start": 30.0, "end": 32.5, "text": "而且这件衣服它是偏瘦型的里面做了得容的", "usable": True},
            {"id": 5, "start": 40.0, "end": 42.8, "text": "我卫衣的料子里面做了德荣的腐了一层德荣", "usable": True},
            {"id": 6, "start": 50.0, "end": 51.4, "text": "裤子是中低腰的", "usable": True},
        ]
        # True killer hooks without literal "卫衣" MUST pass with 0 opening hints!
        for hid in (1, 2, 3):
            w2 = {
                "main_product": "红色拼色德绒正肩卫衣",
                "sections": [{"role": "hook", "topic": "真王炸", "ids": [hid]}],
                "ordered_ids": [hid],
                "hook_ids": [hid],
                "total_seconds": 3.5,
                "hook_seconds": 3.5,
            }
            hints = pro_cut_selection.build_wash3_precheck_hints(w2, clauses, clauses)
            self.assertEqual(hints, [], f"Killer hook id={hid} should not trigger hints: {hints}")

        # Bad opening connector ("而且...") triggers P0 bad_opening_connector
        conn_w2 = {
            "main_product": "红色拼色德绒正肩卫衣",
            "sections": [{"role": "hook", "topic": "残头", "ids": [4]}],
            "ordered_ids": [4],
            "hook_ids": [4],
            "total_seconds": 2.5,
            "hook_seconds": 2.5,
        }
        conn_hints = pro_cut_selection.build_wash3_precheck_hints(conn_w2, clauses, clauses)
        self.assertTrue(any(h["type"] == "bad_opening_connector" and h["severity"] == "P0" for h in conn_hints))

        # Manual spec pseudo-hooks ("我卫衣的料子里面做了德荣...", "裤子是中低腰的") trigger bad_opening
        self.assertIsNotNone(pro_cut_selection.is_manual_spec_opening(clauses[4]["text"]))
        self.assertIsNotNone(pro_cut_selection.is_manual_spec_opening(clauses[5]["text"]))

        # Wash 2 auto-retries when attempt 1 picks a bad connector opening
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ws = root / "edits" / "job_conn"
            ws.mkdir(parents=True)
            w2_attempts = 0

            def fake_ai_conn(model, prompt, schema, timeout):
                nonlocal w2_attempts
                if schema is pro_cut_prompts.WASH2_SCHEMA:
                    w2_attempts += 1
                    if w2_attempts == 1:
                        return {
                            "main_product": "红色拼色德绒正肩卫衣",
                            "hook_reason": "误选残头",
                            "sections": [{"role": "hook", "topic": "残头", "ids": [4]},
                                         {"role": "selling_point", "topic": "色感", "ids": [1]}],
                            "ordered_ids": [4, 1],
                        }
                    return {
                        "main_product": "红色拼色德绒正肩卫衣",
                        "hook_reason": "痛点反差王炸开头",
                        "sections": [{"role": "hook", "topic": "反差王炸", "ids": [1]},
                                     {"role": "selling_point", "topic": "德绒", "ids": [4]}],
                        "ordered_ids": [1, 4],
                    }
                return {"approved": True, "verdict_summary": "放行", "issues": [],
                        "revised_sections": [], "revised_ordered_ids": []}

            with patch.dict(os.environ, {"LIVECUT_FILLER_RULES": str(root / "empty_filler.json")}):
                res = pro_cut_order.run_s4_order(
                    [dict(c) for c in clauses[:5]], str(ws), root / "shared",
                    str(root / "dummy.mp4"), "dummy.mp4", 60.0,
                    call_fn=fake_ai_conn, model="test-model", target_seconds=(80.0, 100.0),
                    plugins={"filler": False, "breath": False},
                    wash1_meta={"main_product": "红色拼色德绒正肩卫衣", "core_selling_points": ["拼色红", "德绒"]},
                )
            self.assertEqual(w2_attempts, 2)
            self.assertEqual(res["sections"][0]["ids"], [1])

    def test_subject_word_exemption_and_pinyin_selling_point_dispersion(self):
        # 1) Two clips both mentioning "红色卫衣" / "红色位移" on different dimensions -> ZERO repetition alerts!
        subject_clips = [
            {"id": 1, "start": 0.0, "end": 4.0, "text": "这件红色卫衣深红压浅红一点都不俗气非常显白", "members": [1]},
            {"id": 2, "start": 10.0, "end": 14.0, "text": "这件红色位移把肩线改成正肩落肩完全不显壮", "members": [2]},
            {"id": 3, "start": 20.0, "end": 24.0, "text": "这件红色卫衣全手工切割分割线工艺超重工", "members": [3]},
            {"id": 4, "start": 30.0, "end": 34.0, "text": "这件红色卫衣底摆是直的遮小肚子不挑身材", "members": [4]},
        ]
        self.assertEqual(
            pro_cut_selection.detect_cross_segment_repetitions(subject_clips, main_product="红色拼色德绒正肩卫衣"),
            [],
        )
        self.assertEqual(
            pro_cut_selection.detect_selling_point_dispersion(subject_clips, main_product="红色拼色德绒正肩卫衣"),
            [],
        )

        # 2) Non-subject selling point normalized via pinyin (得容/德荣/德绒/短容) scattered across >=3 non-adjacent runs
        scattered_clips = [
            {"id": 10, "start": 0.0, "end": 3.0, "text": "里面做了得容的保暖又亲肤", "members": [10]},
            {"id": 20, "start": 10.0, "end": 13.0, "text": "深红压浅红显白又高级", "members": [20]},
            {"id": 30, "start": 20.0, "end": 23.0, "text": "我们给到的是德荣面料更板正", "members": [30]},
            {"id": 40, "start": 30.0, "end": 33.0, "text": "全手工切割分割线非常费事", "members": [40]},
            {"id": 50, "start": 40.0, "end": 43.0, "text": "短容底容紧密实一点都不显胖", "members": [50]},
        ]
        disp = pro_cut_selection.detect_selling_point_dispersion(scattered_clips, main_product="红色拼色德绒正肩卫衣")
        self.assertTrue(any(d["topic"] == "德绒" and d["non_adjacent_runs"] >= 3 for d in disp), disp)

        # 3) Jeans main_product exempts "牛仔", while non-jeans main_product tracks scattered 牛仔/蓝牛/白牛
        jeans_clips = [
            {"id": 1, "start": 0.0, "end": 3.0, "text": "这条牛仔裤修饰假胯宽", "members": [1]},
            {"id": 2, "start": 10.0, "end": 13.0, "text": "经典版型穿十年不过时", "members": [2]},
            {"id": 3, "start": 20.0, "end": 23.0, "text": "牛仔裤一年四季都能穿", "members": [3]},
            {"id": 4, "start": 30.0, "end": 33.0, "text": "大脚口设计拉长腿部线条", "members": [4]},
            {"id": 5, "start": 40.0, "end": 43.0, "text": "这条牛仔裤颜色越洗越高级", "members": [5]},
        ]
        self.assertEqual(
            [d for d in pro_cut_selection.detect_selling_point_dispersion(jeans_clips, main_product="微弹中低腰大脚口牛仔裤")
             if "牛仔" in d["topic"]],
            [],
        )

    def test_wash3_p0_anti_lie_guard_and_overlong_slim_dedup_placement(self):
        clauses = [
            {"id": 1, "start": 0.0, "end": 2.5, "text": "而且这件衣服它是偏瘦型的里面做了得容的", "usable": True},
            {"id": 2, "start": 10.0, "end": 13.5, "text": "红色的想买到一件高级且好看的真的很少但这一件完全可以", "usable": True},
            {"id": 3, "start": 20.0, "end": 24.0, "text": "它是深红压浅红所以一点都不俗气", "usable": True},
            {"id": 4, "start": 30.0, "end": 34.0, "text": "全手工切割分割线非常费事", "usable": True},
            {"id": 5, "start": 40.0, "end": 44.0, "text": "你冬天过年能穿平时日常也能穿", "usable": True},
            {"id": 6, "start": 50.0, "end": 54.0, "text": "新年能穿平时能穿自己能穿孩子能穿", "usable": True},
            {"id": 7, "start": 60.0, "end": 63.5, "text": "买一件过年穿的红色平时日常穿也很自然", "usable": True},   # Duplicate of 5 & 6!
            {"id": 8, "start": 70.0, "end": 73.5, "text": "整件衣服洗完不变形也不起球", "usable": True},          # Fresh proof!
        ]
        by_id = {c["id"]: c for c in clauses}
        # 1) Wash 3 lies and returns approved=True despite bad opening connector [1] -> P0 guard overrides & repairs!
        wash2_bad = {
            "main_product": "红色拼色德绒正肩卫衣",
            "sections": [
                {"role": "hook", "topic": "残头", "ids": [1]},
                {"role": "selling_point", "topic": "色感", "ids": [2, 3]},
            ],
            "ordered_ids": [1, 2, 3],
            "total_seconds": 10.0,
            "hook_seconds": 2.5,
        }
        g_secs, g_ids, g_rep = pro_cut_selection.apply_wash3_review(
            {"approved": True, "verdict_summary": "放行", "issues": [], "revised_sections": [], "revised_ordered_ids": []},
            wash2_bad, by_id, all_clauses=clauses, pool_clauses=clauses,
        )
        self.assertTrue(g_rep["p0_guard_triggered"])
        self.assertFalse(g_rep["approved"])
        self.assertEqual(g_rep["status"], "p0_guarded")
        self.assertEqual(g_ids[0], 2)  # Promoted killer hook [2], no longer starts with "而且"!

        # 2) overlong_slim filters duplicate replenish [7] and places fresh [8] in core body (NOT blindly before CTA!)
        sections_before = [
            {"role": "hook", "topic": "反差王炸", "ids": [2]},
            {"role": "selling_point", "topic": "色感与工艺", "ids": [3, 4]},
            {"role": "styling", "topic": "日常搭配", "ids": [5]},
            {"role": "cta", "topic": "新年收口", "ids": [6]},
        ]
        overlong = [{"clip_index": 2, "members": [3, 4], "duration": 11.0}]
        slim_secs, slim_ids, slim_rep = pro_cut_selection.apply_overlong_slim_response(
            {"replacements": [{"clip_index": 2, "keep_ids": [3], "reason": "压时长"}], "replenish_ids": [7, 8]},
            sections_before, overlong, by_id, clauses, main_product="红色拼色德绒正肩卫衣",
        )
        self.assertIn(7, slim_rep["skipped_duplicate_replenish_ids"])
        self.assertEqual(slim_rep["added_ids"], [8])
        # Fresh [8] must be placed in core body zone (after selling_point, BEFORE styling & cta!)
        roles = [s["role"] for s in slim_secs]
        self.assertEqual(roles, ["hook", "selling_point", "proof", "styling", "cta"])
        self.assertEqual(slim_ids, [2, 3, 8, 5, 6])

    def test_punchy_pacing_overlong_detection_bloated_filler_and_slim_cap(self):
        # 1) 28 punchy 4.3s segments (~120.4s total, within 20-35 clips for 110-130s) MUST NOT trigger fragmentation false positive!
        punchy_clauses = [
            {"id": i, "start": i * 20.0, "end": i * 20.0 + 4.3,
             "text": f"这件大衣第{i}个核心卖点亮点编号{i:02d}实测表现极佳", "usable": True}
            for i in range(28)
        ]
        punchy_w2 = {
            "main_product": "皇室婴驼毛大衣",
            "sections": [{"role": "hook", "topic": "开头", "ids": [0]},
                         {"role": "selling_point", "topic": "金句", "ids": list(range(1, 28))}],
            "ordered_ids": list(range(28)),
            "hook_ids": [0],
            "total_seconds": 120.4,
            "hook_seconds": 4.3,
        }
        punchy_hints = pro_cut_selection.build_wash3_precheck_hints(
            punchy_w2, punchy_clauses, punchy_clauses, target_seconds=(110.0, 130.0),
        )
        self.assertEqual([h for h in punchy_hints if h["type"] == "fragmented_or_disordered"], [])
        self.assertEqual([h for h in punchy_hints if h["type"] == "overlong_segment"], [])

        # 2) Bloated 14.5s contiguous segment triggers P0 overlong_segment + bloated_or_live_filler
        bloated_clauses = [
            {"id": 1, "start": 0.0, "end": 3.5, "text": "会发光的皇室婴驼毛大衣自带光泽感", "usable": True},
            {"id": 10, "start": 20.0, "end": 23.5, "text": "所以你说能长出这么均匀的颜色肯定是不多的对吧", "usable": True},
            {"id": 11, "start": 23.7, "end": 27.5, "text": "因为羊驼有白的灰的黄的它长的还有黄的", "usable": True},
            {"id": 12, "start": 27.8, "end": 31.0, "text": "我跟你说能明白吗所以它这么亮所以它这么亮", "usable": True},
            {"id": 13, "start": 31.2, "end": 34.5, "text": "花色是染不出来的这个原色是长出来的", "usable": True},
            {"id": 20, "start": 60.0, "end": 64.0, "text": "零下30度去哈尔滨穿都完全不冷", "usable": True},
        ]
        bloated_w2 = {
            "main_product": "皇室婴驼毛大衣",
            "sections": [{"role": "hook", "topic": "开头", "ids": [1]},
                         {"role": "selling_point", "topic": "原色", "ids": [10, 11, 12, 13]}],
            "ordered_ids": [1, 10, 11, 12, 13],
            "hook_ids": [1],
            "total_seconds": 18.0,
            "hook_seconds": 3.5,
        }
        b_hints = pro_cut_selection.build_wash3_precheck_hints(bloated_w2, bloated_clauses, bloated_clauses)
        self.assertTrue(any(h["type"] == "overlong_segment" and h["severity"] == "P0" for h in b_hints))
        self.assertTrue(any(h["type"] == "bloated_or_live_filler" for h in b_hints))

        # 3) Laundry list detection
        self.assertIsNotNone(pro_cut_selection.is_bloated_or_live_filler("搭毛衫搭毛衣搭T恤搭长袖搭衬衫随便穿"))

        # 4) Focused slimming pass in run_s4_order slims >10s clip & replenishes id=20; deterministic cap also protects!
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ws = root / "edits" / "job_slim"
            ws.mkdir(parents=True)
            slim_calls = 0

            def fake_ai_slim(model, prompt, schema, timeout):
                nonlocal slim_calls
                if schema is pro_cut_prompts.WASH2_SCHEMA:
                    return {
                        "main_product": "皇室婴驼毛大衣",
                        "hook_reason": "发光大衣开场",
                        "sections": [
                            {"role": "hook", "topic": "发光大衣", "ids": [1]},
                            {"role": "selling_point", "topic": "原色", "ids": [10, 11, 12, 13]},
                        ],
                        "ordered_ids": [1, 10, 11, 12, 13],
                    }
                if schema is pro_cut_prompts.WASH3_SCHEMA:
                    # Simulate Wash 3 lazily approving despite >10s segment!
                    return {
                        "approved": True, "verdict_summary": "放行", "issues": [],
                        "revised_sections": [], "revised_ordered_ids": [],
                    }
                # Focused OVERLONG_SLIM_SCHEMA call slims clip #2 down to golden quote [13] and replenishes [20]!
                slim_calls += 1
                self.assertIs(schema, pro_cut_prompts.OVERLONG_SLIM_SCHEMA)
                return {
                    "replacements": [{"clip_index": 2, "keep_ids": [13], "reason": "删11秒铺垫留原色金句"}],
                    "replenish_ids": [20],
                }

            with patch.dict(os.environ, {"LIVECUT_FILLER_RULES": str(root / "empty_filler.json")}):
                res = pro_cut_order.run_s4_order(
                    [dict(c) for c in bloated_clauses], str(ws), root / "shared",
                    str(root / "dummy.mp4"), "dummy.mp4", 70.0,
                    call_fn=fake_ai_slim, model="test-model", target_seconds=(80.0, 100.0),
                    plugins={"filler": False, "breath": False},
                    wash1_meta={"main_product": "皇室婴驼毛大衣", "core_selling_points": ["原色", "零下30度"]},
                )
            self.assertEqual(slim_calls, 1)
            self.assertEqual(res["ordered_ids"], [1, 13, 20])
            self.assertTrue(all(c["end"] - c["start"] <= 10.0 for c in res["selected_candidates"]))

        # 5) Deterministic hard cap trims bloated sub-clauses first when LLM slimming fails (strict <= 9.5s)
        capped_secs, capped_ids, cap_acts = pro_cut_selection.enforce_clip_duration_cap(
            [{"role": "hook", "topic": "开头", "ids": [1]},
             {"role": "selling_point", "topic": "原色", "ids": [10, 11, 12, 13]}],
            bloated_clauses, hard_max_seconds=9.5, target_cap_seconds=8.5,
        )
        self.assertTrue(cap_acts)
        self.assertIn(13, capped_ids)
        capped_clips = pro_cut_selection.merge_contiguous_clauses(capped_ids, bloated_clauses)
        self.assertTrue(all(c["end"] - c["start"] <= 9.5 for c in capped_clips))

    def test_cross_segment_non_adjacent_repetition_detection_and_multi_dimension_clean(self):
        # 3 non-adjacent segments (ids 20, 40, 60) all repeating micron fineness comparison (>28s total)
        clauses = [
            {"id": 10, "start": 0.0, "end": 4.0, "text": "会发光的皇室婴驼毛大衣上身自带光泽感", "usable": True},
            {"id": 20, "start": 20.0, "end": 35.0, "text": "一般国产羊驼毛细度25到55微米我们这件只有10微米直径所以特别亮", "usable": True},
            {"id": 30, "start": 60.0, "end": 70.0, "text": "它是一粒扣直筒版型显高显瘦", "usable": True},
            {"id": 40, "start": 100.0, "end": 112.0, "text": "它的毛细度是10微米国产羊驼毛细度20微米亮度细腻度不一样", "usable": True},
            {"id": 50, "start": 140.0, "end": 150.0, "text": "原色生长不是染出来的深灰浅灰质感", "usable": True},
            {"id": 60, "start": 180.0, "end": 195.0, "text": "这种稀缺原料毛的细度只有10毂米左右国产羊驼毛20微米以上完全比不了", "usable": True},
        ]
        wash2 = {
            "main_product": "皇室婴驼毛大衣",
            "sections": [
                {"role": "hook", "topic": "发光大衣", "ids": [10]},
                {"role": "selling_point", "topic": "正文", "ids": [20, 30, 40, 50, 60]},
            ],
            "ordered_ids": [10, 20, 30, 40, 50, 60],
            "hook_ids": [10],
            "total_seconds": 66.0,
            "hook_seconds": 4.0,
        }
        hints = pro_cut_selection.build_wash3_precheck_hints(wash2, clauses, clauses)
        rep_hints = [h for h in hints if h["type"] == "repetition" and h["severity"] == "WARN"]
        self.assertEqual(len(rep_hints), 1)
        self.assertEqual(rep_hints[0]["affected_ids"], [20, 40, 60])
        self.assertIn("跨段重复", rep_hints[0]["message"])
        self.assertIn("55–120s", rep_hints[0]["message"])
        self.assertIn("严禁为凑", rep_hints[0]["message"])
        custom_hints = pro_cut_selection.build_wash3_precheck_hints(
            wash2, clauses, clauses, target_seconds=(90.0, 120.0),
        )
        custom_rep = [h for h in custom_hints if h["type"] == "repetition" and h["severity"] == "WARN"]
        self.assertIn("90–120s", custom_rep[0]["message"])

        # Multi-dimension diverse script (each dimension covered once) -> 0 repetition alerts!
        diverse = [
            {"id": 10, "start": 0.0, "end": 4.0, "text": "会发光的皇室婴驼毛大衣上身自带光泽感", "usable": True},
            {"id": 20, "start": 20.0, "end": 35.0, "text": "国产羊驼毛20微米我们这件10微米细度特别丝滑", "usable": True},
            {"id": 30, "start": 60.0, "end": 70.0, "text": "一粒扣直筒版型翻领两穿显瘦显高", "usable": True},
            {"id": 40, "start": 100.0, "end": 110.0, "text": "零下30度大东北单穿都非常保暖", "usable": True},
            {"id": 50, "start": 140.0, "end": 150.0, "text": "去年买到今年穿了一年完全不起球也不粘毛", "usable": True},
        ]
        diverse_w2 = {
            "main_product": "皇室婴驼毛大衣",
            "sections": [{"role": "hook", "topic": "发光大衣", "ids": [10]},
                         {"role": "selling_point", "topic": "多维卖点", "ids": [20, 30, 40, 50]}],
            "ordered_ids": [10, 20, 30, 40, 50],
            "hook_ids": [10],
            "total_seconds": 49.0,
            "hook_seconds": 4.0,
        }
        diverse_hints = pro_cut_selection.build_wash3_precheck_hints(diverse_w2, diverse, diverse)
        self.assertEqual([h for h in diverse_hints if h["type"] == "repetition"], [])

    def test_story_flow_prompts_short_fragments_jump_cuts_9_5s_cap_and_severe_rep_guard(self):
        # 1) Overlong 9.2s triggers WARN precheck; 9.8s triggers P0 + Wash 3 inline badge + hard cap <= 9.5s (even in Hook!)
        clauses_cap = [
            {"id": 1, "start": 0.0, "end": 3.5, "text": "红色的想买到一件高级且好看的真的很少但这一件完全可以", "usable": True},
            {"id": 2, "start": 3.7, "end": 6.8, "text": "深红压浅红所以上身特别显白不俗气", "usable": True},
            {"id": 3, "start": 7.0, "end": 9.8, "text": "整件衣服走线和领口都做得非常板正", "usable": True},  # 1+2+3 = 9.8s > 9.5s!
            {"id": 10, "start": 30.0, "end": 34.5, "text": "里面做了德绒穿上去贴肤暖和又不显壮", "usable": True},
            {"id": 11, "start": 34.7, "end": 39.2, "text": "冬天控温自发热一件就能顶两件穿", "usable": True},  # 10+11 = 9.2s (WARN >9.0s, <=9.5s)
        ]
        w2_cap = {
            "main_product": "红色拼色德绒正肩卫衣",
            "sections": [
                {"role": "hook", "topic": "超长王炸钩子", "ids": [1, 2, 3]},
                {"role": "selling_point", "topic": "德绒保暖", "ids": [10, 11]},
            ],
            "ordered_ids": [1, 2, 3, 10, 11],
            "hook_ids": [1, 2, 3],
            "total_seconds": 19.0,
            "hook_seconds": 9.8,
        }
        hints_cap = pro_cut_selection.build_wash3_precheck_hints(w2_cap, clauses_cap, clauses_cap)
        overlong_hints = [h for h in hints_cap if h["type"] == "overlong_segment"]
        self.assertEqual(len(overlong_hints), 2)
        self.assertEqual(overlong_hints[0]["severity"], "P0")
        self.assertEqual(overlong_hints[1]["severity"], "WARN")

        # Wash 3 prompt renders actual merged playback segments with timestamps & warning flags (no "01. [id|" prefix)
        w3_prompt = pro_cut_prompts.build_wash3_prompt(
            w2_cap, {c["id"]: c for c in clauses_cap}, [], (110.0, 130.0), all_clauses=clauses_cap,
        )
        self.assertIn("【播放段 #1 | 合并 9.8s ⚠超9.5s硬红线 | 源 00:00–00:10", w3_prompt)
        self.assertIn("【播放段 #2 | 合并 9.2s ⚠超9.0s预警 | 源 00:30–00:39", w3_prompt)
        self.assertNotIn("01. [1|", w3_prompt)
        self.assertIn("前 10 秒吸引力、承接", w3_prompt)
        self.assertIn("`hook` 与 `cta` 边界铁律", w3_prompt)
        self.assertIn("结构顺滑度", w3_prompt)

        # Deterministic 9.5s hard cap trims even an overlong multi-clause hook while strictly protecting hook first clause [1]
        capped_secs, capped_ids, cap_acts = pro_cut_selection.enforce_clip_duration_cap(
            w2_cap["sections"], clauses_cap,
        )
        self.assertTrue(cap_acts)
        self.assertEqual(capped_ids[0], 1)
        capped_merged = pro_cut_selection.merge_contiguous_clauses(capped_ids, clauses_cap)
        self.assertTrue(all(c["end"] - c["start"] <= 9.5 + 1e-6 for c in capped_merged), capped_merged)

        # 2) Isolated <1.8s short fragments (>=4 across video) & structural back-and-forth jump cuts trigger hints
        jumpy_clauses = [
            {"id": 1, "start": 5.0, "end": 8.5, "text": "红色的想买到一件高级且好看的真的很少但这一件完全可以", "usable": True},
            {"id": 2, "start": 600.0, "end": 601.3, "text": "正肩必须正肩", "usable": True},
            {"id": 3, "start": 100.0, "end": 101.4, "text": "你们看一下里面的德绒", "usable": True},
            {"id": 4, "start": 900.0, "end": 903.5, "text": "全手工切割分割线做工极其考究", "usable": True},
            {"id": 5, "start": 200.0, "end": 201.5, "text": "领子不勒脖子", "usable": True},
            {"id": 6, "start": 1100.0, "end": 1103.5, "text": "底摆直筒设计遮住小肚子完全不显胖", "usable": True},
            {"id": 7, "start": 300.0, "end": 301.2, "text": "特别显白耐看", "usable": True},
            {"id": 8, "start": 1300.0, "end": 1303.8, "text": "过年走亲戚日常搭大衣都巨高级", "usable": True},
        ]
        jumpy_w2 = {
            "main_product": "红色拼色德绒正肩卫衣",
            "sections": [
                {"role": "hook", "topic": "王炸开头", "ids": [1]},
                {"role": "selling_point", "topic": "零碎拼凑", "ids": [2, 3, 4, 5, 6, 7, 8]},
            ],
            "ordered_ids": [1, 2, 3, 4, 5, 6, 7, 8],
            "hook_ids": [1],
            "total_seconds": 19.7,
            "hook_seconds": 3.5,
        }
        jumpy_hints = pro_cut_selection.build_wash3_precheck_hints(jumpy_w2, jumpy_clauses, jumpy_clauses)
        frag_msgs = [h["message"] for h in jumpy_hints if h["type"] == "fragmented_or_disordered"]
        self.assertTrue(any("<1.8s" in m for m in frag_msgs), frag_msgs)
        self.assertTrue(any("频繁跨大时间轴来回跳切" in m for m in frag_msgs), frag_msgs)

        # Clean 4-block story-flow script (coherent source intervals per block, 3-7s clips) triggers ZERO jump-cut / short-frag hints
        smooth_clauses = [
            {"id": 1, "start": 400.0, "end": 404.0, "text": "红色的想买到一件高级且好看的真的很少但这一件完全可以", "usable": True},
            {"id": 2, "start": 405.5, "end": 409.5, "text": "它是深红压浅红的调色所以黄皮穿也巨显白不俗气", "usable": True},
            {"id": 3, "start": 100.0, "end": 104.0, "text": "里面贴肤德绒暖和轻薄冬天单穿也不显臃肿", "usable": True},
            {"id": 4, "start": 106.0, "end": 110.0, "text": "高支紧实织法穿一整个冬天都不起球不变形", "usable": True},
            {"id": 5, "start": 250.0, "end": 254.0, "text": "正肩剪裁加立体分割线肩膀宽也能穿出利落感", "usable": True},
            {"id": 6, "start": 256.0, "end": 260.0, "text": "直筒下摆自然遮住小肚子梨形身材穿超友好", "usable": True},
            {"id": 7, "start": 600.0, "end": 604.5, "text": "过年外穿喜庆高级日常内搭大衣也非常出彩", "usable": True},
        ]
        smooth_w2 = {
            "main_product": "红色拼色德绒正肩卫衣",
            "sections": [
                {"role": "hook", "topic": "反差王炸", "ids": [1]},
                {"role": "selling_point", "topic": "承接色感", "ids": [2]},
                {"role": "selling_point", "topic": "面料保暖", "ids": [3, 4]},
                {"role": "selling_point", "topic": "版型显瘦", "ids": [5, 6]},
                {"role": "cta", "topic": "场景收口", "ids": [7]},
            ],
            "ordered_ids": [1, 2, 3, 4, 5, 6, 7],
            "hook_ids": [1],
            "total_seconds": 28.5,
            "hook_seconds": 4.0,
        }
        smooth_hints = pro_cut_selection.build_wash3_precheck_hints(smooth_w2, smooth_clauses, smooth_clauses)
        self.assertEqual([h for h in smooth_hints if h["type"] == "fragmented_or_disordered"], [])

        # 3) Weak-model Wash 3 anti-lie P0 guard catches severe synonymous repetition (while exempting complementary subject-word sentences)
        rep_clauses = [
            {"id": 1, "start": 0.0, "end": 3.5, "text": "红色的想买到一件高级且好看的真的很少但这一件完全可以", "usable": True},
            {"id": 2, "start": 20.0, "end": 24.0, "text": "国产羊驼毛20微米我们这件10微米细度特别亮", "usable": True},
            {"id": 3, "start": 50.0, "end": 54.0, "text": "全手工双面呢缝制穿十年都不变形", "usable": True},
            {"id": 4, "start": 90.0, "end": 94.0, "text": "国产羊驼毛都是20微米我们这件10微米细度特别亮", "usable": True},  # Severe synonymous dup of [2]!
        ]
        rep_w2 = {
            "main_product": "皇室婴驼毛大衣",
            "sections": [
                {"role": "hook", "topic": "反差王炸", "ids": [1]},
                {"role": "selling_point", "topic": "细度与工艺", "ids": [2, 3, 4]},
            ],
            "ordered_ids": [1, 2, 3, 4],
            "total_seconds": 15.5,
            "hook_seconds": 3.5,
        }
        g_secs, g_ids, g_rep = pro_cut_selection.apply_wash3_review(
            {"approved": True, "verdict_summary": "放行", "issues": [], "revised_sections": [], "revised_ordered_ids": []},
            rep_w2, {c["id"]: c for c in rep_clauses}, all_clauses=rep_clauses, pool_clauses=rep_clauses,
        )
        self.assertTrue(g_rep["p0_guard_triggered"])
        self.assertFalse(g_rep["approved"])
        self.assertEqual(g_rep["status"], "p0_guarded")
        self.assertIn("repetition", g_rep["p0_guard_reasons"])
        self.assertEqual(g_ids, [1, 2, 3])  # Dropped severe dup [4], kept [1, 2, 3]!

    def test_r2_wash1_low_recall_refill_and_swiss_cheese_bridge(self):
        # 1) Swiss-cheese bridge: bridges clean mid clause (id=1) when 0 & 2 selected (gap <=2.5s),
        #    skips live-staging mid clause (id=4) and far-gap mid clause (id=7)
        usable = [
            {"id": 0, "start": 0.0, "end": 3.0, "text": "穿宋锦就怕老但这一件完全不老气", "usable": True},
            {"id": 1, "start": 3.5, "end": 6.5, "text": "因为整件做了法式蕾丝拼接混搭特别减龄", "usable": True},
            {"id": 2, "start": 7.0, "end": 10.0, "text": "宽松挺括的版型穿上身特别显气质", "usable": True},
            {"id": 3, "start": 20.0, "end": 23.0, "text": "大身是70桑蚕丝织造的光泽非常细腻", "usable": True},
            {"id": 4, "start": 23.5, "end": 25.5, "text": "仿皮草的料子再给你穿一下反面", "usable": True},  # live staging -> DO NOT bridge
            {"id": 5, "start": 26.0, "end": 29.0, "text": "穿上去轻盈又垂坠完全不压个子", "usable": True},
            {"id": 6, "start": 40.0, "end": 43.0, "text": "过年走亲戚一定要穿体面贵气的衣服", "usable": True},
            {"id": 7, "start": 47.0, "end": 50.0, "text": "老祖宗留下的祥瑞纹样寓意非常好", "usable": True},  # gap 4.0s > 2.5s -> DO NOT bridge
            {"id": 8, "start": 50.5, "end": 53.5, "text": "日常搭阔腿裤也丝毫不突兀", "usable": True},
        ]
        merged_ids, bridged = pro_cut_selection.repair_swiss_cheese_pool([0, 2, 3, 5, 6, 8], usable, max_gap=2.5)
        self.assertEqual(bridged, [1])
        self.assertEqual(merged_ids, [0, 1, 2, 3, 5, 6, 8])

        # 2) Low-recall auto-refill triggers 1 refill LLM call when Round 1 recalls too little, and bridges cleanly
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ws = root / "edits" / "job_refill"
            ws.mkdir(parents=True)
            # 40 clauses * 4.0s = 160s S2 total; Round 1 picks only 10 clauses (40s < min(214.5, 88.0))
            clauses = [
                {
                    "id": i,
                    "start": i * 5.0,
                    "end": i * 5.0 + 4.0,
                    "text": f"这件桑蚕丝宋锦外套第{i}个工艺与文化寓意卖点非常高级",
                    "usable": True,
                }
                for i in range(40)
            ]
            call_prompts: list[str] = []

            def fake_refill_ai(model, prompt, schema, timeout):
                call_prompts.append(prompt)
                if len(call_prompts) == 1:
                    # Round 1 overly strict (40s) + Swiss-cheese hole at id=1 (0 & 2 chosen)
                    return {
                        "main_product": "国风桑蚕丝宋锦外套",
                        "core_selling_points": ["70桑蚕丝", "不显老混搭"],
                        "selected_ids": [0, 2, 4, 6, 8, 10, 12, 14, 16, 18],
                        "summary": "首轮偏严",
                    }
                # Refill prompt must only contain unselected clauses and label 低召回补捞
                self.assertIn("低召回补捞", prompt)
                self.assertNotIn("[0|4.0s]", prompt)
                return {
                    "main_product": "国风桑蚕丝宋锦外套",
                    "core_selling_points": ["节日贵气寓意"],
                    "selected_ids": [20, 21, 22, 23, 24, 25, 26, 27, 28, 29],
                    "summary": "补捞情绪与面料金句",
                }

            judged, meta, calls, _ = pro_cut_prepare.run_s3_wash1(
                clauses, str(ws), root / "shared", "live.mp4", 200.0, {"revision": "r1", "rules": []},
                call_fn=fake_refill_ai, model="test-model", target_seconds=(110.0, 130.0),
            )
            self.assertEqual(calls, 2)
            self.assertTrue(meta["refill_triggered"])
            self.assertEqual(len(meta["refill_added_ids"]), 10)
            self.assertIn(1, meta["swiss_bridged_ids"])
            self.assertGreater(meta["pool_seconds"], 80.0)

            # Graceful degradation if refill call throws
            ws_err = root / "edits" / "job_refill_err"
            ws_err.mkdir(parents=True)
            err_calls = 0

            def fake_refill_crash(model, prompt, schema, timeout):
                nonlocal err_calls
                err_calls += 1
                if err_calls == 1:
                    return {
                        "main_product": "国风桑蚕丝宋锦外套",
                        "core_selling_points": ["70桑蚕丝"],
                        "selected_ids": [0, 5, 10, 15, 20],
                        "summary": "首轮",
                    }
                raise RuntimeError("refill network error")

            judged_e, meta_e, calls_e, _ = pro_cut_prepare.run_s3_wash1(
                [dict(c) for c in clauses], str(ws_err), root / "shared_err", "live.mp4", 200.0,
                {"revision": "r1", "rules": []}, call_fn=fake_refill_crash, model="test-model",
                target_seconds=(110.0, 130.0),
            )
            self.assertTrue(meta_e["refill_triggered"])
            self.assertEqual(meta_e["refill_added_ids"], [])
            self.assertEqual([c["id"] for c in judged_e], [0, 5, 10, 15, 20])

    def test_r2_wash2_time_blocks_breath_compensation_and_multicut_used_clause_diff(self):
        # Natural time blocks (gap <=3.5s grouped) + elastic upper headroom only (NEVER raises lower bound!)
        self.assertEqual(pro_cut_prompts.BREATH_COMP_LOW_ADD, 0.0)
        self.assertEqual(pro_cut_prompts.resolve_selection_target((55.0, 120.0), pool_seconds=180.0), (55.0, 124.0, True))
        self.assertEqual(pro_cut_prompts.resolve_selection_target((110.0, 130.0), pool_seconds=180.0), (110.0, 134.0, True))
        self.assertEqual(pro_cut_prompts.resolve_selection_target((110.0, 130.0), pool_seconds=90.0), (110.0, 130.0, False))

        # Build an ample 180s pool (36 distinct 5.0s clauses) grouped into 6 natural time blocks (1.5s intra-block gap <= 3.5s)
        topics = [
            "秘鲁安第斯头层绒毛自带水波纹光感", "高支强捻织法抗皱垂坠不显臃肿", "经典直筒落肩剪裁微胖直接藏胯显瘦",
            "零下三十度大东北单穿都非常保暖", "全手工双面呢拱针走线穿十年不变形", "法式蕾丝拼接混搭减龄又显高级气质",
            "桑蚕丝提花纹样阳光下细腻流光", "小个子拉高腰线视觉显腿长不压身高", "立领翻领两穿防风护颈通勤气场足",
            "亲肤透气德绒内里贴身穿柔软不扎人", "立体分割线收腰廓形自然遮住小肚子", "深红压浅红显白提气色黄皮闭眼冲",
            "重工钉珠刺绣不刮手不勾丝超耐看", "过年聚会重要场合穿出去体面又贵气", "日常配牛仔裤阔腿裤搭大衣都很出彩",
            "高密织造穿一整季不起球不粘毛好打理", "宽大下摆灵动飘逸走路带风质感拉满", "精细包边锁扣细节经得起近距离放大",
        ]
        clauses = []
        for b in range(6):
            base = b * 60.0
            for j in range(6):
                cid = b * 6 + j
                clauses.append({
                    "id": cid,
                    "start": base + j * 6.5,
                    "end": base + j * 6.5 + 5.0,  # gap 1.5s <= 3.5s (same natural block, separate 5s clips)
                    "text": f"{topics[cid % len(topics)]}第{b + 1}组亮点{j + 1}",
                    "usable": True,
                })

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            shared = root / "shared"
            ws1 = root / "edits" / "cut1"
            ws2 = root / "edits" / "cut2"
            ws1.mkdir(parents=True)
            ws2.mkdir(parents=True)

            w2_prompts: list[str] = []
            w3_prompts: list[str] = []

            def fake_cut1(model, prompt, schema, timeout):
                if schema is pro_cut_prompts.WASH2_SCHEMA:
                    w2_prompts.append(prompt)
                    return {
                        "main_product": "羊毛大衣",
                        "hook_reason": "王炸",
                        "sections": [
                            {"role": "hook", "topic": "开头", "ids": [0]},
                            {"role": "selling_point", "topic": "块1", "ids": [1, 2, 6, 7, 8, 9]},
                        ],
                        "ordered_ids": [0, 1, 2, 6, 7, 8, 9],
                    }
                w3_prompts.append(prompt)
                return {"approved": True, "verdict_summary": "放行", "issues": [],
                        "revised_sections": [], "revised_ordered_ids": []}

            with patch.dict(os.environ, {"LIVECUT_FILLER_RULES": str(root / "empty_filler.json")}):
                pro_cut_order.run_s4_order(
                    [dict(c) for c in clauses], str(ws1), shared, str(root / "dummy.mp4"), "dummy.mp4", 400.0,
                    call_fn=fake_cut1, model="test-model", target_seconds=(110.0, 130.0),
                    plugins={"filler": False, "breath": False},
                    wash1_meta={"main_product": "羊毛大衣", "core_selling_points": ["面料", "版型"]},
                    job_id="cut1",
                )
            # Cut 1 sees natural time blocks + global anti-padding rules + upper headroom only (110-134s, NOT 116-134s!)
            self.assertIn("【自然语段块 @ 00:00-00:38】", w2_prompts[0])
            self.assertIn("8–22 个扎实连贯播放段", w2_prompts[0])
            self.assertIn("110–134 秒", w2_prompts[0])
            self.assertNotIn("116–134 秒", w2_prompts[0])
            self.assertIn("宁缺毋滥铁律", w2_prompts[0])
            self.assertIn("同一核心卖点只讲最狠的 1 遍", w2_prompts[0])
            self.assertIn("绝不硬凑下限", w3_prompts[0])
            self.assertNotIn("若删改后低于 116s", w3_prompts[0])

            # Cut 2: sees [历史已用] vs [新] tags; attempt 1 copies too many used body IDs (>60%) -> auto-retries to fresh IDs!
            cut2_w2_calls = 0

            def fake_cut2(model, prompt, schema, timeout):
                nonlocal cut2_w2_calls
                if schema is pro_cut_prompts.WASH2_SCHEMA:
                    cut2_w2_calls += 1
                    self.assertIn("[历史已用]", prompt)
                    self.assertIn("[新]", prompt)
                    self.assertIn("50% 以下", prompt)
                    if cut2_w2_calls == 1:
                        # Fresh hook [12], but copies 5/6 used body IDs (83% overlap > 60%) -> triggers auto-retry!
                        return {
                            "main_product": "羊毛大衣",
                            "hook_reason": "新开头但照搬正文",
                            "sections": [
                                {"role": "hook", "topic": "新开头", "ids": [12]},
                                {"role": "selling_point", "topic": "旧正文", "ids": [1, 2, 6, 7, 8, 13]},
                            ],
                            "ordered_ids": [12, 1, 2, 6, 7, 8, 13],
                        }
                    self.assertIn("正文重合率过高", prompt)
                    return {
                        "main_product": "羊毛大衣",
                        "hook_reason": "新开头+全新卖点块",
                        "sections": [
                            {"role": "hook", "topic": "新开头", "ids": [12]},
                            {"role": "selling_point", "topic": "全新块", "ids": [13, 18, 19, 24, 25, 27]},
                        ],
                        "ordered_ids": [12, 13, 18, 19, 24, 25, 27],
                    }
                return {"approved": True, "verdict_summary": "放行", "issues": [],
                        "revised_sections": [], "revised_ordered_ids": []}

            with patch.dict(os.environ, {"LIVECUT_FILLER_RULES": str(root / "empty_filler.json")}):
                res2 = pro_cut_order.run_s4_order(
                    [dict(c) for c in clauses], str(ws2), shared, str(root / "dummy.mp4"), "dummy.mp4", 400.0,
                    call_fn=fake_cut2, model="test-model", target_seconds=(110.0, 130.0),
                    plugins={"filler": False, "breath": False},
                    wash1_meta={"main_product": "羊毛大衣", "core_selling_points": ["面料", "版型"]},
                    job_id="cut2",
                )
            self.assertEqual(cut2_w2_calls, 2)
            self.assertTrue(res2["edit_history"]["sufficient_fresh_pool"])
            self.assertEqual(res2["ordered_ids"], [12, 13, 18, 19, 24, 25, 27])

    def test_r2_weak_hook_live_staging_and_micro_fragment_cleanup(self):
        # 1) Weak/dangling openings caught as P0
        self.assertIsNotNone(pro_cut_selection.is_weak_or_dangling_opening("一下子就不老了是不是啊", duration=1.88))
        self.assertIsNotNone(pro_cut_selection.is_weak_or_dangling_opening("这是你大冬天最冷最冷的时候穿的东西", duration=3.5))
        self.assertIsNotNone(pro_cut_selection.is_weak_or_dangling_opening("我先说一遍啊这个版型", duration=2.8))
        self.assertIsNone(pro_cut_selection.is_weak_or_dangling_opening("红色的想买到一件高级且好看的真的很少但这一件完全可以", duration=3.5))

        # 2) Expanded live staging & meta-talk filler detection
        for live_txt in (
            "仿皮草的料子再给你穿一下反面",
            "给我拿一下那件深色的",
            "这件衣服我先说一遍啊版型偏大",
            "看到了吗",
        ):
            self.assertIsNotNone(pro_cut_selection.is_bloated_or_live_filler(live_txt), live_txt)

        # 3) Single <=1.45s isolated clip triggers P0 fragmented_or_disordered in precheck hints
        tiny_clauses = [
            {"id": 1, "start": 0.0, "end": 3.5, "text": "红色的想买到一件高级且好看的真的很少但这一件完全可以", "usable": True},
            {"id": 2, "start": 30.0, "end": 31.16, "text": "它是仿雕荣看到了吗", "usable": True},
            {"id": 3, "start": 60.0, "end": 64.0, "text": "全手工双面呢缝制穿十年都不变形", "usable": True},
        ]
        tiny_w2 = {
            "main_product": "双面呢大衣",
            "sections": [{"role": "hook", "topic": "开头", "ids": [1]},
                         {"role": "selling_point", "topic": "正文", "ids": [2, 3]}],
            "ordered_ids": [1, 2, 3],
            "hook_ids": [1],
            "total_seconds": 8.66,
            "hook_seconds": 3.5,
        }
        t_hints = pro_cut_selection.build_wash3_precheck_hints(tiny_w2, tiny_clauses, tiny_clauses)
        self.assertTrue(any(h["type"] == "fragmented_or_disordered" and h["severity"] == "P0" for h in t_hints), t_hints)

        # 4) Deterministic micro-fragment cleanup: bridges <=1.55s fragment ONLY to Wash1-pool clean neighbor (<=1.2s); drops unbridgeable micro-filler
        micro_clauses = [
            {"id": 1, "start": 0.0, "end": 3.5, "text": "红色的想买到一件高级且好看的真的很少但这一件完全可以", "usable": True},
            # id=10 (1.3s weak) has clean IN-POOL Wash1 neighbor id=11 at gap 0.5s -> bridged!
            {"id": 10, "start": 20.0, "end": 21.3, "text": "正肩必须正肩", "usable": True},
            {"id": 11, "start": 21.8, "end": 25.0, "text": "把肩线做得特别利落显瘦不显壮", "usable": True},
            # id=20 (1.16s weak) has NO close neighbor -> dropped!
            {"id": 20, "start": 60.0, "end": 61.16, "text": "它是仿雕荣看到了吗", "usable": True},
            {"id": 30, "start": 90.0, "end": 94.0, "text": "穿一整个冬天不起球不粘毛", "usable": True},
        ]
        secs = [
            {"role": "hook", "topic": "开头", "ids": [1]},
            {"role": "selling_point", "topic": "肩型与细节", "ids": [10, 20, 30]},
        ]
        fixed_secs, fixed_ids, acts = pro_cut_selection.cleanup_isolated_micro_fragments(
            secs, micro_clauses, target_seconds=(110.0, 130.0), pool_ids={1, 10, 11, 20, 30},
        )
        self.assertEqual(fixed_ids, [1, 10, 11, 30])
        self.assertNotIn(20, fixed_ids)
        self.assertEqual([a["action"] for a in acts], ["bridged_micro_fragment", "dropped_micro_fragment"])

    def test_r2_history_schema_isolation_latest1_clauses_and_recent5_hooks(self):
        pool = [
            {"id": i, "start": i * 10.0, "end": i * 10.0 + 4.0, "text": f"核心卖点{i}", "usable": True}
            for i in range(40)
        ]
        # 1) Legacy (no schema_version) & v7 entries must NEVER pollute v8 first cut!
        legacy_and_v7 = [
            {"job_id": "old0", "hook_ids": [0], "ordered_ids": [0, 1, 2, 3, 4]},
            {"job_id": "v7_1", "schema_version": "pro-cut-wash1-v7", "hook_ids": [5], "ordered_ids": [5, 6, 7, 8, 9]},
        ]
        hooks_v8, _ = pro_cut_history.resolve_used_hook_ids(
            legacy_and_v7, pool, schema_version="pro-cut-wash1-v8", max_recent=5,
        )
        clauses_v8, cinfo_v8 = pro_cut_history.resolve_used_clause_ids(
            legacy_and_v7, pool, target_min=110.0, schema_version="pro-cut-wash1-v8",
        )
        self.assertEqual(hooks_v8, [])
        self.assertEqual(clauses_v8, [])
        self.assertFalse(cinfo_v8["sufficient_fresh_pool"])

        # 2) With 6 v8 entries: used_hook_ids aggregates ONLY latest 5 hooks; used_clause_ids takes ONLY latest 1 body!
        v8_entries = legacy_and_v7 + [
            {
                "job_id": f"v8_{k}",
                "schema_version": "pro-cut-wash1-v8",
                "hook_ids": [10 + k],
                "ordered_ids": [10 + k, 20 + k, 30 + k],
            }
            for k in range(6)  # k=0..5 -> hooks 10..15; latest 5 are 11..15; latest 1 body is [15, 25, 35]
        ]
        hooks_recent5, _ = pro_cut_history.resolve_used_hook_ids(
            v8_entries, pool, schema_version="pro-cut-wash1-v8", max_recent=5,
        )
        self.assertEqual(hooks_recent5, [11, 12, 13, 14, 15])
        self.assertNotIn(10, hooks_recent5)
        self.assertNotIn(5, hooks_recent5)

        clauses_latest1, cinfo_latest1 = pro_cut_history.resolve_used_clause_ids(
            v8_entries, pool, target_min=110.0, schema_version="pro-cut-wash1-v8",
        )
        self.assertEqual(clauses_latest1, [15, 25, 35])
        self.assertTrue(cinfo_latest1["sufficient_fresh_pool"])

    def test_r3_micro_fragment_safety_boundary_and_size_stock_filter(self):
        # 1) Compliance filter blocks live size self-report & stock/sold-out chatter without false-blocking real specs
        blocked_live = [
            "实话再给大家推荐一下我穿的是S的",
            "我身上穿的是XL码姐妹们参考一下",
            "小个子直接拍M码就可以",
            "小的在哪里小的都卖网子是吧",
            "这个色号已经卖完了没货了",
            "最后3件抓紧拍余量不多了",
        ]
        for txt in blocked_live:
            self.assertIsNotNone(pro_cut_compliance.check_pro_cut_compliance(txt), f"Must block: {txt}")

        safe_specs = [
            "1米5几小个子穿上去照样显高不压个子",
            "衣长90几不超100厘米非常利落",
            "零下30度去哈尔滨穿都完全不冷",
            "大身用到的是70桑蚕丝三菱金线提花",
            "穿进专柜毫无压力的万元级别质感",
        ]
        for txt in safe_specs:
            self.assertIsNone(pro_cut_compliance.check_pro_cut_compliance(txt), f"Must allow: {txt}")

        # 2) micro_fragment_repairs MUST NEVER resurrect Wash3-removed or non-Wash1 neighbors,
        #    and deterministically drops unbridgeable <1.55s fragments when remaining total >= target_min - 4!
        all_clauses = [
            # Filler bulk segments to keep total around ~112s (target_min=110, safe drop threshold=106s)
            {"id": 1, "start": 0.0, "end": 6.0, "text": "红色的想买到一件高级且好看的真的很少但这一件完全可以", "usable": True},
            {"id": 2, "start": 20.0, "end": 55.0, "text": "大身用到70桑蚕丝提花光泽非常细腻高级", "usable": True},
            {"id": 3, "start": 70.0, "end": 105.0, "text": "宽松挺括版型微胖梨形穿上直接藏胯显瘦", "usable": True},
            {"id": 4, "start": 120.0, "end": 155.0, "text": "法式蕾丝拼接混搭减龄又体面贵气", "usable": True},
            # Case A: id=147 was explicitly deleted by Wash 3 -> MUST NEVER be resurrected to bridge id=148 (1.06s)!
            {"id": 147, "start": 200.0, "end": 203.0, "text": "整件走线非常工整顺滑", "usable": True},
            {"id": 148, "start": 203.2, "end": 204.26, "text": "穿上去很舒服", "usable": True},  # 1.06s < 1.55s -> dropped!
            # Case B: id=47 is NOT in Wash 1 pool (usable=False / outside pool_ids) -> MUST NEVER bridge id=48 (0.82s)!
            {"id": 47, "start": 250.0, "end": 252.5, "text": "小的在哪里小的都卖网子是吧", "usable": False,
             "reason": pro_cut_selection.WASH1_REJECT_REASON},
            {"id": 48, "start": 252.7, "end": 253.52, "text": "真好看啊", "usable": True},  # 0.82s < 1.55s -> dropped!
            # Case C: id=60 (1.32s) has clean IN-POOL non-removed neighbor id=61 (gap 0.3s) -> safely bridged!
            {"id": 60, "start": 300.0, "end": 301.32, "text": "细节非常考究", "usable": True},
            {"id": 61, "start": 301.62, "end": 305.5, "text": "全手工拱针包边穿十年都不会变形", "usable": True},
        ]
        secs = [
            {"role": "hook", "topic": "开头", "ids": [1]},
            {"role": "selling_point", "topic": "核心卖点", "ids": [2, 3, 4, 148, 48, 60]},
        ]
        wash1_pool_ids = {1, 2, 3, 4, 147, 148, 48, 60, 61}
        fixed_secs, fixed_ids, acts = pro_cut_selection.cleanup_isolated_micro_fragments(
            secs, all_clauses,
            target_seconds=(110.0, 130.0),
            pool_ids=wash1_pool_ids,
            removed_ids={147},
        )
        self.assertNotIn(147, fixed_ids)
        self.assertNotIn(47, fixed_ids)
        self.assertNotIn(148, fixed_ids)
        self.assertNotIn(48, fixed_ids)
        self.assertIn(60, fixed_ids)
        self.assertIn(61, fixed_ids)
        self.assertEqual(
            [a["action"] for a in acts],
            ["dropped_micro_fragment", "dropped_micro_fragment", "bridged_micro_fragment"],
        )

    def test_r3_too_many_segments_p0_dispersion_p0_and_hook_cta_boundaries(self):
        # 1) >24 segments for 110-130s target triggers P0 too_many_segments
        many_clauses = [
            {"id": i, "start": i * 20.0, "end": i * 20.0 + 4.3,
             "text": f"这件外套第{i}个核心工艺与面料亮点编号{i:02d}质感极佳", "usable": True}
            for i in range(26)
        ]
        many_w2 = {
            "main_product": "国风宋锦外套",
            "sections": [
                {"role": "hook", "topic": "超长开头", "ids": [0, 1, 2, 3]},  # 17.2s > 12s -> bad_section_structure!
                {"role": "cta", "topic": "错放中间收口", "ids": [4, 5]},        # cta NOT last -> bad_section_structure!
                {"role": "selling_point", "topic": "正文", "ids": list(range(6, 26))},
            ],
            "ordered_ids": list(range(26)),
            "hook_ids": [0, 1, 2, 3],
            "total_seconds": 111.8,
            "hook_seconds": 17.2,
        }
        hints = pro_cut_selection.build_wash3_precheck_hints(
            many_w2, many_clauses, many_clauses, target_seconds=(110.0, 130.0),
        )
        self.assertTrue(any(h["type"] == "too_many_segments" and h["severity"] == "P0" for h in hints), hints)
        struct_hints = [h for h in hints if h["type"] == "bad_section_structure"]
        self.assertEqual(len(struct_hints), 2, struct_hints)

        # 2) Protective normalize_section_boundaries splits bloated hook (>12s), moves mid cta to end, and splits bloated cta (>15s)
        norm_secs, norm_ids, norm_acts = pro_cut_selection.normalize_section_boundaries(
            many_w2["sections"], many_clauses,
        )
        self.assertEqual(norm_secs[0]["role"], "hook")
        self.assertEqual(norm_secs[0]["ids"], [0, 1])  # 8.6s <= 10s
        self.assertEqual(norm_secs[-1]["role"], "cta")
        self.assertEqual(norm_secs[-1]["ids"], [4, 5])  # mid cta moved to end!
        self.assertTrue(any(a["action"] == "split_bloated_hook_section" for a in norm_acts))
        self.assertTrue(any(a["action"] == "moved_mid_cta_to_end" for a in norm_acts))

        # Bloated final CTA (21.5s across 5 clips) splits into styling + 2-clip cta (<=12s)
        bloated_cta_secs = [
            {"role": "hook", "topic": "开头", "ids": [0]},
            {"role": "cta", "topic": "超长收口", "ids": [1, 2, 3, 4, 5]},
        ]
        b_secs, b_ids, b_acts = pro_cut_selection.normalize_section_boundaries(bloated_cta_secs, many_clauses)
        self.assertEqual([s["role"] for s in b_secs], ["hook", "styling", "cta"])
        self.assertEqual(b_secs[-1]["ids"], [4, 5])  # 8.6s <= 12s
        self.assertEqual(b_ids, [0, 1, 2, 3, 4, 5])
        self.assertTrue(any(a["action"] == "split_bloated_cta_section" for a in b_acts))

        # 3) Dispersion across >=3 non-adjacent runs and adjacent/near-adjacent high overlap both upgrade to P0!
        disp_clauses = [
            {"id": 1, "start": 0.0, "end": 3.5, "text": "红色的想买到一件高级且好看的真的很少但这一件完全可以", "usable": True},
            {"id": 2, "start": 20.0, "end": 24.0, "text": "里面做了得容的保暖又亲肤", "usable": True},
            {"id": 3, "start": 40.0, "end": 44.0, "text": "全手工切割分割线做工非常重工", "usable": True},
            {"id": 4, "start": 60.0, "end": 64.0, "text": "我们给到的是德荣面料更板正", "usable": True},
            {"id": 5, "start": 80.0, "end": 84.0, "text": "经典直筒廓形藏胯遮小腹超显瘦", "usable": True},
            {"id": 6, "start": 100.0, "end": 104.0, "text": "短容底容紧密实一点都不显胖", "usable": True},
        ]
        disp_w2 = {
            "main_product": "红色拼色德绒正肩卫衣",
            "sections": [{"role": "hook", "topic": "开头", "ids": [1]},
                         {"role": "selling_point", "topic": "正文", "ids": [2, 3, 4, 5, 6]}],
            "ordered_ids": [1, 2, 3, 4, 5, 6],
            "hook_ids": [1],
            "total_seconds": 23.5,
            "hook_seconds": 3.5,
        }
        disp_hints = pro_cut_selection.build_wash3_precheck_hints(disp_w2, disp_clauses, disp_clauses)
        self.assertTrue(
            any(h["type"] == "repetition" and h["severity"] == "P0" and "德绒" in h["message"] for h in disp_hints),
            disp_hints,
        )

    def test_pro_cut_breath_wrapper_enables_adaptive_noise(self):
        clips = [{"id": 1, "text": "高腰显瘦", "start": 0.0, "end": 3.0}]
        with patch("agent_video.filler_rules.load_words", return_value=[{"s": 0.2, "e": 2.8}]), \
             patch("agent_video.breath.calibrate", return_value={"cleaned_candidates": clips, "total_seconds": 3.0}) as cal:
            pro_cut_order._calibrate_pro_cut_breath(clips, "live.mp4", None, ".", enabled=True)
        cal.assert_called_once()
        self.assertTrue(cal.call_args.kwargs.get("adaptive_noise"))
        self.assertTrue(cal.call_args.kwargs.get("trim_interior_pauses"))

    def test_render_dedup_flags_and_timeline_s1_shared_cache(self):
        flt = render_multi.dedup_visual_filter(1080, 1920, seed=12345)
        self.assertIn("scale=", flt)
        self.assertIn("crop=1080:1920", flt)

        captured: list[list[str]] = []
        def fake_subproc(cmd, **kwargs):
            captured.append(cmd)
            Path(cmd[3]).parent.mkdir(parents=True, exist_ok=True)
            Path(cmd[3]).write_bytes(b"mp4")
            return SimpleNamespace(returncode=0, stderr="", stdout="")

        with tempfile.TemporaryDirectory() as temp, \
             patch("agent_video.pipeline.render.subprocess.run", side_effect=fake_subproc):
            segs = [{"id": 0, "start": 0.0, "end": 2.0}]
            pipeline_render.render_video("src.mp4", segs, str(Path(temp) / "v1.mp4"), temp)
            self.assertNotIn("--strip-metadata", captured[-1])
            pipeline_render.render_video(
                "src.mp4", segs, str(Path(temp) / "pro_cut.mp4"), temp,
                strip_metadata=True, dedup_visual=True, dedup_seed=77,
            )
            self.assertIn("--strip-metadata", captured[-1])
            self.assertIn("--dedup-visual", captured[-1])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg required")
    def test_real_render_postprocess_degrade_and_applied(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            media = root / "source.mp4"
            _make_sample_video(media, duration=3.0)
            ws = root / "job"
            ws.mkdir()
            base_out = ws / "deliverables" / "clip.mp4"
            pipeline_render.render_video(
                str(media), [{"id": 0, "start": 0.0, "end": 2.0}],
                str(base_out), str(ws), width=160, height=240, preset="ultrafast",
                strip_metadata=True, dedup_visual=True, dedup_seed=42,
            )
            degraded = pro_cut_postprocess.apply_pro_cut_postprocess(base_out, ws, project_root=root / "empty_proj")
            self.assertEqual(degraded["status"], "degraded")

            proj_root = root / "configured_proj"
            svc = PostprocessService(proj_root)
            try:
                pip_vid = root / "pip.mp4"
                _make_sample_video(pip_vid, duration=1.0)
                pip_img = root / "pip.png"
                img = Image.new("RGB", (160, 240), "black")
                ImageDraw.Draw(img).rectangle((10, 10, 80, 120), fill="teal")
                img.save(pip_img)
                bgm = root / "bgm.wav"
                subprocess.run(
                    ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=520:duration=1.0", str(bgm)],
                    check=True, capture_output=True,
                )
                svc.import_asset({"path": str(pip_vid)})
                svc.import_asset({"path": str(pip_img)})
                svc.import_asset({"path": str(bgm)})
            finally:
                svc.close()
            applied = pro_cut_postprocess.apply_pro_cut_postprocess(base_out, ws, project_root=proj_root)
            self.assertEqual(applied["status"], "applied", applied)

    def test_plan_a_elastic_cap_no_refill_bloat_weak_micro_drop_and_history_self_isolation(self):
        # 1) Wash 1 low-recall refill MUST NOT bloat when pool is already >= 45s (e.g. 60s out of 300s S2)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ws = root / "edits" / "job_no_bloat"
            ws.mkdir(parents=True)
            clauses = [
                {"id": i, "start": i * 6.0, "end": i * 6.0 + 5.0,
                 "text": f"这件小香风羊毛鹅绒外套核心卖点句{i:02d}", "usable": True}
                for i in range(60)  # 300s total S2
            ]
            w1_calls = 0

            def fake_w1(model, prompt, schema, timeout):
                nonlocal w1_calls
                w1_calls += 1
                # Returns 12 clean clauses = 60s (>= 45s floor) -> MUST NOT trigger refill!
                return {
                    "main_product": "小香风羊毛鹅绒外套",
                    "core_selling_points": ["90白鹅绒", "30%羊毛单面呢"],
                    "selected_ids": list(range(0, 24, 2)),
                    "summary": "60秒精炼干货池",
                }

            judged, meta, calls, _ = pro_cut_prepare.run_s3_wash1(
                clauses, str(ws), root / "shared", "live.mp4", 360.0, {"revision": "r1", "rules": []},
                call_fn=fake_w1, model="test-model", target_seconds=(55.0, 120.0),
            )
            self.assertEqual(w1_calls, 1)
            self.assertEqual(calls, 1)
            self.assertFalse(meta["refill_triggered"])
            self.assertEqual(meta["target_pool_seconds"], [160, 200])

        # 2) Wash 2 / Wash 3 / Overlong slim prompts enforce elastic cap & ban padding even when pool is large (>150s)
        big_pool = [
            {"id": i, "start": i * 6.0, "end": i * 6.0 + 5.0,
             "text": f"核心卖点{i:02d}面料工艺版型实测", "usable": True}
            for i in range(36)  # 180s pool > 120s
        ]
        by_id = {c["id"]: c for c in big_pool}
        w2_p = pro_cut_prompts.build_wash2_prompt(big_pool, target_seconds=(55.0, 120.0), main_product="羊毛外套")
        self.assertIn("宁缺毋滥铁律", w2_p)
        self.assertIn("上限封顶 120 秒", w2_p)
        self.assertIn("同一核心卖点只讲最狠的 1 遍", w2_p)
        w2_stub = {
            "main_product": "羊毛外套",
            "sections": [{"role": "hook", "topic": "开头", "ids": [0]}, {"role": "selling_point", "topic": "卖点", "ids": [1, 2]}],
            "ordered_ids": [0, 1, 2],
            "total_seconds": 15.0,
            "hook_seconds": 5.0,
        }
        w3_p = pro_cut_prompts.build_wash3_prompt(w2_stub, by_id, big_pool[3:], target_seconds=(55.0, 120.0))
        self.assertIn("绝不硬凑下限", w3_p)
        self.assertIn("严禁为了凑满 55s 或 120s", w3_p)
        slim_p = pro_cut_prompts.build_overlong_slim_prompt(
            [{"clip_index": 2, "duration": 10.0, "members": [1, 2]}],
            by_id, big_pool[3:], main_product="羊毛外套", current_total_seconds=80.0, target_seconds=(55.0, 120.0),
        )
        self.assertIn("严禁为了凑时长往回灌水", slim_p)
        self.assertIn("默认返回空数组 `[]`", slim_p)

        # 3) cleanup_isolated_micro_fragments drops weak filler micro-fragment directly (NEVER bridges weak neighbor!)
        filler_neighbor_clauses = [
            {"id": 1, "start": 0.0, "end": 4.0, "text": "不是羽绒服它是一件羊毛外套再加90白鹅绒", "usable": True},
            {"id": 2, "start": 20.0, "end": 25.0, "text": "零下15度之内都能穿防风保暖不臃肿", "usable": True},
            {"id": 611, "start": 100.0, "end": 101.0, "text": "是不是还觉得吗", "usable": True},          # weak neighbor in Wash 1!
            {"id": 612, "start": 101.5, "end": 102.98, "text": "就是那种奶乖奶乖的感觉", "usable": True},  # 1.48s weak micro!
        ]
        secs = [
            {"role": "hook", "topic": "开头", "ids": [1]},
            {"role": "selling_point", "topic": "保暖", "ids": [2, 612]},
        ]
        # Total is only 10.48s (< target_min 55s), yet weak [612] MUST still be dropped cleanly and [611] NEVER pulled in!
        fixed_secs, fixed_ids, acts = pro_cut_selection.cleanup_isolated_micro_fragments(
            secs, filler_neighbor_clauses, target_seconds=(55.0, 120.0), pool_ids={1, 2, 611, 612},
        )
        self.assertEqual(fixed_ids, [1, 2])
        self.assertNotIn(611, fixed_ids)
        self.assertNotIn(612, fixed_ids)
        self.assertEqual([a["action"] for a in acts], ["dropped_micro_fragment"])

        # 4) edit_history excludes current job_id (prevents restart self-collision) and upserts idempotently by job_id
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp) / "shared"
            pool = [{"id": i, "start": i * 5.0, "end": i * 5.0 + 4.0, "text": f"卖点{i}", "usable": True} for i in range(30)]
            pro_cut_history.record_edit_history(
                shared, job_id="job_A", angle="自动选优",
                hook_ids=[0, 1], ordered_ids=[0, 1, 2, 3, 4], schema_version="pro-cut-wash1-v9",
            )
            entries = pro_cut_history.load_edit_history(shared)
            # Restarting job_A MUST NOT treat job_A's own prior run as used!
            self_hooks, _ = pro_cut_history.resolve_used_hook_ids(
                entries, pool, schema_version="pro-cut-wash1-v9", exclude_job_id="job_A",
            )
            self_clauses, self_cinfo = pro_cut_history.resolve_used_clause_ids(
                entries, pool, target_min=55.0, schema_version="pro-cut-wash1-v9", exclude_job_id="job_A",
            )
            self.assertEqual(self_hooks, [])
            self.assertEqual(self_clauses, [])
            self.assertFalse(self_cinfo["sufficient_fresh_pool"])

            # A different job_B on the same source DOES see job_A's hooks & clauses!
            other_hooks, _ = pro_cut_history.resolve_used_hook_ids(
                entries, pool, schema_version="pro-cut-wash1-v9", exclude_job_id="job_B",
            )
            other_clauses, _ = pro_cut_history.resolve_used_clause_ids(
                entries, pool, target_min=55.0, schema_version="pro-cut-wash1-v9", exclude_job_id="job_B",
            )
            self.assertEqual(other_hooks, [0, 1])
            self.assertEqual(other_clauses, [0, 1, 2, 3, 4])

            # Re-recording job_A replaces the previous job_A entry idempotently (no duplicate job_A entries!)
            pro_cut_history.record_edit_history(
                shared, job_id="job_A", angle="自动选优",
                hook_ids=[5, 6], ordered_ids=[5, 6, 7, 8], schema_version="pro-cut-wash1-v9",
            )
            after_entries = pro_cut_history.load_edit_history(shared)
            self.assertEqual(len(after_entries), 1)
            self.assertEqual(after_entries[0]["job_id"], "job_A")
            self.assertEqual(after_entries[0]["hook_ids"], [5, 6])
            self.assertEqual(after_entries[0]["ordered_ids"], [5, 6, 7, 8])

    def test_micro_fragment_allows_standalone_short_punchline_and_protected_wash3_additions_and_dedup_prompts(self):
        # 1) cleanup_isolated_micro_fragments preserves complete standalone short punchlines & protected_ids,
        #    while still dropping weak filler, ultra-short (<0.9s or <6 CJK), and truncated fragments.
        clauses = [
            {"id": 1, "start": 0.0, "end": 4.0, "text": "这件外套穿上身瞬间显瘦不压身高", "usable": True},
            {"id": 2, "start": 20.0, "end": 25.0, "text": "高支精纺面料垂顺抗皱穿十年都不变形", "usable": True},
            # Standalone complete short punchline (1.30s, 9 CJK, strong fit/audience signal, no close neighbor) -> KEEP!
            {"id": 10, "start": 50.0, "end": 51.30, "text": "皮衣小个子随便去穿", "usable": True},
            # Standalone complete short tactile/weight punchline (1.25s, 10 CJK, no close neighbor) -> KEEP!
            {"id": 11, "start": 70.0, "end": 71.25, "text": "整件拿在手里特别轻盈", "usable": True},
            # Wash 3 protected_ids complete short sentence (1.20s, 9 CJK, even without explicit selling keyword) -> KEEP!
            {"id": 12, "start": 90.0, "end": 91.20, "text": "过年穿喜庆又显气质", "usable": True},
            # Weak filler / empty praise (1.10s, 6 CJK, NOT protected) -> DROP!
            {"id": 20, "start": 110.0, "end": 111.10, "text": "穿上去很舒服", "usable": True},
            # Explicit live filler / tag question even if in protected_ids -> DROP!
            {"id": 21, "start": 130.0, "end": 131.20, "text": "它是仿雕荣看到了吗", "usable": True},
            # Ultra-short <0.9s fragment (0.80s) -> DROP!
            {"id": 22, "start": 150.0, "end": 150.80, "text": "小个子随便去穿", "usable": True},
            # Too few effective CJK chars (<6) -> DROP!
            {"id": 23, "start": 170.0, "end": 171.20, "text": "手工工艺", "usable": True},
            # Truncated dangling connector ending (1.30s) -> DROP!
            {"id": 24, "start": 190.0, "end": 191.30, "text": "小个子随便去穿因为", "usable": True},
        ]
        secs = [
            {"role": "hook", "topic": "开头", "ids": [1]},
            {"role": "selling_point", "topic": "核心卖点", "ids": [2, 10, 11, 12, 20, 21, 22, 23, 24]},
        ]
        fixed_secs, fixed_ids, acts = pro_cut_selection.cleanup_isolated_micro_fragments(
            secs,
            clauses,
            target_seconds=(55.0, 120.0),
            pool_ids={c["id"] for c in clauses},
            protected_ids={12, 21},
        )
        self.assertEqual(fixed_ids, [1, 2, 10, 11, 12])
        self.assertEqual([a["id"] for a in acts], [20, 21, 22, 23, 24])
        self.assertTrue(all(a["action"] == "dropped_micro_fragment" for a in acts))

        # 2) End-to-end run_s4_order wires wash3 added_ids into protected_ids so Wash 3's added short sentence survives!
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ws = root / "edits" / "job_protected"
            shared = root / "shared"
            ws.mkdir(parents=True)
            s4_clauses = [
                {"id": 1, "start": 0.0, "end": 4.0, "text": "这件外套穿上身瞬间显瘦不压身高", "usable": True},
                {"id": 2, "start": 20.0, "end": 25.0, "text": "高支精纺面料垂顺抗皱穿十年都不变形", "usable": True},
                {"id": 3, "start": 45.0, "end": 50.0, "text": "经典廓形藏胯遮小腹单穿叠穿都很体面", "usable": True},
                # 1.25s Wash 3 added short sentence (complete, non-filler, isolated) -> protected by wash3 added_ids!
                {"id": 4, "start": 80.0, "end": 81.25, "text": "过年穿喜庆又显气质", "usable": True},
                # 1.30s standalone short punchline from Wash 2 -> preserved too!
                {"id": 5, "start": 100.0, "end": 101.30, "text": "皮衣小个子随便去穿", "usable": True},
            ]
            wash1_meta = {"main_product": "精纺外套", "core_selling_points": ["高支精纺", "显瘦廓形"]}

            def fake_ai(model, prompt, schema, timeout):
                if schema is pro_cut_prompts.WASH2_SCHEMA:
                    return {
                        "main_product": "精纺外套",
                        "hook_reason": "显瘦痛点",
                        "sections": [
                            {"role": "hook", "topic": "开头", "ids": [1]},
                            {"role": "selling_point", "topic": "面料版型", "ids": [2, 3, 5]},
                        ],
                        "ordered_ids": [1, 2, 3, 5],
                    }
                return {
                    "approved": False,
                    "verdict_summary": "补回独立场景短句完善收口",
                    "issues": [{"type": "fragmented_or_disordered", "affected_ids": [4], "reason": "补入独立场景句"}],
                    "revised_sections": [
                        {"role": "hook", "topic": "开头", "ids": [1]},
                        {"role": "selling_point", "topic": "面料版型", "ids": [2, 3, 5]},
                        {"role": "cta", "topic": "场景收口", "ids": [4]},
                    ],
                    "revised_ordered_ids": [1, 2, 3, 5, 4],
                }

            with patch.dict(os.environ, {"LIVECUT_FILLER_RULES": str(root / "empty_filler.json")}):
                res = pro_cut_order.run_s4_order(
                    [dict(c) for c in s4_clauses], str(ws), shared, str(root / "dummy.mp4"), "dummy.mp4", 120.0,
                    call_fn=fake_ai, model="test-model", target_seconds=(55.0, 120.0),
                    plugins={"filler": False, "breath": False}, wash1_meta=wash1_meta, job_id="job_protected",
                )
            self.assertEqual(res["wash3"]["added_ids"], [4])
            self.assertIn(4, res["ordered_ids"])
            self.assertIn(5, res["ordered_ids"])
            self.assertEqual(res["micro_fragment_repairs"], [])

        # 3) Wash 2 & Wash 3 prompts both state the dedup principle protecting new selling-point dimensions
        by_id = {c["id"]: c for c in clauses[:5]}
        w2_prompt = pro_cut_prompts.build_wash2_prompt(clauses[:5], target_seconds=(55.0, 120.0), main_product="精纺外套")
        w2_stub = {
            "main_product": "精纺外套",
            "sections": [{"role": "hook", "topic": "开头", "ids": [1]}, {"role": "selling_point", "topic": "卖点", "ids": [2]}],
            "ordered_ids": [1, 2],
            "total_seconds": 9.0,
            "hook_seconds": 4.0,
        }
        w3_prompt = pro_cut_prompts.build_wash3_prompt(w2_stub, by_id, clauses[2:5], target_seconds=(55.0, 120.0))
        for prompt_text in (w2_prompt, w3_prompt):
            self.assertIn("去重不误杀新卖点维度", prompt_text)
            self.assertIn("没有新信息增量", prompt_text)
            self.assertIn("原料级别、穿着体感/轻重、适配人群、新工艺细节", prompt_text)
            self.assertIn("<60s", prompt_text)
            self.assertIn("绝不误杀唯一卖点", prompt_text)


if __name__ == "__main__":
    unittest.main()
