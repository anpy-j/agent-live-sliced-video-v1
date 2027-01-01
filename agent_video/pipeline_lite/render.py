# -*- coding: utf-8 -*-
"""一步式 FFmpeg 直发成片渲染器（双轨静音 B-Roll 覆画 + 防搬运去重 + ASS 烧录 + 响度统一 + BGM 人声避让）。"""
from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import Any

from agent_video.editor.render import ass_text, ass_time, escape_filter_path, subtitle_ffmpeg
from agent_video.engine.scripts.ffmpeg_graph import filter_complex_args
from agent_video.engine.scripts.render_multi import dedup_visual_filter, output_size, source_fps
from agent_video.postprocess.service import PostprocessService

from .models import BRollOverlay, LiteClause, VideoSpan
from .publish_gate import to_simplified


def _srt_time(seconds: float) -> str:
    ms = max(0, int(round(seconds * 1000)))
    h = ms // 3_600_000
    m = (ms // 60_000) % 60
    s = (ms // 1000) % 60
    rem = ms % 1000
    return f"{h:02d}:{m:02d}:{s:02d},{rem:03d}"


def _atempo_chain(speed: float) -> str:
    spd = max(0.125, min(8.0, float(speed or 1.0)))
    parts: list[str] = []
    while spd > 2.0:
        parts.append("atempo=2.0")
        spd /= 2.0
    while spd < 0.5:
        parts.append("atempo=0.5")
        spd *= 2.0
    if abs(spd - 1.0) > 1e-4 or not parts:
        parts.append(f"atempo={spd:.6f}")
    return ",".join(parts)


def export_srt_and_txt(
    spans: list[VideoSpan],
    output_dir: Path,
    stem: str,
) -> tuple[Path, Path]:
    """同步导出纠错后的 .srt 字幕文件与 .txt 纯文案清单。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    srt_path = output_dir / f"{stem}.srt"
    txt_path = output_dir / f"{stem}.txt"

    clauses: list[LiteClause] = [c for sp in spans for c in sp.clauses if c.display_text]
    srt_blocks: list[str] = []
    txt_lines: list[str] = []
    for idx, c in enumerate(clauses, start=1):
        t0 = c.target_start if c.target_start is not None else 0.0
        t1 = c.target_end if c.target_end is not None else (t0 + max(0.1, c.duration))
        text = to_simplified(c.display_text).strip()
        if not text:
            continue
        srt_blocks.append(f"{idx}\n{_srt_time(t0)} --> {_srt_time(t1)}\n{text}")
        txt_lines.append(text)

    srt_path.write_text("\n\n".join(srt_blocks) + ("\n" if srt_blocks else ""), encoding="utf-8")
    txt_path.write_text("\n".join(txt_lines) + ("\n" if txt_lines else ""), encoding="utf-8")
    return srt_path, txt_path


def write_ass_subtitles(
    spans: list[VideoSpan],
    ass_path: Path,
    *,
    width: int,
    height: int,
) -> Path:
    """生成高级女装风格 ASS 烧录字幕（白字细描边 + 轻阴影，底部安全留白）。"""
    font = "Microsoft YaHei" if os.name == "nt" else "PingFang SC"
    font_size = max(28, min(64, int(round(width * 0.048))))
    margin_v = max(48, int(round(height * 0.14)))
    margin_lr = max(24, int(round(width * 0.06)))

    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 0",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
        "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: Elegant,{font},{font_size},&H00FFFFFF,&H00FFFFFF,&H00181818,&H64000000,"
        f"-1,0,0,0,100,100,1,0,1,2.5,1,2,{margin_lr},{margin_lr},{margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]
    for sp in spans:
        for c in sp.clauses:
            txt = to_simplified(c.display_text).strip()
            if not txt or c.target_start is None or c.target_end is None:
                continue
            if c.target_end <= c.target_start + 0.03:
                continue
            lines.append(
                f"Dialogue: 0,{ass_time(c.target_start)},{ass_time(c.target_end)},Elegant,,0,0,0,,{ass_text(txt)}"
            )

    ass_path.parent.mkdir(parents=True, exist_ok=True)
    ass_path.write_text("\n".join(lines) + "\n", encoding="utf-8-sig")
    return ass_path


def find_library_bgm(postprocess_root: str | Path | None) -> Path | None:
    """只读查询 PostprocessService 音频库中可用的 BGM 文件，无可用素材时返回 None。"""
    if not postprocess_root:
        return None
    root = Path(postprocess_root).expanduser().resolve()
    if not root.is_dir():
        return None
    service = None
    try:
        service = PostprocessService(root)
        lib = service.library()
        for asset in lib.get("assets") or []:
            if asset.get("kind") == "audio":
                p = Path(str(asset.get("path") or ""))
                if p.is_file():
                    return p
    except Exception:
        return None
    finally:
        if service is not None:
            try:
                service.close()
            except Exception:
                pass
    return None


def render_direct_publish(
    spans: list[VideoSpan],
    output_mp4: str | Path,
    *,
    overlays: list[BRollOverlay] | None = None,
    bgm_path: str | Path | None = None,
    postprocess_root: str | Path | None = None,
    burn_subtitles: bool = True,
    dedup_seed: int | None = None,
    crf: int = 18,
    preset: str = "fast",
) -> dict[str, Any]:
    """一步式 FFmpeg 渲染直发成片 MP4（零二次重编码），同步导出 .srt 与 .txt。"""
    if not spans:
        raise ValueError("没有可渲染的主轨片段")

    out_path = Path(output_mp4).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    work_dir = out_path.parent / f".lite_render_{out_path.stem}"
    work_dir.mkdir(parents=True, exist_ok=True)

    first_src = spans[0].source_path
    width, height = output_size(first_src, None, None)
    raw_fps = source_fps(first_src)
    fps = 30.0 if raw_fps < 25.0 else raw_fps
    total_duration = max(sp.target_end for sp in spans)

    srt_path, txt_path = export_srt_and_txt(spans, out_path.parent, out_path.stem)
    ass_path = write_ass_subtitles(spans, work_dir / "subtitles.ass", width=width, height=height) if burn_subtitles else None

    resolved_bgm: Path | None = None
    if bgm_path and Path(bgm_path).is_file():
        resolved_bgm = Path(bgm_path).expanduser().resolve()
    elif postprocess_root:
        resolved_bgm = find_library_bgm(postprocess_root)

    ffmpeg_bin = subtitle_ffmpeg() if (burn_subtitles and ass_path is not None) else "ffmpeg"
    cmd: list[str] = [ffmpeg_bin, "-hide_banner", "-y", "-v", "error"]
    filters: list[str] = []

    input_idx = 0
    # 1. 主轨输入与音画切片
    for idx, sp in enumerate(spans):
        raw_dur = max(0.05, sp.source_end - sp.source_start)
        t_dur = max(0.05, sp.target_duration)
        cmd += ["-ss", f"{sp.source_start:.6f}", "-t", f"{raw_dur:.6f}", "-i", sp.source_path]
        vf = (
            f"[{input_idx}:v]setpts=(PTS-STARTPTS)/{sp.speed:.6f},"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,"
            f"fps={fps:.6f},setsar=1,trim=duration={t_dur:.6f},setpts=PTS-STARTPTS[v{idx}]"
        )
        af = (
            f"[{input_idx}:a]asetpts=PTS-STARTPTS,{_atempo_chain(sp.speed)},"
            f"aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,"
            f"apad,atrim=duration={t_dur:.6f},asetpts=PTS-STARTPTS[a{idx}]"
        )
        filters.extend([vf, af])
        input_idx += 1

    concat_inputs = "".join(f"[v{i}][a{i}]" for i in range(len(spans)))
    filters.append(f"{concat_inputs}concat=n={len(spans)}:v=1:a=1[vmain][amain]")
    cur_v = "vmain"

    # 2. 静音 B-Roll 覆画（仅替换目标区间画面，保留主口播音频）
    active_overlays = [ov for ov in sorted(overlays or [], key=lambda x: x.target_start) if ov.target_duration >= 0.1]
    for ov_idx, ov in enumerate(active_overlays):
        raw_dur = max(0.05, ov.source_end - ov.source_start)
        t_dur = ov.target_duration
        cmd += ["-ss", f"{ov.source_start:.6f}", "-t", f"{raw_dur:.6f}", "-i", ov.source_path]
        ov_v = (
            f"[{input_idx}:v]setpts=(PTS-STARTPTS)/{ov.speed:.6f},"
            f"scale={width}:{height}:force_original_aspect_ratio=increase,"
            f"crop={width}:{height},fps={fps:.6f},setsar=1,"
            f"trim=duration={t_dur:.6f},setpts=PTS-STARTPTS+{ov.target_start:.6f}/TB[br{ov_idx}]"
        )
        next_v = f"vov{ov_idx}"
        ov_blend = (
            f"[{cur_v}][br{ov_idx}]overlay=x=0:y=0:"
            f"enable='between(t,{ov.target_start:.6f},{ov.target_end:.6f})':"
            f"eof_action=pass:repeatlast=0[{next_v}]"
        )
        filters.extend([ov_v, ov_blend])
        cur_v = next_v
        input_idx += 1

    # 3. 轻度防搬运去重滤镜
    seed = dedup_seed if dedup_seed is not None else int(hashlib.sha256(out_path.stem.encode("utf-8")).hexdigest()[:8], 16)
    filters.append(f"[{cur_v}]{dedup_visual_filter(width, height, seed)}[vdedup]")
    cur_v = "vdedup"

    # 4. 烧录纠错 ASS 字幕
    if burn_subtitles and ass_path is not None:
        filters.append(f"[{cur_v}]subtitles=filename='{escape_filter_path(ass_path)}'[vsub]")
        cur_v = "vsub"

    # 5. 音频层：loudnorm + 可选循环 BGM 与 sidechaincompress 人声避让（ducking）
    filters.append("[amain]loudnorm=I=-14:TP=-1.0:LRA=9,alimiter=limit=0.95:level=disabled[anorm]")
    if resolved_bgm is not None:
        cmd += ["-stream_loop", "-1", "-i", str(resolved_bgm)]
        fade_in = min(0.4, total_duration * 0.2)
        fade_out = min(0.8, total_duration * 0.25)
        fade_out_st = max(0.0, total_duration - fade_out)
        filters.append(
            f"[{input_idx}:a]atrim=duration={total_duration:.6f},asetpts=PTS-STARTPTS,"
            f"aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,"
            f"volume=0.14,afade=t=in:st=0:d={fade_in:.3f},"
            f"afade=t=out:st={fade_out_st:.3f}:d={fade_out:.3f}[bgm_raw]"
        )
        filters.append("[anorm]asplit=2[v_mix][v_sc]")
        filters.append("[bgm_raw][v_sc]sidechaincompress=threshold=0.03:ratio=6:attack=20:release=250[bgm_duck]")
        filters.append("[v_mix][bgm_duck]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95:level=disabled[aout]")
        input_idx += 1
    else:
        filters.append("[anorm]anull[aout]")

    filter_args, filter_script = filter_complex_args(filters)
    cmd += [
        *filter_args,
        "-map",
        f"[{cur_v}]",
        "-map",
        "[aout]",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        "-c:v",
        "libx264",
        "-crf",
        str(crf),
        "-preset",
        preset,
        "-pix_fmt",
        "yuv420p",
        "-r",
        f"{fps:.6f}",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-movflags",
        "+faststart",
        str(out_path),
    ]

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg 渲染失败：{res.stderr[-2000:]}")
    finally:
        if os.path.exists(filter_script):
            os.unlink(filter_script)

    return {
        "output_mp4": str(out_path),
        "output_srt": str(srt_path),
        "output_txt": str(txt_path),
        "ass_path": str(ass_path) if ass_path else None,
        "bgm_used": str(resolved_bgm) if resolved_bgm else None,
        "overlay_count": len(active_overlays),
        "width": width,
        "height": height,
        "fps": fps,
        "duration_seconds": round(total_duration, 3),
    }
