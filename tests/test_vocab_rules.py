# -*- coding: utf-8 -*-
"""S2 词表结界（禁用词 / 放行词）热重载、放行优先与 REST API 单元测试。"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from agent_video import vocab_rules
from agent_video.engine.scripts import badvocab
from agent_video.pipeline.filter import activate_account_vocab, filter_clauses
from agent_video.server import ServiceSession


def _http_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class VocabRulesCoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.vocab_path = self.root / "vocab_rules.json"
        self.pinyin_path = self.root / "pinyin_rules.json"
        self.pinyin_path.write_text(json.dumps({"rules": []}), encoding="utf-8")
        activate_account_vocab()
        vocab_rules.clear_cache()

    def tearDown(self):
        vocab_rules.clear_cache()
        self._tmp.cleanup()

    def test_defaults_and_allowlist_precedence_and_cooccurring_violation(self):
        vocab_rules.ensure_initialized(self.vocab_path)
        bundle = vocab_rules.load_vocab_rules(self.vocab_path)
        for term in ("万元级别", "穿进专柜毫无压力", "带进专柜毫无压力"):
            self.assertIn(term, bundle["custom_allowed"])

        with mock.patch.dict(os.environ, {"LIVECUT_VOCAB_RULES": str(self.vocab_path)}):
            clauses = [
                {"id": 0, "start": 0.0, "end": 2.5, "text": "这件羊绒大衣万元级别质感"},
                {"id": 1, "start": 3.0, "end": 5.5, "text": "这件穿进专柜毫无压力"},
                {"id": 2, "start": 6.0, "end": 8.5, "text": "包包带进专柜毫无压力"},
                # 繁体放行词也应命中放行（与前句文案不同，避免触发字面去重）
                {"id": 3, "start": 9.0, "end": 11.5, "text": "秋冬羊絨外套穿進專櫃毫無壓力"},
                # 同句包含放行词 + 真实违禁词 1比1 -> 必须继续拦截！
                {"id": 4, "start": 12.0, "end": 14.5, "text": "穿进专柜毫无压力但是1比1"},
            ]
            filter_clauses(clauses, pinyin_rules={"revision": "empty", "rules": []})
            self.assertTrue(clauses[0]["usable"], clauses[0])
            self.assertTrue(clauses[1]["usable"], clauses[1])
            self.assertTrue(clauses[2]["usable"], clauses[2])
            self.assertTrue(clauses[3]["usable"], clauses[3])
            self.assertFalse(clauses[4]["usable"])
            self.assertEqual(clauses[4]["reason"], "hard_vocab")

    def test_mtime_hot_reload_without_manual_cache_clear(self):
        vocab_rules.ensure_initialized(self.vocab_path)
        with mock.patch.dict(os.environ, {"LIVECUT_VOCAB_RULES": str(self.vocab_path)}):
            self.assertIsNone(badvocab.hit("这件外套冰丝凉感非常舒服"))

            # Directly rewrite file on disk (simulating external edit / API write)
            updated = {
                "version": 1,
                "custom_blocked": ["冰丝凉感"],
                "custom_allowed": list(vocab_rules.DEFAULT_CUSTOM_ALLOWED),
                "disabled_builtin_blocked": [],
            }
            # Ensure mtime_ns/size visibly changes even on coarse filesystems
            time.sleep(0.01)
            self.vocab_path.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
            self.assertEqual(badvocab.hit("这件外套冰丝凉感非常舒服"), "冰丝凉感")

    def test_toggle_builtin_blocked_and_pinyin_masking(self):
        vocab_rules.ensure_initialized(self.vocab_path)
        with mock.patch.dict(os.environ, {"LIVECUT_VOCAB_RULES": str(self.vocab_path)}):
            self.assertIsNotNone(badvocab.hit("今天仓库全是现货发"))
            res = vocab_rules.toggle_builtin_blocked("现货", enabled=False, path=self.vocab_path)
            self.assertFalse(res["enabled"])
            self.assertIn("现货", res["disabled_builtin_blocked"])
            self.assertIsNone(badvocab.hit("今天仓库全是现货发"))

            # Re-enable builtin term
            res2 = vocab_rules.toggle_builtin_blocked("现货", enabled=True, path=self.vocab_path)
            self.assertTrue(res2["enabled"])
            self.assertIsNotNone(badvocab.hit("今天仓库全是现货发"))

            # Allowlist masks text before pinyin matching too
            vocab_rules.add_allowed_terms("独家专享工艺", self.vocab_path)
            clauses = [{"id": 0, "start": 0.0, "end": 2.5, "text": "这件采用独家专享工艺制作"}]
            pinyin_snap = {"revision": "p1", "rules": [{"id": "r1", "pinyin": "zhuan xiang", "enabled": True, "note": ""}]}
            filter_clauses(clauses, pinyin_rules=pinyin_snap)
            self.assertTrue(clauses[0]["usable"])


class VocabRulesApiTest(unittest.TestCase):
    def test_rest_api_crud_toggle_and_live_test(self):
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            data_root = Path(tmp)
            with ServiceSession(repo_root, port=0, data_root=data_root) as session:
                base = session.url

                # 1. GET /api/rules/vocab
                status, data = _http_json(f"{base}/api/rules/vocab")
                self.assertEqual(status, 200)
                self.assertIn("万元级别", data["custom_allowed"])
                self.assertIn("穿进专柜毫无压力", data["custom_allowed"])
                self.assertIn("带进专柜毫无压力", data["custom_allowed"])
                self.assertGreater(data["stats"]["builtin_total"], 20)
                self.assertEqual(len(data["builtin_allowed_rules"]), 4)

                # 2. POST /api/rules/vocab/test on defaults
                status, res = _http_json(
                    f"{base}/api/rules/vocab/test",
                    method="POST",
                    payload={"text": "这件大衣万元级别，穿进专柜毫无压力"},
                )
                self.assertEqual(status, 200)
                self.assertTrue(res["allowed"])
                self.assertEqual(res["verdict"], "pass")
                self.assertIn("万元级别", res["matched_allowed"])
                self.assertIn("穿进专柜毫无压力", res["matched_allowed"])

                # Co-occurring violation still blocked
                status, res_mix = _http_json(
                    f"{base}/api/rules/vocab/test",
                    method="POST",
                    payload={"text": "穿进专柜毫无压力但是1比1"},
                )
                self.assertEqual(status, 200)
                self.assertFalse(res_mix["allowed"])
                self.assertEqual(res_mix["verdict"], "block")
                self.assertTrue(any(m["term"] == "1比1" for m in res_mix["matched_blocked"]))

                # 3. POST & DELETE /api/rules/vocab/block (batch add)
                status, res_blk = _http_json(
                    f"{base}/api/rules/vocab/block",
                    method="POST",
                    payload={"text": "清仓甩卖，赔本赚吆喝\n全网最低"},
                )
                self.assertEqual(status, 200)
                self.assertEqual(set(res_blk["added"]), {"清仓甩卖", "赔本赚吆喝", "全网最低"})

                status, res_test_blk = _http_json(
                    f"{base}/api/rules/vocab/test",
                    method="POST",
                    payload={"text": "今天清仓甩卖真的划算"},
                )
                self.assertEqual(status, 200)
                self.assertFalse(res_test_blk["allowed"])
                self.assertEqual(res_test_blk["reason"], "custom_blocked")

                status, res_del_blk = _http_json(
                    f"{base}/api/rules/vocab/block",
                    method="DELETE",
                    payload={"term": "清仓甩卖"},
                )
                self.assertEqual(status, 200)
                self.assertNotIn("清仓甩卖", res_del_blk["custom_blocked"])

                # 4. POST & DELETE /api/rules/vocab/allow
                status, res_allow = _http_json(
                    f"{base}/api/rules/vocab/allow",
                    method="POST",
                    payload={"terms": ["高定专柜质感"]},
                )
                self.assertEqual(status, 200)
                self.assertIn("高定专柜质感", res_allow["custom_allowed"])

                status, res_del_allow = _http_json(
                    f"{base}/api/rules/vocab/allow",
                    method="DELETE",
                    payload={"term": "高定专柜质感"},
                )
                self.assertEqual(status, 200)
                self.assertNotIn("高定专柜质感", res_del_allow["custom_allowed"])

                # 5. POST /api/rules/vocab/builtin/toggle
                status, res_off = _http_json(
                    f"{base}/api/rules/vocab/builtin/toggle",
                    method="POST",
                    payload={"term": "专柜价", "enabled": False},
                )
                self.assertEqual(status, 200)
                self.assertFalse(res_off["enabled"])
                self.assertEqual(res_off["stats"]["disabled_builtin_count"], 1)

                status, res_test_released = _http_json(
                    f"{base}/api/rules/vocab/test",
                    method="POST",
                    payload={"text": "这件大衣质感堪比专柜价水平"},
                )
                self.assertEqual(status, 200)
                self.assertTrue(res_test_released["allowed"])
                self.assertIn("专柜价", res_test_released["matched_builtin_disabled"])

                status, res_on = _http_json(
                    f"{base}/api/rules/vocab/builtin/toggle",
                    method="POST",
                    payload={"term": "专柜价", "enabled": True},
                )
                self.assertEqual(status, 200)
                self.assertTrue(res_on["enabled"])


if __name__ == "__main__":
    unittest.main()
