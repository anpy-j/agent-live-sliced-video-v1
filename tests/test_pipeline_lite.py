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
    canonical_audio_spans,
    compute_audio_key,
    load_or_transcribe,
)
from agent_video.pipeline_lite.draft_writer import write_jianying_draft
from agent_video.pipeline_lite.publish_gate import evaluate_publish_gate, run_deterministic_gate
from agent_video.pipeline_lite.render import render_direct_publish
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
            {"id": "B1", "same_product_same_color": True, "mouth_visibility": "none", "visual_tag": "全身显瘦"},
            {"id": "B2", "same_product_same_color": True, "mouth_visibility": "clear", "visual_tag": "正脸口播"},
            {"id": "B3", "same_product_same_color": False, "mouth_visibility": "none", "visual_tag": "串品"},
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

    rmeta = render_direct_publish(spans, tmp_path / "direct.mp4", overlays=overlays, bgm_path=bgm, preset="ultrafast")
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
            "b_candidates": [{"id": b_meta[0]["id"], "same_product_same_color": True, "mouth_visibility": "none", "visual_tag": "细节"}],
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
    assert res_green.output_mp4 and Path(res_green.output_mp4).is_file()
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
