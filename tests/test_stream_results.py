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

from src.ima_client import AuthenticationError, IMAAPIClient, StreamParseError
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


async def collect(client, response):
    return [msg async for msg in client._process_response(response, trace_id="test", question="test")]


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
    auth_header = "Authorization: Bearer synthetic-auth-header"
    cookie_header = "Cookie: synthetic-response-cookie"
    malformed_json = f'data: {{"unfinished":"{cookie_header}\n\n'.encode()
    wire = (
        b': keepalive\nevent: synthetic-untrusted-event\nid: 1\nretry: 10\ndata:\n'
        + sse(text_frame(first_answer), {"Type": "loading"})
        + malformed_json
        + sse({"type": "knowledgeBase", "medias": auth_header}, text_frame(last_answer))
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
    assert summary == {"frames_total": 5, "frames_invalid": 2, "last_event": "invalid_frame"}
    summary_logs = [entry for entry in logs if entry.record["message"] == "SSE 解析异常"]
    assert len(summary_logs) == 1 and summary_logs[0].record["extra"]["diagnostics"] == summary
    output = json.dumps(summary) + result.error + "".join(logs)
    for sensitive in (
        question, first_answer, last_answer, auth_header, cookie_header,
        "test-cookie", "test-bkn", "synthetic-untrusted-event",
    ):
        assert sensitive not in output
    assert not list(raw_dir.iterdir())
    assert response.iterations == 1 and response.json_reads == 0 and post.await_count == 1


@pytest.mark.parametrize("invalid_bytes", [b"\xff", b"\xe4"])
async def test_sse_utf8_failure_has_safe_summary(client, monkeypatch, invalid_bytes):
    response = Response([sse(text_frame("已收到")), invalid_bytes])
    post = attach_response(client, monkeypatch, response)
    result = await client.ask_question_complete("test")
    assert result.status == "partial" and result.error_category == "parse"
    assert result.diagnostics.model_dump() == {
        "frames_total": 1, "frames_invalid": 0, "last_event": "invalid_utf8",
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
    monkeypatch.setattr(client, "ask_question", stream)
    result = await client.ask_question_complete("test", timeout=0.02)
    assert result.status == "partial" and result.error_category == "timeout"
    assert client._extract_text_content(result.messages) == "开头"


async def test_no_text_network_failure_is_retried(client, monkeypatch):
    import src.ima_client as module
    monkeypatch.setattr(module, "wait_exponential", lambda **kwargs: wait_none())
    client.config.retry_count = 1
    responses = [Response(error=aiohttp.ClientPayloadError("synthetic")), Response([sse(text_frame("成功"))])]
    post = attach_response(client, monkeypatch, responses[0])
    post.side_effect = responses
    result = await client.ask_question_complete("test")
    assert result.status == "complete" and post.await_count == 2
    assert client._extract_text_content(result.messages) == "成功"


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
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    post = attach_response(client, monkeypatch, Response([sse({"Code": 3, "Msg": ""})]))
    result = await client.ask_question_complete("test")
    assert result.status == "failed" and result.error_category == "api"
    assert post.await_count == 3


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
    monkeypatch.setattr(client, "ensure_valid_token", AsyncMock(return_value=False))
    refresh = AsyncMock(return_value=False)
    monkeypatch.setattr(client, "refresh_token", refresh)
    result = await client.ask_question_complete("test")
    assert result.status == "failed" and result.error_category == "authentication"
    assert refresh.await_count == 1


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
        {"title": "只有标题"}, {"title": "只有标题"},
        {"id": "只有标识"},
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
    assert post.await_count == 2


@pytest.mark.parametrize("with_text", [True, False])
async def test_deadline_preserves_references(client, monkeypatch, with_text):
    async def stream(*args, **kwargs):
        yield client._parse_sse_message(json.dumps(reference_frame([{"id": "ref"}])))
        if with_text:
            yield TextMessage(type=MessageType.TEXT, content="回答", text="回答")
        await asyncio.Event().wait()

    monkeypatch.setattr(client, "init_session", AsyncMock(return_value="test-session"))
    monkeypatch.setattr(client, "ask_question", stream)
    result = await client.ask_question_complete("test", timeout=0.02)
    assert result.status == ("partial" if with_text else "failed")
    assert result.error_category == "timeout"
    assert [ref.source_id for ref in result.references] == ["ref"]
