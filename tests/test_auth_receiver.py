import io
import json
from email.message import Message
from unittest.mock import Mock

import pytest
from dotenv import dotenv_values

import ima_auth_receiver as receiver
import update_cookie


INITIAL = b"IMA_KNOWLEDGE_BASE_ID=old\r\nIMA_KNOWLEDGE_BASE_IDS=old, other\r\n"
AUTH = {"bkn": "123456789", "cookie": "dummy"}
HEADERS = {"Content-Type": "application/json", "x-ima-receiver": "1"}


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_bytes(INITIAL)
    monkeypatch.setattr(receiver, "ENV_FILE", path)
    monkeypatch.setattr(update_cookie, "ENV_FILE", path)
    monkeypatch.setattr(receiver, "LOG_FILE", tmp_path / "log")
    return path


@pytest.fixture
def restart(monkeypatch):
    stub = Mock(return_value="restarted")
    monkeypatch.setattr(receiver, "restart_ima_mcp", stub)
    return stub


def make_handler(headers):
    handler = object.__new__(receiver.Handler)
    handler.path = "/ima-auth"
    handler.headers = Message()
    for key, value in headers.items():
        handler.headers[key] = value
    handler.connection = Mock()
    handler.rfile = Mock()
    handler.wfile = io.BytesIO()
    handler.send_response = Mock()
    handler.send_response_only = handler.send_response
    handler.send_header = Mock()
    handler.end_headers = Mock()
    return handler


def post(payload, headers):
    body = json.dumps(payload).encode()
    handler = make_handler({**headers, "Content-Length": str(len(body))})
    handler.rfile = io.BytesIO(body)
    handler.do_POST()
    return handler.send_response.call_args.args[0], json.loads(handler.wfile.getvalue())


@pytest.mark.parametrize("headers", [
    {"Content-Type": "application/json"},
    {**HEADERS, "Content-Type": "text/plain"},
    {**HEADERS, "Origin": "https://other.example"},
])
def test_forbidden(headers, env_file, restart):
    assert post(AUTH, headers)[0] == 403
    assert env_file.read_bytes() == INITIAL
    restart.assert_not_called()


def test_credentials_only(env_file, restart):
    status, body = post(AUTH, HEADERS)
    assert status == 200 and body["knowledgeBaseId"] is None
    assert env_file.read_bytes() == INITIAL + b"IMA_X_IMA_BKN=123456789\nIMA_X_IMA_COOKIE=dummy\n"
    restart.assert_called_once()


def test_selected_kb(env_file, restart):
    payload = {**AUTH, "knowledgeBaseId": "87654321"}
    for _ in range(2):
        status, body = post(payload, {**HEADERS, "Origin": "https://ima.qq.com"})
        assert status == 200 and body["knowledgeBaseId"] == "87654321"
    assert env_file.read_bytes().splitlines()[:2] == [
        b"IMA_KNOWLEDGE_BASE_ID=87654321", b"IMA_KNOWLEDGE_BASE_IDS=old, other,87654321",
    ]
    assert restart.call_count == 2


@pytest.mark.parametrize(("assignment", "expected", "key"), [
    (
        b'IMA_KNOWLEDGE_BASE_IDS="11111111,22222222" # keep\r\n',
        b'IMA_KNOWLEDGE_BASE_IDS="11111111,22222222,87654321" # keep\r\n',
        "IMA_KNOWLEDGE_BASE_IDS",
    ),
    (
        b"export IMA_KNOWLEDGE_BASE_IDS = 11111111,22222222 # keep\r\n",
        b"export IMA_KNOWLEDGE_BASE_IDS = 11111111,22222222,87654321 # keep\r\n",
        "IMA_KNOWLEDGE_BASE_IDS",
    ),
    (
        b"knowledgeBaseIds='11111111,\r\n22222222'\r\n",
        b"knowledgeBaseIds='11111111,\r\n22222222,87654321'\r\n",
        "knowledgeBaseIds",
    ),
])
def test_selected_kb_preserves_dotenv_list_syntax(env_file, restart, assignment, expected, key):
    unrelated = b'# keep unchanged\r\nOTHER="value # keep"\r\n'
    env_file.write_bytes(unrelated + assignment)
    for _ in range(2):
        assert post({**AUTH, "knowledgeBaseId": "87654321"}, HEADERS)[0] == 200
    assert env_file.read_bytes().startswith(unrelated + expected)
    assert [part.strip() for part in dotenv_values(env_file)[key].split(",")] == [
        "11111111", "22222222", "87654321",
    ]


