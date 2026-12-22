import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_video import order_prune, rule_pipeline
from agent_video.db import STAGE_DEFINITIONS, Store
from agent_video.pipeline import run as pipeline
from agent_video.pipeline.ai import DECISION_SCHEMA
from agent_video.pipeline.errors import AIReturnError
from agent_video.pipeline_plugins import PLUGIN_IDS, PRUNE_IDS
from agent_video.runner import JobRunner


class OrderPruneTest(unittest.TestCase):
    def setUp(self):
        audio_check = patch(
            "agent_video.filler_audio.refine_cleanup",
            side_effect=lambda report, *args, **kwargs: report,
        )
        audio_check.start()
        self.addCleanup(audio_check.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.work = self.root / "work"
        self.work.mkdir()
        self.settings = self.root / "data/rule_pipeline.json"
        env = patch.dict(os.environ, {
            "LIVECUT_RULE_PIPELINE": str(self.settings),
            "LIVECUT_PINYIN_RULES": str(self.root / "empty-pinyin.json"),
            "LIVECUT_FILLER_RULES": str(self.root / "empty-filler.json"),
        })
        env.start()
        self.addCleanup(env.stop)
        # 5 segments x 20s = 100s total (id 0 is hook)
        texts = [
            "这条牛仔裤将会成为你的长腿神器。",
            "微弹面料穿上舒适不紧绷。",
            "真的太好看了非常时髦的感觉。",
            "前面说过的微弹真的不紧绷。",
            "搭配白T恤或者毛衣都非常好看。",
        ]
        self.rows = [
            dict(id=i, text=t, start=i * 20.0, end=(i + 1) * 20.0, usable=True, unit=i)
            for i, t in enumerate(texts)
        ]
        self.candidates = pipeline.order_candidates(self.rows)
        self.ordered_ids = [0, 1, 2, 3, 4]
        self.sections = [
            {"role": "hook", "ids": [0]},
            {"role": "selling_point", "ids": [1, 2, 3]},
            {"role": "styling", "ids": [4]},
        ]
        self.calls = []
        self.events = []

    def fake_ai(self, model, prompt, schema, timeout):
        self.calls.append((prompt, schema))
        if schema is DECISION_SCHEMA:
            return {"decisions": [dict(id=r["id"], usable=True, reason="卖点") for r in self.rows]}
        if schema is order_prune.PRUNE_SCHEMA:
            return {
                "removals": [
                    {"id": 0, "category": "empty_praise", "priority": 1, "reason": "尝试删hook"},
                    {"id": 2, "category": "empty_praise", "priority": 2, "reason": "纯空夸无干货"},
                    {"id": 3, "category": "duplicate", "priority": 1, "reason": "与ID 1重复"},
                    {"id": 4, "category": "filler_transition", "priority": 3, "reason": "次要搭配"},
                ]
            }
        return {
            "main_product": "牛仔裤",
            "sections": copy.deepcopy(self.sections),
            "ordered_ids": list(self.ordered_ids),
        }

    def test_disabled_does_no_io_no_calls_no_events(self):
        report = order_prune.prune(
            self.candidates, self.ordered_ids, self.sections, "牛仔裤",
            self.work, "test-model", 20, self.fake_ai,
            lambda *e: self.events.append(e), {"enabled": False, "min_seconds": 60},
        )
        self.assertIsNone(report)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.events, [])
        self.assertFalse((self.work / "plugins").exists())

    def test_hook_protected_and_min_seconds_floor_enforced(self):
        # Total 100s, min_seconds=60s -> can remove at most 40s (2 segments).
        # ID 0 is hook (protected); ID 3 (p=1, -20s -> 80s) & ID 2 (p=2, -20s -> 60s) removed;
        # ID 4 (p=3, would drop to 40s < 60s) protected by min_seconds_floor.
        report = order_prune.prune(
            self.candidates, self.ordered_ids, self.sections, "牛仔裤",
            self.work, "test-model", 20, self.fake_ai,
            lambda *e: self.events.append(e), {"enabled": True, "min_seconds": 60},
        )
        self.assertEqual(report["ai_calls"], 1)
        self.assertEqual(report["kept_ids"], [0, 1, 4])
        self.assertEqual(report["after_seconds"], 60.0)
        self.assertEqual([r["id"] for r in report["removed"]], [2, 3])
        guards = {p["id"]: p["guard"] for p in report["protected"]}
        self.assertEqual(guards[0], "hook_protected")
        self.assertEqual(guards[4], "min_seconds_floor")
        self.assertEqual(
            report["kept_sections"],
            [{"role": "hook", "ids": [0]}, {"role": "selling_point", "ids": [1]}, {"role": "styling", "ids": [4]}],
        )
        # Second call hits cache with 0 AI calls.
        second = order_prune.prune(
            self.candidates, self.ordered_ids, self.sections, "牛仔裤",
            self.work, "test-model", 20, self.fake_ai,
            lambda *e: self.events.append(e), {"enabled": True, "min_seconds": 60},
        )
        self.assertEqual(second["ai_calls"], 0)
        self.assertEqual(len(self.calls), 1)
        # Changing min_seconds invalidates cache.
        third = order_prune.prune(
            self.candidates, self.ordered_ids, self.sections, "牛仔裤",
            self.work, "test-model", 20, self.fake_ai,
            lambda *e: self.events.append(e), {"enabled": True, "min_seconds": 80},
        )
        self.assertEqual(third["ai_calls"], 1)
        self.assertEqual(third["kept_ids"], [0, 1, 2, 4])
        self.assertEqual(third["after_seconds"], 80.0)

    def test_skips_ai_when_already_at_or_below_min_seconds(self):
        report = order_prune.prune(
            self.candidates, self.ordered_ids, self.sections, "牛仔裤",
            self.work, "test-model", 20, self.fake_ai,
            lambda *e: self.events.append(e), {"enabled": True, "min_seconds": 100},
        )
        self.assertTrue(report["skipped"])
        self.assertEqual(report["ai_calls"], 0)
        self.assertEqual(report["kept_ids"], self.ordered_ids)
        self.assertEqual(self.calls, [])

    def test_invalid_removals_rejected(self):
        for bad in (
            {},
            {"removals": [{"id": 99, "category": "duplicate", "priority": 1, "reason": "x"}]},
            {"removals": [{"id": 1, "category": "bad", "priority": 1, "reason": "x"}]},
            {"removals": [{"id": 1, "category": "duplicate", "priority": 5, "reason": "x"}]},
            {"removals": [{"id": 1, "category": "duplicate", "priority": 1, "reason": "  "}]},
            {"removals": [
                {"id": 1, "category": "duplicate", "priority": 1, "reason": "a"},
                {"id": 1, "category": "duplicate", "priority": 2, "reason": "b"},
            ]},
        ):
            with self.assertRaises(AIReturnError):
                order_prune.validate_removals(bad, self.ordered_ids)

    def test_rule_pipeline_persists_order_prune_and_min_seconds(self):
        defaults = rule_pipeline.load_settings()
        self.assertFalse(defaults["features"]["order_prune"]["enabled"])
        self.assertEqual(defaults["features"]["order_prune"]["min_seconds"], 80)
        saved = rule_pipeline.save_setting(self.settings, "order_prune", {"enabled": True, "min_seconds": 90})
        self.assertTrue(saved["features"]["order_prune"]["enabled"])
        self.assertEqual(saved["features"]["order_prune"]["min_seconds"], 90)
        self.assertEqual(rule_pipeline.load_settings(), saved)
        with self.assertRaises(ValueError):
            rule_pipeline.save_setting(self.settings, "order_prune", {"enabled": True, "min_seconds": 10})
        with self.assertRaises(ValueError):
            rule_pipeline.save_setting(self.settings, "order_prune", {"enabled": True, "min_seconds": 500})

    def test_full_pipeline_and_standalone_order_prune_preserve_s4_original(self):
        words = [dict(w=r["text"], s=r["start"], e=r["end"]) for r in self.rows]
        # Full run with order_prune enabled (min_seconds=60)
        rule_pipeline.save_setting(self.settings, "order_prune", {"enabled": True, "min_seconds": 60})
        events = []
        with patch.object(pipeline, "ai_call", side_effect=self.fake_ai), patch.object(pipeline, "render_video"):
            manifest = pipeline.run_pipeline(
                "source.mp4", str(self.work), transcript=([], words),
                target_seconds=(90, 120), max_duration=25.0,
                on_stage=lambda s, st, m: events.append((s, st)),
            )
        self.assertEqual([s for s, st in events if st == "start"], ["asr", "filter", "judge", "order", "order_prune", "render"])
        self.assertEqual(manifest["total_seconds"], 60.0)
        self.assertEqual(manifest["ai_calls"], 3)
        s4_orig = order_prune.load_s4_original(self.work)
        self.assertEqual(s4_orig["ordered_ids"], [0, 1, 2, 3, 4])
        # Re-running standalone order_prune with min_seconds=80 reads s4_original (not already-pruned 60s order.json).
        rule_pipeline.save_setting(self.settings, "order_prune", {"enabled": True, "min_seconds": 80})
        with patch.object(pipeline, "ai_call", side_effect=self.fake_ai):
            res = pipeline.run_pipeline_stage("source.mp4", str(self.work), "order_prune", target_seconds=(90, 120))
        self.assertEqual(res["ordered_ids"], [0, 1, 2, 4])
        self.assertEqual(res["total_seconds"], 80.0)

    def test_store_and_runner_stage_isolation_and_rerun(self):
        store = Store(self.root / "data/agent.db")
        rule_pipeline.save_setting(self.settings, "order_prune", {"enabled": True, "min_seconds": 80})
        jid = store.create_job(title="test", source_path="source.mp4", workspace=str(self.work))
        self.assertEqual(
            [s["stage_id"] for s in store.get_job(jid)["stages"]],
            ["asr", "filter", "judge", "order", "order_prune", "render"],
        )
        for version, kind in [("v2", "direct"), ("v3", "direct"), ("v1", "remix")]:
            other = store.create_job(
                title="other", source_path="source.mp4", workspace=str(self.work),
                pipeline_version=version, job_type=kind,
            )
            self.assertFalse(PLUGIN_IDS.intersection(s["stage_id"] for s in store.get_job(other)["stages"]))
        # Prepare upstream files so runner.rerun_stage('order_prune') succeeds and keeps order.json.
        (self.work / "timeline.json").write_text(json.dumps({"clauses": self.rows}), encoding="utf-8")
        (self.work / "order.json").write_text(json.dumps({"ordered_ids": self.ordered_ids}), encoding="utf-8")
        for s in store.get_job(jid)["stages"]:
            store.stage_done(jid, s["stage_id"], "done")
        store.update_job(jid, status="completed")
        runner = JobRunner(store, self.root)
        runner.rerun_stage(jid, "order_prune")
        self.assertTrue((self.work / "order.json").is_file())
        stages = {s["stage_id"]: s["status"] for s in store.get_job(jid)["stages"]}
        self.assertEqual(stages["order"], "succeeded")
        self.assertEqual(stages["order_prune"], "pending")
        self.assertEqual(stages["render"], "pending")
        # Turning off order_prune removes the stage on next rerun of order.
        store.update_job(jid, status="completed")
        (self.work / "clauses.judged.json").write_text(json.dumps({"clauses": self.rows}), encoding="utf-8")
        rule_pipeline.save_setting(self.settings, "order_prune", {"enabled": False})
        with self.assertRaises(ValueError):
            runner.rerun_stage(jid, "order_prune")
        runner.rerun_stage(jid, "order")
        self.assertFalse(PRUNE_IDS.intersection(s["stage_id"] for s in store.get_job(jid)["stages"]))
        self.assertEqual([s["stage_id"] for s in store.get_job(jid)["stages"]], [s[0] for s in STAGE_DEFINITIONS])


if __name__ == "__main__":
    unittest.main()
