# -*- coding: utf-8 -*-
"""pipeline_lite 核心单测（覆盖全部 9 个模块）。"""
from __future__ import annotations

import json
import math
import struct
import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from agent_video.pipeline_lite import (
    BRollOverlay,
    LiteClause,
    VERSION_DIRECT_PUBLISH,
    VERSION_DRAFT_CLEAN,
    VideoSpan,
    run_lite_pipeline,
)
from agent_video.pipeline_lite.acoustic import build_aligned_spans
from agent_video.pipeline_lite.audio_cache import (
    _reproject_clauses,
    canonical_audio_spans,
    compute_audio_key,
    load_or_transcribe,
    merge_lossless_slices,
)
from agent_video.pipeline_lite.draft_writer import write_jianying_draft
from agent_video.pipeline_lite.publish_gate import evaluate_publish_gate, run_deterministic_gate, to_simplified
from agent_video.pipeline_lite.render import export_srt_and_txt, render_direct_publish, write_ass_subtitles
from agent_video.pipeline_lite.semantic import (
    proofread_subtitles,
    run_semantic_clean,
    run_semantic_story,
)
from agent_video.pipeline_lite.vision_broll import (
    MAX_BROLL_SPEED,
    MIN_BROLL_SPEED,
    build_ab_collage,
    build_workbuddy_vision_command,
    build_workbuddy_vision_env,
    remap_overlays_for_healed_spans,
    select_stratified_broll_intervals,
    validate_and_build_overlays,
)
from agent_video.timeline import TimelineSegment, VirtualTimeline


def _make_wav(path: Path, duration_s: float, *, silent_ranges: list[tuple[float, float]] | None = None, sr: int = 16000) -> Path:
    n_samples = int(duration_s * sr)
    silent_ranges = silent_ranges or []
    samples = []
    for i in range(n_samples):
        t = i / sr
        is_silent = any(a <= t <= b for a, b in silent_ranges)
        val = 0 if is_silent else int(12000 * math.sin(2.0 * math.pi * 440.0 * t))
        samples.append(val)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack("<" + "h" * len(samples), *samples))
    return path


def _make_test_mp4(path: Path, duration_s: float = 3.0, *, color: str = "blue", size: str = "320x480") -> Path:
    # 使用 testsrc2 保证帧锐度充足（通过 vision_broll 模糊与纯色过滤）并带正弦音轨
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=25:duration={duration_s}",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration_s}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "48000", "-ac", "2",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, f"ffmpeg 生成测试 MP4 失败: {res.stderr}"
    return path


# 1. audio_cache
def test_audio_cache_lossless_cuts_and_legacy_readonly(tmp_path: Path):
    src_a = tmp_path / "src_a.mp4"
    src_b = tmp_path / "src_b.mp4"
    src_a.write_bytes(b"fake-video-a" * 100)
    src_b.write_bytes(b"fake-video-b" * 100)

    # 13 段原始时间线（含间隔分段，其中第 3、8 段将做无损切刀）
    orig_segs: list[TimelineSegment] = []
    t_cur = 0.0
    for i in range(13):
        src = str(src_a if i % 2 == 0 else src_b)
        s0 = float(i * 20)
        s1 = s0 + 10.0
        orig_segs.append(TimelineSegment(f"seg_{i+1}", t_cur, t_cur + 10.0, src, s0, s1, 1.0))
        t_cur += 10.0

    # 无损切两刀（13 -> 15 段），并加入 ±15ms 帧舍入误差，同时修改 timeline_id / title / draft_path
    cut_segs: list[TimelineSegment] = []
    for idx, seg in enumerate(orig_segs):
        if idx in (2, 7):
            mid_t = seg.timeline_start + 5.0
            mid_s = seg.source_start + 5.0
            cut_segs.append(TimelineSegment(f"{seg.segment_id}_L", seg.timeline_start, mid_t, seg.source_path, seg.source_start, mid_s - 0.015, seg.speed))
            cut_segs.append(TimelineSegment(f"{seg.segment_id}_R", mid_t, seg.timeline_end, seg.source_path, mid_s + 0.015, seg.source_end, seg.speed))
        else:
            cut_segs.append(seg)
    assert len(orig_segs) == 13 and len(cut_segs) == 15

    vt1 = VirtualTimeline(timeline_id="tl_old", title="草稿A", segments=orig_segs)
    vt2 = VirtualTimeline(timeline_id="tl_new_renamed", title="草稿B-新路径", segments=cut_segs)
    vt2.draft_path = str(tmp_path / "renamed_draft_dir")  # type: ignore[attr-defined]

    assert canonical_audio_spans(vt1) == canonical_audio_spans(vt2)
    key1 = compute_audio_key(vt1, backend="mock", model="tiny")
    key2 = compute_audio_key(vt2, backend="mock", model="tiny")
    assert key1 == key2

    # 只读导入历史 s1-cache.json：不删除原文件、重投影 segment_id、回填 s1_lite
    ws = tmp_path / "edits" / "run1"
    shared = tmp_path / "shared"
    ws.mkdir(parents=True)
    legacy_file = ws / "s1-cache.json"
    legacy_payload = {
        "input_key": "legacy-v1-key",
        "data": {
            "virtual_timeline": vt1.to_dict(),
            "clauses": [
                {"id": 0, "start": 21.0, "end": 24.0, "text": "前半刀口播", "segment_id": "seg_3"},
                {"id": 1, "start": 26.0, "end": 29.0, "text": "后半刀口播", "segment_id": "seg_3"},
            ],
            "words": [{"text": "测试", "start": 21.0, "end": 21.5}],
        },
    }
    legacy_file.write_text(json.dumps(legacy_payload, ensure_ascii=False), encoding="utf-8")

    clauses, words, meta = load_or_transcribe(vt2, ws, shared_dir=shared, backend="mock", model="tiny")
    assert meta["cache_source"] == "legacy_s1_readonly"
    assert legacy_file.is_file()  # 绝不删除原文件
    assert Path(meta["cache_path"]).is_file()  # 已回填 s1_lite
    assert clauses[0].segment_id == "seg_3_L"
    assert clauses[1].segment_id == "seg_3_R"
    assert len(words) == 1


# 2. semantic
def test_semantic_clean_order_integrity_and_story_proofread():
    clauses = [
        LiteClause(id=0, start=0.0, end=2.0, text="这件大衣面料特别垂顺", split_from=1),
        LiteClause(id=1, start=2.0, end=4.0, text="上身非常显瘦修饰肩线", split_from=1),
        LiteClause(id=2, start=4.0, end=6.0, text="今天直播间立减一百块", split_from=None),
        LiteClause(id=3, start=6.0, end=8.0, text="肩部做了销保工艺更利落", split_from=None),
    ]

    # 即使 LLM 返回乱序 ID 且只保留句组一半，draft_clean 必须 100% 保持原顺序并联动完整句
    def mock_clean_llm(prompt, schema):
        return {
            "main_product": "双面呢大衣",
            "decisions": [
                {"id": 3, "keep": True, "reason": "工艺卖点"},
                {"id": 0, "keep": True, "reason": "面料卖点"},
                {"id": 1, "keep": False, "reason": "略冗余"},
                {"id": 2, "keep": False, "reason": "交易报价"},
            ],
        }

    clean_res = run_semantic_clean(clauses, llm_fn=mock_clean_llm)
    kept_ids = [c.id for c in clean_res["kept_clauses"]]
    assert kept_ids == [0, 1, 3]  # 保持原时间线顺序且句组 S1 完整保护

    # direct_publish 叙事重排 + 错字校对
    def mock_story_llm(prompt, schema):
        return {
            "main_product": "双面呢大衣",
            "sections": [
                {"role": "hook", "ids": [3]},
                {"role": "selling_point", "ids": [0]},
            ],
            "ordered_ids": [3, 0],
        }

    story_res = run_semantic_story(clauses, llm_fn=mock_story_llm)
    selected = story_res["selected_clauses"]
    assert [c.id for c in selected] == [3, 0, 1]  # 句组 S1 自动补全且按 [3, 0, 1] 重排

    def mock_proofread_llm(prompt, schema):
        return {"corrections": [{"id": 3, "corrected": "肩部做了削薄工艺更利落"}]}

    applied = proofread_subtitles(selected, product_name="双面呢大衣", llm_fn=mock_proofread_llm)
    assert applied == {3: "肩部做了削薄工艺更利落"}
    assert selected[0].display_text == "肩部做了削薄工艺更利落"


# 3. acoustic
def test_acoustic_merge_snap_and_silence_valley(tmp_path: Path):
    # 在 2.85s-3.05s 制造静音谷，测试真实刀口向左微调入静音谷，且删尾不越界到被删子句
    wav = _make_wav(tmp_path / "voice.wav", 6.0, silent_ranges=[(2.85, 3.05), (4.60, 4.90)])
    src = str(wav)
    all_clauses = [
        LiteClause(id=0, start=0.20, end=1.20, text="首句", source_path=src, source_start=0.20, source_end=1.20),
        LiteClause(id=1, start=1.20, end=2.20, text="连贯第二句", source_path=src, source_start=1.20, source_end=2.20),
        LiteClause(id=2, start=2.20, end=2.80, text="被删废话", source_path=src, source_start=2.20, source_end=2.80),
        LiteClause(id=3, start=3.02, end=4.50, text="重切后段", source_path=src, source_start=3.02, source_end=4.50),
        LiteClause(id=4, start=4.90, end=5.80, text="被删尾句", source_path=src, source_start=4.90, source_end=5.80),
    ]
    selected = [all_clauses[0], all_clauses[1], all_clauses[3]]

    spans = build_aligned_spans(selected, all_clauses, align_audio=True, source_durations={src: 6.0})
    assert len(spans) == 2  # id=0,1 合并为 A1；id=3 为 A2
    assert spans[0].source_start == 0.0  # 首句距 0 <= 300ms 吸附到 0
    assert spans[1].source_start <= 3.05 and spans[1].source_start >= 2.80  # 吸进静音谷且不越过前邻句
    assert spans[1].source_end <= 4.90  # 删尾不越界到 id=4

    # 字幕目标时间严格单调无重叠
    all_mapped = [c for sp in spans for c in sp.clauses]
    for prev, curr in zip(all_mapped, all_mapped[1:]):
        assert prev.target_start is not None and prev.target_end is not None
        assert curr.target_start is not None and curr.target_end is not None
        assert prev.target_start <= prev.target_end <= curr.target_start


# 4. vision_broll
def test_vision_broll_collage_cmd_env_and_hard_guards(tmp_path: Path):
    img = Image.fromarray(np.random.randint(40, 210, (64, 64, 3), dtype=np.uint8))
    collage = build_ab_collage([("A1", [img, img, img])], [("B1", [img, img, img])], tmp_path / "ab.jpg")
    assert collage.is_file()
    with Image.open(collage) as im:
        assert im.height > 400 and im.width > 400

    cmd = build_workbuddy_vision_command(Path("/usr/bin/codebuddy"), model="hy4.1-flash", image_dir=tmp_path)
    assert "--tools" in cmd and cmd[cmd.index("--tools") + 1] == "Read"

    env = build_workbuddy_vision_env({"ACC_PRODUCT_CONFIG_PATH": "/bad/overlay.json", "PATH": "x"})
    assert "ACC_PRODUCT_CONFIG_PATH" not in env
    assert env["NO_COLOR"] == "1"

    spans = [
        VideoSpan("A1", "a.mp4", 0.0, 3.0, target_start=0.0, target_end=3.0),
        VideoSpan("A2", "a.mp4", 5.0, 8.0, target_start=3.0, target_end=6.0),
    ]
    b_cands = [
        {"id": "B1", "source_path": "b.mp4", "source_start": 0.0, "source_end": 3.2},
        {"id": "B2", "source_path": "b.mp4", "source_start": 4.0, "source_end": 7.0},
        {"id": "B3", "source_path": "b.mp4", "source_start": 8.0, "source_end": 11.0},
    ]
    vision_result = {
        "a_slots": [
            {"id": "A1", "quality": "bad", "reason": "背身遮挡"},
            {"id": "A2", "quality": "bad", "reason": "糊镜"},
        ],
        "b_candidates": [
            {"id": "B1", "wearing_main_garment": True, "same_product_same_color": True, "posture": "standing_full", "mouth_visibility": "none", "visual_tag": "全身显瘦"},
            {"id": "B2", "wearing_main_garment": True, "same_product_same_color": True, "posture": "standing_upper", "mouth_visibility": "clear", "visual_tag": "正脸口播"},
            {"id": "B3", "wearing_main_garment": True, "same_product_same_color": False, "posture": "standing_full", "mouth_visibility": "none", "visual_tag": "串品"},
        ],
        "assignments": [
            {"a_id": "A1", "b_id": "B1", "reason": "合规空镜"},
            {"a_id": "A2", "b_id": "B1", "reason": "试图复用同一B1"},
        ],
    }
    overlays, warns = validate_and_build_overlays(vision_result, spans, b_cands)
    assert len(overlays) == 1  # B2 clear 拒绝、B3 串品拒绝、B1 禁止复用
    assert overlays[0].b_candidate_id == "B1"
    assert MIN_BROLL_SPEED <= overlays[0].speed <= MAX_BROLL_SPEED
    assert any("嘴部清晰可见" in w for w in warns)
    assert any("非同款同色" in w for w in warns)


