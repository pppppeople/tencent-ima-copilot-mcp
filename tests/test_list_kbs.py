"""Offline discovery through the MCP and CLI entry points."""

import importlib
import json
import os
import socket
import sys

import pytest
from fastmcp import Client

import query_ima
from src import config


DUMMY_AUTH = {
    "IMA_X_IMA_COOKIE": "discovery-cookie-secret",
    "IMA_X_IMA_BKN": "discovery-bkn-secret",
    "IMA_COOKIES": "discovery-cookies-secret",
    "IMA_USKEY": "discovery-uskey-secret",
    "IMA_CLIENT_ID": "discovery-client-id",
}


@pytest.fixture(autouse=True)
def offline_config(monkeypatch, tmp_path):
    attempts = []

    def deny_network(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("Knowledge base discovery must stay offline")

    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "create_connection"):
        monkeypatch.setattr(socket, name, deny_network)
    for name in ("connect", "connect_ex", "sendto", "sendmsg"):
        if hasattr(socket.socket, name):
            monkeypatch.setattr(socket.socket, name, deny_network)

    for name in tuple(os.environ):
        if name.lower().startswith("ima_") or name.lower() in {
            "knowledgebaseid", "knowledgebaseids",
        }:
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("IMA_RUNTIME_DIR", str(tmp_path / "runtime"))
    for key, value in DUMMY_AUTH.items():
        monkeypatch.setenv(key, value)

    env_file = tmp_path / ".claude/ima/.env"
    monkeypatch.setitem(config.IMAEnvironmentConfig.model_config, "env_file", env_file)
    monkeypatch.setitem(config.AppConfig.model_config, "env_file", env_file)
    yield env_file
    assert attempts == []


@pytest.fixture
def server(monkeypatch):
    # The production server requires a KB on startup. Test an empty loaded
    # configuration at the tool boundary without relaxing that startup check.
    with monkeypatch.context() as startup:
        startup.setenv("IMA_KNOWLEDGE_BASE_ID", "startup-kb")
        startup.setattr(config, "config_manager", config.ConfigManager())
        module = importlib.import_module("ima_server_simple")

    monkeypatch.setattr(module, "config_manager", config.ConfigManager())

    def forbidden(*args, **kwargs):
        pytest.fail("Knowledge base discovery must skip IMA client initialization")

    monkeypatch.setattr(module, "ensure_client_ready", forbidden)
    monkeypatch.setattr(module, "get_config", forbidden)
    return module


@pytest.mark.parametrize(("settings", "expected_ids"), [
    pytest.param({}, [], id="empty"),
    pytest.param({"knowledgeBaseId": " , kb-a, kb-a, "}, ["kb-a"], id="single"),
    pytest.param(
        {"IMA_KNOWLEDGE_BASE_ID": "ignored", "knowledgeBaseIds": "kb-b, kb-a, kb-b"},
        ["kb-b", "kb-a"],
        id="multiple",
    ),
    pytest.param(
        {"IMA_KNOWLEDGE_BASE_IDS": ", , kb-a, nonnumeric-unverified-id, ,"},
        ["kb-a", "nonnumeric-unverified-id"],
        id="invalid-empty-and-unverified-id",
    ),
    pytest.param(
        {"IMA_KNOWLEDGE_BASE_IDS": ", ,", "IMA_KNOWLEDGE_BASE_ID": "kb-a,kb-b"},
        ["kb-a", "kb-b"],
        id="empty-multi-falls-back-to-single-field",
    ),
])
async def test_list_kbs_entry_points(
    server, offline_config, monkeypatch, capsys, settings, expected_ids
):
    offline_config.parent.mkdir(parents=True)
    config_text = "\n".join(
        f'{key}="{value}"' for key, value in (DUMMY_AUTH | settings).items()
    ) + "\n"
    offline_config.write_text(config_text, encoding="utf-8")
    before_env = dict(os.environ)
    expected = {
        "knowledge_bases": [{"id": kb_id, "name": kb_id} for kb_id in expected_ids],
    }

    async with Client(server.mcp) as client:
        result = await client.call_tool("ima_list_kbs", {})
    assert result.structured_content == expected
    assert [json.loads(item.text) for item in result.content] == [expected]
    if expected_ids:
        assert server.config_manager.load_config(auto_generate=False).knowledge_base_ids == expected_ids

    monkeypatch.setattr(sys, "argv", ["query_ima.py", "--list-kbs"])
    with pytest.raises(SystemExit) as exit_result:
        query_ima.main()
    assert exit_result.value.code == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == expected
    for secret in DUMMY_AUTH.values():
        assert secret not in output.out + output.err
    assert dict(os.environ) == before_env
    assert offline_config.read_text(encoding="utf-8") == config_text


def test_list_kbs_reads_environment_without_auth_or_other_app_settings(
    monkeypatch, capsys
):
    for key in DUMMY_AUTH:
        monkeypatch.delenv(key)
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_ID", "env-kb")
    monkeypatch.setenv("IMA_MCP_PORT", "invalid")
    monkeypatch.setattr(sys, "argv", ["query_ima.py", "--list-kbs"])
    with pytest.raises(SystemExit) as exit_result:
        query_ima.main()
    assert exit_result.value.code == 0
    assert json.loads(capsys.readouterr().out) == {
        "knowledge_bases": [{"id": "env-kb", "name": "env-kb"}],
    }


def test_list_kbs_handles_malformed_file_without_echoing_payload(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "malformed.env"
    path.write_text("IMA_X_IMA_COOKIE='discovery-cookie-secret\n", encoding="utf-8")
    monkeypatch.setenv("IMA_ENV_FILE", str(path))
    monkeypatch.setattr(sys, "argv", ["query_ima.py", "--list-kbs"])
    with pytest.raises(SystemExit) as exit_result:
        query_ima.main()
    assert exit_result.value.code == 1
    output = capsys.readouterr()
    assert json.loads(output.out) == {"errors": ["IMA_ENV_FILE 文件格式错误，请检查 dotenv 语法"]}
    assert not output.err
