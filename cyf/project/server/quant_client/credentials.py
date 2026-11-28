"""量化 Agent 登录凭据读取。

优先级：命令行参数 > 环境变量 > 凭据文件。

为什么不再把密码放在命令行
--------------------------
命令行参数会原样出现在 ``/proc/<pid>/cmdline``，**同机任何用户**都能读到
（本机排查 OOM 时用 ``pgrep -af`` 直接打印出过明文密码）。
环境变量只在 ``/proc/<pid>/environ`` 里，只有同用户和 root 能读；
权限 600 的凭据文件最稳。因此生产脚本不再使用 ``--password``。

凭据文件位置（按顺序探测）
--------------------------
1. 环境变量 ``QUANT_CRED_FILE`` 指定的路径
2. 仓库根目录 ``.quant-credentials``
   （``cyf/project/server/quant_client/credentials.py`` 上溯 4 层）
3. 当前工作目录 ``.quant-credentials``

文件格式：每行 ``KEY=VALUE``，只认 ``QUANT_LOGIN_USER`` / ``QUANT_LOGIN_PASSWORD``。
空值视为未配置。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Optional, Tuple

ENV_USER = "QUANT_LOGIN_USER"
ENV_PASSWORD = "QUANT_LOGIN_PASSWORD"
ENV_CRED_FILE = "QUANT_CRED_FILE"

CRED_FILENAME = ".quant-credentials"


class CredentialsError(RuntimeError):
    """凭据缺失或格式非法。"""


def _repo_root() -> Path:
    """仓库根目录：.../cyf/project/server/quant_client/credentials.py → 上溯 4 层。"""
    return Path(__file__).resolve().parents[4]


def credential_file_candidates() -> list[Path]:
    """按优先级返回可能存在的凭据文件路径。"""
    candidates: list[Path] = []

    explicit = (os.environ.get(ENV_CRED_FILE) or "").strip()
    if explicit:
        candidates.append(Path(explicit).expanduser())

    candidates.append(_repo_root() / CRED_FILENAME)
    candidates.append(Path.cwd() / CRED_FILENAME)

    # 去重，保持顺序
    unique: list[Path] = []
    for path in candidates:
        if path not in unique:
            unique.append(path)
    return unique


def parse_credentials_file(content: str) -> dict:
    """解析 KEY=VALUE 内容，忽略空行与 # 注释行。"""
    values: dict = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if key and value:
            values[key] = value
    return values


def read_credentials_file(path: Path) -> dict:
    """读取单个凭据文件；不存在或读不了返回空 dict。"""
    try:
        if not path.is_file():
            return {}
        return parse_credentials_file(path.read_text(encoding="utf-8"))
    except OSError:
        return {}


def load_login_credentials(
    cli_user: str = "",
    cli_password: str = "",
    candidates: Optional[Iterable[Path]] = None,
) -> Tuple[str, str]:
    """返回 ``(user, password)``。

    顺序：命令行参数 → 环境变量 → 凭据文件。
    三处都没有时抛 :class:`CredentialsError`，由调用方给出可操作的提示。
    """
    user = (cli_user or "").strip()
    password = cli_password or ""

    if not user:
        user = (os.environ.get(ENV_USER) or "").strip()
    if not password:
        password = os.environ.get(ENV_PASSWORD) or ""

    if not user or not password:
        paths = list(candidates) if candidates is not None else credential_file_candidates()
        for path in paths:
            values = read_credentials_file(Path(path))
            if not values:
                continue
            if not user:
                user = (values.get(ENV_USER) or "").strip()
            if not password:
                password = values.get(ENV_PASSWORD) or ""
            if user and password:
                break

    if not user or not password:
        tried = "、".join(str(p) for p in (candidates if candidates is not None else credential_file_candidates()))
        raise CredentialsError(
            "缺少量化 Agent 登录凭据。请任选其一：\n"
            f"  1) 环境变量 {ENV_USER} / {ENV_PASSWORD}\n"
            f"  2) 凭据文件（已探测：{tried}），内容形如：\n"
            f"       {ENV_USER}=<用户名>\n"
            f"       {ENV_PASSWORD}=<密码>\n"
            "     文件权限建议 600，且不要提交进仓库。"
        )

    return user, password
