"""message_normalizer 纯函数测试 — 多模态消息归一化工具。

覆盖 Master 分支合入的多模态能力核心逻辑：
- MessagePart 构建器（text/image/file/error）
- assistant 消息 → parts 转换
- [FILE_URL:...] 提取/剥离
- 文件类型分类（image/text/unsupported）
- 多模态用户消息转换
- 模型类型缓存查询
"""

import base64
import io
import os
import zipfile
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from service.message_normalizer import (
    PART_TEXT,
    PART_IMAGE,
    PART_FILE,
    PART_ERROR,
    MAX_ATTACHMENT_TEXT_CHARS,
    _FileResult,
    _classify_file,
    _extract_pdf_text,
    _extract_pdf_page_images,
    _truncate_inline_text,
    build_text_part,
    build_image_part,
    build_file_part,
    build_error_part,
    build_parts_from_message,
    extract_text_from_parts,
    ensure_message_parts,
    extract_file_urls_from_content,
    strip_file_url_markers,
    convert_user_message_for_multimodal,
    convert_dialog_for_multimodal,
    convert_user_message_for_claude,
    convert_user_message_for_text_model,
    convert_dialog_for_text_models,
    get_model_type_from_cache,
    is_multimodal_model,
    process_file_for_multimodal,
)


# ============================================================================
# MessagePart 构建器
# ============================================================================

class TestBuildTextPart:
    def test_builds_text_part(self):
        result = build_text_part("hello")
        assert result == {"type": PART_TEXT, "text": "hello"}

    def test_builds_empty_text(self):
        result = build_text_part("")
        assert result == {"type": PART_TEXT, "text": ""}


class TestBuildImagePart:
    def test_builds_image_part_without_alt(self):
        result = build_image_part("http://x.com/a.png")
        assert result == {"type": PART_IMAGE, "url": "http://x.com/a.png"}

    def test_builds_image_part_with_alt(self):
        result = build_image_part("http://x.com/a.png", "a photo")
        assert result == {"type": PART_IMAGE, "url": "http://x.com/a.png", "alt": "a photo"}


class TestBuildFilePart:
    def test_builds_file_part_minimal(self):
        result = build_file_part("http://x.com/a.pdf")
        assert result == {"type": PART_FILE, "url": "http://x.com/a.pdf"}

    def test_builds_file_part_with_name(self):
        result = build_file_part("http://x.com/a.pdf", "report.pdf")
        assert result["name"] == "report.pdf"

    def test_builds_file_part_with_mime_type(self):
        result = build_file_part("http://x.com/a.pdf", mime_type="application/pdf")
        assert result["mimeType"] == "application/pdf"


class TestBuildErrorPart:
    def test_builds_error_part(self):
        result = build_error_part("something went wrong")
        assert result == {"type": PART_ERROR, "message": "something went wrong"}


# ============================================================================
# build_parts_from_message — assistant 消息转 parts
# ============================================================================

class TestBuildPartsFromMessage:
    def test_content_only_creates_text_part(self):
        msg = {"content": "hello world"}
        parts = build_parts_from_message(msg)
        assert len(parts) == 1
        assert parts[0] == {"type": PART_TEXT, "text": "hello world"}

    def test_desc_without_url_creates_text_part(self):
        msg = {"desc": "a beautiful sunset"}
        parts = build_parts_from_message(msg)
        assert len(parts) == 1
        assert parts[0] == {"type": PART_TEXT, "text": "a beautiful sunset"}

    def test_url_only_creates_image_part_without_alt(self):
        msg = {"url": "http://x.com/img.png"}
        parts = build_parts_from_message(msg)
        assert len(parts) == 1
        # alt 为空时不写入 key（build_image_part 的 if alt 判断）
        assert parts[0] == {"type": PART_IMAGE, "url": "http://x.com/img.png"}

    def test_url_with_desc_sets_alt(self):
        msg = {"url": "http://x.com/img.png", "desc": "sunset"}
        parts = build_parts_from_message(msg)
        assert len(parts) == 1
        assert parts[0] == {"type": PART_IMAGE, "url": "http://x.com/img.png", "alt": "sunset"}

    def test_content_and_url_creates_both_parts(self):
        msg = {"content": "here is an image", "url": "http://x.com/img.png"}
        parts = build_parts_from_message(msg)
        assert len(parts) == 2
        assert parts[0] == {"type": PART_TEXT, "text": "here is an image"}
        assert parts[1]["type"] == PART_IMAGE

    def test_empty_message_creates_fallback_text_part(self):
        msg = {}
        parts = build_parts_from_message(msg)
        assert len(parts) == 1
        assert parts[0] == {"type": PART_TEXT, "text": ""}


# ============================================================================
# extract_text_from_parts
# ============================================================================

class TestExtractTextFromParts:
    def test_extracts_single_text(self):
        parts = [{"type": PART_TEXT, "text": "hello"}]
        assert extract_text_from_parts(parts) == "hello"

    def test_joins_multiple_texts(self):
        parts = [
            {"type": PART_TEXT, "text": "line1"},
            {"type": PART_IMAGE, "url": "http://x.com/a.png"},
            {"type": PART_TEXT, "text": "line2"},
        ]
        assert extract_text_from_parts(parts) == "line1\nline2"

    def test_skips_empty_texts(self):
        parts = [
            {"type": PART_TEXT, "text": ""},
            {"type": PART_TEXT, "text": "valid"},
            {"type": PART_TEXT, "text": None},
        ]
        assert extract_text_from_parts(parts) == "valid"

    def test_no_text_parts_returns_empty(self):
        parts = [{"type": PART_IMAGE, "url": "http://x.com/a.png"}]
        assert extract_text_from_parts(parts) == ""


