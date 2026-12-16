"""多模态消息归一化工具。

将 OpenAI/Claude/Gemini 各 provider 的响应统一为项目自有 MessagePart 协议。
同时为多模态模型（model_type=3）提供输入图片的 base64 编码转换。
"""

import base64
import io
import logging
import mimetypes
import os
import re
import time
import zipfile
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse
from xml.sax.saxutils import unescape

import requests

# MessagePart 类型常量
PART_TEXT = "text"
PART_IMAGE = "image"
PART_FILE = "file"
PART_TOOL_RESULT = "tool_result"
PART_ERROR = "error"

# 匹配文本中的 [FILE_URL:<url>] 标记
FILE_URL_MARKER_RE = re.compile(r"\[FILE_URL:(https?://[^\]]+)\]")

# 附件下载入口的 URL 路径前缀（与 Nginx `/download/` → upload_dir 的映射一致）
LOCAL_DOWNLOAD_PREFIX = "/download/"


def build_text_part(text: str) -> Dict[str, Any]:
    return {"type": PART_TEXT, "text": text}


def build_image_part(url: str, alt: Optional[str] = None) -> Dict[str, Any]:
    part: Dict[str, Any] = {"type": PART_IMAGE, "url": url}
    if alt:
        part["alt"] = alt
    return part


def build_file_part(url: str, name: Optional[str] = None, mime_type: Optional[str] = None) -> Dict[str, Any]:
    part: Dict[str, Any] = {"type": PART_FILE, "url": url}
    if name:
        part["name"] = name
    if mime_type:
        part["mimeType"] = mime_type
    return part


def build_error_part(message: str) -> Dict[str, Any]:
    return {"type": PART_ERROR, "message": message}


def build_parts_from_message(assistant_message: Dict[str, Any]) -> List[Dict[str, Any]]:
    """根据 assistant 消息构建 parts 数组。

    支持以下消息字段组合：
    - content (纯文本) → 生成 text part
    - desc (图片描述) → 优先作为 text，有 url 时作为 alt
    - url (图片/文件 URL) → 生成 image part 或 file part
    """
    parts: List[Dict[str, Any]] = []

    text_content = assistant_message.get("content")
    desc_content = assistant_message.get("desc")
    url = assistant_message.get("url")

    # 文本内容：优先用 content，其次用 desc
    if text_content:
        parts.append(build_text_part(text_content))
    elif desc_content and not url:
        # desc 存在但无 url 时，作为纯文本
        parts.append(build_text_part(desc_content))

    # 图片 URL
    if url:
        alt_text = desc_content or text_content or ""
        parts.append(build_image_part(url, alt=alt_text))

    # 兜底：完全没有内容时也保证至少有一个 text part
    if not parts:
        fallback = text_content or desc_content or ""
        parts.append(build_text_part(fallback))

    return parts


def extract_text_from_parts(parts: List[Dict[str, Any]]) -> str:
    """从 parts 中提取所有 text 部分的拼接文本（用于 content 兼容字段）。"""
    texts = [p["text"] for p in parts if p.get("type") == PART_TEXT and p.get("text")]
    return "\n".join(texts)


def ensure_message_parts(message: Dict[str, Any]) -> Dict[str, Any]:
    """确保消息包含 parts 字段，从 content/desc/url 自动生成 parts。

    如果消息已有 parts 则直接返回，否则根据旧字段构建兼容 parts。
    """
    if message.get("parts"):
        return message

    parts = build_parts_from_message(message)
    result = dict(message)
    result["parts"] = parts

    # 确保 content 字段存在（用于兼容旧前端/复制/搜索）
    if not result.get("content"):
        result["content"] = extract_text_from_parts(parts)

    return result


# =============================================================================
# 多模态模型输入处理（model_type=3）
# =============================================================================

# 已知的图片 MIME 类型 → image_url 块
IMAGE_CONTENT_TYPES = {
    "image/png", "image/jpeg", "image/jpg", "image/gif",
    "image/webp", "image/bmp", "image/tiff",
}

# 已知的图片文件扩展名（只放多模态模型普遍支持的格式；svg 模型不认，走不支持兜底）
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}

