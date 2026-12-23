"""Conservative acoustic pause boundary calibration. Never expands selected ranges."""
from __future__ import annotations

import copy
import math
import re
import subprocess

from .filler_rules import clips_digest

OPTIONS = {"noise_db": -38, "min_pause": .12, "keep_pause": .08, "max_trim": .6, "word_tolerance": .12}
ADAPTIVE_NOISE_BOUNDS = (-36.0, -24.0)
ADAPTIVE_NOISE_MARGIN_DB = 2.5
ADAPTIVE_SPEECH_HEADROOM_DB = 8.0


def estimate_noise_floor_db(
    media,
    *,
    start: float = 0.0,
    duration: float = 30.0,
    min_db: float = ADAPTIVE_NOISE_BOUNDS[0],
    max_db: float = ADAPTIVE_NOISE_BOUNDS[1],
    fallback_db: float | None = None,
) -> tuple[float, dict]:
    """Estimate an adaptive silence detection threshold (dB) from audio RMS distribution.

    Clamped to ``[min_db, max_db]`` (default ``[-36.0, -24.0]`` dB). Any probing failure
    or flat/unparseable signal safely falls back to ``fallback_db`` (default ``-38.0`` dB).
    """
    fallback = float(OPTIONS["noise_db"] if fallback_db is None else fallback_db)
    try:
        result = subprocess.run([
            "ffmpeg", "-hide_banner", "-nostdin",
            "-ss", str(max(0.0, float(start))),
            "-t", str(max(1.0, float(duration))),
            "-i", str(media), "-vn",
            "-af", "astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.Peak_level:file=-",
            "-f", "null", "-",
        ], capture_output=True, text=True, errors="replace", timeout=45)
        if result.returncode:
            return fallback, {"used_fallback": True, "reason": "ffmpeg_error", "noise_db": fallback}
        raw_output = (result.stdout or "") + "\n" + (result.stderr or "")
        levels: list[float] = []
        for token in re.findall(r"lavfi\.astats\.Overall\.(?:Peak_level|RMS_level)=([^\s]+)", raw_output):
            low = token.strip().lower()
            if low in ("-inf", "-infinity"):
                levels.append(-90.0)
                continue
            try:
                val = float(low)
            except ValueError:
                continue
            if math.isfinite(val):
                levels.append(val)
        if len(levels) < 5:
            return fallback, {
                "used_fallback": True, "reason": "insufficient_samples",
                "samples": len(levels), "noise_db": fallback,
            }
        levels.sort()
        n = len(levels)
        p15 = levels[int(0.15 * (n - 1))]
        p75 = levels[int(0.75 * (n - 1))]
        if p75 - p15 < 4.0:
            return fallback, {
                "used_fallback": True, "reason": "low_dynamic_range",
                "p15": round(p15, 2), "p75": round(p75, 2),
                "samples": n, "noise_db": fallback,
            }
        raw_threshold = min(p15 + ADAPTIVE_NOISE_MARGIN_DB, p75 - ADAPTIVE_SPEECH_HEADROOM_DB)
        clamped = round(max(float(min_db), min(float(max_db), raw_threshold)), 1)
        return clamped, {
            "used_fallback": False,
            "p15": round(p15, 2),
            "p75": round(p75, 2),
            "raw_db": round(raw_threshold, 2),
            "noise_db": clamped,
            "samples": n,
        }
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return fallback, {"used_fallback": True, "reason": "probe_exception", "noise_db": fallback}


def pauses(media, start, end, *, noise_db: float | None = None):
    threshold = OPTIONS["noise_db"] if noise_db is None else float(noise_db)
    result = subprocess.run([
        "ffmpeg", "-hide_banner", "-nostdin", "-ss", str(start), "-t", str(end-start),
        "-i", str(media), "-vn", "-af",
        f"silencedetect=noise={threshold}dB:d={OPTIONS['min_pause']}",
        "-f", "null", "-"], capture_output=True, text=True, errors="replace", timeout=90)
    if result.returncode:
        raise ValueError("气口音频分析失败：" + result.stderr[-500:])
    intervals, pending = [], None
    for kind, raw in re.findall(r"silence_(start|end):\s*([\d.eE+-]+)", result.stderr):
        value = max(0., min(end-start, float(raw)))
        if kind == "start":
            pending = value
        elif pending is not None:
            intervals.append((start+pending, start+value)); pending = None
    if pending is not None:
        intervals.append((start+pending, end))
    return intervals


