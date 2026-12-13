import json
import subprocess
import sys
from io import BytesIO, StringIO, TextIOWrapper
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastmcp.client.transports import StreamableHttpTransport
from mcp import McpError
from mcp.types import ErrorData

import query_ima
from query_ima import content_to_text, mcp_transport


def test_self_test_runs_without_config_or_http(tmp_path):
    # Both the IMA CLI and FastMCP could otherwise find this working-directory file.
    (tmp_path / ".env").write_text("IMA_X_IMA_COOKIE=synthetic-unused\n", encoding="utf-8")
    script = Path(query_ima.__file__).resolve()
    runner = """
import os
import runpy
import sys
from pathlib import Path
from unittest.mock import patch

import aiohttp
import httpx


def guard_io(event, args):
    if event == "open" and isinstance(args[0], str) and Path(args[0]).name == ".env":
        raise AssertionError("self-test tried to open dotenv")
    if event in {"socket.connect", "socket.getaddrinfo", "socket.bind"}:
        raise AssertionError("self-test attempted network I/O")


read_env = type(os.environ).__getitem__


def guard_env(environ, name):
    if name.upper().startswith(("IMA_", "FASTMCP_")):
        raise AssertionError("self-test tried to read configuration from the environment")
    return read_env(environ, name)


sys.addaudithook(guard_io)
script = sys.argv[1]
sys.path.insert(0, str(Path(script).parent))
sys.argv = [script, "--self-test"]
with (
    patch.object(type(os.environ), "__getitem__", guard_env),
    patch.object(aiohttp.ClientSession, "_request", side_effect=AssertionError("aiohttp")),
    patch.object(httpx.AsyncClient, "send", side_effect=AssertionError("async httpx")),
    patch.object(httpx.Client, "send", side_effect=AssertionError("sync httpx")),
):
    try:
        runpy.run_path(script, run_name="__main__")
    except SystemExit as exc:
        assert exc.code == 0
    else:
        raise AssertionError("self-test did not exit")
    assert "fastmcp" not in sys.modules
    assert "src.config" not in sys.modules
    aiohttp.ClientSession._request.assert_not_called()
    httpx.AsyncClient.send.assert_not_called()
    httpx.Client.send.assert_not_called()
"""
    result = subprocess.run(
        [sys.executable, "-c", runner, str(script)],
        cwd=tmp_path,
        env={"HOME": str(tmp_path), "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stderr == ""
    lines = result.stdout.splitlines()
    assert len(lines) == 9
    assert all(line.startswith("PASS ") for line in lines[:-1])
    assert lines[-1] == "Self-test: 8 passed, 0 failed"


def test_self_test_reports_failure_and_continues(monkeypatch, capsys):
    broken = AsyncMock(side_effect=query_ima._SelfTestFailure("synthetic failing case"))
    monkeypatch.setattr(query_ima, "_self_test_sse_utf8", broken)
    monkeypatch.setattr(sys, "argv", ["query_ima.py", "--self-test"])

    with pytest.raises(SystemExit) as result:
        query_ima.main()

    assert result.value.code == 1
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 9
    assert lines[2] == "FAIL SSE split UTF-8: synthetic failing case"
    assert lines[-2] == "PASS CLI JSON and exit codes"
    assert lines[-1] == "Self-test: 7 passed, 1 failed"


@pytest.mark.parametrize("argument", ["question", "--check-config", "--timeout=30"])
def test_self_test_rejects_other_modes_and_query_arguments(monkeypatch, capsys, argument):
    self_test = AsyncMock()
    monkeypatch.setattr(query_ima, "_run_self_test", self_test)
    monkeypatch.setattr(sys, "argv", ["query_ima.py", "--self-test", argument])
    with pytest.raises(SystemExit) as result:
        query_ima.main()
    assert result.value.code == 2
    assert "--self-test" in capsys.readouterr().err
    self_test.assert_not_called()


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


@pytest.mark.parametrize("mode", ["full", "references_first"])
def test_query_payload_audits_legacy_references_without_rewriting_them(mode):
    references = [
        {"title": "旧资料甲", "source_id": "first", "url": "  ", "order": 1},
        {"url": "https://example.test/second", "order": 2},
    ]
    payload = query_ima._query_payload("test", output_mode=mode, structured={
        "ok": True, "status": "complete", "references": references,
        "reference_count": 2, "reference_status": "present",
    })
    assert payload["ok"] is True
    assert payload["references"] == [
        {"title": "旧资料甲", "source_id": "first", "url": "  ", "order": 1},
        {"url": "https://example.test/second", "order": 2},
    ]
    assert payload["reference_quality"] == "incomplete"
    assert payload["missing_reference_fields"] == ["title", "source_id", "url"]
    if mode == "references_first":
        assert payload["reference_count"] == 2 and payload["reference_status"] == "present"
    else:
        assert "reference_count" not in payload and "reference_status" not in payload


QUERY_EXCEPTION_CASES = pytest.mark.parametrize(
    "category, status, make_error",
    [
        (
            "http_status",
            503,
            lambda secret: httpx.HTTPStatusError(
                secret,
                request=httpx.Request("POST", "https://example.test/mcp"),
                response=httpx.Response(503),
            ),
        ),
        ("timeout", 408, lambda secret: McpError(ErrorData(code=408, message=secret))),
        ("timeout", None, httpx.ReadTimeout),
        ("network", None, httpx.ConnectError),
        ("RuntimeError", None, RuntimeError),
    ],
)


@pytest.mark.parametrize("mode", [[], ["--answer-only"], ["--references-only"]])
@QUERY_EXCEPTION_CASES
def test_cli_query_exception_omits_credentials(
    monkeypatch, capsys, mode, category, status, make_error
):
    secret = "sentinel-fake-query-token"
    ask = AsyncMock(side_effect=make_error(secret))
    monkeypatch.setattr(query_ima, "query", ask)
    monkeypatch.setattr(sys, "argv", ["ima-query", "测试问题", *mode])

    with pytest.raises(SystemExit) as exited:
        query_ima.main()

    assert exited.value.code == 1
    ask.assert_awaited_once()
    captured = capsys.readouterr()
    assert secret not in captured.err
    assert secret not in captured.out
    summary = category if status is None else f"{category} (HTTP {status})"
    if mode == ["--answer-only"]:
        assert captured.err.strip() == f"问答调用异常：{summary}"
        assert captured.out == ""
    else:
        assert captured.err == ""
        payload = json.loads(captured.out)
        assert payload["ok"] is False
        assert payload["error_category"] == category
        assert payload["error"] == summary
        assert payload.get("http_status") == status
        assert payload["reference_quality"] == "absent"
        assert payload["missing_reference_fields"] == []
        if mode == ["--references-only"]:
            assert payload["references"] == []
            assert "answer" not in payload


@pytest.mark.parametrize("mode", [[], ["--references-first"]])
@QUERY_EXCEPTION_CASES
def test_cli_compare_exception_omits_credentials(
    monkeypatch, capsys, mode, category, status, make_error
):
    secret = "sentinel-fake-compare-token"
    ask = AsyncMock(side_effect=make_error(secret))
    monkeypatch.setattr(query_ima, "query", ask)
    monkeypatch.setattr(
        sys, "argv", ["ima-query", "对照问题", "--compare-kbs", "kb-a", *mode]
    )

    with pytest.raises(SystemExit) as exited:
        query_ima.main()

    assert exited.value.code == 2
    ask.assert_awaited_once()
    captured = capsys.readouterr()
    assert captured.err == ""
    assert secret not in captured.out
    payload = json.loads(captured.out)
    assert payload["ok"] is False
    (result,) = payload["results"]
    assert result["knowledge_base_id"] == "kb-a"
    assert result["error_category"] == category
    assert result["reference_quality"] == "absent"
    assert result["missing_reference_fields"] == []
    summary = category if status is None else f"{category} (HTTP {status})"
    assert result["error"] == summary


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


@pytest.mark.parametrize("errors", ["strict", "surrogateescape"])
def test_cli_rejects_undecodable_stdin(monkeypatch, capsys, errors):
    ask = AsyncMock()
    monkeypatch.setattr(query_ima, "query", ask)
    monkeypatch.setattr(sys, "argv", ["ima-query", "-"])

    with TextIOWrapper(BytesIO(b"\xff\n"), encoding="utf-8", errors=errors) as stdin:
        monkeypatch.setattr(sys, "stdin", stdin)
        with pytest.raises(SystemExit) as exited:
            query_ima.main()

    assert exited.value.code == 2
    diagnostic = capsys.readouterr()
    assert diagnostic.out == ""
    assert "无法读取标准输入" in diagnostic.err
    assert "Traceback" not in diagnostic.err
    ask.assert_not_called()


def test_cli_reports_failed_stdin_read_without_exception_text(monkeypatch, capsys):
    class BrokenInput(StringIO):
        def read(self):
            raise OSError("synthetic private path")

    ask = AsyncMock()
    monkeypatch.setattr(query_ima, "query", ask)
    monkeypatch.setattr(sys, "argv", ["ima-query", "-"])
    monkeypatch.setattr(sys, "stdin", BrokenInput())

    with pytest.raises(SystemExit) as exited:
        query_ima.main()

    assert exited.value.code == 2
    diagnostic = capsys.readouterr()
    assert diagnostic.out == ""
    assert "无法读取标准输入" in diagnostic.err
    assert "synthetic private path" not in diagnostic.err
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
