# -*- coding: utf-8 -*-
"""pipeline_lite 核心数据结构与模式常量。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VERSION_DRAFT_CLEAN = "draft_clean"
VERSION_DIRECT_PUBLISH = "direct_publish"


@dataclass
class LiteClause:
    """时间线上的单条口播子句。"""

    id: int
    start: float
    end: float
    text: str
    corrected_text: str = ""
    source_path: str = ""
    source_start: float = 0.0
    source_end: float = 0.0
    speed: float = 1.0
    segment_id: str = ""
    timeline_id: str = ""
    split_from: int | None = None
    timeline_slices: list[dict[str, Any]] = field(default_factory=list)
    usable: bool | None = None
    reason: str = ""
    role: str = ""
    order: int | None = None
    target_start: float | None = None
    target_end: float | None = None

    @property
    def duration(self) -> float:
        return max(0.0, self.end - self.start)

    @property
    def display_text(self) -> str:
        return (self.corrected_text or self.text).strip()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "start": round(self.start, 3),
            "end": round(self.end, 3),
            "text": self.text,
            "corrected_text": self.corrected_text,
            "display_text": self.display_text,
            "source_path": self.source_path,
            "source_start": round(self.source_start, 3),
            "source_end": round(self.source_end, 3),
            "speed": round(self.speed, 4),
            "segment_id": self.segment_id,
            "timeline_id": self.timeline_id,
            "split_from": self.split_from,
            "timeline_slices": list(self.timeline_slices),
            "usable": self.usable,
            "reason": self.reason,
            "role": self.role,
            "order": self.order,
            "target_start": round(self.target_start, 3) if self.target_start is not None else None,
            "target_end": round(self.target_end, 3) if self.target_end is not None else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LiteClause:
        start = float(data.get("start") or 0.0)
        end = float(data.get("end") or 0.0)
        src_start = float(data.get("source_start") if data.get("source_start") is not None else start)
        src_end = float(data.get("source_end") if data.get("source_end") is not None else end)
        return cls(
            id=int(data.get("id", 0)),
            start=start,
            end=end,
            text=str(data.get("text") or ""),
            corrected_text=str(data.get("corrected_text") or ""),
            source_path=str(data.get("source_path") or ""),
            source_start=src_start,
            source_end=src_end,
            speed=float(data.get("speed") or 1.0),
            segment_id=str(data.get("segment_id") or ""),
            timeline_id=str(data.get("timeline_id") or ""),
            split_from=data.get("split_from"),
            timeline_slices=list(data.get("timeline_slices") or []),
            usable=data.get("usable"),
            reason=str(data.get("reason") or ""),
            role=str(data.get("role") or ""),
            order=data.get("order"),
            target_start=(
                float(data["target_start"]) if data.get("target_start") is not None else None
            ),
            target_end=(
                float(data["target_end"]) if data.get("target_end") is not None else None
            ),
        )


@dataclass
class VideoSpan:
    """合并且声学对齐后的主口播物理片段（支持多源与倍速）。"""

    span_id: str
    source_path: str
    source_start: float
    source_end: float
    speed: float = 1.0
    timeline_start: float = 0.0
    timeline_end: float = 0.0
    target_start: float = 0.0
    target_end: float = 0.0
    clauses: list[LiteClause] = field(default_factory=list)
    segment_id: str = ""

    @property
    def source_duration(self) -> float:
        return max(0.0, self.source_end - self.source_start)

    @property
    def target_duration(self) -> float:
        if self.target_end > self.target_start:
            return self.target_end - self.target_start
        return self.source_duration / max(self.speed, 1e-4)

    def to_dict(self) -> dict[str, Any]:
        return {
            "span_id": self.span_id,
            "source_path": self.source_path,
            "source_start": round(self.source_start, 3),
            "source_end": round(self.source_end, 3),
            "speed": round(self.speed, 4),
            "timeline_start": round(self.timeline_start, 3),
            "timeline_end": round(self.timeline_end, 3),
            "target_start": round(self.target_start, 3),
            "target_end": round(self.target_end, 3),
            "target_duration": round(self.target_duration, 3),
            "segment_id": self.segment_id,
            "clauses": [c.to_dict() for c in self.clauses],
        }


@dataclass
class BRollOverlay:
    """静音垫镜（B-Roll）覆画区间：仅替换画面，保留主口播音频。"""

    overlay_id: str
    target_start: float
    target_end: float
    source_path: str
    source_start: float
    source_end: float
    speed: float = 1.0
    reason: str = ""
    visual_tag: str = ""
    a_slot_id: str = ""
    b_candidate_id: str = ""

    @property
    def target_duration(self) -> float:
        return max(0.0, self.target_end - self.target_start)

    @property
    def source_duration(self) -> float:
        return max(0.0, self.source_end - self.source_start)

    def to_dict(self) -> dict[str, Any]:
        return {
            "overlay_id": self.overlay_id,
            "target_start": round(self.target_start, 3),
            "target_end": round(self.target_end, 3),
            "target_duration": round(self.target_duration, 3),
            "source_path": self.source_path,
            "source_start": round(self.source_start, 3),
            "source_end": round(self.source_end, 3),
            "speed": round(self.speed, 4),
            "reason": self.reason,
            "visual_tag": self.visual_tag,
            "a_slot_id": self.a_slot_id,
            "b_candidate_id": self.b_candidate_id,
        }


@dataclass
class QualityGateReport:
    """发布前双层质检报告（绿灯直发 / 黄灯拦截）。"""

    status: str  # "green" | "yellow"
    score: int
    blockers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checks: dict[str, Any] = field(default_factory=dict)
    blocker_clause_ids: list[int] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.status == "green"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "passed": self.passed,
            "score": int(self.score),
            "blockers": list(self.blockers),
            "warnings": list(self.warnings),
            "blocker_clause_ids": list(self.blocker_clause_ids),
            "checks": dict(self.checks),
        }


@dataclass
class LiteRunResult:
    """pipeline_lite 单次运行的完整交付结果。"""

    mode: str
    status: str
    main_product: str = ""
    audio_key: str = ""
    cache_source: str = ""
    total_clauses: int = 0
    selected_clauses: int = 0
    duration_seconds: float = 0.0
    spans: list[VideoSpan] = field(default_factory=list)
    overlays: list[BRollOverlay] = field(default_factory=list)
    quality_gate: QualityGateReport | None = None
    draft_info: dict[str, Any] | None = None
    output_mp4: str | None = None
    output_segments_dir: str | None = None
    output_segments: list[dict[str, Any]] = field(default_factory=list)
    output_srt: str | None = None
    output_txt: str | None = None
    qc_report_path: str | None = None
    warnings: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "status": self.status,
            "main_product": self.main_product,
            "audio_key": self.audio_key,
            "cache_source": self.cache_source,
            "total_clauses": self.total_clauses,
            "selected_clauses": self.selected_clauses,
            "duration_seconds": round(self.duration_seconds, 3),
            "spans": [s.to_dict() for s in self.spans],
            "overlays": [o.to_dict() for o in self.overlays],
            "quality_gate": self.quality_gate.to_dict() if self.quality_gate else None,
            "draft_info": dict(self.draft_info) if self.draft_info else None,
            "output_mp4": self.output_mp4,
            "output_segments_dir": self.output_segments_dir,
            "output_segments": list(self.output_segments),
            "output_srt": self.output_srt,
            "output_txt": self.output_txt,
            "qc_report_path": self.qc_report_path,
            "warnings": list(self.warnings),
            "metadata": dict(self.metadata),
        }
