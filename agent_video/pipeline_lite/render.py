# -*- coding: utf-8 -*-
"""一步式 FFmpeg 直发成片渲染器。

单次 FFmpeg filter_complex 一步完成（零二次重编码）：
1. 主轨切片拼接 + 静音 B-Roll 覆画
2. 基础去重（微缩放裁切 + 微调色）
3. 画中画随机叠加（旋转图片 1% 滤色 + 静音等长视频 1% 滤色）
4. 四角露边贴纸（可选，支持自定义文件夹或零版权程序化柔光星光兜底）
5. 四向慢速循环移动签名（内置 SIL OFL 开源思源黑体 Pillow 预渲染 PNG，左上->右下->右上->左下）
6. 可选 ASS 烧录字幕（默认关闭，留给剪映人工添加；开启时同样使用内置思源黑体）
7. 响度统一 + BGM 人声避让 + 元数据抹除
"""
from __future__ import annotations

import hashlib
import math
import os
import random
import re
import subprocess
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from agent_video.editor.render import ass_text, ass_time, escape_filter_path, subtitle_ffmpeg
from agent_video.engine.scripts.ffmpeg_graph import filter_complex_args
from agent_video.engine.scripts.render_multi import output_size, source_fps
from agent_video.postprocess.service import PostprocessService

from .dedup_config import (
    BUNDLED_FONT_FAMILY,
    BUNDLED_FONT_PATH,
    BUNDLED_FONTS_DIR,
    EXPORT_MODES,
    build_dedup_snapshot,
    load_dedup_config,
    normalize_dedup_config,
)
from .models import BRollOverlay, LiteClause, VideoSpan
from .publish_gate import to_simplified

_INVALID_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\s，。！？、；：“”‘’（）【】《》,.!?;:\-\(\)\[\]]+')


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


def _load_bundled_pil_font(size: int) -> ImageFont.FreeTypeFont:
    if not BUNDLED_FONT_PATH.is_file():
        raise FileNotFoundError(f"缺少仓库内置开源字体文件：{BUNDLED_FONT_PATH}")
    font = ImageFont.truetype(str(BUNDLED_FONT_PATH), max(10, int(size)))
    # NotoSansSC-VF.ttf 默认字重为 Thin(100)，切换到 Medium(500) 保证中文笔画清晰均匀
    try:
        font.set_variation_by_name("Medium")
    except Exception:
        try:
            font.set_variation_by_axes([500])
        except Exception:
            pass
    return font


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
    """生成高级女装风格 ASS 烧录字幕（强制使用仓库内置免费开源思源黑体 Noto Sans SC）。"""
    font = BUNDLED_FONT_FAMILY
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


def render_moving_signature_png(
    text: str,
    output_path: Path,
    *,
    font_size: int = 20,
    opacity: float = 0.10,
    angle_deg: float = -15.0,
    max_width: int = 1080,
) -> tuple[Path, int, int]:
    """用 Pillow + 仓库内置开源思源黑体预渲染小号斜体精确透明度 PNG，彻底规避 Windows drawtext/Fontconfig 问题。"""
    clean_text = to_simplified(str(text or "袁艺灵穿搭精选")).strip() or "袁艺灵穿搭精选"
    target_size = max(12, min(48, int(font_size)))
    font = _load_bundled_pil_font(target_size)

    probe = ImageDraw.Draw(Image.new("RGBA", (16, 16), (0, 0, 0, 0)))
    bbox = probe.textbbox((0, 0), clean_text, font=font)
    tw = max(1, bbox[2] - bbox[0])
    # 小分辨率测试视频等场景下自动等比缩小，确保签名有完整四向移动行程
    limit_w = max(72, int(max_width * 0.72))
    if tw > limit_w:
        scaled = max(12, int(target_size * (limit_w / tw)))
        font = _load_bundled_pil_font(scaled)
        bbox = probe.textbbox((0, 0), clean_text, font=font)
        tw = max(1, bbox[2] - bbox[0])

    th = max(1, bbox[3] - bbox[1])
    pad_x = 12
    pad_y = 10
    img_w = tw + pad_x * 2
    img_h = th + pad_y * 2

    canvas = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)

    alpha = max(1, min(255, int(round(255.0 * float(opacity)))))
    shadow_alpha = max(1, int(round(alpha * 0.48)))
    origin_x = pad_x - bbox[0]
    origin_y = pad_y - bbox[1]

    # 极轻阴影保证浅色衣物上同样可辨识，主字严格按配置透明度渲染
    draw.text((origin_x + 1, origin_y + 1), clean_text, font=font, fill=(12, 16, 24, shadow_alpha))
    draw.text((origin_x, origin_y), clean_text, font=font, fill=(255, 255, 255, alpha))

    # 抗锯齿倾斜旋转（expand=True, resample=BICUBIC）
    clamped_angle = max(-45.0, min(45.0, float(angle_deg)))
    if abs(clamped_angle) > 0.05:
        resample_bicubic = getattr(Image, "Resampling", Image).BICUBIC
        canvas = canvas.rotate(clamped_angle, resample=resample_bicubic, expand=True)
        # 紧裁多余全透明边距，保留轻微抗锯齿余量
        nz_bbox = canvas.getbbox()
        if nz_bbox is not None:
            x0 = max(0, nz_bbox[0] - 4)
            y0 = max(0, nz_bbox[1] - 4)
            x1 = min(canvas.width, nz_bbox[2] + 4)
            y1 = min(canvas.height, nz_bbox[3] + 4)
            canvas = canvas.crop((x0, y0, x1, y1))

    # 保证偶数宽高，提升 FFmpeg overlay 兼容性
    final_w = canvas.width + (canvas.width % 2)
    final_h = canvas.height + (canvas.height % 2)
    if final_w != canvas.width or final_h != canvas.height:
        padded = Image.new("RGBA", (final_w, final_h), (0, 0, 0, 0))
        padded.paste(canvas, (0, 0))
        canvas = padded

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path, format="PNG")
    return output_path, canvas.width, canvas.height


