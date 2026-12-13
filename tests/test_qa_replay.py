"""Offline HTTP → real IMA workflow → in-memory MCP contract replays."""

import asyncio
import importlib
import json
import os
import re
import socket
import sys
from collections import deque
from contextlib import asynccontextmanager
from types import SimpleNamespace
from urllib.parse import urlsplit

import aiohttp
import httpx
import pytest
from fastmcp import Client
from loguru import logger

import query_ima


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

    async def read(self):
        return json.dumps(self.payload).encode()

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
            [{"Code": 3, "Msg": "synthetic private SSE payload"}]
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
    monkeypatch.setattr(query_ima, "mcp_transport", lambda url: server.mcp)
    answers = []
    mcp_results = []
    format_answer = server._answer_tool_result
    call_tool = Client.call_tool

    def capture_answer(result, *args, **kwargs):
        answers.append(result)
        return format_answer(result, *args, **kwargs)

    async def capture_mcp_result(client, *args, **kwargs):
        result = await call_tool(client, *args, **kwargs)
        mcp_results.append(result)
        return result

    monkeypatch.setattr(server, "_answer_tool_result", capture_answer)
    monkeypatch.setattr(Client, "call_tool", capture_mcp_result)
    logs = []
    sink = logger.add(logs.append, level="DEBUG", format="{message} {extra}")
    try:
        payload = await query_ima.query(question)
        (answer,) = answers
        (result,) = mcp_results
        request_id = answer.request_id
        assert re.fullmatch(r"[0-9a-f]{24}", request_id)
        assert payload["request_id"] == request_id
        assert payload["reference_quality"] == "complete"
        assert payload["missing_reference_fields"] == []
        retry_events = [
            {"attempt": 2, "error_category": "api", "delay_ms": 4500},
            {"attempt": 3, "error_category": "api", "delay_ms": 8500},
        ]
        assert answer.model_dump()["retry_events"] == payload["retry_events"] == retry_events
        assert answer.metrics.retry_count == payload["metrics"]["retry_count"] == len(retry_events)

        phases = {
            "🔄 开始刷新 Token": 1,
            "发送问题": 3,
            "SSE 处理完成": 3,
            "Code=3 等待重试": 2,
            "问答耗时与重试统计": 1,
        }
        for message, count in phases.items():
            records = [log for log in logs if log.record["message"] == message]
            assert len(records) == count
            assert {record.record["extra"]["request_id"] for record in records} == {request_id}
        for private_value in (question, "replay-refresh", "replay-access", "replay-bkn"):
            assert private_value not in request_id

        assert not result.is_error
        assert result.structured_content == {
            "ok": True,
            "request_id": request_id,
            "status": "complete",
            "truncated": False,
            "error_category": None,
            "error_stage": None,
            "error": None,
            "retryable": False,
            "recovery_action": None,
            "suggested_action": None,
            "retry_events": retry_events,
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
            "reference_quality": "complete",
            "missing_reference_fields": [],
            "metrics": {
                "queue_ms": 0,
                "total_ms": 13_875,
                "first_text_ms": 13_875,
                "retry_count": 2,
            },
        }
        for response in (result.structured_content, payload):
            serialized = json.dumps(response)
            for private_value in ("replay-refresh", "replay-access", "replay-bkn", "synthetic private SSE payload"):
                assert private_value not in serialized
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
            assert "request_id" not in request["json"]
        for _, request in requests[1:]:
            assert "IMA-TOKEN=replay-access" in request["headers"]["x-ima-cookie"]
            assert request["headers"]["x-ima-bkn"] == "replay-bkn"
        assert all(response.closed for _, response in steps)
    finally:
        logger.remove(sink)
        if server.ima_client is not None:
            await server.ima_client.close()


