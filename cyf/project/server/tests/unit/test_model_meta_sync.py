"""模型元数据同步测试 — service/model_meta_sync.py。

覆盖：
- 分组推断（生图 / 供应商前缀 / 兜底前缀）
- include 前缀与 exclude 关键词过滤
- 增量同步：新建、只补空分组、修正 status_valid、不覆盖人工配置
- 数据源降级：元数据接口不可用 → 用网关 /v1/models；两个源都没有 → 不写库
"""

from dataclasses import replace
from unittest.mock import patch

import pytest

from model.entities import ModelMeta
from service.model_meta_sync import (
    IMAGE_GROUP,
    infer_model_group,
    is_excluded_model,
    is_image_model_name,
    is_non_chat_model,
    match_include_prefix,
    normalize_metadata,
    sync_model_meta,
)


# ============================================================================
# 分组推断
# ============================================================================

class TestInferModelGroup:
    def test_supplier_prefixes(self):
        assert infer_model_group("gpt-6.2-sol") == "gpt"
        assert infer_model_group("claude-sonnet-5-5") == "claude"
        assert infer_model_group("gemini-4-argon") == "gemini"
        assert infer_model_group("qwen3.5-plus") == "qwen"
        assert infer_model_group("deepseek-v4.1-flash") == "deepseek"
        assert infer_model_group("glm-5.4") == "glm"
        assert infer_model_group("doubao-seed-2-1-pro") == "doubao"
        assert infer_model_group("grok-4.7") == "grok"
        assert infer_model_group("kimi-k3.1-pro") == "kimi"

    def test_image_models_get_image_group(self):
        assert infer_model_group("gpt-image-2.6-flare") == IMAGE_GROUP
        assert infer_model_group("gemini-3-pro-image-c") == IMAGE_GROUP
        assert infer_model_group("nano-banana-pro-c") == IMAGE_GROUP
        assert infer_model_group("doubao-seedream-5-0-flash") == IMAGE_GROUP
        assert is_image_model_name("imagen-4.0-ultra-generate-001") is True
        assert is_image_model_name("gpt-5.4-nano") is False

    def test_unknown_prefix_uses_fallback(self):
        assert infer_model_group("zzz-unknown-model", fallback_group="zzz") == "zzz"
        assert infer_model_group("zzz-unknown-model") == ""

    def test_empty_name(self):
        assert infer_model_group("") == ""


class TestMatchIncludePrefix:
    def test_matches_configured_prefix(self):
        assert match_include_prefix("gpt-5.4-nano", ["gpt", "gemini"]) == "gpt"
        assert match_include_prefix("Gemini-4-argon", ["gpt", "gemini"]) == "gemini"

    def test_no_match(self):
        assert match_include_prefix("bge-m3", ["gpt", "gemini"]) == ""

    def test_empty_prefixes(self):
        assert match_include_prefix("gpt-5", []) == ""


class TestIsExcludedModel:
    def test_substring_match_is_case_insensitive(self):
        assert is_excluded_model("gpt-4.1-mini", ["gpt-4.1"]) is True
        assert is_excluded_model("Qwen3-Rerank", ["qwen-"]) is False
        assert is_excluded_model("gemini-3-flash-preview-thinking-*", ["*"]) is True

    def test_no_keywords(self):
        assert is_excluded_model("gpt-5.4-nano", []) is False


class TestNormalizeMetadata:
    def test_maps_api_fields(self):
        items = normalize_metadata(
            [
                {"id": "gpt-6.2-sol", "desc_zh": "旗舰", "recommend": True, "allow_net": False, "exists": True},
                {"id": "old-model", "exists": False},
                {"model_name": "legacy", "model_desc": "旧数据", "status_valid": True},
                {"desc_zh": "缺少 id"},
            ]
        )
        assert [item["model_name"] for item in items] == ["gpt-6.2-sol", "old-model", "legacy"]
        assert items[0]["model_desc"] == "旗舰"
        assert items[0]["recommend"] is True
        assert items[0]["allow_net"] is False
        assert items[0]["status_valid"] is True
        assert items[1]["status_valid"] is False
        assert items[2]["model_desc"] == "旧数据"


class TestIsNonChatModel:
    def test_embedding_and_rerank_models(self):
        assert is_non_chat_model("gemini-embedding-2") is True
        assert is_non_chat_model("qwen3.7-text-rerank") is True
        assert is_non_chat_model("bge-m3") is True

    def test_speech_models(self):
        assert is_non_chat_model("gemini-3.8-flash-tts") is True
        assert is_non_chat_model("whisper-1") is True

    def test_chat_models_are_not_excluded(self):
        assert is_non_chat_model("gpt-6.2-sol") is False
        assert is_non_chat_model("gemini-4-argon") is False
        assert is_non_chat_model("claude-sonnet-5-5") is False


# ============================================================================
# 增量同步
# ============================================================================