# 5. publish_gate
def test_publish_gate_trad_simp_blocking_whitelist_and_traffic_light():
    bad_phrases = ["餘量不多了", "原价16000多", "完美复刻大牌", "最大有32码", "卖了500多条", "这批不翻单"]
    for idx, txt in enumerate(bad_phrases):
        det = run_deterministic_gate([LiteClause(id=idx, start=0, end=2, text=txt)])
        assert not det["passed"], f"应当拦截违规句: {txt}"

    safe_phrases = [
        "我身高1米6穿起来很显高",
        "我92臀围穿完全不显胯",
        "体重102斤上身特别轻盈",
        "质感就是万元级别的成衣水准",
        "这件穿进专柜毫无压力",
    ]
    safe_clauses = [LiteClause(id=i, start=i * 2.0, end=(i + 1) * 2.0, text=t, target_start=i * 2.0, target_end=(i + 1) * 2.0) for i, t in enumerate(safe_phrases)]
    det_safe = run_deterministic_gate(safe_clauses)
    assert det_safe["passed"], f"白名单或身材描述被误杀: {det_safe['blockers']}"

    green = evaluate_publish_gate(
        safe_clauses,
        llm_fn=lambda p, s: {
            "score": 92, "hook_ok": True, "single_product_ok": True,
            "fluency_ok": True, "compliance_ok": True, "blockers": [], "warnings": [],
        },
    )
    assert green.status == "green" and green.passed and green.score >= 85

    yellow = evaluate_publish_gate(
        safe_clauses,
        llm_fn=lambda p, s: {
            "score": 78, "hook_ok": False, "single_product_ok": True,
            "fluency_ok": True, "compliance_ok": True, "blockers": [], "warnings": ["开头稍弱"],
        },
    )
    assert yellow.status == "yellow" and not yellow.passed


# 6. draft_writer
def test_draft_writer_multisource_speed_broll_and_dedup_meta(tmp_path: Path):
    mp4_1 = tmp_path / "cam1.mp4"
    mp4_2 = tmp_path / "cam2.mp4"
    mp4_1.write_bytes(b"1" * 1024)
    mp4_2.write_bytes(b"2" * 2048)

    c1 = LiteClause(id=0, start=0.0, end=2.0, text="第一句字幕", target_start=0.0, target_end=2.0)
    c2 = LiteClause(id=1, start=2.0, end=4.0, text="第二句字幕", target_start=2.0, target_end=4.0)
    spans = [
        VideoSpan("A1", str(mp4_1), 0.0, 2.4, speed=1.2, target_start=0.0, target_end=2.0, clauses=[c1]),
        VideoSpan("A2", str(mp4_2), 1.0, 3.0, speed=1.0, target_start=2.0, target_end=4.0, clauses=[c2]),
    ]
    overlays = [
        BRollOverlay("BR1", target_start=2.0, target_end=3.5, source_path=str(mp4_1), source_start=4.0, source_end=5.5, speed=1.0),
    ]
    meta_map = {
        str(mp4_1): {"width": 1080, "height": 1920, "fps": 30.0, "duration_us": 10_000_000},
        str(mp4_2): {"width": 1080, "height": 1920, "fps": 30.0, "duration_us": 10_000_000},
    }
    info = write_jianying_draft(spans, overlays=overlays, draft_name="测试三轨草稿", draft_root=tmp_path / "drafts", video_meta_map=meta_map)
    draft_dir = Path(info["draft_dir"])
    assert not (draft_dir / "crypto_key_store.dat").exists()

    content = json.loads((draft_dir / "draft_content.json").read_text(encoding="utf-8"))
    meta = json.loads((draft_dir / "draft_meta_info.json").read_text(encoding="utf-8"))

    assert len(content["tracks"]) == 3
    main_seg0 = content["tracks"][0]["segments"][0]
    assert main_seg0["source_timerange"]["duration"] == round(main_seg0["target_timerange"]["duration"] * main_seg0["speed"])

    broll_seg0 = content["tracks"][1]["segments"][0]
    assert broll_seg0["volume"] == 0.0 and broll_seg0["render_index"] == 1

    text_seg0 = content["tracks"][2]["segments"][0]
    assert text_seg0["render_index"] == 14000 and text_seg0["track_render_index"] == 2

    # draft_meta_info.json 按物理源文件去重（cam1 被主轨和 B-Roll 共用，只登记 1 次）
    assert len(meta["draft_materials"][0]["value"]) == 2


# 7. render & run
def test_render_and_run_lite_pipeline_modes(tmp_path: Path):
    mp4 = _make_test_mp4(tmp_path / "sample.mp4", duration_s=3.0)
    bgm = _make_wav(tmp_path / "bgm.wav", duration_s=1.5)

    # 7a. 直接验证一步式渲染（双轨 B-Roll + ASS 字幕 + loudnorm + sidechaincompress）
    c0 = LiteClause(id=0, start=0.0, end=1.2, text="版型非常显瘦", source_path=str(mp4), source_start=0.0, source_end=1.2, target_start=0.0, target_end=1.2)
    c1 = LiteClause(id=1, start=1.2, end=2.4, text="面料垂感一流", source_path=str(mp4), source_start=1.2, source_end=2.4, target_start=1.2, target_end=2.4)
    spans = [VideoSpan("A1", str(mp4), 0.0, 2.4, speed=1.0, target_start=0.0, target_end=2.4, clauses=[c0, c1])]
    overlays = [BRollOverlay("BR1", target_start=0.8, target_end=1.8, source_path=str(mp4), source_start=1.5, source_end=2.5, speed=1.0)]

    rmeta = render_direct_publish(
        spans, tmp_path / "direct.mp4", overlays=overlays, bgm_path=bgm, export_mode="merged", preset="ultrafast"
    )
    out_mp4 = Path(rmeta["output_mp4"])
    assert out_mp4.is_file() and out_mp4.stat().st_size > 5000
    assert Path(rmeta["output_srt"]).is_file() and Path(rmeta["output_txt"]).is_file()
    assert rmeta["overlay_count"] == 1 and rmeta["bgm_used"] == str(bgm.resolve())

    # 7b. run_lite_pipeline 端到端：draft_clean / direct_publish 绿灯 / direct_publish 黄灯
    def mock_asr(wav_path: str, workdir: str):
        sentences = [
            {"start": 0.0, "end": 1.0, "text": "这件外套很显瘦。"},
            {"start": 1.1, "end": 2.8, "text": "纯闲聊未选空镜。"},
        ]
        words = [
            {"s": 0.0, "e": 1.0, "w": "这件外套很显瘦。"},
            {"s": 1.1, "e": 2.8, "w": "纯闲聊未选空镜。"},
        ]
        return sentences, words

    def make_llm(gate_score: int):
        def _llm(prompt: str, schema: dict):
            props = schema.get("properties", {})
            if "decisions" in props:
                return {"main_product": "呢子外套", "decisions": [{"id": 0, "keep": True, "reason": "卖点"}, {"id": 1, "keep": False, "reason": "废话"}]}
            if "ordered_ids" in props:
                return {"main_product": "呢子外套", "sections": [{"role": "hook", "ids": [0]}], "ordered_ids": [0]}
            if "corrections" in props:
                return {"corrections": []}
            return {
                "score": gate_score, "hook_ok": gate_score >= 85, "single_product_ok": True,
                "fluency_ok": True, "compliance_ok": True, "blockers": [], "warnings": [],
            }
        return _llm

    def mock_vision(collage_path, prompt, a_meta, b_meta):
        return {
            "a_slots": [{"id": a_meta[0]["id"], "quality": "bad", "reason": "测试替换"}],
            "b_candidates": [{"id": b_meta[0]["id"], "wearing_main_garment": True, "same_product_same_color": True, "posture": "standing_full", "mouth_visibility": "none", "visual_tag": "细节"}],
            "assignments": [{"a_id": a_meta[0]["id"], "b_id": b_meta[0]["id"], "reason": "测试"}],
        }

    shared = tmp_path / "shared_cache"
    draft_root = tmp_path / "jy_drafts"

    res_clean = run_lite_pipeline(
        mp4, tmp_path / "ws_clean", mode=VERSION_DRAFT_CLEAN, draft_root=draft_root,
        shared_dir=shared, asr_fn=mock_asr, llm_fn=make_llm(90), align_audio=False,
    )
    assert res_clean.status == "succeeded" and res_clean.output_mp4 is None
    assert res_clean.draft_info and Path(res_clean.draft_info["draft_dir"]).is_dir()

    res_green = run_lite_pipeline(
        mp4, tmp_path / "ws_green", mode=VERSION_DIRECT_PUBLISH, draft_root=draft_root,
        shared_dir=shared, asr_fn=mock_asr, llm_fn=make_llm(92), vision_fn=mock_vision,
        bgm_path=bgm, align_audio=False,
    )
    assert res_green.status == "succeeded" and res_green.quality_gate and res_green.quality_gate.passed
    assert res_green.output_mp4 is None
    assert res_green.output_segments_dir and Path(res_green.output_segments_dir).is_dir()
    assert len(res_green.output_segments) == 1 and Path(res_green.output_segments[0]["path"]).is_file()
    assert res_green.cache_source == "s1_lite"
    assert len(res_green.overlays) == 1

    res_yellow = run_lite_pipeline(
        mp4, tmp_path / "ws_yellow", mode=VERSION_DIRECT_PUBLISH, draft_root=draft_root,
        shared_dir=shared, asr_fn=mock_asr, llm_fn=make_llm(72), vision_fn=mock_vision,
        align_audio=False,
    )
    assert res_yellow.status == "yellow_blocked" and res_yellow.output_mp4 is None
    assert res_yellow.draft_info and Path(res_yellow.draft_info["draft_dir"]).is_dir()
    assert res_yellow.qc_report_path and Path(res_yellow.qc_report_path).is_file()


# 8. 无损切刀跨界子句不截断 + 异常语速硬拦截
def test_lossless_cut_boundary_no_truncation_and_abnormal_speech_gate(tmp_path: Path):
    src = str(tmp_path / "live.mp4")
    # 复现《塞纳回忆》seg4/seg5 无损切刀（source 仅差 13ms）
    vt = VirtualTimeline(
        timeline_id="saina_cut",
        title="塞纳回忆",
        segments=[
            TimelineSegment("片段4", 293.633, 296.367, src, 14054.533, 14057.813, 1.2),
            TimelineSegment("片段5", 296.367, 375.433, src, 14057.800, 14152.680, 1.2),
        ],
    )
    raw_clauses = [
        {"id": 0, "start": 294.0, "end": 295.7, "text": "你看这个手的感觉"},
        {"id": 1, "start": 296.18, "end": 299.45, "text": "整个这一件蕾丝衫上身能把你整个人穿得巨显瘦"},
        {"id": 2, "start": 299.80, "end": 303.70, "text": "它的整个插肩设计就会显你整个人的背很薄"},
    ]
    projected = _reproject_clauses(raw_clauses, vt)
    c1 = projected[1]
    assert (c1.source_end - c1.source_start) > 3.5, f"跨无损切刀子句不应被截断: {c1.source_start}-{c1.source_end}"
    assert len(c1.timeline_slices) == 1

    spans = build_aligned_spans(projected, projected, align_audio=False)
    assert len(spans) == 1  # 3 条物理连续子句合并为同一逻辑 span
    mapped_c1 = spans[0].clauses[1]
    assert mapped_c1.target_start is not None and mapped_c1.target_end is not None
    assert (mapped_c1.target_end - mapped_c1.target_start) > 2.8

    # 确定性层异常语速硬拦截：有效汉字 >= 8 且时长 < 0.45s 直接判 blocker
    truncated = LiteClause(
        id=127,
        start=296.18,
        end=296.368,
        text="整个这一件蕾丝衫上身能把你整个人穿得巨显瘦",
        target_start=52.858,
        target_end=53.046,
    )
    det = run_deterministic_gate([truncated])
    assert not det["passed"]
    assert 127 in det["blocker_clause_ids"]
    assert any("异常语速" in b for b in det["blockers"])


# 9. 全链路字幕统一简体化
def test_full_chain_simplified_chinese_normalization(tmp_path: Path):
    assert to_simplified("一個女人你把自己穿得漂亮，顯白又顯貴") == "一个女人你把自己穿得漂亮，显白又显贵"
    assert to_simplified("我現在兩邊這樣拿著，著名設計師都喜歡") == "我现在两边这样拿着，著名设计师都喜欢"
    assert to_simplified("我就把這件戴著去拍照，淡米色調的長裙") == "我就把这件戴着去拍照，淡米色调的长裙"

    c1 = LiteClause(
        id=10,
        start=0.0,
        end=2.0,
        text="一個女人把自己穿得顯貴來的重要",
        target_start=0.0,
        target_end=2.0,
    )
    c2 = LiteClause(
        id=11,
        start=2.0,
        end=4.0,
        text="我現在兩邊這樣拿著",
        target_start=2.0,
        target_end=4.0,
    )
    applied = proofread_subtitles(
        [c1, c2],
        product_name="羊毛短袖",
        llm_fn=lambda p, s: {"corrections": [{"id": 10, "corrected": "一個女人把自己穿得顯貴來得重要"}]},
    )
    assert applied == {10: "一个女人把自己穿得显贵来得重要"}
    assert c1.display_text == "一个女人把自己穿得显贵来得重要"
    assert c2.display_text == "我现在两边这样拿着"

    mp4 = tmp_path / "src.mp4"
    mp4.write_bytes(b"0" * 1024)
    spans = [VideoSpan("A1", str(mp4), 0.0, 4.0, speed=1.0, target_start=0.0, target_end=4.0, clauses=[c1, c2])]
    srt_p, txt_p = export_srt_and_txt(spans, tmp_path, "simp_out")
    ass_p = write_ass_subtitles(spans, tmp_path / "simp_out.ass", width=1080, height=1920)
    for out_file in (srt_p, txt_p, ass_p):
        content = out_file.read_text(encoding="utf-8-sig")
        for trad in ("個", "顯", "貴", "現", "兩", "邊", "樣", "著"):
            assert trad not in content

    draft_info = write_jianying_draft(
        spans,
        draft_name="简体检查草稿",
        draft_root=tmp_path / "drafts",
        video_meta_map={str(mp4): {"width": 1080, "height": 1920, "fps": 21.999, "duration_us": 10_000_000}},
    )
    dc = json.loads((Path(draft_info["draft_dir"]) / "draft_content.json").read_text(encoding="utf-8"))
    # 验证第 6 项：VFR fps < 25 自动规范为 30.0
    assert dc["fps"] == 30.0
    texts_dump = json.dumps(dc["materials"]["texts"], ensure_ascii=False)
    for trad in ("個", "顯", "貴", "現", "兩", "邊", "樣", "著"):
        assert trad not in texts_dump


