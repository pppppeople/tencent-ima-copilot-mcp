"""
数据模型定义
"""
from collections.abc import Mapping, Sequence
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Literal, NamedTuple, Optional, Union

from mcp.types import CallToolResult, TextContent
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    computed_field,
    field_serializer,
    model_validator,
)


DEFAULT_ASK_QUEUE_LIMIT = 8


class MessageType(str, Enum):
    """IMA 响应消息类型"""
    SYSTEM = "system"
    RAW = "raw"
    TEXT = "text"
    KNOWLEDGE_BASE = "knowledgeBase"


class DeviceInfo(BaseModel):
    """设备信息模型"""
    uskey: str
    uskey_bus_infos_input: str


class IMAMessage(BaseModel):
    """IMA 响应消息模型"""
    type: MessageType
    content: str
    raw: Optional[str] = None


class KnowledgeBaseInfo(BaseModel):
    """知识库信息"""
    id: str
    name: str
    logo: Optional[HttpUrl] = None
    introduction: Optional[str] = None
    description: Optional[str] = None
    creator_name: Optional[str] = None
    permission_type: Optional[int] = None


class MediaInfo(BaseModel):
    """媒体信息模型"""
    id: Optional[str] = None
    type: Optional[int] = None
    title: Optional[str] = None
    subtitle: Optional[str] = None
    introduction: Optional[str] = None
    logo: Optional[HttpUrl] = None
    cover: Optional[HttpUrl] = None
    jump_url: Optional[str] = None
    jump_url_info: Optional[Dict[str, Any]] = None
    timestamp: Optional[int] = None
    index: Optional[int] = None
    publisher: Optional[str] = None
    tips: Optional[str] = None
    role_type: Optional[int] = None
    permission_info: Optional[Dict[str, Any]] = None
    source_type: Optional[int] = None
    knowledge_base_info: Optional[KnowledgeBaseInfo] = None


class KnowledgeBaseMessage(IMAMessage):
    """知识库消息模型"""
    content: str = ""  # 知识库搜索状态描述
    processing: Optional[str] = None
    stage: Optional[int] = None
    medias: Optional[List[MediaInfo]] = None


class TextMessage(IMAMessage):
    """文本消息模型"""
    text: str


class AnswerReference(BaseModel):
    """引用的首次出现顺序；缺少的来源字段保持为空。"""
    title: Optional[str] = None
    source_id: Optional[str] = None
    url: Optional[str] = None
    order: int = Field(ge=1)


ReferenceQuality = Literal["complete", "incomplete", "absent"]
_REFERENCE_SOURCE_FIELDS = ("title", "source_id", "url")


def audit_references(
    references: Sequence[Union[AnswerReference, Mapping[str, object]]],
) -> tuple[ReferenceQuality, list[str]]:
    """Check source metadata in normalized references or their JSON form."""
    if not references:
        return "absent", []

    missing = set()
    for reference in references:
        fields = reference.model_dump() if isinstance(reference, AnswerReference) else reference
        for field in _REFERENCE_SOURCE_FIELDS:
            value = fields.get(field)
            if not isinstance(value, str) or not value.strip():
                missing.add(field)
    return ("incomplete" if missing else "complete"), [
        field for field in _REFERENCE_SOURCE_FIELDS if field in missing
    ]


def normalize_references(messages: List[IMAMessage]) -> List[AnswerReference]:
    """按 ID、链接、仅标题的优先级去重，保留首次出现的字段。"""
    references: List[AnswerReference] = []
    seen = set()
    for message in messages:
        if not isinstance(message, KnowledgeBaseMessage):
            continue
        for media in message.medias or []:
            title = (media.title or "").strip() or None
            source_id = (media.id or "").strip() or None
            url = (media.jump_url or "").strip() or None
            if source_id is not None:
                key = ("id", source_id)
            elif url is not None:
                key = ("url", url)
            elif title is not None:
                key = ("title", title)
            else:
                continue
            if key in seen:
                continue
            seen.add(key)
            references.append(AnswerReference(
                title=title, source_id=source_id, url=url, order=len(references) + 1,
            ))
    return references


SSEInvalidFrameReason = Literal["invalid_json", "invalid_frame"]
_MAX_SSE_INVALID_FRAMES = 10


class SSEInvalidFrame(BaseModel):
    frame_index: int = Field(ge=1)
    reason: SSEInvalidFrameReason


