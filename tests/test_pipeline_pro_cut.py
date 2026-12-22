# -*- coding: utf-8 -*-
"""Comprehensive tests for 爆款精剪 (pro_cut) independent pipeline and V1 zero-regression."""
from __future__ import annotations

import copy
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

from agent_video import breath, order_prune, rule_pipeline
from agent_video.db import Store
from agent_video.engine.scripts import render_multi
from agent_video.pipeline import render as pipeline_render
from agent_video.pipeline_pro_cut import cache as pro_cut_cache
from agent_video.pipeline_pro_cut import history as pro_cut_history
from agent_video.pipeline_pro_cut import postprocess as pro_cut_postprocess
from agent_video.pipeline_pro_cut import prompts as pro_cut_prompts
from agent_video.pipeline_pro_cut import run as pro_cut_run
from agent_video.pipeline_pro_cut import selection as pro_cut_selection
from agent_video.pipeline_versions import (
    PRO_CUT_DEFAULT_TARGET,
    PRO_CUT_DEFAULT_TARGET_STR,
    normalize_version,
    stages_for,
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
    """Synthetic women's wear clauses: 1 multi-clause long unit + several 3-4s clauses."""
    return [
        # Unit 0 (7.0s combined, splits into 3.0s + 4.0s short hook candidates)
        {"id": 0, "start": 0.0, "end": 3.0, "text": "微胖梨形身材看这条阔腿裤直接藏胯", "usable": True},
        {"id": 1, "start": 3.05, "end": 7.05, "text": "高腰垂感面料把小肚子完全隐形显得腿特别直", "usable": True},
        # Unit 1 (3.2s)
        {"id": 2, "start": 8.0, "end": 11.2, "text": "小个子女生穿这条裤子视觉显高五公分", "usable": True},
        # Unit 2 (3.5s)
        {"id": 3, "start": 12.0, "end": 15.5, "text": "高支精梳垂感天丝面料透气不贴腿夏天穿凉爽", "usable": True},
        # Unit 3 (3.5s)
        {"id": 4, "start": 16.5, "end": 20.0, "text": "立体双褶腰头剪裁坐下来也不勒腰部曲线自然", "usable": True},
        # Unit 4 (3.0s)
        {"id": 5, "start": 21.0, "end": 24.0, "text": "通勤搭白衬衫周末配针织衫一套就能轻松出门", "usable": True},
        # Unit 5 (2.5s - low value opening for quality gate testing)
        {"id": 6, "start": 25.0, "end": 27.5, "text": "姐妹们今天给大家看一下这一款裤子版型挺好", "usable": True},
    ]


def _mock_judge_response(ids: list[int]) -> dict:
    decisions = []
    for cid in ids:
        decisions.append({
            "id": cid,
            "usable": True,
            "hook_strength": 9 if cid in (0, 2) else (2 if cid == 6 else 6),
            "information_gain": 8 if cid != 6 else 4,
            "pain_point": "微胖遮胯" if cid == 0 else ("小个子显高" if cid == 2 else "面料版型"),
            "asr_reliable": True,
            "reason": "实质卖点",
        })
    return {"decisions": decisions}


class Module0VersionRegistrationTest(unittest.TestCase):
    def test_normalize_version_supports_pro_cut_variants_and_keeps_v1_default(self):
        self.assertEqual(normalize_version(), "v1")
        for raw in ("pro_cut", "PRO_CUT", "pro-cut", "PRO-CUT", "Pro-Cut"):
            self.assertEqual(normalize_version(raw), "pro_cut")
        with self.assertRaises(ValueError):
            normalize_version("v4")

    def test_pro_cut_job_creation_defaults_and_v1_untouched(self):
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
                    "angle": "显瘦反差",
                })
                self.assertEqual(v1_job["pipeline_version"], "v1")
                self.assertEqual(v1_job["target_seconds"], "70-90")
                self.assertEqual(len(v1_job["stages"]), 5)

                self.assertEqual(PRO_CUT_DEFAULT_TARGET, (80.0, 100.0))
                self.assertEqual(PRO_CUT_DEFAULT_TARGET_STR, "80-100")
                self.assertEqual(pro_cut_job["pipeline_version"], "pro_cut")
                self.assertEqual(pro_cut_job["target_seconds"], "80-100")
                stage_ids = [s["stage_id"] for s in pro_cut_job["stages"]]
                self.assertEqual(stage_ids, ["asr", "filter", "judge", "claim_extract", "claim_group", "order", "render"])
                # Verify rule_pipeline.json was NOT modified
                self.assertEqual(json.loads(rules_path.read_text(encoding="utf-8")), original_rules)
                # Verify pro_cut_config.json saved
                cfg = json.loads((Path(pro_cut_job["workspace"]) / "pro_cut_config.json").read_text(encoding="utf-8"))
                self.assertEqual(cfg["angle"], "显瘦反差")
                # Remix rejected on pro_cut
                with self.assertRaises(ValueError):
                    app.create_job({"job_type": "remix", "pipeline_version": "pro_cut"})

    def test_child_router_dispatches_pro_cut_full_and_stage(self):
        with tempfile.TemporaryDirectory() as temp:
            for stage in (None, "judge"):
                queue = Mock()
                with patch("agent_video.runner.os.setsid", create=True), \
                     patch("agent_video.pipeline_pro_cut.run.run_pipeline", return_value={"ok": True}) as full_pro_cut, \
                     patch("agent_video.pipeline_pro_cut.run.run_pipeline_stage", return_value={"ok": True}) as stage_pro_cut:
                    _run_pipeline_child(queue, "fixture.mp4", temp, (80.0, 100.0), stage, pipeline_version="pro_cut")
                if stage:
                    stage_pro_cut.assert_called_once()
                    full_pro_cut.assert_not_called()
                else:
                    full_pro_cut.assert_called_once()
                    stage_pro_cut.assert_not_called()
                self.assertEqual(queue.put.call_args.args[0][0], "success")


