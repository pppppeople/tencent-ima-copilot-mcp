"""Local-only configuration checks with isolated paths and dummy credentials."""

import json
import os
import socket
import sys
from pathlib import Path

import pytest

import query_ima


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.lower().startswith("ima_") or key.lower() in {
            "knowledgebaseid", "knowledgebaseids",
        }:
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    def forbidden(*args, **kwargs):
        pytest.fail("Configuration checks must not initialize clients or use the network")

    for name in ("_mcp_client", "mcp_transport", "query"):
        monkeypatch.setattr(query_ima, name, forbidden)
    monkeypatch.setattr(query_ima.httpx, "AsyncClient", forbidden)
    monkeypatch.setattr(query_ima.httpx, "Client", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)


def auth(monkeypatch):
    monkeypatch.setenv("IMA_X_IMA_COOKIE", "dummy-cookie-secret")
    monkeypatch.setenv("IMA_X_IMA_BKN", "dummy-bkn-secret")


def run_check(monkeypatch, capsys, *args):
    before_env = dict(os.environ)
    before_files = {p: p.read_bytes() for p in Path.cwd().rglob("*") if p.is_file()}
    monkeypatch.setattr(sys, "argv", ["query_ima.py", "--check-config", *args])
    with pytest.raises(SystemExit) as result:
        query_ima.main()
    output = capsys.readouterr()
    assert not output.err
    assert "dummy-cookie-secret" not in output.out
    assert "dummy-bkn-secret" not in output.out
    assert dict(os.environ) == before_env
    assert {p: p.read_bytes() for p in Path.cwd().rglob("*") if p.is_file()} == before_files
    return result.value.code, json.loads(output.out)


@pytest.mark.parametrize("key,configured", [
    ("IMA_KNOWLEDGE_BASE_ID", "kb-a"),
    ("IMA_KNOWLEDGE_BASE_IDS", "kb-a, kb-b, kb-a"),
    ("knowledgeBaseId", "kb-a"),
    ("knowledgeBaseIds", "kb-a,kb-b"),
    ("IMA_KNOWLEDGE_BASE_ID", "kb-a,kb-b"),
])
def test_environment_only_config(monkeypatch, capsys, key, configured):
    auth(monkeypatch)
    monkeypatch.setenv(key, configured)
    code, payload = run_check(monkeypatch, capsys, "--kb", "kb-a")
    assert code == 0
    assert payload == {"ok": True, "check_config": True, "errors": []}


@pytest.mark.parametrize("explicit", [False, True])
def test_readonly_env_file(tmp_path, monkeypatch, capsys, explicit):
    path = tmp_path / ("chosen.env" if explicit else ".claude/ima/.env")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "IMA_X_IMA_COOKIE=dummy-cookie-secret\nIMA_X_IMA_BKN=dummy-bkn-secret\n"
        "IMA_KNOWLEDGE_BASE_IDS=kb-a,kb-b\n", encoding="utf-8",
    )
    path.chmod(0o400)
    if explicit:
        monkeypatch.setenv("IMA_ENV_FILE", str(path))
    code, payload = run_check(monkeypatch, capsys, "--kb", "kb-b")
    assert code == 0 and payload["ok"]
    assert path.stat().st_mode & 0o777 == 0o400


def test_environment_overrides_file(tmp_path, monkeypatch, capsys):
    path = tmp_path / "auth.env"
    path.write_text("IMA_X_IMA_COOKIE=\nIMA_X_IMA_BKN=\nIMA_KNOWLEDGE_BASE_ID=old\n")
    monkeypatch.setenv("IMA_ENV_FILE", str(path))
    auth(monkeypatch)
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_ID", "new")
    assert run_check(monkeypatch, capsys, "--kb", "new")[0] == 0


@pytest.mark.parametrize("missing", ["IMA_X_IMA_COOKIE", "IMA_X_IMA_BKN", "IMA_KNOWLEDGE_BASE_ID"])
def test_missing_or_blank_required_value(monkeypatch, capsys, missing):
    auth(monkeypatch)
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_ID", "kb-a")
    monkeypatch.setenv(missing, "   ")
    code, payload = run_check(monkeypatch, capsys)
    assert code == 1 and not payload["ok"]
    assert missing in " ".join(payload["errors"])


