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
from io import StringIO
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

MCP_URL = os.environ.get("IMA_MCP_URL", "http://127.0.0.1:8081/mcp")
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def check_config(knowledge_base_id: str | None = None) -> dict[str, Any]:
    """Inspect local inputs only; never initialize clients or write configuration."""
    from dotenv import dotenv_values
    from dotenv.parser import parse_stream

    errors: list[str] = []
    values: dict[str, Any] = {}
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

    def value(*names: str) -> str:
        for name in names:
            if name.lower() in values:
                return (values[name.lower()] or "").strip()
        return ""

    for name in ("IMA_X_IMA_COOKIE", "IMA_X_IMA_BKN"):
        if not value(name):
            errors.append(f"缺少必需配置或值为空：{name}")

    single = value("IMA_KNOWLEDGE_BASE_ID", "knowledgeBaseId")
    multiple = value("IMA_KNOWLEDGE_BASE_IDS", "knowledgeBaseIds")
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
) -> httpx.AsyncClient:
    """Create a local MCP client that cannot inherit an OS-level proxy."""
    kwargs: dict[str, Any] = {
        "follow_redirects": follow_redirects,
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


def content_to_text(result: Any) -> str:
    parts: list[str] = []
    for item in getattr(result, "content", []) or []:
        text = getattr(item, "text", None)
        if text:
            parts.append(text)
    return "\n\n".join(parts).strip()


async def query(question: str, knowledge_base_id: str | None = None) -> dict[str, Any]:
    async with Client(mcp_transport(MCP_URL), timeout=180) as client:
        if knowledge_base_id:
            result = await client.call_tool(
                "ask_with_kb",
                {"question": question, "knowledge_base_id": knowledge_base_id},
                raise_on_error=False,
            )
        else:
            result = await client.call_tool("ask", {"question": question}, raise_on_error=False)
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
    }
    if not ok:
        payload["error"] = structured.get("error") or "MCP 未返回完整成功结果"
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="Query IMA MCP")
    parser.add_argument("question", nargs="?", help="Question to ask IMA")
    parser.add_argument("--kb", help="Optional knowledge base ID")
    parser.add_argument("--check-config", action="store_true", help="Check local configuration without HTTP requests")
    args = parser.parse_args()

    if args.check_config:
        payload = check_config(args.kb)
        print(json.dumps(payload, ensure_ascii=False))
        sys.exit(0 if payload["ok"] else 1)
    if args.question is None:
        parser.error("必须提供 question，或使用 --check-config")

    try:
        payload = asyncio.run(query(args.question, args.kb))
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