# 10. 全时间线均匀分层采样 B-Roll + >15s 单调静态纯口播空镜 + 双铁律硬拒
def test_stratified_broll_sampling_and_long_static_showcase_slot():
    # 构造覆盖 0s..3200s（53 分钟）的 160 条未选片段
    all_clauses = [
        LiteClause(
            id=i,
            start=i * 20.0,
            end=i * 20.0 + 5.0,
            text=f"未选展示片段{i}",
            source_path="live.mp4",
            source_start=i * 20.0,
            source_end=i * 20.0 + 5.0,
        )
        for i in range(160)
    ]
    selected_spans = [
        VideoSpan("A1", "live.mp4", 1000.0, 1020.0, timeline_start=1000.0, timeline_end=1020.0, target_start=0.0, target_end=20.0, clauses=[]),
    ]
    buckets = select_stratified_broll_intervals(all_clauses, selected_spans, num_buckets=16)
    assert len(buckets) == 16
    assert all(len(b) > 0 for b in buckets)
    # 覆盖全时间线：第 1 个桶在前 250s，最后 1 个桶在 2900s 之后（绝不全挤在开头前 77 秒）
    assert buckets[0][0][3] < 250.0
    assert buckets[-1][0][3] > 2900.0

    # 验证单调静态纯口播 >15s 且讲版型/面料/上身效果时允许安排安全空镜，同时保持 clear/串品硬拒
    long_clause = LiteClause(id=99, start=0.0, end=20.0, text="这件蕾丝面料密度极高，上身版型巨显瘦", target_start=0.0, target_end=20.0)
    a_spans = [
        VideoSpan("A1", "live.mp4", 100.0, 120.0, target_start=0.0, target_end=20.0, clauses=[long_clause]),
    ]
    b_cands = [
        {"id": "B1", "source_path": "live.mp4", "source_start": 500.0, "source_end": 505.5},
        {"id": "B2", "source_path": "live.mp4", "source_start": 800.0, "source_end": 805.0},
    ]
    vr = {
        "a_slots": [{"id": "A1", "quality": "good", "reason": "正常正脸口播"}],
        "b_candidates": [
            {"id": "B1", "wearing_main_garment": True, "same_product_same_color": True, "posture": "standing_upper", "mouth_visibility": "none", "visual_tag": "面料特写"},
            {"id": "B2", "wearing_main_garment": True, "same_product_same_color": True, "posture": "standing_upper", "mouth_visibility": "clear", "visual_tag": "正脸说话"},
        ],
        "assignments": [
            {"a_id": "A1", "b_id": "B1", "reason": "超15s静态口播插入面料特写"},
        ],
    }
    overlays, warns = validate_and_build_overlays(vr, a_spans, b_cands)
    assert len(overlays) == 1
    assert overlays[0].a_slot_id == "A1" and overlays[0].b_candidate_id == "B1"
    assert overlays[0].target_start > 0.0 and overlays[0].target_end <= 20.0
    assert any("嘴部清晰可见" in w for w in warns)


# 11. 上游合规预筛 + 去杂大分批 + 行业合法词不误杀
def test_upstream_compliance_prefilter_and_clean_batching():
    clauses = [
        LiteClause(id=0, start=0.0, end=2.0, text="这件小香风羊毛外套质感非常高奢"),
        LiteClause(id=1, start=2.0, end=4.0, text="出口级别面料搭配奥地利钻非常高亮"),
        LiteClause(id=2, start=4.0, end=6.0, text="你们可以看一下这是原版的克重"),
        LiteClause(id=3, start=6.0, end=8.0, text="你能分清哪个是原哪个是大货吗宝宝"),
        LiteClause(id=4, start=8.0, end=10.0, text="全部都是品牌定制蕾丝"),
        LiteClause(id=5, start=10.0, end=12.0, text="你这个你要慎拍"),
        LiteClause(id=6, start=12.0, end=14.0, text="我身高1米6臀围92穿起来巨显瘦"),
    ]
    # 行业通用合法词 + 身材描述必须全部通过确定性层
    det_ok = run_deterministic_gate([clauses[0], clauses[1], clauses[6]])
    assert det_ok["passed"], f"合法行业词被误杀: {det_ok['blockers']}"

    # 违规句必须在进入 story LLM 前被上游预筛剔除
    seen_prompts: list[str] = []

    def mock_story(prompt: str, schema: dict):
        seen_prompts.append(prompt)
        return {
            "main_product": "小香风羊毛外套",
            "sections": [{"role": "hook", "ids": [0, 1, 6]}],
            "ordered_ids": [0, 1, 2, 3, 4, 5, 6],  # 即使模型强行返回违规 id 也要被拦截
        }

    sres = run_semantic_story(clauses, llm_fn=mock_story)
    assert [c.id for c in sres["selected_clauses"]] == [0, 1, 6]
    clause_section = seen_prompts[0].split("子句清单：", 1)[1]
    assert "原版的克重" not in clause_section
    assert "品牌定制蕾丝" not in clause_section
    assert "慎拍" not in clause_section

    # 去杂大分批：520 条子句按 batch_size=240 分 3 批，保持严格顺序
    many = [
        LiteClause(id=i, start=i * 2.0, end=i * 2.0 + 1.8, text=f"核心版型卖点句{i}")
        for i in range(520)
    ]
    batch_calls = 0

    def mock_batch_clean(prompt: str, schema: dict):
        nonlocal batch_calls
        batch_calls += 1
        ids = [int(tok[1:-1]) for tok in prompt.split() if tok.startswith("[") and tok.endswith("]") and tok[1:-1].isdigit()]
        return {
            "main_product": "羊绒开衫",
            "decisions": [{"id": cid, "keep": cid % 2 == 0, "reason": "ok"} for cid in ids],
        }

    cres = run_semantic_clean(many, batch_size=240, llm_fn=mock_batch_clean)
    assert batch_calls == 3 and cres["batch_count"] == 3
    kept_ids = [c.id for c in cres["kept_clauses"]]
    assert kept_ids == [i for i in range(0, 520, 2)]


# 12. 1 轮自动自愈精修闭环：首轮黄灯 -> 剔除 blocker_clause_ids -> 复检转绿灯并出 MP4
def test_direct_publish_self_healing_loop_recovers_to_green(tmp_path: Path):
    mp4 = _make_test_mp4(tmp_path / "heal.mp4", duration_s=4.0)

    def mock_asr(wav_path: str, workdir: str):
        sentences = [
            {"start": 0.0, "end": 1.2, "text": "这件羊毛短袖显贵又显瘦。"},
            {"start": 1.2, "end": 2.2, "text": "是不是要用两米九要用两米九要用两米九。"},
            {"start": 2.2, "end": 3.6, "text": "日常搭牛仔裤非常高级耐看。"},
        ]
        words = [
            {"s": 0.0, "e": 1.2, "w": "这件羊毛短袖显贵又显瘦。"},
            {"s": 1.2, "e": 2.2, "w": "是不是要用两米九要用两米九要用两米九。"},
            {"s": 2.2, "e": 3.6, "w": "日常搭牛仔裤非常高级耐看。"},
        ]
        return sentences, words

    gate_calls = 0

    def heal_llm(prompt: str, schema: dict):
        nonlocal gate_calls
        props = schema.get("properties", {})
        if "ordered_ids" in props:
            return {
                "main_product": "羊毛短袖",
                "sections": [
                    {"role": "hook", "ids": [0]},
                    {"role": "selling_point", "ids": [1]},
                    {"role": "closing", "ids": [2]},
                ],
                "ordered_ids": [0, 1, 2],
            }
        if "corrections" in props:
            return {"corrections": []}
        gate_calls += 1
        if gate_calls == 1:
            return {
                "score": 74,
                "hook_ok": True,
                "single_product_ok": True,
                "fluency_ok": False,
                "compliance_ok": True,
                "blockers": ["[句1] 连续三遍车轱辘复读"],
                "blocker_clause_ids": [1],
                "warnings": [],
            }
        assert "[1]" not in prompt
        return {
            "score": 93,
            "hook_ok": True,
            "single_product_ok": True,
            "fluency_ok": True,
            "compliance_ok": True,
            "blockers": [],
            "blocker_clause_ids": [],
            "warnings": [],
        }

    res = run_lite_pipeline(
        mp4,
        tmp_path / "ws_heal",
        mode=VERSION_DIRECT_PUBLISH,
        draft_root=tmp_path / "drafts",
        shared_dir=tmp_path / "shared",
        asr_fn=mock_asr,
        llm_fn=heal_llm,
        skip_vision=True,
        align_audio=False,
        min_heal_duration=1.5,
    )
    assert gate_calls == 2
    assert res.status == "succeeded"
    assert res.quality_gate and res.quality_gate.status == "green" and res.quality_gate.score == 93
    assert res.metadata["self_heal"]["triggered"] is True
    assert res.metadata["self_heal"]["removed_clause_ids"] == [1]
    assert res.metadata["self_heal"]["healed_to_green"] is True
    assert res.output_mp4 is None
    assert res.output_segments_dir and Path(res.output_segments_dir).is_dir()
    assert res.output_segments and all(Path(s["path"]).is_file() for s in res.output_segments)
    final_ids = [c.id for sp in res.spans for c in sp.clauses]
    assert final_ids == [0, 2]
    assert (tmp_path / "ws_heal" / "dedup_snapshot.json").is_file()


# 13. 二期：B-Roll 选镜四重硬门禁 + 严格排序兜底 + 宁缺毋滥不强塞
def test_vision_broll_phase2_hard_gates_and_strict_fallback():
    spans = [
        VideoSpan("A1", "a.mp4", 0.0, 4.0, target_start=0.0, target_end=4.0),
        VideoSpan("A2", "a.mp4", 5.0, 9.0, target_start=4.0, target_end=8.0),
    ]
    b_cands = [
        {"id": f"B{i}", "source_path": "b.mp4", "source_start": i * 5.0, "source_end": i * 5.0 + 4.0}
        for i in range(1, 9)
    ]

    # 13a. 全部不合格（坐姿、聊天看手机、仅手持衣架、遮挡、未穿主品、串品、清晰张嘴）：宁缺毋滥，返回 0 垫镜
    vr_all_bad = {
        "a_slots": [{"id": "A1", "quality": "bad", "reason": "背身遮挡"}],
        "b_candidates": [
            {"id": "B1", "wearing_main_garment": True, "same_product_same_color": True, "posture": "sitting", "mouth_visibility": "none"},
            {"id": "B2", "wearing_main_garment": True, "same_product_same_color": True, "posture": "chatting_or_phone", "mouth_visibility": "side"},
            {"id": "B3", "wearing_main_garment": True, "same_product_same_color": True, "posture": "holding_only", "mouth_visibility": "none"},
            {"id": "B4", "wearing_main_garment": True, "same_product_same_color": True, "posture": "occluded", "mouth_visibility": "none"},
            {"id": "B5", "wearing_main_garment": False, "same_product_same_color": True, "posture": "standing_full", "mouth_visibility": "none"},
            {"id": "B6", "wearing_main_garment": True, "same_product_same_color": False, "posture": "standing_full", "mouth_visibility": "none"},
            {"id": "B7", "wearing_main_garment": True, "same_product_same_color": True, "posture": "standing_full", "mouth_visibility": "clear"},
            {"id": "B8", "wearing_main_garment": True, "same_product_same_color": True, "posture": "other", "mouth_visibility": "none"},
        ],
        "assignments": [{"a_id": "A1", "b_id": "B1", "reason": "模型试图强塞坐姿"}],
    }
    overlays_bad, warns_bad = validate_and_build_overlays(vr_all_bad, spans, b_cands)
    assert overlays_bad == []
    assert any("sitting" in w for w in warns_bad)
    assert any("chatting_or_phone" in w for w in warns_bad)
    assert any("holding_only" in w for w in warns_bad)
    assert any("未上身穿着主品" in w for w in warns_bad)
    assert any("宁缺毋滥" in w for w in warns_bad)

    # 13b. 兜底补配排序严格按 standing_full > standing_upper 且 mouth_visibility (none > side > partial)
    vr_rank = {
        "a_slots": [
            {"id": "A1", "quality": "bad", "reason": "糊镜"},
            {"id": "A2", "quality": "bad", "reason": "遮挡"},
        ],
        "b_candidates": [
            {"id": "B1", "wearing_main_garment": True, "same_product_same_color": True, "posture": "standing_upper", "mouth_visibility": "none"},
            {"id": "B2", "wearing_main_garment": True, "same_product_same_color": True, "posture": "standing_full", "mouth_visibility": "side"},
            {"id": "B3", "wearing_main_garment": True, "same_product_same_color": True, "posture": "standing_full", "mouth_visibility": "none"},
            {"id": "B4", "wearing_main_garment": True, "same_product_same_color": True, "posture": "sitting", "mouth_visibility": "none"},
        ],
        "assignments": [],
    }
    overlays_rank, _ = validate_and_build_overlays(vr_rank, spans, b_cands[:4])
    assert [ov.b_candidate_id for ov in overlays_rank] == ["B3", "B2"]  # standing_full+none 优先，其次 standing_full+side


