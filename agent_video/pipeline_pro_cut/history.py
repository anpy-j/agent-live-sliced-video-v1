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

ANGLES: tuple[str, ...] = ("身材痛点", "显瘦反差", "场景穿搭", "版型面料细节")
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


def choose_angle(entries: list[dict[str, Any]], explicit_angle: str | None = None) -> str:
    """选择本轮切入角度：支持显式指定，否则按固定四角度自动轮换。"""
    if explicit_angle and str(explicit_angle).strip():
        return str(explicit_angle).strip()
    return ANGLES[len(entries) % len(ANGLES)]


def used_hook_signatures(entries: list[dict[str, Any]]) -> dict[str, Any]:
    first_ids: set[int] = set()
    first_members: set[int] = set()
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
            first_usage_counts[h_ids[0]] = first_usage_counts.get(h_ids[0], 0) + 1
        if h_members:
            first_members.add(h_members[0])
            member_combos.add(tuple(h_members))
            member_usage_counts[h_members[0]] = member_usage_counts.get(h_members[0], 0) + 1
    return {
        "first_ids": first_ids,
        "first_members": first_members,
        "combos": combos,
        "member_combos": member_combos,
        "first_usage_counts": first_usage_counts,
        "member_usage_counts": member_usage_counts,
    }


def filter_hooks_against_history(hook_candidates: list[dict[str, Any]],
                                 entries: list[dict[str, Any]]
                                 ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """硬排除历史用过的 Hook 首段；池子耗尽时按最少使用次数轮换，绝不崩溃。"""
    if not hook_candidates:
        return [], {"exhausted": False, "excluded_count": 0, "note": ""}

    sigs = used_hook_signatures(entries)
    first_ids = sigs["first_ids"]
    first_members = sigs["first_members"]
    member_counts = sigs["member_usage_counts"]
    id_counts = sigs["first_usage_counts"]

    def _usage(cand: dict[str, Any]) -> int:
        members = cand.get("members") or [cand["id"]]
        first_member = int(members[0])
        return max(id_counts.get(int(cand["id"]), 0), member_counts.get(first_member, 0))

    fresh: list[dict[str, Any]] = []
    for cand in hook_candidates:
        members = cand.get("members") or [cand["id"]]
        if int(cand["id"]) in first_ids or int(members[0]) in first_members:
            continue
        fresh.append(cand)

    if fresh:
        return fresh, {
            "exhausted": False,
            "excluded_count": len(hook_candidates) - len(fresh),
            "used_hook_combos": [list(c) for c in sorted(sigs["combos"])],
            "note": "",
        }

    # 所有高分 Hook 都已被使用过：按最少使用次数轮换，优先保留使用次数最少的档位
    min_use = min(_usage(c) for c in hook_candidates)
    rotated = [c for c in hook_candidates if _usage(c) == min_use]
    rotated.sort(key=lambda c: (-int(c.get("hook_strength", 0)), -int(c.get("information_gain", 0)), float(c["start"])))
    return rotated, {
        "exhausted": True,
        "excluded_count": len(hook_candidates) - len(rotated),
        "rotation_min_usage": min_use,
        "note": f"可用高分 Hook 池已全部轮换完毕，已按最少使用次数（{min_use} 次）自动轮换复用",
    }


def body_usage_counts(body_candidates: list[dict[str, Any]],
                      entries: list[dict[str, Any]]) -> dict[int, int]:
    """统计每个正文候选在历史成片中被使用的次数（用于软排除/降权）。"""
    member_freq: dict[int, int] = {}
    id_freq: dict[int, int] = {}
    for entry in entries:
        for cid in entry.get("ordered_ids") or []:
            id_freq[int(cid)] = id_freq.get(int(cid), 0) + 1
        for mid in entry.get("ordered_member_ids") or entry.get("ordered_ids") or []:
            member_freq[int(mid)] = member_freq.get(int(mid), 0) + 1
    result: dict[int, int] = {}
    for cand in body_candidates:
        cid = int(cand["id"])
        members = [int(m) for m in (cand.get("members") or [cid])]
        count = max([id_freq.get(cid, 0)] + [member_freq.get(m, 0) for m in members])
        if count > 0:
            result[cid] = count
    return result