# ============================================================================
# ensure_message_parts
# ============================================================================

class TestEnsureMessageParts:
    def test_already_has_parts_returns_unchanged(self):
        msg = {"content": "hello", "parts": [{"type": PART_TEXT, "text": "hello"}]}
        result = ensure_message_parts(msg)
        assert result == msg

    def test_generates_parts_from_content(self):
        msg = {"content": "hello"}
        result = ensure_message_parts(msg)
        assert "parts" in result
        assert result["parts"] == [{"type": PART_TEXT, "text": "hello"}]
        assert result["content"] == "hello"

    def test_generates_content_when_missing(self):
        msg = {"desc": "sunset", "url": "http://x.com/img.png"}
        result = ensure_message_parts(msg)
        assert "content" in result
        assert "parts" in result

    def test_parts_field_unchanged_when_present(self):
        # ensure_message_parts 遇到已有 parts 时直接返回原消息（不修改）
        msg = {"parts": [{"type": PART_TEXT, "text": "kept"}]}
        result = ensure_message_parts(msg)
        assert result is msg  # 原样返回
        assert result["parts"] == [{"type": PART_TEXT, "text": "kept"}]


# ============================================================================
# _FileResult
# ============================================================================

class TestFileResult:
    def test_image_kind(self):
        fr = _FileResult("image", "data:image/png;base64,abc")
        assert fr.kind == "image"
        assert fr.data == "data:image/png;base64,abc"

    def test_text_kind(self):
        fr = _FileResult("text", "hello file content")
        assert fr.kind == "text"
        assert fr.data == "hello file content"

    def test_unsupported_kind(self):
        fr = _FileResult("unsupported", "")
        assert fr.kind == "unsupported"

    def test_slots_prevents_extra_attrs(self):
        fr = _FileResult("image", "data")
        with pytest.raises(AttributeError):
            fr.extra = "no"


# ============================================================================
# _classify_file — 根据 URL/Content-Type 分类
# ============================================================================