# 14. 二期：去重配置持久化读写、重置与文件夹随机抽选（混合/纯图/纯视频/空目录/贴纸兜底）
def test_dedup_config_persistence_and_folder_selection(tmp_path: Path):
    import random
    from agent_video.pipeline_lite.dedup_config import (
        bundled_font_info,
        load_dedup_config,
        pick_corner_stickers,
        pick_pip_materials,
        reset_dedup_config,
        save_dedup_config,
        scan_dedup_folder,
    )

    cfg_path = tmp_path / "data" / "pipeline_lite_dedup.json"
    default_cfg = load_dedup_config(cfg_path)
    assert default_cfg["draft_use_dedup_segments"] is True
    assert default_cfg["burn_subtitles"] is False
    assert default_cfg["pip"]["enabled"] is True
    assert default_cfg["pip"]["image_opacity"] == 0.01
    assert default_cfg["pip"]["video_opacity"] == 0.01
    assert default_cfg["moving_signature"]["enabled"] is True
    assert default_cfg["moving_signature"]["text"] == "袁艺灵穿搭精选"
    assert default_cfg["moving_signature"]["opacity"] == 0.10
    assert default_cfg["moving_signature"]["font_size"] == 20
    assert default_cfg["moving_signature"]["angle_deg"] == -15.0
    assert default_cfg["moving_signature"]["cycle_seconds"] == 32.0
    assert default_cfg["corner_stickers"]["enabled"] is True
    assert default_cfg["corner_stickers"]["peek_ratio"] == 0.07
    assert default_cfg["corner_stickers"]["opacity"] == 0.55
    assert default_cfg["basic_dedup"]["bgm_volume"] == 0.14
    assert default_cfg["basic_dedup"]["strip_metadata"] is True

    font_meta = bundled_font_info()
    assert font_meta["available"] is True and font_meta["family"] == "Noto Sans SC"

    saved = save_dedup_config(
        cfg_path,
        {
            "draft_use_dedup_segments": False,
            "burn_subtitles": True,
            "pip": {"enabled": True, "folder": str(tmp_path / "mixed"), "image_opacity": 0.02},
            "moving_signature": {"text": "自定义签名", "opacity": 0.15, "font_size": 24, "angle_deg": -20, "cycle_seconds": 24},
            "corner_stickers": {"enabled": False, "peek_ratio": 0.08, "opacity": 0.6},
        },
    )
    assert cfg_path.is_file()
    reloaded = load_dedup_config(cfg_path)
    assert reloaded == saved
    assert reloaded["draft_use_dedup_segments"] is False
    assert reloaded["burn_subtitles"] is True
    assert reloaded["moving_signature"]["text"] == "自定义签名"
    assert reloaded["moving_signature"]["font_size"] == 24
    assert reloaded["moving_signature"]["angle_deg"] == -20.0
    assert reloaded["corner_stickers"]["enabled"] is False

    reset_cfg = reset_dedup_config(cfg_path)
    assert reset_cfg["draft_use_dedup_segments"] is True
    assert reset_cfg["burn_subtitles"] is False
    assert reset_cfg["moving_signature"]["text"] == "袁艺灵穿搭精选"
    assert reset_cfg["moving_signature"]["font_size"] == 20
    assert reset_cfg["moving_signature"]["angle_deg"] == -15.0
    assert reset_cfg["corner_stickers"]["enabled"] is True

    # 混合目录
    mixed = tmp_path / "mixed"
    mixed.mkdir()
    (mixed / "a.png").write_bytes(b"png")
    (mixed / "b.webp").write_bytes(b"webp")
    (mixed / "c.mp4").write_bytes(b"mp4")
    (mixed / "d.mov").write_bytes(b"mov")
    (mixed / "ignore.txt").write_text("x", encoding="utf-8")
    scan_mixed = scan_dedup_folder(mixed, kind="pip")
    assert scan_mixed["exists"] is True and scan_mixed["image_count"] == 2 and scan_mixed["video_count"] == 2
    pick_m = pick_pip_materials(mixed, rng=random.Random(42))
    assert pick_m["image"] is not None and pick_m["video"] is not None

    # 纯图目录（优雅降级）
    img_only = tmp_path / "img_only"
    img_only.mkdir()
    (img_only / "only.jpg").write_bytes(b"jpg")
    pick_i = pick_pip_materials(img_only, rng=random.Random(42))
    assert pick_i["image"] is not None and pick_i["video"] is None

    # 纯视频目录（优雅降级）
    vid_only = tmp_path / "vid_only"
    vid_only.mkdir()
    (vid_only / "only.mp4").write_bytes(b"mp4")
    pick_v = pick_pip_materials(vid_only, rng=random.Random(42))
    assert pick_v["image"] is None and pick_v["video"] is not None

    # 空目录与不存在目录（跳过不报错）
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    pick_e = pick_pip_materials(empty_dir)
    assert pick_e["image"] is None and pick_e["video"] is None and pick_e["skipped_reason"] == "no_supported_media"
    pick_missing = pick_pip_materials(tmp_path / "no_such_dir")
    assert pick_missing["skipped_reason"] == "folder_not_found"

    # 贴纸留空/空目录自动走程序化兜底
    assert pick_corner_stickers("")["source"] == "procedural"
    assert pick_corner_stickers(empty_dir)["source"] == "procedural"


# 15. 二期：真实 FFmpeg 单次一步渲染端到端实测（画中画旋转图+静音视频1%滤色 + 思源黑体10%四向移动签名 + 四角贴纸 + 关/开字幕 + 零微软雅黑）
def test_render_direct_publish_phase2_ffmpeg_e2e_and_no_yahei(tmp_path: Path):
    # 15a. 确认 pipeline_lite 下彻底无 Microsoft YaHei / PingFang SC 残留
    lite_dir = Path(__file__).resolve().parents[1] / "agent_video" / "pipeline_lite"
    for py_file in lite_dir.glob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        assert "Microsoft YaHei" not in content, f"发现禁止商业字体残留: {py_file}"
        assert "PingFang SC" not in content, f"发现禁止商业字体残留: {py_file}"

    # 15b. 构造竖屏测试视频 + 临时画中画文件夹（PNG + MP4）+ BGM
    src_mp4 = _make_test_mp4(tmp_path / "portrait_src.mp4", duration_s=3.5, size="360x640")
    bgm_wav = _make_wav(tmp_path / "bgm.wav", duration_s=1.5)
    pip_dir = tmp_path / "pip_assets"
    pip_dir.mkdir()
    pip_img = pip_dir / "texture.png"
    Image.fromarray(np.random.randint(60, 220, (320, 320, 3), dtype=np.uint8)).save(pip_img)
    _make_test_mp4(pip_dir / "overlay_loop.mp4", duration_s=1.2, size="240x320")

    c0 = LiteClause(id=0, start=0.0, end=1.5, text="袁艺灵穿搭精选高阶版型", source_path=str(src_mp4), source_start=0.0, source_end=1.5, target_start=0.0, target_end=1.5)
    c1 = LiteClause(id=1, start=1.5, end=3.0, text="真丝羊毛面料垂感一流", source_path=str(src_mp4), source_start=1.5, source_end=3.0, target_start=1.5, target_end=3.0)
    spans = [VideoSpan("A1", str(src_mp4), 0.0, 3.0, speed=1.0, target_start=0.0, target_end=3.0, clauses=[c0, c1])]

    dedup_cfg = {
        "burn_subtitles": False,
        "pip": {
            "enabled": True,
            "folder": str(pip_dir),
            "image_opacity": 0.01,
            "video_opacity": 0.01,
            "image_rotate_deg_per_sec": 10.0,
            "blend_mode": "screen",
        },
        "moving_signature": {
            "enabled": True,
            "text": "袁艺灵穿搭精选",
            "opacity": 0.10,
            "font_size": 34,
            "cycle_seconds": 32.0,
        },
        "corner_stickers": {
            "enabled": True,
            "folder": "",  # 验证零版权程序化柔光星光角标兜底
            "peek_ratio": 0.06,
            "opacity": 0.25,
            "random_rotate": True,
        },
        "basic_dedup": {
            "micro_zoom": True,
            "zoom_min": 1.02,
            "zoom_max": 1.05,
            "micro_color": True,
            "bgm_ducking": True,
            "bgm_volume": 0.14,
            "strip_metadata": True,
        },
    }

    rmeta = render_direct_publish(
        spans,
        tmp_path / "phase2_direct.mp4",
        bgm_path=bgm_wav,
        export_mode="merged",
        dedup_config=dedup_cfg,
        preset="ultrafast",
    )
    out_mp4 = Path(rmeta["output_mp4"])
    assert out_mp4.is_file() and out_mp4.stat().st_size > 8000
    assert rmeta["burn_subtitles"] is False and rmeta["ass_path"] is None
    assert Path(rmeta["output_srt"]).is_file() and Path(rmeta["output_txt"]).is_file()
    for layer in ("micro_zoom", "micro_color", "pip_image", "pip_video", "corner_stickers", "moving_signature", "bgm_ducking", "strip_metadata"):
        assert layer in rmeta["applied_dedup_layers"], f"缺少预期去重层: {layer}"

    # 校验思源黑体预渲染签名 PNG 真实包含非透明中文像素
    sig_png = Path(rmeta["signature_png"])
    assert sig_png.is_file()
    with Image.open(sig_png) as sim:
        alpha_arr = np.asarray(sim.convert("RGBA"))[:, :, 3]
        assert int((alpha_arr > 0).sum()) > 100
        assert int(alpha_arr.max()) <= 35  # 约 10% 透明度 (26)

    # ffprobe 校验成片时长与原 span 一致（3.0s）
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(out_mp4)],
        capture_output=True, text=True, check=True,
    )
    out_dur = float(probe.stdout.strip())
    assert abs(out_dur - 3.0) < 0.25, f"输出时长异常: {out_dur}"

    # 15c. 同步验证开启 burn_subtitles=True 时内置思源黑体 ASS 烧录无崩溃、无方框
    rmeta_sub = render_direct_publish(
        spans,
        tmp_path / "phase2_with_sub.mp4",
        export_mode="merged",
        dedup_config={**dedup_cfg, "burn_subtitles": True},
        preset="ultrafast",
    )
    assert Path(rmeta_sub["output_mp4"]).is_file()
    assert rmeta_sub["burn_subtitles"] is True and rmeta_sub["ass_path"] is not None
    ass_content = Path(rmeta_sub["ass_path"]).read_text(encoding="utf-8-sig")
    assert "Noto Sans SC" in ass_content and "Microsoft YaHei" not in ass_content


# 16. 真实 FFmpeg 分段渲染单测（默认仅分段 segments + B-Roll + 连续签名偏移 + both 模式）
def test_render_direct_publish_segments_mode_ffmpeg_e2e(tmp_path: Path):
    import numpy as np
    from PIL import Image
    from agent_video.pipeline_lite.render import build_four_way_signature_expr

    src_mp4 = _make_test_mp4(tmp_path / "seg_src.mp4", duration_s=4.5, size="360x640")
    bgm_wav = _make_wav(tmp_path / "seg_bgm.wav", duration_s=2.0)
    pip_dir = tmp_path / "seg_pip"
    pip_dir.mkdir()
    Image.fromarray(np.random.randint(80, 200, (240, 240, 3), dtype=np.uint8)).save(pip_dir / "bg.png")

    c0 = LiteClause(id=0, start=0.0, end=1.4, text="开场显瘦版型太绝了", source_path=str(src_mp4), source_start=0.0, source_end=1.4, target_start=0.0, target_end=1.4)
    c1 = LiteClause(id=1, start=2.0, end=3.6, text="真丝面料上身超舒适", source_path=str(src_mp4), source_start=2.0, source_end=3.6, target_start=1.4, target_end=3.0)
    spans = [
        VideoSpan("A1", str(src_mp4), 0.0, 1.4, speed=1.0, target_start=0.0, target_end=1.4, clauses=[c0]),
        VideoSpan("A2", str(src_mp4), 2.0, 3.6, speed=1.0, target_start=1.4, target_end=3.0, clauses=[c1]),
    ]
    overlays = [
        BRollOverlay("BR1", target_start=1.6, target_end=2.7, source_path=str(src_mp4), source_start=0.5, source_end=1.6, speed=1.0)
    ]

    # 16a. 验证四向移动签名时间偏移表达式连续性
    x0, y0 = build_four_way_signature_expr(360, 640, 120, 40, cycle_seconds=32.0, time_offset=0.0)
    x1, y1 = build_four_way_signature_expr(360, 640, 120, 40, cycle_seconds=32.0, time_offset=1.4)
    assert "(t+1.4000)" in x1 and "(t+1.4000)" in y1 and "(t+" not in x0

    # 16b. 默认 export_mode="segments"：仅输出编号分段 MP4 到 <片名>-AI直发-分段/，不生成完整合并版
    merged_placeholder = tmp_path / "样片-AI直发.mp4"
    rmeta = render_direct_publish(
        spans,
        merged_placeholder,
        overlays=overlays,
        bgm_path=bgm_wav,
        dedup_config={"pip": {"enabled": True, "folder": str(pip_dir)}},
        preset="ultrafast",
    )
    assert rmeta["export_mode"] == "segments"
    assert rmeta["output_mp4"] is None
    assert not merged_placeholder.exists()
    assert rmeta["burn_subtitles"] is False and rmeta["ass_path"] is None
    seg_dir = Path(rmeta["output_segments_dir"])
    assert seg_dir.is_dir() and seg_dir.name == "样片-AI直发-分段"
    segs = rmeta["output_segments"]
    assert len(segs) == 2
    assert segs[0]["filename"].startswith("01_") and segs[1]["filename"].startswith("02_")
    assert segs[0]["time_offset"] == 0.0 and abs(segs[1]["time_offset"] - 1.4) < 1e-3
    assert segs[0]["has_broll"] is False and segs[1]["has_broll"] is True and segs[1]["overlay_count"] == 1
    assert "moving_signature" in rmeta["applied_dedup_layers"]
    assert "pip_image" in rmeta["applied_dedup_layers"]

    # ffprobe 逐段验证可播放性、音视频流与准确时长
    for seg, expected_dur in zip(segs, (1.4, 1.6)):
        p = Path(seg["path"])
        assert p.is_file() and p.stat().st_size > 4000
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries", "stream=codec_type:format=duration",
                "-of", "json", str(p),
            ],
            capture_output=True, text=True, check=True,
        )
        pdata = json.loads(probe.stdout)
        codecs = {s.get("codec_type") for s in pdata.get("streams") or []}
        assert {"video", "audio"}.issubset(codecs)
        dur = float(pdata["format"]["duration"])
        assert abs(dur - expected_dur) < 0.25, f"{p.name} 时长异常: {dur} vs {expected_dur}"

    # 16c. export_mode="both"：同时输出完整合并版与分段目录
    both_out = tmp_path / "双出样片-AI直发.mp4"
    rmeta_both = render_direct_publish(
        spans,
        both_out,
        overlays=overlays,
        export_mode="both",
        preset="ultrafast",
    )
    assert rmeta_both["export_mode"] == "both"
    assert rmeta_both["output_mp4"] == str(both_out.resolve()) and both_out.is_file()
    assert Path(rmeta_both["output_segments_dir"]).is_dir() and len(rmeta_both["output_segments"]) == 2