def test_multi_kb_takes_priority_and_unknown_id_is_redacted(monkeypatch, capsys):
    auth(monkeypatch)
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_ID", "single")
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_IDS", "kb-a,kb-b")
    assert run_check(monkeypatch, capsys, "--kb", "kb-b")[0] == 0
    code, payload = run_check(monkeypatch, capsys, "--kb", "dummy-cookie-secret")
    assert code == 1
    assert "不在当前配置列表" in payload["errors"][0]


def test_alias_config_uses_environment_over_file(tmp_path, monkeypatch, capsys):
    auth(monkeypatch)
    path = tmp_path / "cli.env"
    path.write_text("IMA_KNOWLEDGE_BASE_IDS=kb-a,kb-b\nIMA_KB_ALIASES=手册=kb-a\n", encoding="utf-8")
    monkeypatch.setenv("IMA_ENV_FILE", str(path))
    assert run_check(monkeypatch, capsys, "--kb", "手册")[0] == 0
    monkeypatch.setenv("IMA_KB_ALIASES", "guide=kb-b")
    assert run_check(monkeypatch, capsys, "--kb", "guide")[0] == 0
    assert run_check(monkeypatch, capsys, "--kb", "手册")[0] == 1


@pytest.mark.parametrize("mapping,selected,error", [
    ("guide=kb-a", "unknown", "未定义为别名"),
    ("guide=kb-single", "guide", "映射目标 ID 不在当前配置列表内"),
    ("guide=kb-a, guide =kb-b", "kb-a", "重名别名"),
    ("guide", "guide", "格式错误"),
    ("=kb-a", "guide", "格式错误"),
    ("guide=", "guide", "格式错误"),
    ("guide==kb-a", "guide", "格式错误"),
    ("guide=kb-a,", "guide", "格式错误"),
])
def test_cli_alias_validation_is_local(monkeypatch, capsys, mapping, selected, error):
    auth(monkeypatch)
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_ID", "kb-single")
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_IDS", "kb-a,kb-b")
    monkeypatch.setenv("IMA_KB_ALIASES", mapping)

    code, check = run_check(monkeypatch, capsys, "--kb", selected)
    assert code == 1 and not check["ok"]
    assert error in check["errors"][0]
    if error != "未定义为别名":
        assert run_check(monkeypatch, capsys)[0] == 1

    monkeypatch.setattr(sys, "argv", ["query_ima.py", "测试问题", "--kb", selected])
    with pytest.raises(SystemExit) as result:
        query_ima.main()
    assert result.value.code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error_category"] == "validation"
    assert payload["error"] == check["errors"][0]


@pytest.mark.parametrize("kind", ["missing", "directory", "invalid-utf8", "malformed", "unreadable", "empty"])
def test_bad_explicit_file(tmp_path, monkeypatch, capsys, kind):
    path = tmp_path / "auth.env"
    if kind == "directory":
        path.mkdir()
    elif kind == "invalid-utf8":
        path.write_bytes(b"\xff")
    elif kind == "malformed":
        path.write_text("IMA_X_IMA_COOKIE='dummy-cookie-secret\n")
    elif kind == "unreadable":
        original = Path.read_text

        def denied(self, *args, **kwargs):
            if self == path:
                raise PermissionError("dummy-cookie-secret")
            return original(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", denied)
    monkeypatch.setenv("IMA_ENV_FILE", "" if kind == "empty" else str(path))
    auth(monkeypatch)
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_ID", "kb-a")
    code, payload = run_check(monkeypatch, capsys)
    assert code == 1 and not payload["ok"]
    assert "IMA_ENV_FILE" in payload["errors"][0]


def test_no_implicit_working_directory_env(tmp_path, monkeypatch, capsys):
    (tmp_path / ".env").write_text(
        "IMA_X_IMA_COOKIE=dummy-cookie-secret\nIMA_X_IMA_BKN=dummy-bkn-secret\n"
        "IMA_KNOWLEDGE_BASE_ID=kb-a\n"
    )
    assert run_check(monkeypatch, capsys)[0] == 1


def test_question_remains_required_without_check(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["query_ima.py"])
    with pytest.raises(SystemExit) as result:
        query_ima.main()
    assert result.value.code == 2
    assert "question" in capsys.readouterr().err
