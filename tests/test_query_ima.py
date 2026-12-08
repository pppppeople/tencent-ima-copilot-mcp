import sys
from io import StringIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastmcp.client.transports import StreamableHttpTransport

import query_ima
from query_ima import content_to_text, mcp_transport


def test_content_to_text_joins_text_items_only():
    result = SimpleNamespace(
        content=[
            SimpleNamespace(text="first"),
            SimpleNamespace(text=None),
            SimpleNamespace(text="second"),
        ]
    )

    assert content_to_text(result) == "first\n\nsecond"


def test_content_to_text_handles_empty_result():
    assert content_to_text(SimpleNamespace(content=[])) == ""


def test_loopback_mcp_transport_disables_environment_proxy(monkeypatch):
    captured = {}
    sentinel = object()

    def fake_async_client(**kwargs):
        captured.update(kwargs)
        return sentinel

    monkeypatch.setattr(query_ima.httpx, "AsyncClient", fake_async_client)
    transport = mcp_transport("http://127.0.0.1:8081/mcp")

    assert isinstance(transport, StreamableHttpTransport)
    assert transport.httpx_client_factory(timeout=10) is sentinel
    assert captured == {
        "follow_redirects": True,
        "timeout": 10,
        "trust_env": False,
    }


def test_remote_mcp_transport_preserves_default_proxy_behavior():
    url = "https://mcp.example.com/mcp"

    assert mcp_transport(url) == url


@pytest.mark.parametrize("stdin", ["", " \n\t\n"])
def test_cli_rejects_blank_stdin(monkeypatch, capsys, stdin):
    ask = AsyncMock()
    monkeypatch.setattr(query_ima, "query", ask)
    monkeypatch.setattr(sys, "argv", ["ima-query", "-"])
    monkeypatch.setattr(sys, "stdin", StringIO(stdin))

    with pytest.raises(SystemExit) as exited:
        query_ima.main()

    assert exited.value.code == 2
    assert "标准输入为空" in capsys.readouterr().err
    ask.assert_not_called()


@pytest.mark.parametrize("arguments", [["-", "额外问题"], ["额外问题", "-"]])
def test_cli_rejects_stdin_with_positional_question(monkeypatch, capsys, arguments):
    ask = AsyncMock()
    monkeypatch.setattr(query_ima, "query", ask)
    monkeypatch.setattr(sys, "argv", ["ima-query", *arguments])
    stdin = StringIO("标准输入中的问题\n")
    monkeypatch.setattr(sys, "stdin", stdin)

    with pytest.raises(SystemExit) as exited:
        query_ima.main()

    assert exited.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err
    assert stdin.tell() == 0
    ask.assert_not_called()
