from __future__ import annotations

import base64
import json
import hashlib
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback keeps single-process semantics only
    fcntl = None  # type: ignore[assignment]

from .ai import (
    CODEX_MODELS,
    OPENCODE_FALLBACK_MODELS,
    antigravity_model_catalog, antigravity_catalog_info,
    workbuddy_model_catalog, workbuddy_catalog_info,
)
from .db import Store, utc_now
from .ai_access import AIAccess
from .app_runtime import DataLock
from .labeling import (
    activate as activate_labels, build_patch, merge_patch, prepare as prepare_labels,
    profile_summary,
)
from .mcp import McpEndpoint, tool_specs
from .runner import JobRunner
from .viral_pipeline import ViralPipelineService
from .smart_v3 import SmartService


class Application:
    """本地服务：唯一处理路径是精简管线，这里只做任务登记、队列与产物展示。"""

    def __init__(self, root: Path, data_root: Path | None = None, *, vault=None):
        self.resource_root = Path(root).resolve()
        self.root = Path(data_root or root).resolve()
        self.data_dir = self.root / "data"
        self.workspace_root = self.root / "workspaces"
        self.asset_root = Path(os.environ.get("LIVECUT_ASSET_ROOT", str(self.resource_root))).resolve()
        self.web_root = self.asset_root / "web"
        from .pinyin_rules import install_bundled_rules
        from . import vocab_rules
        bundled_rules = self.asset_root / "defaults" / "pinyin_rules.json"
        if not bundled_rules.is_file():
            bundled_rules = self.asset_root / "data" / "pinyin_rules.json"
        install_bundled_rules(bundled_rules, self.data_dir / "pinyin_rules.json")
        vocab_rules.ensure_initialized(self.data_dir / "vocab_rules.json")
        self.store = Store(self.data_dir / "agent.db")
        self.ai_access = AIAccess(self.store, self.root, vault=vault)
        self.runner = JobRunner(self.store, self.root, vault=self.ai_access.vault)
        # V2 is lazy so its database/filesystem can never block legacy startup.
        # It is intentionally not registered with the legacy JobRunner.
        self._viral: ViralPipelineService | None = None
        self._smart: SmartService | None = None
        self._smart_init_lock = threading.Lock()
        self._editor = None
        self._editor_init_lock = threading.Lock()
        self._postprocess = None
        self._postprocess_init_lock = threading.Lock()
        self._review = None
        self._review_init_lock = threading.Lock()
        from .breath_trial import BreathTrials
        self.breath_trials = BreathTrials(self)
        from .filler_trial import FillerTrials
        self.filler_trials = FillerTrials(self)
        self._defaults()
        self.label_overrides = self.store.get_setting("label_overrides", {}) or {}
        self.label_profile = activate_labels(self.label_overrides)
        self.mcp = McpEndpoint(self.invoke_tool)
        # Resume persisted folder monitoring even when the postprocess page is closed.
        if (self.data_dir / "postprocess" / "editor.db").exists():
            self.postprocess
        # Resume persisted final-review folder watcher when watch_enabled is True and watch_dir exists.
        review_cfg_path = self.data_dir / "review_config.json"
        if review_cfg_path.is_file():
            try:
                review_cfg = json.loads(review_cfg_path.read_text(encoding="utf-8"))
                watch_dir = str(review_cfg.get("watch_dir") or "").strip()
                if review_cfg.get("watch_enabled") and watch_dir and Path(watch_dir).expanduser().is_dir():
                    self.review
            except (OSError, ValueError):
                pass

    def pinyin_test_jobs(self):
        jobs = [{"id": j["id"], "title": j["title"], "version": j.get("pipeline_version", "v1"),
                 "kind": "legacy"} for j in self.store.list_jobs(limit=10000)
                if j["status"] == "completed" and j.get("job_type") != "remix"
                and (Path(j["workspace"]) / "clauses.filtered.json").is_file()]
        if (self.data_dir / "smart_v3" / "smart_v3.db").exists():
            jobs.extend({"id": j["id"], "title": j.get("title") or j.get("input", {}).get("product_name", j["id"]),
                         "version": "整片优化 V3", "kind": "smart"}
                        for j in self.smart.list_jobs()["jobs"] if j["status"] == "completed"
                        and (self.smart.workspace(j["id"]) / "S2.json").is_file())
        return {"jobs": jobs}

    def _rule_test_rows(self, payload):
        job_id = str(payload.get("job_id") or "")
        kind = payload.get("kind", "legacy")
        if kind == "smart":
            job = self.smart.get_job(job_id)
            if not job:
                raise ValueError("任务不存在")
            file = self.smart.workspace(job_id) / "S2.json"
        elif kind == "legacy":
            job = self.store.get_job(job_id)
            if not job:
                raise ValueError("任务不存在")
            if job.get("job_type") == "remix":
                raise ValueError("成片重组任务没有 S2 粗筛数据")
            file = Path(job["workspace"]) / "clauses.filtered.json"
        else:
            raise ValueError("任务类型无效")
        if job["status"] != "completed":
            raise ValueError("请选择已完成任务")
        if not file.is_file():
            raise ValueError("任务 S2 数据不存在")
        data = json.loads(file.read_text(encoding="utf-8"))
        rows = data.get("clauses", []) if kind == "legacy" else [
            *[{**r, "usable": True} for r in data.get("kept", [])],
            *[{**r, "usable": False, "reason": r.get("filter_reason")} for r in data.get("removed", [])]]
        return rows

    def filler_test_jobs(self):
        return {"jobs": [{"id": j["id"], "title": j["title"], "version": "v1"}
                         for j in self.store.list_jobs(limit=10000)
                         if j["status"] == "completed" and j.get("pipeline_version", "v1") == "v1"
                         and j.get("job_type") != "remix"
                         and (Path(j["workspace"]) / "order.json").is_file()]}

    def test_filler_rules(self, payload):
        from . import filler_rules
        snapshot = filler_rules.load_rules(self.data_dir / "filler_rules.json")
        rule_id = payload.get("rule_id")
        if rule_id:
            rule = next((r for r in snapshot["rules"] if r["id"] == rule_id), None)
            if rule is None:
                raise ValueError("请选择存在的口头词规则")
            snapshot = {**snapshot, "rules": [{**rule, "enabled": True}]}
        if payload.get("job_id"):
            job = self.store.get_job(str(payload["job_id"]))
            if (not job or job["status"] != "completed" or job.get("pipeline_version", "v1") != "v1"
                    or job.get("job_type") == "remix"):
                raise ValueError("请选择已完成的 V1 任务")
            workspace = Path(job["workspace"])
            from .pipeline.units import order_candidates
            clauses = json.loads((workspace / "timeline.json").read_text(encoding="utf-8"))["clauses"]
            order = json.loads((workspace / "order.json").read_text(encoding="utf-8"))
            candidates = {c["id"]: c for c in order_candidates(clauses)}
            try:
                selected = [candidates[cid] for cid in order["ordered_ids"]]
            except KeyError:
                raise ValueError("任务 S4 与上游不一致，请重新执行 S4") from None
            if "candidate_id" in payload:
                selected = [c for c in selected if c["id"] == payload["candidate_id"]]
                if len(selected) != 1:
                    raise ValueError("指定语句不在任务 S4 入选片段中")
            report = filler_rules.clean_selection(selected, filler_rules.load_words(workspace, clauses), snapshot)
            rows = report["rows"]
        else:
            text = str(payload.get("text") or "").strip()
            if not text or len(text) > 10000:
                raise ValueError("请输入1–10000字测试文本或选择任务")
            row = filler_rules.match_text(text, snapshot)
            rows = [{**row, "cleaned_text": row["preview_text"] if row["preview_text"] else text,
                     "status": "preview", "reason": "仅文本预览；音视频切点请使用任务测试"}]
        return {"revision": snapshot["revision"], "rows": rows, "total": len(rows),
                "matched": sum(bool(r["hits"]) for r in rows),
                "cleaned": sum(r["status"] == "cleaned" for r in rows)}

    def test_repetition_rules(self, payload):
        from .repetition_rules import match_rows, trial_options
        options = trial_options(payload)
        return match_rows(self._rule_test_rows(payload), options)

    def test_pinyin_rules(self, payload):
        from .pinyin_rules import load_rules, match_text
        rows = self._rule_test_rows(payload)
        snapshot = load_rules(self.data_dir / "pinyin_rules.json")
        rule_id = payload.get("rule_id")
        if rule_id is not None:
            selected = next((r for r in snapshot["rules"] if r["id"] == rule_id), None)
            if selected is None:
                raise ValueError("请选择存在的拼音规则")
            # Explicit trial selection can test a disabled rule without activating it.
            snapshot = {**snapshot, "rules": [{**selected, "enabled": True}]}
        results = [{"id": r.get("id"), "text": r.get("text", ""), "start": r.get("start"),
                    "end": r.get("end"), "s2_usable": bool(r.get("usable")), "s2_reason": r.get("reason", ""),
                    **match_text(r.get("text", ""), snapshot)} for r in rows]
        results.sort(key=lambda r: float(r.get("start") or 0))
        return {"revision": snapshot["revision"], "total": len(results),
                "matched": sum(bool(r["hits"]) for r in results),
                "newly_rejected": sum(bool(r["hits"]) and r["s2_usable"] for r in results), "rows": results}

    @property
    def editor(self):
        from .editor import EditorService
        with self._editor_init_lock:
            if self._editor is None:
                self._editor = EditorService(self.root)
        return self._editor

    @property
    def postprocess(self):
        from .postprocess import PostprocessService
        with self._postprocess_init_lock:
            if self._postprocess is None:
                self._postprocess = PostprocessService(self.root)
        return self._postprocess

    def get_review_ai_models(self) -> dict[str, Any]:
        settings = self.get_settings(include_models=True)
        return {
            "ai_provider": settings.get("ai_provider") or "auto",
            "ai_model": settings.get("ai_model") or "auto",
            "ai_fallbacks": settings.get("ai_fallbacks") or [],
            "ai_models": settings.get("ai_models") or {},
        }

    @property
    def review(self):
        from .review import ReviewService
        with self._review_init_lock:
            if self._review is None:
                self._review = ReviewService(
                    self.data_dir,
                    ai_env_factory=self.runner._ai_environment,
                    ai_models_provider=self.get_review_ai_models,
                )
        return self._review

    @property
    def smart(self) -> SmartService:
        with self._smart_init_lock:
            if self._smart is None:
                self._smart = SmartService(self.root, ai=self._smart_ai())
        return self._smart

    def _smart_ai(self):
        from .smart_v3.ai import JsonAI
        def config():
            value = self.ai_access.configuration()
            return {**value, 'api_key': self.ai_access.vault.get('model-api-key')}
        # Existing V3 environment configuration remains supported.
        return JsonAI(config=config)

    @property
    def viral(self) -> ViralPipelineService:
        if self._viral is None:
            self._viral = ViralPipelineService(self.root)
        return self._viral

    def pipeline_lite_dedup_config_path(self) -> Path:
        from .pipeline_lite.dedup_config import DEDUP_CONFIG_FILENAME
        return self.data_dir / DEDUP_CONFIG_FILENAME

    def get_pipeline_lite_dedup_config(self) -> dict[str, Any]:
        from .pipeline_lite.dedup_config import bundled_font_info, load_dedup_config
        cfg_path = self.pipeline_lite_dedup_config_path()
        return {
            "config": load_dedup_config(cfg_path),
            "font": bundled_font_info(),
            "path": str(cfg_path),
        }

    def save_pipeline_lite_dedup_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        from .pipeline_lite.dedup_config import bundled_font_info, save_dedup_config
        cfg_path = self.pipeline_lite_dedup_config_path()
        body = payload.get("config") if isinstance(payload.get("config"), dict) else payload
        saved = save_dedup_config(cfg_path, body if isinstance(body, dict) else {})
        return {
            "config": saved,
            "font": bundled_font_info(),
            "path": str(cfg_path),
            "saved": True,
        }

    def reset_pipeline_lite_dedup_config(self) -> dict[str, Any]:
        from .pipeline_lite.dedup_config import bundled_font_info, reset_dedup_config
        cfg_path = self.pipeline_lite_dedup_config_path()
        return {
            "config": reset_dedup_config(cfg_path),
            "font": bundled_font_info(),
            "path": str(cfg_path),
            "reset": True,
        }

    def scan_pipeline_lite_dedup_folder(self, payload: dict[str, Any]) -> dict[str, Any]:
        from .pipeline_lite.dedup_config import scan_dedup_folder
        folder = str(payload.get("folder") or "").strip()
        kind = str(payload.get("kind") or "pip").strip().lower()
        if kind not in {"pip", "stickers"}:
            kind = "pip"
        return scan_dedup_folder(folder, kind=kind)

    def _defaults(self) -> None:
        is_windows = sys.platform == "win32"
        venv_python = self.root / ".venv" / ("Scripts/python.exe" if is_windows else "bin/python")
        defaults = {
            "engine_python": str(Path(sys.executable) if getattr(sys, "frozen", False) or self.resource_root != self.root else venv_python),
            "skill_path": str(self.root / "integrations" / "skill" / "SKILL.md"),
            "mcp_enabled": True,
            "mcp_token": secrets.token_urlsafe(24),
            "ai_engine": "llm",
            "ai_provider": "auto",
            "ai_model": "auto",
            "jev_api_key": "" if self.root != self.resource_root else self._detect_jev_api_key(),
            "jev_base_url": "https://api.typesafe.ai/v1",
        }
        for key, value in defaults.items():
            if self.store.get_setting(key) is None or (key == "engine_python" and self.root != self.resource_root):
                self.store.set_setting(key, value)

    @staticmethod
    def _detect_jev_api_key() -> str:
        env_key = os.environ.get("TYPESAFE_API_KEY", "").strip()
        if env_key:
            return env_key
        demo_env = Path("/Volumes/MacData/Users/anpy/develop/personal/AI/project/typesafe-jev-demo/.env")
        if demo_env.is_file():
            try:
                for line in demo_env.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line.startswith("TYPESAFE_API_KEY="):
                        val = line.split("=", 1)[1].strip().strip('"').strip("'")
                        if val:
                            return val
            except Exception:
                pass
        return ""

    def create_job(self, payload: dict[str, Any]) -> dict[str, Any]:
        from .pipeline_versions import normalize_version
        version = normalize_version(payload.get("pipeline_version"))
        if str(payload.get("job_type") or "direct").lower() == "remix" and version != "v1":
            raise ValueError("成片重组仅支持 V1 流程")
        job_type = str(payload.get("job_type") or "direct").lower()
        if job_type == "remix" and version == "v2":
            raise ValueError("成片重组不支持 V2 剪辑流程")
        if job_type == "remix":
            return self._create_timeline_job(payload, job_type="remix")
        if job_type == "timeline" or "timeline_data" in payload or payload.get("draft_path"):
            return self._create_timeline_job(payload)
        return self._create_direct_job(payload)

    @staticmethod
    def _extract_pro_cut_config(payload: dict[str, Any], job_id: str) -> dict[str, Any]:
        cfg: dict[str, Any] = {"version": 1, "job_id": job_id}
        for key in ("angle", "force_refresh", "force_refresh_s1", "force_refresh_s3",
                    "plugins", "postprocess", "strip_metadata", "dedup_visual"):
            if key in payload and payload[key] is not None:
                cfg[key] = payload[key]
        return cfg

    def _create_direct_job(self, payload: dict[str, Any]) -> dict[str, Any]:
        from .pipeline_versions import (
            DIRECT_PUBLISH_DEFAULT_TARGET_STR,
            PRO_CUT_DEFAULT_TARGET_STR,
            normalize_version,
        )
        version = normalize_version(payload.get("pipeline_version"))
        source = Path(str(payload.get("source_path", ""))).expanduser().resolve()
        if not source.is_file():
            raise ValueError(f"素材文件不存在: {source}")
        title = str(payload.get("title") or source.stem).strip()[:120]
        if not title:
            raise ValueError("请填写成片名称")
        target_min = payload.get("target_min")
        target_max = payload.get("target_max")
        target_seconds_str = str(payload.get("target_seconds") or "").strip()
        if target_min is not None and target_max is not None:
            try:
                min_s = float(target_min)
                max_s = float(target_max)
                if min_s <= 0 or max_s < min_s:
                    raise ValueError("最长时长不能小于最短时长，且必须大于 0")
                target_seconds = f"{min_s:g}-{max_s:g}"
            except (ValueError, TypeError) as exc:
                raise ValueError(f"目标时长格式错误: {exc}") from exc
        elif target_seconds_str:
            target_seconds = target_seconds_str
        else:
            if version == "direct_publish":
                target_seconds = DIRECT_PUBLISH_DEFAULT_TARGET_STR
            elif version == "pro_cut":
                target_seconds = PRO_CUT_DEFAULT_TARGET_STR
            else:
                target_seconds = "70-90"
        raw_export = payload.get("export_dir")
        if raw_export is None or not str(raw_export).strip():
            raw_export = self.store.get_setting("export_dir")
        export_dir = self._resolve_export_dir(raw_export)
        if export_dir:
            self.store.set_setting("export_dir", export_dir)
        product_name = str(payload.get("product_name") or "").strip()[:60] or None
        if version in {"clean_cut", "draft_clean"}:
            export_mode = "merge"
            if target_min is None and target_max is None and not target_seconds_str:
                target_seconds = ""
        elif version == "direct_publish":
            export_mode = "merge"
        else:
            export_mode = str(payload.get("export_mode") or "merge").strip().lower()
            if export_mode not in {"merge", "segments"}:
                raise ValueError("输出形态必须是 合并版(merge) 或 分段版(segments)")
        source_workspace = self._source_workspace(source)
        placeholder = source_workspace / "edits" / "pending"
        job_id = self.store.create_job(title=title, source_path=str(source),
                                       workspace=str(placeholder), job_type="direct",
                                       target_seconds=target_seconds,
                                       export_dir=export_dir,
                                       product_name=product_name,
                                       export_mode=export_mode,
                                       pipeline_version=version)
        edit_name = f"{job_id}-{self._path_slug(title, 48)}"
        workspace = source_workspace / "edits" / edit_name
        workspace.mkdir(parents=True, exist_ok=True)
        if version == "pro_cut":
            pro_cut_cfg = self._extract_pro_cut_config(payload, job_id)
            (workspace / "pro_cut_config.json").write_text(
                json.dumps(pro_cut_cfg, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            from .pipeline_pro_cut.config import resolve_plugins
            self.store.configure_plugin_stages(job_id, bool(resolve_plugins(pro_cut_cfg)["semantic_groups"]))
        self.store.update_job(job_id, workspace=str(workspace))
        self.runner.enqueue(job_id)
        return self.store.get_job(job_id) or {"id": job_id}

    def _create_timeline_job(self, payload: dict[str, Any], *,
                             job_type: str = "timeline") -> dict[str, Any]:
        from .pipeline_versions import (
            DIRECT_PUBLISH_DEFAULT_TARGET_STR,
            PRO_CUT_DEFAULT_TARGET_STR,
            normalize_version,
        )
        from .timeline import load_virtual_timeline
        version = normalize_version(payload.get("pipeline_version"))
        target = (payload.get("draft_path") or payload.get("timeline_path") or
                  payload.get("source_path") or payload.get("timeline_data"))
        if not target:
            raise ValueError("请指定剪映草稿目录或虚拟时间线文件")

        try:
            vt = load_virtual_timeline(target)
        except Exception as exc:
            raise ValueError(f"加载虚拟时间线失败: {exc}") from exc

        if not vt.segments:
            raise ValueError("虚拟时间线不包含任何有效片段")

        if job_type != "remix" and payload.get("auto_title") and payload.get("draft_name"):
            from .jianying import default_export_dir, next_available_title
            output_dir = payload.get("export_dir") or default_export_dir()
            title = next_available_title(
                str(payload["draft_name"]),
                self.store.list_job_titles(),
                output_dir,
                pipeline_version=version,
            )
        else:
            default_title = f"{vt.title}_成片重组" if job_type == "remix" else vt.title
            raw_title = str(payload.get("title") or default_title).strip()
            if not raw_title:
                raw_title = "成片重组" if job_type == "remix" else (vt.title or "虚拟时间线剪辑")
            if job_type != "remix":
                from .jianying import apply_draft_version_suffix
                title = apply_draft_version_suffix(raw_title, version, max_length=120)
            else:
                title = raw_title[:120]

        if job_type == "remix":
            target_seconds = ""
        else:
            target_min = payload.get("target_min")
            target_max = payload.get("target_max")
            target_seconds_str = str(payload.get("target_seconds") or "").strip()
            if target_min is not None and target_max is not None:
                try:
                    min_s = float(target_min)
                    max_s = float(target_max)
                    if min_s <= 0 or max_s < min_s:
                        raise ValueError("最长时长不能小于最短时长，且必须大于 0")
                    target_seconds = f"{min_s:g}-{max_s:g}"
                except (ValueError, TypeError) as exc:
                    raise ValueError(f"目标时长格式错误: {exc}") from exc
            else:
                if target_seconds_str:
                    target_seconds = target_seconds_str
                elif version == "direct_publish":
                    target_seconds = DIRECT_PUBLISH_DEFAULT_TARGET_STR
                elif version == "pro_cut":
                    target_seconds = PRO_CUT_DEFAULT_TARGET_STR
                else:
                    target_seconds = "70-90"

        raw_export = payload.get("export_dir")
        if raw_export is None or not str(raw_export).strip():
            raw_export = self.store.get_setting("export_dir")
        export_dir = self._resolve_export_dir(raw_export)
        if export_dir:
            self.store.set_setting("export_dir", export_dir)
        product_name = (None if job_type == "remix" else
                        (str(payload.get("product_name") or "").strip()[:60] or None))
        if version in {"clean_cut", "draft_clean"}:
            export_mode = "merge"
            target_seconds = ""
        elif version == "direct_publish":
            export_mode = "merge"
        else:
            export_mode = str(payload.get("export_mode") or "merge").strip().lower()
            if export_mode not in {"merge", "segments"}:
                raise ValueError("输出形态必须是 合并版(merge) 或 分段版(segments)")
        dedupe_strength = str(payload.get("dedupe_strength") or "standard").strip().lower()
        if job_type == "remix" and dedupe_strength not in {"lenient", "standard", "strict"}:
            raise ValueError("去重强度必须是 宽松、标准 或 严格")

        timeline_meta = vt.to_dict()
        if isinstance(target, (str, Path)):
            selected = Path(target).expanduser().resolve()
            timeline_meta["draft_path"] = str(selected / "draft_content.json" if selected.is_dir() else selected)
        if job_type == "remix":
            timeline_meta["remix"] = {"dedupe_strength": dedupe_strength}
        digest = hashlib.sha256(json.dumps(
            timeline_meta, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:12]
        root = self.workspace_root / "timelines" / f"{self._path_slug(vt.timeline_id)}-{digest}"
        (root / "shared").mkdir(parents=True, exist_ok=True)
        (root / "edits").mkdir(parents=True, exist_ok=True)

        dur_mins = max(1, int(round(vt.total_duration / 60)))
        source_display = (f"{vt.title}（集合时间线，约 {dur_mins} 分钟）"
                          if job_type == "remix" else f"{vt.title}（约 {dur_mins} 分钟）")
        placeholder = root / "edits" / "pending"
        job_id = self.store.create_job(title=title, source_path=source_display,
                                       workspace=str(placeholder), job_type=job_type,
                                       timeline_meta=timeline_meta,
                                       target_seconds=target_seconds,
                                       export_dir=export_dir,
                                       product_name=product_name,
                                       export_mode=export_mode,
                                       pipeline_version=version)
        edit_name = f"{job_id}-{self._path_slug(title, 48)}"
        workspace = root / "edits" / edit_name
        workspace.mkdir(parents=True, exist_ok=True)
        # 将解析好的 virtual_timeline.json 写入任务 workspace
        vt_file = workspace / "virtual_timeline.json"
        vt_file.write_text(json.dumps(timeline_meta, ensure_ascii=False, indent=2), encoding="utf-8")
        if job_type == "remix":
            (workspace / "remix_config.json").write_text(json.dumps({
                "version": 1,
                "dedupe_strength": dedupe_strength,
                "text_only": True,
                "check_product": False,
                "check_compliance": False,
                "dedupe_visual": False,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
        if version == "pro_cut":
            pro_cut_cfg = self._extract_pro_cut_config(payload, job_id)
            (workspace / "pro_cut_config.json").write_text(
                json.dumps(pro_cut_cfg, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            from .pipeline_pro_cut.config import resolve_plugins
            self.store.configure_plugin_stages(job_id, bool(resolve_plugins(pro_cut_cfg)["semantic_groups"]))
        self.store.update_job(job_id, workspace=str(workspace))
        self.runner.enqueue(job_id)
        return self.store.get_job(job_id) or {"id": job_id}

    def inspect_timeline(self, payload: dict[str, Any] | str) -> dict[str, Any]:
        from .timeline import load_virtual_timeline
        if isinstance(payload, str):
            target = payload
        else:
            target = (payload.get("path") or payload.get("draft_path") or
                      payload.get("source_path") or payload.get("timeline_data"))
        if not target:
            raise ValueError("请提供时间线或草稿路径")
        vt = load_virtual_timeline(target)
        dur_mins = max(1, int(round(vt.total_duration / 60)))
        return {
            "valid": True,
            "timeline_id": vt.timeline_id,
            "title": vt.title,
            "total_duration": round(vt.total_duration, 3),
            "timeline_duration": round(vt.total_duration, 3),
            "source_duration": round(vt.source_duration, 3),
            "duration_text": f"约 {dur_mins} 分钟",
            "segment_count": len(vt.segments),
            "sources": vt.source_paths,
            "source_count": len(vt.source_paths),
        }

    def list_timelines(self, payload: dict[str, Any] | str) -> dict[str, Any]:
        from .timeline import discover_virtual_timelines
        if isinstance(payload, str):
            target = payload
        else:
            target = (payload.get("path") or payload.get("draft_path") or
                      payload.get("source_path"))
        if not target:
            raise ValueError("请提供剪映草稿目录或时间线文件")
        discovered = discover_virtual_timelines(target)
        for item in discovered["timelines"]:
            total = float(item.get("timeline_duration") or 0)
            minutes, seconds = divmod(total, 60)
            item["duration_text"] = f"{int(minutes)}分{seconds:04.1f}秒"
        return discovered

    @property
    def jianying_library_path(self) -> Path:
        return self.root / "data" / "jianying_library.json"

    def list_jianying_drafts(self) -> dict[str, Any]:
        from .jianying import (
            default_export_dir, list_jianying_drafts, next_available_title,
        )
        from .jianying_library import load_library

        drafts = list_jianying_drafts(
            cache_path=self.root / "data" / "jianying_draft_cache.json"
        )
        library = load_library(self.jianying_library_path)
        export_dir = default_export_dir()
        titles = self.store.list_job_titles()
        path_key = lambda value: os.path.normcase(os.path.abspath(str(value)))
        usage = [{**item, "path": path_key(item["path"])} for item in self.store.list_draft_usage()]
        covers: dict[str, Path] = {}
        for draft in drafts:
            entry = library["drafts"].get(draft["id"]) or {}
            draft["folder"] = entry.get("folder", "")
            draft["note"] = entry.get("note", "")
            plain_title = next_available_title(draft["name"], titles, export_dir)
            v1_title = next_available_title(
                draft["name"], titles, export_dir, pipeline_version="v1"
            )
            pro_cut_title = next_available_title(
                draft["name"], titles, export_dir, pipeline_version="pro_cut"
            )
            draft_clean_title = next_available_title(
                draft["name"], titles, export_dir, pipeline_version="draft_clean"
            )
            direct_publish_title = next_available_title(
                draft["name"], titles, export_dir, pipeline_version="direct_publish"
            )
            draft["suggested_titles"] = {
                "direct_publish": direct_publish_title,
                "draft_clean": draft_clean_title,
                "v1": v1_title,
                "pro_cut": pro_cut_title,
                "v2": plain_title,
                "v3": plain_title,
                "clean_cut": plain_title,
            }
            draft["suggested_title"] = v1_title
            root = path_key(draft["path"]) + os.sep if draft.get("path") else None
            timelines = list(draft.get("timelines") or [])
            if draft.get("recommended_timeline"):
                timelines.append(draft["recommended_timeline"])
            paths = {path_key(t["path"]) for t in timelines if t.get("path")}
            records = [item for item in usage if item["path"] in paths
                       or (root and item["path"].startswith(root))]
            draft["edit_count"] = sum(item["edit_count"] for item in records)
            draft["active_job_count"] = sum(item["active"] for item in records)
            cover_path = draft.pop("cover_path", None)
            if cover_path:
                covers[draft["id"]] = Path(cover_path)
                draft["cover_url"] = f"/api/jianying/covers/{draft['id']}"
            else:
                draft["cover_url"] = None
        self._jianying_covers = covers
        return {
            "drafts": drafts,
            "folders": library["folders"],
            "pipeline_versions": [
                "direct_publish", "draft_clean", "v1", "pro_cut", "v2", "v3", "clean_cut"
            ],
            "default_pipeline_version": "direct_publish",
            "defaults": {
                "target_min": 120,
                "target_max": 180,
                "export_dir": export_dir,
                "export_mode": "segments",
                "timeline_strategy": "longest",
            },
        }

    def update_jianying_draft(self, draft_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        from .jianying_library import update_draft

        if "folder" not in payload and "note" not in payload:
            raise ValueError("请提供要更新的文件夹或备注")
        return update_draft(
            self.jianying_library_path,
            draft_id,
            folder=payload.get("folder"),
            note=payload.get("note"),
        )

    def jianying_cover(self, draft_id: str) -> Path | None:
        return getattr(self, "_jianying_covers", {}).get(draft_id)

    @staticmethod
    def _resolve_export_dir(value: Any) -> str | None:
        raw = str(value or "").strip()
        if not raw:
            return None
        path = Path(raw).expanduser()
        if path.exists() and not path.is_dir():
            raise ValueError(f"导出位置不是文件夹: {path}")
        path.mkdir(parents=True, exist_ok=True)
        return str(path.resolve())

    @staticmethod
    def _path_slug(value: str, limit: int = 64) -> str:
        slug = re.sub(r"[\\/:*?\"<>|\s]+", "-", value).strip("-. ")
        return (slug or "untitled")[:limit]

    def _source_workspace(self, source: Path) -> Path:
        identity = self._source_identity(source)
        digest = hashlib.sha256(json.dumps(
            identity, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:12]
        root = self.workspace_root / "sources" / f"{self._path_slug(source.stem)}-{digest}"
        (root / "shared" / "indexes").mkdir(parents=True, exist_ok=True)
        (root / "edits").mkdir(parents=True, exist_ok=True)
        manifest = root / "source.json"
        temporary = root / ".source.json.tmp"
        temporary.write_text(json.dumps({
            "version": 1, "source": identity,
            "layout": {"shared": "shared", "edits": "edits"},
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(manifest)
        return root

    @staticmethod
    def _source_identity(source: Path) -> dict[str, Any]:
        """Use content bytes as well as metadata so replaced media cannot reuse a folder."""
        stat = source.stat()
        digest = hashlib.sha256()
        sample = 1024 * 1024
        with source.open("rb") as handle:
            digest.update(handle.read(sample))
            if stat.st_size > sample:
                handle.seek(max(0, stat.st_size - sample))
                digest.update(handle.read(sample))
        return {"path": str(source.resolve()), "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns, "edge_sha256": digest.hexdigest()}

    def pick_file(self, kind: str = "video") -> dict[str, Any]:
        if sys.platform == "win32":
            return self._pick_file_windows(kind=kind)
        if sys.platform == "darwin":
            return self._pick_file_macos(kind=kind)
        raise ValueError("原生文件选择器目前仅支持 Windows 和 macOS")

    def pick_video_file(self) -> dict[str, Any]:
        return self.pick_file(kind="video")

    def deliverable_info(self, job: dict[str, Any]) -> dict[str, Any]:
        """成片输出目录与产物清单。"""
        version = str(job.get("pipeline_version") or "v1")
        workspace = Path(str(job.get("workspace") or ""))
        if version in {"draft_clean", "direct_publish"}:
            lite_result = self._read_workspace_json(workspace / "lite_result.json")
            qc_gate = self._read_workspace_json(workspace / "qc_gate.json") or lite_result.get("quality_gate")
            draft_info = lite_result.get("draft_info") or {}
            draft_dir = str(draft_info.get("draft_dir") or "")
            draft_name = str(draft_info.get("draft_name") or "")
            overlays = lite_result.get("overlays") or []
            output_mp4 = str(lite_result.get("output_mp4") or "")
            mp4_exists = bool(output_mp4 and Path(output_mp4).is_file())
            artifacts = list(job.get("artifacts") or [])
            if not artifacts and job.get("id"):
                full_job = self.store.get_job(str(job["id"]))
                artifacts = list((full_job or {}).get("artifacts") or [])
            mp4_artifact_id: str | None = None
            if output_mp4:
                norm_mp4 = os.path.normcase(str(Path(output_mp4).resolve())) if Path(output_mp4).exists() else ""
                for art in artifacts:
                    if art.get("kind") == "video":
                        art_path = str(art.get("path") or "")
                        if norm_mp4 and art_path and os.path.normcase(art_path) == norm_mp4:
                            mp4_artifact_id = str(art["id"])
                            break
            if mp4_artifact_id is None:
                for art in artifacts:
                    if art.get("kind") == "video" and "导出" not in str(art.get("title") or ""):
                        mp4_artifact_id = str(art["id"])
                        break
            if mp4_artifact_id is None:
                for art in artifacts:
                    if art.get("kind") == "video":
                        mp4_artifact_id = str(art["id"])
                        break
            export_value = str(job.get("export_dir") or "").strip()
            export_folder = Path(export_value).expanduser() if export_value else None
            exported = (
                sorted(export_folder.glob("*.mp4"), key=lambda path: (path.stat().st_mtime_ns, path.name))
                if export_folder and export_folder.is_dir() else []
            )
            qc_summary: dict[str, Any] | None = None
            if isinstance(qc_gate, dict) and qc_gate:
                qc_summary = {
                    "status": str(qc_gate.get("status") or ""),
                    "passed": bool(qc_gate.get("passed", qc_gate.get("status") == "green")),
                    "score": int(qc_gate.get("score") or 0),
                    "blockers": list(qc_gate.get("blockers") or []),
                    "warnings": list(qc_gate.get("warnings") or []),
                    "checks": dict(qc_gate.get("checks") or {}),
                }
            return {
                "folder": str(workspace),
                "exists": mp4_exists or bool(draft_dir and Path(draft_dir).is_dir()),
                "output": output_mp4,
                "export_folder": str(export_folder) if export_folder else "",
                "exported": [
                    {"title": f"直发成片（导出）· {path.name}", "path": str(path), "kind": "video"}
                    for path in reversed(exported)
                ],
                "deliverables": (
                    [{"title": f"直发成片 · {Path(output_mp4).name}", "path": output_mp4, "kind": "video"}]
                    if mp4_exists else []
                ),
                "jianying_draft_dir": draft_dir,
                "jianying_draft_name": draft_name,
                "draft_info": draft_info or None,
                "qc_gate": qc_summary,
                "broll_count": len(overlays),
                "mp4_artifact_id": mp4_artifact_id,
                "lite_status": str(lite_result.get("status") or ""),
                "main_product": str(lite_result.get("main_product") or ""),
                "cache_source": str(lite_result.get("cache_source") or ""),
                "duration_seconds": float(lite_result.get("duration_seconds") or 0.0),
                "output_srt": str(lite_result.get("output_srt") or ""),
                "output_txt": str(lite_result.get("output_txt") or ""),
                "warnings": list(lite_result.get("warnings") or []),
            }
        folder = workspace / "deliverables"
        outputs = sorted(folder.glob("*.mp4"),
                         key=lambda path: (path.stat().st_mtime_ns, path.name)) \
            if folder.is_dir() else []
        output = outputs[-1] if outputs else folder / "final.mp4"
        export_value = str(job.get("export_dir") or "").strip()
        export_folder = Path(export_value).expanduser() if export_value else None
        exported = (sorted(export_folder.glob("*.mp4"),
                           key=lambda path: (path.stat().st_mtime_ns, path.name))
                    if export_folder and export_folder.is_dir() else [])
        return {
            "folder": str(folder),
            "exists": bool(outputs),
            "output": str(output),
            "export_folder": str(export_folder) if export_folder else "",
            "exported": [
                {"title": f"成片（导出）· {path.name}", "path": str(path), "kind": "video"}
                for path in reversed(exported)
            ],
            "deliverables": [
                {"title": f"成片 · {path.name}", "path": str(path), "kind": "video"}
                for path in reversed(outputs)
            ],
        }

    @staticmethod
    def _read_workspace_json(path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def job_clauses(self, job_id: str) -> dict[str, Any]:
        """S2 放行与 S3 判定明细，供流程页人工核验（只读任务工作目录产物）。"""
        job = self.store.get_job(job_id)
        if not job:
            raise KeyError("任务不存在")
        version = str(job.get("pipeline_version") or "v1")
        workspace = Path(str(job.get("workspace") or ""))
        if version in {"draft_clean", "direct_publish"}:
            lite_result = self._read_workspace_json(workspace / "lite_result.json")
            qc_gate = self._read_workspace_json(workspace / "qc_gate.json") or lite_result.get("quality_gate")
            spans = list(lite_result.get("spans") or [])
            overlays = list(lite_result.get("overlays") or [])
            metadata = lite_result.get("metadata") if isinstance(lite_result.get("metadata"), dict) else {}
            corrections = list(metadata.get("corrections") or [])
            clauses = []
            order_idx = 0
            for sp in spans:
                if not isinstance(sp, dict):
                    continue
                for cl in sp.get("clauses") or []:
                    if not isinstance(cl, dict):
                        continue
                    order_idx += 1
                    text = str(cl.get("text") or "")
                    corrected = str(cl.get("corrected_text") or "")
                    display = str(cl.get("display_text") or corrected or text)
                    clauses.append({
                        "id": cl.get("id"),
                        "start": round(float(cl.get("start") or 0), 3),
                        "end": round(float(cl.get("end") or 0), 3),
                        "target_start": cl.get("target_start"),
                        "target_end": cl.get("target_end"),
                        "text": display,
                        "raw_text": text,
                        "corrected_text": corrected,
                        "s2_usable": True,
                        "s2_reason": "",
                        "s3_judged": True,
                        "usable": True,
                        "reason": str(cl.get("reason") or ""),
                        "s4_selected": True,
                        "order": cl.get("order") if cl.get("order") is not None else order_idx,
                        "category": str(cl.get("role") or ""),
                        "role": str(cl.get("role") or ""),
                        "duplicate_of": None,
                    })
            total_clauses = int(lite_result.get("total_clauses") or len(clauses))
            selected_count = int(lite_result.get("selected_clauses") or len(clauses))
            return {
                "job_id": job_id,
                "job_type": str(job.get("job_type") or "direct"),
                "pipeline_version": version,
                "ready": bool(lite_result),
                "main_product": str(lite_result.get("main_product") or ""),
                "counts": {
                    "total": total_clauses,
                    "selected": selected_count,
                    "s2_passed": selected_count,
                    "s2_rejected": max(0, total_clauses - selected_count),
                    "usable": selected_count,
                    "rejected_by_s3": max(0, total_clauses - selected_count),
                    "s3_pending": 0,
                    "s4_selected": selected_count,
                    "s4_rejected": 0,
                    "broll_count": len(overlays),
                    "corrections_count": len(corrections),
                },
                "clauses": clauses,
                "spans": spans,
                "overlays": overlays,
                "corrections": corrections,
                "qc_gate": qc_gate if isinstance(qc_gate, dict) and qc_gate else None,
                "draft_info": lite_result.get("draft_info") or None,
                "warnings": list(lite_result.get("warnings") or []),
            }
        timeline = self._read_workspace_json(workspace / "timeline.json")
        if version == "v2":
            timeline = self._read_workspace_json(workspace / "v2" / "clauses.judged.json") or timeline
        filtered = self._read_workspace_json(workspace / "clauses.filtered.json")
        timeline_clauses = timeline.get("clauses") or []
        filtered_clauses = filtered.get("clauses") or []

        if version == "clean_cut":
            coalesced = self._read_workspace_json(workspace / "coalesced.json")
            rescued_set = set(coalesced.get("rescued_ids") or [])
            order_map: dict[Any, int] = {}
            for block in coalesced.get("blocks") or []:
                for cid in block.get("clause_ids") or []:
                    order_map[cid] = block.get("id")
            s2_map = {c.get("id"): c for c in filtered_clauses if isinstance(c, dict)}
            final_map = {c.get("id"): c for c in timeline_clauses if isinstance(c, dict)}
            clauses = []
            for source in filtered_clauses or timeline_clauses:
                if not isinstance(source, dict):
                    continue
                cid = source.get("id")
                s2 = s2_map.get(cid, source)
                final = final_map.get(cid, source)
                rescued = cid in rescued_set or bool(final.get("rescued"))
                passed = bool(s2.get("usable", False)) or rescued
                order = order_map.get(cid, final.get("order")) if passed else None
                clauses.append({
                    "id": cid, "start": round(float(source.get("start") or 0), 3),
                    "end": round(float(source.get("end") or 0), 3), "text": str(source.get("text") or ""),
                    "s2_usable": passed, "s2_reason": str(s2.get("reason") or "") if not passed else "",
                    "rescued": rescued,
                    "s3_judged": False, "usable": True if passed else False,
                    "reason": "夹心回捞" if rescued else "",
                    "s4_selected": None,
                    "order": order, "category": "",
                    "duplicate_of": None,
                })
            clauses.sort(key=lambda c: (c["start"], c["id"] if isinstance(c["id"], int) else 0))
            return {
                "job_id": job_id, "job_type": str(job.get("job_type") or "direct"),
                "pipeline_version": "clean_cut", "ready": bool(clauses),
                "counts": {
                    "total": len(clauses),
                    "s2_passed": sum(c["s2_usable"] for c in clauses),
                    "s2_rejected": sum(not c["s2_usable"] for c in clauses),
                    "rescued": sum(bool(c.get("rescued")) for c in clauses),
                    "usable": sum(c["s2_usable"] for c in clauses),
                    "rejected_by_s3": 0,
                    "s3_pending": 0,
                    "s4_selected": 0,
                    "s4_rejected": 0,
                },
                "clauses": clauses,
            }

        judged_path = workspace / ("v2/clauses.judged.json" if version == "v2" else "clauses.judged.json")
        judged = self._read_workspace_json(judged_path)
        partial_path = workspace / ("v2/judge.progress.json" if version == "v2" else "judge.progress.json")
        partial = self._read_workspace_json(partial_path)
        decisions = {c.get("id"): c for c in judged.get("clauses", []) if isinstance(c, dict)}
        # A new running snapshot supersedes historical results during a rerun.
        partial_current = partial_path.is_file() and (not judged_path.is_file() or
                           partial_path.stat().st_mtime_ns > judged_path.stat().st_mtime_ns)
        if partial_current:
            decisions = {c.get("id"): c for c in partial.get("decisions", []) if isinstance(c, dict)}
        stages = {stage["stage_id"]: stage for stage in job.get("stages", [])}
        judge_done = stages.get("judge", {}).get("status") == "succeeded"
        order_data = self._read_workspace_json(workspace / ("v2/order.json" if version == "v2" else "order.json"))
        positions = {}
        if version == "v2" and order_data:
            candidates = self._read_workspace_json(workspace / "v2/candidates.json")
            blocks = {block["id"]: block for block in candidates.get("blocks", [])}
            for index, bid in enumerate(order_data.get("plan", {}).get("selected", [])):
                for cid in blocks.get(bid, {}).get("ids", []):
                    positions[cid] = index
        s2_map = {c.get("id"): c for c in filtered_clauses if isinstance(c, dict)}
        final_map = {c.get("id"): c for c in timeline_clauses if isinstance(c, dict)}
        legacy_ordered = any(c.get("order") is not None for c in final_map.values())
        clauses = []
        for source in filtered_clauses or timeline_clauses:
            if not isinstance(source, dict):
                continue
            cid = source.get("id")
            s2 = s2_map.get(cid, source)
            final = final_map.get(cid, source)
            passed = bool(s2.get("usable", False))
            decision = decisions.get(cid)
            # Legacy workspaces may only have timeline.json. Never infer rejection
            # from missing usable fields or an unchanged S2 result.
            if decision is None and not partial_current and passed and (judge_done or
                    legacy_ordered):
                decision = final
            verdict = bool(decision.get("usable")) if passed and decision is not None else None
            order = positions.get(cid) if version == "v2" else final.get("order")
            s4_ready = (bool(order_data) and (version == "v2" or bool(timeline_clauses))) or legacy_ordered
            clauses.append({
                "id": cid, "start": round(float(source.get("start") or 0), 3),
                "end": round(float(source.get("end") or 0), 3), "text": str(source.get("text") or ""),
                "s2_usable": passed, "s2_reason": str(s2.get("reason") or "") if not passed else "",
                "s3_judged": verdict is not None, "usable": verdict,
                "reason": str(decision.get("reason") or "") if decision else "",
                "s4_selected": (order is not None) if s4_ready and verdict is True else None,
                "order": order, "category": str(final.get("category") or ""),
                "duplicate_of": final.get("duplicate_of"),
            })
        clauses.sort(key=lambda c: (c["start"], c["id"] if isinstance(c["id"], int) else 0))
        return {
            "job_id": job_id, "job_type": str(job.get("job_type") or "direct"),
            "pipeline_version": version, "ready": bool(clauses),
            "counts": {"total": len(clauses),
                       "s2_passed": sum(c["s2_usable"] for c in clauses),
                       "s2_rejected": sum(not c["s2_usable"] for c in clauses),
                       "usable": sum(c["usable"] is True for c in clauses),
                       "rejected_by_s3": sum(c["usable"] is False for c in clauses),
                       "s3_pending": sum(c["s2_usable"] and not c["s3_judged"] for c in clauses),
                       "s4_selected": sum(c["s4_selected"] is True for c in clauses),
                       "s4_rejected": sum(c["s4_selected"] is False for c in clauses)},
            "clauses": clauses,
        }

    def open_deliverable_folder(self, job_id: str, *, target: str | None = None) -> dict[str, Any]:
        """在系统文件管理器中打开任务成片或剪映草稿文件夹；路径只从任务记录推导。"""
        job = self.store.get_job(job_id)
        if not job:
            raise ValueError("任务不存在")
        info = self.deliverable_info(job)
        if target == "draft":
            draft_dir = str(info.get("jianying_draft_dir") or "").strip()
            if not draft_dir:
                raise ValueError("剪映草稿目录尚未生成")
            folder = Path(draft_dir)
            if not folder.is_dir():
                raise ValueError(f"剪映草稿目录不存在: {folder}")
        else:
            folder = Path(info["export_folder"] or info["folder"])
            if not folder.is_dir():
                folder = Path(info["folder"])
            if not folder.is_dir():
                raise ValueError(f"成片文件夹尚未生成: {folder}")
        if sys.platform == "win32":
            os.startfile(str(folder))  # type: ignore[attr-defined]  # noqa: S606
        elif sys.platform == "darwin":
            subprocess.run(["open", str(folder)], check=False, timeout=30)
        else:
            subprocess.run(["xdg-open", str(folder)], check=False, timeout=30)
        return {"opened": True, "folder": str(folder), "target": target or "deliverable"}

    def _pick_file_macos(self, kind: str = "video") -> dict[str, Any]:
        if kind == "dir":
            script = 'POSIX path of (choose folder with prompt "选择成片导出位置")'
        elif kind == "subtitle":
            script = 'POSIX path of (choose file with prompt "选择字幕文件")'
        elif kind in {"timeline", "draft", "json"}:
            script = 'POSIX path of (choose file with prompt "选择剪映草稿或虚拟时间线文件")'
        else:
            script = 'POSIX path of (choose file with prompt "选择直播视频素材")'
        result = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=300)
        if result.returncode:
            message = result.stderr.strip()
            if "User canceled" in message or "-128" in message:
                return {"cancelled": True}
            raise ValueError(message or "无法打开文件选择器")
        if kind == "dir":
            return self._picked_dir_result(result.stdout.strip())
        return self._picked_file_result(result.stdout.strip(), kind=kind)

    def _pick_video_file_macos(self) -> dict[str, Any]:
        return self._pick_file_macos(kind="video")

    def _pick_file_windows(self, kind: str = "video") -> dict[str, Any]:
        powershell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
        if not powershell:
            raise ValueError("未找到 PowerShell，无法打开 Windows 文件选择器")
        if kind == "dir":
            script = r"""
Add-Type -AssemblyName System.Windows.Forms
$owner = New-Object System.Windows.Forms.Form
$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
$owner.Size = New-Object System.Drawing.Size(1, 1)
$owner.ShowInTaskbar = $false
$owner.TopMost = $true
$owner.Opacity = 0
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
$dialog.Description = '选择成片导出位置'
$dialog.ShowNewFolderButton = $true
$owner.Show()
$owner.Activate()
try {
    if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {
        [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($dialog.SelectedPath))
    }
} finally {
    $dialog.Dispose()
    $owner.Close()
    $owner.Dispose()
}
"""
        elif kind == "subtitle":
            title = "选择字幕文件"
            filter_spec = ("字幕文件 (*.srt;*.vtt;*.ass;*.ssa;*.txt)|*.srt;*.vtt;*.ass;*.ssa;*.txt|所有文件 (*.*)|*.*")
            script = rf"""
Add-Type -AssemblyName System.Windows.Forms
$owner = New-Object System.Windows.Forms.Form
$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
$owner.Size = New-Object System.Drawing.Size(1, 1)
$owner.ShowInTaskbar = $false
$owner.TopMost = $true
$owner.Opacity = 0
$dialog = New-Object System.Windows.Forms.OpenFileDialog
$dialog.Title = '{title}'
$dialog.Filter = '{filter_spec}'
$dialog.Multiselect = $false
$dialog.CheckFileExists = $true
$dialog.RestoreDirectory = $true
$owner.Show()
$owner.Activate()
try {{
    if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {{
        [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($dialog.FileName))
    }}
}} finally {{
    $dialog.Dispose()
    $owner.Close()
    $owner.Dispose()
}}
"""
        elif kind in {"timeline", "draft", "json"}:
            title = "选择剪映草稿或虚拟时间线"
            filter_spec = ("时间线/草稿 (*.json;draft_content.json)|*.json;draft_content.json|所有文件 (*.*)|*.*")
            script = rf"""
Add-Type -AssemblyName System.Windows.Forms
$owner = New-Object System.Windows.Forms.Form
$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
$owner.Size = New-Object System.Drawing.Size(1, 1)
$owner.ShowInTaskbar = $false
$owner.TopMost = $true
$owner.Opacity = 0
$dialog = New-Object System.Windows.Forms.OpenFileDialog
$dialog.Title = '{title}'
$dialog.Filter = '{filter_spec}'
$dialog.Multiselect = $false
$dialog.CheckFileExists = $true
$dialog.RestoreDirectory = $true
$owner.Show()
$owner.Activate()
try {{
    if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {{
        [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($dialog.FileName))
    }}
}} finally {{
    $dialog.Dispose()
    $owner.Close()
    $owner.Dispose()
}}
"""
        else:
            title = "选择直播视频素材"
            filter_spec = ("视频文件 (*.mp4;*.mov;*.mkv;*.m4v;*.avi;*.webm;*.ts)|"
                           "*.mp4;*.mov;*.mkv;*.m4v;*.avi;*.webm;*.ts|所有文件 (*.*)|*.*")
            script = rf"""
Add-Type -AssemblyName System.Windows.Forms
$owner = New-Object System.Windows.Forms.Form
$owner.StartPosition = [System.Windows.Forms.FormStartPosition]::CenterScreen
$owner.Size = New-Object System.Drawing.Size(1, 1)
$owner.ShowInTaskbar = $false
$owner.TopMost = $true
$owner.Opacity = 0
$dialog = New-Object System.Windows.Forms.OpenFileDialog
$dialog.Title = '{title}'
$dialog.Filter = '{filter_spec}'
$dialog.Multiselect = $false
$dialog.CheckFileExists = $true
$dialog.RestoreDirectory = $true
$owner.Show()
$owner.Activate()
try {{
    if ($dialog.ShowDialog($owner) -eq [System.Windows.Forms.DialogResult]::OK) {{
        [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($dialog.FileName))
    }}
}} finally {{
    $dialog.Dispose()
    $owner.Close()
    $owner.Dispose()
}}
"""
        try:
            result = subprocess.run(
                [powershell, "-NoProfile", "-NonInteractive", "-STA", "-ExecutionPolicy", "Bypass",
                 "-Command", script],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
            )
        except subprocess.TimeoutExpired:
            raise ValueError("Windows 文件选择器等待超时，请重试并检查任务栏中的选择窗口") from None
        if result.returncode:
            raise ValueError(result.stderr.strip() or "无法打开 Windows 文件选择器")
        encoded_path = result.stdout.strip()
        if not encoded_path:
            return {"cancelled": True}
        try:
            raw_path = base64.b64decode(encoded_path, validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("Windows 文件选择器返回了无效路径") from exc
        if kind == "dir":
            return self._picked_dir_result(raw_path)
        return self._picked_file_result(raw_path, kind=kind)

    def _pick_video_file_windows(self) -> dict[str, Any]:
        return self._pick_file_windows(kind="video")

    @staticmethod
    def _picked_file_result(raw_path: str, kind: str = "video") -> dict[str, Any]:
        path = Path(raw_path).resolve()
        if kind in {"timeline", "draft", "json"}:
            if not path.is_file() and not path.is_dir():
                raise ValueError("请选择存在的草稿目录或时间线文件")
            return {"cancelled": False, "path": str(path), "name": path.stem or path.name}
        allowed = {".mp4", ".mov", ".mkv", ".m4v", ".avi", ".webm", ".ts"}
        if not path.is_file() or path.suffix.lower() not in allowed:
            raise ValueError("请选择 MP4、MOV、MKV、M4V、AVI、WebM 或 TS 视频")
        return {"cancelled": False, "path": str(path), "name": path.stem}

    @staticmethod
    def _picked_video_result(raw_path: str) -> dict[str, Any]:
        return Application._picked_file_result(raw_path, kind="video")

    @staticmethod
    def _picked_dir_result(raw_path: str) -> dict[str, Any]:
        path = Path(raw_path).expanduser().resolve()
        if path.exists() and not path.is_dir():
            raise ValueError("请选择一个文件夹")
        path.mkdir(parents=True, exist_ok=True)
        return {"cancelled": False, "path": str(path), "name": path.name or str(path)}

    def invoke_tool(self, name: str, args: dict[str, Any]) -> Any:
        if name == "create_video_job":
            return self.create_job(args)
        if name == "list_video_jobs":
            return {"jobs": self.store.list_jobs()}
        if name == "get_video_job":
            job = self.store.get_job(str(args.get("job_id", "")))
            if not job:
                raise KeyError("任务不存在")
            job["deliverables"] = self.deliverable_info(job)
            return job
        if name == "retry_video_job":
            job_id = str(args.get("job_id", ""))
            if not self.store.get_job(job_id):
                raise KeyError("任务不存在")
            self.runner.retry(job_id)
            return {"job_id": job_id, "queued": True}
        if name == "restart_video_job":
            job_id = str(args.get("job_id", ""))
            self.runner.restart(job_id)
            return {"job_id": job_id, "restarted": True}
        if name == "delete_video_job":
            job_id = str(args.get("job_id", ""))
            return {"job_id": job_id, "deleted": self.runner.delete(job_id)}
        if name == "cancel_video_job":
            job_id = str(args.get("job_id", ""))
            return {"job_id": job_id, "cancelled": self.runner.cancel(job_id)}
        if name == "rerun_video_stage":
            job_id = str(args.get("job_id", ""))
            stage_id = str(args.get("stage_id", ""))
            self.runner.rerun_stage(job_id, stage_id)
            return {"job_id": job_id, "stage_id": stage_id, "queued": True}
        raise KeyError(f"未知工具: {name}")

    def settings(self, *, refresh_models: bool = False,
                 refresh_provider: str | None = None,
                 include_models: bool = True) -> dict[str, Any]:
        keys = ["engine_python", "skill_path", "mcp_enabled", "mcp_token",
                "ai_engine", "ai_provider", "ai_model", "jev_base_url", "export_dir", "ai_fallbacks", "cloud_server"]
        result = {key: self.store.get_setting(key) for key in keys}
        result["ai_fallbacks"] = result.get("ai_fallbacks") or []
        raw_jev_key = str(self.store.get_setting("jev_api_key") or "").strip()
        result["jev_api_key_configured"] = bool(raw_jev_key)
        if raw_jev_key:
            if len(raw_jev_key) <= 8:
                result["jev_api_key"] = "****"
            else:
                result["jev_api_key"] = f"{raw_jev_key[:3]}****{raw_jev_key[-4:]}"
        else:
            result["jev_api_key"] = ""
        result["engine_path"] = str(self.resource_root / "agent_video" / "engine")
        result["engine_bundled"] = True
        if include_models:
            target_provider = str(refresh_provider or "").strip().lower()
            refresh_workbuddy = refresh_models and target_provider in ("", "workbuddy")
            refresh_antigravity = refresh_models and target_provider in ("", "antigravity")
            result["ai_models"] = {
                "api": [{"id": self.store.get_setting("api_model", ""), "name": self.store.get_setting("api_model", "请先配置 API")}],
                "auto": [{"id": "auto", "name": "自动选择"}],
                "opencode": [
                    {"id": model_id, "name": name}
                    for model_id, name in [("auto", "默认配置"), *OPENCODE_FALLBACK_MODELS]
                ],
                "codex": [
                    {"id": model_id, "name": name} for model_id, name in CODEX_MODELS
                ],
                "workbuddy": [
                    {"id": model_id, "name": name}
                    for model_id, name in workbuddy_model_catalog(refresh=refresh_workbuddy)
                ],
                "antigravity": [
                    {"id": model_id, "name": name}
                    for model_id, name in antigravity_model_catalog(refresh=refresh_antigravity)
                ],
            }
            result["ai_model_catalogs"] = {
                "workbuddy": workbuddy_catalog_info(),
                "antigravity": antigravity_catalog_info(),
            }
        return result

    def test_ai_model(self, payload: dict[str, Any]) -> dict[str, Any]:
        """验证当前选择的 AI 提供方/模型能否完成一次结构化调用。"""
        provider = str(payload.get("provider")
                       or self.store.get_setting("ai_provider", "auto")).strip().lower() or "auto"
        model = str(payload.get("model")
                    or self.store.get_setting("ai_model", "auto")).strip() or "auto"
        if provider == "api":
            result = self.ai_access.test()
            return {"ok": True, "provider": "api", "model": model,
                    "message": result.get("message") or "API 连接成功"}
        from .pipeline.ai import probe_provider
        try:
            return probe_provider(provider=provider, model=model)
        except Exception as exc:  # 统一转成前端可读的 400 错误
            raise ValueError(str(exc) or "模型测试失败") from exc

    def update_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        allowed = {"engine_python", "skill_path", "mcp_enabled", "ai_engine", "ai_provider",
                   "ai_model", "jev_api_key", "jev_base_url", "export_dir", "ai_fallbacks", "cloud_server"}
        if "cloud_server" in payload:
            address = str(payload["cloud_server"] or "").strip().rstrip("/")
            parsed = urllib.parse.urlsplit(address)
            if address and (parsed.scheme not in {"http", "https"} or not parsed.hostname
                            or parsed.username or parsed.password or parsed.query or parsed.fragment):
                raise ValueError("请输入有效的 HTTP 或 HTTPS 云端服务器地址")
            payload = {**payload, "cloud_server": address}
        if "ai_engine" in payload and str(payload["ai_engine"]) not in {"llm", "jev"}:
            raise ValueError("ai_engine 必须是 llm 或 jev")
        if "ai_provider" in payload and str(payload["ai_provider"]) not in {
                "auto", "opencode", "codex", "workbuddy", "antigravity", "api"}:
            raise ValueError("ai_provider 无效")
        if "ai_fallbacks" in payload:
            from .ai_fallback import normalize_fallbacks
            payload = {**payload, "ai_fallbacks": normalize_fallbacks(payload["ai_fallbacks"])}
        for key in allowed & payload.keys():
            val = payload[key]
            if key == "jev_api_key":
                val_str = str(val or "").strip()
                if not val_str or "****" in val_str:
                    continue
                self.store.set_setting(key, val_str)
            elif key == "ai_fallbacks":
                self.store.set_setting(key, val)
            elif key == "mcp_enabled":
                self.store.set_setting(key, bool(val))
            else:
                self.store.set_setting(key, str(val))
        return self.settings()

    def skill(self) -> dict[str, Any]:
        path = Path(self.store.get_setting("skill_path", ""))
        content = path.read_text(encoding="utf-8") if path.is_file() else ""
        return {"path": str(path), "exists": path.is_file(), "content": content,
                "bytes": len(content.encode("utf-8"))}

    def save_skill(self, content: str) -> dict[str, Any]:
        path = Path(self.store.get_setting("skill_path", ""))
        if not content.lstrip().startswith("---") or "name:" not in content[:500] or "description:" not in content[:1000]:
            raise ValueError("Skill 必须包含带 name 和 description 的 YAML frontmatter")
        history = self.data_dir / "skill-history"
        history.mkdir(parents=True, exist_ok=True)
        if path.is_file():
            backup = history / f"SKILL-{utc_now().replace(':', '-')}.md"
            shutil.copy2(path, backup)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return self.skill()

    def mcp_info(self, host: str) -> dict[str, Any]:
        token = self.store.get_setting("mcp_token")
        url = f"http://{host}/mcp"
        return {
            "enabled": bool(self.store.get_setting("mcp_enabled", True)),
            "url": url,
            "token": token,
            "tools": tool_specs(),
            "configs": {
                "http": {"url": url, "headers": {"Authorization": f"Bearer {token}"}},
                "codex": {"mcp_servers": {"live-slicer": {"url": url, "bearer_token": token}}},
                "antigravity": {"mcpServers": {"live-slicer": {"url": url, "headers": {"Authorization": f"Bearer {token}"}}}},
                "workbuddy": {"name": "live-slicer", "transport": "streamableHttp", "url": url,
                              "headers": {"Authorization": f"Bearer {token}"}},
                "opencode": {"mcp": {"live-slicer": {"type": "remote", "url": url, "enabled": True,
                                                        "headers": {"Authorization": f"Bearer {token}"}}}},
            },
        }

    def rotate_token(self) -> str:
        token = secrets.token_urlsafe(24)
        self.store.set_setting("mcp_token", token)
        return token

    # ------------------------------------------------------------------ labeling
    def label_profile_info(self) -> dict[str, Any]:
        return {**profile_summary(self.label_overrides), "active": self.label_profile}

    def list_label_sessions(self) -> dict[str, Any]:
        sessions = self.store.list_label_sessions()
        return {"sessions": [
            {key: value for key, value in session.items() if key != "clauses"}
            | {"clause_count": len(session.get("clauses") or [])}
            for session in sessions
        ]}

    def get_label_session(self, session_id: str) -> dict[str, Any]:
        session = self.store.get_label_session(session_id)
        if not session:
            raise KeyError("标注会话不存在")
        return session

    def create_label_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        source = Path(str(payload.get("source_path", ""))).expanduser().resolve()
        if not source.is_file():
            raise ValueError(f"素材文件不存在: {source}")
        session_id = self.store.create_label_session(source_path=str(source))
        workdir = self.workspace_root / "labels" / session_id
        try:
            clauses = prepare_labels(str(source), str(workdir))
        except Exception:
            self.store.delete_label_session(session_id)
            raise
        self.store.set_label_clauses(session_id, clauses)
        return self.get_label_session(session_id)

    def save_label_decisions(self, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if not self.store.get_label_session(session_id):
            raise KeyError("标注会话不存在")
        decisions = payload.get("decisions")
        if not isinstance(decisions, dict):
            raise ValueError("decisions 必须是对象")
        self.store.set_label_decisions(session_id, decisions)
        return self.get_label_session(session_id)

    def delete_label_session(self, session_id: str) -> dict[str, Any]:
        return {"deleted": self.store.delete_label_session(session_id)}

    def label_patch(self, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        session = self.store.get_label_session(session_id)
        if not session:
            raise KeyError("标注会话不存在")
        decisions = payload.get("decisions")
        if not isinstance(decisions, dict):
            decisions = session.get("decisions") or {}
        patch = build_patch(session.get("clauses") or [], decisions)
        result: dict[str, Any] = {"patch": patch,
                                  "profile": profile_summary(self.label_overrides)}
        if payload.get("apply"):
            merged = merge_patch(self.label_overrides, patch)
            self.store.set_setting("label_overrides", merged)
            self.label_overrides = merged
            self.label_profile = activate_labels(merged)
            result["applied"] = {"overrides": merged,
                                 "summary": self.label_profile["summary"]}
            result["profile"] = profile_summary(merged)
        return result


class Handler(BaseHTTPRequestHandler):
    server_version = "SliceAgent/0.1"

    @property
    def app(self) -> Application:
        return self.server.app  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[http] {self.address_string()} {fmt % args}")

    def review_route(self, method, path, payload=None):
        if not path.startswith("/api/review/"):
            return False
        try:
            service = self.app.review
            parts = [urllib.parse.unquote(p) for p in path.strip("/").split("/")[2:]]
            payload = payload or {}
            result = None
            status_code = 200
            if parts == ["models"] and method == "GET":
                result = service.get_available_models()
            elif parts == ["config"] and method == "GET":
                result = {
                    **service.get_config(),
                    "available_models": service.get_available_models(),
                }
            elif parts == ["config"] and method == "POST":
                result = {
                    **service.update_config(payload),
                    "available_models": service.get_available_models(),
                }
            elif parts == ["status"] and method == "GET":
                result = service.status()
            elif parts == ["list"] and method == "GET":
                result = service.list_reviews()
            elif len(parts) == 2 and parts[0] == "detail" and method == "GET":
                result = service.get_detail(parts[1])
            elif parts == ["submit"] and method == "POST":
                raw_paths = payload.get("paths") if "paths" in payload else payload.get("path")
                result = service.submit(
                    raw_paths,
                    source=str(payload.get("source") or "manual"),
                    enable_compliance=(
                        payload.get("enable_compliance")
                        if "enable_compliance" in payload and payload.get("enable_compliance") is not None
                        else None
                    ),
                    force=bool(payload.get("force", False)),
                    subtitle_path=payload.get("subtitle_path"),
                    video_path=payload.get("video_path"),
                )
                status_code = 201
            elif len(parts) == 2 and parts[0] == "bind-video" and method == "POST":
                result = service.bind_video(
                    parts[1],
                    str(payload.get("video_path") or payload.get("path") or "").strip(),
                )
            elif len(parts) == 2 and parts[0] == "rebuild-draft" and method == "POST":
                result = service.rebuild_jianying_draft(
                    parts[1],
                    clips=payload.get("clips"),
                    video_path=payload.get("video_path"),
                    draft_name=payload.get("draft_name"),
                    draft_root=payload.get("draft_root"),
                )
            elif parts == ["scan-folder"] and method == "POST":
                result = service.scan_folder(
                    folder=payload.get("folder") or payload.get("path"),
                    auto_enqueue=bool(payload.get("auto_enqueue", False)),
                    enable_compliance=(
                        payload.get("enable_compliance")
                        if "enable_compliance" in payload and payload.get("enable_compliance") is not None
                        else None
                    ),
                    force=bool(payload.get("force", False)),
                )
            elif len(parts) == 2 and parts[0] == "retry" and method == "POST":
                result = service.retry(
                    parts[1],
                    enable_compliance=(
                        payload.get("enable_compliance")
                        if "enable_compliance" in payload and payload.get("enable_compliance") is not None
                        else None
                    ),
                )
            elif len(parts) == 2 and parts[0] == "item" and method == "DELETE":
                result = service.delete(parts[1])
            elif len(parts) == 2 and parts[0] == "open-folder" and method == "POST":
                result = service.open_folder(parts[1])
            elif len(parts) == 2 and parts[0] == "video" and method == "GET":
                video_path = service.get_video_path(parts[1])
                self.send_media(video_path)
                return True
            if result is None:
                self.json_response({"error": "成品终审接口不存在"}, 404)
            else:
                self.json_response(result, status_code)
        except KeyError as exc:
            self.json_response({"error": str(exc).strip("'")}, 404)
        except (ValueError, FileNotFoundError) as exc:
            self.json_response({"error": str(exc)}, 400)
        except Exception as exc:
            self.json_response({"error": str(exc)}, 500)
        return True

    def postprocess_route(self, method, path, payload=None):
        if not path.startswith("/api/postprocess/"):
            return False
        try:
            service = self.app.postprocess
            parts = path.strip("/").split("/")[2:]
            payload = payload or {}
            result = None
            if parts == ["library"] and method == "GET":
                result = service.library()
            elif parts == ["assets"] and method == "POST":
                result = service.import_asset(payload)
            elif parts == ["folder"] and method == "POST":
                result = service.scan_folder(payload)
            elif parts == ["watcher"] and method in {"GET", "POST"}:
                result = service.watcher.configure(payload) if method == "POST" else service.watcher.status()
            elif parts == ["watcher", "stop"] and method == "POST":
                result = service.watcher.pause()
            elif len(parts) == 3 and parts[0] == "watcher" and parts[2] == "retry" and method == "POST":
                result = service.watcher.retry(parts[1])
            elif parts == ["materials"] and method in {"GET", "POST"}:
                result = service.materials.start(payload) if method == "POST" else service.materials.jobs()
            elif len(parts) == 3 and parts[0] == "materials" and parts[2] == "cancel" and method == "POST":
                result = service.materials.cancel(parts[1])
            elif parts == ["texture"] and method == "POST":
                result = service.generate_texture()
            elif parts == ["jobs"]:
                result = service.submit(payload) if method == "POST" else service.exports()
            elif len(parts) == 3 and parts[0] == "jobs" and parts[2] == "cancel" and method == "POST":
                result = service.cancel(parts[1])
            elif len(parts) == 3 and parts[0] == "jobs" and parts[2] == "output" and method == "GET":
                job = service.get_export(parts[1])
                if job["status"] != "completed":
                    raise ValueError("任务尚未完成")
                self.send_media(Path(job["output"]))
                return True
            elif len(parts) == 2 and parts[0] == "assets" and method == "GET":
                asset = service.asset(service.library_id, parts[1])
                self.send_media(Path(asset["path"]))
                return True
            elif parts == ["settings"] and method in {"GET", "PUT"}:
                result = service.settings(payload if method == "PUT" else None)
            elif parts == ["music"] and method in {"GET", "POST"}:
                result = service.music.start(payload) if method == "POST" else service.music.jobs()
            elif parts == ["music-runtime"] and method in {"GET", "POST"}:
                result = service.runtime.start() if method == "POST" else service.runtime.status()
            elif parts == ["music-runtime", "stop"] and method == "POST":
                result = service.runtime.stop()
            if result is None:
                self.json_response({"error": "后处理接口不存在"}, 404)
            else:
                self.json_response(result, 201 if method == "POST" else 200)
        except KeyError as exc:
            self.json_response({"error": str(exc)}, 404)
        except (ValueError, FileNotFoundError) as exc:
            self.json_response({"error": str(exc)}, 400)
        except Exception as exc:
            self.json_response({"error": str(exc)}, 500)
        return True

    def editor_route(self, method, path, payload=None):
        if not path.startswith("/api/editor/"):
            return False
        from .editor.service import Conflict
        try:
            service = self.app.editor
            parts = path.strip("/").split("/")[2:]
            payload = payload or {}
            result = None
            if parts == ["settings"]:
                result = service.settings(payload if method == "PUT" else None)
            elif parts == ["projects"]:
                result = service.create(payload) if method == "POST" else service.list_projects()
            elif parts == ["exports"] and method == "GET":
                result = service.exports()
            elif len(parts) == 2 and parts[0] == "speech" and method == "GET":
                result = service.speech.get(parts[1])
            elif len(parts) == 3 and parts[0] == "speech" and parts[2] == "cancel" and method == "POST":
                result = service.speech.cancel(parts[1])
            elif len(parts) == 3 and parts[0] == "exports" and parts[2] == "cancel" and method == "POST":
                result = service.cancel(parts[1])
            elif len(parts) == 2 and parts[0] == "projects":
                result = service.save(parts[1], payload) if method == "PUT" else service.get(parts[1])
            elif len(parts) == 3 and parts[0] == "projects" and method == "POST":
                if parts[2] == "assets":
                    result = service.register(parts[1], str(payload.get("path") or ""))
                elif parts[2] == "export":
                    result = service.export(parts[1], payload)
                elif parts[2] == "speech":
                    result = service.speech.start(parts[1], payload)
            elif len(parts) in {4, 5} and parts[0] == "projects" and parts[2] == "assets" and method == "GET":
                asset = service.asset(parts[1], parts[3])
                if len(parts) == 4:
                    self.send_media(Path(asset["path"]))
                    return True
                if parts[4] in {"thumbnail", "waveform"}:
                    cached = service.cache(parts[1], parts[3], parts[4])
                    if parts[4] == "waveform":
                        result = {"peaks": json.loads(cached.read_text(encoding="utf-8"))}
                    else:
                        self.send_file(cached)
                        return True
            if result is None:
                self.json_response({"error": "剪辑接口不存在"}, 404)
            else:
                self.json_response(result, 201 if method == "POST" else 200)
        except Conflict as exc:
            self.json_response({"error": str(exc)}, 409)
        except KeyError as exc:
            self.json_response({"error": str(exc)}, 404)
        except (ValueError, FileNotFoundError) as exc:
            self.json_response({"error": str(exc)}, 400)
        except Exception as exc:
            self.json_response({"error": str(exc)}, 500)
        return True

    def send_media(self, path):
        """Stream registered local media, including valid suffix/seek ranges."""
        size = path.stat().st_size
        start, end, code = 0, size - 1, 200
        spec = self.headers.get("Range", "")
        if spec:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", spec)
            if not match or not any(match.groups()):
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            left, right = match.groups()
            start = int(left) if left else max(0, size - int(right))
            end = min(size - 1, int(right)) if left and right else size - 1
            if start >= size or end < start:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with path.open("rb") as handle:
                handle.seek(start)
                remaining = end - start + 1
                while remaining > 0:
                    chunk = handle.read(min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:
        try:
            if not self.desktop_authorized():
                return self.json_response({"error": "桌面会话验证失败"}, 403)
            path, _, query = self.path.partition("?")
            if path == "/api/ai/access":
                return self.json_response(self.app.ai_access.status())
            if path == "/api/cloud/catalog":
                from .cloud_catalog import catalog
                return self.json_response(catalog(self.app.root))
            if path.startswith("/api/cloud/catalog/") and path.endswith("/content"):
                from .cloud_catalog import output_file
                try:
                    return self.send_media(output_file(self.app.root, path.split("/")[4]))
                except KeyError as exc:
                    return self.json_response({"error": str(exc)}, 404)
            if self.postprocess_route("GET", path) or self.editor_route("GET", path) or self.review_route("GET", path):
                return
            if path == "/api/smart-v3/jobs":
                return self.json_response(self.app.smart.list_jobs())
            if path.startswith("/api/smart-v3/jobs/"):
                parts = path.strip("/").split("/")
                try:
                    if len(parts) == 6 and parts[4] == "artifacts":
                        return self.send_file(self.app.smart.artifact(parts[3], parts[5]))
                    if len(parts) == 4:
                        return self.json_response(self.app.smart.get_job(parts[3]))
                    return self.json_response({"error": "Not found"}, 404)
                except KeyError as exc:
                    return self.json_response({"error": str(exc)}, 404)
            if path == "/api/health":
                return self.json_response({"ok": True, "version": "0.1.0"})
            if path == "/api/dashboard":
                return self.json_response(self.app.store.dashboard())
            if path == "/api/rules/vocab":
                from . import vocab_rules
                return self.json_response(vocab_rules.vocab_payload(self.app.data_dir / "vocab_rules.json"))
            if path == "/api/pipeline-lite/dedup-config":
                return self.json_response(self.app.get_pipeline_lite_dedup_config())
            if path == "/api/rules/pipeline":
                from .rule_pipeline import load_settings
                return self.json_response(load_settings(self.app.data_dir / "rule_pipeline.json"))
            if path == "/api/rules/filler":
                from .filler_rules import load_rules
                return self.json_response(load_rules(self.app.data_dir / "filler_rules.json"))
            if path == "/api/rules/breath/jobs":
                return self.json_response(self.app.filler_test_jobs())
            if path.startswith("/api/rules/breath/trials/"):
                parts = path.strip("/").split("/")
                if len(parts) == 5:
                    return self.json_response(self.app.breath_trials.read(parts[4]))
                if len(parts) == 6:
                    return self.send_media(self.app.breath_trials.media(parts[4], parts[5]))
                raise ValueError("无效的气口测试地址")
            if path == "/api/rules/filler/jobs":
                return self.json_response(self.app.filler_test_jobs())
            if path.startswith("/api/rules/filler/trials/"):
                parts = path.strip("/").split("/")
                if len(parts) == 5:
                    return self.json_response(self.app.filler_trials.read(parts[4]))
                if len(parts) == 6:
                    return self.send_media(self.app.filler_trials.media(parts[4], parts[5]))
                raise ValueError("无效的口头词预览地址")
            if path == "/api/rules/pinyin":
                from .pinyin_rules import load_rules
                return self.json_response(load_rules(self.app.data_dir / "pinyin_rules.json"))
            if path == "/api/rules/pinyin/jobs":
                return self.json_response(self.app.pinyin_test_jobs())
            if path == "/api/rules/repetition/jobs":
                return self.json_response(self.app.pinyin_test_jobs())
            if path == "/api/jobs":
                args = urllib.parse.parse_qs(query)
                if "page" in args:
                    try:
                        result = self.app.store.queue_jobs(
                            page=int(args["page"][0]), page_size=int(args.get("page_size", ["20"])[0]),
                            status=args.get("status", ["all"])[0], query=args.get("q", [""])[0],
                            group=args.get("group", ["status"])[0])
                    except ValueError:
                        return self.json_response({"error": "分页参数必须为整数"}, 400)
                    return self.json_response(result)
                return self.json_response({"jobs": self.app.store.list_jobs()})
            if path == "/api/viral-v2/references":
                return self.json_response(self.app.viral.list_references())
            if path.startswith("/api/viral-v2/references/"):
                reference_id = path.removeprefix("/api/viral-v2/references/").strip("/")
                try:
                    return self.json_response(self.app.viral.get_reference(reference_id))
                except KeyError as exc:
                    return self.json_response({"error": str(exc)}, 404)
            if path == "/api/viral-v2/jobs":
                return self.json_response(self.app.viral.list_jobs())
            if path.startswith("/api/viral-v2/jobs/"):
                job_id = path.removeprefix("/api/viral-v2/jobs/").strip("/")
                try:
                    return self.json_response(self.app.viral.get_job(job_id))
                except KeyError as exc:
                    return self.json_response({"error": str(exc)}, 404)
            if path == "/api/jianying/drafts":
                return self.json_response(self.app.list_jianying_drafts())
            if path.startswith("/api/jianying/covers/"):
                draft_id = path.removeprefix("/api/jianying/covers/").strip("/")
                cover = self.app.jianying_cover(draft_id)
                if not cover or not cover.is_file():
                    return self.send_error(404)
                return self.send_file(cover)
            if path.startswith("/api/jobs/") and path.endswith("/clauses"):
                job_id = path[len("/api/jobs/"):-len("/clauses")].strip("/")
                if not job_id:
                    return self.json_response({"error": "job_id 不能为空"}, 400)
                try:
                    return self.json_response(self.app.job_clauses(job_id))
                except KeyError as exc:
                    return self.json_response({"error": str(exc)}, 404)
            if path.startswith("/api/jobs/"):
                job_id = path.removeprefix("/api/jobs/").strip("/")
                job = self.app.store.get_job(job_id)
                if job:
                    job["runtime"] = self.app.runner.runtime(job_id)
                    job["deliverables"] = self.app.deliverable_info(job)
                return self.json_response(job or {"error": "任务不存在"}, 200 if job else 404)
            if path == "/api/settings":
                qs = urllib.parse.parse_qs(query)
                return self.json_response(self.app.settings(
                    refresh_models=qs.get("refresh_models") == ["1"],
                    refresh_provider=(qs.get("provider") or [None])[0],
                    include_models=qs.get("include_models") != ["0"],
                ))
            if path == "/api/skill":
                return self.json_response(self.app.skill())
            if path == "/api/mcp":
                return self.json_response(self.app.mcp_info(self.headers.get("Host", "127.0.0.1:8788")))
            if path == "/api/label/profile":
                return self.json_response(self.app.label_profile_info())
            if path == "/api/label/sessions":
                return self.json_response(self.app.list_label_sessions())
            if path.startswith("/api/label/sessions/"):
                session_id = path.removeprefix("/api/label/sessions/").strip("/")
                try:
                    return self.json_response(self.app.get_label_session(session_id))
                except KeyError as exc:
                    return self.json_response({"error": str(exc)}, 404)
            if path.startswith("/api/artifacts/") and path.endswith("/content"):
                artifact_id = path.split("/")[3]
                return self.send_artifact(artifact_id)
            if path == "/mcp":
                return self.json_response({"name": "agent-live-sliced-video", "transport": "streamable-http", "hint": "Use POST JSON-RPC"}, 405)
            return self.send_static(path)
        except Exception as exc:
            self.json_response({"error": str(exc)}, 500)

    def do_POST(self) -> None:
        try:
            if not self.desktop_authorized():
                return self.json_response({"error": "桌面会话验证失败"}, 403)
            path = self.path.partition("?")[0]
            payload = self.read_json()
            if path == "/api/rules/vocab/block":
                from . import vocab_rules
                terms = payload.get("terms") if "terms" in payload else (payload.get("term") or payload.get("text"))
                return self.json_response(vocab_rules.add_blocked_terms(terms, self.app.data_dir / "vocab_rules.json"))
            if path == "/api/pipeline-lite/dedup-config/reset":
                return self.json_response(self.app.reset_pipeline_lite_dedup_config())
            if path == "/api/pipeline-lite/dedup-config/scan-folder":
                return self.json_response(self.app.scan_pipeline_lite_dedup_folder(payload))
            if path == "/api/rules/vocab/allow":
                from . import vocab_rules
                terms = payload.get("terms") if "terms" in payload else (payload.get("term") or payload.get("text"))
                return self.json_response(vocab_rules.add_allowed_terms(terms, self.app.data_dir / "vocab_rules.json"))
            if path == "/api/rules/vocab/builtin/toggle":
                from . import vocab_rules
                return self.json_response(
                    vocab_rules.toggle_builtin_blocked(
                        str(payload.get("term") or ""),
                        enabled=payload.get("enabled") if "enabled" in payload else None,
                        path=self.app.data_dir / "vocab_rules.json",
                    )
                )
            if path == "/api/rules/vocab/test":
                from . import vocab_rules
                return self.json_response(
                    vocab_rules.test_text_against_s2(
                        str(payload.get("text") or ""),
                        vocab_path=self.app.data_dir / "vocab_rules.json",
                        pinyin_path=self.app.data_dir / "pinyin_rules.json",
                    )
                )
            if path == "/api/rules/breath/test":
                return self.json_response(self.app.breath_trials.start(payload))
            if path == "/api/rules/filler/test":
                return self.json_response(self.app.test_filler_rules(payload))
            if path == "/api/rules/filler/render":
                return self.json_response(self.app.filler_trials.start(payload))
            if path == "/api/rules/filler":
                from .filler_rules import save_rule
                return self.json_response(save_rule(self.app.data_dir / "filler_rules.json", payload))
            if path == "/api/rules/pinyin/test":
                return self.json_response(self.app.test_pinyin_rules(payload))
            if path == "/api/rules/repetition/test":
                return self.json_response(self.app.test_repetition_rules(payload))
            if path == "/api/rules/pinyin":
                from .pinyin_rules import save_rule
                return self.json_response(save_rule(self.app.data_dir / "pinyin_rules.json", payload))
            if path.startswith('/api/ai/'):
                origin = self.headers.get('Origin')
                if origin and origin != f'http://{self.headers.get("Host")}':
                    return self.json_response({'error': '仅允许应用页面发起此操作'}, 403)
                actions = {
                    '/api/ai/config': lambda: self.app.ai_access.save(payload),
                    '/api/ai/test': self.app.ai_access.test,
                    '/api/ai/test-model': lambda: self.app.test_ai_model(payload),
                    '/api/ai/key/clear': self.app.ai_access.clear_key,
                    '/api/ai/codex/login': self.app.ai_access.login,
                    '/api/ai/codex/cancel': self.app.ai_access.cancel,
                    '/api/ai/codex/logout': self.app.ai_access.logout,
                }
                action = actions.get(path)
                if action: return self.json_response(action())
                return self.json_response({'error': 'Not found'}, 404)
            if path == "/api/desktop/shutdown" and os.environ.get("LIVECUT_DESKTOP_TOKEN"):
                self.json_response({"stopping": True})
                threading.Thread(target=self.server.shutdown, daemon=True).start()
                return
            if self.postprocess_route("POST", path, payload) or self.editor_route("POST", path, payload) or self.review_route("POST", path, payload):
                return
            if path == "/api/smart-v3/drafts/timelines":
                return self.json_response(self.app.smart.list_draft_timelines(payload))
            if path == "/api/smart-v3/jobs":
                return self.json_response(self.app.smart.create_job(payload), 201)
            if path.startswith("/api/smart-v3/jobs/"):
                parts = path.strip("/").split("/")
                if len(parts) == 5 and parts[4] in {"run", "retry"}:
                    return self.json_response(self.app.smart.run(parts[3], retry=parts[4] == "retry"))
                return self.json_response({"error": "Not found"}, 404)
            if path == "/api/files/pick":
                kind = str(payload.get("kind") or "video")
                return self.json_response(self.app.pick_file(kind=kind))
            if path == "/api/timeline/inspect":
                return self.json_response(self.app.inspect_timeline(payload))
            if path == "/api/timeline/list":
                return self.json_response(self.app.list_timelines(payload))
            if path == "/api/jobs":
                return self.json_response(self.app.create_job(payload), 201)
            if path == "/api/viral-v2/references":
                return self.json_response(self.app.viral.create_reference(payload), 201)
            if path.startswith("/api/viral-v2/references/") and path.endswith("/analyze"):
                reference_id = path[len("/api/viral-v2/references/"):-len("/analyze")].strip("/")
                return self.json_response(self.app.viral.analyze_reference(reference_id))
            if path == "/api/viral-v2/jobs":
                return self.json_response(self.app.viral.create_job(payload), 201)
            if path.startswith("/api/jobs/"):
                parts = path.strip("/").split("/")
                if len(parts) == 4:
                    job_id, action = parts[2], parts[3]
                    if action == "pause":
                        self.app.runner.pause(job_id)
                        return self.json_response({"status": self.app.store.get_job(job_id)["status"]})
                    if action == "resume":
                        self.app.runner.resume(job_id)
                        return self.json_response({"queued": True})
                    if action == "cancel":
                        return self.json_response({"cancelled": self.app.runner.cancel(job_id)})
                    if action == "retry":
                        self.app.runner.retry(job_id)
                        return self.json_response({"queued": True})
                    if action == "restart":
                        self.app.runner.restart(job_id)
                        return self.json_response({"restarted": True})
                    if action == "delete":
                        return self.json_response({"deleted": self.app.runner.delete(job_id)})
                    if action == "delivered":
                        return self.json_response({"delivered": self.app.runner.mark_delivered(job_id)})
                    if action == "open-folder":
                        target = str(payload.get("target") or "").strip().lower() or None
                        return self.json_response(self.app.open_deliverable_folder(job_id, target=target))
                    if action == "rerun-stage":
                        stage_id = str(payload.get("stage_id") or "")
                        self.app.runner.rerun_stage(
                            job_id, stage_id,
                            force_refresh=bool(payload.get("force_refresh", False)),
                        )
                        return self.json_response({"queued": True, "stage_id": stage_id})
            if path == "/api/mcp/token":
                return self.json_response({"token": self.app.rotate_token()})
            if path == "/api/label/sessions":
                return self.json_response(self.app.create_label_session(payload), 201)
            if path.startswith("/api/label/sessions/") and path.endswith("/patch"):
                session_id = path[len("/api/label/sessions/"):-len("/patch")].strip("/")
                return self.json_response(self.app.label_patch(session_id, payload))
            if path == "/mcp":
                if not self.authorized_mcp():
                    return self.json_response({"error": "Unauthorized"}, 401)
                status, result = self.app.mcp.handle(payload)
                if result is None:
                    self.send_response(status)
                    self.end_headers()
                    return
                return self.json_response(result, status, {"MCP-Protocol-Version": "2025-06-18"})
            return self.json_response({"error": "Not found"}, 404)
        except (ValueError, KeyError) as exc:
            self.json_response({"error": str(exc)}, 400)
        except Exception as exc:
            self.json_response({"error": str(exc)}, 500)

    def do_PUT(self) -> None:
        try:
            if not self.desktop_authorized():
                return self.json_response({"error": "桌面会话验证失败"}, 403)
            path = self.path.partition("?")[0]
            payload = self.read_json()
            if path == "/api/pipeline-lite/dedup-config":
                return self.json_response(self.app.save_pipeline_lite_dedup_config(payload))
            if path.startswith("/api/rules/pipeline/"):
                from .rule_pipeline import save_setting
                return self.json_response(save_setting(self.app.data_dir / "rule_pipeline.json", path.rsplit("/", 1)[1], payload))
            if path.startswith("/api/rules/filler/"):
                from .filler_rules import save_rule
                return self.json_response(save_rule(self.app.data_dir / "filler_rules.json", payload, path.rsplit("/", 1)[1]))
            if path.startswith("/api/rules/pinyin/"):
                from .pinyin_rules import save_rule
                return self.json_response(save_rule(self.app.data_dir / "pinyin_rules.json", payload, path.rsplit("/", 1)[1]))
            if self.postprocess_route("PUT", path, payload) or self.editor_route("PUT", path, payload):
                return
            if path.startswith("/api/jianying/drafts/"):
                draft_id = path.removeprefix("/api/jianying/drafts/").strip("/")
                return self.json_response(self.app.update_jianying_draft(draft_id, payload))
            if path == "/api/settings":
                return self.json_response(self.app.update_settings(payload))
            if path == "/api/skill":
                return self.json_response(self.app.save_skill(str(payload.get("content", ""))))
            if path.startswith("/api/label/sessions/"):
                session_id = path.removeprefix("/api/label/sessions/").strip("/")
                return self.json_response(self.app.save_label_decisions(session_id, payload))
            return self.json_response({"error": "Not found"}, 404)
        except ValueError as exc:
            self.json_response({"error": str(exc)}, 400)
        except Exception as exc:
            self.json_response({"error": str(exc)}, 500)

    def do_DELETE(self) -> None:
        try:
            if not self.desktop_authorized():
                return self.json_response({"error": "桌面会话验证失败"}, 403)
            path, _, query = self.path.partition("?")
            if self.review_route("DELETE", path):
                return
            if path == "/api/rules/vocab/block" or path.startswith("/api/rules/vocab/block/"):
                from . import vocab_rules
                args = urllib.parse.parse_qs(query)
                terms: Any = None
                if path.startswith("/api/rules/vocab/block/"):
                    terms = urllib.parse.unquote(path[len("/api/rules/vocab/block/"):])
                elif args.get("term"):
                    terms = args["term"]
                else:
                    body = self.read_json()
                    terms = body.get("terms") if "terms" in body else (body.get("term") or body.get("text"))
                return self.json_response(vocab_rules.remove_blocked_terms(terms, self.app.data_dir / "vocab_rules.json"))
            if path == "/api/rules/vocab/allow" or path.startswith("/api/rules/vocab/allow/"):
                from . import vocab_rules
                args = urllib.parse.parse_qs(query)
                terms = None
                if path.startswith("/api/rules/vocab/allow/"):
                    terms = urllib.parse.unquote(path[len("/api/rules/vocab/allow/"):])
                elif args.get("term"):
                    terms = args["term"]
                else:
                    body = self.read_json()
                    terms = body.get("terms") if "terms" in body else (body.get("term") or body.get("text"))
                return self.json_response(vocab_rules.remove_allowed_terms(terms, self.app.data_dir / "vocab_rules.json"))
            if path.startswith("/api/rules/filler/"):
                from .filler_rules import delete_rule
                return self.json_response(delete_rule(self.app.data_dir / "filler_rules.json", path.rsplit("/", 1)[1]))
            if path.startswith("/api/rules/pinyin/"):
                from .pinyin_rules import delete_rule
                return self.json_response(delete_rule(self.app.data_dir / "pinyin_rules.json", path.rsplit("/", 1)[1]))
            if path.startswith("/api/smart-v3/jobs/"):
                parts = path.strip("/").split("/")
                if len(parts) == 4:
                    return self.json_response(self.app.smart.delete_job(parts[3]))
                return self.json_response({"error": "Not found"}, 404)
            if path.startswith("/api/label/sessions/"):
                session_id = path.removeprefix("/api/label/sessions/").strip("/")
                if not session_id:
                    raise ValueError("session_id 不能为空")
                return self.json_response(self.app.delete_label_session(session_id))
            if path.startswith("/api/jobs/"):
                job_id = path.removeprefix("/api/jobs/").strip("/")
                if not job_id:
                    raise ValueError("job_id 不能为空")
                deleted = self.app.runner.delete(job_id)
                return self.json_response({"deleted": deleted})
            if path.startswith("/api/viral-v2/references/"):
                reference_id = path.removeprefix("/api/viral-v2/references/").strip("/")
                if not reference_id:
                    raise ValueError("reference_id 不能为空")
                return self.json_response(self.app.viral.delete_reference(reference_id))
            self.send_error(404, "未找到端点")
        except (ValueError, KeyError) as exc:
            self.json_response({"error": str(exc)}, 400)
        except Exception as exc:
            self.json_response({"error": str(exc)}, 500)

    def authorized_mcp(self) -> bool:
        if not self.app.store.get_setting("mcp_enabled", True):
            return False
        expected = self.app.store.get_setting("mcp_token", "")
        return secrets.compare_digest(self.headers.get("Authorization", ""), f"Bearer {expected}")

    def desktop_authorized(self) -> bool:
        token = os.environ.get("LIVECUT_DESKTOP_TOKEN")
        # MCP clients retain their separate Bearer authentication.
        return not token or self.path.partition("?")[0] == "/mcp" or secrets.compare_digest(
            self.headers.get("X-LiveCut-Desktop", ""), token)

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 10 * 1024 * 1024:
            raise ValueError("请求过大")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8"))

    def json_response(self, value: Any, status: int = 200,
                      headers: dict[str, str] | None = None) -> None:
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, val in (headers or {}).items():
            self.send_header(key, val)
        self.end_headers()
        self.wfile.write(body)

    def send_static(self, path: str) -> None:
        relative = "index.html" if path in {"", "/"} else urllib.parse.unquote(path.lstrip("/"))
        target = (self.app.web_root / relative).resolve()
        if self.app.web_root not in target.parents and target != self.app.web_root:
            return self.send_error(403)
        if not target.is_file():
            target = self.app.web_root / "index.html"
        body = target.read_bytes()
        mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path: Path) -> None:
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, max-age=60")
        self.end_headers()
        self.wfile.write(body)

    def send_artifact(self, artifact_id: str) -> None:
        artifact = self.app.store.get_artifact(artifact_id)
        if not artifact:
            return self.send_error(404)
        path = Path(artifact["path"])
        if not path.is_file():
            return self.send_error(404)
        total = path.stat().st_size
        start, end, status = 0, total - 1, 200
        range_header = self.headers.get("Range")
        if range_header and range_header.startswith("bytes="):
            spec = range_header[6:].split(",", 1)[0]
            left, _, right = spec.partition("-")
            start = int(left or 0)
            end = min(int(right) if right else total - 1, total - 1)
            status = 206
        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", artifact.get("mime_type") or mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.send_header("Content-Disposition", f"inline; filename*=UTF-8''{urllib.parse.quote(path.name)}")
        self.end_headers()
        with path.open("rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining:
                chunk = handle.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], app: Application):
        super().__init__(address, Handler)
        self.app = app


class ServiceSession:
    """Shared lifecycle for CLI and desktop; owns lock, HTTP server and workers."""
    def __init__(self, root: Path, host='127.0.0.1', port=8788, data_root=None, vault=None):
        self.root, self.data_root = Path(root), Path(data_root or root)
        self.host, self.port, self.vault = host, port, vault
        self.lock = DataLock(self.data_root)
        self.server = self.app = self.connector = self.thread = None

    def __enter__(self):
        self.lock.__enter__()
        try:
            self.app = Application(self.root, self.data_root, vault=self.vault)
            self.server = Server((self.host, self.port), self.app)
            self.app.runner.start()
            from .remote_control import RemoteConnector
            self.connector = RemoteConnector.from_environment(self.app)
            if self.connector: self.connector.start()
            self.thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.2}, daemon=True)
            self.thread.start()
            return self
        except BaseException:
            self.close()
            raise

    @property
    def url(self):
        return f'http://{self.host}:{self.server.server_address[1]}'

    def close(self):
        if self.connector: self.connector.stop()
        if self.app:
            self.app.ai_access.close()
            self.app.runner.stop()
            if self.app._editor is not None:
                self.app._editor.close()
            if self.app._postprocess is not None:
                self.app._postprocess.close()
            if self.app._review is not None:
                self.app._review.close()
        if self.server:
            if self.thread:
                self.server.shutdown()
                self.thread.join(timeout=3)
            self.server.server_close()
        self.lock.__exit__(None, None, None)

    def __exit__(self, *_):
        self.close()


def serve(root: Path, host: str = "127.0.0.1", port: int = 8788, data_root=None) -> None:
    with ServiceSession(root, host, port, data_root=data_root) as session:
        if os.environ.get('LIVECUT_DESKTOP_TOKEN'):
            print('LIVECUT_READY ' + json.dumps({'port': session.server.server_port}), flush=True)
        print(f'LiveCut: {session.url}', flush=True)
        try:
            session.thread.join()
        except KeyboardInterrupt:
            pass
