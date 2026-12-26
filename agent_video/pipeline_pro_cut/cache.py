# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）跨任务共享缓存（S1 / 一洗全文粗捞落盘至素材根目录 shared/）。"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .. import s1_cache
from .prompts import WASH1_POOL_TARGET_SECONDS

WASH1_SCHEMA_VERSION = "pro-cut-wash1-v6"
S3_SCHEMA_VERSION = WASH1_SCHEMA_VERSION


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", delete=False,
            dir=str(path.parent), suffix=".tmp",
        ) as handle:
            tmp_name = handle.name
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(tmp_name, path)
    finally:
        if tmp_name and os.path.isfile(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def resolve_shared_dir(workspace: str | Path, shared_dir: str | Path | None = None) -> Path:
    """定位当前素材根目录下的 shared/ 目录。

    - 若显式传入 shared_dir，直接使用；
    - 若 workspace 位于 `<root>/edits/<job>` 下（标准 timeline/direct 布局），返回 `<root>/shared`；
    - 独立测试/CLI 调用回退到 `<workspace>/shared`。
    """
    if shared_dir is not None:
        return Path(shared_dir).resolve()
    ws = Path(workspace).resolve()
    if ws.parent.name == "edits":
        return ws.parent.parent / "shared"
    return ws / "shared"


# --------------------------------------------------------------------------- S1


def s1_direct_cache_path(shared_dir: Path, direct_key: str) -> Path:
    return shared_dir / "s1" / f"direct-{direct_key[:32]}.json"


def s1_timeline_cache_path(shared_dir: Path, timeline_key: str) -> Path:
    return shared_dir / "s1" / f"timeline-{timeline_key[:32]}.json"


def load_s1_direct(shared_dir: Path, direct_key: str) -> tuple[dict[str, Any] | None, Path | None]:
    path = s1_direct_cache_path(shared_dir, direct_key)
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if (isinstance(data, dict)
                and isinstance(data.get("clauses"), list)
                and len(data["clauses"]) > 0
                and s1_cache.valid_direct_snapshot(data, direct_key)):
            return data, path
    except (OSError, ValueError, TypeError, KeyError):
        return None, None
    return None, None


def save_s1_direct(shared_dir: Path, direct_key: str, timeline: dict[str, Any]) -> Path:
    payload = copy.deepcopy(timeline)
    s1_cache.seal_direct_snapshot(payload, direct_key)
    path = s1_direct_cache_path(shared_dir, direct_key)
    _atomic_write_json(path, payload)
    return path


def load_s1_timeline(shared_dir: Path, workspace: Path,
                     virtual_timeline: Any) -> tuple[str, dict[str, Any] | None, str | None]:
    """加载时间线 S1 共享缓存：先查 shared/s1/，再兼容复用既有 s1-cache.json。"""
    key = s1_cache.input_key(virtual_timeline, "v1")
    shared_path = s1_timeline_cache_path(shared_dir, key)
    if shared_path.is_file():
        try:
            snapshot = json.loads(shared_path.read_text(encoding="utf-8"))
            data = snapshot.get("data")
            if (snapshot.get("input_key") == key
                    and snapshot.get("data_digest") == _digest(data)
                    and isinstance(data, dict) and data.get("clauses")
                    and data.get("source") == virtual_timeline.title
                    and data.get("virtual_timeline") == virtual_timeline.to_dict()):
                return key, data, str(shared_path)
        except (OSError, ValueError, TypeError, KeyError):
            pass

    # 兼容复用已有 V1 / 爆款精剪的 edits/*/s1-cache.json（及迁移后的同源草稿目录）
    prepared_key, reused_from = s1_cache.prepare(workspace, virtual_timeline, "v1")
    clauses_path = workspace / "clauses.json"
    if reused_from is not None and clauses_path.is_file():
        try:
            data = json.loads(clauses_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("clauses"):
                # 同步沉淀到 shared/s1/，方便后续任务直接命中
                save_s1_timeline(shared_dir, workspace, prepared_key, data, save_workspace=False)
                return prepared_key, data, str(reused_from)
        except (OSError, ValueError, TypeError, KeyError):
            pass
    return prepared_key, None, None


def save_s1_timeline(shared_dir: Path, workspace: Path, key: str,
                     data: dict[str, Any], *, save_workspace: bool = True) -> Path:
    snapshot = {
        "input_key": key,
        "data_digest": _digest(data),
        "created_at": _utc_now(),
        "data": data,
    }
    path = s1_timeline_cache_path(shared_dir, key)
    _atomic_write_json(path, snapshot)
    if save_workspace and (workspace / "clauses.json").is_file():
        s1_cache.save(workspace, key)
    return path


# ----------------------------------------------------------------------- Wash 1


def vocab_rules_fingerprint() -> str:
    from ..engine.scripts import badvocab
    return _digest({
        "profile": str(badvocab.PROFILE_SOURCE or ""),
        "pattern": str(getattr(badvocab.BAD_RE, "pattern", "")),
    })


def wash1_cache_key(filtered_clauses: list[dict[str, Any]],
                    pinyin_snapshot: dict[str, Any],
                    product_name: str | None,
                    ai_config: dict[str, Any],
                    *,
                    target_pool_seconds: tuple[int, int] | None = None,
                    vocab_fingerprint: str | None = None,
                    schema_version: str = WASH1_SCHEMA_VERSION) -> str:
    """计算爆款精剪（pro_cut）一洗全文粗捞的确定性缓存指纹。

    覆盖：S2 过滤后的子句集合哈希 + 规则快照哈希 + product_name +
    AI engine/provider/model + 一洗目标干货池体量 + schema 版本号（pro-cut-wash1-v6）。
    """
    pool_target = target_pool_seconds if target_pool_seconds is not None else WASH1_POOL_TARGET_SECONDS
    canonical_clauses = [
        {
            "id": c.get("id"),
            "start": round(float(c.get("start") or 0.0), 3),
            "end": round(float(c.get("end") or 0.0), 3),
            "text": str(c.get("text") or ""),
            "usable": bool(c.get("usable", False)),
            "reason": str(c.get("reason") or ""),
        }
        for c in filtered_clauses
    ]
    payload = {
        "schema_version": schema_version,
        "target_pool_seconds": [int(pool_target[0]), int(pool_target[1])],
        "clauses_hash": _digest(canonical_clauses),
        "rules_hash": _digest({
            "pinyin_snapshot": pinyin_snapshot,
            "vocab": vocab_fingerprint if vocab_fingerprint is not None else vocab_rules_fingerprint(),
        }),
        "product_name": str(product_name or "").strip(),
        "ai": {
            "engine": str(ai_config.get("engine") or "llm").strip().lower(),
            "provider": str(ai_config.get("provider") or "auto").strip().lower(),
            "model": str(ai_config.get("model") or "auto").strip(),
        },
    }
    return _digest(payload)


def s3_cache_key(filtered_clauses: list[dict[str, Any]],
                 pinyin_snapshot: dict[str, Any],
                 product_name: str | None,
                 ai_config: dict[str, Any],
                 *,
                 merge_min: float | None = None,
                 merge_max: float | None = None,
                 target_pool_seconds: tuple[int, int] | None = None,
                 vocab_fingerprint: str | None = None,
                 schema_version: str = WASH1_SCHEMA_VERSION) -> str:
    """兼容别名：统一指向一洗缓存指纹（pro-cut-wash1-v6）。"""
    _ = (merge_min, merge_max)
    return wash1_cache_key(
        filtered_clauses, pinyin_snapshot, product_name, ai_config,
        target_pool_seconds=target_pool_seconds,
        vocab_fingerprint=vocab_fingerprint, schema_version=schema_version,
    )


def s3_cache_path(shared_dir: Path, fingerprint: str) -> Path:
    return shared_dir / "s3" / f"{fingerprint[:32]}.json"


def load_wash1_cache(shared_dir: Path, fingerprint: str,
                     usable_clauses: list[dict[str, Any]],
                     validator: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]],
                     *, schema_version: str = WASH1_SCHEMA_VERSION
                     ) -> tuple[dict[str, Any] | None, Path | None]:
    """从 shared/s3/ 读取并校验一洗缓存（pro-cut-wash1-v6）。"""
    path = s3_cache_path(shared_dir, fingerprint)
    if not path.is_file():
        return None, None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        wash1 = payload.get("wash1")
        if (payload.get("schema_version") != schema_version
                or payload.get("fingerprint") != fingerprint
                or not isinstance(wash1, dict)
                or payload.get("data_digest") != _digest(wash1)):
            return None, None
        validated = validator(wash1, usable_clauses)
        validated["chunk_count"] = int(wash1.get("chunk_count") or 1)
        return validated, path
    except Exception:
        return None, None


