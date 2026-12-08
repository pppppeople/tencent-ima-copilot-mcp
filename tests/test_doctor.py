"""Run both real checks with dummy configuration and an offline MCP boundary."""

import json
import os
import socket
import sys
from types import SimpleNamespace
from unittest.mock import Mock, create_autospec

import pytest

import query_ima


@pytest.fixture
def diagnostic_inputs(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.lower().startswith("ima_") or key.lower() in {"knowledgebaseid", "knowledgebaseids"}:
            monkeypatch.delenv(key)

    path = tmp_path / "private-doctor-config.env"
    path.write_text(
        'IMA_X_IMA_COOKIE="IMA-REFRESH-TOKEN=doctor-test-token"\n'
        "IMA_X_IMA_BKN=doctor-test-key\n"
        "IMA_KNOWLEDGE_BASE_ID=kb-a\n"
        "IMA_KB_ALIASES=handbook=kb-a\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("IMA_ENV_FILE", str(path))
    monkeypatch.setattr(query_ima, "MCP_URL", query_ima.DEFAULT_MCP_URL)

    def forbidden(*args, **kwargs):
        pytest.fail("Diagnostics must not ask IMA or open real connections")

    monkeypatch.setattr(query_ima, "query", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)

    client_factory = create_autospec(query_ima.Client)
    client = client_factory.return_value
    client.__aenter__.return_value = client
    monkeypatch.setattr(query_ima, "Client", client_factory)
    return path, client


def run_cli(monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", ["query_ima.py", *args])
    with pytest.raises(SystemExit) as result:
        query_ima.main()
    return result.value.code, capsys.readouterr()


@pytest.mark.parametrize("config_ok,server_ok", [(True, True), (False, True), (True, False), (False, False)])
def test_doctor_reports_both_checks(monkeypatch, capsys, diagnostic_inputs, config_ok, server_ok):
    path, client = diagnostic_inputs
    selected = "handbook"
    if not config_ok:
        # A path failure must be reported without echoing the supplied path.
        monkeypatch.setenv("IMA_ENV_FILE", str(path.with_suffix(".missing")))
    client.list_tools.return_value = [SimpleNamespace(name="ask")]
    if server_ok:
        client.list_tools.return_value.append(SimpleNamespace(name="ask_with_kb"))

    code, output = run_cli(monkeypatch, capsys, "--doctor", "--kb", selected)

    assert json.loads(output.out) == {
        "ok": config_ok and server_ok,
        "check_config": {"ok": config_ok},
        "check_server": {"ok": server_ok},
    }
    assert not output.err
    for private_text in (str(path.with_suffix("")), "doctor-test-token", "doctor-test-key"):
        assert private_text not in output.out + output.err
    client.list_tools.assert_awaited_once_with()
    client.call_tool.assert_not_called()

    config_code, _ = run_cli(monkeypatch, capsys, "--check-config", "--kb", selected)
    server_code, _ = run_cli(monkeypatch, capsys, "--check-server")
    assert code == (config_code or server_code) == (0 if config_ok and server_ok else 1)


@pytest.mark.parametrize("flag", ["--check-config", "--check-server"])
def test_doctor_rejects_standalone_check_flags(monkeypatch, capsys, flag):
    config_check = Mock()
    server_check = Mock()
    monkeypatch.setattr(query_ima, "check_config", config_check)
    monkeypatch.setattr(query_ima, "check_server", server_check)

    code, output = run_cli(monkeypatch, capsys, "--doctor", flag)

    assert code == 2
    assert not output.out
    assert "--doctor" in output.err and flag in output.err
    config_check.assert_not_called()
    server_check.assert_not_called()
