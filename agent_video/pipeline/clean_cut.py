# -*- coding: utf-8 -*-
"""纯净粗剪（clean_cut）管线：无 AI 去杂直出 · 合片 MP4 + 同步 SRT 字幕 + TXT 文案清单。

执行链路：
  S1（复用 s1_cache）→ S2（复用公用 filter.py + 热加载 vocab_rules）
  → S2.5 确定性区间合并（夹心回捞 + 同源相邻区间合并）
  → S6 渲染合片 MP4 + 同步导出 .srt 与 .txt（零 AI 调用、零 Token）。
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any, Callable

from agent_video import rule_pipeline, vocab_rules
from agent_video.engine.scripts import badvocab, textnorm
from agent_video.pinyin_rules import load_rules as load_pinyin_rules, match_text as match_pinyin

from . import asr as asr_mod
from .errors import AsrError, PipelineError, RuleFilterEmpty
from .filter import DEFAULT_MIN_DURATION, activate_account_vocab, filter_clauses
from .render import build_segments, build_virtual_segments, render_video
from .run import (
    DEFAULT_MAX_DURATION,
    _default_asr,
    _dump,
    _emit,
    _filter_s2,
    _load_required,
    _next_render_output,
)
from .split import split_clauses

DEFAULT_SANDWICH_GAP = 0.1
DEFAULT_MERGE_GAP = 0.5

StageCallback = Callable[[str, str, str], None]


def _norm_path(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    return os.path.normcase(os.path.normpath(raw))


def _clause_source_endpoints(
    clause: dict[str, Any], virtual_timeline: Any | None = None
) -> tuple[tuple[str, str], tuple[str, str]]:
    """返回子句起止端点所属的 (normalized_source_path, segment_id)。"""
    if virtual_timeline is not None:
        slices = virtual_timeline.map_timeline_range(
            float(clause["start"]), float(clause["end"])
        )
        if slices:
            first, last = slices[0], slices[-1]
            return (
                (_norm_path(first.get("source_path")), str(first.get("segment_id") or "")),
                (_norm_path(last.get("source_path")), str(last.get("segment_id") or "")),
            )
    slices = clause.get("timeline_slices")
    if isinstance(slices, list) and slices:
        first, last = slices[0], slices[-1]
        return (
            (_norm_path(first.get("source_path")), str(first.get("segment_id") or "")),
            (_norm_path(last.get("source_path")), str(last.get("segment_id") or "")),
        )
    ep = (_norm_path(clause.get("source_path")), str(clause.get("segment_id") or ""))
    return ep, ep


def _same_source_segment(
    left: dict[str, Any],
    right: dict[str, Any],
    virtual_timeline: Any | None = None,
) -> bool:
    """判断两个相邻子句是否处于同一物理源视频且同一时间轴片段内。"""
    _, left_end = _clause_source_endpoints(left, virtual_timeline)
    right_start, _ = _clause_source_endpoints(right, virtual_timeline)
    left_src, left_seg = left_end
    right_src, right_seg = right_start

    if virtual_timeline is not None:
        if not left_src or not right_src:
            return False
        if left_src != right_src:
            return False
        if left_seg != right_seg:
            return False
        return True

    if left_src or right_src:
        if left_src != right_src:
            return False
    if left_seg and right_seg and left_seg != right_seg:
        return False
    return True


def _is_safe_sandwich_text(
    text: str,
    vocab_bundle: dict[str, Any],
    pinyin_snapshot: dict[str, Any],
) -> bool:
    raw = str(text or "").strip()
    if not raw:
        return False
    vocab_check = badvocab.check_text(raw, vocab_rules=vocab_bundle)
    if vocab_check["hit"]:
        return False
    if textnorm.stage_or_malformed_rejection(vocab_check["masked"]):
        return False
    if any(r.get("enabled") for r in (pinyin_snapshot.get("rules") or [])):
        if match_pinyin(vocab_check["masked"], pinyin_snapshot)["hits"]:
            return False
    return True


def rescue_short_sandwiches(
    clauses: list[dict[str, Any]],
    *,
    max_gap: float = DEFAULT_SANDWICH_GAP,
    virtual_timeline: Any | None = None,
    pinyin_rules: dict[str, Any] | None = None,
    vocab_bundle: dict[str, Any] | None = None,
) -> list[Any]:
    """极短单字夹心回捞（就地修改 clauses 并返回被回捞的 clause id 列表）。

    条件：
    1. 因 ``too_short`` 被删；
    2. 紧贴前后两条已保留子句（前后间隔均 ``<= max_gap``，默认 0.1s）；
    3. 位于同一物理源视频/时间轴段内；
    4. 不命中任何禁用词、场控/病句正则或已启用的拼音禁语规则。
    """
    if len(clauses) < 3:
        return []
    bundle = vocab_bundle if vocab_bundle is not None else vocab_rules.load_vocab_rules()
    if pinyin_rules is not None:
        pinyin_snapshot = pinyin_rules
    else:
        settings = rule_pipeline.load_settings()
        pinyin_snapshot = (
            load_pinyin_rules()
            if settings["features"]["pinyin"]["enabled"]
            else {"revision": "disabled", "rules": []}
        )

    ordered = sorted(
        clauses,
        key=lambda c: (float(c.get("start") or 0.0), int(c.get("id") or 0) if isinstance(c.get("id"), int) else 0),
    )
    rescued_ids: list[Any] = []
    for idx in range(1, len(ordered) - 1):
        curr = ordered[idx]
        if curr.get("usable") or str(curr.get("reason") or "") != "too_short":
            continue
        prev = ordered[idx - 1]
        nxt = ordered[idx + 1]
        if not prev.get("usable") or not nxt.get("usable"):
            continue
        try:
            c_start, c_end = float(curr["start"]), float(curr["end"])
            p_end, n_start = float(prev["end"]), float(nxt["start"])
        except (KeyError, TypeError, ValueError):
            continue
        if c_end <= c_start:
            continue
        if c_start - p_end > max_gap + 1e-9 or n_start - c_end > max_gap + 1e-9:
            continue
        if not (_same_source_segment(prev, curr, virtual_timeline)
                and _same_source_segment(curr, nxt, virtual_timeline)):
            continue
        if not _is_safe_sandwich_text(str(curr.get("text") or ""), bundle, pinyin_snapshot):
            continue
        curr["usable"] = True
        curr["reason"] = ""
        curr["rescued"] = True
        curr["rescue_reason"] = "short_sandwich"
        rescued_ids.append(curr.get("id"))
    return rescued_ids


def coalesce_clauses(
    clauses: list[dict[str, Any]],
    *,
    merge_gap: float = DEFAULT_MERGE_GAP,
    sandwich_gap: float = DEFAULT_SANDWICH_GAP,
    virtual_timeline: Any | None = None,
    pinyin_rules: dict[str, Any] | None = None,
    vocab_bundle: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """S2.5 确定性区间合并：夹心回捞 + 同源/同段相邻保留句合并。

    不修改入参列表，返回包含 ``clauses``、``rescued_ids``、``blocks`` 的结果字典。
    """
    working = copy.deepcopy(clauses)
    working.sort(
        key=lambda c: (float(c.get("start") or 0.0), int(c.get("id") or 0) if isinstance(c.get("id"), int) else 0)
    )
    rescued_ids = rescue_short_sandwiches(
        working,
        max_gap=sandwich_gap,
        virtual_timeline=virtual_timeline,
        pinyin_rules=pinyin_rules,
        vocab_bundle=vocab_bundle,
    )

    kept = [c for c in working if c.get("usable")]
    blocks: list[dict[str, Any]] = []
    for clause in kept:
        c_start = float(clause["start"])
        c_end = float(clause["end"])
        if c_end <= c_start:
            continue
        sub_entry = {
            "id": clause.get("id"),
            "start": round(c_start, 3),
            "end": round(c_end, 3),
            "text": str(clause.get("text") or ""),
            "rescued": bool(clause.get("rescued")),
        }
        can_merge = False
        if blocks:
            last_block = blocks[-1]
            prev_clause = last_block["_last_clause"]
            gap = c_start - float(prev_clause["end"])
            if gap <= merge_gap + 1e-9 and _same_source_segment(prev_clause, clause, virtual_timeline):
                can_merge = True
        if can_merge:
            last_block = blocks[-1]
            last_block["end"] = round(max(float(last_block["end"]), c_end), 3)
            last_block["clauses"].append(sub_entry)
            last_block["clause_ids"].append(clause.get("id"))
            last_block["text"] = "".join(item["text"] for item in last_block["clauses"])
            last_block["_last_clause"] = clause
        else:
            start_ep, _ = _clause_source_endpoints(clause, virtual_timeline)
            blocks.append({
                "id": len(blocks),
                "start": round(c_start, 3),
                "end": round(c_end, 3),
                "text": sub_entry["text"],
                "source_path": clause.get("source_path") or start_ep[0] or "",
                "segment_id": clause.get("segment_id") or start_ep[1] or "",
                "clauses": [sub_entry],
                "clause_ids": [clause.get("id")],
                "_last_clause": clause,
            })

    clause_to_block: dict[Any, int] = {}
    for block in blocks:
        block.pop("_last_clause", None)
        for cid in block["clause_ids"]:
            clause_to_block[cid] = block["id"]
    for clause in working:
        clause["order"] = clause_to_block.get(clause.get("id")) if clause.get("usable") else None

    total_seconds = round(sum(float(b["end"]) - float(b["start"]) for b in blocks), 3)
    return {
        "clauses": working,
        "rescued_ids": rescued_ids,
        "blocks": blocks,
        "kept_count": len(kept),
        "block_count": len(blocks),
        "total_seconds": total_seconds,
    }


def format_srt_timestamp(seconds: float) -> str:
    """将秒数格式化为标准 SRT 时间码 ``HH:MM:SS,mmm``。"""
    ms = max(0, int(round(float(seconds) * 1000)))
    hours, rem = divmod(ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def format_txt_timestamp(seconds: float) -> str:
    """将秒数格式化为分段文案清单时间码 ``MM:SS``。"""
    total_secs = max(0, int(round(float(seconds))))
    minutes, secs = divmod(total_secs, 60)
    return f"{minutes:02d}:{secs:02d}"


def build_subtitle_artifacts(
    blocks: list[dict[str, Any]],
    segments: list[dict[str, Any]],
) -> dict[str, Any]:
    """按实际送入渲染器的片段顺序与精确时长累加，生成同步 SRT 与 TXT 文案清单。"""
    segs_by_block: dict[Any, list[dict[str, Any]]] = {}
    for seg in segments:
        segs_by_block.setdefault(seg.get("id"), []).append(seg)

    cues: list[dict[str, Any]] = []
    txt_lines: list[str] = []
    cursor = 0.0

    for block in blocks:
        block_segs = segs_by_block.get(block["id"], [])
        if block_segs:
            actual_dur = sum(
                max(0.0, float(s.get("source_end", s["end"])) - float(s.get("source_start", s["start"])))
                / (float(s.get("speed", 1.0)) or 1.0)
                for s in block_segs
            )
        else:
            actual_dur = max(0.0, float(block["end"]) - float(block["start"]))
        if actual_dur <= 1e-6:
            continue

        raw_dur = max(0.0, float(block["end"]) - float(block["start"]))
        scale = (actual_dur / raw_dur) if raw_dur > 1e-9 else 1.0
        block_start = cursor
        block_end = cursor + actual_dur

        block_text = "".join(str(c.get("text") or "").strip() for c in (block.get("clauses") or []))
        if not block_text:
            block_text = str(block.get("text") or "").strip()
        if block_text:
            txt_lines.append(
                f"[{format_txt_timestamp(block_start)} - {format_txt_timestamp(block_end)}] {block_text}"
            )

        block_cues: list[dict[str, Any]] = []
        sub_clauses = block.get("clauses") or [
            {"start": block["start"], "end": block["end"], "text": block_text, "rescued": False}
        ]
        for sub in sub_clauses:
            sub_text = str(sub.get("text") or "").strip()
            if not sub_text:
                continue
            rel_start = max(0.0, float(sub["start"]) - float(block["start"])) * scale
            rel_end = max(rel_start, (float(sub["end"]) - float(block["start"])) * scale)
            cue_start = min(block_end, block_start + rel_start)
            cue_end = min(block_end, max(cue_start + 0.001, block_start + rel_end))

            # 回捞的极短单字夹心合并到相邻字幕条，保持每条字幕为可读短句且时间无缝对齐。
            if sub.get("rescued") and len(sub_text) < 2 and block_cues:
                block_cues[-1]["text"] += sub_text
                block_cues[-1]["end"] = max(block_cues[-1]["end"], cue_end)
                continue

            if block_cues and cue_start < block_cues[-1]["end"]:
                cue_start = block_cues[-1]["end"]
                if cue_end <= cue_start:
                    cue_end = min(block_end, cue_start + 0.001)

            block_cues.append({
                "start": cue_start,
                "end": max(cue_end, cue_start + 0.001),
                "text": sub_text,
            })

        cues.extend(block_cues)
        cursor = block_end

    srt_blocks: list[str] = []
    for index, cue in enumerate(cues, start=1):
        srt_blocks.append(
            f"{index}\n"
            f"{format_srt_timestamp(cue['start'])} --> {format_srt_timestamp(cue['end'])}\n"
            f"{cue['text']}"
        )
    srt_text = ("\n\n".join(srt_blocks) + "\n") if srt_blocks else ""
    txt_text = ("\n".join(txt_lines) + "\n") if txt_lines else ""

    return {
        "srt": srt_text,
        "txt": txt_text,
        "cues": [
            {"index": i, "start": round(c["start"], 3), "end": round(c["end"], 3), "text": c["text"]}
            for i, c in enumerate(cues, start=1)
        ],
        "total_seconds": round(cursor, 3),
    }


def _render_clean_cut(
    media: str,
    workdir: str,
    source_name: str,
    duration: float,
    filtered_clauses: list[dict[str, Any]],
    *,
    merge_gap: float = DEFAULT_MERGE_GAP,
    sandwich_gap: float = DEFAULT_SANDWICH_GAP,
    output_stem: str | None = None,
    render_size: tuple[int, int] | None = None,
    preset: str | None = None,
    select_visual_fn: Callable[[dict[str, Any]], tuple[float, float]] | None = None,
    on_stage: StageCallback | None = None,
    virtual_timeline: Any | None = None,
    words: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    usable = [c for c in filtered_clauses if c.get("usable")]
    if not usable:
        raise RuleFilterEmpty(f"S2 规则筛后无可用子句（共 {len(filtered_clauses)} 条全部被剔除）")

    coalesced = coalesce_clauses(
        filtered_clauses,
        merge_gap=merge_gap,
        sandwich_gap=sandwich_gap,
        virtual_timeline=virtual_timeline,
    )
    blocks = coalesced["blocks"]
    if not blocks:
        raise RuleFilterEmpty("区间合并后无可用片段，无法渲染纯净粗剪成片")

    _dump(
        os.path.join(workdir, "coalesced.json"),
        {
            "source": source_name,
            "duration": duration,
            "merge_gap": merge_gap,
            "sandwich_gap": sandwich_gap,
            "rescued_ids": coalesced["rescued_ids"],
            "kept_count": coalesced["kept_count"],
            "block_count": coalesced["block_count"],
            "total_seconds": coalesced["total_seconds"],
            "blocks": blocks,
        },
    )

    timeline_doc: dict[str, Any] = {
        "source": source_name,
        "duration": duration,
        "clauses": coalesced["clauses"],
    }
    if virtual_timeline is not None:
        timeline_doc["timeline_id"] = virtual_timeline.timeline_id
        timeline_doc["virtual_timeline"] = virtual_timeline.to_dict()
    if words is not None:
        timeline_doc["words"] = words
    _dump(os.path.join(workdir, "timeline.json"), timeline_doc)

    _emit(
        on_stage,
        "render",
        "start",
        f"合并为 {len(blocks)} 个连续区间（回捞 {len(coalesced['rescued_ids'])} 条夹心），开始渲染合片与字幕",
    )
    output = _next_render_output(workdir, output_stem)
    if virtual_timeline is not None:
        segments = build_virtual_segments(blocks, virtual_timeline)
        render_video(
            media,
            segments,
            output,
            workdir,
            width=render_size[0] if render_size else None,
            height=render_size[1] if render_size else None,
            preset=preset,
            virtual_timeline=virtual_timeline,
        )
    else:
        segments = build_segments(blocks, select_visual_fn)
        render_video(
            media,
            segments,
            output,
            workdir,
            width=render_size[0] if render_size else None,
            height=render_size[1] if render_size else None,
            preset=preset,
        )

    subtitles = build_subtitle_artifacts(blocks, segments)
    output_path = Path(output)
    srt_path = output_path.with_suffix(".srt")
    txt_path = output_path.with_suffix(".txt")
    srt_path.write_text(subtitles["srt"], encoding="utf-8")
    txt_path.write_text(subtitles["txt"], encoding="utf-8")

    manifest = {
        "pipeline_version": "clean_cut",
        "source": source_name,
        "timeline_id": virtual_timeline.timeline_id if virtual_timeline else None,
        "virtual_timeline": virtual_timeline.to_dict() if virtual_timeline else None,
        "duration": duration,
        "ai_calls": 0,
        "total_seconds": subtitles["total_seconds"],
        "clauses": len(filtered_clauses),
        "usable_clauses": coalesced["kept_count"],
        "rescued_clauses": len(coalesced["rescued_ids"]),
        "coalesced_blocks": len(blocks),
        "subtitle_cues": len(subtitles["cues"]),
        "segments": segments,
        "output": os.path.relpath(str(output_path), workdir),
        "subtitle_output": os.path.relpath(str(srt_path), workdir),
        "transcript_output": os.path.relpath(str(txt_path), workdir),
    }
    _dump(os.path.join(workdir, "manifest.json"), manifest)
    _emit(
        on_stage,
        "render",
        "done",
        f"纯净粗剪合片与字幕已生成：{manifest['output']}（{manifest['total_seconds']}s · {len(subtitles['cues'])} 条字幕）",
    )
    return manifest


def run_clean_cut_stage(
    media: str,
    workdir: str,
    stage: str,
    *,
    min_duration: float = DEFAULT_MIN_DURATION,
    merge_gap: float = DEFAULT_MERGE_GAP,
    sandwich_gap: float = DEFAULT_SANDWICH_GAP,
    output_stem: str | None = None,
    render_size: tuple[int, int] | None = None,
    preset: str | None = None,
    select_visual_fn: Callable[[dict[str, Any]], tuple[float, float]] | None = None,
    on_stage: StageCallback | None = None,
    virtual_timeline: Any | None = None,
) -> dict[str, Any]:
    """纯净粗剪单节点重跑：仅支持 ``filter``（复用 S1）与 ``render``（复用 S2）。"""
    if stage not in {"filter", "render"}:
        raise PipelineError(f"纯净粗剪不支持单节点重跑：{stage}")
    media = os.path.abspath(media)
    workdir = os.path.abspath(workdir)
    activate_account_vocab()
    source_name = virtual_timeline.title if virtual_timeline is not None else media

    if stage == "filter":
        base = _load_required(os.path.join(workdir, "clauses.json"), "S1 子句数据")
        clauses = copy.deepcopy(base["clauses"])
        _emit(on_stage, "filter", "start", "单独重跑规则粗筛（复用 S1 数据 + 最新词表）")
        _filter_s2(clauses, workdir, min_duration)
        usable = [clause for clause in clauses if clause["usable"]]
        if not usable:
            raise RuleFilterEmpty(f"S2 规则筛后无可用子句（共 {len(clauses)} 条全部被剔除）")
        result = {
            "source": source_name,
            "duration": float(base.get("duration") or 0.0),
            "clauses": clauses,
        }
        _dump(os.path.join(workdir, "clauses.filtered.json"), result)
        _dump(
            os.path.join(workdir, "timeline.json"),
            {
                "source": source_name,
                "duration": result["duration"],
                "clauses": copy.deepcopy(base["clauses"]),
            },
        )
        _emit(
            on_stage,
            "filter",
            "done",
            f"规则筛后剩 {len(usable)}/{len(clauses)} 条可用子句",
        )
        return {"stage": stage, "pipeline_version": "clean_cut", "clauses": len(clauses), "usable": len(usable)}

    filtered = _load_required(os.path.join(workdir, "clauses.filtered.json"), "S2 规则粗筛数据")
    clauses = copy.deepcopy(filtered["clauses"])
    return _render_clean_cut(
        media,
        workdir,
        source_name,
        float(filtered.get("duration") or 0.0),
        clauses,
        merge_gap=merge_gap,
        sandwich_gap=sandwich_gap,
        output_stem=output_stem,
        render_size=render_size,
        preset=preset,
        select_visual_fn=select_visual_fn,
        on_stage=on_stage,
        virtual_timeline=virtual_timeline,
    )


def run_clean_cut_pipeline(
    media: str,
    workdir: str,
    *,
    max_duration: float = DEFAULT_MAX_DURATION,
    min_duration: float = DEFAULT_MIN_DURATION,
    merge_gap: float = DEFAULT_MERGE_GAP,
    sandwich_gap: float = DEFAULT_SANDWICH_GAP,
    asr_backend: str | None = None,
    asr_model: str | None = None,
    transcript: tuple[list[dict], list[dict]] | None = None,
    asr_fn: Callable[..., tuple[list[dict], list[dict], float]] | None = None,
    select_visual_fn: Callable[[dict[str, Any]], tuple[float, float]] | None = None,
    render_size: tuple[int, int] | None = None,
    preset: str | None = None,
    output_stem: str | None = None,
    on_stage: StageCallback | None = None,
    virtual_timeline: Any | None = None,
) -> dict[str, Any]:
    """跑完纯净粗剪全链路：S1（复用缓存）→ S2 → S2.5 区间合并 → S6 合片 + SRT + TXT。"""
    media = os.path.abspath(media)
    workdir = os.path.abspath(workdir)
    os.makedirs(workdir, exist_ok=True)
    activate_account_vocab()

    timeline_path = os.path.join(workdir, "timeline.json")
    clauses_path = os.path.join(workdir, "clauses.json")
    source_name = virtual_timeline.title if virtual_timeline is not None else media

    from ..s1_cache import direct_input_key, seal_direct_snapshot, valid_direct_snapshot

    direct_key = (
        direct_input_key(media, asr_backend, asr_model, max_duration, min_duration)
        if virtual_timeline is None and os.path.isfile(media)
        else None
    )
    cached_timeline: dict[str, Any] | None = None
    if transcript is None and asr_fn is None:
        for candidate_path in (clauses_path, timeline_path):
            if os.path.isfile(candidate_path):
                try:
                    with open(candidate_path, encoding="utf-8") as handle:
                        data = json.load(handle)
                    if (
                        isinstance(data, dict)
                        and os.path.normcase(os.path.normpath(str(data.get("source", ""))))
                        == os.path.normcase(os.path.normpath(source_name))
                        and isinstance(data.get("clauses"), list)
                        and len(data["clauses"]) > 0
                        and (
                            virtual_timeline is not None
                            or (direct_key is not None and valid_direct_snapshot(data, direct_key))
                        )
                    ):
                        cached_timeline = data
                        break
                except Exception:
                    pass

    words: list[dict] | None = None
    if cached_timeline is not None:
        _emit(on_stage, "asr", "start", "复用已有语音转写与子句切分")
        clauses = copy.deepcopy(cached_timeline["clauses"])
        duration = float(cached_timeline.get("duration") or 0.0)
        timeline = cached_timeline
        words = cached_timeline.get("words") if isinstance(cached_timeline.get("words"), list) else None
        _dump(timeline_path, timeline)
        _dump(clauses_path, timeline)
        _emit(on_stage, "asr", "done", f"复用已有 {len(clauses)} 个子句")
    else:
        _emit(on_stage, "asr", "start", "语音转写与子句切分")
        if virtual_timeline is not None:
            if transcript is not None:
                sentences, words = transcript
                duration = virtual_timeline.total_duration
            elif asr_fn is not None:
                sentences, words, duration = asr_fn(media, workdir)
            else:
                from ..timeline import extract_virtual_timeline_audio

                virtual_wav = extract_virtual_timeline_audio(
                    virtual_timeline, os.path.join(workdir, "virtual_audio.wav"), workdir
                )
                sentences, words = asr_mod.transcribe(
                    virtual_wav, workdir, backend=asr_backend, model=asr_model
                )
                duration = virtual_timeline.total_duration
        else:
            if transcript is not None:
                sentences, words = transcript
                duration = max([float(word["e"]) for word in words] + [0.0])
            elif asr_fn is not None:
                sentences, words, duration = asr_fn(media, workdir)
            else:
                sentences, words, duration = _default_asr(media, workdir, asr_backend, asr_model)

        clauses = split_clauses(words, sentences, max_duration=max_duration, min_duration=min_duration)
        if not clauses:
            raise AsrError("S1 没有产出任何子句（无标记过的词级时间戳）")

        if virtual_timeline is not None:
            for clause in clauses:
                virtual_timeline.map_clause(clause)
            timeline = {
                "source": source_name,
                "duration": round(float(duration), 3),
                "timeline_id": virtual_timeline.timeline_id,
                "clauses": clauses,
                "virtual_timeline": virtual_timeline.to_dict(),
            }
        else:
            timeline = {
                "source": media,
                "duration": round(float(duration), 3),
                "clauses": clauses,
            }

        timeline["words"] = words
        if direct_key is not None:
            seal_direct_snapshot(timeline, direct_key)
        _dump(timeline_path, timeline)
        _dump(clauses_path, timeline)
        _emit(on_stage, "asr", "done", f"切出 {len(clauses)} 个子句")

    # S2 —— 规则粗筛（与 V1 共享规则 + 热加载自定义词表）
    _emit(on_stage, "filter", "start", "规则粗筛（违禁/价格/场控/去重/自定义词表）")
    _filter_s2(clauses, workdir, min_duration)
    _dump(
        os.path.join(workdir, "clauses.filtered.json"),
        {"source": source_name, "duration": timeline["duration"], "clauses": clauses},
    )
    usable = [clause for clause in clauses if clause["usable"]]
    if not usable:
        raise RuleFilterEmpty(f"S2 规则筛后无可用子句（共 {len(clauses)} 条全部被剔除）")
    _emit(
        on_stage,
        "filter",
        "done",
        f"规则筛后剩 {len(usable)}/{len(clauses)} 条可用子句（跳过 AI，直出合片）",
    )

    return _render_clean_cut(
        media,
        workdir,
        source_name,
        float(timeline["duration"]),
        clauses,
        merge_gap=merge_gap,
        sandwich_gap=sandwich_gap,
        output_stem=output_stem,
        render_size=render_size,
        preset=preset,
        select_visual_fn=select_visual_fn,
        on_stage=on_stage,
        virtual_timeline=virtual_timeline,
        words=words,
    )