@pytest.fixture
def compare_replay(monkeypatch, offline_environment, tmp_path):
    from src import ima_client as ima_module

    env_file = tmp_path / "cli.env"
    env_file.touch()
    monkeypatch.setenv("IMA_ENV_FILE", str(env_file))
    monkeypatch.setenv("IMA_KNOWLEDGE_BASE_IDS", "kb-a,kb-fail,kb-b")
    server = importlib.import_module("ima_server_simple")
    monkeypatch.setattr(server, "config_manager", offline_environment)
    monkeypatch.setattr(server, "ima_client", None)
    monkeypatch.setattr(query_ima, "mcp_transport", lambda url: server.mcp)
    events = []
    slow_kbs = set()
    now = 100.0

    async def replay_request(session, method, url, **kwargs):
        nonlocal now
        endpoint = urlsplit(str(url))
        assert method == "POST"
        assert (endpoint.scheme, endpoint.netloc) == ("https", "ima.qq.com")
        if endpoint.path == "/cgi-bin/auth_login/refresh":
            return ReplayResponse(payload={
                "code": 0, "msg": "ok", "token": "replay-access",
                "token_valid_time": "7200",
            })
        now += 0.125
        if endpoint.path == "/cgi-bin/session_logic/init_session":
            kb_id = kwargs["json"]["knowledgeBaseInfoWithFolder"]["knowledgeBaseId"]
            events.append(("init", kb_id))
            if kb_id in slow_kbs:
                now += 1.25
            return ReplayResponse(payload={
                "code": 0, "msg": "ok", "session_id": f"session-{kb_id}",
            })
        assert endpoint.path == "/cgi-bin/assistant/qa"
        kb_id = kwargs["json"]["session_id"].removeprefix("session-")
        assert kwargs["json"]["question"] == "对照问题"
        events.append(("qa", kb_id))
        if kb_id == "kb-fail":
            return ReplayResponse(frames=[{"Code": 17, "Msg": "synthetic failure"}])
        source = {
            "id": f"ref-{kb_id}",
            "type": 1,
            "title": f"{kb_id} 的来源",
            "jump_url": f"https://example.test/{kb_id}",
        }
        return ReplayResponse(frames=[
            {
                "Type": "blockMessage",
                "Data": {"text_message": {"Text": f"{kb_id} 的回答 " * 100}},
            },
            {"Type": "fileList", "Data": {"file_list": {"files": [source]}}},
        ])

    async def forbid_wait(delay):
        pytest.fail(f"Unexpected replay wait: {delay}")

    monkeypatch.setattr(aiohttp.ClientSession, "_request", replay_request)
    monkeypatch.setattr(ima_module, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(
        ima_module, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": forbid_wait})
    )
    def run(capsys, *args):
        try:
            return run_query_cli(monkeypatch, capsys, *args)
        finally:
            if server.ima_client is not None:
                asyncio.run(server.ima_client.close())
                server.ima_client = None

    return run, server, events, slow_kbs


def run_query_cli(monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", ["query_ima.py", "对照问题", *args])
    with pytest.raises(SystemExit) as exc:
        query_ima.main()
    return exc.value.code, capsys.readouterr()


@pytest.mark.parametrize("mode", [(), ("--references-first",)])
def test_compare_cli_matches_single_results(capsys, compare_replay, mode):
    run, _, events, _ = compare_replay
    kb_ids = ["kb-b", "kb-fail", "kb-a"]
    code, output = run(capsys, "--compare-kbs", *kb_ids, *mode)
    payload = json.loads(output.out)

    assert code == 2
    assert payload["ok"] is False and payload["question"] == "对照问题"
    assert events == [(step, kb_id) for kb_id in kb_ids for step in ("init", "qa")]
    results = payload["results"]
    assert [result["knowledge_base_id"] for result in results] == kb_ids
    request_ids = [result["request_id"] for result in results]
    assert all(re.fullmatch(r"[0-9a-f]{24}", request_id) for request_id in request_ids)
    assert len(set(request_ids)) == len(kb_ids)
    for result, kb_id in zip(results, kb_ids):
        single_code, single_output = run(capsys, "--kb", kb_id, *mode)
        single_result = json.loads(single_output.out)
        assert re.fullmatch(r"[0-9a-f]{24}", single_result["request_id"])
        assert single_result["request_id"] not in request_ids
        assert result == {
            "knowledge_base_id": kb_id, **single_result, "request_id": result["request_id"],
        }
        if kb_id == "kb-fail":
            assert single_code == 2 and result["status"] == "failed"
            assert result["error_category"] == "api" and "17" in result["error"]
            assert result["error_stage"] == "stream"
            assert result["references"] == []
        else:
            assert single_code == 0 and result["status"] == "complete"
            assert result["error_stage"] is None
            assert result["answer"].startswith(f"{kb_id} 的回答")
            assert [ref["source_id"] for ref in result["references"]] == [f"ref-{kb_id}"]
            if mode:
                assert result["output_limited"] is True


@pytest.mark.parametrize("total_budget", [(), ("--compare-total-timeout", "600")])
def test_compare_cli_timeout_applies_to_each_kb(capsys, compare_replay, total_budget):
    run, _, events, slow_kbs = compare_replay
    slow_kbs.add("kb-a")
    code, output = run(
        capsys, "--timeout", "0.75", "--compare-kbs", "kb-a", "kb-b", *total_budget,
    )
    timed_out, completed = json.loads(output.out)["results"]
    assert code == 2
    assert timed_out["status"] == "failed"
    assert timed_out["error_category"] == "timeout" and timed_out["error"]
    assert timed_out["error_stage"] == "stream"
    assert completed["status"] == "complete"
    assert events == [("init", "kb-a"), ("init", "kb-b"), ("qa", "kb-b")]

    code, output = run(capsys, "--compare-kbs", "kb-a", "kb-b", *total_budget)
    assert code == 0 and json.loads(output.out)["ok"] is True


def test_compare_cli_total_timeout_preserves_results_and_cancels_query(monkeypatch, capsys):
    started = []
    cancelled = []
    closed = []

    async def call_tool(tool, params, *, raise_on_error):
        assert tool == "ask_with_kb" and not raise_on_error
        assert params["timeout"] == 30
        kb_id = params["knowledge_base_id"]
        started.append(kb_id)
        if kb_id == "kb-c":
            try:
                # Bound the test even if the CLI ignores the overall budget.
                await asyncio.wait_for(asyncio.Future(), timeout=2)
            except asyncio.CancelledError:
                cancelled.append(kb_id)
                raise
        return SimpleNamespace(
            content=[SimpleNamespace(text=f"{kb_id} 的回答")],
            is_error=False,
            structured_content={
                "ok": True, "status": "complete", "request_id": f"request-{kb_id}",
                "references": [{"title": f"{kb_id} 的来源"}],
            },
        )

    @asynccontextmanager
    async def mock_client(transport, *, timeout):
        assert timeout == 180
        try:
            yield SimpleNamespace(call_tool=call_tool)
        finally:
            closed.append(started[-1])

    monkeypatch.setattr(query_ima, "mcp_transport", lambda url: object())
    monkeypatch.setattr(query_ima, "_mcp_client", mock_client)
    kb_ids = ["kb-a", "kb-b", "kb-c", "kb-d"]
    code, output = run_query_cli(
        monkeypatch, capsys, "--timeout", "30", "--compare-total-timeout", "0.5",
        "--compare-kbs", *kb_ids,
    )

    assert code == 2 and output.err == ""
    payload = json.loads(output.out)
    assert payload["ok"] is False
    assert started == closed == kb_ids[:3]
    assert cancelled == ["kb-c"]
    results = payload["results"]
    assert [result["knowledge_base_id"] for result in results] == kb_ids
    assert [result["status"] for result in results] == [
        "complete", "complete", "failed", "not_started",
    ]
    for result, kb_id in zip(results[:2], kb_ids[:2]):
        assert result["ok"] is True
        assert result["request_id"] == f"request-{kb_id}"
        assert result["answer"] == f"{kb_id} 的回答"
        assert result["references"] == [{"title": f"{kb_id} 的来源"}]
    for result in results[2:]:
        assert result["ok"] is False and result["error_category"] == "timeout"
        assert result["request_id"] is None and result["answer"] == ""
        assert result["references"] == []


async def test_compare_checks_deadline_before_starting_each_kb(monkeypatch):
    loop = asyncio.get_running_loop()
    clock = loop.time
    started = []

    async def mock_query(question, kb_id, **kwargs):
        started.append(kb_id)
        monkeypatch.setattr(loop, "time", lambda: clock() + 2)
        return {"ok": True, "status": "complete"}

    monkeypatch.setattr(query_ima, "query", mock_query)
    payload = await query_ima.compare_kbs("对照问题", ["kb-a", "kb-b"], total_timeout=1)

    assert started == ["kb-a"]
    assert [result["status"] for result in payload["results"]] == [
        "complete", "not_started",
    ]


def test_compare_cli_continues_after_mcp_connection_error(monkeypatch, capsys, compare_replay):
    run, server, events, _ = compare_replay
    transports = iter((server.mcp, None, server.mcp))

    def mcp_transport(url):
        transport = next(transports)
        if transport is None:
            raise httpx.ConnectError("synthetic MCP disconnect")
        return transport

    monkeypatch.setattr(query_ima, "mcp_transport", mcp_transport)
    code, output = run(capsys, "--compare-kbs", "kb-a", "kb-fail", "kb-b")
    results = json.loads(output.out)["results"]
    assert code == 2
    assert [result["status"] for result in results] == ["complete", "failed", "complete"]
    assert results[1]["knowledge_base_id"] == "kb-fail"
    assert results[1]["error"] == "network"
    assert results[1]["error_category"] == "network"
    assert results[1]["error_stage"] is None
    assert results[1]["request_id"] is None
    assert results[1]["answer"] == "" and results[1]["references"] == []
    assert events == [("init", "kb-a"), ("qa", "kb-a"), ("init", "kb-b"), ("qa", "kb-b")]


@pytest.mark.parametrize(
    "scenario, stage, category, action, retryable",
    [
        ("queue", "queue", "timeout", "retry_once_after_backoff", True),
        ("refresh_rejected", "auth_refresh", "authentication", "reauthenticate_manually", False),
        ("init_json", "init", "parse", "inspect_parse_diagnostics", False),
        ("stream", "stream", "timeout", "retry_once_after_backoff", True),
        ("qa_json_read", "stream", "payload", "retry_once_after_backoff", True),
        ("qa_json", "parse", "parse", "inspect_parse_diagnostics", False),
        ("partial_sse", "parse", "parse", "review_partial", False),
        ("code3_wait", "retry", "timeout", "retry_once_after_backoff", True),
        ("transient_wait", "retry", "timeout", "retry_once_after_backoff", True),
        ("init_wait", "retry", "timeout", "retry_once_after_backoff", True),
        ("code3_exhausted", "stream", "api", "inspect_api_error", False),
        ("success", None, None, None, False),
    ],
)
async def test_query_error_stage_replay(
    monkeypatch, tmp_path, offline_environment, scenario, stage, category, action, retryable,
):
    from src import ima_client as ima_module

    config = offline_environment.get_config()
    config.retry_count = int(scenario == "transient_wait")
    config.enable_raw_logging = True
    config.raw_log_on_success = True
    config.raw_log_dir = str(tmp_path / "query-stats")
    client = ima_module.IMAAPIClient(config)
    question, answer = "private-question-sentinel", "private-answer-sentinel"
    secret_detail = f"{question} {answer} replay-refresh replay-bkn"
    frames = [{"Text": answer}]
    if scenario.startswith("code3_"):
        frames = [{"Code": 3, "Msg": secret_detail}]
    calls, waits, logs = [], [], []

    async def invalid_json():
        raise json.JSONDecodeError("invalid synthetic data", secret_detail, 0)

    async def incomplete_payload():
        raise aiohttp.ClientPayloadError(secret_detail)

    async def replay_request(session, method, url, **kwargs):
        assert method == "POST"
        path = urlsplit(str(url)).path
        calls.append(path)
        if path == client.refresh_endpoint:
            if scenario == "refresh_rejected":
                return ReplayResponse(payload={"code": 41, "msg": secret_detail})
            return ReplayResponse(payload={"code": 0, "msg": "ok", "token": "replay-access"})
        if path == client.init_session_endpoint:
            if scenario == "init_wait":
                raise TimeoutError(secret_detail)
            response = ReplayResponse(payload={"code": 0, "msg": "ok", "session_id": "test"})
            if scenario == "init_json":
                response.json = invalid_json
            return response
        assert path == client.api_endpoint
        if scenario in {"stream", "transient_wait"}:
            raise TimeoutError(secret_detail)
        if scenario in {"qa_json", "qa_json_read"}:
            response = ReplayResponse()
            response.json = invalid_json
            if scenario == "qa_json_read":
                response.read = incomplete_payload
            return response
        response = ReplayResponse(frames=frames)
        if scenario == "partial_sse":
            response.body = b"data: {bad frame}\n\n" + response.body
        return response

    async def inject_wait(delay):
        waits.append(delay)
        if scenario != "code3_exhausted":
            raise TimeoutError(secret_detail)

    monkeypatch.setattr(aiohttp.ClientSession, "_request", replay_request)
    monkeypatch.setattr(
        ima_module, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": inject_wait}),
    )
    if scenario == "queue":
        async def acquire():
            raise TimeoutError(secret_detail)

        monkeypatch.setattr(client._ask_semaphore, "acquire", acquire)
    sink = logger.add(logs.append, level="DEBUG", format="{message} {extra}")
    try:
        result = await client.ask_question_complete(question)
    finally:
        logger.remove(sink)
        await client.close()

    expected_status = "complete" if stage is None else "partial" if scenario == "partial_sse" else "failed"
    assert result.status == expected_status
    assert (result.error_stage, result.error_category, result.recovery_action) == (stage, category, action)
    assert result.retryable is retryable
    assert bool(result.suggested_action) is (action is not None)
    assert len(waits) == (2 if scenario == "code3_exhausted" else int(stage == "retry"))
    if scenario == "queue":
        assert calls == []
    combined_logs = "".join(logs)
    if scenario == "success":
        (stats_file,) = list((tmp_path / "query-stats").glob("sse_*.log"))
        stats = stats_file.read_text()
        assert json.loads(stats)["response_bytes"] > 0
        assert json.loads(stats)["request_id"] == result.request_id
        combined_logs += stats
    for private_value in (question, answer, "replay-refresh", "replay-access", "replay-bkn"):
        assert private_value not in combined_logs


@pytest.mark.parametrize("timeout", ["0", "-1", "301", "nan"])
def test_compare_cli_rejects_invalid_timeout_before_mcp(monkeypatch, capsys, timeout):
    def forbid_mcp(url):
        pytest.fail("Invalid timeout reached MCP")

    monkeypatch.setattr(query_ima, "mcp_transport", forbid_mcp)
    code, output = run_query_cli(
        monkeypatch, capsys, "--timeout", timeout, "--compare-kbs", "kb-a", "kb-b",
    )
    assert code == 2
    assert output.out == "" and "timeout" in output.err


@pytest.mark.parametrize("args", [
    ("--compare-total-timeout=0", "--compare-kbs", "kb-a"),
    ("--compare-total-timeout=-1", "--compare-kbs", "kb-a"),
    ("--compare-total-timeout=nan", "--compare-kbs", "kb-a"),
    ("--compare-total-timeout=inf", "--compare-kbs", "kb-a"),
    ("--compare-total-timeout=invalid", "--compare-kbs", "kb-a"),
    ("--compare-total-timeout=1",),
])
def test_cli_rejects_invalid_compare_total_timeout_before_mcp(monkeypatch, capsys, args):
    def forbid_mcp(url):
        pytest.fail("Invalid overall budget reached MCP")

    monkeypatch.setattr(query_ima, "mcp_transport", forbid_mcp)
    code, output = run_query_cli(monkeypatch, capsys, *args)
    assert code == 2
    assert output.out == "" and "--compare-total-timeout" in output.err