class Module1SharedCacheTest(unittest.TestCase):
    def test_s1_direct_and_s3_shared_cache_hit_miss_and_force_refresh(self):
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
                {"w": "微胖梨形身材看这条阔腿裤直接藏胯", "s": 0.0, "e": 3.0},
                {"w": "小个子女生穿这条裤子视觉显高五公分", "s": 4.0, "e": 7.2},
                {"w": "高支精梳垂感天丝面料透气不贴腿夏天穿凉爽", "s": 8.0, "e": 11.5},
            ]
            sentences = [{"t": w["w"], "s": w["s"], "e": w["e"]} for w in words]

            asr_calls = []
            def fake_asr(m, wd, backend=None, model=None):
                asr_calls.append(wd)
                return sentences, words, 12.0

            judge_calls = []
            def fake_ai(model, prompt, schema, timeout):
                props = schema.get("properties", {})
                if "decisions" in props:
                    judge_calls.append(prompt)
                    import re
                    ids = [int(x) for x in re.findall(r'"id":\s*(\d+)', prompt)]
                    return _mock_judge_response(ids)
                if "items" in props:
                    import re
                    ids = [int(x) for x in re.findall(r'"id":\s*(\d+)', prompt)]
                    return {"items": [{"id": i, "subject": "阔腿裤", "claims": ["显瘦"], "conditions": "", "standalone": True} for i in ids]}
                if "groups" in props:
                    return {"groups": []}
                # Order call
                import re
                m = re.search(r"【Hook 专用短句候选池 hook_candidates[^】]*】：\n([^\n]+)", prompt)
                hooks = json.loads(m.group(1)) if m else []
                hook_id = hooks[0]["id"] if hooks else 0
                body_m = re.search(r"【正文句单元候选池 body_candidates】：\n([^\n]+)", prompt)
                bodies = json.loads(body_m.group(1)) if body_m else []
                hook_members = set(hooks[0]["members"]) if hooks else {hook_id}
                body_ids = [b["id"] for b in bodies if not hook_members.intersection(b["members"])]
                ordered = [hook_id] + body_ids
                sections = [{"role": "hook", "ids": [hook_id]}]
                if body_ids:
                    sections.append({"role": "selling_point", "ids": body_ids})
                return {"main_product": "阔腿裤", "sections": sections, "ordered_ids": ordered}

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
                # Job 1: cold miss -> runs ASR + S3 judge, writes shared/s1 and shared/s3
                m1 = pro_cut_run.run_pipeline(
                    str(media), str(ws1), product_name="阔腿裤", ai_model="test-model",
                    project_root=root, postprocess_enabled=False,
                )
                self.assertEqual(len(asr_calls), 1)
                self.assertEqual(len(judge_calls), 1)
                self.assertFalse(m1["cache"]["s1"]["hit"])
                self.assertFalse(m1["cache"]["s3"]["hit"])
                self.assertEqual(m1["cache"]["s3"]["schema_version"], "pro-cut-s3-v1")
                self.assertTrue(any((source_root / "shared" / "s1").glob("direct-*.json")))
                self.assertTrue(any((source_root / "shared" / "s3").glob("*.json")))

                # Job 2: same material + same product + same model -> BOTH S1 and S3 HIT!
                m2 = pro_cut_run.run_pipeline(
                    str(media), str(ws2), product_name="阔腿裤", ai_model="test-model",
                    project_root=root, postprocess_enabled=False,
                )
                self.assertEqual(len(asr_calls), 1, "S1 shared cache must skip duplicate ASR")
                self.assertEqual(len(judge_calls), 1, "S3 shared cache must skip duplicate LLM judge")
                self.assertTrue(m2["cache"]["s1"]["hit"])
                self.assertTrue(m2["cache"]["s3"]["hit"])

                # Job 3: different product_name -> S1 hits, S3 misses (fingerprint changed)
                m3 = pro_cut_run.run_pipeline(
                    str(media), str(ws3), product_name="针织开衫", ai_model="test-model",
                    project_root=root, postprocess_enabled=False,
                )
                self.assertEqual(len(asr_calls), 1)
                self.assertEqual(len(judge_calls), 2)
                self.assertTrue(m3["cache"]["s1"]["hit"])
                self.assertFalse(m3["cache"]["s3"]["hit"])

                # Rerun stage "judge" on ws2 via JobRunner: clears judge.checkpoint.json & bypasses shared/s3/
                (ws2 / "judge.checkpoint.json").write_text('{"version": 1, "batches": {"stale": []}}', encoding="utf-8")
                store = Store(root / "agent.db")
                jid = store.create_job(title="j2", source_path=str(media), workspace=str(ws2),
                                       pipeline_version="pro_cut", product_name="阔腿裤")
                runner = JobRunner(store, root)
                runner.rerun_stage(jid, "judge")
                self.assertFalse((ws2 / "judge.checkpoint.json").exists(), "rerun judge must clear checkpoint")
                self.assertTrue((ws2 / "pro_cut_rerun.json").is_file())
                res = pro_cut_run.run_pipeline_stage(
                    str(media), str(ws2), "judge", product_name="阔腿裤", ai_model="test-model",
                )
                self.assertEqual(len(judge_calls), 3, "rerun judge must bypass shared/s3/ and call LLM fresh")
                self.assertFalse(res["s3_cache"]["hit"])
                self.assertTrue(res["s3_cache"]["refreshed"])


