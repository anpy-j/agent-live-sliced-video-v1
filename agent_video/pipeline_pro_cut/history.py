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


def record_edit_history(shared_dir: Path, *,
                        job_id: str,
                        angle: str,
                        hook_ids: list[int],
                        ordered_ids: list[int],
                        hook_member_ids: list[int] | None = None,
                        ordered_member_ids: list[int] | None = None) -> dict[str, Any]:
    """原子追加本次爆款精剪成片编排记录到 shared/edit_history.json。"""
    entry = {
        "job_id": str(job_id),
        "created_at": _utc_now(),
        "angle": str(angle),
        "hook_ids": [int(x) for x in hook_ids],
        "hook_member_ids": [int(x) for x in (hook_member_ids if hook_member_ids is not None else hook_ids)],
        "ordered_ids": [int(x) for x in ordered_ids],
        "ordered_member_ids": [int(x) for x in (ordered_member_ids if ordered_member_ids is not None else ordered_ids)],
    }
    path = history_path(shared_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _LOCK:
        entries = load_edit_history(shared_dir)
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
                          pool_clauses: list[dict[str, Any]]
                          ) -> tuple[list[int], dict[str, Any]]:
    """提取本素材历史上已用于开头的子句 ID（防撞车）；若池子耗尽则优雅轮换不崩溃。"""
    if not entries or not pool_clauses:
        return [], {"exhausted": False, "used_hook_ids": [], "note": ""}

    pool_ids = {int(c["id"]) for c in pool_clauses}
    sigs = used_hook_signatures(entries)
    used_in_pool = sorted(sigs["all_hook_ids"].intersection(pool_ids))

    # 只要池中仍有 >= 2 条未作为开头使用过的子句，硬排除全部历史开头 ID
    if len(pool_ids) - len(used_in_pool) >= 2:
        return used_in_pool, {
            "exhausted": False,
            "used_hook_ids": used_in_pool,
            "note": "",
        }

    # 池子耗尽：仅排除最近一轮的开头首句（若池子 >= 2），避免卡死并记录轮换提示
    latest = entries[-1]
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
                            target_min: float = 110.0,
                            fresh_ratio_threshold: float = 0.65
                            ) -> tuple[list[int], dict[str, Any]]:
    """提取同素材历史已完成爆款精剪的正文已用子句集合，供二剪差异化标注 [历史已用] vs [新]。"""
    if not entries or not pool_clauses:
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

    def _fresh_seconds(used_set: set[int]) -> float:
        return round(
            sum(
                max(0.0, float(c["end"]) - float(c["start"]))
                for cid, c in pool_by_id.items()
                if cid not in used_set
            ),
            2,
        )

    all_used: set[int] = set()
    for entry in entries:
        mids = entry.get("ordered_member_ids") or entry.get("ordered_ids") or []
        all_used.update(int(x) for x in mids if int(x) in pool_ids)

    fresh_all = _fresh_seconds(all_used)
    chosen_used = all_used
    chosen_fresh = fresh_all

    # 若累积多剪已覆盖大半池子，回退为仅对照最近一条成片差异化，避免第 3+ 剪失去 [新] 候选
    if chosen_fresh < min_fresh_seconds and len(entries) > 1:
        latest = entries[-1]
        latest_mids = latest.get("ordered_member_ids") or latest.get("ordered_ids") or []
        latest_used = {int(x) for x in latest_mids if int(x) in pool_ids}
        latest_fresh = _fresh_seconds(latest_used)
        if latest_fresh > chosen_fresh:
            chosen_used = latest_used
            chosen_fresh = latest_fresh

    used_sorted = sorted(chosen_used)
    return used_sorted, {
        "used_clause_ids": used_sorted,
        "used_clause_count": len(used_sorted),
        "fresh_pool_seconds": chosen_fresh,
        "sufficient_fresh_pool": bool(used_sorted and chosen_fresh >= min_fresh_seconds - 1e-6),
    }
