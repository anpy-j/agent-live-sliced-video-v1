"""Stage-B integration tests for pipeline_lite wiring across versions, DB, Jianying, server, and runner."""
from __future__ import annotations

import json
import os
import queue
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_video import db as db_mod
from agent_video.db import STAGE_DEFINITIONS, Store
from agent_video.jianying import (
    apply_draft_version_suffix,
    draft_version_suffix,
    next_available_title,
)
from agent_video.pipeline_lite.models import LiteRunResult
from agent_video.pipeline_versions import (
    DIRECT_PUBLISH_DEFAULT_TARGET,
    DIRECT_PUBLISH_DEFAULT_TARGET_STR,
    DIRECT_PUBLISH_STAGES,
    DRAFT_CLEAN_STAGES,
    PRO_CUT_DEFAULT_TARGET_STR,
    normalize_version,
    stages_for,
)
from agent_video.runner import JobRunner, _run_pipeline_child
from agent_video.server import Application


def test_pipeline_versions_lite_normalization_and_stages() -> None:
    assert normalize_version("draft_clean") == "draft_clean"
    assert normalize_version("draft-clean") == "draft_clean"
    assert normalize_version("direct_publish") == "direct_publish"
    assert normalize_version("direct-publish") == "direct_publish"
    assert stages_for("draft_clean", STAGE_DEFINITIONS) == DRAFT_CLEAN_STAGES
    assert stages_for("direct_publish", STAGE_DEFINITIONS) == DIRECT_PUBLISH_STAGES
    assert DIRECT_PUBLISH_DEFAULT_TARGET == (95.0, 130.0)
    assert DIRECT_PUBLISH_DEFAULT_TARGET_STR == "95-130"
    assert PRO_CUT_DEFAULT_TARGET_STR == "55-120"
    with pytest.raises(ValueError):
        normalize_version("unknown_lite_mode")


def test_db_lean_stage_ids_prevent_archive_and_scale_progress(tmp_path: Path) -> None:
    for sid in ("clean", "draft", "story", "vision", "gate", "deliver"):
        assert sid in db_mod._LEAN_STAGE_IDS

    db_path = tmp_path / "jobs.db"
    store = Store(db_path)
    j1_id = store.create_job(
        title="底稿测试",
        source_path=str(tmp_path / "a.mp4"),
        workspace=str(tmp_path / "ws1"),
        pipeline_version="draft_clean",
    )
    j2_id = store.create_job(
        title="直发测试",
        source_path=str(tmp_path / "b.mp4"),
        workspace=str(tmp_path / "ws2"),
        pipeline_version="direct_publish",
    )
    j1 = store.get_job(j1_id)
    j2 = store.get_job(j2_id)
    assert [s["stage_id"] for s in j1["stages"]] == ["asr", "clean", "draft"]
    assert [s["stage_id"] for s in j2["stages"]] == ["asr", "story", "vision", "gate", "deliver"]

    store.stage_done(j1_id, "clean", "去杂完成")
    assert store.get_job(j1_id)["progress"] == 67
    store.stage_done(j2_id, "deliver", "交付完成")
    assert store.get_job(j2_id)["progress"] == 100

    # Re-opening Store must NOT archive jobs.db containing lite stage IDs
    reopened = Store(db_path)
    assert not list(tmp_path.glob("jobs.legacy-*.db"))
    assert reopened.get_job(j1_id) is not None
    assert reopened.get_job(j2_id) is not None
    reopened.prepare_stage_rerun(j2_id, "vision")
    assert reopened.get_job(j2_id)["run_stage"] == "vision"


def test_jianying_lite_suffixes_and_titles(tmp_path: Path) -> None:
    assert draft_version_suffix("draft_clean") == "去杂底稿"
    assert draft_version_suffix("draft-clean") == "去杂底稿"
    assert draft_version_suffix("direct_publish") == "AI直发"
    assert draft_version_suffix("direct-publish") == "AI直发"

    t_draft = next_available_title("拉达千金", [], None, pipeline_version="draft_clean")
    t_pub = next_available_title("拉达千金", [], None, pipeline_version="direct_publish")
    assert t_draft.startswith("拉达千金") and t_draft.endswith("-去杂底稿")
    assert t_pub.startswith("拉达千金") and t_pub.endswith("-AI直发")

    # Existing title increments cleanly; switching version strips old suffix
    assert next_available_title("拉达千金", [t_pub], None, pipeline_version="direct_publish") == f"{t_pub}-1"
    assert apply_draft_version_suffix("拉达千金-去杂底稿", "direct_publish") == "拉达千金-AI直发"
    assert apply_draft_version_suffix("拉达千金-AI直发-2", "draft_clean") == "拉达千金-去杂底稿"