def test_question_text_cannot_set_kb(env_file, restart):
    payload = {
        **AUTH,
        "body": json.dumps({"question": "请查询 knowledge base 工单 123456789 的处理步骤"}),
    }
    status, result = post(payload, HEADERS)
    assert status == 200
    assert result["knowledgeBaseUpdated"] is False
    assert env_file.read_bytes().startswith(INITIAL)
    restart.assert_called_once()


def test_explicit_nested_kb_in_json_body(env_file, restart):
    payload = {
        **AUTH,
        "url": "https://ima.qq.com/wikis/99999999",
        "body": json.dumps({
            "question": "请查询 knowledge base 工单 123456789 的处理步骤",
            "options": [{"knowledge_base_id": 87654321}],
        }),
    }
    status, result = post(payload, HEADERS)
    assert status == 200
    assert result["knowledgeBaseId"] == "87654321"
    assert dotenv_values(env_file)["IMA_KNOWLEDGE_BASE_ID"] == "87654321"


def test_nested_kb_fields_are_scanned_once(env_file, restart, monkeypatch):
    body = {}
    for _ in range(8):
        body = {"knowledgeBaseId": body}
    scan = Mock(wraps=receiver.find_knowledge_base_id)
    monkeypatch.setattr(receiver, "find_knowledge_base_id", scan)
    status, result = post({**AUTH, "body": body}, HEADERS)
    assert status == 200
    assert result["knowledgeBaseUpdated"] is False
    scan.assert_called_once()


@pytest.mark.parametrize("key", ["bkn", "cookie", "knowledgeBaseId"])
def test_invalid_post(key, env_file, restart):
    assert post({**AUTH, key: "87654321\n"}, HEADERS)[0] == 400
    assert env_file.read_bytes() == INITIAL
    restart.assert_not_called()


def test_literal_and_atomic_updates(env_file):
    env_file.write_text("IMA_X_IMA_COOKIE=old\n")
    inode = env_file.stat().st_ino
    cookie = r"dummy=\g<0>\1"
    update_cookie.update_env("fake", cookie)
    assert env_file.read_text().splitlines()[0] == "IMA_X_IMA_COOKIE=" + cookie
    assert env_file.stat().st_ino != inode
    assert env_file.stat().st_mode & 0o777 == 0o600
    receiver.update_knowledge_base_env("87654321")
    assert "IMA_KNOWLEDGE_BASE_IDS=" not in env_file.read_text()
    before = env_file.read_bytes()
    for newline in ["\r", "\n"]:
        with pytest.raises(ValueError):
            update_cookie.update_env("changed", cookie + newline)
        assert env_file.read_bytes() == before


def test_atomic_update_preserves_config_symlink(env_file, monkeypatch):
    link = env_file.with_name("linked.env")
    link.symlink_to(env_file.name)
    monkeypatch.setattr(update_cookie, "ENV_FILE", link)
    update_cookie.update_env("fake", "syn-cookie")
    assert link.is_symlink()
    assert link.readlink() == env_file.relative_to(env_file.parent)
    assert dotenv_values(env_file)["IMA_X_IMA_COOKIE"] == "syn-cookie"
    assert env_file.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(("length", "status"), [
    (None, 400), ("abc", 400), ("-1", 400), ("0", 400), ("65537", 413),
])
def test_reject_length_before_read(length, status, env_file, restart):
    handler = make_handler(HEADERS)
    if length is not None:
        handler.headers["Content-Length"] = length
    handler.do_POST()
    handler.send_response.assert_called_once_with(status)
    assert not handler.rfile.mock_calls
    assert env_file.read_bytes() == INITIAL
    restart.assert_not_called()


def test_body_timeout(env_file, restart):
    handler = make_handler({**HEADERS, "Content-Length": "100"})
    handler.rfile.read1.side_effect = [b"{", TimeoutError()]
    handler.do_POST()
    handler.send_response.assert_called_once_with(408)
    assert handler.close_connection
    assert 0 < handler.connection.settimeout.call_args.args[0] <= receiver.READ_TIMEOUT
    assert env_file.read_bytes() == INITIAL
    restart.assert_not_called()
