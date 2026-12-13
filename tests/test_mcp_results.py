"""Exercise the actual in-memory FastMCP boundary and CLI result contract."""

import asyncio
import importlib
import json
import socket
import sys
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from fastmcp import Client

import query_ima
from src.ima_client import IMAAPIClient
from src.models import (
    AnswerResult,
    IMAConfig,
    KnowledgeBaseMessage,
    MediaInfo,
    MessageType,
    QueryMetrics,
    RetryEvent,
    SSEParseDiagnostics,
    TextMessage,
)


@pytest.fixture
def server(monkeypatch, tmp_path):
    from src import config

    monkeypatch.setenv("IMA_ENV_FILE", str(tmp_path / "absent.env"))
    monkeypatch.setenv("IMA_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("IMA_X_IMA_COOKIE", "test-cookie")
    monkeypatch.setenv("IMA_X_IMA_BKN", "test-bkn")
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_ID", "test-kb")
    monkeypatch.setattr(config, "config_manager", config.ConfigManager())
    module = importlib.import_module("ima_server_simple")
    client = IMAAPIClient(IMAConfig(
        x_ima_cookie="test-cookie", x_ima_bkn="test-bkn",
        knowledge_base_id="test-kb", client_id="test-client",
    ))
    monkeypatch.setattr(module, "ima_client", client)
    monkeypatch.setattr(module, "ensure_client_ready", AsyncMock(return_value=True))
    return module


@pytest.fixture
def offline_server(monkeypatch, server):
    attempts = []

    def deny_network(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("Network access is forbidden in the MCP output tests")

    monkeypatch.setattr(socket, "getaddrinfo", deny_network)
    monkeypatch.setattr(socket.socket, "connect", deny_network)
    monkeypatch.setattr(socket.socket, "connect_ex", deny_network)
    monkeypatch.setattr(query_ima, "mcp_transport", lambda url: server.mcp)
    yield server
    assert attempts == []


def answer(status="complete", category=None, *, source_ids=("test-ref",), with_text=True):
    messages = []
    if with_text:
        messages.append(TextMessage(
            type=MessageType.TEXT, content="第一行\n\n第二行。", text="第一行\n\n第二行。",
        ))
    if source_ids:
        messages.append(KnowledgeBaseMessage(type=MessageType.KNOWLEDGE_BASE, medias=[
            MediaInfo(id=source_id, type=1, title="合成资料", introduction="合成简介")
            for source_id in source_ids
        ]))
    return AnswerResult(
        status=status,
        messages=messages,
        truncated=status == "partial", error_category=category,
        error="回答已截断，未完整接收" if status == "partial" else ("合成失败" if status == "failed" else None),
    )


@pytest.mark.parametrize("tool, params", [
    ("ask", {"question": "test"}),
    ("ask_with_kb", {"question": "test", "knowledge_base_id": "test-kb"}),
])
async def test_output_modes_keep_full_result_and_references(offline_server, monkeypatch, tool, params):
    limit = offline_server.ANSWER_PREVIEW_MAX_CHARS
    body = "答" * limit + "末尾"
    parsed = answer(source_ids=("first", "second", "first"), with_text=False)
    parsed.messages.append(TextMessage(type=MessageType.TEXT, content=body, text=body))
    monkeypatch.setattr(offline_server.ima_client, "ask_question_complete", AsyncMock(return_value=parsed))

    async with Client(offline_server.mcp) as client:
        default = await client.call_tool(tool, params)
        full = await client.call_tool(tool, {**params, "output_mode": "full"})
        compact = await client.call_tool(tool, {**params, "output_mode": "references_first"})

    assert full.structured_content == default.structured_content
    assert full.content == default.content
    assert [item.text for item in full.content] == [
        body,
        "### 📚 参考资料\n\n" + "".join(
            f"{order}. **合成资料**\n   > 合成简介\n\n" for order in range(1, 4)
        ),
    ]
    assert "output_limited" not in full.structured_content
    assert compact.structured_content == {**full.structured_content, "output_limited": True}
    assert compact.structured_content["reference_count"] == 2
    assert [item.text for item in compact.content] == [body[:limit - 1] + "…"]
    assert not compact.is_error and compact.structured_content["status"] == "complete"
    assert compact.structured_content["truncated"] is False


@pytest.mark.parametrize("output_limited", [False, True])
async def test_references_first_distinguishes_network_truncation(
    offline_server, monkeypatch, output_limited,
):
    limit = offline_server.ANSWER_PREVIEW_MAX_CHARS
    body = "答" * limit if output_limited else "已有回答"
    suffix = "\n\n[截断] 回答未完整接收（network）。"

    async def interrupted_stream(*args, **kwargs):
        yield TextMessage(type=MessageType.TEXT, content=body, text=body)
        raise aiohttp.ClientConnectionError("synthetic disconnect")

    ima = offline_server.ima_client
    monkeypatch.setattr(ima, "init_session", AsyncMock(return_value="test-session"))
    monkeypatch.setattr(ima, "_ask_question_once", interrupted_stream)
    payload = await query_ima.query("test", output_mode="references_first")

    assert payload["ok"] is False and payload["status"] == "partial"
    assert payload["error_category"] == "network" and payload["truncated"] is True
    assert payload["output_limited"] is output_limited
    expected_body = body[:limit - len(suffix) - 1] + "…" if output_limited else body
    assert payload["answer"] == expected_body + suffix


async def test_references_first_keeps_failed_result_metadata(offline_server, monkeypatch):
    limit = offline_server.ANSWER_PREVIEW_MAX_CHARS
    parsed = answer("failed", "parse", with_text=False)
    parsed.error = "合成错误" * limit
    parsed.diagnostics = SSEParseDiagnostics(
        frames_total=1, frames_invalid=1, last_event="invalid_json",
        invalid_frames=[{"frame_index": 1, "reason": "invalid_json"}],
    )
    parsed.metrics = QueryMetrics(queue_ms=8, total_ms=40, first_text_ms=None, retry_count=0)
    monkeypatch.setattr(offline_server.ima_client, "ask_question_complete", AsyncMock(return_value=parsed))

    async with Client(offline_server.mcp) as client:
        params = {"question": "test"}
        full = await client.call_tool("ask", params, raise_on_error=False)
        compact = await client.call_tool(
            "ask", {**params, "output_mode": "references_first"}, raise_on_error=False,
        )
    assert full.is_error and compact.is_error
    assert compact.structured_content == {**full.structured_content, "output_limited": True}
    assert [item.text for item in compact.content] == [parsed.error[:limit - 1] + "…"]

    payload = await query_ima.query("test", output_mode="references_first")
    for key, value in compact.structured_content.items():
        assert payload[key] == value
    assert payload["diagnostics"]["invalid_frames"] == [
        {"frame_index": 1, "reason": "invalid_json"},
    ]


async def test_references_first_keeps_validation_metadata(offline_server):
    async with Client(offline_server.mcp) as client:
        result = await client.call_tool(
            "ask", {"question": "", "output_mode": "references_first"}, raise_on_error=False,
        )
    assert result.is_error
    assert result.structured_content["status"] == "failed"
    assert result.structured_content["error_category"] == "validation"
    assert result.structured_content["error"] == "问题不能为空"
    assert result.structured_content["output_limited"] is False
    assert result.structured_content["truncated"] is False


async def test_mcp_rejects_unknown_output_mode(offline_server):
    async with Client(offline_server.mcp) as client:
        result = await client.call_tool(
            "ask", {"question": "test", "output_mode": "unknown"}, raise_on_error=False,
        )
    assert result.is_error and "output_mode" in result.content[0].text
    offline_server.ensure_client_ready.assert_not_awaited()


@pytest.mark.parametrize("mode", [None, "--references-first", "--answer-only"])
@pytest.mark.parametrize("selected_kb", ["test-kb", "handbook"])
def test_cli_output_mode(offline_server, monkeypatch, capsys, tmp_path, mode, selected_kb):
    env_file = tmp_path / "cli.env"
    env_file.write_text("IMA_KNOWLEDGE_BASE_IDS=test-kb\n")
    monkeypatch.setenv("IMA_ENV_FILE", str(env_file))
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_IDS", "test-kb")
    monkeypatch.setenv("IMA_KB_ALIASES", "handbook=test-kb")
    parsed = answer()
    parsed.metrics = QueryMetrics(queue_ms=0, total_ms=1050, first_text_ms=1040, retry_count=1)
    parsed.retry_events = [RetryEvent(attempt=2, error_category="network", delay_ms=1000)]
    ask = AsyncMock(return_value=parsed)
    monkeypatch.setattr(offline_server.ima_client, "ask_question_complete", ask)
    args = ["ima-query", "test", "--kb", selected_kb]
    if mode is not None:
        args.append(mode)
    monkeypatch.setattr(sys, "argv", args)

    with pytest.raises(SystemExit) as exited:
        query_ima.main()
    assert exited.value.code == 0
    ask.assert_awaited_once_with("test", timeout=300, knowledge_base_id="test-kb")

    captured = capsys.readouterr()
    assert captured.err == ""
    if mode == "--answer-only":
        assert captured.out == "第一行\n\n第二行。\n"
        return

    expected = {
        "ok": True, "question": "test", "answer": "第一行\n\n第二行。",
        "request_id": parsed.request_id,
        "status": "complete", "truncated": False, "error_category": None,
        "error_stage": None,
        "retryable": False, "recovery_action": None, "suggested_action": None,
        "references": [{"title": "合成资料", "source_id": "test-ref", "url": None, "order": 1}],
        "reference_quality": "incomplete", "missing_reference_fields": ["url"],
        "metrics": parsed.metrics.model_dump(),
        "retry_events": [{"attempt": 2, "error_category": "network", "delay_ms": 1000}],
    }
    if mode == "--references-first":
        expected.update(output_limited=False, reference_count=1, reference_status="present")
    else:
        expected["answer"] += "\n\n### 📚 参考资料\n\n1. **合成资料**\n   > 合成简介"
    assert captured.out == json.dumps(expected, ensure_ascii=False) + "\n"


def test_cli_stdin_matches_positional_question(offline_server, monkeypatch, capsys, tmp_path):
    question = "  总结处理流程。\n\n列出审批步骤。\n"
    env_file = tmp_path / "cli.env"
    env_file.write_text("IMA_KNOWLEDGE_BASE_IDS=test-kb\n")
    monkeypatch.setenv("IMA_ENV_FILE", str(env_file))
    monkeypatch.setenv("IMA_KB_ALIASES", "handbook=test-kb")
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_IDS", "test-kb")
    ask = AsyncMock(return_value=answer())
    monkeypatch.setattr(offline_server.ima_client, "ask_question_complete", ask)
    options = ["--kb", "handbook", "--timeout", "12.5", "--references-first"]

    def run_cli(argument):
        monkeypatch.setattr(sys, "argv", ["ima-query", argument, *options])
        with pytest.raises(SystemExit) as exited:
            query_ima.main()
        assert exited.value.code == 0
        captured = capsys.readouterr()
        assert captured.err == ""
        ask.assert_awaited_once_with(question, timeout=12.5, knowledge_base_id="test-kb")
        ask.reset_mock()
        return json.loads(captured.out)

    positional = run_cli(question)
    monkeypatch.setattr(sys, "stdin", StringIO(question))
    assert run_cli("-") == positional
    assert positional["question"] == question


@pytest.mark.parametrize(
    "status, truncated, diagnostic",
    [
        pytest.param("failed", False, "合成失败", id="failed"),
        pytest.param("partial", False, "警告", id="partial-status"),
        pytest.param("complete", True, "警告", id="truncated-flag"),
    ],
)
def test_cli_answer_only_suppresses_incomplete_body(
    offline_server, monkeypatch, capsys, status, truncated, diagnostic,
):
    parsed = answer(status, "network" if status != "complete" else None)
    parsed.truncated = truncated
    ask = AsyncMock(return_value=parsed)
    monkeypatch.setattr(offline_server.ima_client, "ask_question_complete", ask)
    monkeypatch.setattr(sys, "argv", ["ima-query", "测试问题", "--answer-only"])

    with pytest.raises(SystemExit) as exited:
        query_ima.main()

    assert exited.value.code == 2
    ask.assert_awaited_once()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert diagnostic in captured.err
    assert "第一行" not in captured.err


@pytest.mark.parametrize(
    "status, source_ids, expected_ids, exit_code",
    [
        ("complete", ("first", "second", "first"), ["first", "second"], 0),
        ("complete", (), [], 0),
        ("partial", (), [], 2),
        ("failed", ("first",), ["first"], 2),
    ],
)
def test_cli_references_only_matches_references_first(
    offline_server, monkeypatch, capsys, status, source_ids, expected_ids, exit_code,
):
    parsed = answer(status, source_ids=source_ids, with_text=status != "failed")
    ask = AsyncMock(return_value=parsed)
    monkeypatch.setattr(offline_server.ima_client, "ask_question_complete", ask)

    def run_cli(mode):
        monkeypatch.setattr(sys, "argv", ["ima-query", "测试问题", mode])
        with pytest.raises(SystemExit) as exited:
            query_ima.main()
        assert exited.value.code == exit_code
        captured = capsys.readouterr()
        assert captured.err == ""
        return json.loads(captured.out)

    preview = run_cli("--references-first")
    sources = run_cli("--references-only")
    assert sources == {
        key: value for key, value in preview.items() if key not in ("answer", "output_limited")
    }
    assert [ref["source_id"] for ref in sources["references"]] == expected_ids
    assert [ref["order"] for ref in sources["references"]] == list(range(1, len(expected_ids) + 1))
    assert sources["reference_count"] == len(expected_ids)
    assert sources["reference_status"] == ("present" if expected_ids else "absent")
    assert sources["reference_quality"] == ("incomplete" if expected_ids else "absent")
    assert sources["missing_reference_fields"] == (["url"] if expected_ids else [])
    assert sources["status"] == status
    assert sources["truncated"] is (status == "partial")


@pytest.mark.parametrize("conflict", [
    ["--answer-only"], ["--references-first"], ["--save-md", "answer.md"],
    ["--compare-kbs", "test-kb"], ["--check-config"], ["--check-server"],
    ["--doctor"], ["--list-kbs"],
])
def test_cli_references_only_rejects_conflicting_flags(monkeypatch, capsys, conflict):
    monkeypatch.setattr(sys, "argv", ["ima-query", "测试问题", "--references-only", *conflict])

    with pytest.raises(SystemExit) as exited:
        query_ima.main()

    assert exited.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "--references-only" in captured.err
    assert conflict[0] in captured.err


@pytest.mark.parametrize(
    "mode", [[], ["--answer-only"], ["--references-only"]], ids=["json", "text", "references"],
)
def test_cli_transport_exception_preserves_exit_code(offline_server, monkeypatch, capsys, mode):
    def fail_transport(url):
        raise ConnectionError("模拟连接失败")

    monkeypatch.setattr(query_ima, "mcp_transport", fail_transport)
    monkeypatch.setattr(sys, "argv", ["ima-query", "测试问题", *mode])

    with pytest.raises(SystemExit) as exited:
        query_ima.main()

    assert exited.value.code == 1
    captured = capsys.readouterr()
    if mode == ["--answer-only"]:
        assert captured.out == ""
        assert captured.err.strip() == "问答调用异常：ConnectionError"
    elif mode == ["--references-only"]:
        assert captured.err == ""
        payload = json.loads(captured.out)
        assert payload["error"] == "ConnectionError"
        assert payload["error_category"] == "ConnectionError"
        assert payload["status"] == "failed"
        assert payload["truncated"] is False
        assert payload["reference_status"] == "absent"
        assert payload["reference_count"] == 0
        assert payload["reference_quality"] == "absent"
        assert payload["missing_reference_fields"] == []
        assert payload["references"] == []
        assert "answer" not in payload
    else:
        assert captured.err == ""
        assert json.loads(captured.out) == {
            "ok": False, "question": "测试问题", "answer": "",
            "request_id": None,
            "error_stage": None, "error": "ConnectionError",
            "error_category": "ConnectionError",
            "reference_quality": "absent", "missing_reference_fields": [],
        }


@pytest.mark.parametrize(
    "status, category, save, exit_code",
    [
        pytest.param("complete", None, True, 0, id="complete"),
        pytest.param("partial", "timeout", True, 2, id="partial"),
        pytest.param("failed", "response", True, 2, id="failed"),
        pytest.param("complete", None, False, 0, id="no-save-option"),
    ],
)
def test_cli_markdown_export(
    offline_server, monkeypatch, capsys, tmp_path, status, category, save, exit_code
):
    monkeypatch.chdir(tmp_path)
    parsed = answer(status, category, with_text=status != "failed")
    ask = AsyncMock(return_value=parsed)
    monkeypatch.setattr(offline_server.ima_client, "ask_question_complete", ask)
    output = tmp_path / "回答.md"
    args = ["ima-query", "测试问题"]
    if save:
        args.extend(["--save-md", output.name])
    monkeypatch.setattr(sys, "argv", args)
    before = set(tmp_path.iterdir())

    with pytest.raises(SystemExit) as exited:
        query_ima.main()

    assert exited.value.code == exit_code
    ask.assert_awaited_once()
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["status"] == status
    assert captured.err == ""
    if status == "failed":
        assert payload["answer"] == "合成失败"
    if not save or status == "failed":
        assert set(tmp_path.iterdir()) == before
        return

    assert set(tmp_path.iterdir()) == before | {output}
    markdown = output.read_text(encoding="utf-8")
    assert "# 问题\n\n测试问题" in markdown
    assert f"- 状态：`{status}`" in markdown
    assert "## 回答\n\n第一行\n\n第二行。" in markdown
    assert "## 引用来源\n\n- 合成资料 · test-ref" in markdown
    if status == "partial":
        assert markdown.startswith("> **截断**：回答未完整接收，错误类别：`timeout`\n")
    else:
        assert markdown.startswith("# 问题\n")


def test_cli_markdown_replace_failure_leaves_existing_file_intact(
    offline_server, monkeypatch, capsys, tmp_path
):
    ask = AsyncMock(return_value=answer())
    monkeypatch.setattr(offline_server.ima_client, "ask_question_complete", ask)
    output = tmp_path / "回答.md"
    output.write_text("已有内容", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["ima-query", "测试问题", "--save-md", str(output)])
    before = set(tmp_path.iterdir())
    secret = "sentinel-fake-export-token"

    def fail_replace(source, target):
        assert source.parent == output.parent
        assert target == output
        assert "第一行" in source.read_text(encoding="utf-8")
        raise PermissionError(secret)

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(SystemExit) as exited:
        query_ima.main()

    assert exited.value.code == 1
    ask.assert_awaited_once()
    captured = capsys.readouterr()
    assert json.loads(captured.out)["status"] == "complete"
    assert captured.err.strip() == "Markdown 导出失败：PermissionError"
    assert secret not in captured.err
    assert secret not in captured.out
    assert output.read_text(encoding="utf-8") == "已有内容"
    assert set(tmp_path.iterdir()) == before


def test_cli_markdown_compares_available_previews(
    offline_server, monkeypatch, capsys, tmp_path
):
    body = "答" * (offline_server.ANSWER_PREVIEW_MAX_CHARS + 1)
    complete = answer(with_text=False)
    complete.messages.append(TextMessage(type=MessageType.TEXT, content=body, text=body))
    failed = answer("failed", "response", with_text=False)
    ask = AsyncMock(side_effect=[complete, failed])
    monkeypatch.setattr(offline_server.ima_client, "ask_question_complete", ask)
    monkeypatch.setattr(offline_server, "_validate_knowledge_base_id", lambda _: (True, ""))
    output = tmp_path / "对照.md"
    monkeypatch.setattr(sys, "argv", [
        "ima-query", "测试问题", "--references-first", "--save-md", str(output),
        "--compare-kbs", "first-kb", "second-kb",
    ])

    with pytest.raises(SystemExit) as exited:
        query_ima.main()

    assert exited.value.code == 2
    assert ask.await_count == 2
    payload = json.loads(capsys.readouterr().out)
    markdown = output.read_text(encoding="utf-8")
    first, second = markdown.split("## 知识库 second-kb")
    assert "## 知识库 first-kb" in first
    assert "- 仅含回答预览" in first
    assert payload["results"][0]["answer"] in first
    assert body not in first
    assert "- 状态：`failed`" in second
    assert "- 错误信息：合成失败" in second
    assert "### 回答" not in second


@pytest.mark.parametrize(
    "status, category, source_ids, expected_ids, reference_status",
    [
        pytest.param(
            "complete", None, ("test-ref",), ("test-ref",), "present",
            id="complete-with-references",
        ),
        pytest.param(
            "complete", None, (), (), "absent", id="complete-without-references",
        ),
        pytest.param(
            "partial", "timeout", ("test-ref",), ("test-ref",), "present",
            id="partial-with-references",
        ),
        pytest.param(
            "complete", None, ("test-ref", "other-ref", "test-ref"),
            ("test-ref", "other-ref"), "present", id="duplicate-references",
        ),
        pytest.param(
            "failed", "response", ("test-ref",), ("test-ref",), "present",
            id="references-without-text",
        ),
    ],
)
@pytest.mark.parametrize("tool, params", [("ask", {"question": "test"}), ("ask_with_kb", {"question": "test", "knowledge_base_id": "test-kb"})])
async def test_mcp_protocol_preserves_completeness_and_text(
    server, monkeypatch, status, category, source_ids, expected_ids, reference_status, tool, params,
):
    parsed = answer(status, category, source_ids=source_ids, with_text=status != "failed")
    ask = AsyncMock(return_value=parsed)
    monkeypatch.setattr(server.ima_client, "ask_question_complete", ask)
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, params, raise_on_error=False)
    ask.assert_awaited_once_with("test", timeout=300, knowledge_base_id="test-kb")
    assert result.is_error is (status != "complete")
    assert result.structured_content == {
        "ok": status == "complete", "status": status, "truncated": status == "partial",
        "request_id": parsed.request_id,
        "error_category": category, "error_stage": parsed.error_stage, "error": parsed.error,
        "retryable": False,
        "recovery_action": {"complete": None, "partial": "review_partial", "failed": "inspect_response"}[status],
        "suggested_action": parsed.suggested_action,
        "retry_events": [],
        "references": [
            {"title": "合成资料", "source_id": source_id, "url": None, "order": order}
            for order, source_id in enumerate(expected_ids, 1)
        ],
        "reference_count": len(expected_ids), "reference_status": reference_status,
        "reference_quality": "incomplete" if expected_ids else "absent",
        "missing_reference_fields": ["url"] if expected_ids else [],
    }
    if status == "complete":
        expected_text = ["第一行\n\n第二行。"]
        if source_ids:
            expected_text.append("### 📚 参考资料\n\n" + "".join(
                f"{order}. **合成资料**\n   > 合成简介\n\n"
                for order in range(1, len(source_ids) + 1)
            ))
        assert [item.text for item in result.content] == expected_text
    elif status == "partial":
        assert "第一行\n\n第二行。" in result.content[0].text
        assert "截断" in result.content[0].text and category in result.content[0].text
        assert "请重试" not in result.content[0].text
    else:
        assert [item.text for item in result.content] == ["合成失败"]


@pytest.mark.parametrize("status", ["partial", "failed"])
@pytest.mark.parametrize("tool, params", [
    ("ask", {"question": "test"}),
    ("ask_with_kb", {"question": "test", "knowledge_base_id": "test-kb"}),
])
async def test_mcp_returns_sse_parse_diagnostics(server, monkeypatch, status, tool, params):
    parsed = answer(status, "parse")
    parsed.diagnostics = SSEParseDiagnostics(
        frames_total=2, frames_invalid=1, last_event="invalid_json",
        invalid_frames=[{"frame_index": 2, "reason": "invalid_json"}],
    )
    monkeypatch.setattr(server.ima_client, "ask_question_complete", AsyncMock(return_value=parsed))
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, params, raise_on_error=False)
    assert result.is_error and result.structured_content["status"] == status
    assert result.structured_content["diagnostics"] == {
        "frames_total": 2, "frames_invalid": 1, "last_event": "invalid_json",
        "invalid_frames": [{"frame_index": 2, "reason": "invalid_json"}],
    }