class TestClassifyFile:
    def test_png_extension(self):
        assert _classify_file("http://x.com/a.png", "") == "image"

    def test_jpg_extension(self):
        assert _classify_file("http://x.com/a.jpg", "") == "image"
        assert _classify_file("http://x.com/a.jpeg", "") == "image"

    def test_gif_extension(self):
        assert _classify_file("http://x.com/a.gif", "") == "image"

    def test_webp_extension(self):
        assert _classify_file("http://x.com/a.webp", "") == "image"

    def test_txt_extension(self):
        assert _classify_file("http://x.com/a.txt", "") == "text"

    def test_md_extension(self):
        assert _classify_file("http://x.com/readme.md", "") == "text"

    def test_json_extension(self):
        assert _classify_file("http://x.com/data.json", "") == "text"

    def test_py_extension(self):
        assert _classify_file("http://x.com/script.py", "") == "text"

    def test_csv_extension(self):
        assert _classify_file("http://x.com/data.csv", "") == "text"

    def test_html_extension(self):
        assert _classify_file("http://x.com/page.html", "") == "text"

    def test_default_to_content_type_image(self):
        # .bin 不在已知扩展名中，但 Content-Type 是 image/png
        assert _classify_file("http://x.com/file.bin", "image/png") == "image"

    def test_default_to_content_type_text(self):
        assert _classify_file("http://x.com/file.bin", "text/plain") == "text"

    def test_default_to_content_type_json(self):
        assert _classify_file("http://x.com/file.bin", "application/json") == "text"

    def test_unknown_returns_unsupported(self):
        assert _classify_file("http://x.com/file.xyz", "application/octet-stream") == "unsupported"

    def test_case_insensitive_extension(self):
        assert _classify_file("http://x.com/a.PNG", "") == "image"
        assert _classify_file("http://x.com/a.TXT", "") == "text"

    def test_extension_with_query_params(self):
        assert _classify_file("http://x.com/image.png?size=large", "") == "image"

    def test_pdf_extension_is_document(self):
        assert _classify_file("http://x.com/a.pdf", "") == "document"

    def test_pptx_extension_is_document(self):
        assert _classify_file("http://x.com/slides.pptx", "") == "document"
        assert _classify_file("http://x.com/old.ppt", "") == "document"

    def test_docx_and_xlsx_are_document(self):
        assert _classify_file("http://x.com/a.docx", "") == "document"
        assert _classify_file("http://x.com/a.xlsx", "") == "document"
        assert _classify_file("http://x.com/file.bin", "application/vnd.openxmlformats-officedocument.wordprocessingml.document") == "document"
        assert _classify_file("http://x.com/file.bin", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet") == "document"

    def test_webp_is_image(self):
        assert _classify_file("http://x.com/a.webp", "") == "image"

    def test_svg_is_not_supported(self):
        # 多模态模型不认 svg，落到不支持兜底
        assert _classify_file("http://x.com/a.svg", "") == "unsupported"

    def test_default_to_content_type_pdf(self):
        assert _classify_file("http://x.com/file.bin", "application/pdf") == "document"


# ============================================================================
# extract_file_urls_from_content
# ============================================================================

class TestExtractFileUrlsFromContent:
    def test_extracts_single_url(self):
        content = "描述这张图\n[FILE_URL:http://x.com/a.png]"
        urls = extract_file_urls_from_content(content)
        assert urls == ["http://x.com/a.png"]

    def test_extracts_multiple_urls(self):
        content = "[FILE_URL:http://x.com/a.png]\n[FILE_URL:http://x.com/b.jpg]"
        urls = extract_file_urls_from_content(content)
        assert urls == ["http://x.com/a.png", "http://x.com/b.jpg"]

    def test_no_urls_returns_empty(self):
        assert extract_file_urls_from_content("plain text") == []

    def test_empty_content(self):
        assert extract_file_urls_from_content("") == []
        assert extract_file_urls_from_content(None) == []

    def test_url_with_special_chars(self):
        content = "[FILE_URL:http://x.com/file%20name.txt]"
        urls = extract_file_urls_from_content(content)
        assert urls == ["http://x.com/file%20name.txt"]

    def test_non_http_url_ignored(self):
        content = "[FILE_URL:ftp://x.com/a.png]"
        urls = extract_file_urls_from_content(content)
        assert urls == []


# ============================================================================
# strip_file_url_markers
# ============================================================================

class TestStripFileUrlMarkers:
    def test_strips_single_marker(self):
        content = "描述图片\n[FILE_URL:http://x.com/a.png]"
        assert strip_file_url_markers(content) == "描述图片"

    def test_strips_multiple_markers(self):
        content = "图1\n[FILE_URL:http://x.com/a.png]\n图2\n[FILE_URL:http://x.com/b.jpg]"
        assert strip_file_url_markers(content) == "图1\n\n图2"

    def test_no_markers_returns_unchanged(self):
        content = "plain text"
        assert strip_file_url_markers(content) == "plain text"

    def test_empty_content(self):
        assert strip_file_url_markers("") == ""
        assert strip_file_url_markers(None) == ""

    def test_only_marker_returns_empty(self):
        content = "[FILE_URL:http://x.com/a.png]"
        assert strip_file_url_markers(content) == ""


# ============================================================================
# convert_user_message_for_multimodal — 多模态用户消息转换
# ============================================================================

class TestConvertUserMessageForMultimodal:
    def test_no_file_urls_returns_unchanged(self):
        msg = {"role": "user", "content": "hello"}
        result = convert_user_message_for_multimodal(msg)
        assert result == msg

    def test_array_content_returns_unchanged(self):
        msg = {"role": "user", "content": [{"type": "text", "text": "hello"}]}
        result = convert_user_message_for_multimodal(msg)
        assert result == msg

    @patch("service.message_normalizer.process_file_for_multimodal")
    def test_image_file_converts_to_image_url_block(self, mock_process):
        mock_process.return_value = _FileResult("image", "data:image/png;base64,abc123")
        msg = {"role": "user", "content": "描述这张图\n[FILE_URL:http://x.com/a.png]"}
        result = convert_user_message_for_multimodal(msg)

        assert result["role"] == "user"
        assert isinstance(result["content"], list)
        assert len(result["content"]) == 2
        # 第一个是文本块
        assert result["content"][0] == {"type": "text", "text": "描述这张图"}
        # 第二个是图片块
        assert result["content"][1] == {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64,abc123"},
        }

    @patch("service.message_normalizer.process_file_for_multimodal")
    def test_text_file_converts_to_text_block(self, mock_process):
        mock_process.return_value = _FileResult("text", "file content here")
        msg = {"role": "user", "content": "分析这个文件\n[FILE_URL:http://x.com/doc.txt]"}
        result = convert_user_message_for_multimodal(msg)

        assert isinstance(result["content"], list)
        assert len(result["content"]) == 2
        assert result["content"][0] == {"type": "text", "text": "分析这个文件"}
        # 文本块包含文件名和文件内容
        assert result["content"][1]["type"] == "text"
        assert "doc.txt" in result["content"][1]["text"]
        assert "file content here" in result["content"][1]["text"]

    @patch("service.message_normalizer.process_file_for_multimodal")
    def test_unsupported_file_keeps_reference(self, mock_process):
        mock_process.return_value = None
        msg = {"role": "user", "content": "看看这个文件\n[FILE_URL:http://x.com/unknown.xyz]"}
        result = convert_user_message_for_multimodal(msg)

        assert isinstance(result["content"], list)
        assert len(result["content"]) == 2
        # 第二个块保留了文件名和链接
        assert "unknown.xyz" in result["content"][1]["text"]
        assert "http://x.com/unknown.xyz" in result["content"][1]["text"]
        assert "[附件:" in result["content"][1]["text"]

    @patch("service.message_normalizer.process_file_for_multimodal")
    def test_multiple_files_mixed_types(self, mock_process):
        def side_effect(url, **kwargs):
            if "a.png" in url:
                return _FileResult("image", "data:image/png;base64,img")
            if "doc.txt" in url:
                return _FileResult("text", "file content")
            return None
        mock_process.side_effect = side_effect

        msg = {
            "role": "user",
            "content": "分析\n[FILE_URL:http://x.com/a.png]\n[FILE_URL:http://x.com/doc.txt]\n[FILE_URL:http://x.com/unknown.xyz]",
        }
        result = convert_user_message_for_multimodal(msg)

        assert isinstance(result["content"], list)
        assert len(result["content"]) == 4  # text + image + text + text(reference)
        assert result["content"][1]["type"] == "image_url"
        assert "doc.txt" in result["content"][2]["text"]
        assert "unknown.xyz" in result["content"][3]["text"]

    def test_only_file_no_text(self):
        msg = {"role": "user", "content": "[FILE_URL:http://x.com/doc.txt]"}
        with patch("service.message_normalizer.process_file_for_multimodal") as mock:
            mock.return_value = _FileResult("text", "content")
            result = convert_user_message_for_multimodal(msg)
            # 没有纯文本，只有一个文件文本块
            assert len(result["content"]) == 1
            assert result["content"][0]["type"] == "text"

    @patch("service.message_normalizer.process_file_for_multimodal")
    def test_all_files_fail_falls_back_to_original(self, mock_process):
        mock_process.return_value = None
        msg = {"role": "user", "content": "描述\n[FILE_URL:http://x.com/bad.png]"}
        result = convert_user_message_for_multimodal(msg)
        # 文本 + 一个带附件的文本块（非空）
        assert isinstance(result["content"], list)
        assert len(result["content"]) == 2  # clean text + reference block


# ============================================================================
# convert_dialog_for_multimodal — 对话数组转换
# ============================================================================

class TestConvertDialogForMultimodal:
    def test_converts_user_messages_only(self):
        dialogvo = [
            {"role": "system", "content": "you are helpful"},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "[FILE_URL:http://x.com/a.png]"},
        ]

        with patch("service.message_normalizer.convert_user_message_for_multimodal") as mock_convert:
            mock_convert.side_effect = lambda msg, **kw: (
                {"role": msg["role"], "content": [{"type": "text", "text": "converted"}]}
                if msg["role"] == "user"
                else msg
            )
            result = convert_dialog_for_multimodal(dialogvo)

        # 系统消息和 assistant 消息保持不变
        assert result[0] == {"role": "system", "content": "you are helpful"}
        assert result[2] == {"role": "assistant", "content": "hi"}
        # 用户消息被转换
        assert isinstance(result[1]["content"], list)
        assert isinstance(result[3]["content"], list)

    def test_empty_dialog(self):
        assert convert_dialog_for_multimodal([]) == []

    def test_no_user_messages(self):
        dialogvo = [
            {"role": "system", "content": "sys"},
            {"role": "assistant", "content": "assistant"},
        ]
        result = convert_dialog_for_multimodal(dialogvo)
        assert result == dialogvo