# 17. Phase 2.1：低语音空隙加权 + 高清 3 联帧二审自动替补 + 宁缺毋滥放弃垫镜
def test_vision_broll_phase21_hd_verify_swap_drop_and_low_speech_weighting(tmp_path: Path):
    from PIL import Image
    from agent_video.pipeline_lite.vision_broll import (
        build_broll_hd_strip,
        remap_overlays_for_healed_spans,
        select_stratified_broll_intervals,
        validate_and_build_overlays,
        verify_and_refine_overlays,
    )

    # 17a. 低语音占比 / 无口播走秀空隙在同桶内优先级高于密集高速口播
    all_clauses = [
        LiteClause(id=0, start=0.0, end=4.0, text="主推开场亮点介绍", source_path="v.mp4", source_start=0.0, source_end=4.0),
        # [4.0, 9.0] 为 5s 无口播走秀空隙
        LiteClause(id=1, start=9.0, end=14.0, text="这里是一段非常密集快速不停歇讲解细节的纯口播测试句子字数非常多", source_path="v.mp4", source_start=9.0, source_end=14.0),
    ]
    sel_spans = [
        VideoSpan("A1", "v.mp4", 0.0, 4.0, timeline_start=0.0, timeline_end=4.0, target_start=0.0, target_end=4.0, clauses=[all_clauses[0]])
    ]
    buckets = select_stratified_broll_intervals(all_clauses, sel_spans, num_buckets=1)
    assert buckets and len(buckets[0]) >= 2
    # 桶内排第 1 的必须是静音走秀空隙 (~4.0..9.0)，排在密集口播 (9.0..14.0) 之前
    top_iv = buckets[0][0]
    assert 3.9 <= top_iv[1] <= 4.2 and 8.8 <= top_iv[2] <= 9.1

    # 17b. 构造高清 3 联图并校验尺寸 (360*3 = 1080 宽)
    dummy_frames = [Image.new("RGB", (360, 640), color=(40 + i * 30, 80, 120)) for i in range(3)]
    strip = build_broll_hd_strip(dummy_frames, tmp_path / "strip_b1.jpg", label="B1")
    with Image.open(strip) as im:
        assert im.size[0] == 1080 and im.size[1] >= 640

    # 17c. 高清二审拦截原首选 B1 后，自动按 standing_full > standing_upper & none > side 顺延替补到 B3（而非 standing_upper 的 B2）
    spans = [VideoSpan("A1", "a.mp4", 0.0, 4.0, target_start=0.0, target_end=4.0)]
    b_cands = [
        {"id": "B1", "source_path": "b.mp4", "source_start": 10.0, "source_end": 14.0},
        {"id": "B2", "source_path": "b.mp4", "source_start": 20.0, "source_end": 24.0},
        {"id": "B3", "source_path": "b.mp4", "source_start": 30.0, "source_end": 34.0},
    ]
    vr = {
        "a_slots": [{"id": "A1", "quality": "bad", "reason": "背身"}],
        "b_candidates": [
            {"id": "B1", "wearing_main_garment": True, "same_product_same_color": True, "posture": "standing_full", "mouth_visibility": "none", "visual_tag": "转身"},
            {"id": "B2", "wearing_main_garment": True, "same_product_same_color": True, "posture": "standing_upper", "mouth_visibility": "none", "visual_tag": "上身"},
            {"id": "B3", "wearing_main_garment": True, "same_product_same_color": True, "posture": "standing_full", "mouth_visibility": "side", "visual_tag": "全身走动"},
        ],
        "assignments": [{"a_id": "A1", "b_id": "B1", "reason": "一审首选"}],
    }
    proposed, _ = validate_and_build_overlays(vr, spans, b_cands)
    assert len(proposed) == 1 and proposed[0].b_candidate_id == "B1"

    frames_map = {b["id"]: dummy_frames for b in b_cands}
    checked_order: list[str] = []

    def mock_verify_swap(strip_path: Path, prompt: str, cand: dict):
        bid = cand["id"]
        checked_order.append(bid)
        assert strip_path.is_file()
        if bid == "B1":
            return {
                "passed": False,
                "wearing_main_garment": True,
                "same_product_same_color": True,
                "posture": "closeup_face",
                "mouth_visibility": "clear",
                "mouth_open_talking": True,
                "extra_garment_or_hanger": False,
                "reason": "近景大头正面开口讲话",
            }
        return {
            "passed": True,
            "wearing_main_garment": True,
            "same_product_same_color": True,
            "posture": "standing_full",
            "mouth_visibility": "side",
            "mouth_open_talking": False,
            "extra_garment_or_hanger": False,
            "reason": "站立全身自然走动，无假口型",
        }

    refined, diags, hd_warns, hd_rejected = verify_and_refine_overlays(
        proposed,
        vr,
        spans,
        b_cands,
        tmp_path / "ws_swap",
        main_product="测试连衣裙",
        frames_by_bid=frames_map,
        verify_fn=mock_verify_swap,
        use_face_guard=False,
    )
    assert checked_order == ["B1", "B3"]
    assert len(refined) == 1 and refined[0].b_candidate_id == "B3"
    assert hd_rejected == ["B1"]
    assert diags[0]["passed"] is True and diags[0]["swapped_to"] == "B3"
    assert diags[0]["rejected_reason"] and "近景" in diags[0]["rejected_reason"]
    assert any("替补成功" in w for w in hd_warns)

    # 校验自愈重映射不会把高清二审拒掉的 B1 重新放回来
    remapped = remap_overlays_for_healed_spans(
        spans,
        spans,
        refined,
        {"vision_result": vr, "b_candidates": b_cands, "hd_rejected_b_ids": hd_rejected},
    )
    assert all(ov.b_candidate_id != "B1" for ov in remapped)

    # 17d. 全部候选未通过高清二审时，宁缺毋滥直接放弃垫镜（返回空列表）
    def mock_verify_all_fail(strip_path: Path, prompt: str, cand: dict):
        return {
            "passed": False,
            "wearing_main_garment": True,
            "same_product_same_color": True,
            "posture": "leaning_or_crouching",
            "mouth_visibility": "clear",
            "mouth_open_talking": True,
            "extra_garment_or_hanger": True,
            "reason": "俯身近景开口且手持衣架",
        }

    dropped, diags_drop, drop_warns, drop_rej = verify_and_refine_overlays(
        proposed,
        vr,
        spans,
        b_cands,
        tmp_path / "ws_drop",
        main_product="测试连衣裙",
        frames_by_bid=frames_map,
        verify_fn=mock_verify_all_fail,
        use_face_guard=False,
    )
    assert dropped == []
    assert diags_drop[0]["passed"] is False and diags_drop[0]["swapped_to"] is None
    assert len(diags_drop[0]["attempts"]) == 3 and set(drop_rej) == {"B1", "B2", "B3"}
    assert any("宁缺毋滥" in w for w in drop_warns)


# 18. Phase 3/3.1：长直播两阶段语义提纯阈值（>450句触发，中等长度<=450直进全上下文）+ 女装 ASR 同音词提示与纠错
def test_phase3_two_stage_semantic_distill_and_viral_five_act_prompt():
    # 18a. 中等长度素材（380句 <= 450）直进完整五幕编导，不经阶段 A 压缩防漏场景 Hook
    mid_clauses = [
        LiteClause(
            id=i,
            start=i * 2.0,
            end=i * 2.0 + 1.8,
            text=("要参加公司年会吗姐妹们" if i == 10 else f"日常版型面料口播第{i}句"),
        )
        for i in range(380)
    ]
    mid_calls = 0

    def mock_mid_llm(prompt: str, schema: dict):
        nonlocal mid_calls
        mid_calls += 1
        assert "ordered_ids" in schema.get("properties", {})
        return {
            "main_product": "里约艺术连衣裙",
            "sections": [{"role": "hook", "ids": [10]}],
            "ordered_ids": [10],
        }

    mid_res = run_semantic_story(mid_clauses, llm_fn=mock_mid_llm)
    assert mid_res["two_stage"] is False and mid_res["distill_batch_count"] == 0 and mid_calls == 1

    # 18b. 超长直播（500句 > 450）触发两阶段提纯 + ASR 同音词提示（不改时间戳）
    clauses: list[LiteClause] = []
    for i in range(500):
        if i == 150:
            txt = "这件穿进装备毫无压力，如果雷丝有等级直接给到夯"
        elif i == 240:
            txt = "上身直接穿出1米8大长腿，30公米真丝质感完全不扎"
        elif i == 360:
            txt = "配一条鱼皮半裙和无绣内搭通勤约会都绝美"
        elif i == 460:
            txt = "喜欢精致高级感的姐妹这件一定不要错过"
        else:
            txt = f"日常面料版型口播测试第{i}句"
        clauses.append(LiteClause(id=i, start=i * 2.5, end=i * 2.5 + 2.2, text=txt))

    distill_calls: list[str] = []
    story_prompts: list[str] = []

    def mock_two_stage_llm(prompt: str, schema: dict):
        props = schema.get("properties", {})
        if "hook_ids" in props and "keep_ids" in props:
            distill_calls.append(prompt)
            ids = [
                int(tok[1:-1])
                for tok in prompt.split()
                if tok.startswith("[") and tok.endswith("]") and tok[1:-1].isdigit()
            ]
            hooks = [cid for cid in ids if cid in (150, 240)]
            keeps = [cid for cid in ids if cid in (150, 240, 360, 460, 10, 210)]
            return {"main_product": "法式蕾丝连衣裙", "hook_ids": hooks, "keep_ids": keeps}
        story_prompts.append(prompt)
        return {
            "main_product": "法式蕾丝连衣裙",
            "sections": [
                {"role": "hook", "ids": [150]},
                {"role": "selling_point", "ids": [240]},
                {"role": "proof", "ids": [360]},
                {"role": "closing", "ids": [460]},
            ],
            "ordered_ids": [150, 240, 360, 460],
        }

    res = run_semantic_story(clauses, llm_fn=mock_two_stage_llm)
    assert res["two_stage"] is True
    assert res["distill_batch_count"] == 3  # 500 句按 200/块分 3 块
    assert len(distill_calls) == 3
    assert len(story_prompts) == 1
    assert set(res["hook_candidate_ids"]) == {150, 240}
    assert res["ordered_ids"] == [150, 240, 360, 460]
    assert "《塞纳回忆》" in story_prompts[0]
    assert "[王炸Hook候选]" in story_prompts[0]
    assert "穿进专柜毫无压力" in story_prompts[0]  # ASR 同音参考提示生效
    assert "30姆米真丝" in story_prompts[0]

    # 18c. proofread_subtitles 兜底修正女装高频同音错词且绝不修改时间戳
    sel = res["selected_clauses"]
    orig_times = [(c.start, c.end) for c in sel]
    proofread_subtitles(sel, product_name="法式蕾丝连衣裙", llm_fn=lambda p, s: {"corrections": []})
    assert "穿进专柜毫无压力" in sel[0].display_text and "蕾丝" in sel[0].display_text
    assert "30姆米真丝" in sel[1].display_text
    assert "鱼尾半裙" in sel[2].display_text and "无袖" in sel[2].display_text
    assert [(c.start, c.end) for c in sel] == orig_times