@pytest.mark.parametrize("params", [{"question": "", "knowledge_base_id": "test-kb"}, {"question": "test", "knowledge_base_id": "disallowed"}])
async def test_validation_errors_use_mcp_error_flag(server, params):
    async with Client(server.mcp) as client:
        result = await client.call_tool("ask_with_kb", params, raise_on_error=False)
    assert result.is_error and result.structured_content["status"] == "failed"
    assert result.structured_content["error_category"] == "validation"
    assert result.structured_content["retryable"] is False
    assert result.structured_content["recovery_action"] == "correct_request"
    assert result.structured_content["references"] == []
    assert result.structured_content["reference_count"] == 0
    assert result.structured_content["reference_status"] == "absent"
    assert result.structured_content["reference_quality"] == "absent"
    assert result.structured_content["missing_reference_fields"] == []


async def test_configuration_error_includes_recovery_advice(server):
    server.ensure_client_ready.return_value = False
    async with Client(server.mcp) as client:
        result = await client.call_tool("ask", {"question": "test"}, raise_on_error=False)
    assert result.is_error and result.structured_content["error_category"] == "configuration"
    assert result.structured_content["retryable"] is False
    assert result.structured_content["recovery_action"] == "check_configuration"


@pytest.mark.parametrize("status, category, retryable, action", [
    ("complete", None, False, None),
    ("partial", "timeout", False, "review_partial"),
    ("partial", "authentication", False, "review_partial"),
    ("failed", "authentication", False, "reauthenticate_manually"),
    ("failed", "timeout", True, "retry_once_after_backoff"),
    ("failed", "payload", True, "retry_once_after_backoff"),
    ("failed", "network", True, "retry_once_after_backoff"),
    ("failed", "parse", False, "inspect_parse_diagnostics"),
    ("failed", "response", False, "inspect_response"),
    ("failed", "api", False, "inspect_api_error"),
    ("failed", "validation", False, "correct_request"),
    ("failed", "configuration", False, "check_configuration"),
    ("failed", "future-secret-category", False, "inspect_error"),
    ("failed", None, False, "inspect_error"),
])
async def test_recovery_advice_table_reaches_cli(server, monkeypatch, status, category, retryable, action):
    parsed = answer(status, category, with_text=status != "failed")
    if status != "complete":
        parsed.error = "synthetic-credential-in-error"
    ask = AsyncMock(return_value=parsed)
    refresh = AsyncMock(side_effect=AssertionError("recovery advice must not refresh authentication"))
    monkeypatch.setattr(server.ima_client, "ask_question_complete", ask)
    monkeypatch.setattr(server.ima_client, "refresh_token", refresh)
    monkeypatch.setattr(query_ima, "mcp_transport", lambda url: server.mcp)

    payload = await query_ima.query("test")
    ask.assert_awaited_once()
    refresh.assert_not_awaited()

    fields = {"retryable", "recovery_action", "suggested_action"}
    advice = {field: payload[field] for field in fields}
    assert advice == parsed.model_dump(include=fields)
    assert advice["retryable"] is retryable
    assert advice["recovery_action"] == action
    hint = advice["suggested_action"]
    if status == "complete":
        assert hint is None
    else:
        assert hint and "synthetic-credential-in-error" not in hint
        assert "future-secret-category" not in hint
        assert "test-cookie" not in hint and "test-bkn" not in hint
        assert ("最多重试一次" in hint) is retryable