class Module2GoldenHookQualityAndHistoryTest(unittest.TestCase):
    def test_s3_schema_enforces_asr_unreliable_and_empty_praise_rejection(self):
        clauses = [
            {"id": 0, "start": 0.0, "end": 2.5, "text": "乱码呃啊哦碎裂片段"},
            {"id": 1, "start": 3.0, "end": 5.0, "text": "真的很好看绝了"},
            {"id": 2, "start": 6.0, "end": 9.0, "text": "微胖梨形身材穿这条直接遮胯显瘦"},
        ]
        raw = {
            "decisions": [
                {"id": 0, "usable": True, "hook_strength": 5, "information_gain": 5,
                 "pain_point": "无", "asr_reliable": False, "reason": "模型误放行"},
                {"id": 1, "usable": True, "hook_strength": 3, "information_gain": 1,
                 "pain_point": "无", "asr_reliable": True, "reason": "夸赞"},
                {"id": 2, "usable": True, "hook_strength": 9, "information_gain": 8,
                 "pain_point": "微胖遮胯", "asr_reliable": True, "reason": "强痛点"},
            ]
        }
        validated = pro_cut_prompts.validate_pro_cut_decisions(raw, clauses)
        self.assertFalse(validated[0]["usable"])
        self.assertFalse(validated[1]["usable"])
        self.assertTrue(validated[2]["usable"])
        self.assertEqual(validated[2]["hook_strength"], 9)

    def test_hook_pool_splits_long_unit_and_quality_gate_triggers_rewrite(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            ws = root / "edits" / "job1"
            shared = root / "shared"
            ws.mkdir(parents=True)
            clauses = _sample_clauses()
            # Simulate S2.5 unit assignment: clauses 0 & 1 in same 7.05s unit
            clauses[0].update(unit=0, hook_strength=9, information_gain=8, pain_point="微胖遮胯", asr_reliable=True)
            clauses[1].update(unit=0, hook_strength=7, information_gain=8, pain_point="遮小肚子", asr_reliable=True)
            for idx, c in enumerate(clauses[2:], start=1):
                c.update(unit=idx, hook_strength=8 if c["id"] == 2 else (2 if c["id"] == 6 else 6),
                         information_gain=7, pain_point="版型", asr_reliable=True)

            all_by_id, body, hooks = pro_cut_selection.build_pro_cut_candidates(clauses)
            # Unit 0 is 7.05s in body, but its 3.0s sub-clause must appear in hook_candidates!
            self.assertGreater(body[0]["end"] - body[0]["start"], 6.0)
            short_hook_for_c0 = next((h for h in hooks if h["members"] == [0]), None)
            self.assertIsNotNone(short_hook_for_c0)
            self.assertLessEqual(short_hook_for_c0["end"] - short_hook_for_c0["start"], 4.5)

            # Test S4: Attempt 1 returns overlong >5s hook (unit 0 = 7.05s),
            # Attempt 2 returns LOW_VALUE_OPENING ("姐妹们今天给大家..."),
            # Attempt 3 returns clean 3.0s pain-point hook!
            call_count = 0
            def fake_order_ai(model, prompt, schema, timeout):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    return {"main_product": "阔腿裤", "sections": [{"role": "hook", "ids": [0]}, {"role": "selling_point", "ids": [3]}], "ordered_ids": [0, 3]}
                if call_count == 2:
                    return {"main_product": "阔腿裤", "sections": [{"role": "hook", "ids": [6]}, {"role": "selling_point", "ids": [3, 4]}], "ordered_ids": [6, 3, 4]}
                return {"main_product": "阔腿裤", "sections": [{"role": "hook", "ids": [short_hook_for_c0["id"]]}, {"role": "selling_point", "ids": [3, 4, 5]}], "ordered_ids": [short_hook_for_c0["id"], 3, 4, 5]}

            from agent_video.pipeline_pro_cut.stage_order import run_s4_order
            with patch.dict(os.environ, {"LIVECUT_FILLER_RULES": str(root / "empty_filler.json")}):
                res = run_s4_order(
                    clauses, str(ws), shared, str(root / "dummy.mp4"), "dummy.mp4", 30.0,
                    call_fn=fake_order_ai, model="test-model", target_seconds=(80.0, 100.0),
                    plugins={"semantic_groups": False, "order_prune": True, "filler": False, "breath": False},
                    product_name="阔腿裤",
                )
            self.assertEqual(call_count, 3)
            self.assertLessEqual(res["hook_seconds"], 5.0)
            self.assertEqual(res["sections"][0]["ids"], [short_hook_for_c0["id"]])
            self.assertTrue(res["quality_gate"]["ok"])

    def test_edit_history_anti_collision_angle_rotation_and_exhaustion(self):
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp) / "shared"
            hooks = [
                {"id": 100, "start": 0.0, "end": 3.0, "text": "微胖梨形看过来", "members": [0], "hook_strength": 9, "information_gain": 8},
                {"id": 101, "start": 4.0, "end": 7.0, "text": "小个子显高秘诀", "members": [1], "hook_strength": 8, "information_gain": 7},
            ]
            # Round 1
            entries0 = pro_cut_history.load_edit_history(shared)
            self.assertEqual(pro_cut_history.choose_angle(entries0), "身材痛点")
            pool1, info1 = pro_cut_history.filter_hooks_against_history(hooks, entries0)
            self.assertEqual([h["id"] for h in pool1], [100, 101])
            self.assertFalse(info1["exhausted"])
            pro_cut_history.record_edit_history(shared, job_id="j1", angle="身材痛点", hook_ids=[100], ordered_ids=[100, 2, 3], hook_member_ids=[0], ordered_member_ids=[0, 2, 3])

            # Round 2: hard excludes 100, auto-rotates angle to 显瘦反差
            entries1 = pro_cut_history.load_edit_history(shared)
            self.assertEqual(pro_cut_history.choose_angle(entries1), "显瘦反差")
            self.assertEqual(pro_cut_history.choose_angle(entries1, explicit_angle="场景穿搭"), "场景穿搭")
            pool2, info2 = pro_cut_history.filter_hooks_against_history(hooks, entries1)
            self.assertEqual([h["id"] for h in pool2], [101])
            self.assertFalse(info2["exhausted"])
            pro_cut_history.record_edit_history(shared, job_id="j2", angle="显瘦反差", hook_ids=[101], ordered_ids=[101, 4], hook_member_ids=[1], ordered_member_ids=[1, 4])

            # Round 3: pool exhausted -> rotates by least-used without crashing, records note
            entries2 = pro_cut_history.load_edit_history(shared)
            self.assertEqual(pro_cut_history.choose_angle(entries2), "场景穿搭")
            pool3, info3 = pro_cut_history.filter_hooks_against_history(hooks, entries2)
            self.assertEqual(len(pool3), 2)
            self.assertTrue(info3["exhausted"])
            self.assertIn("轮换", info3["note"])