# ============================================================================
# get_model_type_from_cache / is_multimodal_model
# ============================================================================

class TestGetModelTypeFromCache:
    def test_returns_3_for_multimodal_model(self):
        with patch("conf.runtime.runtime_state") as mock_rs:
            mock_rs.model_cache = {
                "models": [
                    {"id": "gpt-5.5", "model_type": 3},
                    {"id": "gpt-4o", "model_type": 1},
                ]
            }
            assert get_model_type_from_cache("gpt-5.5") == 3

    def test_returns_1_for_text_model(self):
        with patch("conf.runtime.runtime_state") as mock_rs:
            mock_rs.model_cache = {
                "models": [
                    {"id": "gpt-5.5", "model_type": 3},
                    {"id": "deepseek-v4", "model_type": 1},
                ]
            }
            assert get_model_type_from_cache("deepseek-v4") == 1

    def test_unknown_model_returns_1(self):
        with patch("conf.runtime.runtime_state") as mock_rs:
            mock_rs.model_cache = {"models": []}
            assert get_model_type_from_cache("unknown-model") == 1

    def test_empty_cache_returns_1(self):
        with patch("conf.runtime.runtime_state") as mock_rs:
            mock_rs.model_cache = {}
            assert get_model_type_from_cache("gpt-5.5") == 1

    def test_cache_exception_returns_1(self):
        with patch("conf.runtime.runtime_state") as mock_rs:
            mock_rs.model_cache = None
            assert get_model_type_from_cache("gpt-5.5") == 1

    def test_case_insensitive_match(self):
        with patch("conf.runtime.runtime_state") as mock_rs:
            mock_rs.model_cache = {
                "models": [{"id": "GPT-5.5", "model_type": 3}]
            }
            assert get_model_type_from_cache("gpt-5.5") == 3


class TestIsMultimodalModel:
    def test_multimodal_model_returns_true(self):
        with patch("service.message_normalizer.get_model_type_from_cache", return_value=3):
            assert is_multimodal_model("gpt-5.5") is True

    def test_text_model_returns_false(self):
        with patch("service.message_normalizer.get_model_type_from_cache", return_value=1):
            assert is_multimodal_model("deepseek-v4") is False

    def test_image_model_returns_false(self):
        with patch("service.message_normalizer.get_model_type_from_cache", return_value=2):
            assert is_multimodal_model("dall-e-3") is False