# 文本类文件扩展名 → 读取内容作为 text 块
TEXT_FILE_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".json", ".csv", ".tsv", ".xml", ".yaml", ".yml", ".ipynb",
    ".py", ".js", ".ts", ".jsx", ".tsx", ".html", ".htm", ".css", ".scss", ".less",
    ".log", ".sh", ".bash", ".zsh", ".cfg", ".ini", ".toml", ".conf", ".properties",
    ".java", ".c", ".cpp", ".h", ".hpp", ".go", ".rs", ".rb", ".php",
    ".sql", ".r", ".m", ".swift", ".kt", ".scala", ".vue", ".svelte",
}

# 文档类扩展名 → 提取文本（PDF 无文本层时把扫描页转成图片内联）
DOCUMENT_EXTENSIONS = {".pdf", ".pptx", ".ppt", ".docx", ".xlsx"}
DOCUMENT_CONTENT_TYPES = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}

# 单个附件内联到模型输入的最大文本字符数（防止长文档撑爆上下文）
MAX_ATTACHMENT_TEXT_CHARS = 30000
# 单份 PDF 最多处理的文本页数 / 扫描页转图片数
MAX_PDF_TEXT_PAGES = 40
MAX_PDF_IMAGE_PAGES = 10
# xlsx 最多读取的工作表数 / 单表行数
MAX_XLSX_SHEETS = 10
MAX_XLSX_ROWS = 500
# 单张内联图片最大字节数（原始字节）
MAX_INLINE_IMAGE_BYTES = 4 * 1024 * 1024

# 文件处理结果类型
class _FileResult:
    """文件处理结果。

    kind:
    - "image": data 为 data URL 字符串
    - "text": data 为提取出的文本内容
    - "images": data 为 data URL 列表（扫描版 PDF 的页面图片）
    """
    __slots__ = ("kind", "data")
    def __init__(self, kind: str, data: Any):
        self.kind = kind
        self.data = data


def _classify_file(url: str, content_type: str) -> str:
    """根据 URL 扩展名和 Content-Type 判断文件类别：image / document / text / unsupported。"""
    path = urlparse(url).path.lower()
    # 先看扩展名
    for ext in IMAGE_EXTENSIONS:
        if path.endswith(ext):
            return "image"
    for ext in DOCUMENT_EXTENSIONS:
        if path.endswith(ext):
            return "document"
    for ext in TEXT_FILE_EXTENSIONS:
        if path.endswith(ext):
            return "text"
    # 扩展名未知时，看 Content-Type
    if content_type in IMAGE_CONTENT_TYPES:
        return "image"
    if content_type in DOCUMENT_CONTENT_TYPES:
        return "document"
    if content_type.startswith("text/") or content_type in {
        "application/json", "application/xml", "application/javascript",
        "application/x-yaml", "application/x-sh",
    }:
        return "text"
    return "unsupported"


def _is_own_host(hostname: str) -> bool:
    """附件 URL 的主机是否为当前服务自身，避免把外站的 /download/ 路径误当成本机附件。"""
    hosts = {"localhost", "127.0.0.1", "::1"}
    try:
        from flask import has_request_context, request

        if has_request_context():
            hosts.add(urlparse(f"//{request.host}").hostname or "")
    except Exception:
        pass
    return hostname.lower() in hosts


def _read_local_upload(url: str) -> Optional[Tuple[bytes, str]]:
    """[FILE_URL:.../download/<文件名>] 指向本机上传目录时直接读盘，返回 (内容, Content-Type)。

    多文件 + 多轮对话会在每一轮重新内联全部附件，回源下载会重复走一遍 Nginx/TLS。
    主机不是当前服务、路径不匹配、文件不在本机或读取失败时返回 None，由调用方回退到 HTTP 下载。
    """
    try:
        from conf.runtime import runtime_state

        upload_dir = runtime_state.settings.upload_dir
        parsed = urlparse(url)
        if not upload_dir or not parsed.hostname or not _is_own_host(parsed.hostname):
            return None
        path = unquote(parsed.path)
        if not path.startswith(LOCAL_DOWNLOAD_PREFIX):
            return None
        filename = path[len(LOCAL_DOWNLOAD_PREFIX):]
        # 只允许上传目录下的顶层文件，拒绝任何路径分隔符，避免越出 upload_dir
        if not filename or filename in (".", "..") or "/" in filename or "\\" in filename:
            return None
        file_path = os.path.join(upload_dir, filename)
        if not os.path.isfile(file_path):
            return None
        with open(file_path, "rb") as fh:
            return fh.read(), mimetypes.guess_type(filename)[0] or ""
    except Exception:
        return None


