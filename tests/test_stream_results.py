"""Synthetic response consumption, completeness and retry regressions (no IMA IO)."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
from loguru import logger
from tenacity import wait_none

from src.ima_client import AuthenticationError, IMAAPIClient, StreamParseError, current_query_request_id
from src.models import IMAConfig, KnowledgeBaseMessage, MessageType, TextMessage


def text_frame(text):
    return {"Type": "blockMessage", "Data": {"text_message": {"Text": text}}}


def sse(*frames, trailing_newline=True):
    body = "\n\n".join("data: " + json.dumps(frame, ensure_ascii=False) for frame in frames)
    return (body + ("\n\n" if trailing_newline else "")).encode()


class Response:
    def __init__(self, chunks=(), error=None, content_type="text/event-stream", data=None):
        self.chunks = chunks
        self.error = error
        self.headers = {"content-type": content_type}
        self.data = data
        self.status = 200
        self.closed = False
        self.iterations = 0
        self.json_reads = 0

    @property
    def content(self):
        async def chunks():
            self.iterations += 1
            for chunk in self.chunks:
                yield chunk
            if self.error:
                raise self.error
        return chunks()

    async def json(self):
        self.json_reads += 1
        return self.data

    async def read(self):
        if self.error:
            raise self.error

    def close(self):
        self.closed = True


@pytest.fixture
def client():
    return IMAAPIClient(IMAConfig(
        x_ima_cookie="test-cookie", x_ima_bkn="test-bkn",
        knowledge_base_id="test-kb", client_id="test-client", retry_count=0,
    ))


def attach_response(client, monkeypatch, response):
    monkeypatch.setattr(client, "ensure_valid_token", AsyncMock(return_value=True))
    monkeypatch.setattr(client, "init_session", AsyncMock(return_value="test-session"))
    post = AsyncMock(return_value=response)
    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=SimpleNamespace(post=post)))
    return post


@pytest.fixture
def advance_query_clock(monkeypatch):
    from src import ima_client as module

    now = 100.0

    def advance(milliseconds):
        nonlocal now
        now += milliseconds / 1000

    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now))
    return advance


@pytest.mark.parametrize("status, category, first_text_ms, total_ms", [
    ("complete", None, 60, 110),
    ("partial", "payload", 60, 110),
    ("failed", "timeout", None, 200),
])
async def test_query_metrics_for_stream_outcomes(
    client, monkeypatch, advance_query_clock, status, category, first_text_ms, total_ms,
):
    question = "synthetic-metrics-question"
    first_answer = "synthetic-metrics-first-answer"
    last_answer = "synthetic-metrics-last-answer"

    class TimedResponse(Response):
        @property
        def content(self):
            return chunks()

    async def chunks():
        advance_query_clock(25)
        yield sse(reference_frame([{"id": "test-ref", "title": "合成资料"}]), text_frame("   "))
        if category == "timeout":
            try:
                await asyncio.Event().wait()
            finally:
                advance_query_clock(160)
            return
        advance_query_clock(20)
        yield sse(text_frame(first_answer))
        advance_query_clock(40)
        yield sse(text_frame(last_answer))
        advance_query_clock(10)
        if category == "payload":
            raise aiohttp.ClientPayloadError("synthetic truncated stream")

    response = TimedResponse()
    post = attach_response(client, monkeypatch, response)

    async def init_session(**kwargs):
        advance_query_clock(15)
        return "test-session"

    monkeypatch.setattr(client, "init_session", init_session)
    logs = []
    sink_id = logger.add(logs.append, format="{message} {extra}", diagnose=False)
    try:
        result = await client.ask_question_complete(question, timeout=0.2)
    finally:
        logger.remove(sink_id)

    assert result.status == status and result.error_category == category
    assert result.reference_count == 1 and post.await_count == 1 and response.closed
    metrics = result.metrics.model_dump()
    assert metrics == {
        "queue_ms": 0, "total_ms": total_ms, "first_text_ms": first_text_ms, "retry_count": 0,
    }
    metric_logs = [entry for entry in logs if entry.record["message"] == "问答耗时与重试统计"]
    assert result.request_id
    assert len(metric_logs) == 1 and metric_logs[0].record["extra"] == {
        "metrics": metrics, "request_id": result.request_id,
    }
    output = json.dumps(metrics) + "".join(logs)
    for sensitive in (question, first_answer, last_answer, "test-cookie", "test-bkn"):
        assert sensitive not in output
    assert client.raw_log_dir is None


async def test_query_metrics_include_successful_queue_wait(client, monkeypatch, advance_query_clock):
    response = Response([sse(text_frame("回答"))])
    post = attach_response(client, monkeypatch, response)
    semaphore = client._ask_semaphore
    acquire = semaphore.acquire
    queued = asyncio.Event()

    async def acquire_slot():
        queued.set()
        return await acquire()

    async def send(*args, **kwargs):
        advance_query_clock(50)
        return response

    post.side_effect = send
    async with semaphore:
        monkeypatch.setattr(semaphore, "acquire", acquire_slot)
        query = asyncio.create_task(client.ask_question_complete("test"))
        await asyncio.wait_for(queued.wait(), timeout=1)
        post.assert_not_awaited()
        advance_query_clock(125)

    result = await asyncio.wait_for(query, timeout=1)
    assert result.status == "complete"
    assert result.metrics.model_dump() == {
        "queue_ms": 125, "total_ms": 175, "first_text_ms": 175, "retry_count": 0,
    }


@pytest.mark.parametrize("wire_format", ["sse", "json"])
@pytest.mark.parametrize("signal", [
    {"Code": 41, "Msg": ""},
    {"code": "110031", "msg": ""},
    {"Msg": "TOKEN SESSION EXPIRED"},
    {"msg": "会话已过期，请重新登录"},
    {"msg": "Code: 41"},
    {"msg": "IMA error 110031"},
])
async def test_expired_reused_session_rebuilds_and_retries(
    client, monkeypatch, wire_format, signal
):
    if wire_format == "sse":
        expired = Response([sse(signal)])
    else:
        expired = Response(content_type="application/json", data=signal)
    answer = Response([sse(text_frame("新会话回答"))])
    post = attach_response(client, monkeypatch, expired)
    request_ids = []

    async def send(*args, **kwargs):
        request_ids.append(current_query_request_id())
        return next(responses)

    async def rebuild():
        assert expired.closed
        return "new-session"

    client.init_session.side_effect = rebuild
    responses = iter((expired, answer))
    post.side_effect = send
    messages = []
    async for message in client.ask_question("test", "old-session"):
        assert current_query_request_id() is None
        messages.append(message)

    client.init_session.assert_awaited_once_with()
    requests = [call.kwargs["json"] for call in post.await_args_list]
    assert [request["session_id"] for request in requests] == ["old-session", "new-session"]
    assert len(request_ids) == 2 and request_ids[0] and request_ids[0] == request_ids[1]
    assert [request["question"] for request in requests] == ["test", "test"]
    assert [message.content for message in messages] == ["新会话回答"]
    assert expired.closed and answer.closed


async def test_second_expiry_is_returned_without_another_rebuild(client, monkeypatch):
    expired, still_expired = (Response([sse({"Code": 41})]) for _ in range(2))
    post = attach_response(client, monkeypatch, expired)
    post.side_effect = [expired, still_expired]

    messages = [msg async for msg in client.ask_question("test", "old-session")]

    client.init_session.assert_awaited_once_with()
    assert post.await_count == 2 and expired.closed and still_expired.closed
    assert [message.type for message in messages] == [MessageType.SYSTEM]
    assert client._collect_system_codes(messages) == [41]


@pytest.mark.parametrize("signal", [
    {"Code": 410, "Msg": "Code: 410"},
    {"code": 1100310, "msg": "1100310"},
    {"code": 7, "msg": "session expired"},
    {"code": 600001, "msg": "token session expired"},
    {"code": 41, "msg": "refresh key expired"},
    {"code": 41, "msg": "Authentication failed"},
    {"code": 403, "msg": "unauthorized"},
])
async def test_unrecognized_or_authentication_api_error_does_not_rebuild(
    client, monkeypatch, signal
):
    post = attach_response(client, monkeypatch, Response([sse(signal)]))

    messages = [msg async for msg in client.ask_question("test", "old-session")]

    client.init_session.assert_not_awaited()
    post.assert_awaited_once()
    assert [message.type for message in messages] == [MessageType.SYSTEM]
    assert messages[0].content == str(signal)


@pytest.mark.parametrize("expiry_first", [False, True])
async def test_reused_session_with_partial_answer_is_not_resent(
    client, monkeypatch, expiry_first
):
    frames = [text_frame("部分回答"), {"Code": 41}]
    content = ["部分回答", "{'Code': 41}"]
    if expiry_first:
        frames.reverse()
        content.reverse()
    response = Response([sse(*frames)])
    post = attach_response(client, monkeypatch, response)

    messages = [msg async for msg in client.ask_question("test", "old-session")]

    client.init_session.assert_not_awaited()
    post.assert_awaited_once()
    assert [message.content for message in messages] == content
    assert response.closed


async def test_json_expiry_with_partial_answer_keeps_original_messages(client, monkeypatch):
    response = Response(content_type="application/json", data={
        "code": 41, "msgs": [{"type": 3, "content": {"answer": "部分回答"}}],
    })
    post = attach_response(client, monkeypatch, response)

    messages = [msg async for msg in client.ask_question("test", "old-session")]

    client.init_session.assert_not_awaited()
    post.assert_awaited_once()
    assert [message.content for message in messages] == ["部分回答", "{'Code': 41}"]
    assert response.json_reads == 1 and response.closed


@pytest.mark.parametrize(
    "failure", ["authentication", "http-401", "network", "stream-network"]
)
async def test_reused_session_does_not_rebuild_on_auth_or_transport_failure(
    client, monkeypatch, failure
):
    error = aiohttp.ClientConnectionError("token session expired")
    response = Response([sse({"Code": 41})], error=error)
    post = attach_response(client, monkeypatch, response)
    if failure == "authentication":
        client.ensure_valid_token.side_effect = AuthenticationError("token session expired")
        expected_error = AuthenticationError
    elif failure == "http-401":
        response.status = 401
        response.text = AsyncMock(return_value='{"code": 41}')
        expected_error = ValueError
    else:
        expected_error = aiohttp.ClientConnectionError
        if failure == "network":
            post.side_effect = error

    with pytest.raises(expected_error):
        _ = [msg async for msg in client.ask_question("test", "old-session")]

    client.init_session.assert_not_awaited()
    assert post.await_count == (0 if failure == "authentication" else 1)


@pytest.mark.parametrize("rebuild_fails", [False, True])
async def test_concurrent_reuse_shares_one_rebuild(client, monkeypatch, rebuild_fails):
    late_request_sent = asyncio.Event()
    deliver_late_expiry = asyncio.Event()
    post = attach_response(client, monkeypatch, None)

    async def respond(url, *, json, headers):
        if json["session_id"] == "old-session":
            if json["question"] == "late":
                late_request_sent.set()
                await deliver_late_expiry.wait()
            return Response([sse({"Code": 41})])
        assert json["session_id"] == "test-session"
        return Response([sse(text_frame(json["question"]))])

    post.side_effect = respond
    if rebuild_fails:
        client.init_session.side_effect = aiohttp.ClientConnectionError("synthetic")

    async def ask(question):
        return [
            message.content
            async for message in client.ask_question(question, "old-session")
        ]

    late = asyncio.create_task(ask("late"))
    try:
        await asyncio.wait_for(late_request_sent.wait(), timeout=1)
        if rebuild_fails:
            with pytest.raises(aiohttp.ClientConnectionError):
                await asyncio.wait_for(ask("early"), timeout=1)
        else:
            assert await asyncio.wait_for(ask("early"), timeout=1) == ["early"]
    finally:
        deliver_late_expiry.set()
        [result] = await asyncio.wait_for(
            asyncio.gather(late, return_exceptions=True), timeout=1
        )

    if rebuild_fails:
        assert isinstance(result, aiohttp.ClientConnectionError)
    else:
        assert result == ["late"]
    client.init_session.assert_awaited_once_with()
    assert post.await_count == (2 if rebuild_fails else 4)
    assert not client._active_session_reuses


async def test_cancelling_one_waiter_preserves_shared_rebuild(client, monkeypatch):
    rebuild_started = asyncio.Event()
    finish_rebuild = asyncio.Event()
    second_qa_sent = asyncio.Event()
    post = attach_response(client, monkeypatch, None)

    async def rebuild():
        rebuild_started.set()
        await finish_rebuild.wait()
        return "new-session"

    async def respond(url, *, json, headers):
        if json["session_id"] == "old-session":
            if json["question"] == "second":
                second_qa_sent.set()
            return Response([sse({"Code": 41})])
        assert json["session_id"] == "new-session"
        return Response([sse(text_frame(json["question"]))])

    client.init_session.side_effect = rebuild
    post.side_effect = respond

    async def ask(question):
        return [
            message.content
            async for message in client.ask_question(question, "old-session")
        ]

    first = asyncio.create_task(ask("first"))
    second = asyncio.create_task(ask("second"))
    try:
        await asyncio.wait_for(rebuild_started.wait(), timeout=1)
        await asyncio.wait_for(second_qa_sent.wait(), timeout=1)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, timeout=1)
        finish_rebuild.set()
        assert await asyncio.wait_for(second, timeout=1) == ["second"]
    finally:
        finish_rebuild.set()
        await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), timeout=1)

    client.init_session.assert_awaited_once_with()
    assert post.await_count == 3
    assert not client._active_session_reuses


@pytest.mark.parametrize("complete", [False, True])
async def test_fresh_session_keeps_original_expiry_behavior(client, monkeypatch, complete):
    post = attach_response(client, monkeypatch, Response([sse({"Code": 41})]))
    if complete:
        result = await client.ask_question_complete("test", knowledge_base_id="explicit-kb")
        client.init_session.assert_awaited_once_with(knowledge_base_id="explicit-kb")
        assert (result.status, result.error_category, result.truncated) == ("failed", "api", False)
        messages = result.messages
    else:
        messages = [msg async for msg in client.ask_question("test")]
        client.init_session.assert_awaited_once_with()

    post.assert_awaited_once()
    assert post.await_args.kwargs["json"]["session_id"] == "test-session"
    assert client._collect_system_codes(messages) == [41]


async def collect(client, response):
    return [msg async for msg in client._process_response(response, trace_id="test")]


@pytest.mark.parametrize("frames", [
    [text_frame("短回答")],
    [{"Text": "旧格式"}],
    [{"content": "旧内容"}],
    [text_frame("甲"), text_frame("乙")],
])
@pytest.mark.parametrize("trailing_newline", [False, True])
async def test_short_sse_consumed_once(client, frames, trailing_newline):
    response = Response([sse(*frames, trailing_newline=trailing_newline)])
    messages = await collect(client, response)
    assert len(messages) == len(frames)
    assert response.iterations == 1 and response.json_reads == 0
    assert response.closed


@pytest.mark.parametrize("chunk_size", [2, 65536])
async def test_references_and_multibyte_chunks_are_not_replayed(client, monkeypatch, chunk_size):
    wire = sse(text_frame("你好"), {
        "Type": "fileList", "Data": {"file_list": {"files": [
            {"id": "ref-1", "type": 1, "title": "合成资料"}
        ]}},
    }, text_frame("！"), trailing_newline=False)
    # 字节切片故意把中文字符拆开。
    response = Response([wire[i:i + chunk_size] for i in range(0, len(wire), chunk_size)])
    attach_response(client, monkeypatch, response)
    result = await client.ask_question_complete("test")
    assert result.status == "complete" and not result.truncated
    assert client._extract_text_content(result.messages) == "你好！"
    assert len(client._extract_knowledge_info(result.messages)) == 1
    assert sum(isinstance(msg, KnowledgeBaseMessage) for msg in result.messages) == 1


@pytest.mark.parametrize("trailing_newline", [False, True])
async def test_bad_frame_is_explicit_partial_without_replay(client, monkeypatch, trailing_newline):
    wire = sse(text_frame("前")) + b'data: {broken}\n\n' + sse(
        text_frame("后"), trailing_newline=trailing_newline
    )
    response = Response([wire])
    attach_response(client, monkeypatch, response)
    result = await client.ask_question_complete("test")
    assert result.status == "partial" and result.truncated
    assert result.error_category == "parse" and "截断" in result.error
    assert client._extract_text_content(result.messages) == "前后"
    assert response.iterations == 1


async def test_only_bad_frames_fail_explicitly(client):
    response = Response([b'data: {broken}'])
    with pytest.raises(StreamParseError) as error:
        await collect(client, response)
    assert error.value.diagnostics.model_dump() == {
        "frames_total": 1, "frames_invalid": 1, "last_event": "invalid_json",
        "invalid_frames": [{"frame_index": 1, "reason": "invalid_json"}],
    }
    assert response.iterations == 1 and response.closed


async def test_sse_control_fields_and_done_keep_answer_complete(client, monkeypatch):
    response = Response([
        b': keepalive\nevent: update\nid: 1\nretry: 10\ndata:\n'
        + sse({"Type": "loading"}, text_frame("ok"))
        + b'data: [DONE]'
    ])
    post = attach_response(client, monkeypatch, response)
    result = await client.ask_question_complete("test")
    assert result.status == "complete" and not result.truncated
    assert result.diagnostics is None
    assert result.model_dump(include={
        "references", "reference_count", "reference_status",
        "reference_quality", "missing_reference_fields",
    }) == {
        "references": [], "reference_count": 0, "reference_status": "absent",
        "reference_quality": "absent", "missing_reference_fields": [],
    }
    assert client._extract_text_content(result.messages) == "ok"
    assert response.iterations == 1 and response.json_reads == 0 and post.await_count == 1


async def test_sse_parse_summary_is_safe_even_with_raw_logging_enabled(
    client, monkeypatch, tmp_path
):
    raw_dir = tmp_path / "raw"
    client = IMAAPIClient(client.config.model_copy(update={
        "enable_raw_logging": True, "raw_log_dir": str(raw_dir), "raw_log_on_success": True,
    }))
    question = "synthetic-question-body"
    first_answer = "synthetic-answer-start"
    last_answer = "synthetic-answer-end"
    auth_token = "synthetic-auth-header"
    cookie_value = "synthetic-response-cookie"
    malformed_json = f'data: {{"unfinished":"Cookie: {cookie_value}\n\n'.encode()
    wire = (
        b': keepalive\nevent: synthetic-untrusted-event\nid: 1\nretry: 10\ndata:\n'
        + sse(text_frame(first_answer), {"Type": "loading"})
        + malformed_json
        + sse(
            {"Type": "loading"},
            {"type": "knowledgeBase", "medias": f"Authorization: Bearer {auth_token}"},
            text_frame(last_answer),
        )
        + b'data: [DONE]'
    )
    response = Response([wire[:47], wire[47:]])
    post = attach_response(client, monkeypatch, response)
    logs = []
    sink_id = logger.add(logs.append, format="{message} {extra}", diagnose=False)
    try:
        result = await client.ask_question_complete(question)
    finally:
        logger.remove(sink_id)

    assert result.status == "partial" and result.truncated and result.error_category == "parse"
    assert client._extract_text_content(result.messages) == first_answer + last_answer
    summary = result.diagnostics.model_dump()
    assert summary == {
        "frames_total": 6, "frames_invalid": 2, "last_event": "invalid_frame",
        "invalid_frames": [
            {"frame_index": 3, "reason": "invalid_json"},
            {"frame_index": 5, "reason": "invalid_frame"},
        ],
    }
    summary_logs = [entry for entry in logs if entry.record["message"] == "SSE 解析异常"]
    assert len(summary_logs) == 1 and summary_logs[0].record["extra"]["diagnostics"] == summary
    output = json.dumps(summary) + result.error + "".join(logs)
    for sensitive in (
        question, first_answer, last_answer, "synthetic-untrusted-event",
    ):
        assert sensitive not in output
    serialized_result = result.model_dump_json()
    for credential in (auth_token, cookie_value, "test-cookie", "test-bkn"):
        assert credential not in output and credential not in serialized_result
    assert not list(raw_dir.iterdir())
    assert response.iterations == 1 and response.json_reads == 0 and post.await_count == 1


async def test_sse_invalid_frames_limit_preserves_total_and_later_answer(client, monkeypatch):
    wire = (
        sse({"Type": "loading"})
        + b"data: {broken}\n\n" * 11
        + sse([], text_frame("后续有效回答"), trailing_newline=False)
    )
    response = Response([wire])
    post = attach_response(client, monkeypatch, response)
    result = await client.ask_question_complete("test")

    assert result.status == "partial" and result.truncated and result.error_category == "parse"
    assert client._extract_text_content(result.messages) == "后续有效回答"
    assert result.diagnostics.model_dump() == {
        "frames_total": 14, "frames_invalid": 12, "last_event": "invalid_frame",
        "invalid_frames": [
            {"frame_index": index, "reason": "invalid_json"} for index in range(2, 12)
        ],
    }
    assert response.iterations == 1 and response.closed and post.await_count == 1


@pytest.mark.parametrize("invalid_bytes", [b"\xff", b"\xe4"])
async def test_sse_utf8_failure_has_safe_summary(client, monkeypatch, invalid_bytes):
    response = Response([sse(text_frame("已收到")), invalid_bytes])
    post = attach_response(client, monkeypatch, response)
    result = await client.ask_question_complete("test")
    assert result.status == "partial" and result.error_category == "parse"
    assert result.diagnostics.model_dump() == {
        "frames_total": 1, "frames_invalid": 0, "last_event": "invalid_utf8",
        "invalid_frames": [],
    }
    assert response.iterations == 1 and response.json_reads == 0 and post.await_count == 1


async def test_json_legacy_answer_and_reference_have_one_entrypoint(client, monkeypatch):
    response = Response(content_type="application/json; charset=utf-8", data={"msgs": [{
        "type": 3, "content": {
            "answer": json.dumps({"Text": "旧 JSON 回答"}),
            "context_refs": json.dumps({"medias": [{"id": "ref", "type": 1, "title": "资料"}]}),
        },
    }]})
    attach_response(client, monkeypatch, response)
    result = await client.ask_question_complete("test")
    assert result.status == "complete"
    assert client._extract_text_content(result.messages) == "旧 JSON 回答"
    assert len(client._extract_knowledge_info(result.messages)) == 1
    assert response.json_reads == 1 and response.iterations == 0 and response.closed


@pytest.mark.parametrize("error, category", [
    (asyncio.TimeoutError(), "timeout"),
    (aiohttp.ClientPayloadError("synthetic"), "payload"),
    (aiohttp.ClientConnectionError("synthetic"), "network"),
    (RuntimeError("synthetic"), "response"),
])
async def test_stream_interruption_never_becomes_complete(client, monkeypatch, error, category):
    response = Response([sse(text_frame("已收到"))], error=error)
    post = attach_response(client, monkeypatch, response)
    result = await client.ask_question_complete("test")
    assert result.status == "partial" and result.truncated
    assert result.error_category == category and "截断" in result.error
    assert client._extract_text_content(result.messages) == "已收到"
    assert post.await_count == 1 and response.closed


async def test_deadline_during_silent_stream_preserves_partial(client, monkeypatch):
    async def stream(*args, **kwargs):
        yield TextMessage(type=MessageType.TEXT, content="开头", text="开头")
        await asyncio.Event().wait()
    monkeypatch.setattr(client, "init_session", AsyncMock(return_value="session"))
    monkeypatch.setattr(client, "_ask_question_once", stream)
    result = await client.ask_question_complete("test", timeout=0.02)
    assert result.status == "partial" and result.error_category == "timeout"
    assert client._extract_text_content(result.messages) == "开头"


async def test_queue_and_session_setup_share_one_deadline(client, monkeypatch):
    from src import ima_client as module

    now = 100.0
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now))
    semaphore = client._ask_semaphore
    acquire = semaphore.acquire
    queued = asyncio.Event()
    stream_started = asyncio.Event()

    async def acquire_slot():
        queued.set()
        await acquire()

    async def init_session(**kwargs):
        nonlocal now
        now += 6
        return "test-session"

    async def stream(*args, **kwargs):
        stream_started.set()
        yield TextMessage(type=MessageType.TEXT, content="回答", text="回答")

    init = AsyncMock(side_effect=init_session)
    monkeypatch.setattr(client, "init_session", init)
    monkeypatch.setattr(client, "_ask_question_once", stream)
    async with semaphore:
        monkeypatch.setattr(semaphore, "acquire", acquire_slot)
        request = asyncio.create_task(client.ask_question_complete("test", timeout=30))
        await asyncio.wait_for(queued.wait(), timeout=1)
        now += 25

    result = await asyncio.wait_for(request, timeout=1)
    assert result.status == "failed" and result.error_category == "timeout"
    init.assert_awaited_once()
    assert not stream_started.is_set()
    assert result.metrics.model_dump() == {
        "queue_ms": 25_000, "total_ms": 31_000, "first_text_ms": None, "retry_count": 0,
    }


@pytest.mark.parametrize("phase", ["refresh", "init"])
async def test_deadline_cancels_setup_without_retry(client, monkeypatch, phase):
    client.config.retry_count = 2
    client.config.user_id = "test-user"
    client.config.refresh_token = "test-refresh"
    expected_url = client.base_url + (
        client.refresh_endpoint if phase == "refresh" else client.init_session_endpoint
    )
    if phase == "init":
        monkeypatch.setattr(client, "ensure_valid_token", AsyncMock(return_value=True))
    requests = []
    cancelled = asyncio.Event()

    @asynccontextmanager
    async def post(url, **kwargs):
        requests.append(url)
        try:
            await asyncio.Event().wait()
            yield
        finally:
            cancelled.set()

    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=SimpleNamespace(post=post)))
    result = await asyncio.wait_for(client.ask_question_complete("test", timeout=0.15), timeout=2)
    assert result.status == "failed" and result.error_category == "timeout"
    assert requests == [expected_url] and cancelled.is_set()


@pytest.mark.parametrize("retry_kind", ["network", "code3"])
async def test_deadline_expires_in_backoff_without_retry(client, monkeypatch, retry_kind):
    from src import ima_client as module

    client.config.retry_count = 2
    response = (Response(error=aiohttp.ClientConnectionError("synthetic"))
                if retry_kind == "network" else Response([sse({"Code": 3})]))
    post = attach_response(client, monkeypatch, response)
    waits = []

    async def backoff(delay):
        waits.append(delay)
        await asyncio.Event().wait()

    monkeypatch.setattr(module, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": backoff}))
    result = await asyncio.wait_for(client.ask_question_complete("test", timeout=0.15), timeout=2)
    assert result.status == "failed" and result.error_category == "timeout"
    assert len(waits) == 1 and post.await_count == 1 and response.closed
    assert result.metrics.retry_count == 0 and result.metrics.first_text_ms is None
    assert result.retry_events == []


@pytest.mark.parametrize("cancel_on_acquire", [False, True], ids=["queued", "slot-handoff"])
async def test_query_cancellation_at_queue_releases_slot(client, monkeypatch, cancel_on_acquire):
    client.config.retry_count = 2
    post = attach_response(client, monkeypatch, Response([sse(text_frame("下一条回答"))]))
    semaphore = client._ask_semaphore
    acquire = semaphore.acquire
    queued = asyncio.Event()

    async def acquire_slot():
        queued.set()
        await acquire()
        if cancel_on_acquire:
            # The acquisition finishes in the same loop turn as cancellation.
            query.cancel()

    async with semaphore:
        with monkeypatch.context() as patch:
            patch.setattr(semaphore, "acquire", acquire_slot)
            query = asyncio.create_task(client.ask_question_complete("取消的查询"))
            try:
                await asyncio.wait_for(queued.wait(), timeout=1)
            except BaseException:
                query.cancel()
                await asyncio.gather(query, return_exceptions=True)
                raise
            if not cancel_on_acquire:
                query.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(query, timeout=1)
                assert semaphore.locked()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(query, timeout=1)
    client.init_session.assert_not_awaited()
    post.assert_not_awaited()
    assert not semaphore.locked()

    result = await asyncio.wait_for(client.ask_question_complete("下一条查询"), timeout=1)
    assert result.status == "complete"
    assert client._extract_text_content(result.messages) == "下一条回答"
    post.assert_awaited_once()


async def test_query_cancellation_during_stream_closes_response_without_retry(client, monkeypatch):
    client.config.retry_count = 2
    reading = asyncio.Event()
    reader_finished = asyncio.Event()

    class BlockingResponse(Response):
        @property
        async def content(self):
            reading.set()
            try:
                await asyncio.Event().wait()
                yield sse(text_frame("被取消的回答"))
            finally:
                reader_finished.set()

    response = BlockingResponse()
    post = attach_response(client, monkeypatch, response)
    post.side_effect = [response, Response([sse(text_frame("下一条回答"))])]
    query = asyncio.create_task(client.ask_question_complete("取消的查询"))
    try:
        await asyncio.wait_for(reading.wait(), timeout=1)
        assert client._ask_semaphore.locked()
        assert not response.closed
    finally:
        query.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(query, timeout=1)

    assert reader_finished.is_set() and response.closed
    assert not client._ask_semaphore.locked()
    client.init_session.assert_awaited_once()
    post.assert_awaited_once()

    result = await asyncio.wait_for(client.ask_question_complete("下一条查询"), timeout=1)
    assert result.status == "complete"
    assert client._extract_text_content(result.messages) == "下一条回答"
    assert post.await_count == 2


@pytest.mark.parametrize("retry_kind", ["network", "code3"])
async def test_query_cancellation_during_backoff_does_not_retry(client, monkeypatch, retry_kind):
    from src import ima_client as module

    client.config.retry_count = 2
    response = (Response(error=aiohttp.ClientConnectionError("synthetic"))
                if retry_kind == "network" else Response([sse({"Code": 3})]))
    post = attach_response(client, monkeypatch, response)
    post.side_effect = [response, Response([sse(text_frame("下一条回答"))])]
    backing_off = asyncio.Event()
    backoff_finished = asyncio.Event()

    async def backoff(delay):
        backing_off.set()
        try:
            await asyncio.Event().wait()
        finally:
            backoff_finished.set()

    monkeypatch.setattr(module, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": backoff}))
    query = asyncio.create_task(client.ask_question_complete("取消的查询"))
    try:
        await asyncio.wait_for(backing_off.wait(), timeout=1)
        assert client._ask_semaphore.locked()
        assert response.closed
    finally:
        query.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(query, timeout=1)

    assert backoff_finished.is_set()
    assert not client._ask_semaphore.locked()
    client.init_session.assert_awaited_once()
    post.assert_awaited_once()

    result = await asyncio.wait_for(client.ask_question_complete("下一条查询"), timeout=1)
    assert result.status == "complete"
    assert client._extract_text_content(result.messages) == "下一条回答"
    assert post.await_count == 2
    assert result.metrics.retry_count == 0 and result.retry_events == []


async def test_python_client_rejects_budget_above_cap(client, monkeypatch):
    init = AsyncMock()
    monkeypatch.setattr(client, "init_session", init)
    with pytest.raises(ValueError, match="300"):
        await client.ask_question_complete("test", timeout=301)
    init.assert_not_awaited()


@pytest.mark.parametrize("error_type, category", [
    (aiohttp.ClientConnectionError, "network"),
    (aiohttp.ClientPayloadError, "payload"),
])
async def test_no_text_network_failure_is_retried(client, monkeypatch, error_type, category):
    import src.ima_client as module

    backoff = AsyncMock()
    monkeypatch.setattr(module, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": backoff}))
    client.config.retry_count = 1
    sensitive = "Cookie: test-cookie; X-Ima-Bkn: test-bkn"
    responses = [Response(error=error_type(sensitive)), Response([sse(text_frame("成功"))])]
    post = attach_response(client, monkeypatch, responses[0])
    post.side_effect = responses
    result = await client.ask_question_complete("test")
    assert result.status == "complete" and post.await_count == 2
    assert client._extract_text_content(result.messages) == "成功"
    backoff.assert_awaited_once_with(1)
    assert result.metrics.retry_count == len(result.retry_events) == 1
    assert result.model_dump()["retry_events"] == [
        {"attempt": 2, "error_category": category, "delay_ms": 1000},
    ]
    assert "test-cookie" not in result.model_dump_json()
    assert "test-bkn" not in result.model_dump_json()


async def test_no_text_exhausted_network_failure_has_category(client, monkeypatch):
    attach_response(client, monkeypatch, Response(error=aiohttp.ClientConnectionError("synthetic")))
    result = await client.ask_question_complete("test")
    assert result.status == "failed" and result.error_category == "network"
    assert not result.messages and not result.truncated


@pytest.mark.parametrize("error", [asyncio.TimeoutError(), aiohttp.ClientConnectionError("synthetic")])
async def test_refresh_network_errors_reach_tenacity(client, monkeypatch, error):
    client.config.user_id = "test-user"
    client.config.refresh_token = "test-refresh"
    response = SimpleNamespace(status=200, text=AsyncMock(return_value='{}'), json=AsyncMock(return_value={
        "code": 0, "msg": "ok", "token": "test-access", "token_valid_time": "7200",
    }))
    calls = []

    @asynccontextmanager
    async def post(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise error
        yield response

    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=SimpleNamespace(post=post)))
    refresh = IMAAPIClient.refresh_token.retry_with(wait=wait_none())
    assert await refresh(client) is True
    assert len(calls) == 2 and client._last_auth_error is None


async def test_refresh_auth_failure_is_not_retried_as_network(client, monkeypatch):
    client.config.user_id = "test-user"
    client.config.refresh_token = "test-refresh"
    response = SimpleNamespace(status=200, text=AsyncMock(return_value='{}'), json=AsyncMock(return_value={
        "code": 41, "msg": "synthetic expired",
    }))
    calls = []

    @asynccontextmanager
    async def post(*args, **kwargs):
        calls.append(1)
        yield response

    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=SimpleNamespace(post=post)))
    assert await client.refresh_token() is False
    assert len(calls) == 1 and client._last_auth_error == "synthetic expired"
    assert not client._should_retry_ask_exception(AuthenticationError("synthetic"))


async def test_code3_exhaustion_is_failed_and_not_success(client, monkeypatch):
    import src.ima_client as module

    backoff = AsyncMock()
    monkeypatch.setattr(module, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": backoff}))
    monkeypatch.setattr(module.random, "uniform", lambda low, high: 0.5)
    post = attach_response(client, monkeypatch, Response([sse({"Code": 3, "Msg": ""})]))
    result = await client.ask_question_complete("test")
    assert result.status == "failed" and result.error_category == "api"
    assert post.await_count == 3
    assert result.metrics.retry_count == len(result.retry_events) == 2
    assert result.model_dump()["retry_events"] == [
        {"attempt": 2, "error_category": "api", "delay_ms": 4500},
        {"attempt": 3, "error_category": "api", "delay_ms": 8500},
    ]


async def test_refresh_network_exhaustion_is_not_authentication_failure(client, monkeypatch):
    client.config.user_id = "test-user"
    client.config.refresh_token = "test-refresh"
    calls = []

    @asynccontextmanager
    async def post(*args, **kwargs):
        calls.append(1)
        raise aiohttp.ClientConnectionError("synthetic")
        yield  # async context manager protocol

    monkeypatch.setattr(client, "_get_session", AsyncMock(return_value=SimpleNamespace(post=post)))
    refresh = IMAAPIClient.refresh_token.retry_with(wait=wait_none())
    monkeypatch.setattr(client, "refresh_token", lambda: refresh(client))
    result = await client.ask_question_complete("test")
    # init_session 与 refresh_token 各有 3 次既有重试，网络异常应穿透两层。
    assert len(calls) == 9
    assert result.status == "failed" and result.error_category == "network"
    assert client._last_auth_error is None


async def test_authentication_rejection_is_distinct_from_network(client, monkeypatch):
    client.config.retry_count = 2
    post = attach_response(client, monkeypatch, Response())
    monkeypatch.setattr(client, "ensure_valid_token", AsyncMock(return_value=False))
    refresh = AsyncMock(return_value=False)
    monkeypatch.setattr(client, "refresh_token", refresh)
    result = await client.ask_question_complete("test")
    assert result.status == "failed" and result.error_category == "authentication"
    refresh.assert_awaited_once()
    client.init_session.assert_awaited_once()
    post.assert_not_awaited()
    assert result.metrics.retry_count == 0 and result.retry_events == []


async def test_authentication_recovery_records_the_restarted_attempt(client, monkeypatch):
    post = attach_response(client, monkeypatch, Response([sse(text_frame("成功"))]))
    monkeypatch.setattr(client, "ensure_valid_token", AsyncMock(side_effect=[False, True]))
    refresh = AsyncMock(return_value=True)
    monkeypatch.setattr(client, "refresh_token", refresh)

    result = await client.ask_question_complete("test")

    assert result.status == "complete"
    refresh.assert_awaited_once()
    assert client.init_session.await_count == 2
    post.assert_awaited_once()
    assert result.metrics.retry_count == len(result.retry_events) == 1
    assert result.model_dump()["retry_events"] == [
        {"attempt": 2, "error_category": "authentication", "delay_ms": 0},
    ]


async def test_json_api_error_does_not_become_success(client, monkeypatch):
    response = Response(content_type="application/json", data={
        "code": 41, "msgs": [{"type": 3, "content": {"answer": "不可视为成功"}}],
    })
    attach_response(client, monkeypatch, response)
    result = await client.ask_question_complete("test")
    assert result.status == "failed" and result.error_category == "api"
    assert response.json_reads == 1 and response.iterations == 0


def reference_frame(files):
    return {"Type": "fileList", "Data": {"file_list": {"files": files}}}


@pytest.mark.parametrize("wire_format", ["sse", "json"])
async def test_normalized_references_preserve_order_and_missing_fields(client, monkeypatch, wire_format):
    files = [
        {"id": "b", "type": 1, "title": "  乙  ", "jump_url": "https://example.test/b"},
        {"id": "a", "title": "甲"},
        {"id": "b", "title": "重复乙", "jump_url": "https://example.test/changed"},
        {"id": "a", "title": "后续重复甲", "jump_url": "https://example.test/a"},
        {"title": "只有标题"}, {"title": "只有标题"},
        {"id": "只有标识", "title": "  "},
        {"jump_url": "https://example.test/link"},
        {"jump_url": "https://example.test/link", "title": "重复链接"},
        {"title": "  ", "id": "", "jump_url": " "}, {},
        # 同名而 ID 不同的来源不能合并。
        {"id": "c", "title": "甲"},
    ]
    if wire_format == "sse":
        response = Response([sse(text_frame("回答"), reference_frame(files), reference_frame(files[:2]))])
    else:
        response = Response(content_type="application/json", data={"msgs": [{
            "type": 3, "content": {"answer": "回答", "context_refs": json.dumps({"medias": files})},
        }]})
    attach_response(client, monkeypatch, response)
    result = await client.ask_question_complete("test")
    assert result.status == "complete"
    assert [ref.model_dump() for ref in result.references] == [
        {"title": "乙", "source_id": "b", "url": "https://example.test/b", "order": 1},
        {"title": "甲", "source_id": "a", "url": None, "order": 2},
        {"title": "只有标题", "source_id": None, "url": None, "order": 3},
        {"title": None, "source_id": "只有标识", "url": None, "order": 4},
        {"title": None, "source_id": None, "url": "https://example.test/link", "order": 5},
        {"title": "甲", "source_id": "c", "url": None, "order": 6},
    ]
    assert result.reference_count == 6 and result.reference_status == "present"
    assert result.model_dump(include={"reference_quality", "missing_reference_fields"}) == {
        "reference_quality": "incomplete", "missing_reference_fields": ["title", "source_id", "url"],
    }
    # 旧消息保持全部条目，不因规范化而改写或删除。
    knowledge = [msg for msg in result.messages if isinstance(msg, KnowledgeBaseMessage)]
    assert len(knowledge[0].medias) == len(files)
    assert knowledge[0].medias[0].title == "  乙  "
    assert len(knowledge) == (2 if wire_format == "sse" else 1)


@pytest.mark.parametrize("outcome, status", [
    ("eof", "complete"), ("network", "partial"), ("parse", "partial"),
    ("references_only", "failed"), ("references_network", "failed"),
    ("api", "failed"),
])
async def test_references_survive_every_terminal_status(client, monkeypatch, outcome, status):
    frames = [reference_frame([{"id": "ref", "title": "来源", "jumpUrl": "https://example.test/ref"}])]
    if outcome not in {"references_only", "references_network"}:
        frames.append(text_frame("回答"))
    if outcome == "api":
        frames.append({"Code": 41, "Msg": "synthetic"})
    wire = sse(*frames)
    if outcome == "parse":
        wire += b'data: {broken}\n\n'
    error = aiohttp.ClientConnectionError("synthetic") if "network" in outcome else None
    attach_response(client, monkeypatch, Response([wire], error=error))
    result = await client.ask_question_complete("test")
    assert result.status == status
    assert [ref.model_dump() for ref in result.references] == [
        {"title": "来源", "source_id": "ref", "url": "https://example.test/ref", "order": 1},
    ]
    assert result.reference_count == 1 and result.reference_status == "present"
    assert result.reference_quality == "complete" and result.missing_reference_fields == []
    assert any(isinstance(msg, KnowledgeBaseMessage) for msg in result.messages)


@pytest.mark.parametrize("retry_succeeds", [True, False])
async def test_retry_retains_earlier_references(client, monkeypatch, retry_succeeds):
    import src.ima_client as module
    monkeypatch.setattr(module, "wait_exponential", lambda **kwargs: wait_none())
    client.config.retry_count = 1
    first = Response([sse(reference_frame([{"id": "first"}]))],
                     error=aiohttp.ClientConnectionError("synthetic"))
    second = Response([sse(text_frame("回答"), reference_frame([{"id": "second"}]))]) if retry_succeeds else Response(
        error=aiohttp.ClientConnectionError("synthetic"))
    post = attach_response(client, monkeypatch, first)
    post.side_effect = [first, second]
    result = await client.ask_question_complete("test")
    assert result.status == ("complete" if retry_succeeds else "failed")
    assert [ref.source_id for ref in result.references] == (["first", "second"] if retry_succeeds else ["first"])
    assert result.reference_count == (2 if retry_succeeds else 1)
    assert result.reference_status == "present"
    assert post.await_count == 2


@pytest.mark.parametrize("with_text", [True, False])
async def test_deadline_preserves_references(client, monkeypatch, with_text):
    async def stream(*args, **kwargs):
        yield client._parse_sse_message(json.dumps(reference_frame([{"id": "ref"}])))
        if with_text:
            yield TextMessage(type=MessageType.TEXT, content="回答", text="回答")
        await asyncio.Event().wait()

    monkeypatch.setattr(client, "init_session", AsyncMock(return_value="test-session"))
    monkeypatch.setattr(client, "_ask_question_once", stream)
    result = await client.ask_question_complete("test", timeout=0.02)
    assert result.status == ("partial" if with_text else "failed")
    assert result.error_category == "timeout"
    assert [ref.source_id for ref in result.references] == ["ref"]
