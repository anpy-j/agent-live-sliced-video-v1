# -*- coding: utf-8 -*-
"""音频流归一化 S1 缓存：无损切刀不失效、纯只读兼容历史 S1、支持单视频与剪映时间线。"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import uuid
from pathlib import Path
from typing import Any, Callable

from agent_video.pipeline.asr import transcribe
from agent_video.pipeline.split import split_clauses
from agent_video.s1_cache import input_key as legacy_input_key
from agent_video.s1_cache import transcription_signature
from agent_video.timeline import (
    TimelineSegment,
    VirtualTimeline,
    extract_virtual_timeline_audio,
    load_virtual_timeline,
)

from .models import LiteClause

SPEED_TOL = 1e-3
TIMELINE_CONTIGUOUS_TOL = 0.005
SOURCE_CONTIGUOUS_TOL = 0.06
MEDIA_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".ts", ".flv"}

AsrCallable = Callable[[str, str], tuple[list[dict[str, Any]], list[dict[str, Any]]]]


def _norm_source_path(path: str) -> str:
    raw = str(path or "").strip()
    return os.path.normcase(os.path.normpath(os.path.abspath(raw))) if raw else ""


def _source_file_identity(path: str) -> dict[str, Any]:
    p = Path(path)
    st = p.stat()
    return {"name": p.name, "size": int(st.st_size), "mtime_ns": int(st.st_mtime_ns)}


def _probe_media_duration(media_path: Path) -> float:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=nw=1:nk=1",
            str(media_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe 读取时长失败：{result.stderr.strip()[-300:]}")
    dur = float(result.stdout.strip())
    if dur <= 0:
        raise ValueError(f"素材时长无效：{media_path}")
    return dur


def build_timeline_from_source(
    source: str | Path | VirtualTimeline,
    *,
    duration_override: float | None = None,
) -> VirtualTimeline:
    """统一将剪映草稿、时间线 JSON 或单个源视频转换为 VirtualTimeline。"""
    if isinstance(source, VirtualTimeline):
        return source
    path = Path(source).expanduser().resolve()
    if path.is_file() and path.suffix.lower() in MEDIA_EXTENSIONS:
        dur = float(duration_override) if duration_override else _probe_media_duration(path)
        return VirtualTimeline(
            timeline_id="direct_01",
            title=path.stem,
            segments=[
                TimelineSegment(
                    segment_id="seg_1",
                    timeline_start=0.0,
                    timeline_end=round(dur, 3),
                    source_path=str(path),
                    source_start=0.0,
                    source_end=round(dur, 3),
                    speed=1.0,
                )
            ],
        )
    return load_virtual_timeline(path)


def canonical_audio_spans(timeline: VirtualTimeline) -> list[dict[str, Any]]:
    """合并物理上连续、同源、同倍速的相邻片段，消除无损切刀带来的键抖动。"""
    ordered = sorted(timeline.segments, key=lambda s: (s.timeline_start, s.timeline_end))
    merged: list[dict[str, Any]] = []
    for seg in ordered:
        norm = _norm_source_path(seg.source_path)
        if merged:
            prev = merged[-1]
            same_source = prev["_norm_path"] == norm
            same_speed = abs(prev["speed"] - seg.speed) <= SPEED_TOL
            t_cont = abs(seg.timeline_start - prev["timeline_end"]) <= TIMELINE_CONTIGUOUS_TOL
            s_cont = abs(seg.source_start - prev["source_end"]) <= SOURCE_CONTIGUOUS_TOL
            if same_source and same_speed and t_cont and s_cont:
                prev["timeline_end"] = float(seg.timeline_end)
                prev["source_end"] = float(seg.source_end)
                continue
        merged.append(
            {
                "_norm_path": norm,
                "source_path": seg.source_path,
                "source_name": Path(seg.source_path).name if seg.source_path else "",
                "timeline_start": float(seg.timeline_start),
                "timeline_end": float(seg.timeline_end),
                "source_start": float(seg.source_start),
                "source_end": float(seg.source_end),
                "speed": float(seg.speed),
            }
        )
    return [
        {
            "source_path": item["source_path"],
            "source_name": item["source_name"],
            "timeline_start": round(item["timeline_start"], 3),
            "timeline_end": round(item["timeline_end"], 3),
            "source_start": round(item["source_start"], 3),
            "source_end": round(item["source_end"], 3),
            "speed": round(item["speed"], 4),
        }
        for item in merged
    ]


def compute_audio_key(
    timeline: VirtualTimeline,
    *,
    backend: str | None = None,
    model: str | None = None,
) -> str:
    """计算仅依赖物理音频流与 ASR 签名的 SHA-256 键（绝不哈希 draft_path 或 title）。"""
    spans = canonical_audio_spans(timeline)
    identities: dict[str, dict[str, Any]] = {}
    key_spans: list[dict[str, Any]] = []
    for sp in spans:
        src = sp["source_path"]
        if src not in identities:
            identities[src] = _source_file_identity(src)
        key_spans.append(
            {
                "file": identities[src],
                "timeline_start": sp["timeline_start"],
                "timeline_end": sp["timeline_end"],
                "source_start": sp["source_start"],
                "source_end": sp["source_end"],
                "speed": sp["speed"],
            }
        )
    payload = {
        "contract": 1,
        "asr": transcription_signature(backend=backend, model=model),
        "spans": key_spans,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _slices_lossless_contiguous(prev: dict[str, Any], curr: dict[str, Any]) -> bool:
    """判断相邻两段切片是否仅为无损切刀（同源、同速、时间线 <=5ms、源时间 <=60ms）。"""
    if _norm_source_path(str(prev.get("source_path") or "")) != _norm_source_path(str(curr.get("source_path") or "")):
        return False
    if abs(float(prev.get("speed") or 1.0) - float(curr.get("speed") or 1.0)) > SPEED_TOL:
        return False
    t_cont = abs(float(curr.get("timeline_start") or 0.0) - float(prev.get("timeline_end") or 0.0)) <= TIMELINE_CONTIGUOUS_TOL
    s_cont = abs(float(curr.get("source_start") or 0.0) - float(prev.get("source_end") or 0.0)) <= SOURCE_CONTIGUOUS_TOL
    return t_cont and s_cont


def merge_lossless_slices(slices: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将无损连续切刀产生的相邻切片归一化为逻辑连续源区间，防止跨切刀子句被截断。"""
    if not slices:
        return []
    ordered = sorted(
        (dict(s) for s in slices),
        key=lambda s: (float(s.get("timeline_start") or 0.0), float(s.get("timeline_end") or 0.0)),
    )
    merged: list[dict[str, Any]] = [ordered[0]]
    for sl in ordered[1:]:
        prev = merged[-1]
        if _slices_lossless_contiguous(prev, sl):
            prev_dur = max(0.0, float(prev.get("timeline_end") or 0.0) - float(prev.get("timeline_start") or 0.0))
            curr_dur = max(0.0, float(sl.get("timeline_end") or 0.0) - float(sl.get("timeline_start") or 0.0))
            prev["timeline_end"] = round(max(float(prev.get("timeline_end") or 0.0), float(sl.get("timeline_end") or 0.0)), 3)
            prev["source_end"] = round(max(float(prev.get("source_end") or 0.0), float(sl.get("source_end") or 0.0)), 3)
            # 若后半段明显更长，更新主 segment_id 便于追溯，但不丢起点坐标
            if curr_dur > prev_dur and sl.get("segment_id"):
                prev["segment_id"] = sl["segment_id"]
        else:
            merged.append(sl)
    return merged


