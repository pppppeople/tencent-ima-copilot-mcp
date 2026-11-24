"""Exercise the MCP probe over an in-memory HTTP transport."""

import asyncio
import json
import socket
import sys

import httpx
import pytest

import query_ima


DEFAULT_URL = "http://127.0.0.1:8081/mcp"
REQUIRED_TOOLS = ("ask", "ask_with_kb")
SUCCESS_MESSAGE = "MCP 服务正常，IMA 上游认证及问答能力未验证"


@pytest.fixture(autouse=True)
def isolate_probe(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("The probe must not query IMA, load its config or open sockets")

    monkeypatch.setattr(query_ima, "MCP_URL", query_ima.DEFAULT_MCP_URL)
    monkeypatch.setattr(query_ima, "check_config", forbidden)
    monkeypatch.setattr(query_ima, "query", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)


@pytest.fixture
def mock_http(monkeypatch):
    async_client = httpx.AsyncClient

    def install(handler):
        def client_factory(**kwargs):
            assert kwargs["trust_env"] is False
            assert kwargs["follow_redirects"] is False
            return async_client(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(query_ima.httpx, "AsyncClient", client_factory)

    return install


def run_check(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["query_ima.py", "--check-server"])
    with pytest.raises(SystemExit) as result:
        query_ima.main()
    return result.value.code, json.loads(capsys.readouterr().out)


def mcp_response(message, names=REQUIRED_TOOLS):
    method = message["method"]
    if method == "notifications/initialized":
        return httpx.Response(202)
    if method == "initialize":
        result = {
            "protocolVersion": message["params"]["protocolVersion"],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "test-mcp", "version": "1.0"},
        }
    else:
        assert method == "tools/list"
        result = {
            "tools": [
                {"name": name, "inputSchema": {"type": "object"}} for name in names
            ]
        }
    return httpx.Response(
        200, json={"jsonrpc": "2.0", "id": message["id"], "result": result}
    )


@pytest.mark.parametrize(
    "custom_url", [None, "http://localhost:8082/mcp", "http://[::1]:8082/mcp"]
)
def test_check_server_initializes_and_lists_without_calling_tools(
    custom_url, monkeypatch, capsys, mock_http
):
    if custom_url:
        monkeypatch.setattr(query_ima, "MCP_URL", custom_url)
    methods = []

    def respond(request):
        assert request.method == "POST"
        assert str(request.url) == (custom_url or DEFAULT_URL)
        assert "authorization" not in request.headers
        assert "cookie" not in request.headers
        message = json.loads(request.content)
        methods.append(message["method"])
        return mcp_response(message)

    mock_http(respond)

    assert run_check(monkeypatch, capsys) == (
        0,
        {"ok": True, "check_server": True, "message": SUCCESS_MESSAGE},
    )
    assert methods == ["initialize", "notifications/initialized", "tools/list"]


@pytest.mark.parametrize("missing", REQUIRED_TOOLS)
def test_check_server_requires_both_tools(missing, monkeypatch, capsys, mock_http):
    names = [name for name in REQUIRED_TOOLS if name != missing]

    def respond(request):
        return mcp_response(json.loads(request.content), names)

    mock_http(respond)

    assert run_check(monkeypatch, capsys) == (
        1,
        {"ok": False, "check_server": True, "error": f"MCP 工具列表缺少：{missing}"},
    )


@pytest.mark.parametrize(
    "url",
    [
        "https://mcp.example.com/mcp",
        "http://127.0.0.1.example.com/mcp",
        "http://name:dummy-secret@localhost/mcp",
        "file://localhost/mcp",
        "http://[::1",
    ],
)
def test_check_server_rejects_invalid_targets_before_http(
    url, monkeypatch, capsys, mock_http
):
    monkeypatch.setattr(query_ima, "MCP_URL", url)

    def respond(request):
        pytest.fail("An invalid probe URL must never reach HTTP")

    mock_http(respond)

    assert run_check(monkeypatch, capsys) == (
        1,
        {
            "ok": False,
            "check_server": True,
            "error": "IMA_MCP_URL 必须是无认证信息的 HTTP(S) 回环地址",
        },
    )


def test_check_server_does_not_follow_redirects(monkeypatch, capsys, mock_http):
    urls = []

    def respond(request):
        urls.append(str(request.url))
        return httpx.Response(307, headers={"location": "https://mcp.example.com/mcp"})

    mock_http(respond)

    assert run_check(monkeypatch, capsys) == (
        1,
        {
            "ok": False,
            "check_server": True,
            "error": "MCP 初始化或 tools/list 失败，请检查本地服务和 IMA_MCP_URL",
        },
    )
    assert urls == [DEFAULT_URL]


@pytest.mark.parametrize("stalled_method", ["initialize", "tools/list"])
def test_check_server_times_out(stalled_method, monkeypatch, capsys, mock_http):
    assert query_ima.SERVER_CHECK_TIMEOUT == 3.0
    monkeypatch.setattr(query_ima, "SERVER_CHECK_TIMEOUT", 0.1)
    methods = []

    async def respond(request):
        message = json.loads(request.content)
        method = message["method"]
        methods.append(method)
        if method == stalled_method:
            await asyncio.Event().wait()
        return mcp_response(message)

    mock_http(respond)

    assert run_check(monkeypatch, capsys) == (
        1,
        {"ok": False, "check_server": True, "error": "MCP 本地连通性探测超时"},
    )
    assert stalled_method in methods
