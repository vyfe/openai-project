"""模型元数据同步。

数据源优先级：

1. **元数据接口**（可选，`[model_filter] models_data_url`）：带描述、推荐位、是否在售等字段。
2. **网关 OpenAI 兼容的 `/v1/models`**：只有模型 id 列表，但一直可用。

背景：2026-10-13 起 V-API 网关下线了原 `api.vveai.com/api/models-data`（404），
同步退化成「写死 8 个默认模型 + 只 insert 不 update」，结果是：

- 新模型两个月不再入库；
- 新行的 `model_grp` 为空，被前端的分组接口 `get_grouped_models()` 直接丢弃；
- 上游标 `exists=false` 的行 `status_valid=0` 后永不修正，永久隐身。

现在的行为：

- 第 1 类可用就用它，并**更新**已有行的描述 / 推荐位 / 联网 / 在售状态；
- 第 1 类不可用时降级到第 2 类：新模型按名称推断分组入库，已有行修正
  `status_valid`（上游确实在提供）并补齐空分组；
- 两个数据源都不可用时**不写库**，不再用兜底常量污染 ModelMeta；
- 人工配置的分组只补空、不覆盖，避免把运营整理过的分组冲掉；
- 是否登记某个模型由 `[model_filter] include_prefixes` / `exclude_keywords` 决定。
"""

from typing import Any, Dict, List, Optional

import requests

from conf.runtime import runtime_state
from model.repositories.model_meta_repository import (
    create_model_meta,
    get_model_meta_map,
    update_model_meta,
)

# 生图类模型的分组名，与生产库现有人工分组保持一致
IMAGE_GROUP = "生图"

# 名称里含这些关键词的按生图模型处理（分组 + 新建行 model_type=2）
_IMAGE_KEYWORDS = (
    "image",
    "seedream",
    "nano-banana",
    "imagen",
    "t2i",
    "stable-diffusion",
    "flux",
    "kolors",
    "wan2",
)

# 非对话类模型（向量、召回、语音、审核）——不出现在聊天模型下拉框里
_NON_CHAT_KEYWORDS = (
    "embedding",
    "embed-",
    "rerank",
    "re-rank",
    "tts",
    "whisper",
    "moderation",
    "speech",
    "bge-",
    "gte-",
)

# 名称前缀 → 分组。分组名与生产库现有人工分组保持一致。
_GROUP_BY_PREFIX = (
    ("claude", "claude"),
    ("chatgpt", "gpt"),
    ("gpt", "gpt"),
    ("o1", "gpt"),
    ("o3", "gpt"),
    ("o4", "gpt"),
    ("gemini", "gemini"),
    ("qwen", "qwen"),
    ("deepseek", "deepseek"),
    ("chatglm", "glm"),
    ("glm", "glm"),
    ("doubao", "doubao"),
    ("grok", "grok"),
    ("moonshot", "kimi"),
    ("kimi", "kimi"),
    ("ernie", "ernie"),
    ("mistral", "mistral"),
    ("llama", "llama"),
    ("minimax", "minimax"),
    ("hunyuan", "hunyuan"),
    ("step-", "step"),
    ("yi-", "yi"),
    ("spark", "spark"),
    ("gemma", "gemma"),
    ("phi-", "phi"),
)


def is_image_model_name(model_name: str) -> bool:
    """判断模型名是否属于生图模型。"""
    name = (model_name or "").strip().lower()
    return any(keyword in name for keyword in _IMAGE_KEYWORDS)


def infer_model_group(model_name: str, fallback_group: str = "") -> str:
    """按模型名推断分组；判断不出来时用 fallback_group（一般是命中的 include 前缀）。"""
    name = (model_name or "").strip().lower()
    if not name:
        return ""
    if is_image_model_name(name):
        return IMAGE_GROUP
    for prefix, group in _GROUP_BY_PREFIX:
        if name.startswith(prefix):
            return group
    return fallback_group


def match_include_prefix(model_name: str, include_prefixes: List[str]) -> str:
    """返回模型命中的 include 前缀；没命中返回空串。"""
    name = (model_name or "").strip().lower()
    for prefix in include_prefixes or []:
        normalized = (prefix or "").strip().lower()
        if normalized and name.startswith(normalized):
            return normalized
    return ""


def is_excluded_model(model_name: str, exclude_keywords: List[str]) -> bool:
    """与 model_service.filter_models 保持一致：子串匹配（大小写不敏感）即排除。"""
    name = (model_name or "").strip().lower()
    for keyword in exclude_keywords or []:
        normalized = (keyword or "").strip().lower()
        if normalized and normalized in name:
            return True
    return False


def is_non_chat_model(model_name: str) -> bool:
    """向量 / 召回 / 语音 / 审核类模型，不适合出现在聊天模型下拉框里。"""
    name = (model_name or "").strip().lower()
    return any(keyword in name for keyword in _NON_CHAT_KEYWORDS)


