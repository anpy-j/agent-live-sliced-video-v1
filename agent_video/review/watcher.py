# -*- coding: utf-8 -*-
"""成品终审导出目录自动监听（防半写入稳态机制 + 仅监听新增基线）。"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable

from .store import ReviewStore, compute_file_fingerprint, normalize_path_key, utc_now_iso

VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".mkv"})
_TEMP_SUFFIXES = (".tmp", ".part", ".crdownload", ".partial")


def is_supported_video(path: Path) -> bool:
    """判断路径是否为受支持的成品视频文件（过滤隐藏文件与临时下载/导出文件）。"""
    try:
        if not path.is_file():
            return False
    except OSError:
        return False
    name = path.name
    if not name or name.startswith(".") or name.startswith("~"):
        return False
    lower = name.lower()
    if any(lower.endswith(suffix) for suffix in _TEMP_SUFFIXES):
        return False
    return path.suffix.lower() in VIDEO_EXTENSIONS


def is_file_readable(path: Path) -> bool:
    """确认文件非独占锁定且可读。"""
    try:
        with path.open("rb") as handle:
            handle.read(1)
        return True
    except OSError:
        return False


class ReviewFolderWatcher:
    """后台轮询监听导出目录，防半写入稳态确认后自动触发成品终审。"""

    def __init__(
        self,
        store: ReviewStore,
        on_ready_file: Callable[[str], Any],
        *,
        required_stable_checks: int = 2,
    ) -> None:
        self.store = store
        self.on_ready_file = on_ready_file
        self.required_stable_checks = max(1, int(required_stable_checks))

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._enabled = False
        self._watch_dir = ""
        self._watch_only_new = True
        self._poll_interval = 3.0

        # norm_path -> (size, mtime_ns)
        self._baseline: dict[str, tuple[int, int]] = {}
        self._baseline_dir = ""
        # norm_path -> (size, mtime_ns, stable_checks, display_name)
        self._pending: dict[str, tuple[int, int, int, str]] = {}

        self._last_scan_at = ""
        self._last_error = ""
        self._enqueued_count = 0

    def _capture_baseline_unlocked(self, watch_dir: str) -> None:
        folder = Path(watch_dir).expanduser()
        norm_dir = normalize_path_key(folder)
        snapshot: dict[str, tuple[int, int]] = {}
        if folder.is_dir():
            try:
                for entry in folder.iterdir():
                    if not is_supported_video(entry):
                        continue
                    try:
                        size, mtime_ns, _ = compute_file_fingerprint(entry)
                    except OSError:
                        continue
                    snapshot[normalize_path_key(entry)] = (size, mtime_ns)
                self._baseline = snapshot
                self._baseline_dir = norm_dir
                self._last_error = ""
            except OSError as exc:
                self._baseline = {}
                self._baseline_dir = ""
                self._last_error = f"读取监听目录失败：{exc}"
        else:
            self._baseline = {}
            self._baseline_dir = ""
            self._last_error = f"监听目录不存在：{watch_dir}"

    def apply_config(self, config: dict[str, Any], *, start_thread: bool = True) -> dict[str, Any]:
        """应用最新监听配置，必要时重置基线并启动/停止后台线程。"""
        enabled = bool(config.get("watch_enabled", False))
        watch_dir = str(config.get("watch_dir") or "").strip()
        watch_only_new = bool(config.get("watch_only_new", True))
        try:
            poll_interval = max(0.5, min(300.0, float(config.get("poll_interval_sec", 3))))
        except (TypeError, ValueError):
            poll_interval = 3.0

        with self._lock:
            prev_enabled = self._enabled
            prev_dir_key = normalize_path_key(self._watch_dir) if self._watch_dir else ""
            new_dir_key = normalize_path_key(watch_dir) if watch_dir else ""
            prev_only_new = self._watch_only_new

            self._enabled = enabled
            self._watch_dir = watch_dir
            self._watch_only_new = watch_only_new
            self._poll_interval = poll_interval

            dir_changed = new_dir_key != prev_dir_key
            just_enabled = enabled and not prev_enabled

            if not enabled or not watch_dir:
                self._pending.clear()
                self._last_error = "" if not enabled else "请先设置监听目录"
                self._stop_thread_unlocked()
                return self.status()

            if dir_changed or just_enabled:
                self._pending.clear()
                self._baseline.clear()
                self._baseline_dir = ""

            if watch_only_new:
                if dir_changed or just_enabled or not prev_only_new or self._baseline_dir != new_dir_key:
                    self._capture_baseline_unlocked(watch_dir)
            else:
                self._baseline.clear()
                self._baseline_dir = ""
                if not Path(watch_dir).expanduser().is_dir():
                    self._last_error = f"监听目录不存在：{watch_dir}"
                else:
                    self._last_error = ""

            if start_thread:
                self._ensure_thread_unlocked()
            self._wake_event.set()
            return self.status()

    def _ensure_thread_unlocked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="review-folder-watcher",
            daemon=True,
        )
        self._thread.start()

    def _stop_thread_unlocked(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def stop(self) -> None:
        with self._lock:
            self._enabled = False
            self._stop_thread_unlocked()

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            with self._lock:
                interval = self._poll_interval
                active = self._enabled and bool(self._watch_dir)
            if not active:
                break
            try:
                self.poll_once()
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._last_error = str(exc)
            self._wake_event.clear()
            if self._stop_event.is_set():
                break
            self._wake_event.wait(timeout=interval)

    def poll_once(self) -> list[str]:
        """执行单次目录扫描与防半写入稳态检查，返回本轮自动入队的绝对路径列表。"""
        ready_paths: list[str] = []
        with self._lock:
            if not self._enabled or not self._watch_dir:
                return []
            folder = Path(self._watch_dir).expanduser()
            norm_dir = normalize_path_key(folder)
            self._last_scan_at = utc_now_iso()

            if not folder.is_dir():
                self._last_error = f"监听目录不存在：{self._watch_dir}"
                self._pending.clear()
                return []

            self._last_error = ""
            if self._watch_only_new and self._baseline_dir != norm_dir:
                self._capture_baseline_unlocked(self._watch_dir)
                return []

            try:
                entries = sorted(folder.iterdir(), key=lambda p: p.name.lower())
            except OSError as exc:
                self._last_error = f"扫描目录失败：{exc}"
                return []

            seen_keys: set[str] = set()
            for entry in entries:
                if not is_supported_video(entry):
                    continue
                norm_key = normalize_path_key(entry)
                seen_keys.add(norm_key)

                try:
                    size, mtime_ns, fingerprint = compute_file_fingerprint(entry)
                except OSError:
                    self._pending.pop(norm_key, None)
                    continue

                # 仅监听新增模式下，未发生变化的基线历史文件不触发
                if self._watch_only_new and self._baseline.get(norm_key) == (size, mtime_ns):
                    self._pending.pop(norm_key, None)
                    continue

                # 同一文件指纹（path + size + mtime）已审过则不重复触发
                if self.store.has_reviewed_fingerprint(entry, fingerprint):
                    self._pending.pop(norm_key, None)
                    if self._watch_only_new:
                        self._baseline[norm_key] = (size, mtime_ns)
                    continue

                # 防半写入：必须 size > 0 且文件可打开读取
                if size <= 0 or not is_file_readable(entry):
                    self._pending[norm_key] = (size, mtime_ns, 0, entry.name)
                    continue

                prev = self._pending.get(norm_key)
                if prev is None or prev[0] != size or prev[1] != mtime_ns:
                    # 首次发现或仍在写入，记录快照等待后续连续两次稳态确认
                    self._pending[norm_key] = (size, mtime_ns, 0, entry.name)
                    continue

                stable_checks = prev[2] + 1
                if stable_checks >= self.required_stable_checks:
                    self._pending.pop(norm_key, None)
                    if self._watch_only_new:
                        self._baseline[norm_key] = (size, mtime_ns)
                    ready_paths.append(str(entry.resolve()))
                    self._enqueued_count += 1
                else:
                    self._pending[norm_key] = (size, mtime_ns, stable_checks, entry.name)

            # 清理已被移走/删除的待稳态文件
            for stale in list(self._pending):
                if stale not in seen_keys:
                    self._pending.pop(stale, None)

        # 在锁外回调入队，避免死锁
        enqueued: list[str] = []
        for path_str in ready_paths:
            try:
                self.on_ready_file(path_str)
                enqueued.append(path_str)
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._last_error = f"自动入队失败（{Path(path_str).name}）：{exc}"
        return enqueued

    def status(self) -> dict[str, Any]:
        with self._lock:
            running = bool(
                self._enabled
                and self._watch_dir
                and self._thread is not None
                and self._thread.is_alive()
            )
            stabilizing_files = [entry[3] for entry in self._pending.values()]
            return {
                "enabled": self._enabled,
                "running": running,
                "watch_dir": self._watch_dir,
                "watch_only_new": self._watch_only_new,
                "poll_interval_sec": self._poll_interval,
                "stabilizing_files": stabilizing_files,
                "stabilizing_count": len(stabilizing_files),
                "baseline_count": len(self._baseline),
                "enqueued_count": self._enqueued_count,
                "last_scan_at": self._last_scan_at,
                "error": self._last_error,
            }