def normalize_contiguous_timeline(timeline: VirtualTimeline) -> VirtualTimeline:
    """将时间线上物理连续的无损切刀合并为逻辑连续片段，用于跨切刀投影校验。"""
    spans = canonical_audio_spans(timeline)
    segments = [
        TimelineSegment(
            segment_id=f"logical_{idx + 1}",
            timeline_start=sp["timeline_start"],
            timeline_end=sp["timeline_end"],
            source_path=sp["source_path"],
            source_start=sp["source_start"],
            source_end=sp["source_end"],
            speed=sp["speed"],
        )
        for idx, sp in enumerate(spans)
    ]
    return VirtualTimeline(
        timeline_id=timeline.timeline_id,
        title=timeline.title,
        segments=segments,
    )


def _reproject_clauses(
    raw_clauses: list[dict[str, Any]],
    timeline: VirtualTimeline,
) -> list[LiteClause]:
    """将缓存子句重新投影到当前 timeline，先把无损切刀归一化为逻辑连续区间再映射。"""
    projected: list[LiteClause] = []
    for idx, item in enumerate(raw_clauses):
        cloned = copy.deepcopy(item)
        cloned["id"] = idx
        mapped = timeline.map_clause(cloned)
        raw_slices = mapped.get("timeline_slices") or []
        if len(raw_slices) > 1:
            merged_slices = merge_lossless_slices(raw_slices)
            primary = max(
                merged_slices,
                key=lambda s: max(0.0, float(s.get("timeline_end") or 0.0) - float(s.get("timeline_start") or 0.0)),
            )
            mapped["timeline_id"] = primary.get("timeline_id", mapped.get("timeline_id", timeline.timeline_id))
            mapped["timeline_start"] = primary["timeline_start"]
            mapped["timeline_end"] = primary["timeline_end"]
            mapped["segment_id"] = primary.get("segment_id", mapped.get("segment_id", ""))
            mapped["segment_offset"] = primary.get("segment_offset", mapped.get("segment_offset", 0.0))
            mapped["source_path"] = primary["source_path"]
            mapped["source_start"] = primary["source_start"]
            mapped["source_end"] = primary["source_end"]
            mapped["speed"] = primary["speed"]
            mapped["timeline_slices"] = merged_slices
        projected.append(LiteClause.from_dict(mapped))
    return projected


