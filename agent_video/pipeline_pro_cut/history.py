# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）同素材防撞车历史记录（shared/edit_history.json）。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..pipeline_versions import PRO_CUT_DEFAULT_TARGET

_LOCK = threading.RLock()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def history_path(shared_dir: Path) -> Path:
    return Path(shared_dir) / "edit_history.json"


def load_edit_history(shared_dir: Path) -> list[dict[str, Any]]:
    path = history_path(shared_dir)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        entries = data.get("entries") if isinstance(data, dict) else None
        if isinstance(entries, list):
            return [e for e in entries if isinstance(e, dict)]
    except (OSError, ValueError, TypeError):
        return []
    return []


def filter_entries_by_schema(entries: list[dict[str, Any]],
                             schema_version: str | None) -> list[dict[str, Any]]:
    """仅保留与当前 Wash1 schema_version 一致的历史记录，避免旧版测试记录污染新版首剪。"""
    if not entries:
        return []
    target = str(schema_version or "").strip()
    if not target:
        return list(entries)
    return [e for e in entries if str(e.get("schema_version") or "").strip() == target]


def filter_entries_excluding_job(entries: list[dict[str, Any]],
                               exclude_job_id: str | None) -> list[dict[str, Any]]:
    """排除与当前 job_id 相同的历史条目，防止任务重启或重跑时触发自我防撞车。"""
    if not entries:
        return []
    excluded = str(exclude_job_id or "").strip()
    if not excluded:
        return list(entries)
    return [e for e in entries if str(e.get("job_id") or "").strip() != excluded]