class Module3PruneBreathAndDurationCapTest(unittest.TestCase):
    def test_order_prune_protect_hook_flag_and_hard_duration_cap(self):
        by_id = {
            1: {"id": 1, "start": 0.0, "end": 2.5, "text": "姐妹们今天给大家看看", "hook_strength": 2, "information_gain": 2},
            2: {"id": 2, "start": 3.0, "end": 6.0, "text": "微胖梨形直接遮胯显瘦十斤", "hook_strength": 9, "information_gain": 9},
            3: {"id": 3, "start": 10.0, "end": 55.0, "text": "高腰立体剪裁垂感天丝面料", "information_gain": 9},
            4: {"id": 4, "start": 60.0, "end": 100.0, "text": "版型流畅遮肉显腿直", "information_gain": 8},
            5: {"id": 5, "start": 105.0, "end": 135.0, "text": "平时上班约会都能搭很省心", "information_gain": 6},
            6: {"id": 6, "start": 140.0, "end": 160.0, "text": "喜欢就点关注收藏", "information_gain": 4},
        }
        sections = [
            {"role": "hook", "ids": [1, 2]},
            {"role": "selling_point", "ids": [3, 4]},
            {"role": "styling", "ids": [5]},
            {"role": "cta", "ids": [6]},
        ]
        # V1 safe default: protect_hook=True leaves hook [1, 2] untouched
        v1_res = order_prune.prune_order(sections, by_id, protect_hook=True, max_total_seconds=None)
        self.assertEqual(v1_res["sections"][0]["ids"], [1, 2])

        # pro_cut: protect_hook=False prunes weak greeting prefix 1 from hook & enforces 100s hard cap!
        pro_cut_res = order_prune.prune_order(sections, by_id, protect_hook=False, max_hook_seconds=5.0, max_total_seconds=100.0)
        self.assertEqual(pro_cut_res["sections"][0]["ids"], [2])
        self.assertLessEqual(pro_cut_res["total_seconds"], 100.0)
        # Non-core cta (6) and styling (5) dropped before core selling_point (3, 4)
        self.assertNotIn(6, pro_cut_res["ordered_ids"])
        self.assertNotIn(5, pro_cut_res["ordered_ids"])
        self.assertIn(2, pro_cut_res["ordered_ids"])
        self.assertIn(3, pro_cut_res["ordered_ids"])
        self.assertIn(4, pro_cut_res["ordered_ids"])

        # Safety guarantee: never empties hook even if all hook items are weak
        weak_only = [{"role": "hook", "ids": [1]}]
        safe_res = order_prune.prune_order(weak_only, by_id, protect_hook=False, max_total_seconds=100.0)
        self.assertEqual(safe_res["sections"][0]["ids"], [1])

    def test_breath_interior_jump_cut_and_v1_compat(self):
        clips = [{"id": 10, "text": "高腰设计非常显瘦", "start": 0.0, "end": 4.0}]
        words = [{"s": 0.2, "e": 1.4}, {"s": 2.3, "e": 3.7}]
        # Detected pauses: 0.9s interior pause [1.4, 2.3]
        with patch.object(breath, "pauses", return_value=[(1.4, 2.3)]):
            v1_report = breath.calibrate(clips, "dummy.mp4", words=words)
            self.assertEqual(v1_report["version"], 1)
            self.assertEqual(len(v1_report["cleaned_candidates"]), 1)
            self.assertEqual(breath.restore(v1_report, clips), v1_report["cleaned_candidates"])

            pro_cut_report = breath.calibrate(
                clips, "dummy.mp4", words=words,
                trim_interior_pauses=True, interior_pause_min_sec=0.35,
            )
            self.assertEqual(pro_cut_report["version"], 2)
            self.assertEqual(len(pro_cut_report["cleaned_candidates"]), 2)
            p1, p2 = pro_cut_report["cleaned_candidates"]
            # Must preserve word boundaries with breathing pad (never cut into [0.2, 1.4] or [2.3, 3.7])
            self.assertGreaterEqual(p1["end"], 1.44)
            self.assertLessEqual(p2["start"], 2.26)
            self.assertLess(pro_cut_report["total_seconds"], 3.5)
            self.assertEqual(breath.restore(pro_cut_report, clips), pro_cut_report["cleaned_candidates"])

            # Filler-split consecutive clips sharing the same id must also restore cleanly in v2
            split_clips = [
                {"id": 72, "text": "前段", "start": 10.0, "end": 12.0},
                {"id": 72, "text": "后段", "start": 12.4, "end": 14.5},
            ]
            split_words = [{"s": 10.1, "e": 11.9}, {"s": 12.5, "e": 14.4}]
            with patch.object(breath, "pauses", return_value=[]):
                split_report = breath.calibrate(
                    split_clips, "dummy.mp4", words=split_words,
                    trim_interior_pauses=True, interior_pause_min_sec=0.35,
                )
            self.assertEqual(breath.restore(split_report, split_clips), split_report["cleaned_candidates"])