def build_four_way_signature_expr(
    width: int,
    height: int,
    sig_w: int,
    sig_h: int,
    *,
    cycle_seconds: float = 32.0,
    margin_ratio: float = 0.05,
    time_offset: float = 0.0,
) -> tuple[str, str]:
    """生成严格四向慢速匀速循环轨迹表达式：左上角 -> 右下角 -> 右上角 -> 左下角 -> 回到左上角。

    ``time_offset`` 用于分段导出时传入该段在整条成片中的累计起始时间，保证跨分段连续移动不重置。
    """
    period = max(4.0, float(cycle_seconds))
    q = period / 4.0
    mx = max(6, int(round(width * margin_ratio)))
    my = max(6, int(round(height * margin_ratio)))
    x0 = mx
    x1 = max(x0, width - sig_w - mx)
    y0 = my
    y1 = max(y0, height - sig_h - my)
    dx = x1 - x0
    dy = y1 - y0
    t_expr = f"(t+{time_offset:.4f})" if time_offset > 1e-4 else "t"
    mod_t = f"mod({t_expr},{period:.4f})"
    x_expr = (
        f"if(lt({mod_t},{q:.4f}),{x0}+{dx}*({mod_t}/{q:.4f}),"
        f"if(lt({mod_t},{2 * q:.4f}),{x1},"
        f"if(lt({mod_t},{3 * q:.4f}),{x1}-{dx}*(({mod_t}-{2 * q:.4f})/{q:.4f}),"
        f"{x0})))"
    )
    y_expr = (
        f"if(lt({mod_t},{q:.4f}),{y0}+{dy}*({mod_t}/{q:.4f}),"
        f"if(lt({mod_t},{2 * q:.4f}),{y1}-{dy}*(({mod_t}-{q:.4f})/{q:.4f}),"
        f"if(lt({mod_t},{3 * q:.4f}),{y0}+{dy}*(({mod_t}-{2 * q:.4f})/{q:.4f}),"
        f"{y1}-{dy}*(({mod_t}-{3 * q:.4f})/{q:.4f}))))"
    )
    return x_expr, y_expr