class TestSyncModelMeta:
    def _run(self, upstream_ids, metadata=None):
        """跑一次同步。metadata 非空时走元数据接口分支。"""
        with patch("service.model_meta_sync.fetch_model_ids_from_api", return_value=list(upstream_ids)), \
             patch("service.model_meta_sync.fetch_metadata_from_api", return_value=metadata):
            return sync_model_meta(reason="test")

    def _run_with_metadata(self, metadata, upstream_ids=()):
        """配置了元数据接口地址时跑同步（走元数据接口分支）。"""
        from conf.runtime import runtime_state

        settings = replace(runtime_state.settings, model_meta_data_url="https://example.com/api/models-data")
        with patch("conf.runtime.runtime_state.settings", settings), \
             patch("service.model_meta_sync.fetch_model_ids_from_api", return_value=list(upstream_ids)), \
             patch("service.model_meta_sync.fetch_metadata_from_api", return_value=metadata):
            return sync_model_meta(reason="test")

    def test_creates_new_model_with_inferred_group(self):
        stats = self._run(["gpt-6.2-sol", "gemini-4-argon"])

        assert stats["source"] == "models_list"
        assert stats["created"] == 2

        row = ModelMeta.get(ModelMeta.model_name == "gpt-6.2-sol")
        assert row.model_grp == "gpt"
        assert row.status_valid is True
        assert row.recommend is False
        assert row.allow_net is True
        assert row.model_type == 1

        assert ModelMeta.get(ModelMeta.model_name == "gemini-4-argon").model_grp == "gemini"

    def test_new_image_model_marked_as_image_type(self):
        self._run(["gpt-image-2.6-flare"])
        row = ModelMeta.get(ModelMeta.model_name == "gpt-image-2.6-flare")
        assert row.model_grp == IMAGE_GROUP
        assert row.model_type == 2

    def test_model_outside_include_prefixes_is_skipped(self):
        stats = self._run(["bge-m3", "whisper-1"])
        assert stats["created"] == 0
        assert stats["skipped"] == 2
        assert ModelMeta.select().count() == 0

    def test_excluded_model_is_skipped(self):
        stats = self._run(["qwen3-7b-instruct"])
        assert stats["created"] == 0
        assert ModelMeta.select().count() == 0

    def test_non_chat_model_is_skipped(self):
        stats = self._run(["gemini-embedding-2", "qwen3.7-text-rerank"])
        assert stats["created"] == 0
        assert stats["skipped"] == 2
        assert ModelMeta.select().count() == 0

    def test_fills_empty_group_and_fixes_status_valid(self):
        ModelMeta.create(
            model_name="gpt-5.4-nano",
            model_desc="人工描述",
            recommend=True,
            allow_net=False,
            status_valid=False,
            model_type=3,
            model_grp="",
        )

        stats = self._run(["gpt-5.4-nano"])

        assert stats["updated"] == 1
        row = ModelMeta.get(ModelMeta.model_name == "gpt-5.4-nano")
        assert row.model_grp == "gpt"           # 空分组被补上
        assert row.status_valid is True          # 上游确实在提供
        assert row.model_desc == "人工描述"      # 描述不被推导模式覆盖
        assert row.recommend is True             # 推荐位不被覆盖
        assert row.allow_net is False            # 联网标记不被覆盖
        assert row.model_type == 3               # 模型类型不被覆盖

    def test_keeps_curated_group(self):
        ModelMeta.create(
            model_name="gpt-image-1.5",
            model_desc="",
            recommend=True,
            allow_net=True,
            status_valid=True,
            model_type=2,
            model_grp="生图",
        )

        self._run(["gpt-image-1.5"])

        row = ModelMeta.get(ModelMeta.model_name == "gpt-image-1.5")
        assert row.model_grp == "生图"
        assert row.model_type == 2

    def test_metadata_source_updates_existing_fields(self):
        ModelMeta.create(
            model_name="gpt-6.2-sol",
            model_desc="旧描述",
            recommend=False,
            allow_net=True,
            status_valid=False,
            model_type=1,
            model_grp="",
        )

        metadata = [
            {"id": "gpt-6.2-sol", "desc_zh": "新描述", "recommend": True, "allow_net": False, "exists": True}
        ]
        stats = self._run_with_metadata(metadata)

        assert stats["source"] == "metadata_api"
        assert stats["updated"] == 1
        row = ModelMeta.get(ModelMeta.model_name == "gpt-6.2-sol")
        assert row.model_desc == "新描述"
        assert row.recommend is True
        assert row.allow_net is False
        assert row.status_valid is True
        assert row.model_grp == "gpt"

    def test_no_data_source_writes_nothing(self):
        with patch("service.model_meta_sync.fetch_model_ids_from_api", return_value=[]), \
             patch("service.model_meta_sync.fetch_metadata_from_api", return_value=None):
            stats = sync_model_meta(reason="test")

        assert stats["total"] == 0
        assert stats["created"] == 0
        assert ModelMeta.select().count() == 0

    def test_existing_model_is_not_duplicated(self):
        ModelMeta.create(
            model_name="gpt-6.2-sol",
            model_desc="",
            recommend=False,
            allow_net=True,
            status_valid=True,
            model_type=1,
            model_grp="gpt",
        )

        stats = self._run(["gpt-6.2-sol"])

        assert stats["created"] == 0
        assert stats["updated"] == 0
        assert ModelMeta.select().count() == 1

    def test_case_insensitive_match_updates_existing_row(self):
        ModelMeta.create(
            model_name="ChatTTS",
            model_desc="",
            recommend=False,
            allow_net=True,
            status_valid=True,
            model_type=1,
            model_grp="",
        )

        # 上游给的是同名但大小写不同的写法，不应新建重复行
        stats = self._run(["chattts"])

        assert stats["created"] == 0
        assert ModelMeta.select().count() == 1