def _legacy_snapshot_matches(
    snapshot: dict[str, Any],
    *,
    expected_audio_key: str,
    expected_v1_key: str | None,
    backend: str | None,
    model: str | None,
) -> dict[str, Any] | None:
    """只读检查历史 s1-cache.json 或 shared/s1 JSON 是否与当前音频流匹配。"""
    if not isinstance(snapshot, dict):
        return None
    data = snapshot.get("data") if isinstance(snapshot.get("data"), dict) else snapshot
    clauses = data.get("clauses")
    if not isinstance(clauses, list) or not clauses:
        return None

    # 1) 精确 v1_key 匹配
    if expected_v1_key and snapshot.get("input_key") == expected_v1_key:
        return data

    # 2) 直接存有 audio_key
    if snapshot.get("audio_key") == expected_audio_key or data.get("audio_key") == expected_audio_key:
        return data

    # 3) 通过历史快照里的 virtual_timeline 计算同音频流归一化键匹配
    vt_dict = data.get("virtual_timeline") or snapshot.get("virtual_timeline")
    if isinstance(vt_dict, dict) and vt_dict.get("segments"):
        try:
            hist_vt = VirtualTimeline.from_dict(vt_dict)
            if compute_audio_key(hist_vt, backend=backend, model=model) == expected_audio_key:
                return data
        except (OSError, ValueError, KeyError, TypeError):
            return None
    return None


def _collect_legacy_candidates(shared_dir: Path, workspace: Path) -> list[Path]:
    """纯只读收集历史 S1 缓存文件候选路径，绝不删除或改写任何文件。"""
    candidates: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        try:
            rp = p.resolve()
        except OSError:
            return
        if rp not in seen and rp.is_file():
            seen.add(rp)
            candidates.append(rp)

    # shared_dir/s1/*.json
    s1_dir = shared_dir / "s1"
    if s1_dir.is_dir():
        for p in sorted(s1_dir.glob("*.json"), reverse=True):
            _add(p)

    # 当前 workspace 与同级 edits/*/s1-cache.json 及兄弟 <tid>-*/edits/*/s1-cache.json
    _add(workspace / "s1-cache.json")
    if workspace.parent.name == "edits":
        for p in sorted(workspace.parent.glob("*/s1-cache.json"), reverse=True):
            _add(p)
        root = workspace.parent.parent
        if root.parent.is_dir():
            prefix = root.name.rsplit("-", 1)[0] + "-" if "-" in root.name else ""
            for sibling in sorted(root.parent.iterdir(), reverse=True):
                if not sibling.is_dir():
                    continue
                if prefix and not sibling.name.startswith(prefix):
                    continue
                edits_dir = sibling / "edits"
                if edits_dir.is_dir():
                    for p in sorted(edits_dir.glob("*/s1-cache.json"), reverse=True):
                        _add(p)

    # shared_dir 下若存在 timelines/<tid>-*/edits/*/s1-cache.json 也只读扫描
    timelines_dir = shared_dir / "timelines"
    if timelines_dir.is_dir():
        for p in sorted(timelines_dir.glob("*/edits/*/s1-cache.json"), reverse=True):
            _add(p)

    return candidates


