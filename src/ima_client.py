"""
IMA API 客户端实现
"""
import asyncio
import base64
import codecs
import json
import random
import re
import secrets
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, Iterator, List, Optional
from urllib.parse import unquote

import aiohttp
from loguru import logger
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception,
    retry_if_exception_type,
)

from .models import (
    IMAConfig,
    AnswerResult,
    ErrorStage,
    QueryMetrics,
    RetryErrorCategory,
    RetryEvent,
    SSEParseDiagnostics,
    normalize_references,
    IMAMessage,
    MessageType,
    KnowledgeBaseMessage,
    TextMessage,
    MediaInfo,
    DeviceInfo,
    TokenRefreshRequest,
    TokenRefreshResponse,
    InitSessionRequest,
    InitSessionResponse,
    EnvInfo,
    KnowledgeBaseInfoWithFolder,
    AskQuestionRequest, # New
    CommandInfo, # New
    KnowledgeQaInfo, # New
    ModelInfo, # New
    HistoryInfo, # New
)




MAX_ASK_TIMEOUT = 300


class AuthenticationError(ValueError):
    """不可重试的认证异常"""


class _SessionExpiredMessage(IMAMessage):
    """问答接口返回的可识别会话失效信号。"""


@dataclass
class _SessionReuse:
    users: int = 0
    rebuild: Optional[asyncio.Task[str]] = None


@dataclass
class _QueryStage:
    value: ErrorStage = "queue"


# Deadline tasks share their own query's stage holder with the caller.
_query_stage: ContextVar[Optional[_QueryStage]] = ContextVar("_query_stage", default=None)
_query_request_id: ContextVar[Optional[str]] = ContextVar("_query_request_id", default=None)


def current_query_request_id() -> Optional[str]:
    return _query_request_id.get()


@contextmanager
def query_logging(request_id: Optional[str] = None) -> Iterator[str]:
    """Associate query logs and SSE statistics with one opaque ID."""
    request_id = request_id or secrets.token_hex(12)
    token = _query_request_id.set(request_id)
    try:
        with logger.contextualize(request_id=request_id):
            yield request_id
    finally:
        _query_request_id.reset(token)


def _enter_stage(stage: ErrorStage) -> None:
    current = _query_stage.get()
    if current is not None:
        current.value = stage


def _before_retry_sleep(retry_state: RetryCallState) -> None:
    outcome = retry_state.outcome
    error = outcome.exception() if outcome is not None else None
    logger.warning("等待重试", attempt=retry_state.attempt_number, error_type=type(error).__name__)


async def _sleep_before_retry(delay: float) -> None:
    current = _query_stage.get()
    if current is None:
        await asyncio.sleep(delay)
        return
    previous = current.value
    current.value = "retry"
    await asyncio.sleep(delay)
    current.value = previous


class StreamParseError(ValueError):
    """响应包含无法解析的数据帧。"""

    def __init__(self, message: str, diagnostics: Optional[SSEParseDiagnostics] = None):
        super().__init__(message)
        self.diagnostics = diagnostics


