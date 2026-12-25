import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from agent_video.jianying import (
    _discovery_cache,
    apply_draft_version_suffix,
    draft_title_base,
    draft_version_suffix,
    list_jianying_drafts,
    next_available_title,
    strip_draft_version_suffix,
)


class JianyingDraftsTest(unittest.TestCase):
    def setUp(self):
        _discovery_cache.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.draft = self.root / "米兰"
        self.draft.mkdir()
        (self.draft / "cover.png").write_bytes(b"png")
        (self.root / "root_meta_info.json").write_text(json.dumps({
            "all_draft_store": [{
                "draft_name": "米兰",
                "draft_fold_path": str(self.draft),
                "draft_cover": "cover.png",
                "tm_draft_modified": 1_700_000_000_000_000,
            }]
        }, ensure_ascii=False), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    @patch("agent_video.timeline.discover_virtual_timelines")
    def test_lists_drafts_and_recommends_longest_timeline(self, discover):
        discover.return_value = {"timelines": [
            {"timeline_id": "one", "name": "时间线01", "timeline_duration": 20, "path": "one"},
            {"timeline_id": "two", "name": "主时间线", "timeline_duration": 80, "path": "two"},
        ]}

        drafts = list_jianying_drafts(self.root)

        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["name"], "米兰")
        self.assertEqual(drafts[0]["timeline_count"], 2)
        self.assertEqual(drafts[0]["recommended_timeline"]["timeline_id"], "two")
        self.assertEqual(Path(drafts[0]["cover_path"]), self.draft / "cover.png")

    @patch("agent_video.timeline.discover_virtual_timelines")
    def test_repeated_listing_reuses_cached_discovery(self, discover):
        discover.return_value = {"timelines": [
            {"timeline_id": "one", "name": "时间线01", "timeline_duration": 20, "path": "one"},
        ]}

        list_jianying_drafts(self.root)
        list_jianying_drafts(self.root)

        self.assertEqual(discover.call_count, 1)

    @patch("agent_video.timeline.discover_virtual_timelines")
    def test_disk_cache_survives_memory_reset(self, discover):
        discover.return_value = {"timelines": [
            {"timeline_id": "one", "name": "时间线01", "timeline_duration": 20, "path": "one"},
        ]}
        cache_path = self.root / "cache" / "drafts.json"

        list_jianying_drafts(self.root, cache_path=cache_path)
        self.assertEqual(discover.call_count, 1)
        self.assertTrue(cache_path.is_file())

        _discovery_cache.clear()
        drafts = list_jianying_drafts(self.root, cache_path=cache_path)

        self.assertEqual(discover.call_count, 1)
        self.assertEqual(drafts[0]["timeline_count"], 1)

    @patch("agent_video.timeline.discover_virtual_timelines")
    def test_pre_desktop_fix_failure_cache_is_invalidated(self, discover):
        import hashlib
        draft_id = hashlib.sha256(str(self.draft.resolve()).casefold().encode("utf-8")).hexdigest()[:20]
        cache_path = self.root / "draft-cache.json"
        cache_path.write_text(json.dumps({draft_id: {
            "sig": "1700000000000000", "timelines": [], "error": "unrecognized arguments: -m"
        }}), encoding="utf-8")
        discover.return_value = {"timelines": [{"timeline_id": "one", "timeline_duration": 20}]}
        drafts = list_jianying_drafts(self.root, cache_path=cache_path)
        self.assertEqual(discover.call_count, 1)
        self.assertIsNotNone(drafts[0]["recommended_timeline"])
        self.assertNotIn("timeline_error", drafts[0])

    def test_unique_title_checks_jobs_and_exported_files(self):
        export_dir = self.root / "exports"
        export_dir.mkdir()
        (export_dir / "米兰1001-1").mkdir()

        title = next_available_title(
            "米兰", ["米兰1001"], export_dir, datetime(2026, 10, 1, 9, 0)
        )

        self.assertEqual(title, "米兰1001-2")

    def test_title_base_uses_draft_name_and_current_date(self):
        self.assertEqual(draft_title_base("米兰", datetime(2026, 10, 2)), "米兰1002")

    def test_version_suffix_helpers_append_dedup_and_replace(self):
        self.assertEqual(draft_version_suffix("v1"), "V1")
        self.assertEqual(draft_version_suffix("V1"), "V1")
        self.assertEqual(draft_version_suffix("pro_cut"), "爆款精剪")
        self.assertEqual(draft_version_suffix("pro-cut"), "爆款精剪")
        for version in (None, "", "v2", "v3", "clean_cut"):
            self.assertEqual(draft_version_suffix(version), "")

        # Standard appending
        self.assertEqual(
            apply_draft_version_suffix("【伊丽莎白】素材1222", "v1"),
            "【伊丽莎白】素材1222-V1",
        )
        self.assertEqual(
            apply_draft_version_suffix("【伊丽莎白】素材1222", "pro_cut"),
            "【伊丽莎白】素材1222-爆款精剪",
        )
        for version in ("v2", "v3", "clean_cut"):
            self.assertEqual(
                apply_draft_version_suffix("【伊丽莎白】素材1222", version),
                "【伊丽莎白】素材1222",
            )

        # Prevent duplicate suffix (with or without '-', with or without counter)
        self.assertEqual(apply_draft_version_suffix("【伊丽莎白】素材1222-V1", "v1"), "【伊丽莎白】素材1222-V1")
        self.assertEqual(apply_draft_version_suffix("【伊丽莎白】素材1222V1", "v1"), "【伊丽莎白】素材1222V1")
        self.assertEqual(apply_draft_version_suffix("【伊丽莎白】素材1222-v1", "v1"), "【伊丽莎白】素材1222-v1")
        self.assertEqual(apply_draft_version_suffix("【伊丽莎白】素材1222-V1-1", "v1"), "【伊丽莎白】素材1222-V1-1")
        self.assertEqual(apply_draft_version_suffix("【伊丽莎白】素材1222-爆款精剪", "pro_cut"), "【伊丽莎白】素材1222-爆款精剪")
        self.assertEqual(apply_draft_version_suffix("【伊丽莎白】素材1222爆款精剪", "pro_cut"), "【伊丽莎白】素材1222爆款精剪")
        self.assertEqual(apply_draft_version_suffix("【伊丽莎白】素材1222-爆款精剪-2", "pro_cut"), "【伊丽莎白】素材1222-爆款精剪-2")

        # Switching between V1 and pro_cut replaces suffix instead of stacking
        self.assertEqual(apply_draft_version_suffix("【伊丽莎白】素材1222-V1", "pro_cut"), "【伊丽莎白】素材1222-爆款精剪")
        self.assertEqual(apply_draft_version_suffix("【伊丽莎白】素材1222V1", "pro_cut"), "【伊丽莎白】素材1222-爆款精剪")
        self.assertEqual(apply_draft_version_suffix("【伊丽莎白】素材1222-V1-1", "pro_cut"), "【伊丽莎白】素材1222-爆款精剪")
        self.assertEqual(apply_draft_version_suffix("【伊丽莎白】素材1222-爆款精剪", "v1"), "【伊丽莎白】素材1222-V1")
        self.assertEqual(apply_draft_version_suffix("【伊丽莎白】素材1222爆款精剪", "v1"), "【伊丽莎白】素材1222-V1")
        self.assertEqual(apply_draft_version_suffix("【伊丽莎白】素材1222-爆款精剪-1", "v1"), "【伊丽莎白】素材1222-V1")
        self.assertEqual(
            apply_draft_version_suffix("【伊丽莎白】素材1222-V1", "v2", replace_unversioned=True),
            "【伊丽莎白】素材1222",
        )
        self.assertEqual(
            apply_draft_version_suffix("【伊丽莎白】素材1222-爆款精剪", "clean_cut", replace_unversioned=True),
            "【伊丽莎白】素材1222",
        )

        # Boundary cases
        self.assertEqual(apply_draft_version_suffix("V1", "v1"), "V1")
        self.assertEqual(apply_draft_version_suffix("爆款精剪", "pro_cut"), "爆款精剪")
        self.assertEqual(strip_draft_version_suffix("V1"), "V1")
        self.assertEqual(apply_draft_version_suffix("素材1222-V10", "v1"), "素材1222-V10-V1")
        self.assertEqual(apply_draft_version_suffix("素材1222-V2", "pro_cut"), "素材1222-V2-爆款精剪")
        long_result = apply_draft_version_suffix("甲" * 130, "pro_cut", max_length=120)
        self.assertLessEqual(len(long_result), 120)
        self.assertTrue(long_result.endswith("-爆款精剪"))

    def test_next_available_title_supports_version_suffix_and_increments_per_version(self):
        export_dir = self.root / "exports"
        export_dir.mkdir()
        now = datetime(2026, 12, 22, 10, 0)

        self.assertEqual(
            next_available_title("【伊丽莎白】素材", [], export_dir, now, pipeline_version="v1"),
            "【伊丽莎白】素材1222-V1",
        )
        self.assertEqual(
            next_available_title("【伊丽莎白】素材", [], export_dir, now, pipeline_version="pro_cut"),
            "【伊丽莎白】素材1222-爆款精剪",
        )
        self.assertEqual(
            next_available_title("【伊丽莎白】素材", [], export_dir, now, pipeline_version="v2"),
            "【伊丽莎白】素材1222",
        )

        # V1 existing title does not force pro_cut to increment, and vice versa
        (export_dir / "【伊丽莎白】素材1222-爆款精剪").mkdir()
        self.assertEqual(
            next_available_title(
                "【伊丽莎白】素材",
                ["【伊丽莎白】素材1222-V1"],
                export_dir,
                now,
                pipeline_version="v1",
            ),
            "【伊丽莎白】素材1222-V1-1",
        )
        self.assertEqual(
            next_available_title(
                "【伊丽莎白】素材",
                ["【伊丽莎白】素材1222-V1"],
                export_dir,
                now,
                pipeline_version="pro_cut",
            ),
            "【伊丽莎白】素材1222-爆款精剪-1",
        )
        (export_dir / "【伊丽莎白】素材1222-爆款精剪-1.mp4").write_bytes(b"mp4")
        self.assertEqual(
            next_available_title(
                "【伊丽莎白】素材",
                ["【伊丽莎白】素材1222-爆款精剪"],
                export_dir,
                now,
                pipeline_version="pro_cut",
            ),
            "【伊丽莎白】素材1222-爆款精剪-2",
        )


if __name__ == "__main__":
    unittest.main()