@pytest.mark.parametrize("tool, params", [
    ("ask", {"question": "test"}),
    ("ask_with_kb", {"question": "test", "knowledge_base_id": "test-kb"}),
])
async def test_mcp_shorter_timeout_expires_in_queue(server, monkeypatch, tool, params):
    ima = server.ima_client
    init = AsyncMock(side_effect=AssertionError("queued request must not initialize a session"))
    monkeypatch.setattr(ima, "init_session", init)
    async with Client(server.mcp, timeout=2) as client:
        async with ima._ask_semaphore:
            result = await client.call_tool(
                tool, {**params, "timeout": 0.05}, raise_on_error=False,
            )
            assert ima._ask_semaphore.locked()
        # A timed-out waiter neither releases the active slot nor consumes its next use.
        await asyncio.wait_for(ima._ask_semaphore.acquire(), timeout=1)
        ima._ask_semaphore.release()

    assert result.is_error and result.structured_content["status"] == "failed"
    assert result.structured_content["error_category"] == "timeout"
    metrics = result.structured_content["metrics"]
    assert 0 < metrics["queue_ms"] <= metrics["total_ms"]
    assert metrics["first_text_ms"] is None and metrics["retry_count"] == 0
    init.assert_not_awaited()


@pytest.mark.parametrize("released_by", ["completion", "failure", "cancellation"])
async def test_mcp_ask_queue_rejects_overflow_and_reuses_capacity(
    offline_server, monkeypatch, released_by,
):
    config = offline_server.ima_client.config.model_copy(update={
        "ask_queue_limit": 1, "retry_count": 0,
    })
    ima = IMAAPIClient(config)
    monkeypatch.setattr(offline_server, "ima_client", ima)
    init = AsyncMock(return_value="test-session")
    monkeypatch.setattr(ima, "init_session", init)
    started = asyncio.Event()
    queued = asyncio.Event()
    release_active = asyncio.Event()
    release_waiting = asyncio.Event()
    acquire = ima._ask_semaphore.acquire

    async def observe_acquire():
        if ima._ask_semaphore.locked():
            queued.set()
        await acquire()

    acquire_spy = AsyncMock(side_effect=observe_acquire)
    monkeypatch.setattr(ima._ask_semaphore, "acquire", acquire_spy)

    async def stream(question, **kwargs):
        if question == "active":
            started.set()
            await release_active.wait()
            if released_by == "failure":
                raise ValueError("synthetic stream failure")
        elif question == "waiting":
            await release_waiting.wait()
        yield TextMessage(type=MessageType.TEXT, content=question, text=question)

    monkeypatch.setattr(ima, "_ask_question_once", stream)
    active = asyncio.create_task(ima.ask_question_complete("active"))
    requests = [active]
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        waiting = asyncio.create_task(ima.ask_question_complete("waiting"))
        requests.append(waiting)
        await asyncio.wait_for(queued.wait(), timeout=1)

        expected = {
            "ok": False, "status": "failed", "error_category": "busy", "error_stage": "queue",
            "truncated": False, "retryable": True, "recovery_action": "retry_later",
        }
        request_ids = set()
        async with Client(offline_server.mcp, timeout=2) as client:
            for tool, params in (
                ("ask", {"question": "overflow"}),
                ("ask_with_kb", {"question": "overflow", "knowledge_base_id": "test-kb"}),
            ):
                result = await client.call_tool(tool, params, raise_on_error=False)
                assert result.is_error
                assert {key: result.structured_content[key] for key in expected} == expected
                request_ids.add(result.structured_content["request_id"])
        assert None not in request_ids and len(request_ids) == 2
        assert acquire_spy.await_count == 2
        init.assert_awaited_once()

        if released_by == "cancellation":
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(waiting, timeout=1)
        else:
            release_active.set()
            result = await asyncio.wait_for(active, timeout=1)
            assert result.status == ("failed" if released_by == "failure" else "complete")

        queued.clear()
        replacement = asyncio.create_task(ima.ask_question_complete("replacement"))
        requests.append(replacement)
        await asyncio.wait_for(queued.wait(), timeout=1)
        release_active.set()
        release_waiting.set()
        assert (await asyncio.wait_for(replacement, timeout=1)).status == "complete"
        if released_by != "cancellation":
            assert (await asyncio.wait_for(waiting, timeout=1)).status == "complete"
        else:
            assert (await asyncio.wait_for(active, timeout=1)).status == "complete"
    finally:
        for request in requests:
            if not request.done():
                request.cancel()
        await asyncio.gather(*requests, return_exceptions=True)