def _split_interior_pauses(after, spoken, interior_found, *,
                           min_pause: float = 0.35,
                           keep_pad: float = 0.08,
                           min_piece: float = 0.25):
    """对句内超过 min_pause 的静音停顿执行安全 Jump Cut，避开字音并保留合理气口余量。"""
    seg_start, seg_end = float(after['start']), float(after['end'])
    cuts = []
    for p_start, p_end in sorted(interior_found):
        if p_end <= seg_start + 0.05 or p_start >= seg_end - 0.05:
            continue
        clipped_start = max(seg_start, float(p_start))
        clipped_end = min(seg_end, float(p_end))
        if clipped_end - clipped_start < min_pause - 1e-6:
            continue
        # 避开任何跨过该停顿的词区间，确保不截断字音
        if any(w_s < clipped_start + 0.03 and w_e > clipped_end - 0.03 for w_s, w_e in spoken):
            continue
        cut_start = clipped_start + keep_pad
        cut_end = clipped_end - keep_pad
        # 若停顿两侧紧邻词时间戳，额外留 40ms 安全缓冲保护辅音尾音/起音
        prev_words = [w_e for w_s, w_e in spoken if w_e <= clipped_start + 0.05]
        next_words = [w_s for w_s, w_e in spoken if w_s >= clipped_end - 0.05]
        if prev_words:
            cut_start = max(cut_start, max(prev_words) + 0.04)
        if next_words:
            cut_end = min(cut_end, min(next_words) - 0.04)
        if cut_end - cut_start < 0.12:
            continue
        if cuts and cut_start <= cuts[-1][1]:
            cuts[-1] = (cuts[-1][0], max(cuts[-1][1], cut_end))
        else:
            cuts.append((round(cut_start, 3), round(cut_end, 3)))

    if not cuts:
        return [after], 0

    pieces = []
    cursor = seg_start
    valid_cuts = 0
    for c_start, c_end in cuts:
        if c_start - cursor < min_piece or seg_end - c_end < min_piece:
            continue
        pieces.append({**copy.deepcopy(after), 'start': round(cursor, 3), 'end': round(c_start, 3)})
        cursor = c_end
        valid_cuts += 1
    if not valid_cuts:
        return [after], 0
    pieces.append({**copy.deepcopy(after), 'start': round(cursor, 3), 'end': round(seg_end, 3)})
    return pieces, valid_cuts


def calibrate(clips, media, virtual_timeline=None, progress=None, words=None, *,
              trim_interior_pauses: bool = False,
              interior_pause_min_sec: float = 0.35,
              interior_keep_pad: float = 0.08,
              adaptive_noise: bool = False):
    """Trim edge pauses; optionally execute safe interior pause Jump Cut when enabled.

    Default ``trim_interior_pauses=False`` and ``adaptive_noise=False`` preserve exact
    V1 edge-only calibration at fixed ``-38dB``.
    Analyse bounded edge windows (and full span when interior jump-cut is enabled),
    including virtual timeline source/speed mapping.
    """
    from .pipeline.render import build_virtual_segments
    cleaned, rows = [], []
    adaptive_cache: dict[str, tuple[float, dict]] = {}
    for index, before in enumerate(clips):
        start, end = float(before['start']), float(before['end'])
        if not all(math.isfinite(t) for t in (start, end)) or end <= start:
            raise ValueError("气口检测片段区间无效")
        spoken = [(float(w['s']), float(w['e'])) for w in (words or [])
                  if isinstance(w, dict) and isinstance(w.get('s'), (int,float))
                  and isinstance(w.get('e'), (int,float)) and w['e'] > w['s']
                  and w['e'] > start and w['s'] < end]
        found = []
        windows = ([(start, end)] if trim_interior_pauses
                   else [(start, min(end, start+1.0)), (max(start, end-1.0), end)])
        for a, b in windows if spoken else []:
            window = {**before, 'start': a, 'end': b}
            pieces = build_virtual_segments([window], virtual_timeline) if virtual_timeline else [
                {'source_path': media, 'source_start': a, 'source_end': b,
                 'timeline_start': a, 'speed': 1}]
            for piece in pieces:
                source_path = piece['source_path']
                source_start, source_end = piece['source_start'], piece['source_end']
                speed = float(piece.get('speed', 1))
                offset = piece['timeline_start']
                if adaptive_noise:
                    key = str(source_path)
                    if key not in adaptive_cache:
                        adaptive_cache[key] = estimate_noise_floor_db(
                            source_path, start=max(0.0, float(source_start)), duration=30.0,
                        )
                    eff_noise_db = adaptive_cache[key][0]
                    detected = pauses(source_path, source_start, source_end, noise_db=eff_noise_db)
                else:
                    detected = pauses(source_path, source_start, source_end)
                found.extend((offset+(x-source_start)/speed, offset+(y-source_start)/speed)
                             for x, y in detected)
        new_start, new_end = start, end
        for a, b in found:
            # A pause must touch the boundary and end inside the analysis window.
            if a <= start+.025 and b < min(end, start+1.)-.025:
                new_start = max(new_start, min(start+OPTIONS['max_trim'], b-OPTIONS['keep_pause']))
            if b >= end-.025 and a > max(start, end-1.)+.025:
                new_end = min(new_end, max(end-OPTIONS['max_trim'], a+OPTIONS['keep_pause']))
        if spoken:
            # ASR word edges are estimates. Permit at most 120ms acoustic correction
            # into the edge token, while preserving its body and all interior words.
            first = min(spoken)
            last = max(spoken, key=lambda w: w[1])
            new_start = min(new_start, max(start, min(first[0]+OPTIONS['word_tolerance'], first[1]-.08)))
            new_end = max(new_end, min(end, max(last[1]-OPTIONS['word_tolerance'], last[0]+.08)))
        if new_end-new_start < .3:
            new_start, new_end = start, end
        new_start = max(start, round(new_start, 3)) if new_start-start >= .015 else start
        new_end = min(end, round(new_end, 3)) if end-new_end >= .015 else end
        after = {**copy.deepcopy(before), 'start': new_start, 'end': new_end}

        if trim_interior_pauses and spoken:
            interior_pieces, jump_cuts = _split_interior_pauses(
                after, spoken, found,
                min_pause=float(interior_pause_min_sec),
                keep_pad=float(interior_keep_pad),
            )
            cleaned.extend(interior_pieces)
            after_duration = sum(p['end'] - p['start'] for p in interior_pieces)
            changed = (after['start'], after['end']) != (before['start'], before['end']) or jump_cuts > 0
            reason = (
                f'边缘校准 + 句内停顿快剪 {jump_cuts} 处（保留 {round(interior_keep_pad * 1000)}ms 气口余量）'
                if jump_cuts > 0 else (
                    '边缘停顿校准，保留 80ms 自然停顿' if changed else '没有可靠边缘或句内气口，保留原切点'
                )
            )
            rows.append({'id': before['id'], 'text': before.get('text', ''),
                         'start': start, 'end': end, 'new_start': interior_pieces[0]['start'],
                         'new_end': interior_pieces[-1]['end'],
                         'pieces': len(interior_pieces), 'interior_jump_cuts': jump_cuts,
                         'removed_seconds': round(end-start-after_duration, 3),
                         'status': 'adjusted' if changed else 'unchanged',
                         'reason': reason})
        else:
            cleaned.append(after)
            changed = (after['start'], after['end']) != (before['start'], before['end'])
            rows.append({'id': before['id'], 'text': before.get('text', ''),
                         'start': start, 'end': end, 'new_start': after['start'], 'new_end': after['end'],
                         'removed_seconds': round(end-start-(after['end']-after['start']), 3),
                         'status': 'adjusted' if changed else 'unchanged',
                         'reason': '边缘停顿校准，保留 80ms 自然停顿' if changed else ('没有可靠边缘气口，保留原切点' if spoken else '缺少词级时间戳保护，保留原切点')})
        if progress:
            progress(index+1, len(clips))

    options = dict(OPTIONS)
    if trim_interior_pauses:
        options['trim_interior_pauses'] = True
        options['interior_pause_min_sec'] = float(interior_pause_min_sec)
        options['interior_keep_pad'] = float(interior_keep_pad)
    if adaptive_noise:
        options['adaptive_noise'] = True
        if adaptive_cache:
            first_db, first_meta = next(iter(adaptive_cache.values()))
            options['noise_db'] = first_db
            options['adaptive_noise_meta'] = first_meta
    return {'version': 2 if trim_interior_pauses else 1, 'options': options,
            'source_candidates': copy.deepcopy(clips),
            'cleaned_candidates': cleaned, 'cleaned_digest': clips_digest(cleaned), 'rows': rows,
            'total_seconds': round(sum(c['end']-c['start'] for c in cleaned), 3)}