def _truncate_inline_text(text: str, filename: str = "", logger: Optional[logging.Logger] = None) -> str:
    """截断过长的内联文本，并在末尾标注总长度，避免长文档撑爆上下文。"""
    if len(text) <= MAX_ATTACHMENT_TEXT_CHARS:
        return text
    if logger:
        logger.warning(f"附件文本过长已截断: {filename}, 原文 {len(text)} 字符")
    return text[:MAX_ATTACHMENT_TEXT_CHARS] + (
        f"\n\n...(内容过长已截断，原文共 {len(text)} 字符)\n"
    )


def _open_pdf_reader(file_data: bytes, logger: Optional[logging.Logger] = None):
    """打开 PDF 读取器；未安装 pypdf 或解析失败时返回 None。"""
    try:
        from pypdf import PdfReader
    except ImportError:
        try:
            from PyPDF2 import PdfReader
        except ImportError:
            if logger:
                logger.warning("未安装 pypdf，PDF 附件无法提取内容，将回退为链接")
            return None
    try:
        reader = PdfReader(io.BytesIO(file_data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                return None
        return reader
    except Exception as exc:
        if logger:
            logger.warning(f"解析 PDF 失败: {exc}")
        return None


def _extract_pdf_text(
    file_data: bytes, filename: str = "", logger: Optional[logging.Logger] = None
) -> str:
    """提取 PDF 文本层内容；扫描件（没有文本层）返回空串。"""
    reader = _open_pdf_reader(file_data, logger=logger)
    if reader is None:
        return ""
    try:
        pages = list(reader.pages)
    except Exception as exc:
        if logger:
            logger.warning(f"读取 PDF 页失败: {exc}")
        return ""
    if len(pages) > MAX_PDF_TEXT_PAGES and logger:
        logger.warning(f"PDF 页数超过 {MAX_PDF_TEXT_PAGES} 页，仅提取前 {MAX_PDF_TEXT_PAGES} 页: {filename}")
    chunks: List[str] = []
    for page in pages[:MAX_PDF_TEXT_PAGES]:
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        if text.strip():
            chunks.append(text.strip())
    return "\n\n".join(chunks).strip()


def _detect_image_mime(raw: bytes) -> Optional[str]:
    """根据文件头识别内联图片格式；不支持的格式返回 None。"""
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _extract_pdf_page_images(
    file_data: bytes, filename: str = "", logger: Optional[logging.Logger] = None
) -> List[str]:
    """扫描版 PDF 没有文本层时，把页面里的嵌入图片提取成 data URL，供多模态模型直接看图。"""
    reader = _open_pdf_reader(file_data, logger=logger)
    if reader is None:
        return []
    try:
        pages = list(reader.pages)[:MAX_PDF_IMAGE_PAGES]
    except Exception as exc:
        if logger:
            logger.warning(f"读取 PDF 页失败: {exc}")
        return []
    images: List[str] = []
    for page in pages:
        try:
            resources = page.get("/Resources")
            if resources is None:
                continue
            resources = resources.get_object() if hasattr(resources, "get_object") else resources
            xobjects = resources.get("/XObject")
            if xobjects is None:
                continue
            xobjects = xobjects.get_object() if hasattr(xobjects, "get_object") else xobjects
            for key in xobjects:
                obj = xobjects[key].get_object()
                if str(obj.get("/Subtype")) != "/Image":
                    continue
                raw = obj.get_data()
                mime = _detect_image_mime(raw) if raw else None
                if mime is None or len(raw) > MAX_INLINE_IMAGE_BYTES:
                    continue
                images.append(f"data:{mime};base64,{base64.b64encode(raw).decode('utf-8')}")
        except Exception as exc:
            if logger:
                logger.warning(f"提取 PDF 页面图片失败（已跳过该页）: {exc}")
            continue
    if images and logger:
        logger.info(f"扫描件 PDF 已转为 {len(images)} 页图片: {filename}")
    return images


def _extract_pptx_text(
    file_data: bytes, filename: str = "", logger: Optional[logging.Logger] = None
) -> str:
    """用标准库从 pptx 的 slide XML 中提取文本（不引入额外依赖）。"""
    try:
        with zipfile.ZipFile(io.BytesIO(file_data)) as archive:
            slide_names = [
                name for name in archive.namelist()
                if re.fullmatch(r"ppt/slides/slide\d+\.xml", name)
            ]
            slide_names.sort(key=lambda name: int(re.search(r"(\d+)", name).group(1)))
            chunks: List[str] = []
            for name in slide_names:
                xml = archive.read(name).decode("utf-8", "ignore")
                texts = re.findall(r"<a:t[^>]*>(.*?)</a:t>", xml, flags=re.S)
                joined = "".join(unescape(text) for text in texts).strip()
                if joined:
                    chunks.append(joined)
            return "\n\n".join(chunks).strip()
    except Exception as exc:
        if logger:
            logger.warning(f"解析 pptx 失败: {exc}")
        return ""


def _extract_docx_text(
    file_data: bytes, filename: str = "", logger: Optional[logging.Logger] = None
) -> str:
    """用标准库从 docx 的 word/document.xml 提取段落文本。"""
    try:
        with zipfile.ZipFile(io.BytesIO(file_data)) as archive:
            xml = archive.read("word/document.xml").decode("utf-8", "ignore")
    except Exception as exc:
        if logger:
            logger.warning(f"解析 docx 失败: {exc}")
        return ""
    paragraphs: List[str] = []
    for paragraph in re.split(r"</w:p>", xml):
        texts = re.findall(r"<w:t[^>]*>(.*?)</w:t>", paragraph, flags=re.S)
        if not texts:
            continue
        joined = unescape("".join(texts)).strip()
        if joined:
            paragraphs.append(joined)
    return "\n".join(paragraphs).strip()


def _extract_xlsx_text(
    file_data: bytes, filename: str = "", logger: Optional[logging.Logger] = None
) -> str:
    """用 openpyxl 读取 xlsx 工作表文本（每行用制表符拼接）。"""
    try:
        from openpyxl import load_workbook
    except ImportError:
        if logger:
            logger.warning("未安装 openpyxl，xlsx 无法提取文本，将回退为链接")
        return ""
    try:
        workbook = load_workbook(io.BytesIO(file_data), read_only=True, data_only=True)
    except Exception as exc:
        if logger:
            logger.warning(f"解析 xlsx 失败: {exc}")
        return ""
    chunks: List[str] = []
    try:
        for sheet in workbook.worksheets[:MAX_XLSX_SHEETS]:
            rows: List[str] = []
            for row in sheet.iter_rows(values_only=True):
                if len(rows) >= MAX_XLSX_ROWS:
                    rows.append("...(行数过多已截断)")
                    break
                cells = [str(cell).strip() for cell in row if cell is not None and str(cell).strip()]
                if cells:
                    rows.append("\t".join(cells))
            if rows:
                chunks.append(f"[工作表: {sheet.title}]\n" + "\n".join(rows))
    except Exception as exc:
        if logger:
            logger.warning(f"读取 xlsx 内容失败: {exc}")
    finally:
        workbook.close()
    return "\n\n".join(chunks).strip()


def _process_document(
    url: str, file_data: bytes, logger: Optional[logging.Logger] = None
) -> Optional[_FileResult]:
    """处理 PDF / PPTX / PPT / DOCX / XLSX 文档：优先提取文本，扫描版 PDF 回退为页面图片。"""
    path = unquote(urlparse(url).path).lower()
    filename = os.path.basename(path) or "file"
    if path.endswith(".pdf"):
        text = _extract_pdf_text(file_data, filename=filename, logger=logger)
        if text:
            if logger:
                logger.info(f"PDF 文本已提取: {filename}, {len(text)} 字符")
            return _FileResult("text", _truncate_inline_text(text, filename=filename, logger=logger))
        images = _extract_pdf_page_images(file_data, filename=filename, logger=logger)
        if images:
            return _FileResult("images", images)
        if logger:
            logger.warning(f"PDF 未提取到文本或图片，保留链接: {filename}")
        return None
    if path.endswith(".pptx"):
        text = _extract_pptx_text(file_data, filename=filename, logger=logger)
        if text:
            if logger:
                logger.info(f"PPTX 文本已提取: {filename}, {len(text)} 字符")
            return _FileResult("text", _truncate_inline_text(text, filename=filename, logger=logger))
        if logger:
            logger.warning(f"PPTX 未提取到文本，保留链接: {filename}")
        return None
    if path.endswith(".docx"):
        text = _extract_docx_text(file_data, filename=filename, logger=logger)
        if text:
            if logger:
                logger.info(f"DOCX 文本已提取: {filename}, {len(text)} 字符")
            return _FileResult("text", _truncate_inline_text(text, filename=filename, logger=logger))
        if logger:
            logger.warning(f"DOCX 未提取到文本，保留链接: {filename}")
        return None
    if path.endswith(".xlsx"):
        text = _extract_xlsx_text(file_data, filename=filename, logger=logger)
        if text:
            if logger:
                logger.info(f"XLSX 文本已提取: {filename}, {len(text)} 字符")
            return _FileResult("text", _truncate_inline_text(text, filename=filename, logger=logger))
        if logger:
            logger.warning(f"XLSX 未提取到文本，保留链接: {filename}")
        return None
    if logger:
        logger.warning(f"旧版 PPT 暂不支持内容提取，保留链接: {filename}")
    return None


def process_file_for_multimodal(
    url: str, logger: Optional[logging.Logger] = None, timeout: int = 30
) -> Optional[_FileResult]:
    """下载 [FILE_URL:...] 指向的文件，按类型返回处理结果。

    - 图片：返回 data URL（base64 编码），用于 image_url 块
    - 文本文件：读取并返回文本内容，用于 text 块
    - PDF：提取文本层内联；扫描版（无文本层）把页面图片转成 data URL 列表
    - PPTX / DOCX / XLSX：提取文本内联；旧版 PPT 暂不支持
    - 不支持的格式：返回 None，保留原始 [FILE_URL:...] 标记在文本中
    """
    try:
        local_file = _read_local_upload(url)
        if local_file is not None:
            file_data, content_type = local_file
        else:
            response = requests.get(url, timeout=timeout)
            if response.status_code != 200:
                if logger:
                    logger.error(f"下载文件失败: {url}, status={response.status_code}")
                return None
            file_data = response.content
            content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
        if len(file_data) == 0:
            return None

        file_kind = _classify_file(url, content_type)

        if file_kind == "image":
            # 确定准确的 MIME 类型
            if not content_type or content_type == "application/octet-stream":
                path = urlparse(url).path.lower()
                for ext, mime in [
                    (".png", "image/png"), (".jpg", "image/jpeg"), (".jpeg", "image/jpeg"),
                    (".gif", "image/gif"), (".webp", "image/webp"),
                    (".bmp", "image/bmp"), (".tiff", "image/tiff"),
                ]:
                    if path.endswith(ext):
                        content_type = mime
                        break
                else:
                    content_type = "image/png"
            b64_data = base64.b64encode(file_data).decode("utf-8")
            return _FileResult("image", f"data:{content_type};base64,{b64_data}")

        elif file_kind == "document":
            return _process_document(url, file_data, logger=logger)

        elif file_kind == "text":
            # 尝试 UTF-8 解码，失败则用 Latin-1 兜底
            try:
                text = file_data.decode("utf-8")
            except UnicodeDecodeError:
                text = file_data.decode("latin-1")
            filename = urlparse(url).path.rsplit("/", 1)[-1] or "file"
            text = _truncate_inline_text(text, filename=filename, logger=logger)
            if logger:
                logger.info(f"文本文件已读取: {filename}, {len(text)} 字符")
            return _FileResult("text", text)

        else:
            if logger:
                logger.warning(f"不支持的文件类型（{content_type}），保留原始标记: {url}")
            return None

    except Exception as exc:
        if logger:
            logger.error(f"下载文件异常: {url}, err={exc}")
        return None


def extract_file_urls_from_content(content: str) -> List[str]:
    """从消息文本中提取所有 [FILE_URL:<url>] 的 URL 列表。"""
    if not content:
        return []
    return FILE_URL_MARKER_RE.findall(content)


def strip_file_url_markers(content: str) -> str:
    """移除消息文本中的 [FILE_URL:...] 标记，保留纯文本部分。"""
    if not content:
        return ""
    return FILE_URL_MARKER_RE.sub("", content).strip()


def convert_user_message_for_multimodal(
    message: Dict[str, Any],
    logger: Optional[logging.Logger] = None,
    timeout: int = 30,
) -> Dict[str, Any]:
    """将包含 [FILE_URL:...] 的用户消息转换为多模态 content 数组格式。

    根据文件类型分别处理：
    - 图片（png/jpg/gif 等）→ image_url 块（base64 data URL）
    - 文本文件（txt/md/json/py 等）→ text 块（读取文件内容）
    - PDF / PPTX → text 块（提取文档文本）；扫描版 PDF → 逐页 image_url 块
    - 不支持的格式 → 保留原始 [FILE_URL:...] 标记在文本中

    输入示例: {"role": "user", "content": "描述这张图\\n[FILE_URL:http://x/a.png]"}
    输出示例: {"role": "user", "content": [{"type": "text", "text": "描述这张图"},
                                            {"type": "image_url", "image_url": {"url": "data:..."}}]}
    """
    text_content = message.get("content", "")
    if not isinstance(text_content, str):
        # 已经是数组格式，直接返回
        return message

    file_urls = extract_file_urls_from_content(text_content)
    if not file_urls:
        # 没有文件，保持字符串格式
        return message

    # 提取纯文本（去除 [FILE_URL:...] 标记）
    clean_text = strip_file_url_markers(text_content)

    # 构建 content 数组
    content_array: List[Dict[str, Any]] = []
    if clean_text:
        content_array.append({"type": "text", "text": clean_text})

    for url in file_urls:
        filename = urlparse(url).path.rsplit("/", 1)[-1] or "file"
        result = process_file_for_multimodal(url, logger=logger, timeout=timeout)
        if result is None:
            # 下载失败或不支持的格式：保留原始标记在文本中
            content_array.append({
                "type": "text",
                "text": f"\n[附件: {filename}]\n[链接: {url}]\n[说明: 未能自动解析该附件内容]\n",
            })
            continue

        if result.kind == "image":
            content_array.append({
                "type": "image_url",
                "image_url": {"url": result.data},
            })
        elif result.kind == "text":
            content_array.append({
                "type": "text",
                "text": f"\n--- 文件: {filename} ---\n{result.data}\n--- 文件结束 ---\n",
            })
        elif result.kind == "images":
            images = result.data if isinstance(result.data, list) else []
            content_array.append({
                "type": "text",
                "text": f"\n[扫描件: {filename}] 已转为 {len(images)} 页图片附后\n",
            })
            for data_url in images:
                content_array.append({
                    "type": "image_url",
                    "image_url": {"url": data_url},
                })

    # 如果 content_array 为空（极端情况），回退到原始文本
    if not content_array:
        return {"role": message.get("role", "user"), "content": text_content}

    return {"role": message.get("role", "user"), "content": content_array}


def convert_dialog_for_multimodal(
    dialogvo: List[Dict[str, Any]],
    logger: Optional[logging.Logger] = None,
) -> List[Dict[str, Any]]:
    """为多模态模型转换整个对话数组中的用户消息。

    仅转换 role=user 的消息；assistant/system 消息保持不变。
    """
    converted = []
    for msg in dialogvo:
        role = msg.get("role", "")
        if role == "user":
            converted.append(convert_user_message_for_multimodal(msg, logger=logger))
        else:
            converted.append(msg)
    return converted


def convert_user_message_for_text_model(
    message: Dict[str, Any],
    logger: Optional[logging.Logger] = None,
    timeout: int = 30,
) -> Dict[str, Any]:
    """纯文本模型（model_type=1）的用户消息转换。

    文本类文件与可提取文本的文档（PDF/PPTX）直接内联内容；图片/扫描件保留链接并提示模型无法看图。
    这类模型大多不能访问网络资源，所以不能只把 [FILE_URL:...] 链接留给它。
    """
    text_content = message.get("content", "")
    if not isinstance(text_content, str):
        return message

    file_urls = extract_file_urls_from_content(text_content)
    if not file_urls:
        return message

    clean_text = strip_file_url_markers(text_content)
    parts: List[str] = [clean_text] if clean_text else []
    for url in file_urls:
        filename = urlparse(url).path.rsplit("/", 1)[-1] or "file"
        result = process_file_for_multimodal(url, logger=logger, timeout=timeout)
        if result is None:
            parts.append(f"\n[附件: {filename}]\n[链接: {url}]\n[说明: 未能自动解析该附件内容]\n")
        elif result.kind == "text":
            parts.append(f"\n--- 文件: {filename} ---\n{result.data}\n--- 文件结束 ---\n")
        else:
            parts.append(
                f"\n[附件: {filename}]\n[链接: {url}]\n[说明: 未能自动解析该附件内容]\n"
                "（当前模型不支持图片输入，无法读取该附件内容；如需分析请换用多模态模型）\n"
            )

    return {"role": message.get("role", "user"), "content": "".join(parts).strip()}


def convert_dialog_for_text_models(
    dialogvo: List[Dict[str, Any]],
    logger: Optional[logging.Logger] = None,
) -> List[Dict[str, Any]]:
    """为纯文本模型转换整个对话数组中的用户消息。"""
    converted = []
    for msg in dialogvo:
        role = msg.get("role", "")
        if role == "user":
            converted.append(convert_user_message_for_text_model(msg, logger=logger))
        else:
            converted.append(msg)
    return converted


def get_model_type_from_cache(model_name: str) -> int:
    """从运行时缓存获取模型的 model_type。默认返回 1（文本类）。"""
    try:
        from conf.runtime import runtime_state

        models = runtime_state.model_cache.get("models")
        if not models:
            return 1
        model_name_lower = model_name.lower()
        for m in models:
            if str(m.get("id", "")).lower() == model_name_lower:
                return int(m.get("model_type", 1))
        return 1
    except Exception:
        return 1


def is_multimodal_model(model_name: str) -> bool:
    """判断模型是否为多模态类（model_type == 3）。"""
    return get_model_type_from_cache(model_name) == 3


# =============================================================================
# Claude 模型消息格式转换
# =============================================================================

# Claude 支持的图片 MIME 类型（比 OpenAI 更严格）
CLAUDE_IMAGE_CONTENT_TYPES = {
    "image/png", "image/jpeg", "image/jpg", "image/gif", "image/webp",
}


def convert_user_message_for_claude(
    message: Dict[str, Any],
    logger: Optional[logging.Logger] = None,
    timeout: int = 30,
) -> Dict[str, Any]:
    """将包含 [FILE_URL:...] 的用户消息转换为 Claude 多模态 content 数组格式。

    与 convert_user_message_for_multimodal() 的区别：
    - 图片使用 {"type":"image","source":{"type":"base64","media_type":"...","data":"..."}}
    - 文本文件同 OpenAI 方式，使用 {"type":"text","text":"..."}

    输入示例: {"role": "user", "content": "描述这张图\\n[FILE_URL:http://x/a.png]"}
    输出示例: {"role": "user", "content": [
                 {"type": "text", "text": "描述这张图"},
                 {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "..."}}
               ]}
    """
    text_content = message.get("content", "")
    if not isinstance(text_content, str):
        # 已经是数组格式，需要转换 OpenAI 格式的 image_url 块为 Claude 格式
        if isinstance(text_content, list):
            converted = []
            for block in text_content:
                if block.get("type") == "image_url":
                    image_url = block.get("image_url", {}).get("url", "")
                    if image_url.startswith("data:"):
                        # data URL 格式: data:<media_type>;base64,<data>
                        header, b64_data = image_url.split(",", 1)
                        media_type = header.split(";")[0].split(":")[1]
                        converted.append({
                            "type": "image",
                            "source": {"type": "base64", "media_type": media_type, "data": b64_data},
                        })
                    else:
                        # 非 base64 URL - 下载并编码
                        result = process_file_for_multimodal(image_url, logger=logger, timeout=timeout)
                        if result and result.kind == "image":
                            header, b64_data = result.data.split(",", 1)
                            media_type = header.split(";")[0].split(":")[1]
                            converted.append({
                                "type": "image",
                                "source": {"type": "base64", "media_type": media_type, "data": b64_data},
                            })
                        else:
                            converted.append({"type": "text", "text": f"[无法加载图片: {image_url}]"})
                elif block.get("type") == "text":
                    converted.append({"type": "text", "text": block.get("text", "")})
                else:
                    converted.append(block)
            return {"role": message.get("role", "user"), "content": converted}
        return message

    file_urls = extract_file_urls_from_content(text_content)
    if not file_urls:
        return message

    clean_text = strip_file_url_markers(text_content)
    content_array: List[Dict[str, Any]] = []
    if clean_text:
        content_array.append({"type": "text", "text": clean_text})

    for url in file_urls:
        filename = urlparse(url).path.rsplit("/", 1)[-1] or "file"
        result = process_file_for_multimodal(url, logger=logger, timeout=timeout)
        if result is None:
            content_array.append({
                "type": "text",
                "text": f"\n[附件: {filename}]\n[链接: {url}]\n[说明: 未能自动解析该附件内容]\n",
            })
            continue

        if result.kind in ("image", "images"):
            data_urls = (
                [result.data]
                if result.kind == "image"
                else (result.data if isinstance(result.data, list) else [])
            )
            if result.kind == "images":
                content_array.append({
                    "type": "text",
                    "text": f"\n[扫描件: {filename}] 已转为 {len(data_urls)} 页图片附后\n",
                })
            for data_url in data_urls:
                # data_url 是 "data:<media_type>;base64,<b64data>" 格式
                header, b64_data = data_url.split(",", 1)
                media_type = header.split(";")[0].split(":")[1]
                # Claude 严格限制 MIME 类型
                if media_type not in CLAUDE_IMAGE_CONTENT_TYPES:
                    content_array.append({
                        "type": "text",
                        "text": f"\n[图片(格式 {media_type} 不受 Claude 支持)]: {url}\n",
                    })
                    continue
                content_array.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": media_type, "data": b64_data},
                })
        elif result.kind == "text":
            content_array.append({
                "type": "text",
                "text": f"\n--- 文件: {filename} ---\n{result.data}\n--- 文件结束 ---\n",
            })

    if not content_array:
        return {"role": message.get("role", "user"), "content": text_content}

    return {"role": message.get("role", "user"), "content": content_array}


