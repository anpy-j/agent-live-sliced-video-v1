# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）上游阶段：S1 共享缓存转写、S2 规则粗筛、一洗全文粗捞（pro-cut-wash1-v9 共享缓存）。"""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any, Callable

from .. import filler_rules
from ..ai_fallback import response_check
from ..pinyin_rules import load_rules as load_pinyin_rules
from ..pipeline import asr as asr_mod
from ..pipeline.errors import AIReturnError, AsrError, RuleFilterEmpty
from ..pipeline.filter import filter_clauses
from ..pipeline.run import DEFAULT_JUDGE_RETRIES, _default_asr
from ..pipeline.split import DEFAULT_MAX_DURATION, DEFAULT_MIN_DURATION, split_clauses
from ..pipeline_versions import PRO_CUT_DEFAULT_TARGET
from ..s1_cache import direct_input_key, seal_direct_snapshot
from . import cache
from .compliance import filter_compliant_clauses
from .config import StageCallback, ai_config_snapshot, dump_json, emit
from .selection import WASH1_REJECT_REASON, repair_swiss_cheese_pool
from .prompts import (
    WASH1_CHUNK_MAX_CHARS,
    WASH1_CHUNK_OVERLAP_CLAUSES,
    WASH1_SCHEMA,
    WASH1_SINGLE_PASS_MAX_CHARS,
    build_wash1_prompt,
    build_wash1_refill_prompt,
    format_clauses_compact,
    resolve_wash1_pool_target,
    split_clauses_into_chunks,
    validate_wash1_response,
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


def _call_wash1_chunk(call_fn: Callable,
                      model: str,
                      chunk: list[dict[str, Any]],
                      *,
                      product_name: str | None,
                      chunk_index: int,
                      chunk_total: int,
                      target_seconds: tuple[float, float] = PRO_CUT_DEFAULT_TARGET,
                      target_pool_seconds: tuple[int, int] | None = None,
                      timeout: int,
                      retries: int) -> tuple[dict[str, Any], int]:
    prompt = build_wash1_prompt(
        chunk,
        product_name=product_name,
        chunk_index=chunk_index,
        chunk_total=chunk_total,
        target_seconds=target_seconds,
        target_pool_seconds=target_pool_seconds,
    )
    attempts = 0
    last_err: AIReturnError | None = None
    for _ in range(max(0, retries) + 1):
        attempts += 1
        try:
            with response_check(lambda data: validate_wash1_response(data, chunk, product_name=product_name)):
                raw = call_fn(model, prompt, WASH1_SCHEMA, timeout)
            validated = validate_wash1_response(raw, chunk, product_name=product_name)
            return validated, attempts
        except AIReturnError as exc:
            if getattr(exc, "fallback_exhausted", False):
                raise
            last_err = exc
    raise last_err  # type: ignore[misc]


def run_s3_wash1(clauses: list[dict[str, Any]],
                 workdir: str,
                 shared_dir: Path,
                 source_name: str,
                 duration: float,
                 pinyin_snapshot: dict[str, Any],
                 *,
                 call_fn: Callable,
                 model: str,
                 product_name: str | None = None,
                 target_seconds: tuple[float, float] = PRO_CUT_DEFAULT_TARGET,
                 ai_timeout: int = 300,
                 judge_retries: int = DEFAULT_JUDGE_RETRIES,
                 force_refresh_s3: bool = False,
                 single_pass_max_chars: int = WASH1_SINGLE_PASS_MAX_CHARS,
                 chunk_max_chars: int = WASH1_CHUNK_MAX_CHARS,
                 overlap_clauses: int = WASH1_CHUNK_OVERLAP_CLAUSES,
                 timeline_extra: dict[str, Any] | None = None,
                 on_stage: StageCallback | None = None
                 ) -> tuple[list[dict[str, Any]], dict[str, Any], int, dict[str, Any]]:
    """执行爆款精剪 一洗｜全文粗捞（对应 judge 阶段，缓存 schema 为 pro-cut-wash1-v9）。"""
    s2_usable = sorted(
        [c for c in clauses if c.get("usable")],
        key=lambda c: (float(c["start"]), float(c["end"]), int(c["id"])),
    )
    if not s2_usable:
        raise RuleFilterEmpty("S2 数据中没有可供一洗全文粗捞的可用子句")

    # 爆款精剪轻量确定性合规二次过滤（在进入一洗前拦截 S2 漏网的大牌谐音/同音价格券/极限词）
    usable, compliance_blocked = filter_compliant_clauses(s2_usable)
    blocked_reason_by_id = {item["id"]: item["reason"] for item in compliance_blocked}
    for clause in s2_usable:
        cid = int(clause["id"])
        if cid in blocked_reason_by_id:
            clause["usable"] = False
            clause["reason"] = f"爆款精剪合规二次过滤：{blocked_reason_by_id[cid]}"
    if not usable:
        raise RuleFilterEmpty("爆款精剪合规二次过滤后没有可供一洗的可用子句")

    target_pool_seconds = resolve_wash1_pool_target(target_seconds)
    ai_cfg = ai_config_snapshot(model)
    fingerprint = cache.wash1_cache_key(
        clauses, pinyin_snapshot, product_name, ai_cfg,
        target_pool_seconds=target_pool_seconds,
    )
    s3_status: dict[str, Any] = {
        "hit": False,
        "fingerprint": fingerprint,
        "refreshed": bool(force_refresh_s3),
        "schema_version": cache.WASH1_SCHEMA_VERSION,
    }

    if force_refresh_s3:
        cache.clear_judge_checkpoint(workdir)

    wash1_result: dict[str, Any] | None = None
    hit_path: Path | None = None
    if not force_refresh_s3:
        wash1_result, hit_path = cache.load_wash1_cache(
            shared_dir,
            fingerprint,
            usable,
            lambda data, valid: validate_wash1_response(data, valid, product_name=product_name),
        )

    ai_calls = 0
    if wash1_result is not None:
        emit(
            on_stage, "judge", "start",
            f"命中爆款精剪 一洗共享缓存（{len(usable)} 条 S2 子句 → {len(wash1_result['selected_ids'])} 条干货池），跳过 LLM 重跑",
        )
        s3_status.update({"hit": True, "path": str(hit_path)})
        wash1_result["chunk_count"] = int(wash1_result.get("chunk_count") or 1)
    else:
        chunks = split_clauses_into_chunks(
            usable,
            single_pass_max_chars=single_pass_max_chars,
            chunk_max_chars=chunk_max_chars,
            overlap_clauses=overlap_clauses,
        )
        total_chars = len(format_clauses_compact(usable))
        refresh_note = "（强制刷新，已绕过 shared/s3/ 旧缓存）" if force_refresh_s3 else ""
        emit(
            on_stage, "judge", "start",
            f"爆款精剪 一洗全文粗捞（{len(usable)} 条 S2 子句 / {total_chars} 字 / {len(chunks)} 块）{refresh_note}",
        )

        chunk_results: list[dict[str, Any]] = []
        for idx, chunk in enumerate(chunks):
            res, calls = _call_wash1_chunk(
                call_fn,
                model,
                chunk,
                product_name=product_name,
                chunk_index=idx,
                chunk_total=len(chunks),
                target_seconds=target_seconds,
                target_pool_seconds=target_pool_seconds,
                timeout=ai_timeout,
                retries=judge_retries,
            )
            ai_calls += calls
            chunk_results.append(res)

        # 合并多块结果：严格校验 ID 100% 来自 S2 合法池、去重并恢复原文时间序
        usable_by_id = {int(c["id"]): c for c in usable}
        order_rank = {int(c["id"]): i for i, c in enumerate(usable)}
        merged_ids: list[int] = []
        seen_ids: set[int] = set()
        merged_points: list[str] = []
        seen_points: set[str] = set()
        dropped_invalid: list[Any] = []
        summaries: list[str] = []
        product_votes: dict[str, int] = {}

        for res in chunk_results:
            mp = str(res.get("main_product") or "").strip()
            if mp:
                product_votes[mp] = product_votes.get(mp, 0) + 1
            for pt in res.get("core_selling_points") or []:
                if pt and pt not in seen_points:
                    seen_points.add(pt)
                    merged_points.append(pt)
            for cid in res.get("selected_ids") or []:
                if cid in usable_by_id and cid not in seen_ids:
                    seen_ids.add(cid)
                    merged_ids.append(cid)
            dropped_invalid.extend(res.get("dropped_invalid_ids") or [])
            if res.get("summary"):
                summaries.append(str(res["summary"]))

        merged_ids.sort(key=lambda cid: order_rank[cid])
        if not merged_ids:
            raise AIReturnError("一洗全文粗捞合并后没有任何合法的 S2 子句")

        if product_name and str(product_name).strip():
            final_product = str(product_name).strip()
        else:
            final_product = max(product_votes.items(), key=lambda kv: (kv[1], len(kv[0])))[0]

        pool_seconds = round(
            sum(max(0.0, float(usable_by_id[cid]["end"]) - float(usable_by_id[cid]["start"])) for cid in merged_ids),
            3,
        )

        # 极端低召回保底补捞：仅当首轮池子跌破极端保底线（<45s 且明显低于 S2 合规语音 30%）时才触发 1 次轻量补捞，绝不强行灌水凑大池
        s2_total_dur = round(
            sum(max(0.0, float(c["end"]) - float(c["start"])) for c in usable), 3,
        )
        target_min = min(float(target_seconds[0]), float(target_seconds[1]))
        refill_threshold = min(45.0, max(25.0, target_min * 0.85), s2_total_dur * 0.30)
        refill_triggered = False
        refill_added_ids: list[int] = []
        if pool_seconds < refill_threshold - 1e-6 and s2_total_dur > pool_seconds * 1.5 + 1e-6:
            remaining_s2 = [c for c in usable if int(c["id"]) not in seen_ids]
            if remaining_s2:
                refill_triggered = True
                refill_chunks = split_clauses_into_chunks(
                    remaining_s2,
                    single_pass_max_chars=single_pass_max_chars,
                    chunk_max_chars=chunk_max_chars,
                    overlap_clauses=0,
                )
                refill_candidates = refill_chunks[0] if refill_chunks else remaining_s2
                needed_sec = max(25.0, min(60.0, refill_threshold * 1.6 - pool_seconds))
                emit(
                    on_stage, "judge", "start",
                    f"一洗首轮召回偏低（{pool_seconds:.1f}s / S2 {s2_total_dur:.1f}s），触发低召回自动补捞（{len(refill_candidates)} 句未选池）",
                )
                refill_prompt = build_wash1_refill_prompt(
                    refill_candidates,
                    main_product=final_product,
                    core_selling_points=merged_points[:5],
                    current_pool_seconds=pool_seconds,
                    needed_seconds=needed_sec,
                )
                try:
                    with response_check(
                        lambda data: validate_wash1_response(data, refill_candidates, product_name=final_product)
                    ):
                        raw_refill = call_fn(model, refill_prompt, WASH1_SCHEMA, ai_timeout)
                    ai_calls += 1
                    refill_res = validate_wash1_response(
                        raw_refill, refill_candidates, product_name=final_product,
                    )
                    for cid in refill_res.get("selected_ids") or []:
                        if cid in usable_by_id and cid not in seen_ids:
                            seen_ids.add(cid)
                            merged_ids.append(cid)
                            refill_added_ids.append(cid)
                    for pt in refill_res.get("core_selling_points") or []:
                        if pt and pt not in seen_points:
                            seen_points.add(pt)
                            merged_points.append(pt)
                    dropped_invalid.extend(refill_res.get("dropped_invalid_ids") or [])
                    if refill_res.get("summary"):
                        summaries.append(f"补捞：{refill_res['summary']}")
                    merged_ids.sort(key=lambda cid: order_rank[cid])
                except Exception as exc:
                    emit(on_stage, "judge", "start", f"一洗低召回补捞异常，已优雅降级保留首轮结果：{exc}")

        # 瑞士奶酪桥接修复：自动补齐 b-a==2 且源间隔 <=2.5s 的中间干净子句，避免 Wash 2 拿到断层残句
        merged_ids, swiss_bridged_ids = repair_swiss_cheese_pool(merged_ids, usable, max_gap=2.5)
        pool_seconds = round(
            sum(max(0.0, float(usable_by_id[cid]["end"]) - float(usable_by_id[cid]["start"])) for cid in merged_ids),
            3,
        )
        wash1_result = {
            "main_product": final_product,
            "core_selling_points": merged_points[:5] or ["核心面料与版型卖点"],
            "selected_ids": merged_ids,
            "summary": "；".join(summaries),
            "pool_seconds": pool_seconds,
            "chunk_count": len(chunks),
            "dropped_invalid_ids": dropped_invalid,
            "refill_triggered": refill_triggered,
            "refill_added_ids": refill_added_ids,
            "swiss_bridged_ids": swiss_bridged_ids,
        }
        saved_path = cache.save_wash1_cache(
            shared_dir,
            fingerprint,
            wash1_result,
            meta={
                "product_name": product_name or "",
                "ai": ai_cfg,
                "chunk_count": len(chunks),
                "target_pool_seconds": [target_pool_seconds[0], target_pool_seconds[1]],
            },
        )
        s3_status["path"] = str(saved_path)

    selected_set = set(wash1_result["selected_ids"])
    for clause in usable:
        cid = int(clause["id"])
        if cid in selected_set:
            clause["usable"] = True
            clause["reason"] = "一洗入选高价值干货池"
        else:
            clause["usable"] = False
            clause["reason"] = WASH1_REJECT_REASON
        clause.pop("order", None)

    wash1_meta = {
        "schema_version": cache.WASH1_SCHEMA_VERSION,
        "main_product": wash1_result["main_product"],
        "core_selling_points": list(wash1_result["core_selling_points"]),
        "selected_ids": list(wash1_result["selected_ids"]),
        "pool_count": len(wash1_result["selected_ids"]),
        "pool_seconds": wash1_result["pool_seconds"],
        "target_pool_seconds": [target_pool_seconds[0], target_pool_seconds[1]],
        "input_usable_count": len(usable),
        "s2_usable_count": len(s2_usable),
        "compliance_blocked_count": len(compliance_blocked),
        "compliance_blocked_ids": [item["id"] for item in compliance_blocked],
        "chunk_count": int(wash1_result.get("chunk_count") or 1),
        "summary": wash1_result.get("summary") or "",
        "dropped_invalid_ids": list(wash1_result.get("dropped_invalid_ids") or []),
        "refill_triggered": bool(wash1_result.get("refill_triggered", False)),
        "refill_added_ids": list(wash1_result.get("refill_added_ids") or []),
        "swiss_bridged_ids": list(wash1_result.get("swiss_bridged_ids") or []),
    }

    timeline = {
        "source": source_name,
        "duration": duration,
        "clauses": clauses,
        "wash1": wash1_meta,
        **(timeline_extra or {}),
    }
    dump_json(os.path.join(workdir, "timeline.json"), timeline)
    dump_json(
        os.path.join(workdir, "clauses.judged.json"),
        {
            "source": source_name,
            "duration": duration,
            "clauses": usable,
            "wash1": wash1_meta,
            "s3_cache": s3_status,
        },
    )

    judged = [c for c in usable if c.get("usable")]
    if not judged:
        raise AIReturnError("爆款精剪一洗全文粗捞后没有任何可用子句")

    cache_label = "（命中 shared/s3/ 缓存）" if s3_status["hit"] else "（已写入 shared/s3/）"
    emit(
        on_stage, "judge", "done",
        f"一洗全文粗捞完成：{len(judged)}/{len(usable)} 条入选干货池（{wash1_meta['pool_seconds']:.1f}s，"
        f"主品：{wash1_meta['main_product']}）{cache_label}",
    )
    return judged, wash1_meta, ai_calls, s3_status


# 兼容名称别名
run_s3_judge = run_s3_wash1
