import configparser
import os
from dataclasses import dataclass, field
from typing import Optional


BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 默认读 conf/conf.ini（生产/线上）；本地启动可通过环境变量 QUANT_CONF_PATH 指向其他配置（如 conf/conf.dev.ini）
CONF_PATH = os.environ.get("QUANT_CONF_PATH") or os.path.join(BASE_DIR, "conf", "conf.ini")


@dataclass(frozen=True)
class Settings:
    conf: configparser.ConfigParser
    base_dir: str
    conf_path: str
    api_hosts: list[str]
    default_api_key: str
    web_host: str
    upload_dir: str
    access_token_ttl_seconds: int
    refresh_token_ttl_seconds: int
    test_user_name: str
    test_ip_default_limit: int
    test_exceed_msg: str
    model_cache_ttl: int
    model_exclude_keywords: list[str]
    meta_refresh_hour: int
    meta_refresh_minute: int
    meta_refresh_on_startup: bool
    # 模型元数据接口（可选）。留空表示只用网关 /v1/models 推导模型清单。
    model_meta_data_url: str
    # 允许自动登记到 ModelMeta 的模型名前缀（同时决定分组推断的兜底值）。
    model_include_prefixes: list[str]
    usd_to_cny_rate: float
    api_param_mode: str
    enable_sql_execute: bool
    users_raw: str
    quant_sqlite3_file: str
    quant_bundle_dir: str
    quant_memory_dir: str
    quant_schedule_log_dir: str
    quant_schedule_log_retention_days: int
    runtime_log_root_dir: str
    runtime_log_level: str
    runtime_log_plain_retention_days: int
    runtime_log_archive_retention_days: int
    runtime_log_compress_backups: bool
    quant_feishu_app_id: str
    quant_feishu_app_secret: str
    quant_feishu_verification_token: str
    quant_feishu_encrypt_key: str
    quant_feishu_debug_suffix: str
    # 同花顺金融数据 API Key（fuyao.aicubes.cn）。ths provider auto chain 首位。
    quant_ths_api_key: str
    # Claude SDK 配置（可选，为空则复用 [api] 段配置）
    claude_api_key: str
    claude_api_hosts: list[str]
    claude_api_version: str
    # 服务端本地网络搜索配置，无需第三方搜索 API Key。
    web_search_enabled: bool = True
    web_search_engines: str = "duckduckgo,bing"
    web_search_duckduckgo_region: str = "wt-wt"
    web_search_timeout_seconds: int = 15
    web_search_max_rounds: int = 3
    web_search_max_sources: int = 5
    web_search_max_page_chars: int = 4000
    web_search_max_context_chars: int = 16000
    web_search_max_download_bytes: int = 1048576
    # MiniMax 语音使用独立凭据，不回退到聊天 API Key。
    minimax_api_key: str = field(default="", repr=False)
    minimax_region: str = "cn"
    minimax_key_kind: str = "token_plan"
    minimax_model: str = "speech-2.8-hd"
    minimax_timeout_seconds: int = 180
    minimax_storage_dir: str = "voice_data"
    # 音乐接口可使用独立凭据（单独计费）；未配置时回退到上面的语音凭据。
    minimax_music_api_key: str = field(default="", repr=False)
    minimax_music_region: str = "cn"
    minimax_music_key_kind: str = "token_plan"
    minimax_music_model: str = "music-3.0"
    minimax_music_timeout_seconds: int = 180
    # 音色复刻与音色查询链路使用音乐计费凭据（Token Plan 密钥无复刻权限）；未配置时沿用语音凭据。
    minimax_clone_api_key: str = field(default="", repr=False)
    minimax_clone_region: str = "cn"


def _get_bool(conf: configparser.ConfigParser, section: str, option: str, fallback: str = "false") -> bool:
    if not conf.has_section(section):
        return fallback.lower() in ("1", "true", "yes", "on")
    return conf.get(section, option, fallback=fallback).lower() in ("1", "true", "yes", "on")


def _get_str(conf: configparser.ConfigParser, section: str, option: str, fallback: str = "") -> str:
    if not conf.has_section(section):
        return fallback
    value = conf.get(section, option, fallback=fallback)
    return value if str(value).strip() else fallback


