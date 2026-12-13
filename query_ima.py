#!/usr/bin/env python3
"""
Query local IMA MCP and print JSON or the complete answer body.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import stat
import sys
from functools import partial
from io import StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any, AsyncIterator, TextIO
from urllib.parse import urlsplit

import aiohttp
import httpx
from loguru import logger
from mcp import McpError
from mcp.types import CallToolResult

from src.ima_client import (
    MAX_ASK_TIMEOUT,
    AuthenticationError,
    IMAAPIClient,
    StreamParseError,
)
from src.models import (
    AnswerOutputMode,
    IMAConfig,
    IMAMessage,
    answer_call_result,
    audit_references,
)

if TYPE_CHECKING:
    from fastmcp.client.transports import StreamableHttpTransport

DEFAULT_MCP_URL = "http://127.0.0.1:8081/mcp"
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
SERVER_CHECK_TIMEOUT = 3.0


def _mcp_url() -> str:
    return os.environ.get("IMA_MCP_URL", DEFAULT_MCP_URL)


def _mcp_client(*args: Any, **kwargs: Any) -> Any:
    # FastMCP loads dotenv settings on import. Keep it off offline CLI paths.
    from fastmcp import Client

    return Client(*args, **kwargs)


def _local_env_path() -> Path:
    filename = os.environ.get("IMA_ENV_FILE", "~/.claude/ima/.env")
    if not filename.strip():
        raise ValueError
    return Path(filename).expanduser()


def _read_local_config() -> tuple[dict[str, str | None], list[str]]:
    """Read local settings without initializing clients or writing files."""
    from dotenv import dotenv_values
    from dotenv.parser import parse_stream

    errors: list[str] = []
    values: dict[str, str | None] = {}
    explicit_file = "IMA_ENV_FILE" in os.environ
    try:
        path = _local_env_path()
        if explicit_file or path.exists():
            if not path.is_file():
                raise ValueError
            content = path.read_text(encoding="utf-8")
            if any(binding.error for binding in parse_stream(StringIO(content))):
                errors.append("IMA_ENV_FILE 文件格式错误，请检查 dotenv 语法")
            else:
                values.update(dotenv_values(stream=StringIO(content)))
    except (OSError, ValueError, RuntimeError):
        # Never echo exception text, file contents or user-supplied paths.
        errors.append("IMA_ENV_FILE 路径无效、文件不存在或不可读取（需要 UTF-8 普通文件）")

    # Match BaseSettings' case-insensitive, environment-over-file precedence.
    values = {key.lower(): value for key, value in values.items()}
    values.update({key.lower(): value for key, value in os.environ.items()})
    return values, errors


def _audit_env_file(warnings: list[str]) -> dict[str, bool | str | None]:
    """Inspect the selected path and its target using metadata only."""
    result: dict[str, bool | str | None] = {
        "exists": None, "is_symlink": None, "mode": None,
    }
    try:
        path = _local_env_path()
        file_stat = path.lstat()
        result["is_symlink"] = stat.S_ISLNK(file_stat.st_mode)
        if result["is_symlink"]:
            warnings.append("IMA_ENV_FILE 是符号链接，请确认目标文件")
            file_stat = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        result["exists"] = False
        if result["is_symlink"] is None:
            result["is_symlink"] = False
        return result
    except (OSError, ValueError, RuntimeError):
        warnings.append("无法检查 IMA_ENV_FILE 的文件元数据")
        return result

    result["exists"] = True
    if os.name == "posix" and stat.S_ISREG(file_stat.st_mode):
        mode = stat.S_IMODE(file_stat.st_mode)
        result["mode"] = f"{mode:04o}"
        if mode & ~0o600:
            warnings.append(f"IMA_ENV_FILE 权限过宽（{mode:04o}），建议设为 0600")
        elif mode != 0o600:
            warnings.append(f"IMA_ENV_FILE 权限为 {mode:04o}，建议设为 0600")
    return result


def _runtime_dir_status() -> str:
    try:
        path = Path(os.environ.get("IMA_RUNTIME_DIR", "~/.claude/ima")).expanduser()
        if not stat.S_ISDIR(path.stat().st_mode):
            return "not_directory"
        if os.access(path, os.R_OK | os.W_OK | os.X_OK):
            return "accessible"
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except (OSError, ValueError, RuntimeError):
        pass
    return "inaccessible"


def _config_value(values: dict[str, str | None], *names: str) -> str:
    for name in names:
        if name.lower() in values:
            return (values[name.lower()] or "").strip()
    return ""


def _configured_kbs(values: dict[str, str | None]) -> dict[str, list[dict[str, str]]]:
    from src.config import configured_knowledge_bases

    return configured_knowledge_bases(
        _config_value(values, "IMA_KNOWLEDGE_BASE_ID", "knowledgeBaseId"),
        _config_value(values, "IMA_KNOWLEDGE_BASE_IDS", "knowledgeBaseIds"),
    )


def _resolve_kb(
    selected: str | None, kb_ids: set[str], raw_aliases: str
) -> str | None:
    aliases: dict[str, str] = {}
    if raw_aliases:
        for entry in raw_aliases.split(","):
            alias, separator, target = (part.strip() for part in entry.partition("="))
            if not separator or not alias or not target or "=" in target:
                raise ValueError("IMA_KB_ALIASES 格式错误，使用 alias=id，多个映射用逗号分隔")
            if alias in aliases:
                raise ValueError("IMA_KB_ALIASES 存在重名别名")
            if target not in kb_ids:
                raise ValueError("IMA_KB_ALIASES 的映射目标 ID 不在当前配置列表内")
            aliases[alias] = target

    if selected is None or selected in kb_ids:
        return selected
    if selected in aliases:
        return aliases[selected]
    raise ValueError("--kb 指定的知识库 ID 不在当前配置列表内，且未定义为别名")


def check_config(knowledge_base_id: str | None = None) -> dict[str, Any]:
    """Inspect local inputs only; never initialize clients or write configuration."""
    values, errors = _read_local_config()
    warnings: list[str] = []
    env_file = _audit_env_file(warnings)
    runtime_status = _runtime_dir_status()
    runtime_warning = {
        "missing": "IMA_RUNTIME_DIR 不存在",
        "not_directory": "IMA_RUNTIME_DIR 不是目录",
        "inaccessible": "IMA_RUNTIME_DIR 路径无法访问或缺少读取、写入或遍历权限",
    }.get(runtime_status)
    if runtime_warning:
        warnings.append(runtime_warning)

    for name in ("IMA_X_IMA_COOKIE", "IMA_X_IMA_BKN"):
        if not _config_value(values, name):
            errors.append(f"缺少必需配置或值为空：{name}")

    kb_ids = {kb["id"] for kb in _configured_kbs(values)["knowledge_bases"]}
    if not kb_ids:
        errors.append("缺少知识库配置：IMA_KNOWLEDGE_BASE_ID 或 IMA_KNOWLEDGE_BASE_IDS")
    try:
        _resolve_kb(knowledge_base_id, kb_ids, _config_value(values, "IMA_KB_ALIASES"))
    except ValueError as exc:
        errors.append(str(exc))

    return {
        "ok": not errors,
        "check_config": True,
        "errors": errors,
        "warnings": warnings,
        "env_file": env_file,
        "runtime_dir": {"status": runtime_status},
    }


def _direct_httpx_client_factory(
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout | None = None,
    auth: httpx.Auth | None = None,
    follow_redirects: bool = True,
    *,
    allow_redirects: bool = True,
) -> httpx.AsyncClient:
    """Create a local MCP client that cannot inherit an OS-level proxy."""
    kwargs: dict[str, Any] = {
        "follow_redirects": follow_redirects and allow_redirects,
        "trust_env": False,
    }
    if headers is not None:
        kwargs["headers"] = headers
    if timeout is not None:
        kwargs["timeout"] = timeout
    if auth is not None:
        kwargs["auth"] = auth
    return httpx.AsyncClient(**kwargs)


def mcp_transport(url: str) -> str | StreamableHttpTransport:
    """Bypass system proxies only for loopback MCP endpoints."""
    if urlsplit(url).hostname in LOOPBACK_HOSTS:
        from fastmcp.client.transports import StreamableHttpTransport

        return StreamableHttpTransport(
            url,
            httpx_client_factory=_direct_httpx_client_factory,
        )
    return url


async def check_server(url: str) -> dict[str, Any]:
    """Initialize the local MCP session and inspect its tool list."""
    result: dict[str, Any] = {"ok": False, "check_server": True}
    try:
        endpoint = httpx.URL(url)
        if (
            endpoint.scheme not in {"http", "https"}
            or endpoint.host not in LOOPBACK_HOSTS
            or endpoint.userinfo
        ):
            raise ValueError
    except (httpx.InvalidURL, ValueError):
        result["error"] = "IMA_MCP_URL 必须是无认证信息的 HTTP(S) 回环地址"
        return result

    from fastmcp.client.transports import StreamableHttpTransport

    transport = StreamableHttpTransport(
        str(endpoint),
        httpx_client_factory=partial(
            _direct_httpx_client_factory, allow_redirects=False
        ),
    )
    try:
        async with _mcp_client(transport) as client:
            tools = await client.list_tools()
    except Exception:
        result["error"] = "MCP 初始化或 tools/list 失败，请检查本地服务和 IMA_MCP_URL"
        return result

    missing = {"ask", "ask_with_kb"} - {tool.name for tool in tools}
    if missing:
        result["error"] = f"MCP 工具列表缺少：{', '.join(sorted(missing))}"
    else:
        result.update(ok=True, message="MCP 服务正常，IMA 上游认证及问答能力未验证")
    return result


def _run_server_check() -> dict[str, Any]:
    try:
        return asyncio.run(
            asyncio.wait_for(check_server(_mcp_url()), timeout=SERVER_CHECK_TIMEOUT)
        )
    except asyncio.TimeoutError:
        return {
            "ok": False,
            "check_server": True,
            "error": "MCP 本地连通性探测超时",
        }


def content_to_text(result: Any, *, answer_only: bool = False) -> str:
    content = getattr(result, "content", []) or []
    if answer_only:
        # The full MCP response puts the answer before the separate reference block.
        content = content[:1]
    parts: list[str] = []
    for item in content:
        text = getattr(item, "text", None)
        if text:
            parts.append(text)
    return "\n\n".join(parts).strip()


def _query_payload(
    question: str,
    *,
    output_mode: AnswerOutputMode = "full",
    answer: str = "",
    structured: dict[str, Any] | None = None,
    is_error: bool = False,
) -> dict[str, Any]:
    structured = structured or {}
    status = structured.get("status", "failed")
    ok = (
        status == "complete"
        and structured.get("ok") is True
        and not is_error
    )
    references = structured.get("references", [])
    if "reference_quality" in structured and "missing_reference_fields" in structured:
        reference_quality = structured["reference_quality"]
        missing_reference_fields = structured["missing_reference_fields"]
    else:
        reference_quality, missing_reference_fields = audit_references(references or [])

    payload = {
        "ok": ok, "question": question, "answer": answer,
        "request_id": structured.get("request_id"),
        "status": status, "truncated": bool(structured.get("truncated", False)),
        "error_category": structured.get("error_category"),
        "error_stage": structured.get("error_stage"),
        "retryable": structured.get("retryable") is True,
        "recovery_action": structured.get("recovery_action"),
        "suggested_action": structured.get("suggested_action"),
        "references": references,
        "reference_quality": reference_quality,
        "missing_reference_fields": missing_reference_fields,
        "metrics": structured.get("metrics"),
        "retry_events": structured.get("retry_events", []),
    }
    if not ok:
        payload["error"] = structured.get("error") or "MCP 未返回完整成功结果"
    if output_mode == "references_first":
        payload["output_limited"] = structured.get("output_limited") is True
        for field in ("reference_count", "reference_status", "diagnostics"):
            if field in structured:
                payload[field] = structured[field]
    return payload


def _references_only(payload: dict[str, Any]) -> dict[str, Any]:
    payload.pop("answer")
    payload.pop("output_limited", None)
    references = payload["references"] or []
    payload["references"] = references
    payload["reference_count"] = len(references)
    payload["reference_status"] = "present" if references else "absent"
    return payload


def _exception_diagnostic(exc: Exception) -> dict[str, Any]:
    status = None
    if isinstance(exc, httpx.HTTPStatusError):
        category = "http_status"
        status = exc.response.status_code
    elif isinstance(exc, McpError) and exc.error.code == httpx.codes.REQUEST_TIMEOUT:
        category = "timeout"
        status = int(httpx.codes.REQUEST_TIMEOUT)
    elif isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        category = "timeout"
    elif isinstance(exc, httpx.RequestError):
        category = "network"
    else:
        category = type(exc).__name__

    diagnostic: dict[str, Any] = {"error_category": category, "error": category}
    if type(status) is int and 100 <= status <= 599:
        diagnostic["http_status"] = status
        diagnostic["error"] = f"{category} (HTTP {status})"
    return diagnostic


async def query(
    question: str,
    knowledge_base_id: str | None = None,
    *,
    output_mode: AnswerOutputMode = "full",
    timeout: float | None = None,
    answer_only: bool = False,
) -> dict[str, Any]:
    tool = "ask"
    params: dict[str, Any] = {"question": question}
    if knowledge_base_id is not None:
        tool = "ask_with_kb"
        params["knowledge_base_id"] = knowledge_base_id
    if output_mode != "full":
        params["output_mode"] = output_mode
    if timeout is not None:
        params["timeout"] = timeout
    async with _mcp_client(mcp_transport(_mcp_url()), timeout=180) as client:
        result = await client.call_tool(tool, params, raise_on_error=False)
    return _query_result_payload(
        question,
        result,
        getattr(result, "structured_content", None),
        bool(getattr(result, "is_error", False)),
        output_mode=output_mode,
        answer_only=answer_only,
    )


def _query_result_payload(
    question: str,
    result: Any,
    structured: dict[str, Any] | None,
    is_error: bool,
    *,
    output_mode: AnswerOutputMode = "full",
    answer_only: bool = False,
) -> dict[str, Any]:
    return _query_payload(
        question,
        output_mode=output_mode,
        answer=content_to_text(result, answer_only=answer_only),
        structured=structured,
        is_error=is_error,
    )


async def compare_kbs(
    question: str,
    knowledge_base_ids: list[str],
    *,
    output_mode: AnswerOutputMode = "full",
    timeout: float | None = None,
    total_timeout: float | None = None,
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = None if total_timeout is None else loop.time() + total_timeout
    results: list[dict[str, Any]] = []
    started_count = 0

    async def run_queries() -> None:
        nonlocal started_count
        for knowledge_base_id in knowledge_base_ids:
            if deadline is not None and loop.time() >= deadline:
                break
            started_count += 1
            try:
                result = await query(
                    question, knowledge_base_id, output_mode=output_mode, timeout=timeout
                )
            except Exception as exc:
                result = _query_payload(
                    question,
                    output_mode=output_mode,
                    structured=_exception_diagnostic(exc),
                )
            results.append({"knowledge_base_id": knowledge_base_id, **result})

    if deadline is None:
        await run_queries()
    else:
        task = asyncio.create_task(run_queries())
        try:
            done, _ = await asyncio.wait((task,), timeout=max(0, deadline - loop.time()))
            if done:
                task.result()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

        for index in range(len(results), len(knowledge_base_ids)):
            started = index < started_count
            result = _query_payload(
                question,
                output_mode=output_mode,
                structured={
                    "status": "failed" if started else "not_started",
                    "error_category": "timeout",
                    "error": (
                        "对照查询整体预算耗尽，已取消查询"
                        if started else "对照查询整体预算耗尽，未启动查询"
                    ),
                },
            )
            results.append({"knowledge_base_id": knowledge_base_ids[index], **result})
    return {
        "ok": all(result["ok"] for result in results),
        "question": question,
        "results": results,
    }


def _parse_timeout(value: str) -> float:
    try:
        timeout = float(value)
        if 0 < timeout <= MAX_ASK_TIMEOUT:
            return timeout
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"timeout 必须大于 0 且不超过 {MAX_ASK_TIMEOUT} 秒")


def _parse_compare_total_timeout(value: str) -> float:
    try:
        timeout = float(value)
        if math.isfinite(timeout) and timeout > 0:
            return timeout
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("compare-total-timeout 必须是有限正数（秒）")


def _save_markdown(path: Path, payload: dict[str, Any]) -> None:
    results = payload.get("results", [payload])
    # Failed MCP responses can contain error text in the answer field.
    if not any(
        result["status"] in ("complete", "partial") and result["answer"].strip()
        for result in results
    ):
        return

    lines = []
    for result in results:
        if result["status"] == "partial" or result["truncated"]:
            kb = result.get("knowledge_base_id")
            label = f"（{kb}）" if kb is not None else ""
            category = result["error_category"] or "unknown"
            lines.append(f"> **截断**{label}：回答未完整接收，错误类别：`{category}`")

    lines.extend(["", "# 问题", "", payload["question"]])
    for result in results:
        heading = "##"
        if "knowledge_base_id" in result:
            lines.extend(["", f"## 知识库 {result['knowledge_base_id']}"])
            heading = "###"

        lines.extend(["", f"{heading} 状态", "", f"- 状态：`{result['status']}`"])
        truncated = result["status"] == "partial" or result["truncated"]
        lines.append(f"- 截断：{'是' if truncated else '否'}")
        if result.get("output_limited"):
            lines.append("- 仅含回答预览")
        for field, label in (
            ("error_category", "错误类别"),
            ("error_stage", "错误阶段"),
            ("error", "错误信息"),
        ):
            if result.get(field):
                lines.append(f"- {label}：{result[field]}")

        if result["status"] in ("complete", "partial") and result["answer"].strip():
            lines.extend(["", f"{heading} 回答", "", result["answer"]])
        if result["references"]:
            lines.extend(["", f"{heading} 引用来源", ""])
            for reference in result["references"]:
                source = " · ".join(
                    reference[field]
                    for field in ("title", "url", "source_id")
                    if reference.get(field)
                )
                lines.append(f"- {source}")

    markdown = "\n".join(lines).lstrip("\n") + "\n"
    # Keep the temporary file beside the destination for an atomic replace.
    temporary = NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=path.parent, prefix=".ima-", delete=False
    )
    temporary_path = Path(temporary.name)
    try:
        with temporary:
            temporary.write(markdown)
        temporary_path.replace(path)
    finally:
        temporary_path.unlink(missing_ok=True)


def _write_query_json(
    payload: dict[str, Any], *, output: TextIO | None = None, failure_code: int = 2,
) -> int:
    print(json.dumps(payload, ensure_ascii=False), file=output)
    return 0 if payload["ok"] else failure_code


def _write_query_exception(
    question: str, diagnostic: dict[str, Any], *,
    references_only: bool = False, output: TextIO | None = None,
) -> int:
    if references_only:
        payload = _query_payload(question, structured=diagnostic)
        if "http_status" in diagnostic:
            payload["http_status"] = diagnostic["http_status"]
        _references_only(payload)
    else:
        payload = {
            "ok": False,
            "question": question,
            "answer": "",
            "request_id": None,
            "error_stage": None,
            "reference_quality": "absent",
            "missing_reference_fields": [],
            **diagnostic,
        }
    return _write_query_json(payload, output=output, failure_code=1)


_SELF_TEST_QUESTION = "合成问题"
_SELF_TEST_TEXT = (
    'data: {"Type":"blockMessage","Data":{"text_message":{"Text":"合成回答"}}}\n\n'
).encode("utf-8")
_SELF_TEST_BAD_FRAME = b"data: {broken}\n\n"
_SELF_TEST_REFERENCE = b'data: {"type":"knowledgeBase","medias":[{"id":"ref-1"}]}\n\n'
_SELF_TEST_STATES = (
    ("complete", (_SELF_TEST_TEXT, _SELF_TEST_REFERENCE), False, None),
    ("partial", (_SELF_TEST_TEXT, _SELF_TEST_BAD_FRAME), True, "parse"),
    ("failed", (_SELF_TEST_BAD_FRAME,), False, "parse"),
)


class _SelfTestResponse:
    headers = {"content-type": "text/event-stream"}

    def __init__(self, chunks: tuple[bytes, ...]):
        self.chunks = chunks
        self.closed = False

    @property
    async def content(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            yield chunk

    def close(self) -> None:
        self.closed = True


class _SelfTestClient(IMAAPIClient):
    """Supply fixed session and response data at the I/O boundaries."""

    def __init__(self, chunks: tuple[bytes, ...]):
        super().__init__(IMAConfig(
            x_ima_cookie="", x_ima_bkn="", knowledge_base_id="self-test",
            client_id="self-test", retry_count=0,
        ))
        self.response = _SelfTestResponse(chunks)

    async def init_session(self, knowledge_base_id: str | None = None) -> str:
        return "self-test"

    async def _ask_question_once(
        self, question: str, session_id: str | None, *, identify_session_expiry: bool = False,
    ) -> AsyncIterator[IMAMessage]:
        async for message in self._process_response(self.response, trace_id="self-test"):
            yield message

    async def _get_session(self) -> aiohttp.ClientSession:
        raise RuntimeError("HTTP disabled in self-test")


class _SelfTestFailure(Exception):
    """Report a fixed description for an unmet expectation."""


def _expect_self_test(condition: bool, description: str) -> None:
    if not condition:
        raise _SelfTestFailure(description)


async def _self_test_sse_normal() -> None:
    client = _SelfTestClient((
        b": heartbeat\n\nevent: message\n" + _SELF_TEST_TEXT + b"data: [DONE]\n\n"
        b'data: {"Text":"!"}',
    ))
    result = await client.ask_question_complete(_SELF_TEST_QUESTION)
    _expect_self_test(
        result.status == "complete"
        and client._extract_text_content(result.messages) == "合成回答!"
        and client.response.closed,
        "expected complete text including the final frame and a closed response",
    )


async def _self_test_sse_malformed() -> None:
    client = _SelfTestClient((_SELF_TEST_BAD_FRAME, _SELF_TEST_TEXT))
    result = await client.ask_question_complete(_SELF_TEST_QUESTION)
    expected = {
        "frames_total": 2,
        "frames_invalid": 1,
        "last_event": "invalid_json",
        "invalid_frames": [{"frame_index": 1, "reason": "invalid_json"}],
    }
    _expect_self_test(
        result.status == "partial" and result.error_stage == "parse"
        and result.diagnostics is not None and result.diagnostics.model_dump() == expected
        and client._extract_text_content(result.messages) == "合成回答",
        "expected invalid-frame diagnostics and text from the following frame",
    )
    result = await _SelfTestClient((_SELF_TEST_TEXT, b"data: \xff\n\n")).ask_question_complete(
        _SELF_TEST_QUESTION
    )
    _expect_self_test(
        result.status == "partial" and result.diagnostics is not None
        and result.diagnostics.last_event == "invalid_utf8",
        "expected invalid UTF-8 diagnostics with the earlier text preserved as partial",
    )


async def _self_test_sse_utf8() -> None:
    split = _SELF_TEST_TEXT.index("合".encode("utf-8")) + 1
    client = _SelfTestClient((_SELF_TEST_TEXT[:split], _SELF_TEST_TEXT[split:]))
    result = await client.ask_question_complete(_SELF_TEST_QUESTION)
    _expect_self_test(
        result.status == "complete" and client._extract_text_content(result.messages) == "合成回答",
        "expected one complete answer across a split UTF-8 character",
    )


async def _self_test_answer_states() -> None:
    for status, chunks, truncated, category in _SELF_TEST_STATES:
        result = await _SelfTestClient(chunks).ask_question_complete(_SELF_TEST_QUESTION)
        _expect_self_test(
            (result.status, result.truncated, result.error_category) == (status, truncated, category),
            f"expected {status} with truncated={truncated} and error category {category}",
        )


async def _self_test_references() -> None:
    files = [
        {"id": "ref-1", "title": "First", "jumpUrl": "https://example.invalid/1"},
        {"id": "ref-1", "title": "Duplicate"},
        {"jump_url": "https://example.invalid/2"},
        {"jumpUrl": "https://example.invalid/2"},
        {"title": "Title only"}, {"title": "Title only"}, {"title": " "},
    ]
    frame = {"Type": "fileList", "Data": {"file_list": {"files": files}}}
    data = f"data: {json.dumps(frame)}\n\n".encode("utf-8")
    result = await _SelfTestClient((_SELF_TEST_TEXT, data)).ask_question_complete(_SELF_TEST_QUESTION)
    expected = [
        {"title": "First", "source_id": "ref-1", "url": "https://example.invalid/1", "order": 1},
        {"title": None, "source_id": None, "url": "https://example.invalid/2", "order": 2},
        {"title": "Title only", "source_id": None, "url": None, "order": 3},
    ]
    _expect_self_test(
        [reference.model_dump() for reference in result.references] == expected
        and result.reference_count == 3 and result.reference_status == "present"
        and result.reference_quality == "incomplete"
        and result.missing_reference_fields == ["title", "source_id", "url"],
        "expected first-seen references with stable order and explicit missing fields",
    )


async def _self_test_recovery() -> None:
    cases = (
        (AuthenticationError(), "authentication", False, "reauthenticate_manually"),
        (asyncio.TimeoutError(), "timeout", True, "retry_once_after_backoff"),
        (aiohttp.ClientPayloadError(), "payload", True, "retry_once_after_backoff"),
        (aiohttp.ClientConnectionError(), "network", True, "retry_once_after_backoff"),
        (StreamParseError("synthetic"), "parse", False, "inspect_parse_diagnostics"),
    )
    for exc, category, retryable, action in cases:
        result = _SelfTestClient(())._interrupted_result([], exc, "stream")
        _expect_self_test(
            (result.error_category, result.retryable, result.recovery_action)
            == (category, retryable, action) and bool(result.suggested_action),
            f"expected {category} with recovery action {action}",
        )
    result = await _SelfTestClient((_SELF_TEST_TEXT, _SELF_TEST_BAD_FRAME)).ask_question_complete(
        _SELF_TEST_QUESTION
    )
    _expect_self_test(
        result.recovery_action == "review_partial" and not result.retryable
        and bool(result.suggested_action),
        "expected partial answer to require review",
    )


async def _self_test_mcp_replay() -> AsyncIterator[tuple[str, bool, str | None, str]]:
    for status, chunks, truncated, category in _SELF_TEST_STATES:
        client = _SelfTestClient(chunks)
        result = await client.ask_question_complete(_SELF_TEST_QUESTION)
        text = result.error if status == "failed" else client._extract_text_content(result.messages)
        wire = answer_call_result(result, text or "", "full").model_dump_json(by_alias=True)
        yield status, truncated, category, wire


async def _self_test_mcp() -> None:
    async for status, truncated, category, wire in _self_test_mcp_replay():
        raw = json.loads(wire)
        structured = raw["structuredContent"]
        ok = status == "complete"
        references = [{"title": None, "source_id": "ref-1", "url": None, "order": 1}] if ok else []
        _expect_self_test(
            raw["isError"] is (not ok) and structured["ok"] is ok
            and structured["status"] == status and structured["truncated"] is truncated
            and structured["error_category"] == category
            and ("diagnostics" in structured) is (not ok)
            and structured["references"] == references,
            f"expected MCP structuredContent and isError for {status}",
        )


async def _self_test_cli() -> None:
    expected_text = {
        "complete": "合成回答",
        "partial": "合成回答\n\n[截断] 回答未完整接收（parse）。",
        "failed": "未收到完整有效回答",
    }
    async for status, truncated, category, wire in _self_test_mcp_replay():
        mcp_result = CallToolResult.model_validate_json(wire)
        payload = _query_result_payload(
            _SELF_TEST_QUESTION, mcp_result, mcp_result.structuredContent, mcp_result.isError,
        )
        output = StringIO()
        code = _write_query_json(payload, output=output)
        rendered = json.loads(output.getvalue())
        ok = status == "complete"
        _expect_self_test(
            code == (0 if ok else 2) and rendered["ok"] is ok
            and rendered["status"] == status and rendered["truncated"] is truncated
            and rendered["error_category"] == category
            and rendered["question"] == _SELF_TEST_QUESTION
            and rendered["answer"] == expected_text[status],
            f"expected CLI JSON and query exit code for {status}",
        )
    output = StringIO()
    diagnostic = _exception_diagnostic(httpx.ConnectError("synthetic transport failure"))
    code = _write_query_exception(_SELF_TEST_QUESTION, diagnostic, output=output)
    rendered = json.loads(output.getvalue())
    _expect_self_test(
        code == 1 and rendered["ok"] is False
        and rendered["error_category"] == "network" and rendered["error"] == "network",
        "expected safe CLI JSON and exit code 1 for a transport exception",
    )


async def _run_self_test() -> int:
    checks = (
        ("SSE normal", _self_test_sse_normal),
        ("SSE malformed", _self_test_sse_malformed),
        ("SSE split UTF-8", _self_test_sse_utf8),
        ("AnswerResult states", _self_test_answer_states),
        ("Reference deduplication and missing fields", _self_test_references),
        ("Error categories and recovery advice", _self_test_recovery),
        ("MCP structuredContent and isError", _self_test_mcp),
        ("CLI JSON and exit codes", _self_test_cli),
    )
    failed = 0
    for name, check in checks:
        try:
            await check()
        except Exception as exc:
            failed += 1
            detail = str(exc) if isinstance(exc, _SelfTestFailure) else type(exc).__name__
            print(f"FAIL {name}: {detail}")
        else:
            print(f"PASS {name}")
    print(f"Self-test: {len(checks) - failed} passed, {failed} failed")
    return 1 if failed else 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Query IMA MCP")
    parser.add_argument("question", nargs="?", help="Question to ask IMA (use - to read stdin)")
    targets = parser.add_mutually_exclusive_group()
    targets.add_argument("--kb", help="Optional configured knowledge base ID or alias")
    targets.add_argument(
        "--compare-kbs",
        nargs="+",
        metavar="ID",
        help="Compare knowledge bases in the specified order (put question first)",
    )
    parser.add_argument("--timeout", type=_parse_timeout, help="Per-answer budget in seconds")
    parser.add_argument(
        "--compare-total-timeout",
        type=_parse_compare_total_timeout,
        metavar="SECONDS",
        help="Total budget in seconds for --compare-kbs",
    )
    parser.add_argument("--save-md", type=Path, metavar="PATH", help="Save the answer as Markdown")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument(
        "--answer-only",
        action="store_true",
        help="Print only the complete answer body to stdout",
    )
    checks.add_argument(
        "--references-first",
        action="store_true",
        help="Return full references and a short answer preview",
    )
    checks.add_argument(
        "--references-only",
        action="store_true",
        help="Print JSON with references and status only for a single query "
             "(incompatible with --compare-kbs and --save-md)",
    )
    checks.add_argument(
        "--check-config",
        action="store_true",
        help="Check local configuration without HTTP requests",
    )
    checks.add_argument(
        "--check-server",
        action="store_true",
        help="Check loopback MCP connection and tool list",
    )
    checks.add_argument(
        "--doctor",
        action="store_true",
        help="Summarize both checks in JSON (exclusive with --check-config and --check-server)",
    )
    checks.add_argument(
        "--list-kbs",
        action="store_true",
        help="List locally configured knowledge bases without HTTP requests",
    )
    checks.add_argument(
        "--self-test",
        action="store_true",
        help="Run offline checks against synthetic data without loading configuration",
    )
    args = parser.parse_args()

    if args.compare_total_timeout is not None and args.compare_kbs is None:
        parser.error("--compare-total-timeout 必须和 --compare-kbs 一起使用")

    if args.self_test:
        if any(value is not None for value in (
            args.question, args.kb, args.compare_kbs, args.timeout, args.save_md,
        )):
            parser.error("--self-test 必须单独使用")
        # Synthetic negative cases intentionally trigger parser warnings.
        logger.disable("src.ima_client")
        try:
            sys.exit(asyncio.run(_run_self_test()))
        finally:
            logger.enable("src.ima_client")

    if args.answer_only and (args.compare_kbs is not None or args.save_md is not None):
        parser.error("--answer-only 不能和 --compare-kbs 或 --save-md 一起使用")
    if args.references_only and (args.compare_kbs is not None or args.save_md is not None):
        parser.error("--references-only 不能和 --compare-kbs 或 --save-md 一起使用")

    if args.list_kbs or args.check_config or args.check_server or args.doctor:
        if args.compare_kbs is not None or args.timeout is not None:
            parser.error("--compare-kbs 和 --timeout 仅用于问答")
        if args.save_md is not None:
            parser.error("--save-md 仅用于问答")

    if args.list_kbs:
        if args.question is not None or args.kb is not None:
            parser.error("--list-kbs 不能和 question 或 --kb 一起使用")
        values, errors = _read_local_config()
        if errors:
            print(json.dumps({"errors": errors}, ensure_ascii=False))
            sys.exit(1)

        payload = _configured_kbs(values)
        print(json.dumps(payload, ensure_ascii=False))
        sys.exit(0)
    if args.check_config or args.check_server or args.doctor:
        if args.doctor:
            if args.question is not None:
                parser.error("--doctor 不能和 question 一起使用")
            config_ok = check_config(args.kb)["ok"]
            server_ok = _run_server_check()["ok"]
            ok = config_ok and server_ok
            payload = {
                "ok": ok,
                "check_config": {"ok": config_ok},
                "check_server": {"ok": server_ok},
            }
        elif args.check_config:
            payload = check_config(args.kb)
        else:
            if args.question is not None or args.kb is not None:
                parser.error("--check-server 不能和 question 或 --kb 一起使用")
            payload = _run_server_check()
        print(json.dumps(payload, ensure_ascii=False))
        sys.exit(0 if payload["ok"] else 1)
    if args.question is None:
        parser.error(
            "必须提供 question，或使用 --list-kbs、--check-config、--check-server、--doctor 或 --self-test"
        )
    if args.question == "-":
        try:
            args.question = sys.stdin.read()
            # A pipe using surrogateescape can return undecodable bytes as surrogate code points.
            args.question.encode("utf-8")
        except (OSError, UnicodeError):
            parser.error("无法读取标准输入，请提供可解码的文本问题")
        if not args.question.strip():
            parser.error("标准输入为空，请提供一条问题")

    try:
        output_mode = "references_first" if args.references_first or args.references_only else "full"
        if args.compare_kbs is not None:
            payload = asyncio.run(
                compare_kbs(
                    args.question,
                    args.compare_kbs,
                    output_mode=output_mode,
                    timeout=args.timeout,
                    total_timeout=args.compare_total_timeout,
                )
            )
        else:
            kb_id = args.kb
            try:
                if kb_id is not None:
                    values, errors = _read_local_config()
                    if errors:
                        raise ValueError(" ".join(errors))
                    kb_ids = {kb["id"] for kb in _configured_kbs(values)["knowledge_bases"]}
                    kb_id = _resolve_kb(kb_id, kb_ids, _config_value(values, "IMA_KB_ALIASES"))
            except ValueError as exc:
                payload = _query_payload(
                    args.question,
                    output_mode=output_mode,
                    structured={"error_category": "validation", "error": str(exc)},
                )
            else:
                payload = asyncio.run(
                    query(
                        args.question, kb_id, output_mode=output_mode, timeout=args.timeout,
                        answer_only=args.answer_only,
                    )
                )
        if args.answer_only:
            if payload["status"] == "partial" or payload["truncated"]:
                detail = payload.get("error") or "回答未完整接收"
                print(f"警告：回答不完整，未输出正文。{detail}", file=sys.stderr)
                sys.exit(2)
            if not payload["ok"]:
                print(f"问答失败：{payload['error']}", file=sys.stderr)
                sys.exit(2)
            print(payload["answer"])
            sys.exit(0)
        if args.references_only:
            payload = _references_only(payload)
        exit_code = _write_query_json(payload)
        if args.save_md is not None:
            try:
                _save_markdown(args.save_md, payload)
            except (OSError, ValueError) as exc:
                diagnostic = _exception_diagnostic(exc)
                print(f"Markdown 导出失败：{diagnostic['error']}", file=sys.stderr)
                sys.exit(1)
        sys.exit(exit_code)
    except Exception as exc:
        diagnostic = _exception_diagnostic(exc)
        if args.answer_only:
            print(f"问答调用异常：{diagnostic['error']}", file=sys.stderr)
            sys.exit(1)
        sys.exit(
            _write_query_exception(args.question, diagnostic, references_only=args.references_only)
        )


if __name__ == "__main__":
    main()
