"""Single Pydantic authority for native llm_chat configuration and form schema."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from utils.llm_chat_config_migration import legacy_config_diagnostic

from .core.prompts import (
    DEFAULT_PERSONA,
    DEFAULT_IMAGE_TAG_PROMPT,
    DEFAULT_PERSONA_APPEARANCE,
    DEFAULT_IMAGE_DESCRIBE_PROMPT,
)
from .core.delivery import DEFAULT_DELIVERY_LIMITS
from .core.personality import validate_personas, validate_persona_definition
from .core.image_options import ImageEditOutputFormat


class ConfigSection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class PersonaConfig(ConfigSection):
    name: str = Field(title="角色名称", description="聊天与会话记录中展示的名称。")
    prompt: str = Field(title="人格设定", description="角色身份、口吻与偏好；不覆盖工具和交付规则。", json_schema_extra={"format": "textarea"})
    reference_image: str | None = Field(default=None, title="角色参考图", description="resources/image 下已有图片的安全相对路径。")
    appearance: str = Field(default="", title="外观设定", description="当前角色的外观与主要识别特征。", json_schema_extra={"format": "textarea"})

    @model_validator(mode="after")
    def validate_definition(self) -> PersonaConfig:
        validate_persona_definition(self)
        if self.reference_image is not None:
            from .core.self_reference import resolve_self_reference_image

            if resolve_self_reference_image(self.reference_image) is None:
                raise ValueError("Persona reference image must be an existing safe file below resources/image")
        return self


def _default_personas() -> dict[str, PersonaConfig]:
    return {"chtholly": PersonaConfig(name="珂朵莉", prompt=DEFAULT_PERSONA, appearance=DEFAULT_PERSONA_APPEARANCE)}



class PersonaSettings(ConfigSection):
    default_persona: str = Field(default="chtholly", title='默认角色', description='未选择角色或已选角色被删除时使用的角色键，必须存在于角色配置中。')
    personas: dict[str, PersonaConfig] = Field(default_factory=_default_personas, title='角色配置', description='按唯一角色键配置名称、人格、外观与配套参考图；在聊天中使用 llmchat persona 切换。')

    @model_validator(mode="after")
    def validate_selection(self) -> PersonaSettings:
        validate_personas(self)
        return self


class QuestionSettings(ConfigSection):
    enabled: bool = Field(default=True, title='持久化追问', description='允许在真实成员对话中保存追问并等待回答；等待时不轮询模型。')
    expiry_hours: int = Field(default=24, title='追问有效期', description='未回答问题的有效小时数，默认 24 小时；过期不会自动回答或重发。')


class ChatSettings(ConfigSection):
    model: str | None = Field(default=None, title='主聊天模型', description='会话使用的模型别名；留空时使用 LLM 插件默认模型。', json_schema_extra={'x-model-reference': True})
    request_timeout: float = Field(default=90.0, title='主模型请求超时', description='普通聊天模型单次请求的超时时间（秒）。')
    media_request_timeout: float = Field(default=300.0, title='媒体请求超时', description='用户明确请求媒体时，单次模型请求的超时时间（秒）。')
    questions: QuestionSettings = Field(default_factory=QuestionSettings, title='追问')


class HandoffSettings(ConfigSection):
    timeout: float = Field(default=45.0, title='会话交接超时', description='生成结构化会话交接的单次模型请求超时（秒）。')
    source_max_chars: int = Field(default=24000, title='交接输入字符上限', description='生成交接时最多读取的事件摘要字符数。')
    max_chars: int = Field(default=6000, title='交接结果字符上限', description='持久化结构化会话交接的最大字符数。')


class ChannelContextSettings(ConfigSection):
    message_max_images: int = Field(default=12, title='频道历史图片上限', description='每页频道历史中最多作为本轮引用暴露的图片数。')
    enabled: bool = Field(default=False, title='启用自动频道上下文', description='默认关闭；仅在普通已寻址公开群聊轮次中附带触发消息之前的近期频道消息，不改变提及或回复触发规则，不自动识别图片，并受总输入 Token 预算限制。')
    messages: int = Field(default=10, title='自动频道上下文消息上限', description='普通已寻址公开群聊轮次中最多附带的近期先前消息数，默认 10；实际内容还受总输入 Token 预算限制，不自动识别图片。')


class ForwardSettings(ConfigSection):
    fetch_timeout: float = Field(default=15.0, title='合并转发读取超时', description='单次调用 OneBot get_forward_msg 的超时时间（秒）。')
    max_messages: int = Field(default=200, title='合并转发节点上限', description='单次生成最多读取的合并转发消息节点数。')
    max_chars_per_message: int = Field(default=2000, title='单节点字符上限', description='每个合并转发节点规范化后最多保留的字符数。')
    max_total_chars: int = Field(default=32000, title='合并转发总字符上限', description='单次生成中合并转发内容的总字符上限。')
    max_images: int = Field(default=12, title='合并转发图片读取上限', description='单次生成最多读取的转发原图数量，视觉模型直接使用原图。')


class ContextSettings(ConfigSection):
    max_input_tokens: int = Field(default=48000, title='模型输入 Token 上限', description='单次主聊天模型请求允许使用的最大输入 Token 数。')
    output_reserve_tokens: int = Field(default=8000, title='输出预留 Token', description='从输入预算中预留给模型输出的 Token 数。')
    rollover_ratio: float = Field(default=0.75, title='会话切换阈值', description='当前会话上下文达到可用输入预算的比例后自动生成交接并切换。')
    min_recent_turns: int = Field(default=4, title='最少保留轮次', description='超出正常预算时仍以完整轮次保留的最近对话数量。')
    inline_event_chars: int = Field(default=4000, title='事件内联字符上限', description='工具参数或结果超过该值时仅在上下文中放置事件引用。')
    idle_minutes: int = Field(default=360, title='会话空闲切换时间', description='空闲达到该分钟数后，下一轮开始前切换上下文会话。')
    max_turns: int = Field(default=40, title='单会话轮次上限', description='当前会话达到该完整轮次数后生成交接并切换。')
    archived_session_read_limit: int = Field(default=10, title='归档会话读取上限', description='模型单次查询最多返回的归档会话数量。')
    event_payload_delivery_max_chars: int = Field(default=12000, title='事件内容返回上限', description='模型单次读取已存事件内容时允许返回的最大字符数。')
    handoff: HandoffSettings = Field(default_factory=HandoffSettings, title='会话交接', json_schema_extra={"x-ui-collapsed": True})
    channel: ChannelContextSettings = Field(default_factory=ChannelContextSettings, title='频道历史')
    forward: ForwardSettings = Field(default_factory=ForwardSettings, title='合并转发', json_schema_extra={"x-ui-collapsed": True})


class MemoryExtractionSettings(ConfigSection):
    model: str | None = Field(default=None, title='记忆提取模型', description='事实提取使用的模型名称或别名；null 跟随主聊天模型。', json_schema_extra={'x-model-reference': True})
    request_timeout: float = Field(default=60.0, title='事实提取请求超时', description='事实提取的单次总期限（秒），不自动重试。')
    batch_size: int = Field(default=8, title='事实提取批次上限', description='每批最多原子消费的、尚未提取的完整互动轮次。')
    debounce_seconds: float = Field(default=2.0, title='事实提取合并窗口', description='首条互动后有界合并等待秒数；不阻塞聊天交付。')
    profile_fact_limit: int = Field(default=50, title='提取画像事实上限', description='事实提取时最多读取的分组画像事实数。')


class EmbeddingSettings(ConfigSection):
    model: str = Field(default="volcengine/doubao-embedding-vision-251215", title='记忆嵌入模型', description='用于画像和记忆向量化的嵌入模型；名称包含 -vision- 时使用 Ark 多模态接口。', json_schema_extra={'x-model-reference': False})
    api_key: str | None = Field(default=None, title='记忆嵌入 API 密钥', description='嵌入服务 API 密钥，建议通过 entari.yml 的环境变量注入。', json_schema_extra={'format': 'password', 'writeOnly': True}, repr=False)
    base_url: str = Field(default="https://ark.cn-beijing.volces.com/api/v3", title='记忆嵌入 API 地址', description='嵌入服务的基础 URL。')


class MemorySettings(ConfigSection):
    enabled: bool = Field(default=True, title='启用长期记忆', description='是否启用用户画像与语义记忆的检索和更新。')
    top_profile_facts: int = Field(default=6, title='画像事实注入上限', description='主聊天提示词最多注入的稳定画像事实数。')
    top_memories: int = Field(default=3, title='相关记忆注入上限', description='主聊天提示词最多注入的语义相关记忆数。')
    min_importance: float = Field(default=0.60, title='记忆最低重要度', description='持久化并允许进入提示词的情景记忆最低重要度。')
    min_similarity: float = Field(default=0.35, title='记忆最低相似度', description='检索相关情景记忆时要求的最低余弦相似度。')
    dedup_similarity: float = Field(default=0.88, title='记忆去重相似度', description='将新记忆视为已存记忆重复项的余弦相似度阈值。')
    prompt_dedup_similarity: float = Field(default=0.86, title='提示词记忆去重相似度', description='仅在提示词读取视图中折叠相似记忆的余弦相似度阈值。')
    profile_alias_similarity: float = Field(default=0.88, title='画像别名相似度', description='读取时将同类别画像值归为别名的余弦相似度阈值。')
    profile_value_similarity: float = Field(default=0.90, title='画像值相同阈值', description='将画像补丁值视为同一事实并增强置信度的余弦相似度阈值。')
    profile_fact_min_confidence: float = Field(default=0.55, title='画像事实最低置信度', description='存储并注入稳定画像事实所需的最低置信度。')
    max_records_per_user: int = Field(default=200, title='每用户记忆保留上限', description='每个用户和频道最多保留的情景记忆记录数。')
    extraction: MemoryExtractionSettings = Field(default_factory=MemoryExtractionSettings, title='事实记忆提取')
    embedding: EmbeddingSettings = Field(default_factory=EmbeddingSettings, title='嵌入服务', json_schema_extra={"x-ui-collapsed": True})


class ParticipationSettings(ConfigSection):
    decision_api_key: str | None = Field(default=None, title="OpenAI Decisions API 密钥", description="仅访问 OpenAI 官方 Decisions API，不复用聊天网关；使用 OPENAI_DECISIONS_API_KEY 环境变量引用。", json_schema_extra={"format": "password", "writeOnly": True}, repr=False)
    speaking_threshold: float = Field(default=75.0, title='旁观接话阈值', description='越高越安静；仅自由参与群聊的旁人话题使用。')
    decision_timeout: float = Field(default=5.0, title='旁观接话判断超时', description='上下文读取与官方 Decisions API 的总期限（秒）；失败交由主模型判断。')
    default_mode: Literal["directed", "followup", "ambient"] = Field(default="followup", title="新群聊参与方式", description="只用于迁移后首次创建的范围；已有范围保留原权限。", json_schema_extra={"x-enum-titles": ["仅点名回应", "连续对话", "自由参与"]})


class ContactReviewSettings(ConfigSection):
    model: str | None = Field(default=None, title='话题规划模型', description='仅在范围独立启用主动联系时规划真实话题；null 跟随主聊天模型。', json_schema_extra={'x-model-reference': True})
    request_timeout: float = Field(default=60.0, title='自主复盘请求超时', description='单次内部模型请求超时（秒）；不自动重试。')
    interval_minutes: int = Field(default=60, title='默认内部复盘间隔', description='已启用范围的默认复盘间隔（分钟）；复盘不等于发送。')
    daily_limit: int = Field(default=12, title='每日自主复盘上限', description='按上海时区持久记录的每范围每日复盘模型请求上限。')
    input_chars: int = Field(default=32000, title='话题规划输入上限', description='真实成员证据与话题上下文的合计字符上限。')
    output_tokens: int = Field(default=4096, title='自主复盘输出上限', description='单次内部结构化复盘的输出 Token 上限。')


class ProactiveContactSettings(ConfigSection):
    daily_limit: int = Field(default=24, title='每日自主联系上限', description='每成员每范围的每日主动联系次数，默认 24 次，包含结果未知的发送；0 仅关闭主动联系。')
    min_interval_minutes: int = Field(default=5, title='自主联系最小间隔', description='出站联系最小间隔（分钟）；只用于短时防重复，不因未回复延长。')
    member_idle_days: int = Field(default=14, title='自主联系交互有效期', description='只考虑此天数内有真实交互的成员。')
    review: ContactReviewSettings = Field(default_factory=ContactReviewSettings, title='真实话题规划', json_schema_extra={"x-ui-collapsed": True})


class ImageGenerationSettings(ConfigSection):
    model: str | None = Field(default=None, title="图片生成与编辑模型", description="原创图片生成和当前图片编辑的独立模型名称或别名；null 关闭两个工具，不跟随主聊天模型。", json_schema_extra={"x-model-reference": True, "x-model-default": False})
    svg_model: str | None = Field(default="gpt-6.1-sol", title='SVG 作者模型', description='仅 SVG 输出使用的官方作者模型 ID，默认 gpt-6.1-sol；与图片模型共用接口和凭证，不复用聊天模型。SVG 写作会额外消耗作者模型；设为 null 时省略选择，但部分账户要求显式指定。', json_schema_extra={'x-model-reference': False})
    timeout: float = Field(default=300.0, title='图片生成与编辑超时', description='单次图片生成或编辑请求的最长等待时间（秒）。')
    quality: Literal["auto", "low", "medium", "high", "xhigh", "max"] = Field(default="auto", title='图片生成与编辑质量', description='生图与编辑的默认质量；工具可逐次覆盖为 auto、low、medium、high、xhigh 或 max。auto 不发送质量参数；xhigh/max 可能增加费用与耗时。')
    output_format: ImageEditOutputFormat = Field(default="webp", title='图片输出格式', description='生图与编辑的默认格式：PNG、JPEG、WebP 或 GIF；生成工具还可逐次选择 SVG 原文件，但 SVG 不支持编辑或参考图。GIF 保留动画，JPEG 不支持透明背景。')
    output_compression: int = Field(default=90, title='图片输出压缩率', description='生图与编辑的默认 JPEG/WebP 压缩百分比（0–100），工具可逐次覆盖；PNG、GIF、SVG 不发送压缩参数。')


class ImageUnderstandingSettings(ConfigSection):
    enabled: bool = Field(default=True, title='启用图片理解', description='是否启用入站图片理解；支持视觉的聊天模型会直接接收图片。')
    describe_prompt: str = Field(default=DEFAULT_IMAGE_DESCRIBE_PROMPT, title='图片描述提示词', description='聊天模型无法直接接收图片时，视觉描述使用的备用提示词。', json_schema_extra={'format': 'textarea'})
    max_per_message: int = Field(default=3, title='单条消息图片理解上限', description='每条入站消息最多附加或描述的图片数，超出部分仅保留占位符。')


class ImageTaggingSettings(ConfigSection):
    enabled: bool = Field(default=True, title='启用图片标注', description='启动时是否使用视觉模型为本地图片生成检索标签。')
    model: str | None = Field(default=None, title='图片标注模型', description='图片标注使用的模型别名或名称；留空时使用 LLM 插件默认模型。', json_schema_extra={'x-model-reference': True})
    prompt: str = Field(default=DEFAULT_IMAGE_TAG_PROMPT, title='图片标注提示词', description='视觉模型提取图片标签时使用的系统提示词。', json_schema_extra={'format': 'textarea'})
    batch_size: int = Field(default=20, title='图片标注批次上限', description='每次启动标注流程最多处理的图片数。')
    concurrency: int = Field(default=4, title='图片标注并发数', description='图片标注和嵌入请求的最大并发数。')


class ImageRetrievalSettings(ConfigSection):
    min_similarity: float = Field(default=0.30, title='图片匹配最低相似度', description='语义检索本地图片时要求的最低余弦相似度。')
    top_candidates: int = Field(default=8, title='图片候选池大小', description='语义检索后用于随机选择的高相关候选数量。')


class ImageSettings(ConfigSection):
    generation: ImageGenerationSettings = Field(default_factory=ImageGenerationSettings, title='图片生成与编辑')
    understanding: ImageUnderstandingSettings = Field(default_factory=ImageUnderstandingSettings, title='图片理解')
    tagging: ImageTaggingSettings = Field(default_factory=ImageTaggingSettings, title='图片标注')
    retrieval: ImageRetrievalSettings = Field(default_factory=ImageRetrievalSettings, title='图片检索')


class SpeechSettings(ConfigSection):
    enabled: bool = Field(default=True, title='启用语音合成', description='安装 tts_service 插件时，是否启用语音合成工具。')
    max_chars: int = Field(default=80, title='语音合成字符上限', description='synthesize_speech 工具单次合成最多保留的字符数，优先在句子边界截断。')


class MediaSettings(ConfigSection):
    images: ImageSettings = Field(default_factory=ImageSettings, title='图片')
    speech: SpeechSettings = Field(default_factory=SpeechSettings, title='语音')


class ExaSettings(ConfigSection):
    api_key: str | None = Field(default=None, title='Exa API 密钥', description='Exa API 密钥，建议通过 entari.yml 的环境变量注入。', json_schema_extra={'format': 'password', 'writeOnly': True}, repr=False)
    search_type: Literal["auto", "fast", "deep-lite", "deep", "deep-reasoning", "neural", "instant"] = Field(default="auto", title='Exa 搜索模式', description='web_search 使用的 Exa 搜索算法。')
    search_category: Literal["company", "news", "publication", "personal site", "financial report", "people"] | None = Field(default=None, title='Exa 搜索类别', description='应用于每次搜索的可选 Exa 数据类别。')
    include_domains: list[str] = Field(default_factory=list, title='Exa 包含域名', description='Exa 搜索允许包含的域名列表；留空表示不限制。')
    exclude_domains: list[str] = Field(default_factory=list, title='Exa 排除域名', description='Exa 搜索需要排除的域名列表。')
    start_published_date: str | None = Field(default=None, title='发布日期下限', description='搜索结果发布日期的可选起始时间，使用 ISO 8601 格式。')
    end_published_date: str | None = Field(default=None, title='发布日期上限', description='搜索结果发布日期的可选结束时间，使用 ISO 8601 格式。')


class ArtifactSettings(ConfigSection):
    public_url: str = Field(default="", title='网页作品公网地址', description='独立的 HTTPS 预览域名；留空时关闭作品发布与源码工具，不得使用 Bot 管理域名。')
    capture_url: str = Field(default="http://127.0.0.1:8131/internal/capture", title='作品截图内部接口', description='独立预览进程的回环截图接口，仅供 Bot 调用，不对公网开放。')
    capture_token: str = Field(default="", title='作品截图访问密钥', description='通过环境变量注入内部截图密钥；不要在表单中填写明文密钥。', json_schema_extra={'format': 'password', 'writeOnly': True}, repr=False)
    ttl_hours: int = Field(default=24, title='作品链接有效期', description='每个版本的预览与源码下载有效期，单位小时，默认 24。')


class WebSettings(ConfigSection):
    enabled: bool = Field(default=False, title='启用网页工具', description='是否为 llm_chat 注册 Exa 搜索和网页正文读取工具。')
    search_max_calls_per_generation: int = Field(default=16, title='单轮搜索调用上限', description='单次生成允许调用 web_search 的最大次数。')
    page_max_calls_per_generation: int = Field(default=24, title='单轮网页读取上限', description='单次生成允许调用网页读取和截图工具的最大次数。')
    total_max_calls_per_generation: int = Field(default=32, title='单轮网页工具总上限', description='单次生成允许调用全部网页工具的总次数上限。')
    search_max_results: int = Field(default=5, title='搜索结果数量', description='每次搜索最多返回给模型的结果数。')
    search_timeout: float = Field(default=30.0, title='网页请求超时', description='单次 Exa 请求的超时时间（秒）。')
    page_max_chars: int = Field(default=16000, title='网页正文字符上限', description='单个网页最多返回给模型的正文字符数。')
    exa: ExaSettings = Field(default_factory=ExaSettings, title='Exa 搜索服务')
    artifacts: ArtifactSettings = Field(default_factory=ArtifactSettings, title='网页作品服务', json_schema_extra={"x-ui-collapsed": True})


class DeliverySettings(ConfigSection):
    min_interval_seconds: float = Field(default=DEFAULT_DELIVERY_LIMITS.min_interval_seconds, title='发送最小间隔', description='两次消息交付尝试之间允许的最小节拍间隔（秒）。')
    default_interval_seconds: float = Field(default=DEFAULT_DELIVERY_LIMITS.default_interval_seconds, title='发送默认间隔', description='模型未指定节拍时使用的默认消息间隔（秒）。')
    max_interval_seconds: float = Field(default=DEFAULT_DELIVERY_LIMITS.max_interval_seconds, title='发送最大间隔', description='模型可请求的最大消息节拍间隔（秒）。')
    max_text_messages_per_generation: int = Field(default=DEFAULT_DELIVERY_LIMITS.max_text_messages, title='单轮文本消息上限', description='单次生成最多允许发送的普通文本消息数。')
    max_text_chars_per_message: int = Field(default=DEFAULT_DELIVERY_LIMITS.max_text_chars_per_message, title='单条文本字符上限', description='每条普通文本消息规范化后的最大字符数。')
    max_forward_nodes: int = Field(default=DEFAULT_DELIVERY_LIMITS.max_forward_nodes, title='合并转发节点发送上限', description='单次合并转发最多包含的规范化节点数。')
    max_forward_chars_per_node: int = Field(default=DEFAULT_DELIVERY_LIMITS.max_forward_chars_per_node, title='转发节点字符上限', description='每个合并转发节点规范化后的最大字符数。')
    max_total_text_chars_per_generation: int = Field(default=DEFAULT_DELIVERY_LIMITS.max_total_text_chars, title='单轮文本总字符上限', description='单次生成通过工具交付的文本总字符上限。')
    max_media_messages_per_generation: int = Field(default=DEFAULT_DELIVERY_LIMITS.max_media_messages, title='单轮媒体消息上限', description='单次生成在文字交付前最多允许发送的媒体消息数。')


class ToolSettings(ConfigSection):
    plugin_workshop_enabled: bool = Field(default=False, title='启用插件工坊工具', description='需先加载工坊；仅当前超级用户可使用。模型分步验收和激活，无需人工审批。')
    allowed_commands: list[str] = Field(default_factory=list, title='工具命令白名单', description='call_plugin 工具允许调用的插件命令列表。')


class LLMChatConfig(ConfigSection):
    """Native grouped configuration; old flat keys require the explicit migration CLI."""

    model_config = ConfigDict(title="LLM 聊天配置")
    persona: PersonaSettings = Field(default_factory=PersonaSettings, title='角色')
    chat: ChatSettings = Field(default_factory=ChatSettings, title='聊天')
    context: ContextSettings = Field(default_factory=ContextSettings, title='上下文', json_schema_extra={"x-ui-collapsed": True})
    memory: MemorySettings = Field(default_factory=MemorySettings, title='事实记忆')
    participation: ParticipationSettings = Field(default_factory=ParticipationSettings, title='群聊参与')
    proactive_contact: ProactiveContactSettings = Field(default_factory=ProactiveContactSettings, title='主动联系')
    media: MediaSettings = Field(default_factory=MediaSettings, title='媒体')
    web: WebSettings = Field(default_factory=WebSettings, title='网页')
    delivery: DeliverySettings = Field(default_factory=DeliverySettings, title='消息交付', json_schema_extra={"x-ui-collapsed": True})
    tools: ToolSettings = Field(default_factory=ToolSettings, title='工具', json_schema_extra={"x-ui-collapsed": True})

    @model_validator(mode="before")
    @classmethod
    def reject_flat_config(cls, values: object) -> object:
        if isinstance(values, Mapping):
            diagnostic = legacy_config_diagnostic(values)
            if diagnostic:
                raise ValueError(diagnostic)
        return values
