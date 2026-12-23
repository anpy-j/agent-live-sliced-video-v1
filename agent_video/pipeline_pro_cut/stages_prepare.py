# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）上游阶段：S1 共享缓存转写、S2 规则粗筛、S3 女装量化评分与共享缓存。"""
from __future__ import annotations

import copy
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock
from typing import Any, Callable

from .. import filler_rules
from ..ai_fallback import response_check
from ..pinyin_rules import load_rules as load_pinyin_rules
from ..pipeline import asr as asr_mod
from ..pipeline.errors import AIReturnError, AsrError, RuleFilterEmpty
from ..pipeline.filter import filter_clauses
from ..pipeline.judge_progress import progress_writer
from ..pipeline.run import (
    DEFAULT_JUDGE_BATCH,
    DEFAULT_JUDGE_CONCURRENCY,
    DEFAULT_JUDGE_RETRIES,
    _default_asr,
    _judge_batches,
)
from ..pipeline.split import DEFAULT_MAX_DURATION, DEFAULT_MIN_DURATION, split_clauses
from ..pipeline.units import DEFAULT_MERGE_MAX, DEFAULT_MERGE_MIN, DEFAULT_SILENCE_GAP, build_units
from ..s1_cache import direct_input_key, seal_direct_snapshot
from . import cache
from .config import StageCallback, ai_config_snapshot, dump_json, emit
from .prompts import (
    PRO_CUT_DECISION_SCHEMA,
    PRO_CUT_ISOLATED_MIN_INFO_GAIN,
    build_pro_cut_judge_prompt,
    is_empty_praise,
    is_incomplete_fragment,
    is_visual_deictic_without_entity,
    validate_pro_cut_decisions,
)


def run_s1_with_cache(media: str,
                      workdir: str,
                      shared_dir: Path,
                      *,
                      max_duration: float = DEFAULT_MAX_DURATION,
                      min_duration: float = DEFAULT_MIN_DURATION,
                      asr_backend: str | None = None,
                      asr_model: str | None = None,
                      transcript: tuple[list[dict], list[dict]] | None = None,
                      asr_fn: Callable[..., tuple[list[dict], list[dict], float]] | None = None,
                      virtual_timeline: Any | None = None,
                      force_refresh_s1: bool = False,
                      on_stage: StageCallback | None = None
                      ) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict] | None, dict[str, Any]]:
    """执行爆款精剪 S1：优先命中 shared/s1/（支持 timeline 与 direct），跳过重复 ASR。"""
    ws = Path(workdir)
    timeline_path = ws / "timeline.json"
    clauses_path = ws / "clauses.json"
    source_name = virtual_timeline.title if virtual_timeline is not None else media

    s1_status: dict[str, Any] = {"hit": False, "mode": "timeline" if virtual_timeline is not None else "direct"}
    direct_key = (
        direct_input_key(media, asr_backend, asr_model, max_duration, min_duration)
        if virtual_timeline is None and os.path.isfile(media) else None
    )
    timeline_key: str | None = None

    # 1) 尝试命中共享缓存
    cached: dict[str, Any] | None = None
    reused_source: str | None = None
    if not force_refresh_s1 and transcript is None and asr_fn is None:
        if virtual_timeline is not None:
            timeline_key, cached, reused_source = cache.load_s1_timeline(shared_dir, ws, virtual_timeline)
            s1_status["key"] = timeline_key
        elif direct_key is not None:
            s1_status["key"] = direct_key
            cached, cached_path = cache.load_s1_direct(shared_dir, direct_key)
            if cached_path is not None:
                reused_source = str(cached_path)

    if cached is not None:
        emit(on_stage, "asr", "start", "命中爆款精剪 S1 共享缓存，复用已有转写与子句切分")
        timeline = copy.deepcopy(cached)
        timeline["source"] = source_name
        clauses = timeline["clauses"]
        words = timeline.get("words") or filler_rules.load_words(workdir, clauses)
        if words:
            timeline["words"] = words
        dump_json(timeline_path, timeline)
        dump_json(clauses_path, timeline)
        s1_status.update({"hit": True, "source": reused_source})
        emit(on_stage, "asr", "done", f"命中 S1 共享缓存，跳过 ASR，复用 {len(clauses)} 个子句")
        return timeline, clauses, words, s1_status

    # 2) 缓存未命中或显式提供 transcript/asr_fn：执行转写并沉淀至 shared/s1/
    emit(on_stage, "asr", "start", "语音转写与子句切分")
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
            sentences, words = asr_mod.transcribe(virtual_wav, workdir, backend=asr_backend, model=asr_model)
            duration = virtual_timeline.total_duration
    else:
        if transcript is not None:
            sentences, words = transcript
            duration = max([float(w["e"]) for w in words] + [0.0])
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
            "words": words,
        }
    else:
        timeline = {
            "source": media,
            "duration": round(float(duration), 3),
            "clauses": clauses,
            "words": words,
        }
        if direct_key is not None:
            seal_direct_snapshot(timeline, direct_key)

    dump_json(timeline_path, timeline)
    dump_json(clauses_path, timeline)

    # 写入 shared/s1/ 供后续同素材爆款精剪任务复用
    if virtual_timeline is not None:
        if timeline_key is None:
            from .. import s1_cache
            timeline_key = s1_cache.input_key(virtual_timeline, "v1")
        saved_path = cache.save_s1_timeline(shared_dir, ws, timeline_key, timeline)
        s1_status.update({"key": timeline_key, "saved_to": str(saved_path)})
    elif direct_key is not None:
        saved_path = cache.save_s1_direct(shared_dir, direct_key, timeline)
        s1_status.update({"key": direct_key, "saved_to": str(saved_path)})

    emit(on_stage, "asr", "done", f"切出 {len(clauses)} 个子句并沉淀至 shared/s1/")
    return timeline, clauses, words, s1_status