def _generate_procedural_corner_badge(size: int, variant: int, corner_name: str = "top_left") -> Image.Image:
    """零版权程序化生成精致轻奢装饰角标（纯算法绘制，浅深底色均肉眼清晰精致，绝无侵权风险）。"""
    dim = max(56, int(size))
    img = Image.new("RGBA", (dim, dim), (0, 0, 0, 0))
    # 焦点略微偏向画布内侧象限，让四角优雅露边时主体星芒、丝带圆弧与宝石点位完整清晰可见
    cx = dim * 0.54
    cy = dim * 0.54
    palettes = [
        ((255, 248, 224), (242, 198, 118), (186, 136, 56)),  # 香槟鎏金
        ((232, 255, 250), (112, 226, 206), (52, 152, 140)),  # 翡翠青雾
        ((248, 238, 255), (196, 164, 255), (124, 92, 196)),  # 星辉丁香
        ((255, 240, 245), (248, 178, 204), (194, 108, 142)),  # 轻奢玫瑰金
    ]
    core_rgb, halo_rgb, rim_rgb = palettes[variant % len(palettes)]

    # 1. 柔和底光晕（低模糊半径保持轮廓利落不发虚）
    glow = Image.new("RGBA", (dim, dim), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    for step in range(4, 0, -1):
        r = dim * 0.42 * (step / 4.0)
        a = int(52 + (4 - step) * 38)
        gdraw.ellipse([cx - r, cy - r, cx + r, cy + r], fill=(*halo_rgb, a))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=max(1.5, dim * 0.045)))
    img = Image.alpha_composite(img, glow)

    # 2. 精致双层装饰弧环 + 暗色微描边（确保在白底/浅色衣物上同样肉眼清晰）
    ornament = Image.new("RGBA", (dim, dim), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(ornament)
    ring_r = dim * 0.36
    ring_w = max(2, int(round(dim * 0.036)))
    odraw.ellipse(
        [cx - ring_r - 1, cy - ring_r - 1, cx + ring_r + 1, cy + ring_r + 1],
        outline=(24, 28, 38, 145),
        width=ring_w + 2,
    )
    odraw.ellipse(
        [cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r],
        outline=(*halo_rgb, 235),
        width=ring_w,
    )
    inner_r = dim * 0.27
    odraw.ellipse(
        [cx - inner_r, cy - inner_r, cx + inner_r, cy + inner_r],
        outline=(*core_rgb, 185),
        width=max(1, ring_w - 1),
    )

    # 3. 高对比四角星芒（主星 + 描边 + 伴星珍珠点）
    r_outer = dim * 0.33
    r_inner = dim * 0.095
    pts: list[tuple[float, float]] = []
    shadow_pts: list[tuple[float, float]] = []
    for i in range(8):
        ang = math.radians(i * 45.0)
        rad = r_outer if i % 2 == 0 else r_inner
        px = cx + math.cos(ang) * rad
        py = cy + math.sin(ang) * rad
        pts.append((px, py))
        shadow_pts.append((px + 1.2, py + 1.2))
    odraw.polygon(shadow_pts, fill=(22, 26, 36, 155))
    odraw.polygon(pts, fill=(*core_rgb, 250), outline=(*rim_rgb, 220))

    # 伴星与珍珠微点
    for ox, oy, sr in [(-0.22, 0.20, 0.055), (0.24, -0.18, 0.050), (0.22, 0.23, 0.062), (-0.18, -0.22, 0.045)]:
        px = cx + dim * ox
        py = cy + dim * oy
        pr = max(2.0, dim * sr)
        odraw.ellipse([px - pr - 1, py - pr - 1, px + pr + 1, py + pr + 1], fill=(22, 26, 36, 130))
        odraw.ellipse([px - pr, py - pr, px + pr, py + pr], fill=(255, 255, 255, 245))

    img = Image.alpha_composite(img, ornament)

    # 根据四个角落镜像翻转，使重心始终朝向画布内侧优雅露边
    if corner_name == "top_right":
        img = img.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    elif corner_name == "bottom_left":
        img = img.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    elif corner_name == "bottom_right":
        img = img.transpose(Image.Transpose.ROTATE_180)
    return img


def _apply_image_opacity(img: Image.Image, opacity: float) -> Image.Image:
    rgba = img.convert("RGBA")
    alpha = rgba.getchannel("A")
    factor = max(0.01, min(1.0, float(opacity)))
    scaled_alpha = alpha.point(lambda p: int(round(p * factor)))
    rgba.putalpha(scaled_alpha)
    return rgba


def _alpha_composite_clipped(canvas: Image.Image, overlay: Image.Image, x: int, y: int) -> None:
    """将带负坐标偏移的贴纸精确裁切后合成到画布，彻底避免负 dest 导致的贴纸丢失或错位。"""
    dst_x = max(0, int(x))
    dst_y = max(0, int(y))
    src_x = max(0, -int(x))
    src_y = max(0, -int(y))
    vis_w = min(canvas.width - dst_x, overlay.width - src_x)
    vis_h = min(canvas.height - dst_y, overlay.height - src_y)
    if vis_w <= 0 or vis_h <= 0:
        return
    cropped = overlay.crop((src_x, src_y, src_x + vis_w, src_y + vis_h))
    canvas.alpha_composite(cropped, dest=(dst_x, dst_y))


def prepare_corner_sticker_overlays(
    width: int,
    height: int,
    work_dir: Path,
    *,
    sticker_files: list[str],
    peek_ratio: float = 0.07,
    opacity: float = 0.55,
    random_rotate: bool = True,
    rng: random.Random | None = None,
) -> tuple[Path | None, list[dict[str, Any]]]:
    """构建四角露边贴纸层：修正露边几何（保留约 78% 优雅露出四角、仅 22% 藏出画外，绝不再裁掉 3/4），支持自定义文件夹或内置零版权装饰角标。"""
    chooser = rng or random.Random()
    clamped_peek = max(0.02, min(0.16, float(peek_ratio)))
    peek_px = max(24, int(round(width * clamped_peek)))
    # 约 78% 露出在画面四角（宽/高占画幅约 peek_ratio），22% 轻藏于画外形成精致露边角角，绝不挡主播与主体
    sticker_size = max(48, int(round(peek_px / 0.78)))
    inset = max(4, sticker_size - peek_px)
    corner_positions = [
        ("top_left", -inset, -inset),
        ("top_right", width - sticker_size + inset, -inset),
        ("bottom_left", -inset, height - sticker_size + inset),
        ("bottom_right", width - sticker_size + inset, height - sticker_size + inset),
    ]

    canvas = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    has_static = False
    animated_gifs: list[dict[str, Any]] = []
    resample = getattr(Image, "Resampling", Image).LANCZOS
    variants = [0, 1, 2, 3]
    if random_rotate:
        chooser.shuffle(variants)

    for idx, (corner_name, cx_pos, cy_pos) in enumerate(corner_positions):
        src_path = Path(sticker_files[idx]) if idx < len(sticker_files) and sticker_files[idx] else None
        is_anim_gif = False
        loaded_img: Image.Image | None = None
        if src_path is not None and src_path.is_file():
            try:
                with Image.open(src_path) as im:
                    if getattr(im, "is_animated", False) and getattr(im, "n_frames", 1) > 1:
                        is_anim_gif = True
                    else:
                        loaded_img = im.convert("RGBA")
            except Exception:
                loaded_img = None

        if is_anim_gif and src_path is not None:
            animated_gifs.append(
                {
                    "corner": corner_name,
                    "path": str(src_path),
                    "size": sticker_size,
                    "x": cx_pos,
                    "y": cy_pos,
                    "opacity": max(0.02, min(0.90, float(opacity))),
                }
            )
            continue

        badge = (
            loaded_img
            if loaded_img is not None
            else _generate_procedural_corner_badge(sticker_size, variants[idx], corner_name=corner_name)
        )
        badge = badge.resize((sticker_size, sticker_size), resample)
        if random_rotate:
            angle = chooser.uniform(-16.0, 16.0)
            badge = badge.rotate(angle, resample=Image.Resampling.BICUBIC, expand=False)
        badge = _apply_image_opacity(badge, opacity)
        _alpha_composite_clipped(canvas, badge, cx_pos, cy_pos)
        has_static = True

    static_path: Path | None = None
    if has_static:
        static_path = work_dir / "corner_stickers.png"
        static_path.parent.mkdir(parents=True, exist_ok=True)
        canvas.save(static_path, format="PNG")
    return static_path, animated_gifs


def build_basic_dedup_filter(
    width: int,
    height: int,
    seed: int,
    basic_cfg: dict[str, Any],
) -> str | None:
    """根据基础去重配置构建微缩放裁切 + 微调色滤镜链。"""
    s = abs(int(seed))
    parts: list[str] = []
    if basic_cfg.get("micro_zoom", True):
        z_min = float(basic_cfg.get("zoom_min", 1.02))
        z_max = float(basic_cfg.get("zoom_max", 1.05))
        if z_max < z_min:
            z_max = z_min
        frac = (s % 101) / 100.0
        zoom = z_min + (z_max - z_min) * frac
        if zoom > 1.0005:
            scaled_w = max(width + 2, int(round(width * zoom)) // 2 * 2)
            scaled_h = max(height + 2, int(round(height * zoom)) // 2 * 2)
            parts.append(f"scale={scaled_w}:{scaled_h}:flags=lanczos")
            parts.append(f"crop={width}:{height}:(iw-{width})/2:(ih-{height})/2")
    if basic_cfg.get("micro_color", True):
        brightness = round((((s // 7) % 25) - 12) / 1000.0, 4)  # -0.012 .. +0.012
        contrast = round(1.01 + ((s // 13) % 26) / 1000.0, 4)  # 1.010 .. 1.035
        saturation = round(1.01 + ((s // 19) % 36) / 1000.0, 4)  # 1.010 .. 1.045
        parts.append(f"eq=brightness={brightness:.4f}:contrast={contrast:.4f}:saturation={saturation:.4f}")
    if not parts:
        return None
    parts.append("setsar=1")
    return ",".join(parts)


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


def _normalize_export_mode(raw: str | None, default: str = "segments") -> str:
    val = str(raw if raw is not None else default).strip().lower()
    if val == "merge":
        val = "merged"
    return val if val in EXPORT_MODES else "segments"


def _segment_filename(index: int, span: VideoSpan) -> str:
    raw_text = "".join(to_simplified(c.display_text) for c in span.clauses if c.display_text)
    cleaned = _INVALID_FILENAME_RE.sub("", raw_text).strip("_")[:16]
    if not cleaned:
        cleaned = _INVALID_FILENAME_RE.sub("", str(span.span_id or "")).strip("_")[:16] or f"seg{index:02d}"
    return f"{index:02d}_{cleaned}.mp4"


def _clip_overlays_for_span(span: VideoSpan, overlays: list[BRollOverlay]) -> list[BRollOverlay]:
    """将全片时间轴上的 B-Roll 覆画区间裁切并平移到单个分段的局部时间轴 [0, span.target_duration]。"""
    sp_start = float(span.target_start)
    sp_end = float(span.target_end) if span.target_end > span.target_start else (sp_start + span.target_duration)
    clipped: list[BRollOverlay] = []
    for ov in overlays:
        ov_start = max(float(ov.target_start), sp_start)
        ov_end = min(float(ov.target_end), sp_end)
        if ov_end - ov_start < 0.1:
            continue
        local_start = max(0.0, ov_start - sp_start)
        local_end = max(local_start + 0.05, ov_end - sp_start)
        src_offset = max(0.0, (ov_start - float(ov.target_start)) * float(ov.speed or 1.0))
        src_start = float(ov.source_start) + src_offset
        src_end = max(src_start + 0.05, float(ov.source_end))
        clipped.append(
            BRollOverlay(
                overlay_id=ov.overlay_id,
                target_start=local_start,
                target_end=local_end,
                source_path=ov.source_path,
                source_start=src_start,
                source_end=src_end,
                speed=ov.speed,
                reason=ov.reason,
                visual_tag=ov.visual_tag,
                a_slot_id=ov.a_slot_id,
                b_candidate_id=ov.b_candidate_id,
            )
        )
    return clipped


def _shift_span_for_local_ass(span: VideoSpan) -> VideoSpan:
    """将单个分段内的子句目标时间平移到局部 [0, target_duration]，供可选烧录字幕使用。"""
    seg_dur = max(0.05, span.target_duration)
    base_t = float(span.target_start)
    local_clauses: list[LiteClause] = []
    for c in span.clauses:
        if c.target_start is None or c.target_end is None:
            continue
        ls = max(0.0, min(seg_dur, float(c.target_start) - base_t))
        le = max(ls, min(seg_dur, float(c.target_end) - base_t))
        if le <= ls + 0.03:
            continue
        local_clauses.append(
            LiteClause(
                id=c.id,
                start=c.start,
                end=c.end,
                text=c.text,
                corrected_text=c.corrected_text,
                source_path=c.source_path,
                source_start=c.source_start,
                source_end=c.source_end,
                speed=c.speed,
                target_start=ls,
                target_end=le,
            )
        )
    return VideoSpan(
        span_id=span.span_id,
        source_path=span.source_path,
        source_start=span.source_start,
        source_end=span.source_end,
        speed=span.speed,
        target_start=0.0,
        target_end=seg_dur,
        clauses=local_clauses,
        segment_id=span.segment_id,
    )


def _render_ffmpeg_pass(
    pass_spans: list[VideoSpan],
    pass_overlays: list[BRollOverlay],
    target_mp4: Path,
    *,
    width: int,
    height: int,
    fps: float,
    pass_duration: float,
    time_offset: float,
    basic_vf: str | None,
    basic_cfg: dict[str, Any],
    pip_cfg: dict[str, Any],
    selected_assets: dict[str, Any],
    static_sticker_png: Path | None,
    anim_gifs: list[dict[str, Any]],
    sig_cfg: dict[str, Any],
    sig_asset: tuple[Path, int, int] | None,
    effective_burn: bool,
    ass_path: Path | None,
    resolved_bgm: Path | None,
    crf: int,
    preset: str,
) -> list[str]:
    """执行单次一步式 FFmpeg 渲染（复用于完整合并版与各独立分段 MP4）。"""
    ffmpeg_bin = subtitle_ffmpeg() if (effective_burn and ass_path is not None) else "ffmpeg"
    cmd: list[str] = [ffmpeg_bin, "-hide_banner", "-y", "-v", "error"]
    filters: list[str] = []
    applied_layers: list[str] = []

    input_idx = 0
    # 1. 主轨输入与音画切片
    single_span = len(pass_spans) == 1
    for idx, sp in enumerate(pass_spans):
        raw_dur = max(0.05, sp.source_end - sp.source_start)
        t_dur = max(0.05, sp.target_duration)
        cmd += ["-ss", f"{sp.source_start:.6f}", "-t", f"{raw_dur:.6f}", "-i", sp.source_path]
        v_out = "vmain" if single_span else f"v{idx}"
        a_out = "amain" if single_span else f"a{idx}"
        vf = (
            f"[{input_idx}:v]setpts=(PTS-STARTPTS)/{sp.speed:.6f},"
            f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black,"
            f"fps={fps:.6f},setsar=1,trim=duration={t_dur:.6f},setpts=PTS-STARTPTS[{v_out}]"
        )
        af = (
            f"[{input_idx}:a]asetpts=PTS-STARTPTS,{_atempo_chain(sp.speed)},"
            f"aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,"
            f"apad,atrim=duration={t_dur:.6f},asetpts=PTS-STARTPTS[{a_out}]"
        )
        filters.extend([vf, af])
        input_idx += 1

    if not single_span:
        concat_inputs = "".join(f"[v{i}][a{i}]" for i in range(len(pass_spans)))
        filters.append(f"{concat_inputs}concat=n={len(pass_spans)}:v=1:a=1[vmain][amain]")
    cur_v = "vmain"

    # 2. 静音 B-Roll 覆画（仅替换目标区间画面，保留主口播音频）
    for ov_idx, ov in enumerate(pass_overlays):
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

    # 3. 基础去重（微缩放裁切 + 微调色）
    if basic_vf:
        filters.append(f"[{cur_v}]{basic_vf}[vdedup]")
        cur_v = "vdedup"
        if basic_cfg.get("micro_zoom", True):
            applied_layers.append("micro_zoom")
        if basic_cfg.get("micro_color", True):
            applied_layers.append("micro_color")

    # 4. 画中画随机叠加（1 张旋转图片 1% 滤色 + 1 个静音循环等长视频 1% 滤色）
    blend_mode = str(pip_cfg.get("blend_mode") or "screen")
    if pip_cfg.get("enabled", True):
        pip_img = selected_assets.get("pip_image")
        if pip_img and Path(pip_img).is_file():
            diag = int(math.ceil(math.hypot(width, height))) + 4
            if diag % 2:
                diag += 1
            rad_per_sec = math.radians(float(pip_cfg.get("image_rotate_deg_per_sec", 8.0)))
            img_opacity = float(pip_cfg.get("image_opacity", 0.01))
            rot_t = f"(t+{time_offset:.4f})" if time_offset > 1e-4 else "t"
            cmd += ["-loop", "1", "-framerate", f"{fps:.6f}", "-t", f"{pass_duration + 1.0:.6f}", "-i", str(pip_img)]
            filters.append(f"[{cur_v}]format=yuv420p,setsar=1,setpts=PTS-STARTPTS[base_pimg]")
            filters.append(
                f"[{input_idx}:v]scale={diag}:{diag}:force_original_aspect_ratio=increase,"
                f"crop={diag}:{diag},"
                f"rotate=a='{rot_t}*{rad_per_sec:.6f}':ow={width}:oh={height}:c=black,"
                f"fps={fps:.6f},format=yuv420p,setsar=1,"
                f"trim=duration={pass_duration + 0.5:.6f},setpts=PTS-STARTPTS[pip_img]"
            )
            filters.append(
                f"[base_pimg][pip_img]blend=all_mode={blend_mode}:all_opacity={img_opacity:.4f}:shortest=1[vpip_img]"
            )
            cur_v = "vpip_img"
            input_idx += 1
            applied_layers.append("pip_image")

        pip_vid = selected_assets.get("pip_video")
        if pip_vid and Path(pip_vid).is_file():
            vid_opacity = float(pip_cfg.get("video_opacity", 0.01))
            cmd += ["-stream_loop", "-1", "-i", str(pip_vid)]
            filters.append(f"[{cur_v}]format=yuv420p,setsar=1,setpts=PTS-STARTPTS[base_pvid]")
            filters.append(
                f"[{input_idx}:v]scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},fps={fps:.6f},format=yuv420p,setsar=1,"
                f"trim=duration={pass_duration + 0.5:.6f},setpts=PTS-STARTPTS[pip_vid]"
            )
            filters.append(
                f"[base_pvid][pip_vid]blend=all_mode={blend_mode}:all_opacity={vid_opacity:.4f}:shortest=1[vpip_vid]"
            )
            cur_v = "vpip_vid"
            input_idx += 1
            applied_layers.append("pip_video")

    # 5. 四角露边贴纸（默认关；开启时支持文件夹或程序化零版权柔光星光兜底）
    if static_sticker_png is not None or anim_gifs:
        if static_sticker_png is not None and static_sticker_png.is_file():
            cmd += ["-i", str(static_sticker_png)]
            filters.append(
                f"[{cur_v}][{input_idx}:v]overlay=x=0:y=0:eof_action=repeat:shortest=0[vstickers]"
            )
            cur_v = "vstickers"
            input_idx += 1
        for g_idx, g_item in enumerate(anim_gifs):
            cmd += ["-ignore_loop", "0", "-i", g_item["path"]]
            sz = int(g_item["size"])
            op = float(g_item["opacity"])
            gx = int(g_item["x"])
            gy = int(g_item["y"])
            filters.append(
                f"[{input_idx}:v]scale={sz}:{sz}:force_original_aspect_ratio=decrease,"
                f"format=rgba,colorchannelmixer=aa={op:.4f}[cgif{g_idx}]"
            )
            next_v = f"vcgif{g_idx}"
            filters.append(
                f"[{cur_v}][cgif{g_idx}]overlay=x={gx}:y={gy}:eof_action=repeat:shortest=1[{next_v}]"
            )
            cur_v = next_v
            input_idx += 1
        applied_layers.append("corner_stickers")

    # 6. 四向慢速循环移动签名（按 time_offset 保持跨分段连续轨迹）
    if sig_asset is not None:
        sig_png_path, sig_w, sig_h = sig_asset
        x_expr, y_expr = build_four_way_signature_expr(
            width,
            height,
            sig_w,
            sig_h,
            cycle_seconds=float(sig_cfg.get("cycle_seconds", 32.0)),
            margin_ratio=float(sig_cfg.get("margin_ratio", 0.05)),
            time_offset=time_offset,
        )
        cmd += ["-i", str(sig_png_path)]
        filters.append(
            f"[{cur_v}][{input_idx}:v]overlay=x='{x_expr}':y='{y_expr}':eof_action=repeat:shortest=0[vsig]"
        )
        cur_v = "vsig"
        input_idx += 1
        applied_layers.append("moving_signature")

    # 7. 可选烧录纠错 ASS 字幕（默认关闭；开启时通过 fontsdir 强制使用仓库内置思源黑体）
    if effective_burn and ass_path is not None:
        filters.append(
            f"[{cur_v}]subtitles=filename='{escape_filter_path(ass_path)}':"
            f"fontsdir='{escape_filter_path(BUNDLED_FONTS_DIR)}'[vsub]"
        )
        cur_v = "vsub"
        applied_layers.append("burn_subtitles")

    # 8. 音频层：loudnorm + 可选循环 BGM 与 sidechaincompress 人声避让（ducking）
    filters.append("[amain]loudnorm=I=-14:TP=-1.0:LRA=9,alimiter=limit=0.95:level=disabled[anorm]")
    if resolved_bgm is not None:
        bgm_vol = float(basic_cfg.get("bgm_volume", 0.14))
        cmd += ["-stream_loop", "-1", "-i", str(resolved_bgm)]
        fade_in = min(0.4, pass_duration * 0.2)
        fade_out = min(0.8, pass_duration * 0.25)
        fade_out_st = max(0.0, pass_duration - fade_out)
        filters.append(
            f"[{input_idx}:a]atrim=duration={pass_duration:.6f},asetpts=PTS-STARTPTS,"
            f"aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo,"
            f"volume={bgm_vol:.4f},afade=t=in:st=0:d={fade_in:.3f},"
            f"afade=t=out:st={fade_out_st:.3f}:d={fade_out:.3f}[bgm_raw]"
        )
        filters.append("[anorm]asplit=2[v_mix][v_sc]")
        filters.append("[bgm_raw][v_sc]sidechaincompress=threshold=0.03:ratio=6:attack=20:release=250[bgm_duck]")
        filters.append("[v_mix][bgm_duck]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95:level=disabled[aout]")
        input_idx += 1
        applied_layers.append("bgm_ducking")
    else:
        filters.append("[anorm]anull[aout]")

    filter_args, filter_script = filter_complex_args(filters)
    cmd += [
        *filter_args,
        "-map",
        f"[{cur_v}]",
        "-map",
        "[aout]",
    ]
    if basic_cfg.get("strip_metadata", True):
        cmd += ["-map_metadata", "-1", "-map_chapters", "-1"]
        applied_layers.append("strip_metadata")

    target_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd += [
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
        str(target_mp4),
    ]

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg 渲染失败（{target_mp4.name}）：{res.stderr[-2000:]}")
    finally:
        if os.path.exists(filter_script):
            os.unlink(filter_script)

    return applied_layers


def render_direct_publish(
    spans: list[VideoSpan],
    output_mp4: str | Path,
    *,
    overlays: list[BRollOverlay] | None = None,
    bgm_path: str | Path | None = None,
    postprocess_root: str | Path | None = None,
    burn_subtitles: bool | None = None,
    export_mode: str | None = None,
    segments_dir: str | Path | None = None,
    dedup_config: dict[str, Any] | None = None,
    dedup_config_path: str | Path | None = None,
    dedup_snapshot: dict[str, Any] | None = None,
    dedup_seed: int | None = None,
    crf: int = 18,
    preset: str = "fast",
) -> dict[str, Any]:
    """一步式 FFmpeg 渲染直发成片（支持仅分段 segments / 仅完整 merged / 两者 both），同步导出 .srt 与 .txt。"""
    if not spans:
        raise ValueError("没有可渲染的主轨片段")

    out_path = Path(output_mp4).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    work_dir = out_path.parent / f".lite_render_{out_path.stem}"
    work_dir.mkdir(parents=True, exist_ok=True)

    # 解析本次生效的去重配置与素材快照
    seed = dedup_seed if dedup_seed is not None else int(hashlib.sha256(out_path.stem.encode("utf-8")).hexdigest()[:8], 16)
    rng = random.Random(seed)
    if dedup_snapshot is not None:
        effective_cfg = normalize_dedup_config(dedup_snapshot.get("effective_config"))
        snapshot = {
            **dedup_snapshot,
            "effective_config": effective_cfg,
            "selected_assets": dict(dedup_snapshot.get("selected_assets") or {}),
        }
    else:
        raw_cfg = (
            normalize_dedup_config(dedup_config)
            if dedup_config is not None
            else (load_dedup_config(dedup_config_path) if dedup_config_path is not None else normalize_dedup_config(None))
        )
        snapshot = build_dedup_snapshot(raw_cfg, rng=rng)
        effective_cfg = snapshot["effective_config"]

    effective_export_mode = _normalize_export_mode(export_mode, default=str(effective_cfg.get("export_mode") or "segments"))
    effective_cfg["export_mode"] = effective_export_mode
    effective_burn = bool(effective_cfg["burn_subtitles"]) if burn_subtitles is None else bool(burn_subtitles)
    effective_cfg["burn_subtitles"] = effective_burn

    selected_assets = snapshot["selected_assets"]
    pip_cfg = effective_cfg["pip"]
    sig_cfg = effective_cfg["moving_signature"]
    cs_cfg = effective_cfg["corner_stickers"]
    basic_cfg = effective_cfg["basic_dedup"]

    first_src = spans[0].source_path
    width, height = output_size(first_src, None, None)
    raw_fps = source_fps(first_src)
    fps = 30.0 if raw_fps < 25.0 else raw_fps
    total_duration = max(sp.target_end for sp in spans)

    srt_path, txt_path = export_srt_and_txt(spans, out_path.parent, out_path.stem)

    resolved_bgm: Path | None = None
    if basic_cfg.get("bgm_ducking", True):
        if bgm_path and Path(bgm_path).is_file():
            resolved_bgm = Path(bgm_path).expanduser().resolve()
        elif postprocess_root:
            resolved_bgm = find_library_bgm(postprocess_root)

    active_overlays = [ov for ov in sorted(overlays or [], key=lambda x: x.target_start) if ov.target_duration >= 0.1]
    basic_vf = build_basic_dedup_filter(width, height, seed, basic_cfg)

    static_sticker_png: Path | None = None
    anim_gifs: list[dict[str, Any]] = []
    if cs_cfg.get("enabled", True):
        static_sticker_png, anim_gifs = prepare_corner_sticker_overlays(
            width,
            height,
            work_dir,
            sticker_files=list(selected_assets.get("corner_stickers") or []),
            peek_ratio=float(cs_cfg.get("peek_ratio", 0.07)),
            opacity=float(cs_cfg.get("opacity", 0.55)),
            random_rotate=bool(cs_cfg.get("random_rotate", True)),
            rng=rng,
        )

    sig_asset: tuple[Path, int, int] | None = None
    if sig_cfg.get("enabled", True):
        sig_asset = render_moving_signature_png(
            str(sig_cfg.get("text") or "袁艺灵穿搭精选"),
            work_dir / "moving_signature.png",
            font_size=int(sig_cfg.get("font_size", 20)),
            opacity=float(sig_cfg.get("opacity", 0.10)),
            angle_deg=float(sig_cfg.get("angle_deg", -15.0)),
            max_width=width,
        )

    want_merged = effective_export_mode in ("merged", "both")
    want_segments = effective_export_mode in ("segments", "both")
    applied_layers: list[str] = []
    merged_ass_path: Path | None = None
    rendered_mp4: str | None = None
    rendered_seg_dir: str | None = None
    rendered_segments: list[dict[str, Any]] = []

    if want_merged:
        if effective_burn:
            merged_ass_path = write_ass_subtitles(spans, work_dir / "subtitles.ass", width=width, height=height)
        applied_layers = _render_ffmpeg_pass(
            spans,
            active_overlays,
            out_path,
            width=width,
            height=height,
            fps=fps,
            pass_duration=total_duration,
            time_offset=0.0,
            basic_vf=basic_vf,
            basic_cfg=basic_cfg,
            pip_cfg=pip_cfg,
            selected_assets=selected_assets,
            static_sticker_png=static_sticker_png,
            anim_gifs=anim_gifs,
            sig_cfg=sig_cfg,
            sig_asset=sig_asset,
            effective_burn=effective_burn,
            ass_path=merged_ass_path,
            resolved_bgm=resolved_bgm,
            crf=crf,
            preset=preset,
        )
        rendered_mp4 = str(out_path)

    if want_segments:
        seg_dir = (
            Path(segments_dir).expanduser().resolve()
            if segments_dir is not None
            else (out_path.parent / f"{out_path.stem}-分段")
        )
        seg_dir.mkdir(parents=True, exist_ok=True)
        rendered_seg_dir = str(seg_dir)
        cursor = 0.0
        for idx, sp in enumerate(spans, start=1):
            seg_dur = max(0.05, sp.target_duration)
            time_offset = float(sp.target_start) if sp.target_end > sp.target_start else cursor
            seg_overlays = _clip_overlays_for_span(sp, active_overlays)
            seg_ass_path: Path | None = None
            if effective_burn:
                seg_ass_path = write_ass_subtitles(
                    [_shift_span_for_local_ass(sp)],
                    work_dir / f"subtitles_seg_{idx:02d}.ass",
                    width=width,
                    height=height,
                )
            seg_path = seg_dir / _segment_filename(idx, sp)
            seg_layers = _render_ffmpeg_pass(
                [sp],
                seg_overlays,
                seg_path,
                width=width,
                height=height,
                fps=fps,
                pass_duration=seg_dur,
                time_offset=time_offset,
                basic_vf=basic_vf,
                basic_cfg=basic_cfg,
                pip_cfg=pip_cfg,
                selected_assets=selected_assets,
                static_sticker_png=static_sticker_png,
                anim_gifs=anim_gifs,
                sig_cfg=sig_cfg,
                sig_asset=sig_asset,
                effective_burn=effective_burn,
                ass_path=seg_ass_path,
                resolved_bgm=resolved_bgm,
                crf=crf,
                preset=preset,
            )
            if not applied_layers:
                applied_layers = seg_layers
            seg_text = " ".join(to_simplified(c.display_text).strip() for c in sp.clauses if c.display_text).strip()
            rendered_segments.append(
                {
                    "index": idx,
                    "span_id": sp.span_id,
                    "filename": seg_path.name,
                    "path": str(seg_path),
                    "source_path": sp.source_path,
                    "source_start": round(sp.source_start, 3),
                    "source_end": round(sp.source_end, 3),
                    "target_start": round(time_offset, 3),
                    "target_end": round(time_offset + seg_dur, 3),
                    "duration_seconds": round(seg_dur, 3),
                    "time_offset": round(time_offset, 3),
                    "overlay_count": len(seg_overlays),
                    "has_broll": bool(seg_overlays),
                    "text": seg_text,
                }
            )
            cursor = time_offset + seg_dur

    snapshot["applied_layers"] = list(applied_layers)
    return {
        "export_mode": effective_export_mode,
        "output_mp4": rendered_mp4,
        "output_segments_dir": rendered_seg_dir,
        "output_segments": rendered_segments,
        "output_srt": str(srt_path),
        "output_txt": str(txt_path),
        "ass_path": str(merged_ass_path) if merged_ass_path else None,
        "burn_subtitles": effective_burn,
        "bgm_used": str(resolved_bgm) if resolved_bgm else None,
        "overlay_count": len(active_overlays),
        "signature_png": str(sig_asset[0]) if sig_asset else None,
        "corner_stickers_png": str(static_sticker_png) if static_sticker_png else None,
        "applied_dedup_layers": applied_layers,
        "dedup_snapshot": snapshot,
        "width": width,
        "height": height,
        "fps": fps,
        "duration_seconds": round(total_duration, 3),
    }