class Module4RenderDedupAndPostprocessTest(unittest.TestCase):
    def test_render_multi_flags_default_off_and_pro_cut_enables_metadata_strip_and_dedup(self):
        flt = render_multi.dedup_visual_filter(1080, 1920, seed=12345)
        self.assertIn("scale=", flt)
        self.assertIn("crop=1080:1920", flt)
        self.assertIn("eq=brightness=", flt)

        # Verify pipeline/render.py passes flags ONLY when explicitly enabled
        captured = []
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
            self.assertNotIn("--dedup-visual", captured[-1])

            pipeline_render.render_video(
                "src.mp4", segs, str(Path(temp) / "pro_cut.mp4"), temp,
                strip_metadata=True, dedup_visual=True, dedup_seed=77,
            )
            self.assertIn("--strip-metadata", captured[-1])
            self.assertIn("--dedup-visual", captured[-1])
            self.assertIn("--dedup-seed", captured[-1])

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg required")
    def test_real_render_metadata_strip_and_postprocess_degrade_vs_applied(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            media = root / "source.mp4"
            _make_sample_video(media, duration=3.0)
            ws = root / "job"
            ws.mkdir()
            base_out = ws / "deliverables" / "clip.mp4"

            # 1) Render with strip_metadata=True & dedup_visual=True
            pipeline_render.render_video(
                str(media), [{"id": 0, "start": 0.0, "end": 2.0}],
                str(base_out), str(ws),
                width=160, height=240, preset="ultrafast",
                strip_metadata=True, dedup_visual=True, dedup_seed=42,
            )
            self.assertTrue(base_out.is_file())
            probe = json.loads(subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(base_out)],
                encoding="utf-8",
            ))
            tags = probe.get("format", {}).get("tags") or {}
            self.assertNotIn("title", tags)
            self.assertNotIn("comment", tags)

            # 2) Postprocess with EMPTY/unconfigured material pool -> graceful degradation!
            degraded = pro_cut_postprocess.apply_pro_cut_postprocess(base_out, ws, project_root=root / "empty_proj")
            self.assertEqual(degraded["status"], "degraded")
            self.assertIn("后处理素材池未就绪", degraded["reason"])
            self.assertTrue(degraded["setup_hint"])
            self.assertEqual(degraded["final_output"], degraded["base_output"])
            self.assertIsNone(degraded["postprocessed_output"])

            # 3) Postprocess with CONFIGURED PIP video + image + BGM audio -> applied!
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
            self.assertIsNotNone(applied["postprocessed_output"])
            self.assertNotEqual(applied["final_output"], applied["base_output"])
            self.assertTrue((ws / applied["final_output"]).is_file())
            self.assertTrue((ws / applied["base_output"]).is_file())
            for effect in ("pip_video", "pip_image_rotate", "progress_bar_animated", "sticker", "bgm_mix"):
                self.assertIn(effect, applied["applied_effects"])