def test_server_deliverable_info_open_folder_draft_and_job_clauses(tmp_path: Path) -> None:
    app = Application(tmp_path / "data")
    ws = tmp_path / "ws_pub"
    ws.mkdir(parents=True)
    draft_dir = tmp_path / "jy_drafts" / "拉达千金-AI直发"
    draft_dir.mkdir(parents=True)
    mp4_path = ws / "拉达千金-AI直发.mp4"
    mp4_path.write_bytes(b"fake-mp4")

    qc_data = {
        "status": "green",
        "passed": True,
        "score": 94,
        "blockers": [],
        "warnings": ["语速偏快"],
        "checks": {"duration": True},
    }
    lite_payload = {
        "mode": "direct_publish",
        "status": "green",
        "main_product": "拉达千金连衣裙",
        "duration_seconds": 78.5,
        "output_mp4": str(mp4_path),
        "draft_info": {"draft_dir": str(draft_dir), "draft_name": "拉达千金-AI直发"},
        "quality_gate": qc_data,
        "overlays": [{"start": 10.0, "end": 12.5, "reason": "静音垫镜"}],
        "metadata": {"corrections": [{"from": "拉达", "to": "拉达千金"}]},
        "total_clauses": 5,
        "selected_clauses": 2,
        "spans": [
            {
                "clauses": [
                    {"id": 1, "start": 0.0, "end": 4.2, "text": "原句一", "corrected_text": "校对句一", "role": "hook"},
                    {"id": 2, "start": 4.2, "end": 9.0, "text": "原句二", "role": "selling_point"},
                ]
            }
        ],
    }
    (ws / "lite_result.json").write_text(json.dumps(lite_payload, ensure_ascii=False), encoding="utf-8")
    (ws / "qc_gate.json").write_text(json.dumps(qc_data, ensure_ascii=False), encoding="utf-8")

    job_id = app.store.create_job(
        title="拉达千金-AI直发",
        source_path=str(tmp_path / "src.mp4"),
        workspace=str(ws),
        pipeline_version="direct_publish",
    )
    art_id = app.store.add_artifact(job_id, "deliver", "video", "直发成片 · 拉达千金-AI直发.mp4", mp4_path, "video/mp4")

    info = app.deliverable_info(app.store.get_job(job_id))
    assert info["exists"] is True
    assert info["jianying_draft_dir"] == str(draft_dir)
    assert info["jianying_draft_name"] == "拉达千金-AI直发"
    assert info["mp4_artifact_id"] == art_id
    assert info["broll_count"] == 1
    assert info["qc_gate"]["status"] == "green"
    assert info["qc_gate"]["score"] == 94

    clauses_resp = app.job_clauses(job_id)
    assert clauses_resp["ready"] is True
    assert clauses_resp["counts"]["selected"] == 2
    assert clauses_resp["counts"]["broll_count"] == 1
    assert clauses_resp["counts"]["corrections_count"] == 1
    assert clauses_resp["clauses"][0]["text"] == "校对句一"
    assert clauses_resp["qc_gate"]["score"] == 94

    opened_paths: list[str] = []
    if hasattr(os, "startfile"):
        with patch("agent_video.server.os.startfile", side_effect=lambda p: opened_paths.append(p)):
            res = app.open_deliverable_folder(job_id, target="draft")
    else:
        with patch("agent_video.server.subprocess.run", side_effect=lambda cmd, **_: opened_paths.append(cmd[1])):
            res = app.open_deliverable_folder(job_id, target="draft")
    assert res["opened"] is True
    assert res["target"] == "draft"
    assert opened_paths == [str(draft_dir)]


