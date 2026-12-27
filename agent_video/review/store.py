# -*- coding: utf-8 -*-
"""成品终审配置、历史记录与 ASR 缓存的线程安全持久化存储。"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_CONFIG: dict[str, Any] = {
    "watch_enabled": False,
    "watch_dir": "",
    "watch_only_new": True,
    "enable_compliance": True,
    "allow_asr_fallback": False,
    "poll_interval_sec": 3,
    "review_ai_provider": "",
    "review_ai_model": "",
}

VALID_SOURCES = frozenset({"manual", "folder", "watcher"})
VALID_STATUSES = frozenset({"stabilizing", "transcribing", "reviewing", "done", "failed"})


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_path_key(path: str | Path) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    try:
        resolved = os.path.abspath(str(Path(raw).expanduser()))
    except OSError:
        resolved = os.path.abspath(raw)
    return os.path.normcase(resolved)


def compute_file_fingerprint(path: str | Path) -> tuple[int, int, str]:
    """返回 ``(size, mtime_ns, fingerprint)``，其中指纹格式为 ``size:mtime_ns``。"""
    stat = Path(path).stat()
    size = int(stat.st_size)
    mtime_ns = int(stat.st_mtime_ns)
    return size, mtime_ns, f"{size}:{mtime_ns}"


def _asr_cache_key(file_path: str | Path, fingerprint: str) -> str:
    norm = normalize_path_key(file_path)
    digest = hashlib.sha256(f"{norm}|{fingerprint}".encode("utf-8")).hexdigest()
    return digest[:24]


def _atomic_write_json(target: Path, payload: Any) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def normalize_config(raw: Any, base: dict[str, Any] | None = None) -> dict[str, Any]:
    merged = dict(DEFAULT_CONFIG)
    if isinstance(base, dict):
        merged.update(base)
    if isinstance(raw, dict):
        for key in DEFAULT_CONFIG:
            if key in raw and raw[key] is not None:
                merged[key] = raw[key]

    watch_dir = str(merged.get("watch_dir") or "").strip()
    try:
        poll_val = float(merged.get("poll_interval_sec", 3))
    except (TypeError, ValueError):
        poll_val = 3.0
    poll_val = max(0.5, min(300.0, poll_val))
    poll_interval: int | float = int(poll_val) if poll_val.is_integer() else round(poll_val, 2)

    review_ai_provider = str(merged.get("review_ai_provider") or "").strip().lower()
    review_ai_model = str(merged.get("review_ai_model") or "").strip()

    return {
        "watch_enabled": bool(merged.get("watch_enabled", False)),
        "watch_dir": watch_dir,
        "watch_only_new": bool(merged.get("watch_only_new", True)),
        "enable_compliance": bool(merged.get("enable_compliance", True)),
        "allow_asr_fallback": bool(merged.get("allow_asr_fallback", False)),
        "poll_interval_sec": poll_interval,
        "review_ai_provider": review_ai_provider,
        "review_ai_model": review_ai_model,
    }


class ReviewStore:
    """线程安全的成品终审配置、历史与 ASR 缓存存储。"""

    def __init__(self, data_dir: str | Path) -> None:
        self.data_dir = Path(data_dir)
        self.config_path = self.data_dir / "review_config.json"
        self.history_path = self.data_dir / "review_history.json"
        self.asr_cache_dir = self.data_dir / "review_asr_cache"
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Config
    # ------------------------------------------------------------------
    def load_config(self) -> dict[str, Any]:
        with self._lock:
            if not self.config_path.is_file():
                return dict(DEFAULT_CONFIG)
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return dict(DEFAULT_CONFIG)
            return normalize_config(raw)

    def save_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("配置必须是 JSON 对象")
        with self._lock:
            current = self.load_config()
            updated = normalize_config(patch, base=current)
            _atomic_write_json(self.config_path, updated)
            return copy.deepcopy(updated)

    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------
    def _load_items_unlocked(self) -> list[dict[str, Any]]:
        if not self.history_path.is_file():
            return []
        try:
            raw = json.loads(self.history_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        items = raw.get("items") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        if not isinstance(items, list):
            return []
        cleaned = [item for item in items if isinstance(item, dict) and item.get("id")]
        cleaned.sort(key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")), reverse=True)
        return cleaned

    def _save_items_unlocked(self, items: list[dict[str, Any]]) -> None:
        ordered = sorted(
            items,
            key=lambda item: (str(item.get("created_at") or ""), str(item.get("id") or "")),
            reverse=True,
        )
        _atomic_write_json(self.history_path, {"version": 1, "items": ordered})

    def list_items(self) -> list[dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self._load_items_unlocked())

    def get_item(self, item_id: str) -> dict[str, Any] | None:
        target_id = str(item_id or "").strip()
        if not target_id:
            return None
        with self._lock:
            for item in self._load_items_unlocked():
                if item.get("id") == target_id:
                    return copy.deepcopy(item)
        return None

    def create_item(
        self,
        *,
        file_path: str | Path,
        fingerprint: str,
        file_size: int,
        file_mtime_ns: int,
        source: str = "manual",
        enable_compliance: bool = True,
        status: str = "stabilizing",
        subtitle_path: str | Path | None = None,
        video_path: str | Path | None = None,
        transcript_source: str = "",
        subtitle_format: str = "",
        has_timestamps: bool = True,
    ) -> dict[str, Any]:
        resolved = str(Path(file_path).expanduser().resolve())
        resolved_sub = str(Path(subtitle_path).expanduser().resolve()) if subtitle_path else ""
        resolved_vid = str(Path(video_path).expanduser().resolve()) if video_path else ""
        src = source if source in VALID_SOURCES else "manual"
        st = status if status in VALID_STATUSES else "stabilizing"
        now = utc_now_iso()
        item_id = f"rev_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        record: dict[str, Any] = {
            "id": item_id,
            "file_path": resolved,
            "file_name": Path(resolved).name,
            "subtitle_path": resolved_sub,
            "video_path": resolved_vid,
            "transcript_source": str(transcript_source or ""),
            "subtitle_format": str(subtitle_format or ""),
            "has_timestamps": bool(has_timestamps),
            "fingerprint": fingerprint,
            "file_size": int(file_size),
            "file_mtime_ns": int(file_mtime_ns),
            "source": src,
            "status": st,
            "enable_compliance": bool(enable_compliance),
            "duration_sec": 0.0,
            "clause_count": 0,
            "long_segments": [],
            "compliance_hits": [],
            "quality_signals": {},
            "result": None,
            "used_ai_provider": "",
            "used_ai_model": "",
            "used_ai_label": "",
            "clauses": [],
            "rebuilt_draft": None,
            "created_at": now,
            "updated_at": now,
            "error": "",
        }
        with self._lock:
            items = self._load_items_unlocked()
            items.insert(0, record)
            self._save_items_unlocked(items)
            return copy.deepcopy(record)

    def update_item(self, item_id: str, **fields: Any) -> dict[str, Any] | None:
        target_id = str(item_id or "").strip()
        if not target_id:
            return None
        with self._lock:
            items = self._load_items_unlocked()
            for index, item in enumerate(items):
                if item.get("id") == target_id:
                    updated = dict(item)
                    for key, value in fields.items():
                        if key == "status" and value not in VALID_STATUSES:
                            continue
                        updated[key] = value
                    updated["updated_at"] = utc_now_iso()
                    items[index] = updated
                    self._save_items_unlocked(items)
                    return copy.deepcopy(updated)
        return None

    def delete_item(self, item_id: str) -> bool:
        target_id = str(item_id or "").strip()
        if not target_id:
            return False
        with self._lock:
            items = self._load_items_unlocked()
            kept = [item for item in items if item.get("id") != target_id]
            if len(kept) == len(items):
                return False
            self._save_items_unlocked(kept)
            return True

    def find_by_fingerprint(
        self,
        file_path: str | Path,
        fingerprint: str,
        *,
        include_failed: bool = False,
    ) -> dict[str, Any] | None:
        target_key = normalize_path_key(file_path)
        if not target_key or not fingerprint:
            return None
        with self._lock:
            for item in self._load_items_unlocked():
                if str(item.get("fingerprint") or "") != str(fingerprint):
                    continue
                keys = {
                    normalize_path_key(item.get("file_path") or ""),
                    normalize_path_key(item.get("subtitle_path") or ""),
                    normalize_path_key(item.get("video_path") or ""),
                }
                if target_key in keys:
                    if include_failed or item.get("status") != "failed":
                        return copy.deepcopy(item)
        return None

    def has_reviewed_fingerprint(self, file_path: str | Path, fingerprint: str) -> bool:
        return self.find_by_fingerprint(file_path, fingerprint, include_failed=False) is not None

    # ------------------------------------------------------------------
    # ASR Cache (keyed by normalized path + file fingerprint)
    # ------------------------------------------------------------------
    def get_asr_cache(self, file_path: str | Path, fingerprint: str) -> dict[str, Any] | None:
        if not fingerprint:
            return None
        key = _asr_cache_key(file_path, fingerprint)
        cache_file = self.asr_cache_dir / f"{key}.json"
        with self._lock:
            if not cache_file.is_file():
                return None
            try:
                data = json.loads(cache_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            if not isinstance(data, dict) or data.get("fingerprint") != fingerprint:
                return None
            if not isinstance(data.get("clauses"), list):
                return None
            return copy.deepcopy(data)

    def save_asr_cache(
        self,
        file_path: str | Path,
        fingerprint: str,
        *,
        duration_sec: float,
        clauses: list[dict[str, Any]],
        long_segments: list[dict[str, Any]],
        sentences: list[dict[str, Any]] | None = None,
    ) -> None:
        if not fingerprint:
            return
        key = _asr_cache_key(file_path, fingerprint)
        cache_file = self.asr_cache_dir / f"{key}.json"
        payload = {
            "version": 1,
            "file_path": str(Path(file_path).expanduser().resolve()),
            "fingerprint": fingerprint,
            "duration_sec": round(float(duration_sec), 3),
            "clauses": clauses,
            "long_segments": long_segments,
            "sentences": sentences or [],
            "cached_at": utc_now_iso(),
        }
        with self._lock:
            _atomic_write_json(cache_file, payload)