class SSEParseDiagnostics(BaseModel):
    """一条 SSE 响应中的解析计数、异常分类及有限的帧位置。"""

    frames_total: int = 0
    frames_invalid: int = 0
    last_event: Optional[Literal[SSEInvalidFrameReason, "invalid_utf8"]] = None
    invalid_frames: List[SSEInvalidFrame] = Field(
        default_factory=list, max_length=_MAX_SSE_INVALID_FRAMES,
    )

    def record_invalid_frame(self, reason: SSEInvalidFrameReason) -> None:
        self.frames_invalid += 1
        self.last_event = reason
        if len(self.invalid_frames) < _MAX_SSE_INVALID_FRAMES:
            self.invalid_frames.append(SSEInvalidFrame(
                frame_index=self.frames_total, reason=reason,
            ))


class QueryMetrics(BaseModel):
    """一次问答的阶段耗时（毫秒）及实际重试次数。"""

    queue_ms: int
    total_ms: int
    first_text_ms: Optional[int]
    retry_count: int


RetryErrorCategory = Literal[
    "authentication", "timeout", "payload", "network", "parse", "response", "api"
]


class RetryEvent(BaseModel):
    """触发一次实际问答重试的分类及退避时间。"""

    attempt: int = Field(ge=2)
    error_category: RetryErrorCategory
    delay_ms: int = Field(ge=0)


class _RecoveryAdvice(NamedTuple):
    retryable: bool
    recovery_action: Optional[str]
    suggested_action: Optional[str]


_RECOVERY_BY_STATUS = {
    "complete": _RecoveryAdvice(False, None, None),
    "partial": _RecoveryAdvice(False, "review_partial", "保留并核对已有回答和引用。"),
}
_RECOVERY_BY_CATEGORY = {
    "busy": _RecoveryAdvice(True, "retry_later", "请等待队列腾出名额后重试。"),
    "authentication": _RecoveryAdvice(
        False, "reauthenticate_manually", "请操作者在 IMA 重新登录并检查本地认证配置。",
    ),
    "timeout": _RecoveryAdvice(
        True, "retry_once_after_backoff", "等待后最多重试一次。若原超时预算偏短，可调高至不超过 300 秒。",
    ),
    "payload": _RecoveryAdvice(
        True, "retry_once_after_backoff", "等待后最多重试一次。若仍收到不完整载荷，请检查连接和服务状态。",
    ),
    "network": _RecoveryAdvice(
        True, "retry_once_after_backoff", "检查网络连通性，恢复后等待并最多重试一次。",
    ),
    "parse": _RecoveryAdvice(
        False, "inspect_parse_diagnostics", "检查响应格式和可用的 SSE 解析诊断。",
    ),
    "response": _RecoveryAdvice(
        False, "inspect_response", "检查服务状态和未返回有效正文的原因。",
    ),
    "api": _RecoveryAdvice(
        False, "inspect_api_error", "查看 IMA 错误码及服务状态，按错误码排查。",
    ),
    "validation": _RecoveryAdvice(
        False, "correct_request", "核对问题、知识库 ID 和调用参数，修正请求。",
    ),
    "configuration": _RecoveryAdvice(
        False, "check_configuration", "运行 ima-query --check-config，检查本地服务配置。",
    ),
}
_UNKNOWN_RECOVERY = _RecoveryAdvice(False, "inspect_error", "检查服务日志中的失败原因。")


ErrorStage = Literal["queue", "auth_refresh", "init", "stream", "parse", "retry"]