def load_or_transcribe(
    timeline: VirtualTimeline,
    workspace: Path,
    *,
    shared_dir: Path | None = None,
    backend: str | None = None,
    model: str | None = None,
    asr_fn: AsrCallable | None = None,
) -> tuple[list[LiteClause], list[dict[str, Any]], dict[str, Any]]:
    """读取归一化音频缓存（含历史 S1 只读迁移），未命中则抽音转写并落盘。

    返回 ``(clauses, words, cache_meta)``。
    """
    ws = Path(workspace).expanduser().resolve()
    ws.mkdir(parents=True, exist_ok=True)
    shared = Path(shared_dir).expanduser().resolve() if shared_dir else ws / "_shared"
    lite_cache_dir = shared / "s1_lite"

    audio_key = compute_audio_key(timeline, backend=backend, model=model)
    cache_file = lite_cache_dir / f"{audio_key[:32]}.json"

    # 1. 优先命中 s1_lite 归一化缓存
    if cache_file.is_file():
        try:
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
            if payload.get("audio_key") == audio_key and isinstance(payload.get("clauses"), list):
                clauses = _reproject_clauses(payload["clauses"], timeline)
                words = list(payload.get("words") or [])
                return clauses, words, {
                    "audio_key": audio_key,
                    "cache_source": "s1_lite",
                    "cache_path": str(cache_file),
                }
        except (OSError, ValueError, KeyError, TypeError):
            pass

    # 2. 纯只读兼容扫描历史 S1（绝不调用 s1_cache.prepare，不删任何文件）
    expected_v1_key: str | None = None
    try:
        expected_v1_key = legacy_input_key(timeline, "v1")
    except Exception:
        expected_v1_key = None

    for candidate in _collect_legacy_candidates(shared, ws):
        try:
            snapshot = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        matched = _legacy_snapshot_matches(
            snapshot,
            expected_audio_key=audio_key,
            expected_v1_key=expected_v1_key,
            backend=backend,
            model=model,
        )
        if matched is None:
            continue
        clauses = _reproject_clauses(matched["clauses"], timeline)
        words = list(matched.get("words") or [])
        _atomic_write_json(
            cache_file,
            {
                "contract": 1,
                "audio_key": audio_key,
                "migrated_from": str(candidate),
                "canonical_spans": canonical_audio_spans(timeline),
                "clauses": [c.to_dict() for c in clauses],
                "words": words,
            },
        )
        return clauses, words, {
            "audio_key": audio_key,
            "cache_source": "legacy_s1_readonly",
            "migrated_from": str(candidate),
            "cache_path": str(cache_file),
        }

    # 3. 缓存未命中：抽取虚拟时间线音频 -> ASR -> 切分 -> 投影 -> 落盘 s1_lite
    asr_work = ws / "s1_asr"
    asr_work.mkdir(parents=True, exist_ok=True)
    wav_path = str(asr_work / "virtual_audio.wav")
    if asr_fn is not None:
        sentences, words = asr_fn(wav_path, str(asr_work))
    else:
        extract_virtual_timeline_audio(timeline, wav_path, workdir=asr_work / "_vt_work")
        sentences, words = transcribe(wav_path, str(asr_work), backend=backend, model=model)

    raw_clauses = split_clauses(words, sentences=sentences)
    clauses = _reproject_clauses(raw_clauses, timeline)

    _atomic_write_json(
        cache_file,
        {
            "contract": 1,
            "audio_key": audio_key,
            "canonical_spans": canonical_audio_spans(timeline),
            "clauses": [c.to_dict() for c in clauses],
            "words": words,
        },
    )
    return clauses, words, {
        "audio_key": audio_key,
        "cache_source": "fresh_asr",
        "cache_path": str(cache_file),
    }
