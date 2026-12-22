"""Optional V1 extensions. The base stage definitions remain unchanged."""
from __future__ import annotations

SEMANTIC_STAGES = [("claim_extract", "信息提取", 66), ("claim_group", "语义归组", 72)]
PRUNE_STAGES = [("order_prune", "去水审校", 90)]
PLUGIN_STAGES = [*SEMANTIC_STAGES, *PRUNE_STAGES]
SEMANTIC_IDS = {sid for sid, _, _ in SEMANTIC_STAGES}
PRUNE_IDS = {sid for sid, _, _ in PRUNE_STAGES}
PLUGIN_IDS = {sid for sid, _, _ in PLUGIN_STAGES}


def semantic_config(config=None):
    if isinstance(config, dict):
        if isinstance(config.get("semantic_groups"), dict):
            return dict(config["semantic_groups"])
        if "enabled" in config:
            return dict(config)
    return {"version": "v1", "stage": "S3–S4", "enabled": False}


def prune_config(config=None):
    if isinstance(config, dict) and isinstance(config.get("order_prune"), dict):
        return dict(config["order_prune"])
    return {"version": "v1", "stage": "S4–S5", "enabled": False, "min_seconds": 80}


def extend_stages(stages, enabled=False, version="v1", job_type="direct"):
    if version not in {"v1", "pro_cut"} or job_type == "remix":
        return stages
    if isinstance(enabled, dict):
        semantic_on = bool(semantic_config(enabled).get("enabled"))
        prune_on = bool(version == "v1" and prune_config(enabled).get("enabled"))
    else:
        semantic_on = bool(enabled)
        prune_on = False
    extra = []
    if semantic_on:
        extra.extend(SEMANTIC_STAGES)
    if prune_on:
        extra.extend(PRUNE_STAGES)
    if not extra:
        return stages
    return sorted([*stages, *extra], key=lambda s: s[2])


def configuration(path=None):
    from .rule_pipeline import load_settings
    features = load_settings(path)["features"]
    semantic = dict(features["semantic_groups"])
    prune = dict(features["order_prune"])
    # Keep top-level enabled/version/stage for semantic_groups backward compatibility.
    return {
        **semantic,
        "semantic_groups": semantic,
        "order_prune": prune,
    }