def record_edit_history(shared_dir: Path, *,
                        job_id: str,
                        angle: str,
                        hook_ids: list[int],
                        ordered_ids: list[int],
                        hook_member_ids: list[int] | None = None,
                        ordered_member_ids: list[int] | None = None,
                        schema_version: str | None = None) -> dict[str, Any]:
    """原子写入本次爆款精剪成片编排记录到 shared/edit_history.json（按 job_id 幂等覆盖 + schema_version 隔离）。"""
    clean_job_id = str(job_id).strip()
    entry = {
        "job_id": clean_job_id,
        "created_at": _utc_now(),
        "angle": str(angle),
        "hook_ids": [int(x) for x in hook_ids],
        "hook_member_ids": [int(x) for x in (hook_member_ids if hook_member_ids is not None else hook_ids)],
        "ordered_ids": [int(x) for x in ordered_ids],
        "ordered_member_ids": [int(x) for x in (ordered_member_ids if ordered_member_ids is not None else ordered_ids)],
    }
    if schema_version and str(schema_version).strip():
        entry["schema_version"] = str(schema_version).strip()
    path = history_path(shared_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        entries = load_edit_history(shared_dir)
        if clean_job_id:
            entries = [e for e in entries if str(e.get("job_id") or "").strip() != clean_job_id]
        entries.append(entry)
        payload = {"version": 1, "entries": entries}
        tmp_name: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", delete=False,
                dir=str(path.parent), suffix=".tmp",
            ) as handle:
                tmp_name = handle.name
                json.dump(payload, handle, ensure_ascii=False, indent=2)
            os.replace(tmp_name, path)
        finally:
            if tmp_name and os.path.isfile(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
    return entry


def used_hook_signatures(entries: list[dict[str, Any]]) -> dict[str, Any]:
    first_ids: set[int] = set()
    first_members: set[int] = set()
    all_hook_ids: set[int] = set()
    combos: set[tuple[int, ...]] = set()
    member_combos: set[tuple[int, ...]] = set()
    first_usage_counts: dict[int, int] = {}
    member_usage_counts: dict[int, int] = {}
    for entry in entries:
        h_ids = [int(x) for x in entry.get("hook_ids") or []]
        h_members = [int(x) for x in entry.get("hook_member_ids") or h_ids]
        if h_ids:
            first_ids.add(h_ids[0])
            combos.add(tuple(h_ids))
            all_hook_ids.update(h_ids)
            first_usage_counts[h_ids[0]] = first_usage_counts.get(h_ids[0], 0) + 1
        if h_members:
            first_members.add(h_members[0])
            member_combos.add(tuple(h_members))
            all_hook_ids.update(h_members)
            member_usage_counts[h_members[0]] = member_usage_counts.get(h_members[0], 0) + 1
    return {
        "first_ids": first_ids,
        "first_members": first_members,
        "all_hook_ids": all_hook_ids,
        "combos": combos,
        "member_combos": member_combos,
        "first_usage_counts": first_usage_counts,
        "member_usage_counts": member_usage_counts,
    }


def resolve_used_hook_ids(entries: list[dict[str, Any]],
                          pool_clauses: list[dict[str, Any]],
                          *,
                          schema_version: str | None = None,
                          max_recent: int = 5,
                          exclude_job_id: str | None = None
                          ) -> tuple[list[int], dict[str, Any]]:
    """提取本素材同 schema 最近最多 max_recent 次（默认 5 次）成片的开头 ID 防撞车（自动排除当前 job_id）；池子耗尽时优雅轮换。"""
    scoped = filter_entries_excluding_job(filter_entries_by_schema(entries, schema_version), exclude_job_id)
    if max_recent > 0 and len(scoped) > max_recent:
        scoped = scoped[-max_recent:]
    if not scoped or not pool_clauses:
        return [], {"exhausted": False, "used_hook_ids": [], "note": ""}

    pool_ids = {int(c["id"]) for c in pool_clauses}
    sigs = used_hook_signatures(scoped)
    used_in_pool = sorted(sigs["all_hook_ids"].intersection(pool_ids))

    # 只要池中仍有 >= 2 条未作为开头使用过的子句，硬排除全部近期同 schema 历史开头 ID
    if len(pool_ids) - len(used_in_pool) >= 2:
        return used_in_pool, {
            "exhausted": False,
            "used_hook_ids": used_in_pool,
            "note": "",
        }

    # 池子耗尽：仅排除最近一轮的开头首句（若池子 >= 2），避免卡死并记录轮换提示
    latest = scoped[-1]
    latest_members = [int(x) for x in (latest.get("hook_member_ids") or latest.get("hook_ids") or []) if int(x) in pool_ids]
    rotated_exclude = latest_members[:1] if len(pool_ids) >= 2 else []
    return rotated_exclude, {
        "exhausted": True,
        "used_hook_ids": rotated_exclude,
        "note": "同素材历史开头池已轮换完毕，本轮仅避开上一条开头并自动轮换复用",
    }


def resolve_used_clause_ids(entries: list[dict[str, Any]],
                            pool_clauses: list[dict[str, Any]],
                            *,
                            target_min: float = PRO_CUT_DEFAULT_TARGET[0],
                            fresh_ratio_threshold: float = 0.65,
                            schema_version: str | None = None,
                            exclude_job_id: str | None = None
                            ) -> tuple[list[int], dict[str, Any]]:
    """提取同素材同 schema 最近 1 次已完成爆款精剪的正文已用子句集合（自动排除当前 job_id），供二剪标注 [历史已用] vs [新]。"""
    scoped = filter_entries_excluding_job(filter_entries_by_schema(entries, schema_version), exclude_job_id)
    if not scoped or not pool_clauses:
        return [], {
            "used_clause_ids": [],
            "used_clause_count": 0,
            "fresh_pool_seconds": round(
                sum(max(0.0, float(c["end"]) - float(c["start"])) for c in pool_clauses), 2,
            ),
            "sufficient_fresh_pool": False,
        }

    pool_by_id = {int(c["id"]): c for c in pool_clauses}
    pool_ids = set(pool_by_id.keys())
    min_fresh_seconds = max(0.0, float(target_min) * float(fresh_ratio_threshold))

    # 仅对照最近 1 次同 schema 成片正文去重合，避免第 3/4 剪被迫捡边角料
    latest = scoped[-1]
    latest_mids = latest.get("ordered_member_ids") or latest.get("ordered_ids") or []
    chosen_used = {int(x) for x in latest_mids if int(x) in pool_ids}
    chosen_fresh = round(
        sum(
            max(0.0, float(c["end"]) - float(c["start"]))
            for cid, c in pool_by_id.items()
            if cid not in chosen_used
        ),
        2,
    )

    used_sorted = sorted(chosen_used)
    return used_sorted, {
        "used_clause_ids": used_sorted,
        "used_clause_count": len(used_sorted),
        "fresh_pool_seconds": chosen_fresh,
        "sufficient_fresh_pool": bool(used_sorted and chosen_fresh >= min_fresh_seconds - 1e-6),
    }