def convert_dialog_for_claude(
    dialogvo: List[Dict[str, Any]],
    logger: Optional[logging.Logger] = None,
) -> List[Dict[str, Any]]:
    """为 Claude 模型转换整个对话数组中的用户消息。

    仅转换 role=user 的消息；assistant/system 消息保持不变。
    注意：system 消息会在 claude_service 中被提取为单独的 system 参数。
    """
    converted = []
    for msg in dialogvo:
        role = msg.get("role", "")
        if role == "user":
            converted.append(convert_user_message_for_claude(msg, logger=logger))
        else:
            converted.append(msg)
    return converted


def extract_system_from_dialog(dialogvo: List[Dict[str, Any]]) -> tuple:
    """从对话列表中提取 system 消息，返回 (cleaned_dialog, system_prompt)。

    Claude 不支持 messages 中的 system 角色，需要将 system 提取为单独参数。
    如果有多条 system 消息，合并为一条。
    """
    system_parts = []
    cleaned = []
    for msg in dialogvo:
        if msg.get("role") == "system":
            content = msg.get("content", "")
            if isinstance(content, str) and content.strip():
                system_parts.append(content.strip())
            elif isinstance(content, list):
                for block in content:
                    if block.get("type") == "text" and block.get("text", "").strip():
                        system_parts.append(block["text"].strip())
        else:
            cleaned.append(msg)
    system_prompt = "\n\n".join(system_parts) if system_parts else None
    return cleaned, system_prompt