class AnswerResult(BaseModel):
    """一次问答的终态；部分回答不可作为完整成功交付。"""
    status: Literal["complete", "partial", "failed"]
    request_id: Optional[str] = None
    messages: List[IMAMessage] = Field(default_factory=list)
    references: List[AnswerReference] = Field(default_factory=list)
    truncated: bool = False
    error_category: Optional[str] = None
    error_stage: Optional[ErrorStage] = None
    error: Optional[str] = None
    diagnostics: Optional[SSEParseDiagnostics] = None
    metrics: Optional[QueryMetrics] = None
    retry_events: List[RetryEvent] = Field(default_factory=list)

    @property
    def _recovery_advice(self) -> _RecoveryAdvice:
        # 完整和部分回答优先按状态处理。建议与内部重试策略独立。
        if self.status in _RECOVERY_BY_STATUS:
            return _RECOVERY_BY_STATUS[self.status]
        return _RECOVERY_BY_CATEGORY.get(self.error_category or "", _UNKNOWN_RECOVERY)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def retryable(self) -> bool:
        return self._recovery_advice.retryable

    @computed_field  # type: ignore[prop-decorator]
    @property
    def recovery_action(self) -> Optional[str]:
        return self._recovery_advice.recovery_action

    @computed_field  # type: ignore[prop-decorator]
    @property
    def suggested_action(self) -> Optional[str]:
        return self._recovery_advice.suggested_action

    @computed_field  # type: ignore[prop-decorator]
    @property
    def reference_count(self) -> int:
        return len(self.references)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def reference_status(self) -> Literal["present", "absent"]:
        return "present" if self.references else "absent"

    @computed_field  # type: ignore[prop-decorator]
    @property
    def reference_quality(self) -> ReferenceQuality:
        return audit_references(self.references)[0]

    @computed_field  # type: ignore[prop-decorator]
    @property
    def missing_reference_fields(self) -> list[str]:
        return audit_references(self.references)[1]

    @model_validator(mode="after")
    def collect_references(self) -> "AnswerResult":
        if not self.references:
            self.references = normalize_references(self.messages)
        return self


AnswerOutputMode = Literal["full", "references_first"]
ANSWER_PREVIEW_MAX_CHARS = 500


def answer_call_result(
    result: AnswerResult,
    response: str,
    output_mode: AnswerOutputMode,
    reference_text: str = "",
) -> CallToolResult:
    """Serialize an answer without initializing the MCP server or its settings."""
    structured_content = {
        "ok": result.status == "complete",
        "request_id": result.request_id,
        "status": result.status,
        "truncated": result.truncated,
        "error_category": result.error_category,
        "error_stage": result.error_stage,
        "error": result.error,
        "retryable": result.retryable,
        "recovery_action": result.recovery_action,
        "suggested_action": result.suggested_action,
        "retry_events": [event.model_dump() for event in result.retry_events],
        "references": [reference.model_dump() for reference in result.references],
        "reference_count": result.reference_count,
        "reference_status": result.reference_status,
        "reference_quality": result.reference_quality,
        "missing_reference_fields": result.missing_reference_fields,
    }
    if result.diagnostics is not None:
        structured_content["diagnostics"] = result.diagnostics.model_dump()
    if result.metrics is not None:
        structured_content["metrics"] = result.metrics.model_dump()

    suffix = ""
    if result.status == "partial":
        suffix = f"\n\n[截断] 回答未完整接收（{result.error_category}）。"
    if output_mode == "references_first":
        preview_budget = ANSWER_PREVIEW_MAX_CHARS - len(suffix)
        output_limited = len(response) > preview_budget
        if output_limited:
            response = response[:preview_budget - 1] + "…"
        structured_content["output_limited"] = output_limited

    content = [TextContent(type="text", text=response + suffix)]
    if reference_text:
        content.append(TextContent(type="text", text=reference_text))
    return CallToolResult(
        content=content,
        structuredContent=structured_content,
        isError=result.status != "complete",
    )


class TokenRefreshRequest(BaseModel):
    """Token刷新请求模型"""
    user_id: str
    refresh_token: str
    token_type: int = 14


class TokenRefreshResponse(BaseModel):
    """Token刷新响应模型"""
    code: int
    msg: str
    token: Optional[str] = None
    token_valid_time: Optional[str] = None
    user_id: Optional[str] = None


# --- init_session Models ---

