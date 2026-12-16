import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from openai import OpenAI

from conf.settings import settings


# 允许上传的附件扩展名（小写、不带点）。
# 与前端 InputArea.vue 的 UPLOAD_ACCEPT、message_normalizer 的三类扩展名保持一致：
# - 图片：多模态模型直接看图
# - 文档：后端提取文本（扫描版 PDF 转页面图片）
# - 文本 / 代码 / 数据：内联文本
ALLOWED_UPLOAD_EXTENSIONS = {
    # 图片
    "png", "jpg", "jpeg", "gif", "webp",
    # 文档
    "pdf", "pptx", "ppt", "docx", "xlsx",
    # 文本 / 代码 / 数据
    "txt", "md", "markdown", "json", "csv", "tsv", "xml", "yaml", "yml", "ipynb",
    "log", "ini", "cfg", "conf", "toml", "properties",
    "py", "js", "ts", "jsx", "tsx", "html", "htm", "css", "scss", "less",
    "sh", "bash", "zsh", "sql", "java", "c", "cpp", "h", "hpp", "go", "rs",
    "rb", "php", "r", "m", "swift", "kt", "scala", "vue", "svelte",
}


@dataclass
class RuntimeState:
    settings: Any
    server_start_time: float = field(default_factory=time.time)
    model_cache: dict = field(default_factory=dict)
    cache_expiry_time: dict = field(default_factory=dict)
    api_host_blacklist: dict = field(default_factory=dict)
    blacklist_lock: threading.Lock = field(default_factory=threading.Lock)
    stream_cancel_lock: threading.Lock = field(default_factory=threading.Lock)
    stream_cancel_registry: dict = field(default_factory=dict)
    model_meta_timer_lock: threading.Lock = field(default_factory=threading.Lock)
    model_meta_timer: Optional[threading.Timer] = None
    thread_local: threading.local = field(default_factory=threading.local)
    clients: list = field(default_factory=list)
    allowed_extensions: set = field(default_factory=lambda: set(ALLOWED_UPLOAD_EXTENSIONS))
    use_db_auth: bool = True
    blacklist_duration: int = 5 * 60
    user_credentials: dict = field(default_factory=dict)
    user_api_keys: dict = field(default_factory=dict)

    def build_clients(self):
        self.clients = [
            OpenAI(api_key=self.settings.default_api_key, base_url=host)
            for host in self.settings.api_hosts
            if host
        ]
        return self.clients


runtime_state = RuntimeState(settings=settings)