class AdditionalEdgeCasesTest(unittest.TestCase):
    def test_rectify_hook_never_allows_overlong_or_low_value_hook(self):
        clauses = _sample_clauses()
        clauses[0].update(unit=0, hook_strength=9, information_gain=8, pain_point="微胖遮胯", asr_reliable=True)
        clauses[1].update(unit=0, hook_strength=6, information_gain=7, pain_point="遮小肚子", asr_reliable=True)
        for idx, c in enumerate(clauses[2:], start=1):
            c.update(unit=idx, hook_strength=8 if c["id"] == 2 else 5, information_gain=7, pain_point="版型", asr_reliable=True)
        all_by_id, _, hooks = pro_cut_selection.build_pro_cut_candidates(clauses)

        # Oversized 7.05s hook (unit 0) gets rectified from pool to <= 5.0s
        sections = [{"role": "hook", "ids": [0]}, {"role": "selling_point", "ids": [3, 4]}]
        fixed_sections, fixed_ids, rectified, note = pro_cut_selection.rectify_hook_from_pool(
            sections, all_by_id, hooks, "阔腿裤", max_hook_seconds=5.0,
        )
        self.assertTrue(rectified)
        self.assertTrue(note)
        hook_dur = sum(all_by_id[cid]["end"] - all_by_id[cid]["start"] for cid in fixed_sections[0]["ids"])
        self.assertLessEqual(hook_dur, 5.0)
        self.assertEqual(fixed_ids[0], fixed_sections[0]["ids"][0])

    def test_timeline_s1_shared_cache_reuses_v1_snapshot_and_promotes_to_shared(self):
        from agent_video import s1_cache
        from agent_video.timeline import TimelineSegment, VirtualTimeline
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            media = root / "src.mp4"
            media.write_bytes(b"media-content")
            vt = VirtualTimeline(
                "tl_demo", title="测试时间线",
                segments=[TimelineSegment("seg1", 0.0, 5.0, str(media), 0.0, 5.0, 1.0)],
            )
            tl_root = root / "workspaces" / "timelines" / "tl_demo-abc"
            v1_ws = tl_root / "edits" / "job_v1"
            pro_cut_ws = tl_root / "edits" / "job_pro_cut"
            shared = tl_root / "shared"
            v1_ws.mkdir(parents=True)
            pro_cut_ws.mkdir(parents=True)
            shared.mkdir(parents=True)

            with patch("agent_video.s1_cache.validate_audio_timeline"):
                key = s1_cache.input_key(vt, "v1")
                clauses_data = {
                    "source": vt.title,
                    "duration": 5.0,
                    "timeline_id": vt.timeline_id,
                    "virtual_timeline": vt.to_dict(),
                    "clauses": [{"id": 0, "start": 0.0, "end": 3.0, "text": "微胖梨形显瘦阔腿裤"}],
                    "words": [{"w": "微胖梨形显瘦阔腿裤", "s": 0.0, "e": 3.0}],
                }
                (v1_ws / "clauses.json").write_text(json.dumps(clauses_data, ensure_ascii=False), encoding="utf-8")
                s1_cache.save(v1_ws, key)

                loaded_key, data, reused = pro_cut_cache.load_s1_timeline(shared, pro_cut_ws, vt)
                self.assertEqual(loaded_key, key)
                self.assertIsNotNone(data)
                self.assertIsNotNone(reused)
                self.assertTrue(pro_cut_cache.s1_timeline_cache_path(shared, key).is_file())

    def test_jianying_drafts_lists_pro_cut_while_keeping_v1_default(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = Application(root)
            with patch("agent_video.jianying.list_jianying_drafts", return_value=[]):
                info = app.list_jianying_drafts()
            self.assertEqual(info["default_pipeline_version"], "v1")
            self.assertIn("pro_cut", info["pipeline_versions"])
            self.assertEqual(info["pipeline_versions"], ["v1", "pro_cut", "v2", "v3", "clean_cut"])


if __name__ == "__main__":
    unittest.main()