# ============================================================================
# process_file_for_multimodal — 本机附件直读
# ============================================================================

class TestProcessFileForMultimodal:
    """本服务自己的 /download/<文件名> 直接读 upload_dir，不回源下载；其余情况回退 HTTP。"""

    API_HOST = "https://api.chat-h.cc"

    @staticmethod
    def _write_upload(test_settings, filename, content):
        os.makedirs(test_settings.upload_dir, exist_ok=True)
        with open(os.path.join(test_settings.upload_dir, filename), "wb") as fh:
            fh.write(content)

    @staticmethod
    def _http_response(content=b"remote"):
        return MagicMock(status_code=200, content=content, headers={"Content-Type": "text/plain"})

    def _run(self, url, http_response=None):
        """在 api.chat-h.cc 的请求上下文里处理附件，返回 (结果, requests.get mock)。"""
        flask_app = Flask(__name__)
        with flask_app.test_request_context("/never_guess_my_usage/split", base_url=self.API_HOST), \
             patch("service.message_normalizer.requests.get", return_value=http_response) as mock_get:
            result = process_file_for_multimodal(url)
        return result, mock_get

    def test_local_text_file_skips_http(self, test_settings):
        self._write_upload(test_settings, "1700000000.1-note.txt", "本地内容".encode("utf-8"))

        result, mock_get = self._run(f"{self.API_HOST}/download/1700000000.1-note.txt")

        mock_get.assert_not_called()
        assert result.kind == "text"
        assert result.data == "本地内容"

    def test_local_image_returns_data_url(self, test_settings):
        self._write_upload(test_settings, "1700000000.2-pic.png", b"\x89PNG\r\n\x1a\n")

        result, mock_get = self._run(f"{self.API_HOST}/download/1700000000.2-pic.png")

        mock_get.assert_not_called()
        assert result.kind == "image"
        assert result.data.startswith("data:image/png;base64,")

    def test_percent_encoded_filename_is_decoded(self, test_settings):
        self._write_upload(test_settings, "1700000000.3-中文.txt", "编码".encode("utf-8"))

        result, mock_get = self._run(f"{self.API_HOST}/download/1700000000.3-%E4%B8%AD%E6%96%87.txt")

        mock_get.assert_not_called()
        assert result.data == "编码"

    def test_foreign_host_falls_back_to_http(self, test_settings):
        self._write_upload(test_settings, "1700000000.1-note.txt", "本地内容".encode("utf-8"))

        result, mock_get = self._run("https://evil.example.com/download/1700000000.1-note.txt", self._http_response())

        mock_get.assert_called_once()
        assert result.data == "remote"

    def test_path_traversal_falls_back_to_http(self, test_settings):
        result, mock_get = self._run(f"{self.API_HOST}/download/../conf.ini", self._http_response())

        mock_get.assert_called_once()
        assert result.data == "remote"

    def test_missing_local_file_falls_back_to_http(self, test_settings):
        result, mock_get = self._run(f"{self.API_HOST}/download/1700000000.9-absent.txt", self._http_response())

        mock_get.assert_called_once()
        assert result.data == "remote"

    def test_non_download_path_falls_back_to_http(self, test_settings):
        result, mock_get = self._run(f"{self.API_HOST}/assets/1700000000.1-note.txt", self._http_response())

        mock_get.assert_called_once()
        assert result.data == "remote"


# ============================================================================
# Claude 消息格式转换测试
# ============================================================================