async def test_zero_ask_queue_limit_still_allows_configured_concurrency(offline_server, monkeypatch):
    config = offline_server.ima_client.config.model_copy(update={
        "ask_concurrency_limit": 2, "ask_queue_limit": 0,
    })
    ima = IMAAPIClient(config)
    monkeypatch.setattr(ima, "init_session", AsyncMock(return_value="test-session"))
    started = asyncio.Queue()
    release = asyncio.Event()

    async def stream(question, **kwargs):
        started.put_nowait(question)
        await release.wait()
        yield TextMessage(type=MessageType.TEXT, content=question, text=question)

    monkeypatch.setattr(ima, "_ask_question_once", stream)
    first = asyncio.create_task(ima.ask_question_complete("first"))
    second = asyncio.create_task(ima.ask_question_complete("second"))
    try:
        running = {await asyncio.wait_for(started.get(), timeout=1) for _ in range(2)}
        assert running == {"first", "second"}
        overflow = await asyncio.wait_for(ima.ask_question_complete("overflow"), timeout=1)
        assert overflow.error_category == "busy"
    finally:
        release.set()
        results = await asyncio.wait_for(asyncio.gather(first, second), timeout=1)

    assert [result.status for result in results] == ["complete", "complete"]
    request_ids = {overflow.request_id, *(result.request_id for result in results)}
    assert None not in request_ids and len(request_ids) == 3