# 19. Phase 3：hook_ok=false 与 structure_flow_ok=false 正式纳入 blocker + 携带质检意见真重写自愈
def test_phase3_hook_structure_blockers_and_story_rewrite_self_heal(tmp_path: Path):
    safe_clauses = [
        LiteClause(id=0, start=0.0, end=2.0, text="而且你们看一下这件衣服", target_start=0.0, target_end=2.0),
        LiteClause(id=1, start=2.0, end=4.0, text="这件穿进专柜毫无压力显瘦一圈", target_start=2.0, target_end=4.0),
    ]
    # 19a. 即使模型返回 score=92 且 blockers=[]，只要 hook_ok=false 必须强制拦截为 yellow + blocker
    gate_hook = evaluate_publish_gate(
        safe_clauses,
        llm_fn=lambda p, s: {
            "score": 92,
            "hook_ok": False,
            "structure_flow_ok": True,
            "single_product_ok": True,
            "fluency_ok": True,
            "compliance_ok": True,
            "blockers": [],
            "blocker_clause_ids": [],
            "revision_advice": "开头连词起句且平淡，请换用专柜级背书句开场",
            "warnings": [],
        },
    )
    assert gate_hook.status == "yellow" and not gate_hook.passed and gate_hook.score <= 79
    assert gate_hook.checks["needs_story_rewrite"] is True
    assert any("Hook" in b for b in gate_hook.blockers)

    # 19b. structure_flow_ok=false 同样强制拦截为 yellow + blocker
    gate_struct = evaluate_publish_gate(
        safe_clauses,
        llm_fn=lambda p, s: {
            "score": 90,
            "hook_ok": True,
            "structure_flow_ok": False,
            "single_product_ok": True,
            "fluency_ok": True,
            "compliance_ok": True,
            "blockers": [],
            "blocker_clause_ids": [],
            "revision_advice": "中段跳题，请按五幕结构重排",
            "warnings": [],
        },
    )
    assert gate_struct.status == "yellow" and not gate_struct.passed and gate_struct.score <= 79
    assert gate_struct.checks["needs_story_rewrite"] is True
    assert any("结构" in b for b in gate_struct.blockers)

    # 19c. 端到端真重写自愈：第 1 轮开头平淡触发 hook_ok=false & structure_flow_ok=false，第 2 轮携带质检官意见重排并转绿灯
    mp4 = _make_test_mp4(tmp_path / "rewrite_heal.mp4", duration_s=4.5)

    def mock_asr(wav_path: str, workdir: str):
        sents = [
            {"start": 0.0, "end": 1.2, "text": "而且今天跟大家聊一下这件衣服。"},
            {"start": 1.2, "end": 2.4, "text": "这件穿进专柜毫无压力直接穿出大长腿。"},
            {"start": 2.4, "end": 3.5, "text": "精纺羊毛完全不扎皮肤走线超细腻。"},
            {"start": 3.5, "end": 4.3, "text": "通勤约会单穿叠穿都很显贵。"},
        ]
        words = [{"s": s["start"], "e": s["end"], "w": s["text"]} for s in sents]
        return sents, words

    story_calls: list[str] = []
    gate_calls = 0

    def rewrite_llm(prompt: str, schema: dict):
        nonlocal gate_calls
        props = schema.get("properties", {})
        if "ordered_ids" in props:
            story_calls.append(prompt)
            if len(story_calls) == 1:
                return {
                    "main_product": "精纺羊毛连衣裙",
                    "sections": [
                        {"role": "hook", "ids": [0]},
                        {"role": "selling_point", "ids": [2]},
                        {"role": "styling", "ids": [3]},
                    ],
                    "ordered_ids": [0, 2, 3],
                }
            # 第二轮重写必须收到质检官返修指令并换掉平淡开头 [0] -> 王炸开头 [1]
            assert "质检官返修指令" in prompt
            assert "换用专柜级背书" in prompt
            return {
                "main_product": "精纺羊毛连衣裙",
                "sections": [
                    {"role": "hook", "ids": [1]},
                    {"role": "selling_point", "ids": [2]},
                    {"role": "styling", "ids": [3]},
                ],
                "ordered_ids": [1, 2, 3],
            }
        if "corrections" in props:
            return {"corrections": []}
        gate_calls += 1
        if gate_calls == 1:
            return {
                "score": 76,
                "hook_ok": False,
                "structure_flow_ok": False,
                "single_product_ok": True,
                "fluency_ok": True,
                "compliance_ok": True,
                "blockers": ["开头连词起句且缺乏王炸抓手"],
                "blocker_clause_ids": [],
                "revision_advice": "请换用专柜级背书和显腿长金句开场，并按五幕结构递进",
                "warnings": [],
            }
        return {
            "score": 94,
            "hook_ok": True,
            "structure_flow_ok": True,
            "single_product_ok": True,
            "fluency_ok": True,
            "compliance_ok": True,
            "blockers": [],
            "blocker_clause_ids": [],
            "revision_advice": "",
            "warnings": [],
        }

    res = run_lite_pipeline(
        mp4,
        tmp_path / "ws_rewrite",
        mode=VERSION_DIRECT_PUBLISH,
        draft_root=tmp_path / "drafts",
        shared_dir=tmp_path / "shared",
        asr_fn=mock_asr,
        llm_fn=rewrite_llm,
        skip_vision=True,
        align_audio=False,
        min_heal_duration=1.5,
    )
    assert len(story_calls) == 2
    assert gate_calls == 2
    assert res.status == "succeeded"
    assert res.quality_gate and res.quality_gate.passed and res.quality_gate.score == 94
    assert res.metadata["self_heal"]["triggered"] is True
    assert "rewrite_story" in res.metadata["self_heal"]["strategy"]
    assert res.metadata["self_heal"]["healed_to_green"] is True
    final_ids = [c.id for sp in res.spans for c in sp.clauses]
    assert final_ids == [1, 2, 3]


# 20. Phase 3：分批高清网格图 B-Roll + A 轨问题体检 + 2-5 个上限 + 音画语义/颜色贴合防串色
def test_phase3_batched_grid_broll_semantic_color_and_quota(tmp_path: Path):
    from agent_video.pipeline_lite.vision_broll import (
        MAX_OVERLAYS_PER_VIDEO,
        build_batch_grid_collage,
        plan_broll_overlays,
    )

    # 20a. 分批高清网格图（每批 5 组，2 列宽画幅而非 28 行长竖图）
    sample_frames = [Image.fromarray(np.random.randint(50, 210, (180, 100, 3), dtype=np.uint8)) for _ in range(3)]
    grid_rows = [(f"B{i}", sample_frames) for i in range(1, 6)]
    grid_path = build_batch_grid_collage(
        grid_rows,
        tmp_path / "b_batch_01.jpg",
        title="B-ROLL BATCH 1/2",
        reference_row=("A1", sample_frames),
    )
    assert grid_path.is_file()
    with Image.open(grid_path) as gim:
        # 2 列高清网格宽度应 > 1200 且高度适中（绝非 > 8000px 的 28 行竖条）
        assert gim.width > 1200 and gim.height < 2200

    # 20b. A 轨问题识别（sitting / closeup_talking / looking_down / >6.5s 静态口播）+ 音画语义匹配 + 颜色防串色 + 上限 2-5
    spans = [
        VideoSpan("A1", "live.mp4", 0.0, 5.0, target_start=0.0, target_end=5.0, clauses=[LiteClause(0, 0.0, 5.0, "上身直接穿出1米8大长腿显高全身廓形超绝")]),
        VideoSpan("A2", "live.mp4", 10.0, 15.0, target_start=5.0, target_end=10.0, clauses=[LiteClause(1, 10.0, 15.0, "看看这个V领领口蕾丝面料和插肩工艺细节")]),
        VideoSpan("A3", "live.mp4", 20.0, 28.0, target_start=10.0, target_end=18.0, clauses=[LiteClause(2, 20.0, 28.0, "整条裙子走路下摆垂感显瘦比例太棒了")]),
        VideoSpan("A4", "live.mp4", 30.0, 35.0, target_start=18.0, target_end=23.0, clauses=[LiteClause(3, 30.0, 35.0, "袖口和肩线走线非常服帖完全不扎")]),
        VideoSpan("A5", "live.mp4", 40.0, 48.0, target_start=23.0, target_end=31.0, clauses=[LiteClause(4, 40.0, 48.0, "高挑显瘦全身搭配效果超高级")]),
    ]
    b_cands = [
        {"id": f"B{i}", "source_path": "live.mp4", "source_start": 100.0 + i * 10.0, "source_end": 105.0 + i * 10.0}
        for i in range(1, 8)
    ]
    vr = {
        "main_garment_color": "黑色蕾丝连衣裙",
        "a_slots": [
            {"id": "A1", "quality": "bad", "issue": "sitting", "reason": "主播坐姿讲解"},
            {"id": "A2", "quality": "bad", "issue": "closeup_talking", "reason": "近景大头唠嗑"},
            {"id": "A3", "quality": "good", "issue": "static_long", "reason": "8秒静态站立口播"},
            {"id": "A4", "quality": "bad", "issue": "looking_down", "reason": "低头整理衣角"},
            {"id": "A5", "quality": "good", "issue": "static_long", "reason": "8秒静态站立口播"},
        ],
        "b_candidates": [
            {"id": "B1", "wearing_main_garment": True, "same_product_same_color": True, "color_desc": "黑色", "posture": "standing_upper", "mouth_visibility": "none", "visual_tag": "领口面料细节"},
            {"id": "B2", "wearing_main_garment": True, "same_product_same_color": True, "color_desc": "黑色", "posture": "standing_full", "mouth_visibility": "none", "visual_tag": "全身显瘦走动"},
            {"id": "B3", "wearing_main_garment": True, "same_product_same_color": True, "color_desc": "黑色", "posture": "standing_upper", "mouth_visibility": "side", "visual_tag": "袖口工艺展示"},
            {"id": "B4", "wearing_main_garment": True, "same_product_same_color": True, "color_desc": "黑色", "posture": "standing_full", "mouth_visibility": "side", "visual_tag": "转身下摆垂感"},
            {"id": "B5", "wearing_main_garment": True, "same_product_same_color": True, "color_desc": "米白色", "posture": "standing_full", "mouth_visibility": "none", "visual_tag": "串色错误"},
            {"id": "B6", "wearing_main_garment": True, "same_product_same_color": True, "color_desc": "黑色", "posture": "sitting", "mouth_visibility": "none", "visual_tag": "坐姿拒"},
        ],
        "assignments": [],
    }
    overlays, warns = validate_and_build_overlays(vr, spans, b_cands)
    assert 2 <= len(overlays) <= MAX_OVERLAYS_PER_VIDEO
    assert len(overlays) == 4  # B1..B4 全部合格用上，B5 因串色拒，B6 因坐姿拒
    by_a = {ov.a_slot_id: ov.b_candidate_id for ov in overlays}
    # 音画语义匹配：A1(大长腿全身廓形) 配 standing_full(B2)，A2(V领领口蕾丝细节) 配 standing_upper(B1)
    assert by_a["A1"] == "B2"
    assert by_a["A2"] == "B1"
    assert by_a["A4"] == "B3"
    assert by_a["A3"] == "B4"
    assert all(ov.b_candidate_id not in ("B5", "B6") for ov in overlays)
    assert any("防串色" in w for w in warns)

    # 20c. plan_broll_overlays 多批自动拆分为多张高清网格图（每批 4 组）
    mp4 = _make_test_mp4(tmp_path / "multi_batch.mp4", duration_s=14.0, size="240x360")
    multi_clauses = [
        LiteClause(id=i, start=i * 1.4, end=i * 1.4 + 1.3, text=f"片段{i}", source_path=str(mp4), source_start=i * 1.4, source_end=i * 1.4 + 1.3)
        for i in range(10)
    ]
    multi_spans = [
        VideoSpan(f"A{i+1}", str(mp4), i * 1.4, i * 1.4 + 1.3, target_start=i * 1.3, target_end=(i + 1) * 1.3, clauses=[multi_clauses[i]])
        for i in range(5)
    ]
    batch_calls: list[tuple[Path, int, int]] = []

    def mock_batched_vision(collage_p: Path, prompt: str, am: list, bm: list):
        batch_calls.append((collage_p, len(am), len(bm)))
        return {
            "main_garment_color": "黑色",
            "a_slots": [{"id": a["id"], "quality": "bad", "issue": "sitting", "reason": "坐姿"} for a in am],
            "b_candidates": [
                {"id": b["id"], "wearing_main_garment": True, "same_product_same_color": True, "color_desc": "黑色", "posture": "standing_full", "mouth_visibility": "none", "visual_tag": "全身"}
                for b in bm
            ],
        }

    _, vmeta = plan_broll_overlays(
        multi_spans,
        multi_clauses,
        tmp_path / "ws_batch",
        main_product="测试裙",
        vision_fn=mock_batched_vision,
        enable_hd_verify=False,
        batch_size=4,
    )
    assert len(vmeta["a_batch_collages"]) == 2  # 5 个 A 槽按每批 4 组拆为 2 张网格图
    assert all(Path(p).is_file() for p in vmeta["a_batch_collages"])
    assert all(Path(p).is_file() for p in vmeta["b_batch_collages"])
    assert len(batch_calls) >= 2


# 21. Phase 3：小号斜体移动签名 + 四角露边贴纸可见度像素校验
def test_phase3_italic_signature_and_four_corner_stickers_visibility(tmp_path: Path):
    from agent_video.pipeline_lite.render import (
        prepare_corner_sticker_overlays,
        render_moving_signature_png,
    )

    # 21a. 小号斜体签名（font_size=20, angle_deg=-15, opacity=0.10）抗锯齿旋转
    flat_png, fw, fh = render_moving_signature_png(
        "袁艺灵穿搭精选",
        tmp_path / "sig_flat.png",
        font_size=20,
        opacity=0.10,
        angle_deg=0.0,
        max_width=1080,
    )
    tilt_png, tw, th = render_moving_signature_png(
        "袁艺灵穿搭精选",
        tmp_path / "sig_tilt.png",
        font_size=20,
        opacity=0.10,
        angle_deg=-15.0,
        max_width=1080,
    )
    assert flat_png.is_file() and tilt_png.is_file()
    assert th > fh + 10, f"倾斜 -15° 签名高度应明显大于水平签名: tilt={th} vs flat={fh}"
    assert tw % 2 == 0 and th % 2 == 0
    with Image.open(tilt_png) as tim:
        arr = np.asarray(tim.convert("RGBA"))
        alpha = arr[:, :, 3]
        assert int((alpha > 0).sum()) > 120
        assert int(alpha.max()) <= 36  # 克制 10% 透明度

    # 21b. 四角露边贴纸：4 个角全部清晰可见、主体中心区域 100% 干净不遮挡
    w, h = 1080, 1920
    sticker_png, anim_gifs = prepare_corner_sticker_overlays(
        w,
        h,
        tmp_path / "corners",
        sticker_files=[],
        peek_ratio=0.07,
        opacity=0.55,
        random_rotate=True,
    )
    assert sticker_png is not None and sticker_png.is_file() and anim_gifs == []
    with Image.open(sticker_png) as sim:
        assert sim.size == (w, h)
        alpha = np.asarray(sim.convert("RGBA"))[:, :, 3]
        roi = 96  # ~9% 角落区域
        corners = {
            "top_left": alpha[:roi, :roi],
            "top_right": alpha[:roi, w - roi :],
            "bottom_left": alpha[h - roi :, :roi],
            "bottom_right": alpha[h - roi :, w - roi :],
        }
        for cname, patch in corners.items():
            vis_px = int((patch >= 55).sum())
            max_a = int(patch.max())
            assert vis_px >= 600, f"角落 {cname} 露边贴纸可见像素不足（疑似被裁切）: {vis_px}"
            assert max_a >= 110, f"角落 {cname} 贴纸最大不透明度过低（肉眼难见）: {max_a}"
        # 主体中心区域（主播与衣服）必须 100% 全透明无遮挡
        center_alpha = alpha[220 : h - 220, 220 : w - 220]
        assert int(center_alpha.max()) == 0, "四角贴纸不应遮挡主播中心区域"