class KnowledgeBaseInfoWithFolder(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    knowledge_base_id: str = Field(..., alias="knowledgeBaseId")
    folder_ids: List[str] = Field(default_factory=list, alias="folderIds")


class EnvInfo(BaseModel):
    robotType: int
    interactType: int = 0


class InitSessionRequest(BaseModel):
    envInfo: EnvInfo
    byKeyword: Optional[str] = None
    relatedUrl: str
    sceneType: int
    msgsLimit: int = 10
    forbidAutoAddToHistoryList: bool = True
    knowledgeBaseInfoWithFolder: KnowledgeBaseInfoWithFolder


class SessionInfo(BaseModel):
    id: str
    by_knowledge_base_id: Optional[str] = None
    cover_url: Optional[str] = None
    create_ts: Optional[str] = None
    get_msgs_last_ts: Optional[str] = None
    interact_type: Optional[int] = None
    is_msgs_end: Optional[bool] = None
    knowledge_base_info_with_folder: Optional[KnowledgeBaseInfoWithFolder] = None
    medias: Optional[List[Any]] = None
    mission_task_id: Optional[str] = None
    msgs: Optional[List[Any]] = None
    name: Optional[str] = None
    related_content: Optional[str] = None
    related_url: Optional[str] = None
    robot_type: Optional[int] = None
    scene_type: Optional[int] = None
    session_type: Optional[int] = None
    update_ts: Optional[str] = None


class InitSessionResponse(BaseModel):
    code: int
    msg: str
    session_id: Optional[str] = None
    session_info: Optional[SessionInfo] = None
    attach_task_infos: Optional[List[Any]] = None
    by_keyword: Optional[str] = None
    child_sessions: Optional[List[Any]] = None
    cos_credential: Optional[Any] = None
    knowledge_base_info: Optional[Any] = None
    preview_url: Optional[str] = None


class IMAConfig(BaseModel):
    """IMA 配置模型"""
    # 基础认证信息
    cookies: Optional[str] = Field(None, description="完整的 Cookie 字符串（可选）")
    x_ima_cookie: str = Field(..., description="X-Ima-Cookie Header 值")
    x_ima_bkn: str = Field(..., description="X-Ima-Bkn Header 值")

    # 核心参数
    knowledge_base_id: str = Field(..., description="知识库ID")
    knowledge_base_ids: List[str] = Field(default_factory=list, description="可用知识库ID列表")

    # 设备信息
    uskey: Optional[str] = Field(None, description="设备 uskey（动态生成，暂时可选）")
    client_id: str = Field(..., description="客户端 ID")

    # Token刷新相关
    user_id: Optional[str] = Field(None, description="用户ID，用于token刷新")
    refresh_token: Optional[str] = Field(None, description="刷新令牌")
    current_token: Optional[str] = Field(None, description="当前访问令牌")
    token_valid_time: Optional[int] = Field(None, description="令牌有效时间（秒）")
    token_updated_at: Optional[datetime] = Field(None, description="令牌更新时间")

    # 可选行为参数
    robot_type: int = Field(5, description="机器人类型")
    scene_type: int = Field(1, description="场景类型")
    model_type: int = Field(4, description="模型类型")

    # 可选配置
    proxy: Optional[str] = Field(None, description="代理设置")
    timeout: int = Field(30, description="请求超时时间（秒）")
    retry_count: int = Field(3, description="重试次数")
    ask_concurrency_limit: int = Field(1, description="问答并发上限")
    ask_queue_limit: int = Field(DEFAULT_ASK_QUEUE_LIMIT, ge=0, description="问答等待队列容量")
    enable_raw_logging: bool = Field(False, description="Enable writing SSE metadata to disk")
    raw_log_dir: Optional[str] = Field(None, description="Directory for SSE metadata logs")
    raw_log_max_bytes: int = Field(1048576, description="Legacy setting for raw response bodies")
    raw_log_on_success: bool = Field(False, description="Save SSE metadata even when successful")

    # 元数据
    created_at: datetime = Field(default_factory=datetime.now)
    updated_at: Optional[datetime] = None

    @field_serializer('created_at', 'updated_at')
    def serialize_datetime(self, value: Optional[datetime]) -> Optional[str]:
        """序列化 datetime 为 ISO 格式字符串"""
        return value.isoformat() if value else None


class KnowledgeQaInfo(BaseModel):
    tags: List[str] = Field(default_factory=list)
    knowledge_ids: List[str] = Field(default_factory=list)
    media_id_infos: List[Dict[str, Any]] = Field(default_factory=list)


class CommandInfo(BaseModel):
    type: int
    knowledge_qa_info: KnowledgeQaInfo


class ModelInfo(BaseModel):
    model_type: int
    enable_enhancement: bool


class HistoryInfo(BaseModel):
    # This seems to be an empty object, define it as such for now
    pass


class AskQuestionRequest(BaseModel):
    session_id: str
    robot_type: int
    question: str
    question_type: int
    client_id: str
    command_info: CommandInfo
    model_info: ModelInfo
    history_info: HistoryInfo
    device_info: DeviceInfo
    client_tools: List[Any] = Field(default_factory=list)