@pytest.mark.parametrize("tool, params", [
    ("ask", {"question": "test"}),
    ("ask_with_kb", {"question": "test", "knowledge_base_id": "test-kb"}),
])
@pytest.mark.parametrize("invalid_timeout", [301, 0, -1, True, "30"])
async def test_mcp_rejects_invalid_budget(server, tool, params, invalid_timeout):
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            tool, {**params, "timeout": invalid_timeout}, raise_on_error=False,
        )
    assert result.is_error
    assert "timeout" in result.content[0].text
    server.ensure_client_ready.assert_not_awaited()


@pytest.mark.parametrize("status, category", [("complete", None), ("partial", "payload"), ("failed", "network")])
async def test_query_reads_real_mcp_structured_result(server, monkeypatch, status, category):
    parsed = answer(status, category, with_text=status != "failed")
    parsed.metrics = QueryMetrics(
        queue_ms=8, total_ms=40, first_text_ms=None if status == "failed" else 23, retry_count=0,
    )
    monkeypatch.setattr(server.ima_client, "ask_question_complete", AsyncMock(return_value=parsed))
    monkeypatch.setattr(query_ima, "mcp_transport", lambda url: server.mcp)
    payload = await query_ima.query("test")
    assert payload["ok"] is (status == "complete")
    assert payload["status"] == status
    assert payload["truncated"] is (status == "partial")
    assert payload["error_category"] == category
    assert payload["metrics"] == parsed.metrics.model_dump()
    assert payload["retry_events"] == []
    assert payload["references"] == [
        {"title": "合成资料", "source_id": "test-ref", "url": None, "order": 1},
    ]
    assert payload["question"] == "test" and isinstance(payload["answer"], str)
    if status == "partial":
        assert "截断" in payload["answer"]


async def test_query_does_not_infer_success_or_failure_from_text_prefix(monkeypatch):
    result = SimpleNamespace(
        content=[SimpleNamespace(text="[ERROR] 是需要解释的字面文本")],
        structured_content={"ok": True, "status": "complete", "truncated": False},
        is_error=False,
    )

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def call_tool(self, *args, **kwargs):
            assert kwargs["raise_on_error"] is False
            return result

    monkeypatch.setattr(query_ima, "_mcp_client", FakeClient)
    payload = await query_ima.query("test")
    assert payload["ok"] is True and payload["metrics"] is None
    assert payload["retry_events"] == []
    assert payload["reference_quality"] == "absent" and payload["missing_reference_fields"] == []
    for structured in (None, {"status": "failed", "error_category": "network"}):
        result.structured_content = structured
        payload = await query_ima.query("test")
        assert payload["ok"] is False and payload["status"] == "failed"
        assert payload["references"] == []
        assert payload["reference_quality"] == "absent" and payload["missing_reference_fields"] == []
        assert payload["error_stage"] is None
        assert payload["retryable"] is False
        assert payload["recovery_action"] is None and payload["suggested_action"] is None
