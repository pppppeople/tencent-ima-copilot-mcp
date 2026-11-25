"""One offline HTTP → real IMA workflow → in-memory MCP contract replay."""

import asyncio
import importlib
import json
import os
import socket
from collections import deque
from types import SimpleNamespace

import aiohttp
import pytest
from fastmcp import Client


class ReplayResponse:
    """The response surface used by aiohttp's post context and IMA consumers."""

    def __init__(self, payload=None, frames=None):
        self.status = 200
        self.payload = payload
        self.headers = {
            "content-type": (
                "application/json" if frames is None else "text/event-stream"
            )
        }
        self.body = (
            b""
            if frames is None
            else b"".join(
                ("data: " + json.dumps(frame, ensure_ascii=False) + "\n\n").encode()
                for frame in frames
            )
        )
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.close()

    async def json(self):
        return self.payload

    async def text(self):
        return json.dumps(self.payload)

    @property
    def content(self):
        async def chunks():
            yield self.body

        return chunks()

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def offline_environment(monkeypatch, tmp_path):
    """Deny DNS/socket egress even if the replay transport is bypassed."""
    attempts = []

    def deny_network(*args, **kwargs):
        attempts.append(True)
        raise AssertionError("Network access is forbidden in the IMA replay")

    for name in (
        "getaddrinfo",
        "gethostbyname",
        "gethostbyname_ex",
        "create_connection",
    ):
        monkeypatch.setattr(socket, name, deny_network)
    for name in ("connect", "connect_ex", "sendto", "sendmsg"):
        if hasattr(socket.socket, name):
            monkeypatch.setattr(socket.socket, name, deny_network)

    # Never inherit credentials, KB aliases, proxies or an existing dotenv file.
    for name in tuple(os.environ):
        if name.upper().startswith("IMA_") or name in (
            "knowledgeBaseId",
            "knowledgeBaseIds",
        ):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("IMA_ENV_FILE", str(tmp_path / "absent.env"))
    monkeypatch.setenv("IMA_RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv(
        "IMA_X_IMA_COOKIE", "IMA-UID=replay-user; IMA-REFRESH-TOKEN=replay-refresh"
    )
    monkeypatch.setenv("IMA_X_IMA_BKN", "replay-bkn")
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_ID", "replay-kb")
    monkeypatch.setenv("IMA_RETRY_COUNT", "0")

    from src import config

    # These classes may already have been imported at test collection time.
    for settings in (config.AppConfig, config.IMAEnvironmentConfig):
        monkeypatch.setattr(
            settings,
            "model_config",
            {**settings.model_config, "env_file": os.environ["IMA_ENV_FILE"]},
        )
    monkeypatch.setattr(config, "config_manager", config.ConfigManager())
    yield config.config_manager
    # Record attempts as well: production exception handling must not hide egress.
    assert attempts == []


async def test_http_qa_replay_reaches_mcp_after_backoff(
    monkeypatch, offline_environment
):
    from src import ima_client as ima_module

    refresh = "/cgi-bin/auth_login/refresh"
    init = "/cgi-bin/session_logic/init_session"
    qa = "/cgi-bin/assistant/qa"
    question = "合成回放问题"
    steps = [
        (
            refresh,
            ReplayResponse(
                payload={
                    "code": 0,
                    "msg": "ok",
                    "token": "replay-access",
                    "token_valid_time": "7200",
                }
            ),
        )
    ]
    for number in range(1, 4):
        steps.append(
            (
                init,
                ReplayResponse(
                    payload={
                        "code": 0,
                        "msg": "ok",
                        "session_id": f"replay-session-{number}",
                    }
                ),
            )
        )
        frames = (
            [{"Code": 3, "Msg": "synthetic busy"}]
            if number < 3
            else [
                {
                    "Type": "blockMessage",
                    "Data": {"text_message": {"Text": "合成回答"}},
                },
                {
                    "Type": "fileList",
                    "Data": {
                        "file_list": {
                            "files": [
                                {
                                    "id": "replay-ref",
                                    "type": 1,
                                    "title": "合成来源",
                                    "jump_url": "https://example.test/replay",
                                }
                            ]
                        }
                    },
                },
            ]
        )
        steps.append((qa, ReplayResponse(frames=frames)))
    pending = deque(steps)
    requests = []
    waits = []
    now = 100.0

    async def replay_request(session, method, url, **kwargs):
        nonlocal now
        # Strict ordering rejects unexpected requests rather than falling through.
        path, response = pending.popleft()
        assert method == "POST" and str(url) == "https://ima.qq.com" + path
        requests.append((path, kwargs))
        now += 0.125
        return response

    async def record_wait(delay):
        nonlocal now
        waits.append(delay)
        now += delay

    monkeypatch.setattr(aiohttp.ClientSession, "_request", replay_request)
    monkeypatch.setattr(ima_module, "time", SimpleNamespace(monotonic=lambda: now))
    # Replace only IMA's wait dependency; MCP/asyncio scheduling stays untouched.
    monkeypatch.setattr(
        ima_module,
        "asyncio",
        SimpleNamespace(**{**vars(asyncio), "sleep": record_wait}),
    )
    monkeypatch.setattr(ima_module.random, "uniform", lambda low, high: 0.5)
    server = importlib.import_module("ima_server_simple")
    monkeypatch.setattr(server, "config_manager", offline_environment)
    monkeypatch.setattr(server, "ima_client", None)
    try:
        async with Client(server.mcp) as client:
            result = await client.call_tool(
                "ask", {"question": question}, raise_on_error=False
            )

        assert not result.is_error
        assert result.structured_content == {
            "ok": True,
            "status": "complete",
            "truncated": False,
            "error_category": None,
            "error": None,
            "retryable": False,
            "recovery_action": None,
            "suggested_action": None,
            "references": [
                {
                    "title": "合成来源",
                    "source_id": "replay-ref",
                    "url": "https://example.test/replay",
                    "order": 1,
                }
            ],
            "reference_count": 1,
            "reference_status": "present",
            "metrics": {
                "queue_ms": 0,
                "total_ms": 13_875,
                "first_text_ms": 13_875,
                "retry_count": 2,
            },
        }
        assert [item.text for item in result.content] == [
            "合成回答",
            "### 📚 参考资料\n\n1. **合成来源**\n\n",
        ]
        assert all(item.type == "text" for item in result.content)
        assert not pending
        assert waits == [4.5, 8.5]
        assert [path for path, _ in requests] == [refresh, init, qa, init, qa, init, qa]
        assert requests[0][1]["json"] == {
            "user_id": "replay-user",
            "refresh_token": "replay-refresh",
            "token_type": 14,
        }
        for _, request in requests[1::2]:
            assert (
                request["json"]["knowledgeBaseInfoWithFolder"]["knowledgeBaseId"]
                == "replay-kb"
            )
        for number, (_, request) in enumerate(requests[2::2], 1):
            assert request["json"]["session_id"] == f"replay-session-{number}"
            assert request["json"]["question"] == question
        for _, request in requests[1:]:
            assert "IMA-TOKEN=replay-access" in request["headers"]["x-ima-cookie"]
            assert request["headers"]["x-ima-bkn"] == "replay-bkn"
        assert all(response.closed for _, response in steps)
    finally:
        if server.ima_client is not None:
            await server.ima_client.close()