def fetch_metadata_from_api(
    url: str, timeout: int = 30, logger=None
) -> Optional[List[Dict[str, Any]]]:
    """拉上游元数据接口；未配置或不可用时返回 None，由调用方降级到模型列表。"""
    if not url:
        return None
    try:
        response = requests.get(url, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        if logger:
            logger.warning(f"模型元数据接口不可用，降级为模型列表推导: {exc}")
        return None

    if isinstance(payload, dict):
        payload = payload.get("models") or payload.get("data") or []
    if not isinstance(payload, list) or not payload:
        if logger:
            logger.warning("模型元数据接口返回为空或格式异常，降级为模型列表推导")
        return None
    return [item for item in payload if isinstance(item, dict)]


def fetch_model_ids_from_api(logger=None) -> List[str]:
    """从网关 OpenAI 兼容的 /v1/models 取模型 id 列表。"""
    try:
        from service.host_service import random_client

        client, _ = random_client()
        response = client.models.list()
        model_ids: List[str] = []
        for model in response.data:
            model_id = str(getattr(model, "id", "") or "").strip()
            if model_id:
                model_ids.append(model_id)
        return model_ids
    except Exception as exc:
        if logger:
            logger.error(f"获取上游模型列表失败: {exc}")
        return []


def normalize_metadata(payload: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把上游元数据条目统一成 {model_name, model_desc?, recommend?, allow_net?, status_valid?}。"""
    items: List[Dict[str, Any]] = []
    for entry in payload:
        model_name = str(entry.get("id") or entry.get("model_name") or "").strip()
        if not model_name:
            continue
        item: Dict[str, Any] = {"model_name": model_name}
        if "desc_zh" in entry or "model_desc" in entry:
            item["model_desc"] = str(entry.get("desc_zh") or entry.get("model_desc") or "")
        if "recommend" in entry:
            item["recommend"] = bool(entry.get("recommend"))
        if "allow_net" in entry:
            item["allow_net"] = bool(entry.get("allow_net"))
        if "exists" in entry or "status_valid" in entry:
            item["status_valid"] = bool(entry.get("exists", entry.get("status_valid", True)))
        items.append(item)
    return items


def sync_model_meta(logger=None, reason: str = "manual") -> Dict[str, Any]:
    """同步 ModelMeta。返回 {source, reason, created, updated, skipped, total}。"""
    settings = runtime_state.settings
    include_prefixes = list(getattr(settings, "model_include_prefixes", []) or [])
    exclude_keywords = list(getattr(settings, "model_exclude_keywords", []) or [])
    data_url = (getattr(settings, "model_meta_data_url", "") or "").strip()

    metadata = fetch_metadata_from_api(data_url, logger=logger) if data_url else None
    if metadata:
        source = "metadata_api"
        upstream = normalize_metadata(metadata)
    else:
        source = "models_list"
        # 推导模式下上游确实在提供这些模型，status_valid 统一按 True 处理
        upstream = [{"model_name": model_id, "status_valid": True} for model_id in fetch_model_ids_from_api(logger=logger)]

    stats: Dict[str, Any] = {
        "source": source,
        "reason": reason,
        "created": 0,
        "updated": 0,
        "skipped": 0,
        "errors": 0,
        "total": len(upstream),
    }
    if not upstream:
        if logger:
            logger.error("模型元数据同步跳过：上游没有可用数据源，本次不写库")
        return stats

    meta_map = get_model_meta_map()
    for item in upstream:
        try:
            _sync_one_model(item, meta_map, stats, include_prefixes, exclude_keywords)
        except Exception as exc:
            # 单个模型失败不影响其余模型（可能是并发写导致的 database is locked）
            stats["errors"] += 1
            if logger:
                logger.error(f"同步模型元数据失败，跳过该模型: {item.get('model_name')}, err={exc}")

    return stats


def _sync_one_model(
    item: Dict[str, Any],
    meta_map: Dict[str, Any],
    stats: Dict[str, Any],
    include_prefixes: List[str],
    exclude_keywords: List[str],
) -> None:
    """同步单个模型的元数据，结果累加进 stats。"""
    model_name = item["model_name"]
    prefix = match_include_prefix(model_name, include_prefixes)
    if not prefix or is_excluded_model(model_name, exclude_keywords) or is_non_chat_model(model_name):
        stats["skipped"] += 1
        return

    group = infer_model_group(model_name, fallback_group=prefix)
    existing = meta_map.get(model_name.lower())
    if existing is None:
        create_model_meta(
            {
                "model_name": model_name,
                "model_desc": item.get("model_desc", ""),
                "recommend": bool(item.get("recommend", False)),
                "allow_net": bool(item.get("allow_net", True)),
                "status_valid": bool(item.get("status_valid", True)),
                "model_type": 2 if is_image_model_name(model_name) else 1,
                "model_grp": group,
            }
        )
        stats["created"] += 1
        return

    values: Dict[str, Any] = {}
    # 分组只补空，不覆盖人工配置
    if not (existing.get("model_grp") or "").strip() and group:
        values["model_grp"] = group
    # 描述 / 推荐位 / 联网 / 在售：仅在上游给出时才更新
    for field in ("model_desc", "recommend", "allow_net", "status_valid"):
        if field not in item:
            continue
        if existing.get(field) != item[field]:
            values[field] = item[field]
    if values:
        update_model_meta(existing["id"], values)
        stats["updated"] += 1
    else:
        stats["skipped"] += 1


def print_meta_summary(limit: int = 200) -> None:
    """打印当前 ModelMeta 概览（CLI 用）。"""
    from model.entities import ModelMeta

    rows = ModelMeta.select().order_by(ModelMeta.id.desc()).limit(limit).dicts().iterator()
    print("\n当前模型元数据（按 id 倒序）:")
    print("-" * 80)
    for row in rows:
        print(
            f"{row['model_name']:<40} type={row['model_type']} "
            f"recommend={row['recommend']} net={row['allow_net']} "
            f"valid={row['status_valid']} grp={row['model_grp'] or '-'}"
        )
    print("-" * 80)
    print(f"总计: {ModelMeta.select().count()} 个模型")
