"""Job-local routing. Never change the V1 stage sequence or its defaults."""
from __future__ import annotations

V2_STAGES = [
    ("asr", "语音转写与切分", 20),
    ("filter", "规则粗筛", 40),
    ("judge", "V2 完整表达整理", 60),
    ("order", "V2 成片编排", 75),
    ("review", "V2 成片验收", 90),
    ("render", "渲染成片", 100),
]


V1B_STAGE_NAMES = {
    "asr": "语音转写与切分",
    "filter": "规则粗筛",
    "judge": "V1-b 语义评分判定",
    "order": "V1-b 黄金钩子编排",
    "render": "V1-b 渲染与后处理",
}

V1B_DEFAULT_TARGET = (80.0, 100.0)
V1B_DEFAULT_TARGET_STR = "80-100"


def normalize_version(value: object = None) -> str:
    version = "v1" if value is None else str(value).strip().lower()
    if version == "v1_b":
        version = "v1-b"
    if version not in {"v1", "v1-b", "v2", "v3"}:
        raise ValueError("剪辑版本必须是 V1、V1-b、V2 或 V3")
    return version


def stages_for(version: object, legacy: list) -> list:
    version = normalize_version(version)
    if version == "v1-b":
        return [(sid, V1B_STAGE_NAMES.get(sid, name), pos) for sid, name, pos in legacy]
    if version == "v2":
        return V2_STAGES
    if version == "v3":
        return [(sid, "V3 AI 精选编排" if sid == "order" else name, pos) for sid, name, pos in legacy]
    return legacy