class TestConvertUserMessageForClaude:
    """Claude 格式的用户消息转换测试。"""

    def test_no_file_urls_returns_unchanged(self):
        from service.message_normalizer import convert_user_message_for_claude

        msg = {"role": "user", "content": "hello"}
        result = convert_user_message_for_claude(msg)
        assert result == msg

    def test_array_content_returns_unchanged_for_unknown_types(self):
        from service.message_normalizer import convert_user_message_for_claude

        msg = {"role": "user", "content": [{"type": "text", "text": "hello"}]}
        result = convert_user_message_for_claude(msg)
        # 纯文本数组会被原样转换
        assert result["role"] == "user"
        assert isinstance(result["content"], list)

    @patch("service.message_normalizer.process_file_for_multimodal")
    def test_image_file_converts_to_claude_image_block(self, mock_process):
        from service.message_normalizer import _FileResult, convert_user_message_for_claude

        mock_process.return_value = _FileResult("image", "data:image/png;base64,abc123")
        msg = {"role": "user", "content": "描述这张图\n[FILE_URL:http://x.com/a.png]"}
        result = convert_user_message_for_claude(msg)

        assert result["role"] == "user"
        assert isinstance(result["content"], list)
        assert len(result["content"]) == 2
        assert result["content"][0] == {"type": "text", "text": "描述这张图"}
        # Claude 格式：image block 使用 source 嵌套结构
        assert result["content"][1]["type"] == "image"
        assert result["content"][1]["source"]["type"] == "base64"
        assert result["content"][1]["source"]["media_type"] == "image/png"
        assert result["content"][1]["source"]["data"] == "abc123"

    @patch("service.message_normalizer.process_file_for_multimodal")
    def test_text_file_converts_to_text_block(self, mock_process):
        from service.message_normalizer import _FileResult, convert_user_message_for_claude

        mock_process.return_value = _FileResult("text", "file content here")
        msg = {"role": "user", "content": "分析这个文件\n[FILE_URL:http://x.com/doc.txt]"}
        result = convert_user_message_for_claude(msg)

        assert isinstance(result["content"], list)
        assert len(result["content"]) == 2
        assert result["content"][0] == {"type": "text", "text": "分析这个文件"}
        assert "doc.txt" in result["content"][1]["text"]
        assert "file content here" in result["content"][1]["text"]

    @patch("service.message_normalizer.process_file_for_multimodal")
    def test_unsupported_file_keeps_reference(self, mock_process):
        from service.message_normalizer import convert_user_message_for_claude

        mock_process.return_value = None
        msg = {"role": "user", "content": "看看这个文件\n[FILE_URL:http://x.com/unknown.xyz]"}
        result = convert_user_message_for_claude(msg)

        assert isinstance(result["content"], list)
        assert len(result["content"]) == 2
        assert "unknown.xyz" in result["content"][1]["text"]
        assert "[附件:" in result["content"][1]["text"]

    @patch("service.message_normalizer.process_file_for_multimodal")
    def test_unsupported_image_type_generates_text_reference(self, mock_process):
        """Claude 不支持的图片格式（如 bmp/tiff）会转为文本引用。"""
        from service.message_normalizer import _FileResult, convert_user_message_for_claude

        mock_process.return_value = _FileResult("image", "data:image/bmp;base64,xyz")
        msg = {"role": "user", "content": "看图\n[FILE_URL:http://x.com/a.bmp]"}
        result = convert_user_message_for_claude(msg)

        assert isinstance(result["content"], list)
        # 格式不受支持，第二个块应为文本引用而非 image 块
        assert result["content"][1]["type"] == "text"
        assert "不受 Claude 支持" in result["content"][1]["text"]

    def test_already_array_content_with_image_url_gets_converted(self):
        from service.message_normalizer import convert_user_message_for_claude

        msg = {
            "role": "user",
            "content": [
                {"type": "text", "text": "描述"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,abc123"}},
            ],
        }
        result = convert_user_message_for_claude(msg)
        assert result["content"][1]["type"] == "image"
        assert result["content"][1]["source"]["type"] == "base64"
        assert result["content"][1]["source"]["media_type"] == "image/png"
        assert result["content"][1]["source"]["data"] == "abc123"


class TestConvertDialogForClaude:
    """Claude 对话数组转换测试。"""

    def test_converts_user_messages_only(self):
        from service.message_normalizer import convert_dialog_for_claude

        dialogvo = [
            {"role": "system", "content": "you are helpful"},
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ]

        with patch("service.message_normalizer.convert_user_message_for_claude") as mock_convert:
            mock_convert.side_effect = lambda msg, **kw: (
                {"role": msg["role"], "content": [{"type": "text", "text": "converted"}]}
                if msg["role"] == "user"
                else msg
            )
            result = convert_dialog_for_claude(dialogvo)

        assert result[0] == {"role": "system", "content": "you are helpful"}
        assert result[2] == {"role": "assistant", "content": "hi"}
        assert isinstance(result[1]["content"], list)

    def test_empty_dialog(self):
        from service.message_normalizer import convert_dialog_for_claude

        assert convert_dialog_for_claude([]) == []


class TestExtractSystemFromDialog:
    """system 消息提取测试。"""

    def test_single_system_message(self):
        from service.message_normalizer import extract_system_from_dialog

        dialogvo = [
            {"role": "system", "content": "you are helpful"},
            {"role": "user", "content": "hello"},
        ]
        cleaned, system_prompt = extract_system_from_dialog(dialogvo)

        assert system_prompt == "you are helpful"
        assert len(cleaned) == 1
        assert cleaned[0]["role"] == "user"

    def test_multiple_system_messages_concatenated(self):
        from service.message_normalizer import extract_system_from_dialog

        dialogvo = [
            {"role": "system", "content": "rule 1"},
            {"role": "system", "content": "rule 2"},
            {"role": "user", "content": "hello"},
        ]
        cleaned, system_prompt = extract_system_from_dialog(dialogvo)

        assert system_prompt == "rule 1\n\nrule 2"
        assert len(cleaned) == 1

    def test_no_system_message(self):
        from service.message_normalizer import extract_system_from_dialog

        dialogvo = [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
        ]
        cleaned, system_prompt = extract_system_from_dialog(dialogvo)

        assert system_prompt is None
        assert len(cleaned) == 2

    def test_empty_system_content(self):
        from service.message_normalizer import extract_system_from_dialog

        dialogvo = [
            {"role": "system", "content": ""},
            {"role": "user", "content": "hello"},
        ]
        cleaned, system_prompt = extract_system_from_dialog(dialogvo)

        assert system_prompt is None
        assert len(cleaned) == 1



# ============================================================================
# 文档附件：PDF / PPTX 提取文本，扫描版 PDF 转页面图片
# ============================================================================

# 1x1 最小 JPEG（用于构造扫描版 PDF 的页面图片 XObject）
_TINY_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQEASABIAAD/2wBDAP//////////////////////////////////////////////////////////////////////////////////////2wBDAf//////////////////////////////////////////////////////////////////////////////////////wAARCAABAAEDASIAAhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAX/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oADAMBAAIQAxAAAAF//8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABBQJ//8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAgBAwEBPwF//8QAFBEBAAAAAAAAAAAAAAAAAAAAAP/aAAgBAgEBPwF//8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQAGPwJ//8QAFBABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQABPyF//9oADAMBAAIAAwAAABD/xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oACAEDAQE/EB//xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oACAECAQE/EB//xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oACAEBAAE/EB//2Q=="
)


