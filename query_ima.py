#!/usr/bin/env python3
"""
Query local IMA MCP and print a compact JSON result.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from functools import partial
from io import StringIO
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

DEFAULT_MCP_URL = "http://127.0.0.1:8081/mcp"
MCP_URL = os.environ.get("IMA_MCP_URL", DEFAULT_MCP_URL)
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
SERVER_CHECK_TIMEOUT = 3.0


def _read_local_config() -> tuple[dict[str, str | None], list[str]]:
    """Read local settings without initializing clients or writing files."""
    from dotenv import dotenv_values
    from dotenv.parser import parse_stream

    errors: list[str] = []
    values: dict[str, str | None] = {}
    explicit_file = "IMA_ENV_FILE" in os.environ
    filename = os.environ.get("IMA_ENV_FILE", "~/.claude/ima/.env")
    try:
        if not filename.strip():
            raise ValueError
        path = Path(filename).expanduser()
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


def _config_value(values: dict[str, str | None], *names: str) -> str:
    for name in names:
        if name.lower() in values:
            return (values[name.lower()] or "").strip()
    return ""


def check_config(knowledge_base_id: str | None = None) -> dict[str, Any]:
    """Inspect local inputs only; never initialize clients or write configuration."""
    values, errors = _read_local_config()

    for name in ("IMA_X_IMA_COOKIE", "IMA_X_IMA_BKN"):
        if not _config_value(values, name):
            errors.append(f"缺少必需配置或值为空：{name}")

    single = _config_value(values, "IMA_KNOWLEDGE_BASE_ID", "knowledgeBaseId")
    multiple = _config_value(values, "IMA_KNOWLEDGE_BASE_IDS", "knowledgeBaseIds")
    kb_ids = [item.strip() for item in (multiple or single).split(",") if item.strip()]
    # A list containing only separators is empty, so fall back as ConfigManager does.
    if not kb_ids:
        kb_ids = [item.strip() for item in single.split(",") if item.strip()]
    if not kb_ids:
        errors.append("缺少知识库配置：IMA_KNOWLEDGE_BASE_ID 或 IMA_KNOWLEDGE_BASE_IDS")
    elif knowledge_base_id is not None and knowledge_base_id not in kb_ids:
        errors.append("--kb 指定的知识库 ID 不在当前配置列表内")

    return {"ok": not errors, "check_config": True, "errors": errors}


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

    transport = StreamableHttpTransport(
        str(endpoint),
        httpx_client_factory=partial(
            _direct_httpx_client_factory, allow_redirects=False
        ),
    )
    try:
        async with Client(transport) as client:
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


def content_to_text(result: Any) -> str:
    parts: list[str] = []
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        if text:
            parts.append(text)
    return "\n\n".join(parts).strip()


async def query(
    question: str,
    knowledge_base_id: str | None = None,
    *,
    output_mode: Literal["full", "references_first"] = "full",
) -> dict[str, Any]:
    tool = "ask"
    params = {"question": question}
    if knowledge_base_id:
        tool = "ask_with_kb"
        params["knowledge_base_id"] = knowledge_base_id
    if output_mode != "full":
        params["output_mode"] = output_mode
    async with Client(mcp_transport(MCP_URL), timeout=180) as client:
        result = await client.call_tool(tool, params, raise_on_error=False)
    text = content_to_text(result)
    structured = getattr(result, "structured_content", None) or {}
    status = structured.get("status", "failed")
    ok = (
        status == "complete"
        and structured.get("ok") is True
        and not bool(getattr(result, "is_error", False))
    )
    payload = {
        "ok": ok, "question": question, "answer": text,
        "status": status, "truncated": bool(structured.get("truncated", False)),
        "error_category": structured.get("error_category"),
        "retryable": structured.get("retryable") is True,
        "recovery_action": structured.get("recovery_action"),
        "suggested_action": structured.get("suggested_action"),
        "references": structured.get("references", []),
        "metrics": structured.get("metrics"),
    }
    if not ok:
        payload["error"] = structured.get("error") or "MCP 未返回完整成功结果"
    if output_mode == "references_first":
        payload["output_limited"] = structured.get("output_limited") is True
        for field in ("reference_count", "reference_status", "diagnostics"):
            if field in structured:
                payload[field] = structured[field]
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Query IMA MCP")
    parser.add_argument("question", nargs="?", help="Question to ask IMA")
    parser.add_argument("--kb", help="Optional knowledge base ID")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument(
        "--references-first",
        action="store_true",
        help="Return full references and a short answer preview",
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
        "--list-kbs",
        action="store_true",
        help="List locally configured knowledge bases without HTTP requests",
    )
    args = parser.parse_args()

    if args.list_kbs:
        if args.question is not None or args.kb is not None:
            parser.error("--list-kbs 不能和 question 或 --kb 一起使用")
        values, errors = _read_local_config()
        if errors:
            print(json.dumps({"errors": errors}, ensure_ascii=False))
            sys.exit(1)

        from src.config import configured_knowledge_bases

        payload = configured_knowledge_bases(
            _config_value(values, "IMA_KNOWLEDGE_BASE_ID", "knowledgeBaseId"),
            _config_value(values, "IMA_KNOWLEDGE_BASE_IDS", "knowledgeBaseIds"),
        )
        print(json.dumps(payload, ensure_ascii=False))
        sys.exit(0)
    if args.check_config:
        payload = check_config(args.kb)
        print(json.dumps(payload, ensure_ascii=False))
        sys.exit(0 if payload["ok"] else 1)
    if args.check_server:
        if args.question is not None or args.kb is not None:
            parser.error("--check-server 不能和 question 或 --kb 一起使用")
        try:
            payload = asyncio.run(
                asyncio.wait_for(check_server(MCP_URL), timeout=SERVER_CHECK_TIMEOUT)
            )
        except asyncio.TimeoutError:
            payload = {
                "ok": False,
                "check_server": True,
                "error": "MCP 本地连通性探测超时",
            }
        print(json.dumps(payload, ensure_ascii=False))
        sys.exit(0 if payload["ok"] else 1)
    if args.question is None:
        parser.error("必须提供 question，或使用 --list-kbs、--check-config 或 --check-server")

    try:
        output_mode = "references_first" if args.references_first else "full"
        payload = asyncio.run(query(args.question, args.kb, output_mode=output_mode))
        print(json.dumps(payload, ensure_ascii=False))
        sys.exit(0 if payload["ok"] else 2)
    except Exception as exc:
        print(
            json.dumps(
                {
                    "ok": False,
                    "question": args.question,
                    "answer": "",
                    "error": str(exc),
                },
                ensure_ascii=False,
            )
        )
        sys.exit(1)


if __name__ == "__main__":
    main()