def save_wash1_cache(shared_dir: Path, fingerprint: str,
                     wash1_result: dict[str, Any],
                     *, meta: dict[str, Any] | None = None,
                     schema_version: str = WASH1_SCHEMA_VERSION) -> Path:
    """原子落盘一洗干货池结果至 shared/s3/ 供同素材多剪复用。"""
    clean_wash1 = {
        "main_product": str(wash1_result.get("main_product") or "").strip(),
        "core_selling_points": [str(x).strip() for x in (wash1_result.get("core_selling_points") or []) if str(x).strip()],
        "selected_ids": [int(cid) for cid in (wash1_result.get("selected_ids") or [])],
        "summary": str(wash1_result.get("summary") or "").strip(),
        "chunk_count": int(wash1_result.get("chunk_count") or 1),
    }
    payload = {
        "schema_version": schema_version,
        "fingerprint": fingerprint,
        "created_at": _utc_now(),
        "data_digest": _digest(clean_wash1),
        "meta": meta or {},
        "wash1": clean_wash1,
    }
    path = s3_cache_path(shared_dir, fingerprint)
    _atomic_write_json(path, payload)
    return path


def clear_judge_checkpoint(workspace: str | Path) -> bool:
    checkpoint = Path(workspace) / "judge.checkpoint.json"
    if checkpoint.is_file():
        checkpoint.unlink(missing_ok=True)
        return True
    return False
