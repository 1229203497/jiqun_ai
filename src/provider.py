"""Provider 管理: API 供应商注册、切换、查询。

providers.yaml 是唯一的配置源。切换 provider 时：
1. 更新 providers.yaml 的 active 字段
2. 所有 Flow 配置自动读取 active provider 的 api_base / api_key / model
"""

from __future__ import annotations

import os
from pathlib import Path

import yaml

PROVIDERS_PATH = Path(__file__).resolve().parent.parent / "config" / "providers.yaml"


def _load_config() -> dict:
    with open(PROVIDERS_PATH, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _save_config(config: dict) -> None:
    with open(PROVIDERS_PATH, "w", encoding="utf-8") as f:
        yaml.dump(config, f, allow_unicode=True, default_flow_style=False, sort_keys=False)


def list_providers() -> list[dict]:
    """列出所有 provider 及其状态。"""
    config = _load_config()
    active = config.get("active", "")
    result = []
    for pid, p in config.get("providers", {}).items():
        result.append({
            "id": pid,
            "name": p.get("name", pid),
            "api_base": p.get("api_base", ""),
            "models": p.get("models", []),
            "default_model": p.get("default_model", ""),
            "active": pid == active,
        })
    return result


def get_active_provider() -> dict | None:
    """获取当前激活的 provider 配置。"""
    config = _load_config()
    active_id = config.get("active", "")
    if not active_id:
        return None
    p = config.get("providers", {}).get(active_id)
    if not p:
        return None
    return {
        "id": active_id,
        "name": p.get("name", active_id),
        "api_base": p.get("api_base", ""),
        "api_key_env": p.get("api_key_env", ""),
        "models": p.get("models", []),
        "default_model": p.get("default_model", ""),
    }


def switch_provider(provider_id: str) -> dict:
    """切换到指定 provider。返回新的 active provider 信息。"""
    config = _load_config()
    providers = config.get("providers", {})
    if provider_id not in providers:
        available = ", ".join(providers.keys())
        raise ValueError(f"Provider '{provider_id}' 不存在。可用: {available}")

    config["active"] = provider_id
    _save_config(config)
    return get_active_provider()


def get_provider_env(provider_id: str | None = None) -> dict:
    """获取 provider 的运行时配置（解析环境变量）。

    Returns:
        {"model": str, "api_base": str, "api_key": str}
    """
    config = _load_config()
    pid = provider_id or config.get("active", "")
    p = config.get("providers", {}).get(pid, {})

    api_key_env = p.get("api_key_env", "")
    api_key = os.environ.get(api_key_env, "") if api_key_env else ""

    return {
        "model": p.get("default_model", ""),
        "api_base": p.get("api_base", ""),
        "api_key": api_key,
        "api_key_env": api_key_env,
        "merge_system_to_user": p.get("merge_system_to_user", False),
    }


def apply_provider_to_flow_config(flow_config: dict, provider_id: str | None = None) -> dict:
    """将 provider 配置注入 Flow 配置（不修改原文件，返回新 dict）。"""
    env = get_provider_env(provider_id)
    flow_config = dict(flow_config)  # shallow copy
    flow_config["default_model"] = env["model"]
    flow_config["default_api_base"] = env["api_base"]
    flow_config["default_api_key_env"] = env["api_key_env"]
    return flow_config
