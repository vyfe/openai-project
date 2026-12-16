"""附件上传类型白名单测试。

锁定三处不变量（任一被破坏即报错）：
1. 后端 `runtime.ALLOWED_UPLOAD_EXTENSIONS` 里的类型都必须有解析分支（图片/文本/文档）；
2. 前端 `InputArea.vue` 的 `UPLOAD_ACCEPT` 与后端白名单完全一致（防止只放开前端或只放开后端）；
3. `/download` 的扩展名校验对放开后的类型放行、对危险/不支持类型拒绝。
"""

import re
from pathlib import Path

from conf.runtime import ALLOWED_UPLOAD_EXTENSIONS, runtime_state
from routes.public_routes import allowed_file
from service.message_normalizer import (
    DOCUMENT_EXTENSIONS,
    IMAGE_EXTENSIONS,
    TEXT_FILE_EXTENSIONS,
)

REPO_ROOT = Path(__file__).resolve().parents[5]
INPUT_AREA_VUE = REPO_ROOT / "cyf" / "project" / "fe" / "src" / "components" / "chat" / "InputArea.vue"


def _frontend_accept_extensions() -> set:
    content = INPUT_AREA_VUE.read_text(encoding="utf-8")
    match = re.search(r"const UPLOAD_ACCEPT = \[(.*?)\]\.join\(','\)", content, re.S)
    assert match, "未在 InputArea.vue 中找到 UPLOAD_ACCEPT"
    return {ext.lstrip(".") for ext in re.findall(r"'([^']+)'", match.group(1))}


class TestAllowedUploadExtensions:
    def test_whitelist_is_lowercase_without_dots(self):
        assert all(ext == ext.lower() and not ext.startswith(".") for ext in ALLOWED_UPLOAD_EXTENSIONS)

    def test_every_allowed_extension_has_parser(self):
        handled = {
            ext.lstrip(".")
            for ext in (IMAGE_EXTENSIONS | TEXT_FILE_EXTENSIONS | DOCUMENT_EXTENSIONS)
        }
        assert ALLOWED_UPLOAD_EXTENSIONS <= handled, ALLOWED_UPLOAD_EXTENSIONS - handled

    def test_expanded_types_allowed(self):
        for ext in (
            "png", "jpg", "jpeg", "gif", "webp",
            "pdf", "pptx", "ppt", "docx", "xlsx",
            "txt", "md", "markdown", "json", "csv", "tsv", "xml", "yaml", "yml",
            "py", "js", "ts", "html", "css", "sql", "sh",
        ):
            assert ext in ALLOWED_UPLOAD_EXTENSIONS, ext

    def test_frontend_accept_matches_backend_whitelist(self):
        assert _frontend_accept_extensions() == ALLOWED_UPLOAD_EXTENSIONS

    def test_allowed_file_accepts_expanded_types(self):
        for name in ("a.docx", "a.xlsx", "a.webp", "a.csv", "a.py", "a.json", "a.pptx", "a.pdf", "a.png"):
            assert allowed_file(name) is True, name

    def test_allowed_file_rejects_unsupported_types(self):
        for name in ("a.exe", "a.zip", "a.rar", "a.mp4", "a.doc", "a.xls", "a.svg", "a.bat", "a.html.exe"):
            assert allowed_file(name) is False, name

    def test_runtime_state_uses_whitelist(self):
        assert set(runtime_state.allowed_extensions) == set(ALLOWED_UPLOAD_EXTENSIONS)