def test_runner_dispatch_and_succeed_for_draft_clean_and_direct_publish(tmp_path: Path) -> None:
    store = Store(tmp_path / "runner.db")
    runner = JobRunner(store, tmp_path / "work")
    export_dir = tmp_path / "exports"
    export_dir.mkdir()

    # 1. _run_pipeline_child dispatches to run_lite_pipeline for lite versions
    ws_child = tmp_path / "ws_child"
    ws_child.mkdir()
    fake_res = LiteRunResult(
        mode="draft_clean",
        status="draft_only",
        draft_info={"draft_dir": str(tmp_path / "d1"), "draft_name": "测试-去杂底稿"},
    )
    q: queue.Queue = queue.Queue()
    with patch("agent_video.pipeline_lite.run.run_lite_pipeline", return_value=fake_res) as mock_run:
        _run_pipeline_child(
            q,
            str(tmp_path / "src.mp4"),
            str(ws_child),
            (55.0, 120.0),
            output_stem="测试-去杂底稿",
            pipeline_version="draft_clean",
        )
    assert mock_run.called
    events = []
    while not q.empty():
        events.append(q.get_nowait())
    done_event = [e for e in events if e[0] == "success"][0]
    assert done_event[1]["pipeline_version"] == "draft_clean"

    # 2. draft_clean _succeed without MP4 finishes cleanly & skips export without error
    ws_dc = tmp_path / "ws_dc"
    ws_dc.mkdir()
    (ws_dc / "lite_result.json").write_text("{}", encoding="utf-8")
    j_dc_id = store.create_job(
        title="去杂测试", source_path=str(tmp_path / "s.mp4"),
        workspace=str(ws_dc), pipeline_version="draft_clean", export_dir=str(export_dir),
    )
    runner._succeed(
        j_dc_id, ws_dc,
        {"pipeline_version": "draft_clean", "status": "draft_only", "output_mp4": "", "draft_info": {"draft_name": "去杂测试"}},
        export_dir=str(export_dir), export_mode="merge", output_stem="去杂测试",
    )
    dc_done = store.get_job(j_dc_id)
    assert dc_done["status"] == "completed"
    assert dc_done["progress"] == 100
    assert dc_done["current_stage"] == "draft"

    # 3. direct_publish green light exports MP4 + SRT + TXT
    ws_green = tmp_path / "ws_green"
    ws_green.mkdir()
    mp4 = ws_green / "out.mp4"
    srt = ws_green / "out.srt"
    txt = ws_green / "out.txt"
    mp4.write_bytes(b"mp4-data")
    srt.write_text("1\n00:00:00,000 --> 00:00:02,000\n你好\n", encoding="utf-8")
    txt.write_text("你好\n", encoding="utf-8")
    (ws_green / "lite_result.json").write_text("{}", encoding="utf-8")
    (ws_green / "qc_gate.json").write_text(json.dumps({"status": "green", "score": 96}), encoding="utf-8")
    j_green_id = store.create_job(
        title="绿灯成片", source_path=str(tmp_path / "s.mp4"),
        workspace=str(ws_green), pipeline_version="direct_publish", export_dir=str(export_dir),
    )
    runner._succeed(
        j_green_id, ws_green,
        {
            "pipeline_version": "direct_publish",
            "status": "green",
            "output_mp4": str(mp4),
            "output_srt": str(srt),
            "output_txt": str(txt),
            "quality_gate": {"status": "green", "score": 96},
            "draft_info": {"draft_dir": str(tmp_path / "d_green"), "draft_name": "绿灯成片"},
        },
        export_dir=str(export_dir), export_mode="merge", output_stem="绿灯成片",
    )
    green_done = store.get_job(j_green_id)
    assert green_done["status"] == "completed"
    assert (export_dir / "绿灯成片.mp4").is_file()
    assert (export_dir / "绿灯成片.srt").is_file()
    assert (export_dir / "绿灯成片.txt").is_file()

    # 4. direct_publish yellow light (no MP4) still completes gracefully
    ws_yellow = tmp_path / "ws_yellow"
    ws_yellow.mkdir()
    (ws_yellow / "lite_result.json").write_text("{}", encoding="utf-8")
    (ws_yellow / "qc_gate.json").write_text(json.dumps({"status": "yellow", "score": 71}), encoding="utf-8")
    j_yellow_id = store.create_job(
        title="黄灯落稿", source_path=str(tmp_path / "s.mp4"),
        workspace=str(ws_yellow), pipeline_version="direct_publish", export_dir=str(export_dir),
    )
    runner._succeed(
        j_yellow_id, ws_yellow,
        {
            "pipeline_version": "direct_publish",
            "status": "yellow",
            "output_mp4": "",
            "quality_gate": {"status": "yellow", "score": 71, "blockers": ["字幕疑似错别字"]},
            "draft_info": {"draft_dir": str(tmp_path / "d_yellow"), "draft_name": "黄灯落稿"},
        },
        export_dir=str(export_dir), export_mode="merge", output_stem="黄灯落稿",
    )
    yellow_done = store.get_job(j_yellow_id)
    assert yellow_done["status"] == "completed"
    assert yellow_done["progress"] == 100
    deliver_stage = [s for s in yellow_done["stages"] if s["stage_id"] == "deliver"][0]
    assert "黄灯拦截" in deliver_stage["message"]

    # 5. direct_publish green light in segments-only mode (no merged MP4) exports segments folder cleanly
    #    and retargets dedup_segments Jianying draft paths to the final exported directory
    ws_seg = tmp_path / "ws_seg"
    seg_dir = ws_seg / "分段测试-AI直发-分段"
    seg_dir.mkdir(parents=True)
    seg1 = seg_dir / "01_开场钩子.mp4"
    seg2 = seg_dir / "02_面料细节.mp4"
    seg1.write_bytes(b"\x00\x00\x00\x18ftypmp42seg1")
    seg2.write_bytes(b"\x00\x00\x00\x18ftypmp42seg2")
    seg_srt = ws_seg / "分段测试-AI直发.srt"
    seg_txt = ws_seg / "分段测试-AI直发.txt"
    seg_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\n开场钩子\n", encoding="utf-8")
    seg_txt.write_text("开场钩子\n", encoding="utf-8")
    (ws_seg / "lite_result.json").write_text("{}", encoding="utf-8")
    (ws_seg / "qc_gate.json").write_text(json.dumps({"status": "green", "score": 95}), encoding="utf-8")

    # 预先写入直连去重分段的剪映草稿，验证 runner 导出后草稿引用自动重定向到 export_dir 下的真实最终文件
    from agent_video.pipeline_lite.draft_writer import write_jianying_draft_from_dedup_segments
    from agent_video.pipeline_lite.models import LiteClause, VideoSpan

    d_seg_info = write_jianying_draft_from_dedup_segments(
        [
            VideoSpan("A1", str(tmp_path / "s.mp4"), 0.0, 1.5, target_start=0.0, target_end=1.5, clauses=[LiteClause(0, 0.0, 1.5, "开场钩子", target_start=0.0, target_end=1.5)]),
            VideoSpan("A2", str(tmp_path / "s.mp4"), 2.0, 3.8, target_start=1.5, target_end=3.3, clauses=[LiteClause(1, 2.0, 3.8, "面料细节", target_start=1.5, target_end=3.3)]),
        ],
        [
            {"index": 1, "span_id": "A1", "filename": seg1.name, "path": str(seg1), "duration_seconds": 1.5},
            {"index": 2, "span_id": "A2", "filename": seg2.name, "path": str(seg2), "duration_seconds": 1.8},
        ],
        draft_name="分段测试-AI直发",
        draft_root=tmp_path / "d_seg_root",
        video_meta_map={
            str(seg1): {"width": 1080, "height": 1920, "fps": 30.0, "duration_us": 1_520_000},
            str(seg2): {"width": 1080, "height": 1920, "fps": 30.0, "duration_us": 1_840_000},
        },
    )

    j_seg_id = store.create_job(
        title="分段测试", source_path=str(tmp_path / "s.mp4"),
        workspace=str(ws_seg), pipeline_version="direct_publish", export_dir=str(export_dir),
    )
    runner._succeed(
        j_seg_id, ws_seg,
        {
            "pipeline_version": "direct_publish",
            "status": "succeeded",
            "output_mp4": None,
            "output_segments_dir": str(seg_dir),
            "output_segments": [
                {"index": 1, "filename": seg1.name, "path": str(seg1)},
                {"index": 2, "filename": seg2.name, "path": str(seg2)},
            ],
            "output_srt": str(seg_srt),
            "output_txt": str(seg_txt),
            "quality_gate": {"status": "green", "score": 95},
            "draft_info": d_seg_info,
            "metadata": {"render": {"export_mode": "segments"}},
        },
        export_dir=str(export_dir), export_mode="segments", output_stem="分段测试",
    )
    seg_done = store.get_job(j_seg_id)
    assert seg_done["status"] == "completed"
    seg_stage = [s for s in seg_done["stages"] if s["stage_id"] == "deliver"][0]
    assert "分段" in seg_stage["message"]
    assert seg_stage["result"]["output_segments_count"] == 2
    exported_seg_dir = export_dir / "分段测试-AI直发-分段"
    assert (exported_seg_dir / "01_开场钩子.mp4").is_file()
    assert (exported_seg_dir / "02_面料细节.mp4").is_file()
    assert (exported_seg_dir / "分段测试-AI直发.srt").is_file()
    assert (exported_seg_dir / "分段测试-AI直发.txt").is_file()
    retargeted_dc = json.loads((Path(d_seg_info["draft_dir"]) / "draft_content.json").read_text(encoding="utf-8"))
    retargeted_paths = [Path(v["path"]).resolve() for v in retargeted_dc["materials"]["videos"]]
    assert retargeted_paths == [
        (exported_seg_dir / "01_开场钩子.mp4").resolve(),
        (exported_seg_dir / "02_面料细节.mp4").resolve(),
    ]