# 22. Phase 3：真实 FFmpeg 渲染 + 剪映草稿直连已去重分段 MP4 与实测时长精准字幕同步端到端实测
def test_phase3_e2e_ffmpeg_render_and_jianying_draft_dedup_segments(tmp_path: Path):
    src_mp4 = _make_test_mp4(tmp_path / "e2e_src.mp4", duration_s=5.0, size="360x640")
    pip_dir = tmp_path / "e2e_pip"
    pip_dir.mkdir()
    Image.fromarray(np.random.randint(70, 210, (240, 240, 3), dtype=np.uint8)).save(pip_dir / "tex.png")

    def mock_asr(wav_path: str, workdir: str):
        sents = [
            {"start": 0.0, "end": 1.6, "text": "穿进专柜毫无压力的王炸开场。"},
            {"start": 1.6, "end": 2.4, "text": "未选口水闲聊。"},
            {"start": 2.4, "end": 4.2, "text": "精纺面料显瘦显高通勤约会都能穿。"},
        ]
        words = [{"s": s["start"], "e": s["end"], "w": s["text"]} for s in sents]
        return sents, words

    def mock_llm(prompt: str, schema: dict):
        props = schema.get("properties", {})
        if "ordered_ids" in props:
            return {
                "main_product": "专柜级连衣裙",
                "sections": [
                    {"role": "hook", "ids": [0]},
                    {"role": "selling_point", "ids": [2]},
                ],
                "ordered_ids": [0, 2],
            }
        if "corrections" in props:
            return {"corrections": []}
        return {
            "score": 95,
            "hook_ok": True,
            "structure_flow_ok": True,
            "single_product_ok": True,
            "fluency_ok": True,
            "compliance_ok": True,
            "blockers": [],
            "blocker_clause_ids": [],
            "revision_advice": "",
            "warnings": [],
        }

    custom_seg_dir = tmp_path / "final_dedup_segments"
    res = run_lite_pipeline(
        src_mp4,
        tmp_path / "ws_e2e_p3",
        mode=VERSION_DIRECT_PUBLISH,
        draft_root=tmp_path / "jy_drafts",
        shared_dir=tmp_path / "shared",
        segments_dir=custom_seg_dir,
        dedup_config={
            "export_mode": "segments",
            "draft_use_dedup_segments": True,
            "pip": {"enabled": True, "folder": str(pip_dir)},
            "moving_signature": {"enabled": True, "text": "袁艺灵穿搭精选", "font_size": 20, "angle_deg": -15.0, "opacity": 0.10},
            "corner_stickers": {"enabled": True, "peek_ratio": 0.07, "opacity": 0.55},
        },
        asr_fn=mock_asr,
        llm_fn=mock_llm,
        skip_vision=True,
        align_audio=False,
    )
    assert res.status == "succeeded"
    assert res.output_segments_dir == str(custom_seg_dir.resolve())
    assert len(res.output_segments) == 2
    seg_paths = [Path(s["path"]).resolve() for s in res.output_segments]
    assert all(p.is_file() and p.parent == custom_seg_dir.resolve() for p in seg_paths)

    # 校验渲染应用了默认开启的四角露边贴纸与小号斜体移动签名
    rmeta = res.metadata["render"]
    assert "corner_stickers" in rmeta["applied_dedup_layers"]
    assert "moving_signature" in rmeta["applied_dedup_layers"]
    assert rmeta.get("corner_stickers_png") and Path(rmeta["corner_stickers_png"]).is_file()

    # 校验剪映草稿直接引用已去重的分段 MP4（所见即所得，主轨引用真实最终分段路径，无重复 B-Roll 轨）
    assert res.draft_info is not None
    assert res.draft_info["source_mode"] == "dedup_segments"
    assert res.draft_info["broll_segment_count"] == 0
    assert res.draft_info["track_count"] == 2
    draft_dir = Path(res.draft_info["draft_dir"])
    dc = json.loads((draft_dir / "draft_content.json").read_text(encoding="utf-8"))
    dm = json.loads((draft_dir / "draft_meta_info.json").read_text(encoding="utf-8"))

    video_mats = dc["materials"]["videos"]
    assert len(video_mats) == 2
    draft_ref_paths = [Path(v["path"]).resolve() for v in video_mats]
    assert draft_ref_paths == seg_paths

    # 校验主轨两段时长与 ffprobe 实测一致，且字幕轨严格按累计实测时长偏移同步对齐
    main_segs = dc["tracks"][0]["segments"]
    text_segs = dc["tracks"][1]["segments"]
    assert len(main_segs) == 2 and len(text_segs) == 2
    seg0_start = main_segs[0]["target_timerange"]["start"]
    seg0_dur = main_segs[0]["target_timerange"]["duration"]
    seg1_start = main_segs[1]["target_timerange"]["start"]
    seg1_dur = main_segs[1]["target_timerange"]["duration"]
    assert seg0_start == 0
    assert seg1_start == seg0_dur
    assert dc["duration"] == seg0_dur + seg1_dur

    sub0 = text_segs[0]["target_timerange"]
    sub1 = text_segs[1]["target_timerange"]
    assert 0 <= sub0["start"] and sub0["start"] + sub0["duration"] <= seg0_dur
    assert seg1_start <= sub1["start"] and sub1["start"] + sub1["duration"] <= seg1_start + seg1_dur
    assert sub0["start"] + sub0["duration"] <= sub1["start"]

    # draft_meta_info.json 同步登记真实去重分段 MP4
    meta_paths = [Path(e["file_Path"]).resolve() for e in dm["draft_materials"][0]["value"]]
    assert meta_paths == seg_paths

    # 同步校验 draft_use_dedup_segments=False 时优雅回退原始素材模式
    res_raw_draft = run_lite_pipeline(
        src_mp4,
        tmp_path / "ws_e2e_raw_draft",
        mode=VERSION_DIRECT_PUBLISH,
        draft_root=tmp_path / "jy_drafts",
        shared_dir=tmp_path / "shared",
        dedup_config={"export_mode": "segments", "draft_use_dedup_segments": False},
        asr_fn=mock_asr,
        llm_fn=mock_llm,
        skip_vision=True,
        align_audio=False,
    )
    assert res_raw_draft.draft_info and res_raw_draft.draft_info["source_mode"] == "raw_source"


# 23. Phase 3.1：holding_or_looking_at_phone 硬否决 + remap 绝不跳过高清二审 + A/B 槽级颜色与口播颜色防串色
def test_phase31_phone_gate_remap_hd_guard_and_per_slot_color_matching(tmp_path: Path):
    from agent_video.pipeline_lite.vision_broll import verify_broll_candidate_hd

    # 23a. 一审 + 1080x640 高清二审对 holding_or_looking_at_phone=True 一票否决
    spans = [
        VideoSpan("A1", "live.mp4", 0.0, 5.0, target_start=0.0, target_end=5.0, clauses=[LiteClause(0, 0.0, 5.0, "这件国风小领子真精致")]),
        VideoSpan("A2", "live.mp4", 10.0, 15.0, target_start=5.0, target_end=10.0, clauses=[LiteClause(1, 10.0, 15.0, "白色蕾丝其实更像礼服一点")]),
        VideoSpan("A3", "live.mp4", 20.0, 25.0, target_start=10.0, target_end=15.0, clauses=[LiteClause(2, 20.0, 25.0, "黑色穿起来显瘦又高级")]),
    ]
    b_cands = [
        {"id": "B1", "source_path": "live.mp4", "source_start": 100.0, "source_end": 105.0},
        {"id": "B2", "source_path": "live.mp4", "source_start": 110.0, "source_end": 115.0},
        {"id": "B3", "source_path": "live.mp4", "source_start": 120.0, "source_end": 125.0},
    ]
    vr = {
        "main_garment_color": "黑色/红色/粉色",
        "a_slots": [
            {"id": "A1", "garment_color": "红色", "quality": "bad", "issue": "closeup_talking", "reason": "近景大头"},
            {"id": "A2", "garment_color": "黑色", "quality": "bad", "issue": "looking_down", "reason": "低头"},
            {"id": "A3", "garment_color": "黑色", "quality": "bad", "issue": "sitting", "reason": "坐姿"},
        ],
        "b_candidates": [
            # B1 站立全身但拿着手机看屏 -> 必须一审硬拒
            {"id": "B1", "wearing_main_garment": True, "same_product_same_color": True, "garment_color": "红色", "holding_or_looking_at_phone": True, "posture": "standing_full", "mouth_visibility": "none"},
            # B2 粉色 -> 绝不能配给穿红衣的 A1，也不能配给讲白衣的 A2 或穿黑衣的 A3
            {"id": "B2", "wearing_main_garment": True, "same_product_same_color": True, "garment_color": "粉色", "holding_or_looking_at_phone": False, "posture": "standing_full", "mouth_visibility": "none"},
            # B3 黑色 -> 绝不能配给口播讲「白色蕾丝更像礼服」的 A2，但可完美配给穿黑衣且讲黑色的 A3
            {"id": "B3", "wearing_main_garment": True, "same_product_same_color": True, "garment_color": "黑色", "holding_or_looking_at_phone": False, "posture": "standing_full", "mouth_visibility": "none"},
        ],
        "assignments": [
            {"a_id": "A1", "b_id": "B2", "reason": "试图红衣配粉衣"},
            {"a_id": "A2", "b_id": "B3", "reason": "试图讲白衣配黑衣"},
        ],
    }
    overlays, warns = validate_and_build_overlays(vr, spans, b_cands)
    assert len(overlays) == 1
    assert overlays[0].a_slot_id == "A3" and overlays[0].b_candidate_id == "B3"
    assert any("手持手机或低头看屏" in w for w in warns)
    assert any("串色" in w for w in warns)
    assert any("音画色差" in w for w in warns)

    # 23b. 高清二审对 holding_or_looking_at_phone=True 一票否决（即使模型误标 passed=True + standing_full）
    dummy_frames = [Image.new("RGB", (360, 640), color=(90, 90, 120)) for _ in range(3)]
    vres = verify_broll_candidate_hd(
        {"id": "B19", "source_path": "live.mp4", "source_start": 10.0, "source_end": 14.0},
        tmp_path / "ws_phone",
        main_product="奥莉千金衬衫",
        frames=dummy_frames,
        use_face_guard=False,
        verify_fn=lambda sp, p, c: {
            "passed": True,
            "wearing_main_garment": True,
            "same_product_same_color": True,
            "garment_color": "黑色",
            "holding_or_looking_at_phone": True,
            "posture": "standing_full",
            "mouth_visibility": "none",
            "mouth_open_talking": False,
            "extra_garment_or_hanger": False,
            "reason": "站立全身但双手拿红色手机低头看屏",
        },
    )
    assert vres["passed"] is False
    assert "手持手机或低头看屏" in vres["rejected_reason"]

    # 23c. remap_overlays_for_healed_spans 开启高清二审后绝不放回未经二审的候选（如国色天香 B11 漏网场景）
    remapped_empty = remap_overlays_for_healed_spans(
        spans,
        spans,
        [],
        {
            "vision_result": vr,
            "b_candidates": b_cands,
            "hd_verify_enabled": True,
            "hd_passed_b_ids": [],
            "hd_rejected_b_ids": ["B1"],
        },
    )
    assert remapped_empty == []

    # 仅允许复用已明确通过高清二审的 B3
    remapped_ok = remap_overlays_for_healed_spans(
        spans,
        spans,
        overlays,
        {
            "vision_result": vr,
            "b_candidates": b_cands,
            "hd_verify_enabled": True,
            "hd_passed_b_ids": ["B3"],
            "hd_rejected_b_ids": ["B1"],
        },
    )
    assert len(remapped_ok) == 1 and remapped_ok[0].b_candidate_id == "B3"

    # 23d. 精准场景直击问句 Hook 与繁转简兼容（如繁体「要參加公司年會嗎姐妹們」）
    from agent_video.pipeline_lite.publish_gate import to_simplified

    assert to_simplified("要參加公司年會嗎姐妹們，參加大型商務場合，實穿買開來給體線麗") == (
        "要参加公司年会吗姐妹们，参加大型商务场合，实穿买开来给体线丽"
    )
    assert "參" not in to_simplified("要參加公司年會嗎姐妹們")
    assert to_simplified("輕盈飄逸簡約精緻刺繡紡織不緊繃不悶熱旅遊約會") == (
        "轻盈飘逸简约精致刺绣纺织不紧绷不闷热旅游约会"
    )

    trad_scene_clauses = [
        LiteClause(id=165, start=10.0, end=12.2, text="要參加公司年會嗎姐妹們", target_start=0.0, target_end=2.2),
        LiteClause(id=166, start=12.2, end=14.3, text="要參加一些大型的商務場合嗎", target_start=2.2, target_end=4.3),
    ]
    seen_story_prompts: list[str] = []

    def mock_scene_story(prompt: str, schema: dict):
        seen_story_prompts.append(prompt)
        return {
            "main_product": "里约艺术连衣裙",
            "sections": [{"role": "hook", "ids": [165, 166]}],
            "ordered_ids": [165, 166],
        }

    sres = run_semantic_story(trad_scene_clauses, llm_fn=mock_scene_story)
    assert seen_story_prompts and "精准场景直击问句" in seen_story_prompts[0]
    assert "[165] (10.0s-12.2s, 2.2s) 要参加公司年会吗姐妹们" in seen_story_prompts[0]
    assert "[166] (12.2s-14.3s, 2.1s) 要参加一些大型的商务场合吗" in seen_story_prompts[0]
    assert "參" not in seen_story_prompts[0]
    assert [(c.start, c.end) for c in sres["selected_clauses"]] == [(10.0, 12.2), (12.2, 14.3)]

    seen_gate_prompts: list[str] = []

    def mock_scene_gate(prompt: str, schema: dict):
        seen_gate_prompts.append(prompt)
        return {
            "score": 92,
            "hook_ok": True,
            "structure_flow_ok": True,
            "single_product_ok": True,
            "fluency_ok": True,
            "compliance_ok": True,
            "blockers": [],
            "blocker_clause_ids": [],
            "revision_advice": "",
            "warnings": [],
        }

    gres = evaluate_publish_gate(sres["selected_clauses"], main_product="里约艺术连衣裙", llm_fn=mock_scene_gate)
    assert gres.passed and gres.status == "green"
    assert seen_gate_prompts and "精准场景直击问句" in seen_gate_prompts[0]
    assert "要参加公司年会吗姐妹们" in seen_gate_prompts[0]


