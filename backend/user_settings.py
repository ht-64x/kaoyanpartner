from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from backend.config import SETTINGS

VALID_THEMES = ("light", "dark")
VALID_REASONING_EFFORTS = ("off", "low", "medium", "high", "xhigh")


def settings_file_path(data_dir: Path | None = None) -> Path:
    base = data_dir if data_dir is not None else SETTINGS.data_dir
    return base / "user_settings.json"


def _defaults() -> dict[str, Any]:
    return {
        "llm_base_url": SETTINGS.llm_base_url,
        "llm_api_key": SETTINGS.llm_api_key,
        "llm_model": SETTINGS.llm_model,
        "persona_prompt": "",
        "theme": "light",
        "reasoning_effort": "medium",
    }


def get_runtime_settings(data_dir: Path | None = None) -> dict[str, Any]:
    """实时读取用户持久化设置（缺失字段回退 .env 默认值）。"""
    merged = _defaults()
    fp = settings_file_path(data_dir)
    if fp.exists():
        try:
            stored = json.loads(fp.read_text(encoding="utf-8"))
            if isinstance(stored, dict):
                for key in ("llm_base_url", "llm_api_key", "llm_model", "persona_prompt", "theme", "reasoning_effort"):
                    val = stored.get(key)
                    if isinstance(val, str):
                        if key in ("llm_base_url", "llm_api_key", "llm_model") and not val.strip():
                            continue
                        if key == "theme" and val not in VALID_THEMES:
                            continue
                        if key == "reasoning_effort" and val not in VALID_REASONING_EFFORTS:
                            continue
                        merged[key] = val.rstrip("/") if key == "llm_base_url" else val
        except Exception:
            pass
    return merged


def save_runtime_settings(patch: dict[str, Any], data_dir: Path | None = None) -> dict[str, Any]:
    """保存用户设置，立即热生效。"""
    current = get_runtime_settings(data_dir)
    defaults = _defaults()

    for key in ("llm_base_url", "llm_api_key", "llm_model"):
        if key in patch and patch[key] is not None:
            val = str(patch[key]).strip()
            if val:
                current[key] = val.rstrip("/") if key == "llm_base_url" else val
            else:
                current[key] = defaults[key]

    if "persona_prompt" in patch and patch["persona_prompt"] is not None:
        current["persona_prompt"] = str(patch["persona_prompt"]).strip()[:2000]

    if "theme" in patch and patch["theme"] in VALID_THEMES:
        current["theme"] = patch["theme"]

    if "reasoning_effort" in patch and patch["reasoning_effort"] in VALID_REASONING_EFFORTS:
        current["reasoning_effort"] = patch["reasoning_effort"]

    fp = settings_file_path(data_dir)
    fp.parent.mkdir(parents=True, exist_ok=True)
    tmp_fp = fp.with_suffix(".json.tmp")
    tmp_fp.write_text(json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_fp.replace(fp)
    return current


def get_public_settings(data_dir: Path | None = None) -> dict[str, Any]:
    return get_runtime_settings(data_dir)
