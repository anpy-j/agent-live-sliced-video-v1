# -*- coding: utf-8 -*-
"""人工剪辑成品 AI 终审引擎与串行队列服务。

严格遵循零侵入红线：仅只读复用现有模块
  - ``agent_video.pipeline.asr`` (`transcribe`, `probe_duration`)
  - ``agent_video.pipeline.split`` (`split_clauses`)
  - ``agent_video.vocab_rules`` (`test_text_against_s2`)
  - ``agent_video.pipeline_pro_cut.compliance`` (`check_pro_cut_compliance`)
  - ``agent_video.pipeline.ai`` (`ai_call`)
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import subprocess
import sys
import threading
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Callable

from .jianying_rebuild import build_jianying_rebuild_draft
from .prompt import (
    REVIEW_RESULT_SCHEMA,
    build_review_prompt,
    format_timecode,
    normalize_rebuild_plan,
    parse_review_response,
)
from .store import (
    ReviewStore,
    compute_file_fingerprint,
    normalize_path_key,
)
from .subtitle import (
    find_matching_subtitle,
    find_matching_video,
    is_supported_subtitle,
    is_supported_video,
    parse_subtitle_file,
)
from .watcher import ReviewFolderWatcher, group_folder_media

LONG_SEGMENT_THRESHOLD_SEC = 10.0

NO_SUBTITLE_ASR_DISABLED_MSG = (
    "未找到同名字幕文件（.srt/.vtt/.ass/.ssa/.txt），且已关闭「无字幕时自动语音转写」。"
    "请在剪映导出字幕后直接提交字幕文件，或在顶部开启自动语音转写开关后再试。"
)

_S2_COMPLIANCE_REASONS = frozenset({
    "hard_vocab",
    "custom_blocked",
    "pinyin_rule",
    "stage_chatter",
})


def _default_transcribe(media: str, workdir: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    from agent_video.pipeline.asr import transcribe
    return transcribe(media, workdir)


def _default_probe_duration(media: str) -> float:
    from agent_video.pipeline.asr import probe_duration
    return probe_duration(media)


def _default_ai_call(model: str, prompt: str, json_schema: dict[str, Any], timeout: int) -> dict[str, Any]:
    from agent_video.pipeline.ai import ai_call
    return ai_call(model=model, prompt=prompt, json_schema=json_schema, timeout=timeout)


def _clauses_from_subtitle(
    subtitle_path: str | Path,
) -> tuple[list[dict[str, Any]], bool, str, int]:
    """解析本地字幕文件并转换为终审统一 ``clauses`` 结构。

    返回 ``(clauses, has_timestamps, subtitle_format, duration_ms)``。
    """
    parsed = parse_subtitle_file(subtitle_path)
    segments = parsed.get("segments") or []
    has_timestamps = bool(parsed.get("has_timestamps", False))
    subtitle_format = str(parsed.get("subtitle_format") or "")

    clauses: list[dict[str, Any]] = []
    max_end_ms = 0
    for idx, seg in enumerate(segments):
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        start_ms = max(0, int(seg.get("start_ms") or 0)) if has_timestamps else 0
        end_ms = max(start_ms, int(seg.get("end_ms") or start_ms)) if has_timestamps else 0
        if end_ms > max_end_ms:
            max_end_ms = end_ms
        start_sec = round(start_ms / 1000.0, 3)
        end_sec = round(end_ms / 1000.0, 3)
        dur_sec = round(max(0.0, (end_ms - start_ms) / 1000.0), 2) if has_timestamps else 0.0
        clauses.append({
            "id": len(clauses),
            "start": start_sec,
            "end": end_sec,
            "start_ms": start_ms,
            "end_ms": end_ms,
            "duration_sec": dur_sec,
            "timecode": format_timecode(start_ms, end_ms) if has_timestamps else f"#{len(clauses) + 1}",
            "text": text,
            "split_from": None,
            "is_long": bool(has_timestamps and dur_sec > LONG_SEGMENT_THRESHOLD_SEC),
            "compliance_hits": [],
        })

    return clauses, has_timestamps, subtitle_format, max_end_ms


def _build_clauses_and_long_segments(
    sentences: list[dict[str, Any]],
    words: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """复用 ``split_clauses`` 产出带毫秒时间戳的逐句文本，并识别所有 ``>10s`` 超长唠嗑段。"""
    from agent_video.pipeline.split import split_clauses

    raw_clauses = split_clauses(words, sentences=sentences or None)
    clauses: list[dict[str, Any]] = []
    for raw in raw_clauses:
        start_sec = max(0.0, float(raw.get("start") or 0.0))
        end_sec = max(start_sec, float(raw.get("end") or start_sec))
        start_ms = int(round(start_sec * 1000))
        end_ms = int(round(end_sec * 1000))
        dur_sec = round(max(0.0, end_sec - start_sec), 2)
        clauses.append({
            "id": int(raw.get("id", len(clauses))),
            "start": round(start_sec, 3),
            "end": round(end_sec, 3),
            "start_ms": start_ms,
            "end_ms": end_ms,
            "duration_sec": dur_sec,
            "timecode": format_timecode(start_ms, end_ms),
            "text": str(raw.get("text") or "").strip(),
            "split_from": raw.get("split_from"),
            "is_long": False,
            "compliance_hits": [],
        })

    long_segments: list[dict[str, Any]] = []
    covered_spans: list[tuple[int, int]] = []

    def _add_long_segment(start_ms: int, end_ms: int, text: str, clause_ids: list[int]) -> None:
        dur = round((end_ms - start_ms) / 1000.0, 2)
        if dur <= LONG_SEGMENT_THRESHOLD_SEC:
            return
        for c_start, c_end in covered_spans:
            if abs(c_start - start_ms) <= 500 and abs(c_end - end_ms) <= 500:
                return
        covered_spans.append((start_ms, end_ms))
        long_segments.append({
            "start_ms": start_ms,
            "end_ms": end_ms,
            "duration_sec": dur,
            "timecode": format_timecode(start_ms, end_ms),
            "text": text,
            "clause_ids": clause_ids,
        })

    # 1) 单条被切分的超长原句（相同 split_from）
    by_parent: dict[int, list[dict[str, Any]]] = {}
    for clause in clauses:
        parent = clause.get("split_from")
        if parent is not None:
            by_parent.setdefault(int(parent), []).append(clause)
    for group in by_parent.values():
        s_ms = min(c["start_ms"] for c in group)
        e_ms = max(c["end_ms"] for c in group)
        if (e_ms - s_ms) / 1000.0 > LONG_SEGMENT_THRESHOLD_SEC:
            for c in group:
                c["is_long"] = True
            _add_long_segment(
                s_ms,
                e_ms,
                "".join(c["text"] for c in group),
                [c["id"] for c in group],
            )

    # 2) 单条子句自身超过 10s
    for clause in clauses:
        if clause["duration_sec"] > LONG_SEGMENT_THRESHOLD_SEC:
            clause["is_long"] = True
            _add_long_segment(
                clause["start_ms"],
                clause["end_ms"],
                clause["text"],
                [clause["id"]],
            )

    # 3) 原始 ASR sentences 中超过 10s 的整段（兜底未被 split_from 捕获的情况）
    for sent in sentences or []:
        try:
            s_sec = float(sent.get("start", 0))
            e_sec = float(sent.get("end", 0))
        except (TypeError, ValueError):
            continue
        if e_sec - s_sec <= LONG_SEGMENT_THRESHOLD_SEC:
            continue
        s_ms = int(round(max(0.0, s_sec) * 1000))
        e_ms = int(round(max(s_sec, e_sec) * 1000))
        matched_ids: list[int] = []
        for clause in clauses:
            mid = (clause["start_ms"] + clause["end_ms"]) // 2
            if s_ms - 100 <= mid <= e_ms + 100:
                clause["is_long"] = True
                matched_ids.append(clause["id"])
        sent_text = str(sent.get("text") or "").strip() or "".join(
            c["text"] for c in clauses if c["id"] in matched_ids
        )
        _add_long_segment(s_ms, e_ms, sent_text, matched_ids)

    long_segments.sort(key=lambda seg: (seg["start_ms"], seg["end_ms"]))
    return clauses, long_segments


def run_compliance_sweep(
    clauses: list[dict[str, Any]],
    *,
    vocab_path: Path | None = None,
    pinyin_path: Path | None = None,
) -> list[dict[str, Any]]:
    """逐句执行抖音严格合规扫雷（S2 词表+拼音+场控 与 pro_cut 二次合规）。"""
    from agent_video.pipeline_pro_cut.compliance import check_pro_cut_compliance
    from agent_video.vocab_rules import test_text_against_s2

    hits: list[dict[str, Any]] = []
    for clause in clauses:
        text = str(clause.get("text") or "").strip()
        clause["compliance_hits"] = []
        if not text:
            continue

        matched_rules: list[str] = []
        words: list[str] = []

        # 1) S2 词表 / 拼音 / 场控
        try:
            s2_res = test_text_against_s2(text, vocab_path=vocab_path, pinyin_path=pinyin_path)
        except ValueError:
            s2_res = None
        except Exception:  # noqa: BLE001
            s2_res = None

        if isinstance(s2_res, dict):
            reason = str(s2_res.get("reason") or "")
            for item in s2_res.get("matched_blocked") or []:
                term = str(item.get("term") or "").strip()
                src = item.get("source")
                if term and term not in words:
                    words.append(term)
                label = "自定义禁用词" if src == "custom_blocked" else "S2 禁用词"
                if label not in matched_rules:
                    matched_rules.append(label)
            for p_hit in s2_res.get("matched_pinyin") or []:
                p_text = str(p_hit.get("text") or p_hit.get("name") or "").strip()
                if p_text and p_text not in words:
                    words.append(p_text)
                if "拼音禁语规则" not in matched_rules:
                    matched_rules.append("拼音禁语规则")
            if reason in _S2_COMPLIANCE_REASONS and not matched_rules:
                matched_rules.append(str(s2_res.get("reason_label") or reason))

        # 2) pro_cut 抖音严格二次合规（大牌谐音/款号、同音券、价格、广告法极限词、库存场控、自报尺码）
        pro_reason = check_pro_cut_compliance(text)
        if pro_reason and pro_reason not in matched_rules:
            matched_rules.append(pro_reason)

        if matched_rules:
            start_ms = int(clause.get("start_ms") or 0)
            end_ms = max(start_ms, int(clause.get("end_ms") or start_ms))
            tc = clause.get("timecode") or format_timecode(start_ms, end_ms)
            suggestion = (
                f"在剪映中删除或消音「{'、'.join(words)}」所在片段，避免抖音限流或判罚"
                if words
                else f"在剪映中裁剪该违规句（{matched_rules[0]}），避免抖音违规限流"
            )
            hit_record = {
                "clause_id": int(clause.get("id", 0)),
                "start_ms": start_ms,
                "end_ms": end_ms,
                "timecode": tc,
                "text": text,
                "matched_rules": matched_rules,
                "words": words,
                "severity": "critical",
                "suggestion": suggestion,
            }
            clause["compliance_hits"] = matched_rules
            hits.append(hit_record)

    return hits


def run_quality_precheck(clauses: list[dict[str, Any]]) -> dict[str, Any]:
    """辅助复用 ``global_quality.review_copy`` 生成悬空指代/重复/弱开头信号；异常严格兜底。"""
    if not clauses:
        return {"ok": True, "issues": []}
    try:
        from agent_video.engine.scripts.global_quality import review_copy
        from agent_video.pipeline_pro_cut.compliance import is_livestream_transition_opening

        rows = [
            {
                "text": str(c.get("text") or ""),
                "start": float(c.get("start") or 0.0),
                "end": float(c.get("end") or 0.0),
                "product": "当前成品",
            }
            for c in clauses
        ]
        report = review_copy(rows)
        enriched_issues: list[dict[str, Any]] = []
        for raw_issue in report.get("issues") or []:
            code = str(raw_issue.get("code") or "")
            if code == "unclear_main_product":
                continue
            seg_idx = raw_issue.get("segment")
            if seg_idx is None and isinstance(raw_issue.get("segments"), list) and raw_issue["segments"]:
                seg_idx = raw_issue["segments"][-1]
            start_ms, end_ms, quote = 0, 0, ""
            if isinstance(seg_idx, int) and 0 <= seg_idx < len(clauses):
                c = clauses[seg_idx]
                start_ms = int(c["start_ms"])
                end_ms = int(c["end_ms"])
                quote = str(c["text"])
            enriched_issues.append({
                "code": code,
                "level": str(raw_issue.get("level") or "warning"),
                "detail": str(raw_issue.get("detail") or code),
                "start_ms": start_ms,
                "end_ms": end_ms,
                "timecode": format_timecode(start_ms, end_ms),
                "quote": quote,
            })

        if clauses and is_livestream_transition_opening(str(clauses[0].get("text") or "")):
            c0 = clauses[0]
            enriched_issues.insert(0, {
                "code": "livestream_transition_opening",
                "level": "warning",
                "detail": "开头疑似直播间串场句，抖音路人缺乏上下文容易划走",
                "start_ms": int(c0["start_ms"]),
                "end_ms": int(c0["end_ms"]),
                "timecode": c0["timecode"],
                "quote": str(c0["text"]),
            })

        return {
            "ok": bool(report.get("ok", True)),
            "opening_score": int(report.get("opening_score", 0)),
            "information_density": float(report.get("information_density", 0.0)),
            "issues": enriched_issues,
        }
    except Exception:  # noqa: BLE001 - 辅助信号绝不阻塞主流程
        return {"ok": True, "issues": []}


def _format_model_label(provider: str, model: str) -> str:
    p = str(provider or "").strip()
    m = str(model or "").strip()
    if p and m and m != "auto":
        return f"{p} / {m}"
    if p and m:
        return f"{p} / {m}"
    return p or m or "auto"


def _summarize_item(item: dict[str, Any]) -> dict[str, Any]:
    result = item.get("result") if isinstance(item.get("result"), dict) else None
    action_items = (result.get("action_items") or []) if result else []
    critical_count = sum(1 for a in action_items if a.get("severity") == "critical")
    used_provider = str(item.get("used_ai_provider") or "")
    used_model = str(item.get("used_ai_model") or "")
    used_label = str(item.get("used_ai_label") or "") or (
        _format_model_label(used_provider, used_model) if (used_provider or used_model) else ""
    )
    return {
        "id": item["id"],
        "file_path": item["file_path"],
        "file_name": item["file_name"],
        "subtitle_path": str(item.get("subtitle_path") or ""),
        "video_path": str(item.get("video_path") or ""),
        "transcript_source": str(item.get("transcript_source") or ""),
        "subtitle_format": str(item.get("subtitle_format") or ""),
        "has_timestamps": bool(item.get("has_timestamps", True)),
        "rebuilt_draft": item.get("rebuilt_draft"),
        "fingerprint": item["fingerprint"],
        "source": item["source"],
        "status": item["status"],
        "enable_compliance": bool(item.get("enable_compliance", True)),
        "duration_sec": float(item.get("duration_sec") or 0.0),
        "clause_count": int(item.get("clause_count") or 0),
        "long_segment_count": len(item.get("long_segments") or []),
        "compliance_count": len(item.get("compliance_hits") or []),
        "action_count": len(action_items),
        "critical_count": critical_count,
        "verdict": result.get("verdict") if result else None,
        "overall_score": result.get("overall_score") if result else None,
        "one_line_summary": result.get("one_line_summary") if result else "",
        "used_ai_provider": used_provider,
        "used_ai_model": used_model,
        "used_ai_label": used_label,
        "created_at": item.get("created_at", ""),
        "updated_at": item.get("updated_at", ""),
        "error": item.get("error", ""),
    }


class ReviewService:
    """人工剪辑成品 AI 终审主服务（单 Worker 串行队列 + 自动目录监听）。"""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        transcriber: Callable[[str, str], tuple[list[dict[str, Any]], list[dict[str, Any]]]] | None = None,
        duration_prober: Callable[[str], float] | None = None,
        ai_caller: Callable[[str, str, dict[str, Any], int], Any] | None = None,
        ai_env_factory: Callable[[], Any] | None = None,
        ai_models_provider: Callable[[], dict[str, Any]] | None = None,
        ai_timeout: int | None = None,
        start_worker: bool = True,
        start_watcher: bool = True,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.store = ReviewStore(self.data_dir)
        self._transcriber = transcriber or _default_transcribe
        self._duration_prober = duration_prober or _default_probe_duration
        self._ai_caller = ai_caller or _default_ai_call
        self._ai_env_factory = ai_env_factory
        self._ai_models_provider = ai_models_provider
        self._ai_timeout = ai_timeout

        self._queue: queue.Queue[str | None] = queue.Queue()
        self._state_lock = threading.RLock()
        self._queued_ids: list[str] = []
        self._active_id: str | None = None
        self._deleted_ids: set[str] = set()
        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None

        self.watcher = ReviewFolderWatcher(
            self.store,
            on_ready_file=self._on_watcher_file_ready,
        )

        if start_worker:
            self._start_worker()

        config = self.store.load_config()
        if start_watcher and config.get("watch_enabled") and config.get("watch_dir"):
            watch_path = Path(str(config["watch_dir"])).expanduser()
            if watch_path.is_dir():
                self.watcher.apply_config(config, start_thread=True)

    # ------------------------------------------------------------------
    # Lifecycle & Worker
    # ------------------------------------------------------------------
    def _start_worker(self) -> None:
        if self._worker_thread is not None and self._worker_thread.is_alive():
            return
        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._worker_loop,
            name="review-serial-worker",
            daemon=True,
        )
        self._worker_thread.start()

    def close(self) -> None:
        self.watcher.stop()
        self._stop_event.set()
        self._queue.put(None)
        if self._worker_thread is not None and self._worker_thread.is_alive():
            self._worker_thread.join(timeout=3.0)

    def _enqueue_id(self, item_id: str) -> None:
        with self._state_lock:
            self._deleted_ids.discard(item_id)
            if item_id == self._active_id or item_id in self._queued_ids:
                return
            self._queued_ids.append(item_id)
        self._queue.put(item_id)

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item_id = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item_id is None:
                self._queue.task_done()
                break
            try:
                with self._state_lock:
                    if item_id in self._queued_ids:
                        self._queued_ids.remove(item_id)
                    if item_id in self._deleted_ids:
                        continue
                    self._active_id = item_id
                self._process_item(item_id)
            finally:
                with self._state_lock:
                    if self._active_id == item_id:
                        self._active_id = None
                self._queue.task_done()

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """等待队列中的全部任务执行完毕（供测试及同步调用使用）。"""
        import time

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._state_lock:
                busy = self._active_id is not None or bool(self._queued_ids)
            if not busy and self._queue.empty():
                return True
            time.sleep(0.02)
        return False

    def _on_watcher_file_ready(self, file_path: str) -> None:
        config = self.store.load_config()
        self.submit(
            [file_path],
            source="watcher",
            enable_compliance=bool(config.get("enable_compliance", True)),
            force=False,
        )

    # ------------------------------------------------------------------
    # Core Review Pipeline
    # ------------------------------------------------------------------
    def _is_deleted(self, item_id: str) -> bool:
        with self._state_lock:
            return item_id in self._deleted_ids

    def _process_item(self, item_id: str) -> None:
        item = self.store.get_item(item_id)
        if not item or self._is_deleted(item_id):
            return

        file_path = Path(item["file_path"])
        sub_str = str(item.get("subtitle_path") or "").strip()
        vid_str = str(item.get("video_path") or "").strip()

        sub_path = Path(sub_str).expanduser() if sub_str else None
        vid_path = Path(vid_str).expanduser() if vid_str else None

        if sub_path is None and is_supported_subtitle(file_path):
            sub_path = file_path
        if vid_path is None and is_supported_video(file_path):
            vid_path = file_path
        if sub_path is None and vid_path is not None and vid_path.is_file():
            sub_path = find_matching_subtitle(vid_path)
        if vid_path is None and sub_path is not None and sub_path.is_file():
            vid_path = find_matching_video(sub_path)

        source_path = sub_path if (sub_path is not None and sub_path.is_file()) else (
            vid_path if (vid_path is not None and vid_path.is_file()) else file_path
        )
        if not source_path.is_file():
            self.store.update_item(item_id, status="failed", error=f"待审文件不存在：{source_path}")
            return

        try:
            size, mtime_ns, fingerprint = compute_file_fingerprint(source_path)
            self.store.update_item(
                item_id,
                status="transcribing",
                file_size=size,
                file_mtime_ns=mtime_ns,
                fingerprint=fingerprint,
                subtitle_path=str(sub_path.resolve()) if (sub_path and sub_path.is_file()) else "",
                video_path=str(vid_path.resolve()) if (vid_path and vid_path.is_file()) else "",
                error="",
            )

            # 1) 优先直读字幕文件（严禁调用 ASR）；仅在无字幕且明确开启 allow_asr_fallback 时回退 ASR
            if sub_path is not None and sub_path.is_file():
                clauses, has_timestamps, subtitle_format, duration_ms = _clauses_from_subtitle(sub_path)
                transcript_source = "subtitle"
                subtitle_dur_sec = round(duration_ms / 1000.0, 2) if duration_ms > 0 else 0.0
                video_dur_sec = 0.0
                if vid_path is not None and vid_path.is_file():
                    try:
                        video_dur_sec = round(max(0.0, float(self._duration_prober(str(vid_path)))), 2)
                    except Exception:  # noqa: BLE001
                        video_dur_sec = 0.0
                duration_sec = max(subtitle_dur_sec, video_dur_sec)
                long_segments = [
                    {
                        "start_ms": c["start_ms"],
                        "end_ms": c["end_ms"],
                        "duration_sec": c["duration_sec"],
                        "timecode": c["timecode"],
                        "text": c["text"],
                        "clause_ids": [c["id"]],
                    }
                    for c in clauses
                    if has_timestamps and c.get("is_long")
                ]
            else:
                config = self.store.load_config()
                if not bool(config.get("allow_asr_fallback", False)):
                    raise RuntimeError(NO_SUBTITLE_ASR_DISABLED_MSG)

                asr_target = vid_path if (vid_path is not None and vid_path.is_file()) else file_path
                transcript_source = "asr"
                subtitle_format = ""
                has_timestamps = True

                cached = self.store.get_asr_cache(asr_target, fingerprint)
                if cached is None and item.get("fingerprint") == fingerprint and item.get("clauses"):
                    cached = {
                        "duration_sec": float(item.get("duration_sec") or 0.0),
                        "clauses": item["clauses"],
                        "long_segments": item.get("long_segments") or [],
                    }

                if cached is not None:
                    duration_sec = float(cached.get("duration_sec") or 0.0)
                    clauses = [dict(c) for c in cached.get("clauses") or []]
                    long_segments = [dict(s) for s in cached.get("long_segments") or []]
                else:
                    work_hash = hashlib.sha256(
                        f"{normalize_path_key(asr_target)}|{fingerprint}".encode("utf-8")
                    ).hexdigest()[:16]
                    workdir = self.data_dir / "review_work" / work_hash
                    workdir.mkdir(parents=True, exist_ok=True)
                    sentences, words = self._transcriber(str(asr_target), str(workdir))
                    clauses, long_segments = _build_clauses_and_long_segments(sentences, words)
                    try:
                        duration_sec = float(self._duration_prober(str(asr_target)))
                    except Exception:  # noqa: BLE001
                        duration_sec = max((float(c["end"]) for c in clauses), default=0.0)
                    duration_sec = round(max(0.0, duration_sec), 2)
                    self.store.save_asr_cache(
                        asr_target,
                        fingerprint,
                        duration_sec=duration_sec,
                        clauses=clauses,
                        long_segments=long_segments,
                        sentences=sentences,
                    )

            if self._is_deleted(item_id):
                return

            # 2) 抖音严格合规扫雷（彻底移除机械语义预检，只保留客观硬事实）
            enable_compliance = bool(item.get("enable_compliance", True))
            vocab_path = self.data_dir / "vocab_rules.json"
            pinyin_path = self.data_dir / "pinyin_rules.json"
            if enable_compliance:
                compliance_hits = run_compliance_sweep(
                    clauses,
                    vocab_path=vocab_path if vocab_path.is_file() else None,
                    pinyin_path=pinyin_path if pinyin_path.is_file() else None,
                )
            else:
                for clause in clauses:
                    clause["compliance_hits"] = []
                compliance_hits = []

            self.store.update_item(
                item_id,
                status="reviewing",
                transcript_source=transcript_source,
                subtitle_format=subtitle_format,
                has_timestamps=has_timestamps,
                duration_sec=duration_sec,
                clause_count=len(clauses),
                clauses=clauses,
                long_segments=long_segments,
                compliance_hits=compliance_hits,
                quality_signals={},
            )

            if self._is_deleted(item_id):
                return

            # 3) AI 单次结构化终审（仅传客观硬事实 + 支持独立模型配置与实际模型记录）
            prompt = build_review_prompt(
                file_name=source_path.name,
                duration_sec=duration_sec,
                clauses=clauses,
                long_segments=long_segments,
                compliance_hits=compliance_hits,
                enable_compliance=enable_compliance,
            )

            config = self.store.load_config()
            raw_ai, used_provider, used_model, used_label = self._call_review_llm(prompt, config)

            final_result = parse_review_response(
                raw_ai,
                clauses=clauses,
                compliance_hits=compliance_hits,
                long_segments=long_segments,
                enable_compliance=enable_compliance,
            )
            final_result["rebuild_plan"] = normalize_rebuild_plan(
                final_result.get("rebuild_plan"),
                clauses=clauses,
                compliance_hits=compliance_hits,
                enable_compliance=enable_compliance,
            )

            if self._is_deleted(item_id):
                return

            self.store.update_item(
                item_id,
                status="done",
                result=final_result,
                used_ai_provider=used_provider,
                used_ai_model=used_model,
                used_ai_label=used_label,
                error="",
            )
        except Exception as exc:  # noqa: BLE001
            if not self._is_deleted(item_id):
                self.store.update_item(
                    item_id,
                    status="failed",
                    error=str(exc) or exc.__class__.__name__,
                )

    # ------------------------------------------------------------------
    # LLM Invocation & Available Models
    # ------------------------------------------------------------------
    def _call_review_llm(
        self,
        prompt: str,
        config: dict[str, Any] | None = None,
    ) -> tuple[Any, str, str, str]:
        """执行单次终审 AI 调用，支持终审独立模型优先 + 安全回退，并记录实际成功的模型。"""
        from agent_video import ai_fallback
        from agent_video.pipeline.ai import DEFAULT_TIMEOUT

        cfg = config if isinstance(config, dict) else self.store.load_config()
        override_provider = str(cfg.get("review_ai_provider") or "").strip().lower()
        override_model = str(cfg.get("review_ai_model") or "").strip()
        timeout = self._ai_timeout or DEFAULT_TIMEOUT
        env_ctx = self._ai_env_factory() if self._ai_env_factory else nullcontext()

        with env_ctx:
            sys_provider = (os.environ.get("PIPELINE_AI_PROVIDER") or "auto").strip().lower() or "auto"
            sys_model = (os.environ.get("PIPELINE_AI_MODEL") or "auto").strip() or "auto"

            env_keys = (
                "PIPELINE_AI_ENGINE",
                "PIPELINE_AI_PROVIDER",
                "PIPELINE_AI_MODEL",
                "PIPELINE_AI_FALLBACKS",
            )
            saved_env = {k: os.environ.get(k) for k in env_keys}
            recovered_candidate: dict[str, Any] | None = None
            prev_reporter = getattr(ai_fallback, "_reporter", None)

            def _capture_reporter(event: dict[str, Any]) -> None:
                nonlocal recovered_candidate
                if isinstance(event, dict) and event.get("status") == "recovered":
                    sel = event.get("selected")
                    if isinstance(sel, dict):
                        recovered_candidate = dict(sel)
                if callable(prev_reporter):
                    try:
                        prev_reporter(event)
                    except Exception:  # noqa: BLE001
                        pass

            eff_provider = sys_provider
            eff_model = sys_model
            model_arg = ""

            try:
                if override_provider or override_model:
                    eff_provider = override_provider or sys_provider
                    eff_model = override_model or "auto"
                    model_arg = eff_model if eff_model != "auto" else ""
                    os.environ["PIPELINE_AI_ENGINE"] = "llm"
                    os.environ["PIPELINE_AI_PROVIDER"] = eff_provider
                    os.environ["PIPELINE_AI_MODEL"] = eff_model

                    # 将系统原主模型前置到回退链中（不改写数据库），保证独立模型失败时可安全兜底
                    try:
                        existing_fb = json.loads(os.environ.get("PIPELINE_AI_FALLBACKS") or "[]")
                        if not isinstance(existing_fb, list):
                            existing_fb = []
                    except ValueError:
                        existing_fb = []

                    new_fb: list[dict[str, str]] = []
                    if sys_provider in ai_fallback.PROVIDERS:
                        sys_entry = {"provider": sys_provider, "model": sys_model or "auto"}
                        if not (sys_provider == "api" and sys_entry["model"] == "auto"):
                            if sys_entry != {"provider": eff_provider, "model": eff_model}:
                                new_fb.append(sys_entry)
                    for item in existing_fb:
                        if isinstance(item, dict) and item not in new_fb:
                            if item != {"provider": eff_provider, "model": eff_model}:
                                new_fb.append(item)
                    os.environ["PIPELINE_AI_FALLBACKS"] = json.dumps(new_fb, ensure_ascii=False)

                ai_fallback.set_reporter(_capture_reporter)
                raw_ai = self._ai_caller(model_arg, prompt, REVIEW_RESULT_SCHEMA, timeout)
            finally:
                ai_fallback.set_reporter(prev_reporter)
                for k, old_val in saved_env.items():
                    if old_val is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = old_val

            if recovered_candidate:
                used_provider = str(recovered_candidate.get("provider") or eff_provider).strip().lower()
                used_model = str(recovered_candidate.get("model") or eff_model).strip()
            else:
                used_provider = eff_provider
                used_model = eff_model

            used_label = _format_model_label(used_provider, used_model)
            return raw_ai, used_provider, used_model, used_label

    def get_available_models(self) -> dict[str, Any]:
        """返回成品终审可选模型清单与当前系统默认模型信息。"""
        info: dict[str, Any] = {}
        if callable(self._ai_models_provider):
            try:
                info = self._ai_models_provider() or {}
            except Exception:  # noqa: BLE001
                info = {}

        default_provider = str(info.get("ai_provider") or os.environ.get("PIPELINE_AI_PROVIDER") or "auto").strip().lower() or "auto"
        default_model = str(info.get("ai_model") or os.environ.get("PIPELINE_AI_MODEL") or "auto").strip() or "auto"
        default_label = _format_model_label(default_provider, default_model)

        options: list[dict[str, str]] = [
            {
                "provider": "",
                "model": "",
                "label": f"跟随系统设置（{default_label}）",
                "group": "默认",
            }
        ]
        seen: set[tuple[str, str]] = {("", "")}

        def _add_opt(provider: str, model: str, label: str, group: str) -> None:
            p = str(provider or "").strip().lower()
            m = str(model or "").strip()
            if not p or not m:
                return
            key = (p, m)
            if key in seen:
                return
            seen.add(key)
            options.append({
                "provider": p,
                "model": m,
                "label": label or _format_model_label(p, m),
                "group": group,
            })

        # 1) 系统当前主模型与备用模型
        if default_provider != "auto":
            _add_opt(default_provider, default_model, f"{default_provider} / {default_model}", "已配置")
        for fb in info.get("ai_fallbacks") or []:
            if isinstance(fb, dict):
                fb_p = str(fb.get("provider") or "").strip().lower()
                fb_m = str(fb.get("model") or "").strip()
                if fb_p and fb_m:
                    _add_opt(fb_p, fb_m, f"{fb_p} / {fb_m}", "已配置")

        # 2) 各提供方目录中的可用模型
        provider_group_names = {
            "workbuddy": "WorkBuddy",
            "antigravity": "Antigravity",
            "codex": "Codex",
            "opencode": "OpenCode",
            "api": "自定义 API",
        }
        ai_models = info.get("ai_models") if isinstance(info.get("ai_models"), dict) else {}
        for prov in ("workbuddy", "antigravity", "codex", "opencode", "api"):
            entries = ai_models.get(prov) or []
            group = provider_group_names.get(prov, prov)
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                mid = str(entry.get("id") or "").strip()
                mname = str(entry.get("name") or "").strip()
                if not mid:
                    continue
                if prov == "api" and not mid:
                    continue
                label = f"{prov} / {mid}" if (not mname or mname == mid) else f"{prov} / {mid}（{mname}）"
                _add_opt(prov, mid, label, group)

        return {
            "default_provider": default_provider,
            "default_model": default_model,
            "default_label": default_label,
            "options": options,
        }

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def get_config(self) -> dict[str, Any]:
        return self.store.load_config()

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        updated = self.store.save_config(patch)
        watcher_status = self.watcher.apply_config(updated, start_thread=True)
        return {**updated, "watcher": watcher_status}

    def status(self) -> dict[str, Any]:
        with self._state_lock:
            active_id = self._active_id
            queued_ids = list(self._queued_ids)
        active_item = self.store.get_item(active_id) if active_id else None
        items = self.store.list_items()
        counts = {
            "total": len(items),
            "done": sum(1 for i in items if i.get("status") == "done"),
            "failed": sum(1 for i in items if i.get("status") == "failed"),
            "running": sum(1 for i in items if i.get("status") in {"stabilizing", "transcribing", "reviewing"}),
            "pass": sum(1 for i in items if (i.get("result") or {}).get("verdict") == "pass"),
            "minor_fix": sum(1 for i in items if (i.get("result") or {}).get("verdict") == "minor_fix"),
            "rework": sum(1 for i in items if (i.get("result") or {}).get("verdict") == "rework"),
        }
        return {
            "config": self.store.load_config(),
            "watcher": self.watcher.status(),
            "queue_length": len(queued_ids),
            "queued_ids": queued_ids,
            "active_task": _summarize_item(active_item) if active_item else None,
            "counts": counts,
        }

    def list_reviews(self) -> dict[str, Any]:
        items = self.store.list_items()
        summaries = [_summarize_item(item) for item in items]
        counts = {
            "all": len(summaries),
            "rework": sum(1 for s in summaries if s.get("verdict") == "rework"),
            "minor_fix": sum(1 for s in summaries if s.get("verdict") == "minor_fix"),
            "pass": sum(1 for s in summaries if s.get("verdict") == "pass"),
            "running": sum(1 for s in summaries if s.get("status") in {"stabilizing", "transcribing", "reviewing"}),
            "failed": sum(1 for s in summaries if s.get("status") == "failed"),
        }
        return {"items": summaries, "counts": counts}

    def _hydrate_legacy_item(self, item: dict[str, Any]) -> dict[str, Any]:
        """对升级前的历史记录懒回填 ``video_path`` 与 ``result.rebuild_plan``，不覆盖已有数据。"""
        hydrated = dict(item)
        if not str(hydrated.get("video_path") or "").strip():
            fp_str = str(hydrated.get("file_path") or "").strip()
            if fp_str:
                fp = Path(fp_str)
                if is_supported_video(fp):
                    hydrated["video_path"] = str(fp)

        if hydrated.get("status") == "done":
            clauses = hydrated.get("clauses") or []
            if clauses:
                raw_result = hydrated.get("result")
                result = dict(raw_result) if isinstance(raw_result, dict) else {}
                existing_plan = result.get("rebuild_plan")
                has_valid_plan = isinstance(existing_plan, dict) and bool(
                    existing_plan.get("clips") or existing_plan.get("dropped")
                )
                if not has_valid_plan:
                    fallback_plan = normalize_rebuild_plan(
                        None,
                        clauses=clauses,
                        compliance_hits=hydrated.get("compliance_hits") or [],
                        enable_compliance=bool(hydrated.get("enable_compliance", True)),
                    )
                    fallback_plan["is_legacy_fallback"] = True
                    result["rebuild_plan"] = fallback_plan
                    hydrated["result"] = result
        return hydrated

    def get_detail(self, item_id: str) -> dict[str, Any]:
        item = self.store.get_item(item_id)
        if item is None:
            raise KeyError(f"终审记录不存在：{item_id}")
        return self._hydrate_legacy_item(item)

    def submit(
        self,
        paths: str | list[str] | tuple[str, ...] | None = None,
        *,
        source: str = "manual",
        enable_compliance: bool | None = None,
        force: bool = False,
        subtitle_path: str | None = None,
        video_path: str | None = None,
    ) -> dict[str, Any]:
        raw_list = [paths] if isinstance(paths, str) else list(paths or [])
        cleaned = [str(p or "").strip() for p in raw_list if str(p or "").strip()]
        explicit_sub = str(subtitle_path or "").strip()
        explicit_vid = str(video_path or "").strip()

        if not cleaned and not explicit_sub and not explicit_vid:
            raise ValueError("请提供至少一个本地字幕或视频路径")

        config = self.store.load_config()
        use_compliance = bool(config.get("enable_compliance", True)) if enable_compliance is None else bool(enable_compliance)

        submitted: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []

        # 组装待提交条目列表：[(sub_path | None, vid_path | None, raw_label)]
        pairs: list[tuple[Path | None, Path | None, str]] = []
        if explicit_sub or explicit_vid:
            sub_p = Path(explicit_sub).expanduser() if explicit_sub else None
            vid_p = Path(explicit_vid).expanduser() if explicit_vid else None
            if sub_p is not None:
                if not sub_p.is_file():
                    errors.append({"path": explicit_sub, "error": "字幕文件不存在"})
                    sub_p = None
                elif not is_supported_subtitle(sub_p):
                    errors.append({"path": explicit_sub, "error": "仅支持 .srt / .vtt / .ass / .ssa / .txt 字幕文件"})
                    sub_p = None
            if vid_p is not None:
                if not vid_p.is_file():
                    errors.append({"path": explicit_vid, "error": "视频文件不存在"})
                    vid_p = None
                elif not is_supported_video(vid_p):
                    errors.append({"path": explicit_vid, "error": "仅支持 .mp4 / .mov / .mkv 视频文件"})
                    vid_p = None
            if sub_p is not None or vid_p is not None:
                if sub_p is None and vid_p is not None:
                    sub_p = find_matching_subtitle(vid_p)
                if vid_p is None and sub_p is not None:
                    vid_p = find_matching_video(sub_p)
                pairs.append((sub_p, vid_p, explicit_sub or explicit_vid))

        for raw_path in cleaned:
            candidate = Path(raw_path).expanduser()
            if not candidate.is_file():
                errors.append({"path": raw_path, "error": "文件不存在"})
                continue
            if is_supported_subtitle(candidate):
                pairs.append((candidate, find_matching_video(candidate), raw_path))
            elif is_supported_video(candidate):
                pairs.append((find_matching_subtitle(candidate), candidate, raw_path))
            else:
                errors.append({
                    "path": raw_path,
                    "error": "仅支持字幕 (.srt/.vtt/.ass/.ssa/.txt) 或视频 (.mp4/.mov/.mkv) 文件",
                })

        for sub_p, vid_p, raw_label in pairs:
            primary = sub_p if (sub_p is not None and sub_p.is_file()) else vid_p
            if primary is None or not primary.is_file():
                errors.append({"path": raw_label, "error": "文件不存在"})
                continue
            try:
                size, mtime_ns, fingerprint = compute_file_fingerprint(primary)
            except OSError as exc:
                errors.append({"path": raw_label, "error": f"无法读取文件信息：{exc}"})
                continue

            if not force:
                existing = self.store.find_by_fingerprint(primary, fingerprint, include_failed=False)
                if existing is not None:
                    skipped.append({
                        "path": str(primary.resolve()),
                        "reason": "该版本文件已终审或正在队列中",
                        "existing_id": existing["id"],
                        "status": existing["status"],
                    })
                    continue

            record = self.store.create_item(
                file_path=primary,
                fingerprint=fingerprint,
                file_size=size,
                file_mtime_ns=mtime_ns,
                source=source,
                enable_compliance=use_compliance,
                status="stabilizing",
                subtitle_path=sub_p if (sub_p is not None and sub_p.is_file()) else None,
                video_path=vid_p if (vid_p is not None and vid_p.is_file()) else None,
                transcript_source="subtitle" if (sub_p is not None and sub_p.is_file()) else "",
                subtitle_format=sub_p.suffix.lstrip(".").lower() if (sub_p is not None and sub_p.is_file()) else "",
            )
            self._enqueue_id(record["id"])
            submitted.append(_summarize_item(record))

        if not submitted and not skipped and errors:
            raise ValueError("；".join(f"{Path(e['path']).name}: {e['error']}" for e in errors))

        return {
            "submitted": submitted,
            "skipped": skipped,
            "errors": errors,
        }

    def scan_folder(
        self,
        folder: str | None = None,
        *,
        auto_enqueue: bool = False,
        enable_compliance: bool | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        config = self.store.load_config()
        target_str = str(folder or config.get("watch_dir") or "").strip()
        if not target_str:
            raise ValueError("请先选择或配置要扫描的目录")
        target = Path(target_str).expanduser()
        if not target.is_dir():
            raise FileNotFoundError(f"目录不存在：{target_str}")

        files: list[dict[str, Any]] = []
        enqueued: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        allow_asr = bool(config.get("allow_asr_fallback", False))

        for group in group_folder_media(target):
            sub_p: Path | None = group.get("subtitle")
            vid_p: Path | None = group.get("video")
            primary = sub_p or vid_p
            if primary is None:
                continue
            try:
                size, mtime_ns, fingerprint = compute_file_fingerprint(primary)
            except OSError:
                continue
            existing = self.store.find_by_fingerprint(primary, fingerprint, include_failed=False)
            reviewed = existing is not None
            resolved_primary = str(primary.resolve())
            resolved_sub = str(sub_p.resolve()) if sub_p else ""
            resolved_vid = str(vid_p.resolve()) if vid_p else ""
            files.append({
                "path": resolved_primary,
                "name": primary.name,
                "subtitle_path": resolved_sub,
                "video_path": resolved_vid,
                "has_subtitle": bool(sub_p),
                "has_video": bool(vid_p),
                "size": size,
                "fingerprint": fingerprint,
                "reviewed": reviewed,
                "existing_id": existing["id"] if existing else None,
                "existing_verdict": (existing.get("result") or {}).get("verdict") if existing else None,
            })
            if auto_enqueue and (force or not reviewed):
                if sub_p is None and not allow_asr:
                    skipped.append({
                        "path": resolved_primary,
                        "reason": NO_SUBTITLE_ASR_DISABLED_MSG,
                        "existing_id": None,
                        "status": "skipped",
                    })
                else:
                    res = self.submit(
                        source="folder",
                        enable_compliance=enable_compliance,
                        force=force,
                        subtitle_path=resolved_sub or None,
                        video_path=resolved_vid or None,
                    )
                    enqueued.extend(res["submitted"])
                    skipped.extend(res["skipped"])

        return {
            "folder": str(target.resolve()),
            "total": len(files),
            "unreviewed": sum(1 for f in files if not f["reviewed"]),
            "files": files,
            "enqueued": enqueued,
            "skipped": skipped,
        }

    def bind_video(self, item_id: str, video_path: str) -> dict[str, Any]:
        item = self.store.get_item(item_id)
        if item is None:
            raise KeyError(f"终审记录不存在：{item_id}")
        raw = str(video_path or "").strip()
        if not raw:
            raise ValueError("请提供本地成品视频路径")
        candidate = Path(raw).expanduser()
        if not candidate.is_file():
            raise FileNotFoundError(f"视频文件不存在：{candidate}")
        if not is_supported_video(candidate):
            raise ValueError("仅支持 .mp4 / .mov / .mkv 视频文件")
        resolved = str(candidate.resolve())
        updated = self.store.update_item(item_id, video_path=resolved)
        return updated or item

    def rebuild_jianying_draft(
        self,
        item_id: str,
        *,
        clips: list[dict[str, Any]] | None = None,
        video_path: str | None = None,
        draft_name: str | None = None,
        draft_root: str | None = None,
    ) -> dict[str, Any]:
        item = self.store.get_item(item_id)
        if item is None:
            raise KeyError(f"终审记录不存在：{item_id}")
        item = self._hydrate_legacy_item(item)

        target_video_str = str(video_path or item.get("video_path") or "").strip()
        if not target_video_str:
            fp = Path(item["file_path"])
            if is_supported_video(fp) and fp.is_file():
                target_video_str = str(fp)
            else:
                sub_str = str(item.get("subtitle_path") or item.get("file_path") or "").strip()
                matched = find_matching_video(sub_str) if sub_str else None
                if matched is not None and matched.is_file():
                    target_video_str = str(matched)

        if not target_video_str:
            raise ValueError("请先绑定成品视频后再生成剪映重构草稿")

        target_video = Path(target_video_str).expanduser()
        if not target_video.is_file():
            raise FileNotFoundError(f"成品视频文件不存在：{target_video}")

        effective_clips = clips
        if effective_clips is None:
            result = item.get("result") if isinstance(item.get("result"), dict) else {}
            plan = result.get("rebuild_plan") if isinstance(result.get("rebuild_plan"), dict) else {}
            effective_clips = plan.get("clips") or []

        source_clauses = item.get("clauses") if isinstance(item.get("clauses"), list) else None
        receipt = build_jianying_rebuild_draft(
            video_path=target_video,
            clips=effective_clips,
            draft_name=draft_name,
            draft_root=draft_root,
            source_clauses=source_clauses,
        )
        self.store.update_item(
            item_id,
            video_path=str(target_video.resolve()),
            rebuilt_draft=receipt,
        )
        return receipt

    def retry(self, item_id: str, *, enable_compliance: bool | None = None) -> dict[str, Any]:
        item = self.store.get_item(item_id)
        if item is None:
            raise KeyError(f"终审记录不存在：{item_id}")
        file_path = Path(item["file_path"])
        if not file_path.is_file():
            raise FileNotFoundError(f"视频文件不存在：{file_path}")

        use_compliance = (
            bool(item.get("enable_compliance", True))
            if enable_compliance is None
            else bool(enable_compliance)
        )
        updated = self.store.update_item(
            item_id,
            status="stabilizing",
            enable_compliance=use_compliance,
            error="",
        )
        self._enqueue_id(item_id)
        return _summarize_item(updated or item)

    def delete(self, item_id: str) -> dict[str, Any]:
        with self._state_lock:
            self._deleted_ids.add(item_id)
            if item_id in self._queued_ids:
                self._queued_ids.remove(item_id)
        deleted = self.store.delete_item(item_id)
        if not deleted:
            raise KeyError(f"终审记录不存在：{item_id}")
        return {"deleted": True, "id": item_id}

    def get_video_path(self, item_id: str) -> Path:
        item = self.store.get_item(item_id)
        if item is None:
            raise KeyError(f"终审记录不存在：{item_id}")
        vid_str = str(item.get("video_path") or "").strip()
        if vid_str:
            vid_path = Path(vid_str).expanduser()
            if vid_path.is_file():
                return vid_path
        path = Path(item["file_path"])
        if is_supported_video(path) and path.is_file():
            return path
        raise FileNotFoundError("尚未绑定可用的成品视频文件")

    def open_folder(self, item_id: str) -> dict[str, Any]:
        """仅针对已记录的成品视频，在系统资源管理器中定位文件。"""
        item = self.store.get_item(item_id)
        if item is None:
            raise KeyError(f"终审记录不存在：{item_id}")
        file_path = Path(item["file_path"])
        folder = file_path.parent
        if not file_path.exists() and not folder.is_dir():
            raise FileNotFoundError(f"视频文件及其目录不存在：{file_path}")

        if sys.platform == "win32":
            if file_path.is_file():
                subprocess.Popen(["explorer", "/select,", str(file_path)])
            else:
                os.startfile(str(folder))  # type: ignore[attr-defined]  # noqa: S606
        elif sys.platform == "darwin":
            if file_path.is_file():
                subprocess.run(["open", "-R", str(file_path)], check=False, timeout=30)
            else:
                subprocess.run(["open", str(folder)], check=False, timeout=30)
        else:
            subprocess.run(["xdg-open", str(folder)], check=False, timeout=30)

        return {"opened": True, "path": str(file_path), "folder": str(folder)}