# 24. 硬时长 >= 90s 门禁、扩充自愈拉升至 >= 95s、极短原片动态放宽不死循环与 B-Roll 扩容/去重
def test_hard_min_90s_blocker_expand_self_heal_and_short_source_protection(tmp_path: Path):
    from agent_video.pipeline_lite.publish_gate import (
        DIRECT_PUBLISH_HARD_MIN_SECONDS,
        compute_effective_hard_min_duration,
        compute_eligible_total_duration,
    )
    from agent_video.pipeline_lite.vision_broll import (
        MAX_A_SLOTS,
        MAX_OVERLAYS_PER_VIDEO,
        replan_broll_after_story_rewrite,
    )

    # 24a. 智能短素材保护：原片有效合规干货 >= 95s 时严守 90.0s 硬下限；< 95s 时按比例动态放宽
    eff_full, relaxed_full = compute_effective_hard_min_duration(240.0)
    assert eff_full == DIRECT_PUBLISH_HARD_MIN_SECONDS == 90.0 and relaxed_full is False

    eff_short, relaxed_short = compute_effective_hard_min_duration(60.0)
    assert relaxed_short is True and 30.0 <= eff_short <= 45.0

    # 24b. 充足素材下，成片 60s < 90s 即使 AI 给 95 分且 5 项全绿，仍必须触发 duration_too_short 硬 blocker 禁止绿灯
    short_cut = [
        LiteClause(id=i, start=i * 3.0, end=(i + 1) * 3.0, text=f"高价值卖点句{i}", target_start=i * 3.0, target_end=(i + 1) * 3.0)
        for i in range(20)  # 60.0s
    ]
    gate_blocked = evaluate_publish_gate(
        short_cut,
        main_product="职场经典皮裤",
        eligible_total_duration=240.0,
        actual_duration_seconds=60.0,
        llm_fn=lambda p, s: {
            "score": 95,
            "hook_ok": True,
            "structure_flow_ok": True,
            "single_product_ok": True,
            "fluency_ok": True,
            "compliance_ok": True,
            "blockers": [],
            "blocker_clause_ids": [],
            "revision_advice": "",
            "warnings": [],
        },
    )
    assert gate_blocked.status == "yellow" and not gate_blocked.passed and gate_blocked.score <= 79
    assert gate_blocked.checks["duration_too_short"] is True
    assert any("duration_too_short" in b for b in gate_blocked.blockers)

    # 24c. 极短原片（有效素材仅 54s < 95s）：选中 42s >= 动态放宽下限(35.1s) 直接绿灯，不死循环
    tiny_source_clauses = [
        LiteClause(id=i, start=i * 3.0, end=(i + 1) * 3.0, text=f"极短素材卖点句{i}", target_start=i * 3.0, target_end=(i + 1) * 3.0)
        for i in range(18)  # 54s total
    ]
    elig_dur, elig_cnt = compute_eligible_total_duration(tiny_source_clauses)
    assert elig_dur == 54.0 and elig_cnt == 18
    gate_tiny = evaluate_publish_gate(
        tiny_source_clauses[:14],  # 42s
        main_product="短素材测试款",
        eligible_total_duration=elig_dur,
        actual_duration_seconds=42.0,
        llm_fn=lambda p, s: {
            "score": 91,
            "hook_ok": True,
            "structure_flow_ok": True,
            "single_product_ok": True,
            "fluency_ok": True,
            "compliance_ok": True,
            "blockers": [],
            "blocker_clause_ids": [],
            "revision_advice": "",
            "warnings": [],
        },
    )
    assert gate_tiny.status == "green" and gate_tiny.passed
    assert gate_tiny.checks["duration"]["short_source_relaxed"] is True
    assert gate_tiny.checks["duration_too_short"] is False

    # 24d. 端到端扩充自愈：首轮仅 60s（Hook 与结构均绿）触发 duration_too_short -> 保主干扩充自愈拉升至 105s 转绿灯 + 重跑定稿 B-Roll
    mp4 = _make_test_mp4(tmp_path / "long_live.mp4", duration_s=150.0, size="160x240")

    def mock_long_asr(wav_path: str, workdir: str):
        sents = [
            {"start": i * 3.0, "end": (i + 1) * 3.0, "text": f"这件高定皮裤上身显瘦有垂感第{i}句。"}
            for i in range(50)  # 150s 有效素材
        ]
        words = [{"s": s["start"], "e": s["end"], "w": s["text"]} for s in sents]
        return sents, words

    story_prompts: list[str] = []
    gate_calls = 0

    def expand_llm(prompt: str, schema: dict):
        nonlocal gate_calls
        props = schema.get("properties", {})
        if "ordered_ids" in props:
            story_prompts.append(prompt)
            if len(story_prompts) == 1:
                # 首轮仅选 20 句 = 60s（< 90s 硬下限）
                assert "95-130" in prompt and "45-65" in prompt
                ids = list(range(20))
                return {
                    "main_product": "高定蛋白皮裤",
                    "sections": [
                        {"role": "hook", "ids": ids[:2]},
                        {"role": "selling_point", "ids": ids[2:8]},
                        {"role": "proof", "ids": ids[8:13]},
                        {"role": "styling", "ids": ids[13:18]},
                        {"role": "closing", "ids": ids[18:20]},
                    ],
                    "ordered_ids": ids,
                }
            # 第二轮扩充自愈：必须收到「时长不足扩充自愈指令」且保住前 20 句主干，扩充至 35 句 = 105s
            assert "时长不足扩充自愈指令" in prompt
            ids = list(range(35))
            return {
                "main_product": "高定蛋白皮裤",
                "sections": [
                    {"role": "hook", "ids": ids[:2]},
                    {"role": "selling_point", "ids": ids[2:12]},
                    {"role": "proof", "ids": ids[12:22]},
                    {"role": "styling", "ids": ids[22:32]},
                    {"role": "closing", "ids": ids[32:35]},
                ],
                "ordered_ids": ids,
            }
        if "corrections" in props:
            return {"corrections": []}
        gate_calls += 1
        return {
            "score": 93,
            "hook_ok": True,
            "structure_flow_ok": True,
            "single_product_ok": True,
            "fluency_ok": True,
            "compliance_ok": True,
            "blockers": [],
            "blocker_clause_ids": [],
            "revision_advice": "",
            "warnings": [],
        }

    res_exp = run_lite_pipeline(
        mp4,
        tmp_path / "ws_expand",
        mode=VERSION_DIRECT_PUBLISH,
        draft_root=tmp_path / "jy_drafts",
        shared_dir=tmp_path / "shared",
        asr_fn=mock_long_asr,
        llm_fn=expand_llm,
        skip_vision=True,
        align_audio=False,
    )
    assert len(story_prompts) == 2 and gate_calls == 2
    assert res_exp.status == "succeeded"
    assert res_exp.duration_seconds >= 95.0
    assert res_exp.quality_gate and res_exp.quality_gate.passed
    assert res_exp.metadata["self_heal"]["triggered"] is True
    assert res_exp.metadata["self_heal"]["strategy"] == "expand_duration"
    assert res_exp.metadata["self_heal"]["healed_to_green"] is True
    assert res_exp.metadata["duration_gate"]["effective_hard_min_seconds"] == 90.0
    assert res_exp.metadata["duration_gate"]["short_source_relaxed"] is False

    # 24e. 极短原片即使首轮选短且模型拒绝扩充（返回原序），也不得死循环，干净退出为黄灯
    mp4_short = _make_test_mp4(tmp_path / "short_live.mp4", duration_s=30.0, size="160x240")

    def mock_short_asr(wav_path: str, workdir: str):
        sents = [{"start": i * 3.0, "end": (i + 1) * 3.0, "text": f"短片测试句{i}。"} for i in range(10)]  # 30s
        words = [{"s": s["start"], "e": s["end"], "w": s["text"]} for s in sents]
        return sents, words

    stubborn_calls = 0

    def stubborn_llm(prompt: str, schema: dict):
        nonlocal stubborn_calls
        props = schema.get("properties", {})
        if "ordered_ids" in props:
            stubborn_calls += 1
            # 顽固只选 3 句 = 9s (< 30 * 0.65 = 19.5s)
            return {"main_product": "短片测试款", "sections": [{"role": "hook", "ids": [0, 1, 2]}], "ordered_ids": [0, 1, 2]}
        if "corrections" in props:
            return {"corrections": []}
        return {
            "score": 90, "hook_ok": True, "structure_flow_ok": True,
            "single_product_ok": True, "fluency_ok": True, "compliance_ok": True,
            "blockers": [], "blocker_clause_ids": [], "revision_advice": "", "warnings": [],
        }

    res_stubborn = run_lite_pipeline(
        mp4_short,
        tmp_path / "ws_stubborn",
        mode=VERSION_DIRECT_PUBLISH,
        draft_root=tmp_path / "jy_drafts",
        shared_dir=tmp_path / "shared",
        asr_fn=mock_short_asr,
        llm_fn=stubborn_llm,
        skip_vision=True,
        align_audio=False,
    )
    assert stubborn_calls == 2  # 首轮 + 1 轮扩充未变立即跳出，绝不死循环
    assert res_stubborn.status == "yellow_blocked"
    assert res_stubborn.metadata["duration_gate"]["short_source_relaxed"] is True

    # 24f. vision_broll 适配 95-130s：A 轨上限 36、B-Roll 配额上限 6、扩充重排后自动排除与新 A 轨重叠的旧 B 候选
    assert MAX_A_SLOTS >= 32 and MAX_A_SLOTS <= 36
    assert MAX_OVERLAYS_PER_VIDEO == 6
    final_spans = [
        VideoSpan("A1", str(mp4_short), 0.0, 6.0, target_start=0.0, target_end=6.0, clauses=[LiteClause(0, 0.0, 6.0, "上身显瘦大长腿")]),
        VideoSpan("A2", str(mp4_short), 10.0, 16.0, target_start=6.0, target_end=12.0, clauses=[LiteClause(1, 10.0, 16.0, "新增扩充进来的片段")]),
    ]
    old_vmeta = {
        "main_garment_color": "黑色",
        "b_candidates": [
            {"id": "B1", "source_path": str(mp4_short), "source_start": 11.0, "source_end": 15.0},  # 与新 A2 重叠，必须过滤
            {"id": "B2", "source_path": str(mp4_short), "source_start": 20.0, "source_end": 25.0},  # 不重叠，合法保留
        ],
        "vision_result": {
            "main_garment_color": "黑色",
            "b_candidates": [
                {"id": "B1", "wearing_main_garment": True, "same_product_same_color": True, "garment_color": "黑色", "holding_or_looking_at_phone": False, "posture": "standing_full", "mouth_visibility": "none"},
                {"id": "B2", "wearing_main_garment": True, "same_product_same_color": True, "garment_color": "黑色", "holding_or_looking_at_phone": False, "posture": "standing_full", "mouth_visibility": "none"},
            ],
        },
        "hd_rejected_b_ids": [],
    }
    replanned, replan_meta = replan_broll_after_story_rewrite(
        final_spans,
        old_vmeta,
        tmp_path / "ws_replan",
        main_product="测试裙",
        vision_fn=lambda p, pr, am, bm: {
            "main_garment_color": "黑色",
            "a_slots": [{"id": a["id"], "garment_color": "黑色", "quality": "bad", "issue": "sitting", "reason": "坐姿"} for a in am],
        },
        enable_hd_verify=False,
    )
    assert replan_meta.get("replanned_after_rewrite") is True
    assert len(replanned) == 1 and replanned[0].b_candidate_id == "B2"  # B1 因与新 A2 重叠已被自动剔除