def restore(report, clips):
    if report is None:
        return clips
    cleaned = report.get('cleaned_candidates')
    version = report.get('version')
    if (version not in (1, 2) or report.get('source_candidates') != clips
            or not isinstance(cleaned, list)
            or report.get('cleaned_digest') != clips_digest(cleaned)):
        raise ValueError('气口检测快照失配，请重新执行 S4')
    if version == 1:
        if len(cleaned) != len(clips):
            raise ValueError('气口检测快照失配，请重新执行 S4')
        for before, after in zip(clips, cleaned):
            if ({k:v for k,v in before.items() if k not in ('start','end')} !=
                    {k:v for k,v in after.items() if k not in ('start','end')}
                    or not before['start'] <= after['start'] < after['end'] <= before['end']):
                raise ValueError('气口检测切点无效，请重新执行 S4')
        return cleaned
    # version == 2: allows 1 or more non-overlapping sub-clips per source clip (interior jump cut)
    index = 0
    for before in clips:
        expected_meta = {k: v for k, v in before.items() if k not in ('start', 'end')}
        last_end = float(before['start'])
        count = 0
        while (index < len(cleaned)
               and cleaned[index].get('id') == before['id']
               and float(cleaned[index]['start']) >= float(before['start']) - 1e-6
               and float(cleaned[index]['end']) <= float(before['end']) + 1e-6):
            after = cleaned[index]
            if ({k: v for k, v in after.items() if k not in ('start', 'end')} != expected_meta
                    or not last_end - 1e-6 <= float(after['start']) < float(after['end']) <= float(before['end']) + 1e-6):
                raise ValueError('气口检测切点无效，请重新执行 S4')
            last_end = float(after['end'])
            index += 1
            count += 1
        if count == 0:
            raise ValueError('气口检测切点无效，请重新执行 S4')
    if index != len(cleaned):
        raise ValueError('气口检测切点无效，请重新执行 S4')
    return cleaned