def load_settings(conf_path: Optional[str] = None) -> Settings:
    final_conf_path = conf_path or CONF_PATH
    conf = configparser.ConfigParser()
    conf.read(final_conf_path, encoding="utf-8")

    api_hosts = [item.strip() for item in conf.get("api", "api_host", fallback="").split(",") if item.strip()]
    exclude_keywords = [
        item.strip()
        for item in conf.get("model_filter", "exclude_keywords", fallback="instruct,realtime,audio").split(",")
        if item.strip()
    ]
    tools_conf = conf["tools"] if conf.has_section("tools") else {}

    # 语音与音乐使用各自的 MiniMax 凭据；音乐段未配置时回退到 [minimax]，保持单密钥部署可用。
    speech_key = os.environ.get("MINIMAX_API_KEY", "").strip() or _get_str(conf, "minimax", "api_key").strip()
    music_key = os.environ.get("MINIMAX_MUSIC_API_KEY", "").strip() or _get_str(conf, "minimax_music", "api_key").strip()
    music_region = _get_str(conf, "minimax_music", "region") or _get_str(conf, "minimax", "region", "cn")
    music_timeout = _get_str(conf, "minimax_music", "timeout_seconds") or _get_str(conf, "minimax", "timeout_seconds", "180")
    # 音色复刻/查询走音乐计费凭据；没配音乐密钥时退回语音密钥。
    clone_key = music_key or speech_key

    return Settings(
        conf=conf,
        base_dir=BASE_DIR,
        conf_path=final_conf_path,
        api_hosts=api_hosts,
        default_api_key=conf.get("api", "api_key", fallback=""),
        web_host=conf.get("common", "host", fallback=""),
        upload_dir=conf.get("common", "upload_dir", fallback=""),
        access_token_ttl_seconds=int(conf.get("auth", "access_token_ttl_seconds", fallback="1800")),
        refresh_token_ttl_seconds=int(conf.get("auth", "refresh_token_ttl_seconds", fallback="604800")),
        test_user_name=conf.get("common", "test_user", fallback=""),
        test_ip_default_limit=int(conf.get("common", "test_ip_default_limit", fallback="20")),
        test_exceed_msg=conf.get("common", "test_exceed_msg", fallback="请求次数已达上限"),
        model_cache_ttl=int(conf.get("model_filter", "cache_ttl", fallback="3600")),
        model_exclude_keywords=exclude_keywords,
        meta_refresh_hour=int(conf.get("model_filter", "meta_refresh_hour", fallback="2")),
        meta_refresh_minute=int(conf.get("model_filter", "meta_refresh_minute", fallback="0")),
        meta_refresh_on_startup=_get_bool(conf, "model_filter", "meta_refresh_on_startup", fallback="true"),
        model_meta_data_url=_get_str(conf, "model_filter", "models_data_url", fallback="").strip(),
        model_include_prefixes=[
            prefix.strip().lower()
            for prefix in conf.get(
                "model_filter",
                "include_prefixes",
                fallback="gpt,gemini,qwen,nano-banana,deepseek,glm,doubao,kimi,grok",
            ).split(",")
            if prefix.strip()
        ],
        usd_to_cny_rate=float(conf.get("api", "usd_to_cny_rate", fallback="2.5")),
        api_param_mode=conf.get("api", "api_param_mode", fallback="default"),
        enable_sql_execute=_get_bool(conf, "admin", "enable_sql_execute", fallback="false"),
        users_raw=conf.get("common", "users", fallback=""),
        quant_sqlite3_file=_get_str(conf, "quant", "sqlite3_file", fallback=os.path.join(BASE_DIR, "quant.db")),
        quant_bundle_dir=_get_str(conf, "quant", "bundle_dir", fallback=os.path.join(BASE_DIR, "quant_bundles")),
        quant_memory_dir=_get_str(conf, "quant", "memory_dir", fallback=os.path.join(BASE_DIR, "quant_memory")),
        runtime_log_root_dir=_get_str(conf, "runtime_log", "root_dir", fallback=os.path.join(BASE_DIR, "logs")),
        runtime_log_level=_get_str(conf, "runtime_log", "level", fallback="INFO"),
        runtime_log_plain_retention_days=int(conf.get("runtime_log", "plain_retention_days", fallback="7")),
        runtime_log_archive_retention_days=int(conf.get("runtime_log", "archive_retention_days", fallback="30")),
        runtime_log_compress_backups=_get_bool(conf, "runtime_log", "compress_backups", fallback="true"),
        quant_schedule_log_dir=_get_str(conf, "quant", "schedule_log_dir", fallback=""),
        quant_schedule_log_retention_days=int(conf.get("quant", "schedule_log_retention_days", fallback="7")),
        quant_feishu_app_id=_get_str(conf, "quant", "feishu_app_id", fallback=""),
        quant_feishu_app_secret=_get_str(conf, "quant", "feishu_app_secret", fallback=""),
        quant_feishu_verification_token=_get_str(conf, "quant", "feishu_verification_token", fallback=""),
        quant_feishu_encrypt_key=_get_str(conf, "quant", "feishu_encrypt_key", fallback=""),
        quant_feishu_debug_suffix=_get_str(conf, "quant", "feishu_debug_suffix", fallback=""),
        # 同花顺金融数据 API Key：conf 优先，留空时由 provider 从 env THS_API_KEY 兜底
        quant_ths_api_key=_get_str(conf, "quant", "ths_api_key", fallback=os.environ.get("THS_API_KEY", "")).strip(),
        # Claude SDK 配置（可选，为空则复用 [api] 段配置）
        claude_api_key=_get_str(conf, "claude", "api_key", fallback=""),
        claude_api_hosts=[h.strip() for h in conf.get("claude", "api_host", fallback="").split(",") if h.strip()],
        claude_api_version=_get_str(conf, "claude", "api_version", fallback=""),
        web_search_enabled=_get_bool(conf, "tools", "web_search_enabled", fallback="true"),
        web_search_engines=_get_str(conf, "tools", "web_search_engines", fallback="duckduckgo,bing"),
        web_search_duckduckgo_region=_get_str(conf, "tools", "web_search_duckduckgo_region", fallback="wt-wt"),
        web_search_timeout_seconds=int(tools_conf.get("web_search_timeout_seconds", "15")),
        web_search_max_rounds=int(tools_conf.get("web_search_max_rounds", "3")),
        web_search_max_sources=int(tools_conf.get("web_search_max_sources", "5")),
        web_search_max_page_chars=int(tools_conf.get("web_search_max_page_chars", "4000")),
        web_search_max_context_chars=int(tools_conf.get("web_search_max_context_chars", "16000")),
        web_search_max_download_bytes=int(tools_conf.get("web_search_max_download_bytes", "1048576")),
        minimax_api_key=speech_key,
        minimax_region=_get_str(conf, "minimax", "region", "cn"),
        minimax_key_kind=_get_str(conf, "minimax", "key_kind", "token_plan"),
        minimax_model=_get_str(conf, "minimax", "model", "speech-2.8-hd"),
        minimax_timeout_seconds=int(_get_str(conf, "minimax", "timeout_seconds", "180")),
        minimax_storage_dir=_get_str(conf, "minimax", "storage_dir", "voice_data"),
        # 音乐接口可单独配一套计费密钥；为空时沿用语音凭据。
        minimax_music_api_key=music_key,
        minimax_music_region=music_region,
        minimax_music_key_kind=_get_str(conf, "minimax_music", "key_kind", "token_plan"),
        minimax_music_model=_get_str(conf, "minimax_music", "model", "music-3.0"),
        minimax_music_timeout_seconds=int(music_timeout),
        minimax_clone_api_key=clone_key,
        minimax_clone_region=music_region,
    )


settings = load_settings()

# 把 conf 里的 ths_api_key 兜底写入环境变量，
# 让 quant_client/provider_ths.py（独立模块，避免 import cycle）能读到同一份 key。
# 已存在的 THS_API_KEY 不覆盖——env 适合 CI/开发临时覆盖，conf 适合生产。
if settings.quant_ths_api_key and not os.environ.get("THS_API_KEY"):
    os.environ["THS_API_KEY"] = settings.quant_ths_api_key