def run_s2_filter(clauses: list[dict[str, Any]],
                  workdir: str,
                  source_name: str,
                  duration: float,
                  *,
                  min_duration: float = DEFAULT_MIN_DURATION,
                  pinyin_enabled: bool = True,
                  on_stage: StageCallback | None = None
                  ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    emit(on_stage, "filter", "start", "爆款精剪 规则粗筛（违禁/价格/尺码/库存/品牌/去重）")
    pinyin_snapshot = load_pinyin_rules() if pinyin_enabled else {"revision": "disabled", "rules": []}
    dump_json(os.path.join(workdir, "pinyin-rules.snapshot.json"), pinyin_snapshot)
    filter_clauses(clauses, min_duration=min_duration, pinyin_rules=pinyin_snapshot)
    dump_json(
        os.path.join(workdir, "clauses.filtered.json"),
        {"source": source_name, "duration": duration, "clauses": clauses},
    )
    usable = [c for c in clauses if c.get("usable")]
    if not usable:
        raise RuleFilterEmpty(f"S2 规则筛后无可用子句（共 {len(clauses)} 条全部被剔除）")
    emit(on_stage, "filter", "done", f"规则筛后剩 {len(usable)}/{len(clauses)} 条可用子句")
    return usable, pinyin_snapshot


def _judge_batch_once(call_fn: Callable, model: str, batch: list[dict[str, Any]],
                      product_name: str | None, timeout: int) -> dict[int, dict[str, Any]]:
    members = [clause for unit in batch for clause in unit["members"]]
    with response_check(lambda data: validate_pro_cut_decisions(data, members)):
        data = call_fn(model, build_pro_cut_judge_prompt(batch, product_name), PRO_CUT_DECISION_SCHEMA, timeout)
    return validate_pro_cut_decisions(data, members)


def _run_judge_batches(call_fn: Callable, model: str, batches: list[list[dict[str, Any]]],
                       product_name: str | None, timeout: int,
                       concurrency: int = DEFAULT_JUDGE_CONCURRENCY,
                       retries: int = DEFAULT_JUDGE_RETRIES,
                       on_batch: Any = None) -> tuple[dict[int, dict[str, Any]], int]:
    attempts = 0
    lock = Lock()

    def run_batch(batch: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
        nonlocal attempts
        checkpoint_key = None
        if hasattr(on_batch, "lookup") and model != "auto":
            from ..ai_contract import json_prompt
            checkpoint_key = on_batch.key(
                model,
                json_prompt(build_pro_cut_judge_prompt(batch, product_name), PRO_CUT_DECISION_SCHEMA),
                PRO_CUT_DECISION_SCHEMA,
            )
            with lock:
                cached = on_batch.lookup(checkpoint_key)
            if cached is not None:
                members = [clause for unit in batch for clause in unit["members"]]
                try:
                    result = validate_pro_cut_decisions({"decisions": cached}, members)
                except AIReturnError:
                    pass
                else:
                    with lock:
                        on_batch(result)
                    return result
        last: AIReturnError | None = None
        for _ in range(retries + 1):
            try:
                result = _judge_batch_once(call_fn, model, batch, product_name, timeout)
                with lock:
                    attempts += 1
                    if on_batch is not None:
                        if checkpoint_key is not None:
                            on_batch.store(checkpoint_key, result)
                        on_batch(result)
                return result
            except AIReturnError as exc:
                if getattr(exc, "fallback_exhausted", False):
                    raise
                last = exc
                with lock:
                    attempts += 1
        raise last  # type: ignore[misc]

    decisions: dict[int, dict[str, Any]] = {}
    if concurrency <= 1 or len(batches) <= 1:
        for batch in batches:
            decisions.update(run_batch(batch))
        return decisions, attempts
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [executor.submit(run_batch, batch) for batch in batches]
        for future in futures:
            decisions.update(future.result())
    return decisions, attempts


def postprocess_pro_cut_decisions(
    decisions: dict[int, dict[str, Any]],
    units: list[dict[str, Any]],
    *,
    isolated_min_info_gain: int = PRO_CUT_ISOLATED_MIN_INFO_GAIN,
) -> dict[int, dict[str, Any]]:
    """S3 后处理：基于句单元上下文拦截孤立残句、无实体看画面指代句与低信息孤立碎片。

    - 同单元内连续相邻的多条 usable 子句会合并成一个完整句候选，不被按单句孤立误杀；
      但合并后的整段若仍是残句或纯看画面指代句，仍予剔除。
    - 孤立（同单元内无连续 usable 邻句）的子句必须满足完整语义且 ``information_gain >= isolated_min_info_gain``。
    """
    updated = copy.deepcopy(decisions)
    for unit in units:
        members = unit.get("members") or []
        runs: list[list[dict[str, Any]]] = []
        current_run: list[dict[str, Any]] = []
        for clause in members:
            cid = int(clause["id"])
            dec = updated.get(cid)
            if not dec or not dec.get("usable"):
                if current_run:
                    runs.append(current_run)
                    current_run = []
                continue
            if current_run:
                gap = float(clause["start"]) - float(current_run[-1]["end"])
                if not (-1e-6 <= gap < DEFAULT_SILENCE_GAP - 1e-9):
                    runs.append(current_run)
                    current_run = []
            current_run.append(clause)
        if current_run:
            runs.append(current_run)

        for run in runs:
            combined_text = "".join(str(c.get("text") or "") for c in run).strip()
            if len(run) == 1:
                cid = int(run[0]["id"])
                dec = updated[cid]
                info_gain = int(dec.get("information_gain", 0))
                reject_reason = ""
                if is_visual_deictic_without_entity(combined_text):
                    reject_reason = "无实体看画面指代句后处理剔除"
                elif is_incomplete_fragment(combined_text):
                    reject_reason = "孤立无谓语残句后处理剔除"
                elif is_empty_praise(combined_text) or info_gain < isolated_min_info_gain:
                    reject_reason = f"孤立低信息片段（information_gain={info_gain}）后处理剔除"
                if reject_reason:
                    dec["usable"] = False
                    dec["reason"] = (str(dec.get("reason") or "").strip() + f"；{reject_reason}").strip("；")
            else:
                reject_reason = ""
                if is_visual_deictic_without_entity(combined_text):
                    reject_reason = "无实体看画面指代段后处理剔除"
                elif is_incomplete_fragment(combined_text):
                    reject_reason = "不完整残句段后处理剔除"
                elif max(int(updated[int(c["id"])].get("information_gain", 0)) for c in run) <= 2:
                    reject_reason = "整段低信息碎片后处理剔除"
                if reject_reason:
                    for clause in run:
                        dec = updated[int(clause["id"])]
                        dec["usable"] = False
                        dec["reason"] = (str(dec.get("reason") or "").strip() + f"；{reject_reason}").strip("；")
    return updated


def run_s3_judge(clauses: list[dict[str, Any]],
                 workdir: str,
                 shared_dir: Path,
                 source_name: str,
                 duration: float,
                 pinyin_snapshot: dict[str, Any],
                 *,
                 call_fn: Callable,
                 model: str,
                 product_name: str | None = None,
                 ai_timeout: int = 300,
                 merge_min: float = DEFAULT_MERGE_MIN,
                 merge_max: float = DEFAULT_MERGE_MAX,
                 judge_batch: int = DEFAULT_JUDGE_BATCH,
                 judge_concurrency: int = DEFAULT_JUDGE_CONCURRENCY,
                 judge_retries: int = DEFAULT_JUDGE_RETRIES,
                 force_refresh_s3: bool = False,
                 timeline_extra: dict[str, Any] | None = None,
                 on_stage: StageCallback | None = None
                 ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, dict[str, Any]]:
    """执行爆款精剪 S3：优先命中 shared/s3/；强刷/重跑时先清 judge.checkpoint.json 并绕过旧缓存。"""
    usable = [c for c in clauses if c.get("usable")]
    if not usable:
        raise RuleFilterEmpty("S2 数据中没有可供 AI 判定的子句")

    ai_cfg = ai_config_snapshot(model)
    fingerprint = cache.s3_cache_key(
        clauses, pinyin_snapshot, product_name, ai_cfg,
        merge_min=merge_min, merge_max=merge_max,
    )
    units = build_units(clauses, merge_min=merge_min, merge_max=merge_max, silence_gap=DEFAULT_SILENCE_GAP)

    s3_status: dict[str, Any] = {
        "hit": False,
        "fingerprint": fingerprint,
        "refreshed": bool(force_refresh_s3),
        "schema_version": cache.S3_SCHEMA_VERSION,
    }

    if force_refresh_s3:
        cache.clear_judge_checkpoint(workdir)

    decisions: dict[int, dict[str, Any]] | None = None
    hit_path: Path | None = None
    if not force_refresh_s3:
        decisions, hit_path = cache.load_s3_cache(shared_dir, fingerprint, usable, validate_pro_cut_decisions)

    judge_calls = 0
    if decisions is not None:
        decisions = postprocess_pro_cut_decisions(decisions, units)
        emit(on_stage, "judge", "start", f"命中爆款精剪 S3 共享缓存（{len(usable)} 条子句），跳过 LLM 重跑")
        s3_status.update({"hit": True, "path": str(hit_path)})
        writer = progress_writer(workdir)
        writer(decisions)
    else:
        batches = list(_judge_batches(units, judge_batch))
        refresh_note = "（强制刷新，已清理旧断点并绕过 shared/s3/）" if force_refresh_s3 else ""
        emit(
            on_stage, "judge", "start",
            f"爆款精剪 女装语义评分判定（{len(usable)} 条子句 / {len(units)} 个句单元 / {len(batches)} 批）{refresh_note}",
        )
        decisions, judge_calls = _run_judge_batches(
            call_fn, model, batches, product_name, ai_timeout,
            judge_concurrency, judge_retries, on_batch=progress_writer(workdir),
        )
        decisions = postprocess_pro_cut_decisions(decisions, units)
        saved_path = cache.save_s3_cache(
            shared_dir, fingerprint, decisions,
            meta={"product_name": product_name or "", "ai": ai_cfg},
        )
        s3_status["path"] = str(saved_path)

    for clause in usable:
        dec = decisions[clause["id"]]
        clause["usable"] = bool(dec["usable"])
        clause["hook_strength"] = int(dec["hook_strength"])
        clause["information_gain"] = int(dec["information_gain"])
        clause["pain_point"] = str(dec["pain_point"])
        clause["asr_reliable"] = bool(dec["asr_reliable"])
        clause["reason"] = str(dec["reason"])
        clause.pop("order", None)

    timeline = {"source": source_name, "duration": duration, "clauses": clauses, **(timeline_extra or {})}
    dump_json(os.path.join(workdir, "timeline.json"), timeline)
    dump_json(
        os.path.join(workdir, "clauses.judged.json"),
        {"source": source_name, "duration": duration, "clauses": usable, "s3_cache": s3_status},
    )

    judged = [c for c in clauses if c.get("usable")]
    if not judged:
        raise AIReturnError("爆款精剪 S3 判定后没有任何可用子句")

    cache_label = "（命中 shared/s3/ 缓存）" if s3_status["hit"] else "（已写入 shared/s3/）"
    emit(on_stage, "judge", "done", f"爆款精剪 判定后剩 {len(judged)}/{len(usable)} 条可用子句 {cache_label}")
    return judged, units, judge_calls, s3_status
