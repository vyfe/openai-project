"""quant_client.credentials 凭据读取行为测试。

覆盖点：
1. 文件解析：忽略注释/空行，值里含 '=' 也能正确切分
2. 优先级：命令行参数 > 环境变量 > 凭据文件
3. 三处都没有时抛 CredentialsError
4. 候选路径顺序：QUANT_CRED_FILE → 仓库根目录 → 当前工作目录
"""

import os
from pathlib import Path

import pytest

from quant_client import credentials
from quant_client.credentials import (
    CredentialsError,
    credential_file_candidates,
    load_login_credentials,
    parse_credentials_file,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in (credentials.ENV_USER, credentials.ENV_PASSWORD, credentials.ENV_CRED_FILE):
        monkeypatch.delenv(key, raising=False)


class TestParseCredentialsFile:
    def test_ignores_comments_and_blank_lines(self):
        content = """
# 注释行

QUANT_LOGIN_USER=cyf
   # 缩进注释
QUANT_LOGIN_PASSWORD=secret
"""
        assert parse_credentials_file(content) == {
            "QUANT_LOGIN_USER": "cyf",
            "QUANT_LOGIN_PASSWORD": "secret",
        }

    def test_value_may_contain_equals_sign(self):
        content = "QUANT_LOGIN_USER=cyf\nQUANT_LOGIN_PASSWORD=a=b=c\n"
        values = parse_credentials_file(content)
        assert values["QUANT_LOGIN_PASSWORD"] == "a=b=c"

    def test_empty_value_is_ignored(self):
        content = "QUANT_LOGIN_USER=\nQUANT_LOGIN_PASSWORD=secret\n"
        values = parse_credentials_file(content)
        assert "QUANT_LOGIN_USER" not in values
        assert values["QUANT_LOGIN_PASSWORD"] == "secret"

    def test_line_without_equals_is_skipped(self):
        assert parse_credentials_file("garbage line\n") == {}


class TestLoadLoginCredentials:
    def test_cli_wins_over_env_and_file(self, tmp_path, monkeypatch):
        cred_file = tmp_path / ".quant-credentials"
        cred_file.write_text(
            "QUANT_LOGIN_USER=file_user\nQUANT_LOGIN_PASSWORD=file_pass\n",
            encoding="utf-8",
        )
        monkeypatch.setenv(credentials.ENV_USER, "env_user")
        monkeypatch.setenv(credentials.ENV_PASSWORD, "env_pass")

        user, password = load_login_credentials(
            cli_user="cli_user",
            cli_password="cli_pass",
            candidates=[cred_file],
        )
        assert (user, password) == ("cli_user", "cli_pass")

    def test_env_wins_over_file(self, tmp_path, monkeypatch):
        cred_file = tmp_path / ".quant-credentials"
        cred_file.write_text(
            "QUANT_LOGIN_USER=file_user\nQUANT_LOGIN_PASSWORD=file_pass\n",
            encoding="utf-8",
        )
        monkeypatch.setenv(credentials.ENV_USER, "env_user")
        monkeypatch.setenv(credentials.ENV_PASSWORD, "env_pass")

        user, password = load_login_credentials(candidates=[cred_file])
        assert (user, password) == ("env_user", "env_pass")

    def test_file_used_when_no_env(self, tmp_path):
        cred_file = tmp_path / ".quant-credentials"
        cred_file.write_text(
            "QUANT_LOGIN_USER=file_user\nQUANT_LOGIN_PASSWORD=file_pass\n",
            encoding="utf-8",
        )
        user, password = load_login_credentials(candidates=[cred_file])
        assert (user, password) == ("file_user", "file_pass")

    def test_partial_cli_falls_back_to_env(self, tmp_path, monkeypatch):
        monkeypatch.setenv(credentials.ENV_PASSWORD, "env_pass")
        user, password = load_login_credentials(cli_user="cli_user")
        assert (user, password) == ("cli_user", "env_pass")

    def test_raises_when_nothing_available(self, tmp_path):
        with pytest.raises(CredentialsError) as excinfo:
            load_login_credentials(candidates=[tmp_path / "missing"])
        message = str(excinfo.value)
        assert credentials.ENV_USER in message
        assert credentials.ENV_PASSWORD in message

    def test_raises_when_file_has_empty_password(self, tmp_path):
        cred_file = tmp_path / ".quant-credentials"
        cred_file.write_text("QUANT_LOGIN_USER=file_user\n", encoding="utf-8")
        with pytest.raises(CredentialsError):
            load_login_credentials(candidates=[cred_file])


class TestCredentialFileCandidates:
    def test_explicit_env_path_comes_first(self, tmp_path, monkeypatch):
        explicit = tmp_path / "explicit.creds"
        monkeypatch.setenv(credentials.ENV_CRED_FILE, str(explicit))
        candidates = credential_file_candidates()
        assert candidates[0] == explicit

    def test_repo_root_candidate_present(self, monkeypatch):
        monkeypatch.chdir(os.path.expanduser("~"))
        candidates = credential_file_candidates()
        assert any(path.name == credentials.CRED_FILENAME for path in candidates)

    def test_duplicate_paths_removed(self, monkeypatch, tmp_path):
        monkeypatch.setenv(credentials.ENV_CRED_FILE, str(tmp_path / ".quant-credentials"))
        monkeypatch.chdir(tmp_path)
        candidates = credential_file_candidates()
        assert len(candidates) == len(set(candidates))


class TestRepoRoot:
    def test_repo_root_contains_credential_template(self):
        root = credentials._repo_root()
        # 只断言模板在仓库里：.quant-credentials 本身是 gitignore 的生产机密，
        # CI 检出后不存在，断言它会导致流水线必挂。
        assert Path(root, ".quant-credentials.tpl").is_file()

    def test_repo_root_is_above_server_dir(self):
        root = credentials._repo_root()
        server_dir = Path(credentials.__file__).resolve().parents[1]
        assert root in server_dir.parents