def test_server_pipeline_lite_dedup_config_http_routes(tmp_path: Path) -> None:
    import threading
    import urllib.request
    from agent_video.server import Server

    app = Application(tmp_path / "app_root")
    server = Server(("127.0.0.1", 0), app)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"

    def call(method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            base + path,
            data=data,
            method=method,
            headers={
                "Content-Type": "application/json",
                "X-LiveCut-Desktop": os.environ.get("LIVECUT_DESKTOP_TOKEN", ""),
            },
        )
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        # 1. GET 默认配置与开源字体信息
        got = call("GET", "/api/pipeline-lite/dedup-config")
        assert got["config"]["export_mode"] == "segments"
        assert got["config"]["draft_use_dedup_segments"] is True
        assert got["config"]["burn_subtitles"] is False
        assert got["config"]["moving_signature"]["text"] == "袁艺灵穿搭精选"
        assert got["config"]["moving_signature"]["font_size"] == 20
        assert got["config"]["moving_signature"]["angle_deg"] == -15.0
        assert got["config"]["corner_stickers"]["enabled"] is True
        assert got["config"]["corner_stickers"]["peek_ratio"] == 0.07
        assert got["config"]["corner_stickers"]["opacity"] == 0.55
        assert got["font"]["family"] == "Noto Sans SC"
        assert got["font"]["available"] is True

        # 2. POST scan-folder 扫描测试目录
        media_dir = tmp_path / "pip_scan_dir"
        media_dir.mkdir()
        (media_dir / "bg1.png").write_bytes(b"png")
        (media_dir / "clip1.mp4").write_bytes(b"mp4")
        (media_dir / "sparkle.gif").write_bytes(b"gif")
        scan_pip = call("POST", "/api/pipeline-lite/dedup-config/scan-folder", {"folder": str(media_dir), "kind": "pip"})
        assert scan_pip["exists"] is True
        assert scan_pip["image_count"] == 1 and scan_pip["video_count"] == 1
        assert "bg1.png" in scan_pip["image_samples"]
        assert "clip1.mp4" in scan_pip["video_samples"]

        scan_st = call("POST", "/api/pipeline-lite/dedup-config/scan-folder", {"folder": str(media_dir), "kind": "stickers"})
        assert scan_st["sticker_count"] == 2  # bg1.png + sparkle.gif

        # 3. PUT 保存自定义配置并校验落盘到 data/pipeline_lite_dedup.json
        saved = call(
            "PUT",
            "/api/pipeline-lite/dedup-config",
            {
                "export_mode": "both",
                "burn_subtitles": False,
                "pip": {"enabled": True, "folder": str(media_dir), "image_opacity": 0.015, "video_opacity": 0.01},
                "moving_signature": {"enabled": True, "text": "专属品牌签名", "opacity": 0.12, "font_size": 36, "cycle_seconds": 28},
                "corner_stickers": {"enabled": True, "peek_ratio": 0.07},
            },
        )
        assert saved["saved"] is True
        assert saved["config"]["export_mode"] == "both"
        assert saved["config"]["moving_signature"]["text"] == "专属品牌签名"
        assert saved["config"]["corner_stickers"]["enabled"] is True
        assert (app.data_dir / "pipeline_lite_dedup.json").is_file()

        # 4. POST reset 恢复默认
        reset_res = call("POST", "/api/pipeline-lite/dedup-config/reset", {})
        assert reset_res["reset"] is True
        assert reset_res["config"]["export_mode"] == "segments"
        assert reset_res["config"]["draft_use_dedup_segments"] is True
        assert reset_res["config"]["moving_signature"]["text"] == "袁艺灵穿搭精选"
        assert reset_res["config"]["moving_signature"]["font_size"] == 20
        assert reset_res["config"]["moving_signature"]["angle_deg"] == -15.0
        assert reset_res["config"]["corner_stickers"]["enabled"] is True
    finally:
        server.shutdown()
        thread.join()
        server.server_close()