class IMAAPIClient:
    """IMA API 客户端"""

    def __init__(self, config: IMAConfig):
        self.config = config
        self.base_url = "https://ima.qq.com"
        self.api_endpoint = "/cgi-bin/assistant/qa"
        self.refresh_endpoint = "/cgi-bin/auth_login/refresh"
        self.init_session_endpoint = "/cgi-bin/session_logic/init_session"
        self.session: Optional[aiohttp.ClientSession] = None
        self.raw_log_dir: Optional[Path] = None
        self._token_lock = asyncio.Lock()  # 保护 token 刷新过程
        self._last_auth_error: Optional[str] = None
        ask_concurrency = max(1, self.config.ask_concurrency_limit)
        self._ask_semaphore = asyncio.Semaphore(ask_concurrency)
        self._ask_admission_limit = ask_concurrency + self.config.ask_queue_limit
        self._admitted_asks = 0
        self._active_session_reuses: Dict[str, _SessionReuse] = {}

        if getattr(self.config, "enable_raw_logging", False):
            raw_dir_value = getattr(self.config, "raw_log_dir", None)
            raw_dir = Path(raw_dir_value) if raw_dir_value else Path("logs") / "sse_raw"
            try:
                raw_dir.mkdir(parents=True, exist_ok=True)
                self.raw_log_dir = raw_dir
                logger.info(f"SSE metadata will be written to: {raw_dir}")
            except Exception as exc:
                logger.error(f"Failed to prepare raw SSE log directory: {exc}")

    def _should_persist_sse_metadata(self, stream_error: Optional[str]) -> bool:
        """判断是否需要保存 SSE 传输统计。"""
        if not self.raw_log_dir or not getattr(self.config, "enable_raw_logging", False):
            return False

        if stream_error:
            return True  # always persist on errors

        return getattr(self.config, "raw_log_on_success", False)

    def _persist_sse_metadata(
        self,
        trace_id: str,
        attempt_index: int,
        response_bytes: int,
        message_count: int,
        parsed_message_count: int,
        failed_parse_count: int,
        elapsed_time: float,
        stream_error: Optional[str],
    ) -> Optional[Path]:
        """仅保存 SSE 传输统计。"""
        if not self._should_persist_sse_metadata(stream_error):
            return None

        assert self.raw_log_dir is not None  # for type checkers

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        suffix = f"attempt{attempt_index + 1}"
        filename = f"sse_{timestamp}_{trace_id}_{suffix}.log"
        target_path = self.raw_log_dir / filename

        metadata = {
            "timestamp": datetime.now().isoformat(),
            "trace_id": trace_id,
            "request_id": current_query_request_id(),
            "attempt": attempt_index + 1,
            "message_count": message_count,
            "parsed_message_count": parsed_message_count,
            "failed_parse_count": failed_parse_count,
            "elapsed_seconds": round(elapsed_time, 3),
            "response_bytes": response_bytes,
            "stream_error": stream_error,
        }

        try:
            with target_path.open("w", encoding="utf-8") as fp:
                json.dump(metadata, fp, ensure_ascii=False, indent=2)
                fp.write("\n")

            logger.info("SSE 传输统计已保存", trace_id=trace_id)
            return target_path
        except Exception as exc:
            logger.error("SSE 传输统计保存失败", error_type=type(exc).__name__)
            return None

    def _is_token_expired(self) -> bool:
        """检查token是否过期"""
        if not self.config.token_updated_at or not self.config.token_valid_time:
            return True
        
        expired_time = self.config.token_updated_at + timedelta(seconds=self.config.token_valid_time)
        # 提前 5 分钟刷新以防万一
        return datetime.now() > (expired_time - timedelta(minutes=5))

    def _parse_user_id_from_cookies(self) -> Optional[str]:
        """从IMA_X_IMA_COOKIE中解析IMA-UID"""
        try:
            uid_pattern = r"IMA-UID=([^;]+)"
            match = re.search(uid_pattern, self.config.x_ima_cookie)
            if match:
                return match.group(1)

            user_id_pattern = r"user_id=([a-f0-9]{16})"
            if self.config.cookies:
                match = re.search(user_id_pattern, self.config.cookies)
                if match:
                    return match.group(1)
        except Exception as e:
            logger.warning("解析 user_id 失败", error_type=type(e).__name__)
        return None

    def _parse_refresh_token_from_cookies(self) -> Optional[str]:
        """从IMA_X_IMA_COOKIE中解析IMA-REFRESH-TOKEN"""
        try:
            refresh_token_pattern = r"IMA-REFRESH-TOKEN=([^;]+)"
            match = re.search(refresh_token_pattern, self.config.x_ima_cookie)
            if match:
                token = unquote(match.group(1))
                logger.info(f"成功从 x_ima_cookie 解析 IMA-REFRESH-TOKEN (长度: {len(token)})")
                return token
            
            logger.warning("在 x_ima_cookie 中未找到 IMA-REFRESH-TOKEN")
            
            token_pattern = r"IMA-TOKEN=([^;]+)"
            match = re.search(token_pattern, self.config.x_ima_cookie)
            if match:
                token = unquote(match.group(1))
                logger.warning(f"使用 IMA-TOKEN 作为 refresh_token（长度: {len(token)}）")
                return token

            if self.config.cookies:
                refresh_token_pattern = r"refresh_token=([^;]+)"
                match = re.search(refresh_token_pattern, self.config.cookies)
                if match:
                    token = unquote(match.group(1))
                    logger.info(f"成功从 cookies 解析 refresh_token")
                    return token
            
            logger.warning("未能从任何来源解析到 refresh_token")
        except Exception as e:
            logger.error("解析 refresh_token 失败", error_type=type(e).__name__)
        return None

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type((aiohttp.ClientError, asyncio.TimeoutError)),
        before_sleep=_before_retry_sleep,
        sleep=_sleep_before_retry,
        reraise=True
    )
    async def refresh_token(self) -> bool:
        """刷新访问令牌"""
        _enter_stage("auth_refresh")
        async with self._token_lock:
            # 双重检查
            if not self._is_token_expired() and self.config.current_token:
                return True

            logger.info("🔄 开始刷新 Token")
            self._last_auth_error = None
            
            if not self.config.user_id or not self.config.refresh_token:
                logger.info("从 cookies 中解析 user_id 和 refresh_token")
                self.config.user_id = self._parse_user_id_from_cookies()
                self.config.refresh_token = self._parse_refresh_token_from_cookies()

                if not self.config.user_id or not self.config.refresh_token:
                    self._last_auth_error = "缺少 user_id 或 refresh_token，请重新抓取 IMA 登录态"
                    logger.warning("缺少token刷新所需的user_id或refresh_token")
                    return False

            try:
                session = await self._get_session()

                # 构建刷新请求
                refresh_request = TokenRefreshRequest(
                    user_id=self.config.user_id,
                    refresh_token=self.config.refresh_token
                )

                refresh_url = f"{self.base_url}{self.refresh_endpoint}"
                refresh_headers = self._build_headers(
                    for_refresh=True,
                    include_authorization=False,
                )
                
                request_body = refresh_request.model_dump()

                async with session.post(
                    refresh_url,
                    json=request_body,
                    headers=refresh_headers
                ) as response:
                    response_text = await response.text()
                    if response.status == 200:
                        try:
                            response_data = await response.json()
                            refresh_response = TokenRefreshResponse(**response_data)

                            if refresh_response.code == 0 and refresh_response.token:
                                # 更新token信息
                                self.config.current_token = refresh_response.token
                                self.config.token_valid_time = int(refresh_response.token_valid_time or "7200")
                                self.config.token_updated_at = datetime.now()
                                self._last_auth_error = None

                                logger.info(f"✅ Token刷新成功 (有效期: {self.config.token_valid_time}秒)")
                                return True
                            else:
                                self._last_auth_error = refresh_response.msg
                                logger.warning("=" * 60)
                                logger.warning("Token 刷新失败", code=refresh_response.code)
                                logger.warning("=" * 60)
                                return False
                        except json.JSONDecodeError as je:
                            self._last_auth_error = f"刷新响应解析失败: {je}"
                            logger.error("刷新响应不是有效 JSON", response_length=len(response_text))
                            return False
                    else:
                        if response.status == 429 or response.status >= 500:
                            response.raise_for_status()
                        self._last_auth_error = f"Token刷新请求失败: HTTP {response.status}"
                        logger.error(f"Token刷新请求失败: HTTP {response.status}")
                        return False

            except (aiohttp.ClientError, asyncio.TimeoutError):
                # 让 Tenacity 识别网络故障，不能将其降格为认证失败。
                raise
            except Exception as e:
                self._last_auth_error = f"Token刷新异常: {type(e).__name__}: {e}"
                logger.error("Token 刷新异常", error_type=type(e).__name__)
                return False

    async def ensure_valid_token(self) -> bool:
        """确保token有效，如果过期则刷新"""
        if self._is_token_expired():
            return await self.refresh_token()
        return True

    def _build_auth_error_message(self) -> str:
        """生成用户可读的认证失败提示"""
        detail = self._last_auth_error or "登录态无效或已过期，请重新抓取 IMA_X_IMA_COOKIE 和 IMA_X_IMA_BKN"
        return f"Authentication failed - {detail}"

    
    def _parse_cookies(self, cookie_string: str) -> Dict[str, str]:
        """解析 Cookie 字符串为字典"""
        cookies = {}
        if not cookie_string:
            return cookies

        # 处理不同格式的 Cookie 字符串
        cookie_parts = cookie_string.split(';')
        for part in cookie_parts:
            if '=' in part:
                name, value = part.strip().split('=', 1)
                cookies[name.strip()] = value.strip()
        return cookies

    def _build_x_ima_cookie(self, include_current_token: bool = True) -> str:
        """构建 x-ima-cookie，必要时注入最新 token"""
        x_ima_cookie = self.config.x_ima_cookie
        if include_current_token and self.config.current_token:
            if 'IMA-TOKEN=' in x_ima_cookie:
                x_ima_cookie = re.sub(
                    r'IMA-TOKEN=[^;]+',
                    f'IMA-TOKEN={self.config.current_token}',
                    x_ima_cookie
                )
            else:
                x_ima_cookie = x_ima_cookie.rstrip('; ') + f'; IMA-TOKEN={self.config.current_token}'
        return x_ima_cookie

    def _extract_user_agent(self) -> str:
        """从 x-ima-cookie 中提取 IMA-IUA，缺省回退到固定 UA"""
        default_user_agent = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36 Edg/144.0.0.0"
        )
        try:
            match = re.search(r"IMA-IUA=([^;]+)", self.config.x_ima_cookie)
            if match:
                return unquote(match.group(1))
        except Exception:
            pass
        return default_user_agent

    def _generate_traceparent(self) -> str:
        """生成 W3C traceparent"""
        trace_id = secrets.token_hex(16)
        span_id = secrets.token_hex(8)
        return f"00-{trace_id}-{span_id}-01"

    def _build_headers(
        self,
        *,
        for_init_session: bool = False,
        for_refresh: bool = False,
        include_authorization: bool = True,
    ) -> Dict[str, str]:
        """构建统一请求头（refresh/init_session/qa）"""
        accept = "application/json" if (for_init_session or for_refresh) else "*/*"
        content_type = "application/json" if (for_init_session or for_refresh) else "text/event-stream"

        headers: Dict[str, str] = {
            "accept": accept,
            "accept-language": "zh-CN,zh;q=0.9",
            "content-type": content_type,
            "extension_version": "999.999.999",
            "from_browser_ima": "1",
            "priority": "u=1, i",
            "sec-ch-ua": '"Not(A:Brand";v="8", "Chromium";v="144", "Microsoft Edge";v="144"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Windows"',
            "sec-fetch-dest": "empty",
            "sec-fetch-mode": "cors",
            "sec-fetch-site": "same-origin",
            "traceparent": self._generate_traceparent(),
            "x-ima-bkn": self.config.x_ima_bkn,
            "x-ima-cookie": self._build_x_ima_cookie(include_current_token=not for_refresh),
            "referer": "https://ima.qq.com/wikis",
            "user-agent": self._extract_user_agent(),
        }

        if not for_init_session and not for_refresh:
            headers["cache-control"] = "no-cache"

        if include_authorization and not for_refresh and self.config.current_token:
            headers["authorization"] = f"Bearer {self.config.current_token}"

        return headers

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=1, max=5),
        retry=retry_if_exception_type((aiohttp.ClientError, OSError)),
        before_sleep=_before_retry_sleep,
        sleep=_sleep_before_retry,
        reraise=True
    )
    async def _get_session(self) -> aiohttp.ClientSession:
        """获取或创建 HTTP 会话"""
        if self.session is None or self.session.closed:
            connector = aiohttp.TCPConnector(
                limit=100,
                limit_per_host=30,
                ttl_dns_cache=300,
                use_dns_cache=True,
                keepalive_timeout=60,
            )

            sse_timeout = 600  # 增加总超时到 10 分钟以支持极长回复
            
            timeout = aiohttp.ClientTimeout(
                total=sse_timeout,
                sock_read=180,
                connect=30,
                sock_connect=30,
            )
            
            self.session = aiohttp.ClientSession(
                connector=connector,
                timeout=timeout,
                cookies=self._parse_cookies(self.config.cookies or ""),
                # 注意：不在 session 层面固定 headers，因为 token 可能会变
                trust_env=True,
                read_bufsize=5 * 2**20,
                auto_decompress=True,
            )

        return self.session

    async def close(self):
        """关闭客户端会话"""
        if self.session and not self.session.closed:
            await self.session.close()

    def _generate_temp_uskey(self) -> str:
        """生成临时 uskey"""
        return base64.b64encode(secrets.token_bytes(32)).decode('utf-8')

    def _build_request(self, question: str, session_id: str) -> AskQuestionRequest:
        """构建 IMA API 请求"""
        uskey = self._generate_temp_uskey()

        try:
            ima_guid = self.config.x_ima_cookie.split('IMA-GUID=')[1].split(';')[0]
        except (IndexError, AttributeError):
            ima_guid = "default_guid"

        device_info = DeviceInfo(
            uskey=uskey,
            uskey_bus_infos_input=f"{ima_guid}_{int(datetime.now().timestamp())}"
        )

        return AskQuestionRequest(
            session_id=session_id,
            robot_type=self.config.robot_type,
            question=question,
            question_type=2,
            client_id=self.config.client_id,
            command_info=CommandInfo(
                type=14,
                knowledge_qa_info=KnowledgeQaInfo(
                    tags=[],
                    knowledge_ids=[]
                )
            ),
            model_info=ModelInfo(
                model_type=self.config.model_type,
                enable_enhancement=False
            ),
            history_info=HistoryInfo(),
            device_info=device_info
        )

    def _parse_sse_message(
        self, line: str, *, identify_session_expiry: bool = False
    ) -> Optional[IMAMessage]:
        """解析 SSE 消息"""
        try:
            if line.startswith('data: '):
                data = line[6:]
            elif line.startswith('data:'):
                data = line[5:]
            elif line.startswith(('event: ', 'id: ')):
                return None
            else:
                data = line

            if not data or data == '[DONE]' or not data.strip():
                return None

            json_data = json.loads(data)

            # IMA's web client started returning an envelope with capitalized
            # fields in August 2026. Text now arrives as small blockMessage
            # fragments instead of a top-level content/Text field.
            envelope_type = json_data.get('Type')
            envelope_data = json_data.get('Data')

            if envelope_type == 'blockMessage' and isinstance(envelope_data, dict):
                text_message = envelope_data.get('text_message') or envelope_data.get('textMessage')
                if isinstance(text_message, dict):
                    text = (
                        text_message.get('Text')
                        or text_message.get('text')
                        or text_message.get('content')
                    )
                    if isinstance(text, str) and text:
                        return TextMessage(
                            type=MessageType.TEXT,
                            content=text,
                            text=text,
                            raw=data,
                        )
                return None

            if envelope_type == 'fileList' and isinstance(envelope_data, dict):
                file_list = envelope_data.get('file_list') or envelope_data.get('fileList')
                if not isinstance(file_list, dict):
                    return None

                medias = []
                for item in file_list.get('files', []):
                    if not isinstance(item, dict):
                        continue

                    media_id = item.get('id')
                    media_type = item.get('type')
                    title = item.get('title')
                    try:
                        medias.append(MediaInfo(
                            id=str(media_id) if media_id is not None else None,
                            type=int(media_type) if media_type is not None else None,
                            title=str(title) if title is not None else None,
                            jump_url=item.get('jump_url') or item.get('jumpUrl'),
                            subtitle=item.get('subtitle'),
                            introduction=item.get('introduction') or item.get('description'),
                            publisher=item.get('publisher'),
                            source_type=item.get('source_type') or item.get('sourceType'),
                        ))
                    except (TypeError, ValueError):
                        logger.debug("Skipping malformed IMA fileList item")

                if medias:
                    return KnowledgeBaseMessage(
                        type=MessageType.KNOWLEDGE_BASE,
                        content=file_list.get('description') or '参考资料',
                        medias=medias,
                        raw=data,
                    )
                return None

            # Loading/create/delete messages are UI state updates and contain
            # no answer text. Ignoring them prevents a healthy response from
            # being misclassified as a collection of system errors.
            if envelope_type == 'loading':
                return None

            if 'msgs' in json_data and isinstance(json_data['msgs'], list):
                for msg in json_data['msgs']:
                    if isinstance(msg, dict) and 'content' in msg:
                        content = msg.get('content', '')
                        if content:
                            return TextMessage(
                                type=MessageType.TEXT,
                                content=content,
                                text=content,
                                raw=data
                            )
                return None

            if 'content' in json_data:
                content = json_data['content']
                if isinstance(content, str) and content:
                    return TextMessage(
                        type=MessageType.TEXT,
                        content=content,
                        text=content,
                        raw=data
                    )

            if 'Text' in json_data and isinstance(json_data['Text'], str):
                return TextMessage(
                    type=MessageType.TEXT,
                    content=json_data['Text'],
                    text=json_data['Text'],
                    raw=data
                )

            if 'type' in json_data and json_data['type'] == 'knowledgeBase':
                if 'content' not in json_data:
                    json_data['content'] = json_data.get('processing', '知识库搜索中...')
                return KnowledgeBaseMessage(**json_data)

            if 'question' in json_data and 'answer' in json_data:
                answer = json_data.get('answer', '')
                if answer:
                    return TextMessage(
                        type=MessageType.TEXT,
                        content=answer,
                        text=answer,
                        raw=data
                    )

            # Preserve API error codes for the existing retry/auth logic, but
            # ignore successful metadata frames that do not carry user text.
            expired = identify_session_expiry and self._is_qa_session_expired(json_data)
            if 'Code' in json_data or 'code' in json_data:
                message_class = _SessionExpiredMessage if expired else IMAMessage
                return message_class(
                    type=MessageType.SYSTEM,
                    content=str(json_data),
                    raw=data,
                )
            if expired:
                return _SessionExpiredMessage(
                    type=MessageType.SYSTEM, content="IMA 会话已过期"
                )

            return None

        except (json.JSONDecodeError, KeyError, ValueError):
            raise

    async def _process_sse_stream(
        self,
        response: aiohttp.ClientResponse,
        *,
        trace_id: str,
        attempt_index: int,
        identify_session_expiry: bool = False,
    ) -> AsyncGenerator[IMAMessage, None]:
        """单次消费 SSE，在当前消费过程中统计解析异常。"""
        buffer = ""
        response_bytes = 0
        message_count = 0
        parsed_message_count = 0
        diagnostics = SSEParseDiagnostics()
        stream_error: Optional[str] = None
        start_time = time.monotonic()
        decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")

        def parse_line(line: str) -> Optional[IMAMessage]:
            line = line.strip()
            if not line or line.startswith((":", "event:", "id:", "retry:")):
                return None
            if line in {"data:", "data: [DONE]", "data:[DONE]", "[DONE]"}:
                return None
            diagnostics.frames_total += 1
            try:
                return self._parse_sse_message(
                    line, identify_session_expiry=identify_session_expiry
                )
            except (
                ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError
            ) as exc:
                diagnostics.frames_invalid += 1
                diagnostics.last_event = (
                    "invalid_json" if isinstance(exc, json.JSONDecodeError) else "invalid_frame"
                )
                return None

        try:
            _enter_stage("stream")
            async for chunk in response.content:
                _enter_stage("parse")
                message_count += 1
                response_bytes += len(chunk)
                chunk_str = decoder.decode(chunk, final=False)
                buffer += chunk_str
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    _enter_stage("parse")
                    message = parse_line(line)
                    if message:
                        parsed_message_count += 1
                        yield message
                _enter_stage("stream")

            # EOF 也是合法的末行边界；异常退出时不解析未完成的数据帧。
            _enter_stage("parse")
            remaining = decoder.decode(b"", final=True)
            buffer += remaining
            if buffer.strip():
                message = parse_line(buffer)
                if message:
                    parsed_message_count += 1
                    yield message
            if diagnostics.frames_invalid:
                _enter_stage("parse")
                raise StreamParseError("SSE 含无法解析的数据帧", diagnostics)
        except UnicodeDecodeError:
            diagnostics.last_event = "invalid_utf8"
            raise StreamParseError("SSE UTF-8 解码失败", diagnostics) from None
        except Exception as exc:
            stream_error = type(exc).__name__
            if not isinstance(exc, StreamParseError):
                logger.warning("SSE 未完整结束", error_category=stream_error, trace_id=trace_id)
            raise
        finally:
            if not response.closed:
                response.close()
            if diagnostics.last_event is not None:
                logger.warning(
                    "SSE 解析异常", trace_id=trace_id, diagnostics=diagnostics.model_dump()
                )
            else:
                self._persist_sse_metadata(
                    trace_id=trace_id,
                    attempt_index=attempt_index,
                    response_bytes=response_bytes,
                    message_count=message_count,
                    parsed_message_count=parsed_message_count,
                    failed_parse_count=diagnostics.frames_invalid,
                    elapsed_time=time.monotonic() - start_time,
                    stream_error=stream_error,
                )
        logger.info("SSE 处理完成", trace_id=trace_id, message_count=parsed_message_count)

    async def _process_response(
        self,
        response: aiohttp.ClientResponse,
        *,
        trace_id: str,
        identify_session_expiry: bool = False,
    ) -> AsyncGenerator[IMAMessage, None]:
        """根据响应类型在入口选择 JSON 或 SSE，绝不回退重读。"""
        content_type = response.headers.get("content-type", "").lower().split(";", 1)[0].strip()
        if content_type == "text/event-stream":
            async for message in self._process_sse_stream(
                response,
                trace_id=trace_id,
                attempt_index=0,
                identify_session_expiry=identify_session_expiry,
            ):
                yield message
        elif content_type == "application/json":
            # 先读载荷，后续 json() 使用 aiohttp 缓存的响应体。
            await response.read()
            _enter_stage("parse")
            data = await response.json()
            if not isinstance(data, dict):
                raise StreamParseError("JSON 响应必须为对象")
            messages = self._extract_messages_from_response(data)
            if messages:
                expired = identify_session_expiry and self._is_qa_session_expired(data)
                has_code = "Code" in data or "code" in data
                if expired or has_code:
                    message_class = _SessionExpiredMessage if expired else IMAMessage
                    content = (
                        str({"Code": data.get("Code", data.get("code"))})
                        if has_code else "IMA 会话已过期"
                    )
                    messages.append(message_class(type=MessageType.SYSTEM, content=content))
            else:
                message = self._parse_sse_message(
                    json.dumps(data), identify_session_expiry=identify_session_expiry
                )
                messages = [message] if message else []
            for message in messages:
                yield message
        else:
            _enter_stage("parse")
            raise StreamParseError(f"意外响应类型: {content_type}")

    def _extract_messages_from_response(self, response_data: Dict[str, Any]) -> List[IMAMessage]:
        """从完整响应中提取消息"""
        messages = []

        try:
            if 'msgs' in response_data and isinstance(response_data['msgs'], list):
                msgs_list = response_data['msgs']
                if msgs_list:
                    last_msg = msgs_list[-1]
                    if isinstance(last_msg, dict):
                        if last_msg.get('type') == 3:
                            qa_content = last_msg.get('content', {})
                            if isinstance(qa_content, dict):
                                answer = qa_content.get('answer', '')
                                if isinstance(answer, str) and answer:
                                    try:
                                        answer_data = json.loads(answer)
                                        if isinstance(answer_data, dict) and 'Text' in answer_data:
                                            text_content = answer_data['Text']
                                            messages.append(TextMessage(
                                                type=MessageType.TEXT,
                                                content=text_content,
                                                text=text_content,
                                                raw=str(last_msg)
                                            ))
                                        else:
                                            messages.append(TextMessage(
                                                type=MessageType.TEXT,
                                                content=answer,
                                                text=answer,
                                                raw=str(last_msg)
                                            ))
                                    except json.JSONDecodeError:
                                        messages.append(TextMessage(
                                            type=MessageType.TEXT,
                                            content=answer,
                                            text=answer,
                                            raw=str(last_msg)
                                        ))

                                context_refs = qa_content.get('context_refs', '')
                                if context_refs:
                                    try:
                                        context_data = json.loads(context_refs)
                                        if isinstance(context_data, dict):
                                            # 解析 medias 并创建 KnowledgeBaseMessage
                                            medias_list = []
                                            if 'medias' in context_data and isinstance(context_data['medias'], list):
                                                for media_data in context_data['medias']:
                                                    try:
                                                        # 尝试转换为 MediaInfo 对象
                                                        media_info = MediaInfo(**media_data)
                                                        medias_list.append(media_info)
                                                    except Exception as e:
                                                        logger.warning("引用解析失败", error_type=type(e).__name__)

                                            if medias_list:
                                                messages.append(KnowledgeBaseMessage(
                                                    type=MessageType.KNOWLEDGE_BASE,
                                                    content="参考资料",
                                                    medias=medias_list,
                                                    raw=context_refs
                                                ))
                                    except json.JSONDecodeError:
                                        logger.warning("引用载荷不是有效 JSON")

            logger.info(f"从响应中提取了 {len(messages)} 条消息")
            return messages

        except Exception as e:
            logger.error("提取消息失败", error_type=type(e).__name__)
            messages.append(IMAMessage(
                type=MessageType.SYSTEM,
                content=str(response_data),
                raw=str(response_data)
            ))
            return messages

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        retry=retry_if_exception_type((aiohttp.ClientError, asyncio.TimeoutError)),
        before_sleep=_before_retry_sleep,
        sleep=_sleep_before_retry,
        reraise=True
    )
    async def init_session(self, knowledge_base_id: Optional[str] = None) -> str:
        """初始化会话并返回 session_id"""
        kb_id = knowledge_base_id or getattr(self.config, 'knowledge_base_id', '7305806844290061')

        logger.info(f"🔄 初始化会话 (知识库: {kb_id})")
        _enter_stage("auth_refresh")
        if not await self.ensure_valid_token():
            logger.error("❌ 无法获取有效的访问令牌")
            raise ValueError("Authentication failed - unable to obtain valid token")

        _enter_stage("init")
        session = await self._get_session()

        init_request = InitSessionRequest(
            envInfo=EnvInfo(
                robotType=self.config.robot_type,
                interactType=0
            ),
            relatedUrl=kb_id,
            sceneType=self.config.scene_type,
            msgsLimit=10,
            forbidAutoAddToHistoryList=False,
            knowledgeBaseInfoWithFolder=KnowledgeBaseInfoWithFolder(
                knowledge_base_id=kb_id,
                folder_ids=[]
            )
        )
        
        url = f"{self.base_url}{self.init_session_endpoint}"
        request_json = init_request.model_dump(by_alias=True, exclude_none=True)
        headers = self._build_headers(for_init_session=True)

        try:
            async with session.post(
                url,
                json=request_json,
                headers=headers
            ) as response:
                if response.status != 200:
                    response_text = await response.text()
                    logger.error(
                        "初始化会话失败",
                        status=response.status,
                        response_length=len(response_text),
                    )
                    raise ValueError(f"init_session HTTP错误 {response.status}")
                
                response_data = await response.json()
                init_response = InitSessionResponse(**response_data)

                if init_response.code == 0 and init_response.session_id:
                    logger.info("✅ 会话初始化成功")
                    return init_response.session_id
                else:
                    logger.error("会话初始化失败", code=init_response.code)
                    raise ValueError(f"Session initialization failed (code: {init_response.code}): {init_response.msg}")

        except Exception as e:
            logger.error("会话初始化异常", error_type=type(e).__name__)
            raise

    async def ask_question(
        self, question: str, session_id: Optional[str] = None
    ) -> AsyncGenerator[IMAMessage, None]:
        """流式问答，显式复用的会话可以在无回答时重建一次。"""
        request_id = secrets.token_hex(12)
        stream = self._ask_question_with_session_reuse(question, session_id)
        try:
            while True:
                # Restore the caller's context before yielding to its code.
                with query_logging(request_id):
                    try:
                        message = await stream.__anext__()
                    except StopAsyncIteration:
                        return
                yield message
        finally:
            with query_logging(request_id):
                await stream.aclose()

    async def _ask_question_with_session_reuse(
        self, question: str, session_id: Optional[str],
    ) -> AsyncGenerator[IMAMessage, None]:
        reuse = None
        if session_id:
            reuse = self._active_session_reuses.setdefault(session_id, _SessionReuse())
            reuse.users += 1

        try:
            pending: List[IMAMessage] = []
            has_answer = False
            stream = self._ask_question_once(
                question, session_id, identify_session_expiry=reuse is not None
            )
            try:
                async for message in stream:
                    has_answer = has_answer or (
                        message.type == MessageType.TEXT and bool(message.content)
                    )
                    if pending or (
                        not has_answer and isinstance(message, _SessionExpiredMessage)
                    ):
                        # 等到响应结束，避免重发同一响应中随后到达的回答。
                        pending.append(message)
                        if has_answer:
                            for buffered in pending:
                                yield buffered
                            pending.clear()
                    else:
                        yield message
            except Exception:
                for buffered in pending:
                    yield buffered
                raise
            finally:
                await stream.aclose()

            if not pending or reuse is None:
                return
            logger.info("IMA 会话已失效，等待重建后重试")
            # 同一旧会话上已经发出的请求可能在重建结束后才收到失效信号。
            if reuse.rebuild is None:
                reuse.rebuild = asyncio.create_task(self.init_session())
            replacement_id = await asyncio.shield(reuse.rebuild)
            retry_stream = self._ask_question_once(
                question, replacement_id, identify_session_expiry=True
            )
            try:
                async for message in retry_stream:
                    yield message
            finally:
                await retry_stream.aclose()
        finally:
            if session_id and reuse is not None:
                reuse.users -= 1
                if not reuse.users:
                    del self._active_session_reuses[session_id]
                    if reuse.rebuild is not None and not reuse.rebuild.done():
                        reuse.rebuild.cancel()
                        await asyncio.gather(reuse.rebuild, return_exceptions=True)

    async def _ask_question_once(
        self,
        question: str,
        session_id: Optional[str],
        *,
        identify_session_expiry: bool = False,
    ) -> AsyncGenerator[IMAMessage, None]:
        """向 IMA 询问问题 (支持流式返回)"""
        if not question.strip():
            raise ValueError("Question cannot be empty")

        # 确保token有效
        _enter_stage("auth_refresh")
        if not await self.ensure_valid_token():
            raise ValueError("Authentication failed - unable to obtain valid token")

        _enter_stage("stream")
        # 如果没有提供 session_id，则动态初始化一个新会话（实现无状态/单次对话隔离）
        if not session_id:
            logger.debug("🔄 未提供 session_id，初始化临时会话...")
            session_id = await self.init_session()

        session = await self._get_session()
        request_data = self._build_request(question, session_id)
        url = f"{self.base_url}{self.api_endpoint}"
        headers = self._build_headers(for_init_session=False)

        # 生成trace_id用于跟踪
        trace_id = str(uuid.uuid4())[:8]
        trace_logger = logger.bind(trace_id=trace_id)

        trace_logger.debug("发送问题", question_length=len(question))

        response = None
        try:
            response = await session.post(
                url,
                json=request_data.model_dump(),
                headers=headers
            )

            # 检查响应状态
            if response.status != 200:
                response_text = await response.text()
                trace_logger.error(
                    "HTTP请求失败",
                    status=response.status,
                    response_length=len(response_text),
                )
                raise ValueError(f"HTTP {response.status}")

            message_count = 0
            async for message in self._process_response(
                response,
                trace_id=trace_id,
                identify_session_expiry=identify_session_expiry,
            ):
                message_count += 1
                yield message

            if message_count == 0:
                yield IMAMessage(type=MessageType.SYSTEM, content="未收到有效响应", raw="No SSE messages")

        finally:
            if response and not response.closed:
                response.close()

    @staticmethod
    def _is_qa_session_expired(payload: Dict[str, Any]) -> bool:
        """仅识别问答错误中既有的会话失效信号。"""
        code = str(payload.get("Code", payload.get("code")))
        detail = payload.get("Msg", payload.get("msg"))
        detail = detail.lower() if isinstance(detail, str) else ""
        if code in {"0", "401", "403", "600001", "600002", "600003"} or any(
            marker in detail
            for marker in (
                "authentication failed", "unauthorized", "认证失败", "登录失败",
                "登录过期", "token expired", "refresh key expired",
            )
        ):
            return False
        return (
            code in {"41", "110031"}
            or "token session expired" in detail
            or "会话已过期" in detail
            or re.search(r"\b(?:code: 41|110031)\b", detail) is not None
        )

    def _is_login_expired_error(self, error_str: str) -> bool:
        """检测是否是登录过期相关错误"""
        login_expired_patterns = [
            "Session initialization failed",
            "登录过期", "登录失败", "authentication failed", "认证失败",
            "code: 600001", "code: 600002", "code: 600003",
            "code: 41", "110031", "token session expired",
            "token expired", "会话已过期", "请重新登录", "unauthorized", "401"
        ]
        error_lower = error_str.lower()
        return any(pattern.lower() in error_lower for pattern in login_expired_patterns)

    def _should_retry_ask_exception(self, exception: BaseException) -> bool:
        """问答链路的重试判定：认证问题不重试，瞬态错误才重试"""
        if isinstance(exception, AuthenticationError):
            return False

        if isinstance(exception, (aiohttp.ClientError, asyncio.TimeoutError)):
            return True

        if isinstance(exception, ValueError):
            return not self._is_login_expired_error(str(exception))

        return False

    def _collect_system_codes(self, messages: List[IMAMessage]) -> List[int]:
        """收集 system 消息中的 Code/code 返回码"""
        code_pattern = re.compile(r"['\"]?code['\"]?\s*[:=]\s*(\d+)", re.IGNORECASE)
        codes: List[int] = []
        for message in messages:
            if message.type != MessageType.SYSTEM:
                continue
            for raw_code in code_pattern.findall(message.content or ""):
                try:
                    parsed = int(raw_code)
                except ValueError:
                    continue
                if parsed not in codes:
                    codes.append(parsed)
        return codes

    def _is_code3_only_response(self, messages: List[IMAMessage]) -> bool:
        """判断是否属于仅包含 Code=3 的无文本响应"""
        if not messages:
            return False

        has_text = any(
            message.type == MessageType.TEXT and (message.content or "").strip()
            for message in messages
        )
        if has_text:
            return False

        codes = self._collect_system_codes(messages)
        return bool(codes) and codes == [3]

    @staticmethod
    def _error_category(exc: BaseException) -> RetryErrorCategory:
        if isinstance(exc, AuthenticationError):
            return "authentication"
        if isinstance(exc, asyncio.TimeoutError):
            return "timeout"
        if isinstance(exc, aiohttp.ClientPayloadError):
            return "payload"
        if isinstance(exc, aiohttp.ClientError):
            return "network"
        if isinstance(exc, (StreamParseError, json.JSONDecodeError, UnicodeError)):
            return "parse"
        return "response"

    def _interrupted_result(
        self, messages: List[IMAMessage], exc: BaseException, stage: ErrorStage,
    ) -> AnswerResult:
        partial = bool(self._extract_text_content(messages)) if messages else False
        return AnswerResult(
            status="partial" if partial else "failed",
            messages=messages,
            truncated=partial,
            error_category=self._error_category(exc),
            error_stage=stage,
            error="回答已截断，未完整接收" if partial else "未收到完整有效回答",
            diagnostics=exc.diagnostics if isinstance(exc, StreamParseError) else None,
        )

    async def ask_question_complete(
        self,
        question: str,
        timeout: Optional[float] = None,
        knowledge_base_id: Optional[str] = None,
    ) -> AnswerResult:
        """返回完整/部分/失败终态；仅在未收到回答的瞬态故障上重试。"""
        with query_logging(current_query_request_id()) as request_id:
            result = await self._ask_question_complete(question, timeout, knowledge_base_id)
            result.request_id = request_id
            return result

    async def _ask_question_complete(
        self, question: str, timeout: Optional[float], knowledge_base_id: Optional[str],
    ) -> AnswerResult:
        timeout = MAX_ASK_TIMEOUT if timeout is None else timeout
        if isinstance(timeout, bool) or not 0 < timeout <= MAX_ASK_TIMEOUT:
            raise ValueError(f"timeout 必须大于 0 且不超过 {MAX_ASK_TIMEOUT} 秒")
        if self._admitted_asks >= self._ask_admission_limit:
            logger.warning("问答队列已满", error_category="busy", error_stage="queue")
            return AnswerResult(
                status="failed", error_category="busy", error_stage="queue",
                error="问答队列已满，请稍后重试。",
            )
        started_at = time.monotonic()
        deadline = started_at + timeout
        stage = _QueryStage()
        queue_finished_at: Optional[float] = None
        first_text_ms: Optional[int] = None
        retry_events: List[RetryEvent] = []
        pending_retry: Optional[tuple[RetryErrorCategory, float]] = None
        reference_messages: List[IMAMessage] = []
        last_messages: List[IMAMessage] = []

        def finalize(result: AnswerResult) -> AnswerResult:
            # 重试可以替换回答，但不能抹掉已经解析到的来源。
            result.references = normalize_references(reference_messages)
            finished_at = time.monotonic()
            queue_end = queue_finished_at if queue_finished_at is not None else finished_at
            result.retry_events = retry_events
            result.metrics = QueryMetrics(
                queue_ms=round((queue_end - started_at) * 1000),
                total_ms=round((finished_at - started_at) * 1000),
                first_text_ms=first_text_ms,
                retry_count=len(retry_events),
            )
            logger.info("问答耗时与重试统计", metrics=result.metrics.model_dump())
            return result

        async def within_deadline(operation, /, *args, **kwargs):
            async def run():
                # 任务实际开始执行时也检查，避免事件循环延迟导致过期后启动新操作。
                if time.monotonic() >= deadline:
                    raise asyncio.TimeoutError
                token = _query_stage.set(stage)
                try:
                    return await operation(*args, **kwargs)
                finally:
                    _query_stage.reset(token)

            # Python 3.11 的 wait_for 可能在子任务同时完成时吞掉外部取消。
            task = asyncio.create_task(run())
            try:
                done, _ = await asyncio.wait((task,), timeout=max(0, deadline - time.monotonic()))
                if not done:
                    raise asyncio.TimeoutError
            except (asyncio.CancelledError, asyncio.TimeoutError):
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            return task.result()

        @asynccontextmanager
        async def request_slot():
            nonlocal queue_finished_at

            async def acquire():
                nonlocal queue_finished_at
                await self._ask_semaphore.acquire()
                queue_finished_at = time.monotonic()

            try:
                await within_deadline(acquire)
                yield
            finally:
                # 在独立任务中获取配额，按实际获取结果释放配额。
                if queue_finished_at is None:
                    queue_finished_at = time.monotonic()
                else:
                    self._ask_semaphore.release()

        async def start_attempt() -> str:
            # 通过截止时间检查，在开始会话初始化时才记入重试。
            nonlocal pending_retry
            if pending_retry is not None:
                error_category, delay = pending_retry
                retry_events.append(RetryEvent(
                    attempt=len(retry_events) + 2,
                    error_category=error_category,
                    delay_ms=round(delay * 1000),
                ))
                pending_retry = None
            return await self.init_session(knowledge_base_id=knowledge_base_id)

        def before_retry_sleep(retry_state: RetryCallState) -> None:
            nonlocal pending_retry
            _before_retry_sleep(retry_state)
            assert retry_state.outcome is not None and retry_state.next_action is not None
            error = retry_state.outcome.exception()
            assert error is not None
            pending_retry = (self._error_category(error), retry_state.next_action.sleep)

        async def retry_wait(delay: float) -> None:
            stage.value = "retry"
            await within_deadline(asyncio.sleep, delay)

        async def attempt_request() -> AnswerResult:
            nonlocal last_messages, first_text_ms
            messages: List[IMAMessage] = []
            last_messages = messages
            gen = None
            try:
                stage.value = "init"
                session_id = await within_deadline(start_attempt)
                gen = self._ask_question_once(question, session_id=session_id)
                while True:
                    try:
                        stage.value = "stream"
                        message = await within_deadline(gen.__anext__)
                        messages.append(message)
                        if (
                            first_text_ms is None
                            and message.type == MessageType.TEXT
                            and message.content.strip()
                        ):
                            first_text_ms = round((time.monotonic() - started_at) * 1000)
                        if isinstance(message, KnowledgeBaseMessage):
                            reference_messages.append(message)
                    except StopAsyncIteration:
                        break
            except Exception as exc:
                # 已交付的流片段不能与下一次请求拼接，也不能伪装成完整回答。
                if any(msg.type == MessageType.TEXT and msg.content for msg in messages):
                    return self._interrupted_result(messages, exc, stage.value)
                raise
            finally:
                if gen is not None:
                    await gen.aclose()

            stage.value = "parse"
            codes = self._collect_system_codes(messages)
            if any(code != 0 for code in codes):
                return AnswerResult(
                    status="failed", messages=messages,
                    error_category="api", error_stage="stream", error=f"IMA 返回错误码: {codes}",
                )
            if not any(msg.type == MessageType.TEXT and msg.content.strip() for msg in messages):
                raise ValueError("未收到有效回答文本")
            return AnswerResult(status="complete", messages=messages)

        # 在首次 await 前登记，覆盖尚未运行的 acquire 任务和已取得配额的请求。
        self._admitted_asks += 1
        try:
            async with request_slot():
                async def request_with_retry() -> AnswerResult:
                    nonlocal pending_retry
                    retryer = AsyncRetrying(
                        stop=stop_after_attempt(self.config.retry_count + 1),
                        wait=wait_exponential(multiplier=1, min=1, max=10),
                        retry=retry_if_exception(
                            lambda exc: time.monotonic() < deadline
                            and self._should_retry_ask_exception(exc)
                        ),
                        sleep=retry_wait,
                        before_sleep=before_retry_sleep,
                        reraise=True,
                    )
                    async for attempt in retryer:
                        with attempt:
                            try:
                                return await attempt_request()
                            except AuthenticationError:
                                raise
                            except ValueError as exc:
                                if self._is_login_expired_error(str(exc)):
                                    stage.value = "auth_refresh"
                                    if not await within_deadline(self.refresh_token):
                                        raise AuthenticationError(self._build_auth_error_message()) from exc
                                    pending_retry = ("authentication", 0)
                                    return await attempt_request()
                                raise
                    stage.value = "retry"
                    raise ValueError("问答重试耗尽")

                for code3_retry_used in range(3):
                    result = await request_with_retry()
                    if result.status == "partial" or not self._is_code3_only_response(result.messages):
                        return finalize(result)
                    if code3_retry_used >= 2:
                        return finalize(result)
                    delay = min(4.0 * (2 ** code3_retry_used), 16.0) + random.uniform(0.2, 0.8)
                    logger.info("Code=3 等待重试", attempt=code3_retry_used + 1)
                    pending_retry = ("api", delay)
                    await retry_wait(delay)
                stage.value = "retry"
                raise ValueError("Code=3 重试耗尽")
        except Exception as exc:
            logger.error("问答失败", error_type=type(exc).__name__, error_stage=stage.value)
            return finalize(self._interrupted_result(last_messages, exc, stage.value))
        finally:
            self._admitted_asks -= 1

    def _extract_text_content(self, messages: List[IMAMessage]) -> str:
        """从消息列表中提取文本内容 - 仅提取文本类型的消息"""
        if not messages:
            return "没有收到任何响应"

        content_parts = []

        for message in messages:
            # 仅提取 TextMessage 且类型为 TEXT 的内容
            if message.type == MessageType.TEXT:
                if isinstance(message, TextMessage) and message.text:
                    content_parts.append(message.text)
                elif hasattr(message, 'content') and message.content:
                    content_parts.append(message.content)

        # 拼接所有内容
        final_result = ''.join(content_parts).strip()

        # 清理和格式化结果
        final_result = self._clean_response_content(final_result)

        logger.debug(f"最终响应内容长度: {len(final_result)}")
        return final_result

    def _clean_response_content(self, content: str) -> str:
        """清理和格式化响应内容"""
        if not content:
            return content

        # 移除多余的空白行
        lines = content.split('\n')
        cleaned_lines = []
        prev_empty = False

        for line in lines:
            line = line.strip()
            if line:
                cleaned_lines.append(line)
                prev_empty = False
            elif not prev_empty:
                cleaned_lines.append('')
                prev_empty = True

        return '\n'.join(cleaned_lines)

    
    def _extract_knowledge_info(self, messages: List[IMAMessage]) -> List[Dict[str, Any]]:
        """从消息列表中提取知识库信息"""
        knowledge_items = []

        for message in messages:
            if isinstance(message, KnowledgeBaseMessage) and message.medias:
                for media in message.medias:
                    knowledge_items.append({
                        'id': media.id,
                        'title': media.title,
                        'subtitle': media.subtitle,
                        'introduction': media.introduction,
                        'timestamp': media.timestamp,
                        'knowledge_base': media.knowledge_base_info.name if media.knowledge_base_info else None
                    })

        return knowledge_items



  
