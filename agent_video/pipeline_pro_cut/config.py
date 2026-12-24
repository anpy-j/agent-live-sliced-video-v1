# -*- coding: utf-8 -*-
"""爆款精剪（pro_cut）默认插件配置、任务级配置加载与通用工具。"""
from __future__ import annotations

import copy
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Callable

from ..pipeline.errors import PipelineError
from ..pipeline_versions import PRO_CUT_DEFAULT_TARGET

DEFAULT_TARGET = PRO_CUT_DEFAULT_TARGET
StageCallback = Callable[[str, str, str], None]

PRO_CUT_DEFAULT_PLUGINS: dict[str, bool] = {
    "semantic_groups": False,
    "order_prune": False,
    "filler": True,
    "breath": True,
    "pinyin": True,
}


def emit(on_stage: StageCallback | None, stage: str, status: str, message: str) -> None:
    if on_stage is not None:
        on_stage(stage, status, message)


def dump_json(path: str | Path, value: Any) -> None:
    target = os.path.abspath(str(path))
    os.makedirs(os.path.dirname(target), exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", delete=False,
            dir=os.path.dirname(target), suffix=".tmp",
        ) as handle:
            temporary = handle.name
            json.dump(value, handle, ensure_ascii=False, indent=1)
        os.replace(temporary, target)
    finally:
        if temporary and os.path.isfile(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass


def load_required(path: str | Path, label: str) -> dict[str, Any]:
    target = str(path)
    if not os.path.isfile(target):
        raise PipelineError(f"{label} 不存在，无法单独重跑当前节点：{target}")
    try:
        with open(target, encoding="utf-8") as handle:
            value = json.load(handle)
    except (OSError, ValueError) as exc:
        raise PipelineError(f"{label} 无法读取：{exc}") from exc
    if not isinstance(value, dict) or not isinstance(value.get("clauses"), list):
        raise PipelineError(f"{label} 数据格式无效")
    return value


def load_pro_cut_job_config(workdir: str | Path) -> dict[str, Any]:
    """读取任务目录内可选的 pro_cut_config.json（不影响 data/rule_pipeline.json）。"""
    path = Path(workdir) / "pro_cut_config.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def consume_rerun_flags(workdir: str | Path) -> dict[str, Any]:
    """读取并消费单次重跑标志（如 rerun_stage('judge') 写入的 force_refresh_s3）。"""
    path = Path(workdir) / "pro_cut_rerun.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}
    finally:
        path.unlink(missing_ok=True)


def resolve_plugins(job_cfg: dict[str, Any] | None = None,
                    overrides: dict[str, Any] | None = None) -> dict[str, bool]:
    """合并爆款精剪默认插件开关（全开）与任务级覆写，完全隔离于 V1 的 rule_pipeline.json。"""
    resolved = copy.deepcopy(PRO_CUT_DEFAULT_PLUGINS)
    for source in ((job_cfg or {}).get("plugins"), overrides):
        if isinstance(source, dict):
            for key in resolved:
                if isinstance(source.get(key), bool):
                    resolved[key] = source[key]
    return resolved


def ai_config_snapshot(model: str) -> dict[str, str]:
    return {
        "engine": (os.environ.get("PIPELINE_AI_ENGINE") or "llm").strip().lower(),
        "provider": (os.environ.get("PIPELINE_AI_PROVIDER") or "auto").strip().lower(),
        "model": (model or os.environ.get("PIPELINE_AI_MODEL") or "auto").strip(),
    }