def _build_minimal_pdf(objects):
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_pos = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
    return bytes(out)


def _text_pdf(text="Hello PDF"):
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    return _build_minimal_pdf([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
    ])


def _scanned_pdf(jpeg=_TINY_JPEG):
    return _build_minimal_pdf([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Resources << /XObject << /Im1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /XObject /Subtype /Image /Width 1 /Height 1 /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length "
        + str(len(jpeg)).encode() + b" >>\nstream\n" + jpeg + b"\nendstream",
        b"<< /Length 0 >>\nstream\n\nendstream",
    ])


def _pptx_bytes(slides):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for index, text in enumerate(slides, start=1):
            xml = (
                '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r>"
                f"<a:t>{text}</a:t>"
                "</a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
            )
            archive.writestr(f"ppt/slides/slide{index}.xml", xml)
    return buf.getvalue()


class TestDocumentAttachmentExtraction:
    def _process(self, url, data, content_type="application/pdf"):
        with patch("service.message_normalizer._read_local_upload", return_value=(data, content_type)):
            return process_file_for_multimodal(url)

    def test_pdf_with_text_layer_returns_text(self):
        result = self._process("https://api.chat-h.cc/download/meeting.pdf", _text_pdf("Meeting minutes body"))

        assert result.kind == "text"
        assert "Meeting minutes body" in result.data

    def test_scanned_pdf_returns_page_images(self):
        result = self._process("https://api.chat-h.cc/download/scan.pdf", _scanned_pdf())

        assert result.kind == "images"
        assert len(result.data) == 1
        assert result.data[0].startswith("data:image/jpeg;base64,")

    def test_scanned_pdf_text_extraction_is_empty(self):
        assert _extract_pdf_text(_scanned_pdf()) == ""

    def test_scanned_pdf_page_images_extracted(self):
        images = _extract_pdf_page_images(_scanned_pdf())
        assert len(images) == 1
        assert images[0].startswith("data:image/jpeg;base64,")

    def test_pptx_text_is_extracted(self):
        data = _pptx_bytes(["第一页标题", "第二页内容"])
        result = self._process(
            "https://api.chat-h.cc/download/deck.pptx",
            data,
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        )

        assert result.kind == "text"
        assert "第一页标题" in result.data
        assert "第二页内容" in result.data

    def test_empty_pptx_returns_none(self):
        result = self._process("https://api.chat-h.cc/download/empty.pptx", _pptx_bytes([]))
        assert result is None

    def test_old_ppt_returns_none(self):
        result = self._process("https://api.chat-h.cc/download/old.ppt", b"legacy binary")
        assert result is None

    def test_text_file_is_truncated(self):
        payload = ("a" * (MAX_ATTACHMENT_TEXT_CHARS + 50)).encode("utf-8")
        result = self._process("https://api.chat-h.cc/download/big.txt", payload, "text/plain")

        assert result.kind == "text"
        assert "内容过长已截断" in result.data
        assert len(result.data) < MAX_ATTACHMENT_TEXT_CHARS + 200

    def test_truncate_inline_text_short_text_unchanged(self):
        assert _truncate_inline_text("short") == "short"


class TestDocumentAttachmentConverters:
    def test_multimodal_expands_scanned_pdf_to_image_blocks(self):
        payload = _FileResult("images", ["data:image/jpeg;base64,AAA", "data:image/jpeg;base64,BBB"])
        with patch("service.message_normalizer.process_file_for_multimodal", return_value=payload):
            result = convert_user_message_for_multimodal(
                {"role": "user", "content": "看看这份扫描件\n[FILE_URL:https://api.chat-h.cc/download/scan.pdf]"}
            )

        blocks = result["content"]
        assert blocks[0] == {"type": "text", "text": "看看这份扫描件"}
        assert blocks[1]["type"] == "text"
        assert "扫描件" in blocks[1]["text"]
        assert blocks[2] == {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAA"}}
        assert blocks[3] == {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,BBB"}}

    def test_multimodal_inlines_pdf_text(self):
        with patch("service.message_normalizer.process_file_for_multimodal", return_value=_FileResult("text", "PDF 正文")):
            result = convert_user_message_for_multimodal(
                {"role": "user", "content": "总结\n[FILE_URL:https://api.chat-h.cc/download/meeting.pdf]"}
            )

        blocks = result["content"]
        assert any(block.get("type") == "text" and "PDF 正文" in block.get("text", "") for block in blocks)

    def test_claude_expands_scanned_pdf_to_image_blocks(self):
        payload = _FileResult("images", ["data:image/jpeg;base64,AAA", "data:image/png;base64,BBB"])
        with patch("service.message_normalizer.process_file_for_multimodal", return_value=payload):
            result = convert_user_message_for_claude(
                {"role": "user", "content": "看看\n[FILE_URL:https://api.chat-h.cc/download/scan.pdf]"}
            )

        blocks = result["content"]
        assert blocks[1]["type"] == "text"
        assert "扫描件" in blocks[1]["text"]
        assert blocks[2]["type"] == "image"
        assert blocks[2]["source"]["media_type"] == "image/jpeg"
        assert blocks[3]["type"] == "image"
        assert blocks[3]["source"]["media_type"] == "image/png"

    def test_text_model_inlines_document_text(self):
        with patch("service.message_normalizer.process_file_for_multimodal", return_value=_FileResult("text", "会议纪要内容")):
            result = convert_user_message_for_text_model(
                {"role": "user", "content": "总结\n[FILE_URL:https://api.chat-h.cc/download/meeting.pdf]"}
            )

        assert result["role"] == "user"
        assert isinstance(result["content"], str)
        assert "会议纪要内容" in result["content"]
        assert "[FILE_URL:" not in result["content"]

    def test_text_model_keeps_link_for_image(self):
        with patch("service.message_normalizer.process_file_for_multimodal", return_value=_FileResult("image", "data:image/png;base64,AAA")):
            result = convert_user_message_for_text_model(
                {"role": "user", "content": "看看\n[FILE_URL:https://api.chat-h.cc/download/a.png]"}
            )

        assert "https://api.chat-h.cc/download/a.png" in result["content"]
        assert "不支持图片输入" in result["content"]

    def test_convert_dialog_for_model_routes_text_models(self):
        from service import chat_service

        dialog = [{"role": "user", "content": "总结\n[FILE_URL:https://api.chat-h.cc/download/meeting.pdf]"}]
        with patch.object(chat_service, "is_claude_model", return_value=False), \
             patch.object(chat_service, "is_gemini_model", return_value=False), \
             patch.object(chat_service, "is_multimodal_model", return_value=False), \
             patch("service.message_normalizer.process_file_for_multimodal", return_value=_FileResult("text", "PDF 正文")):
            result = chat_service.convert_dialog_for_model(dialog, "deepseek-v4-flash-0731")

        assert "PDF 正文" in result[0]["content"]
        assert "[FILE_URL:" not in result[0]["content"]

    def test_convert_dialog_for_model_multimodal_inlines_document(self):
        from service import chat_service

        dialog = [{"role": "user", "content": "总结\n[FILE_URL:https://api.chat-h.cc/download/meeting.pdf]"}]
        with patch.object(chat_service, "is_claude_model", return_value=False), \
             patch.object(chat_service, "is_gemini_model", return_value=False), \
             patch.object(chat_service, "is_multimodal_model", return_value=True), \
             patch("service.message_normalizer.process_file_for_multimodal", return_value=_FileResult("text", "PDF 正文")):
            result = chat_service.convert_dialog_for_model(dialog, "gpt-6.1-sol")

        blocks = result[0]["content"]
        assert isinstance(blocks, list)
        assert any(block.get("type") == "text" and "PDF 正文" in block.get("text", "") for block in blocks)

    def test_convert_dialog_for_text_models_keeps_non_user_messages(self):
        dialog = [
            {"role": "system", "content": "sys"},
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "plain text"},
        ]
        result = convert_dialog_for_text_models(dialog)
        assert result == dialog



def _docx_bytes(paragraphs):
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("word/document.xml", xml)
    return buf.getvalue()


def _xlsx_bytes(rows, sheet_title="Sheet1"):
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_title
    for row in rows:
        sheet.append(row)
    buf = io.BytesIO()
    workbook.save(buf)
    workbook.close()
    return buf.getvalue()


class TestOfficeDocumentAttachments:
    def _process(self, url, data, content_type="application/octet-stream"):
        with patch("service.message_normalizer._read_local_upload", return_value=(data, content_type)):
            return process_file_for_multimodal(url)

    def test_docx_text_is_extracted(self):
        data = _docx_bytes(["会议纪要标题", "第一项议题内容"])
        result = self._process("https://api.chat-h.cc/download/meeting.docx", data)

        assert result.kind == "text"
        assert "会议纪要标题" in result.data
        assert "第一项议题内容" in result.data

    def test_empty_docx_returns_none(self):
        result = self._process("https://api.chat-h.cc/download/empty.docx", _docx_bytes([]))
        assert result is None

    def test_xlsx_cells_are_extracted(self):
        data = _xlsx_bytes([["姓名", "金额"], ["张三", 1200], ["李四", 3400]], sheet_title="预算")
        result = self._process("https://api.chat-h.cc/download/budget.xlsx", data)

        assert result.kind == "text"
        assert "预算" in result.data
        assert "张三" in result.data
        assert "3400" in result.data

    def test_xlsx_in_text_model_turn(self):
        from service.message_normalizer import convert_user_message_for_text_model

        data = _xlsx_bytes([["项目", "数量"], ["A", 3]])
        with patch("service.message_normalizer.process_file_for_multimodal", return_value=_FileResult("text", "项目\t数量\nA\t3")):
            result = convert_user_message_for_text_model(
                {"role": "user", "content": "汇总\n[FILE_URL:https://api.chat-h.cc/download/a.xlsx]"}
            )
        assert "项目\t数量" in result["content"]
