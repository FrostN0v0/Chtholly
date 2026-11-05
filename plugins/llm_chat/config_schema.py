"""Localized WebUI schema for llm_chat configuration."""

from typing import Any
from dataclasses import fields

from .config import LLMChatConfig, PersonaConfig

_CONFIG_SCHEMA_TEXT = {
    "default_persona": ("默认角色", "未选择角色或已选角色被删除时使用的角色键，必须存在于角色配置中。"),
    "personas": ("角色配置", "按唯一角色键配置名称、人格、外观与配套参考图；在聊天中使用 llmchat persona 切换。"),
    "companion_decision_api_key": (
        "OpenAI Decisions API \u5bc6\u94a5",
        (
            "\u4ec5\u8bbf\u95ee OpenAI \u5b98\u65b9 Decisions API\uff0c\u4e0d\u590d\u7528\u804a\u5929\u7f51\u5173\u3002"
            "\u8bf7\u4f7f\u7528 OPENAI_DECISIONS_API_KEY \u73af\u5883\u53d8\u91cf\u5f15\u7528\u3002"
            "\u7559\u7a7a\u6216\u4e0d\u53ef\u7528\u65f6\u7531\u4e3b\u6a21\u578b\u5224\u65ad\u662f\u5426\u56de\u5e94\u3002"
        ),
    ),
    "companion_speaking_threshold": (
        "\u966a\u4f34\u63a5\u8bdd\u9608\u503c",
        (
            "0\u2013100\uff0c\u8d8a\u9ad8\u8d8a\u5b89\u9759\u3002"
            "\u53ea\u7b5b\u9009\u672a\u660e\u786e\u5bfb\u5740 Bot \u7684\u966a\u4f34\u7fa4\u804a\u8f93\u5165\uff1b"
            "\u5206\u6570\u4e0d\u662f\u53d1\u8a00\u6982\u7387\u3002"
        ),
    ),
    "companion_decision_timeout": (
        "\u966a\u4f34\u63a5\u8bdd\u8bc4\u5206\u8d85\u65f6",
        (
            "\u4e0a\u4e0b\u6587\u8bfb\u53d6\u4e0e\u5b98\u65b9\u8bc4\u5206\u7684\u603b\u671f\u9650\uff08\u79d2\uff09\u3002"
            "\u5931\u8d25\u4e0d\u91cd\u8bd5\u8bc4\u5206\uff0c\u56de\u9000\u5230\u4e3b\u6a21\u578b\u5224\u65ad\u662f\u5426\u56de\u5e94\u3002"
        ),
    ),
    "companion_model": (
        "\u81ea\u4e3b\u590d\u76d8\u6a21\u578b",
        (
            "\u4ec5\u7528\u4e8e\u5df2\u542f\u7528 companion"
            " \u6a21\u5f0f\u7684\u5185\u90e8\u590d\u76d8\uff1b\u7559\u7a7a\u65f6\u4f7f\u7528\u5f53\u524d"
            "\u804a\u5929\u6a21\u578b\u3002"
        ),
    ),
    "companion_request_timeout": (
        "\u81ea\u4e3b\u590d\u76d8\u8bf7\u6c42\u8d85\u65f6",
        (
            "\u5355\u6b21\u5185\u90e8\u6a21\u578b\u8bf7\u6c42\u8d85\u65f6\uff08\u79d2\uff09\uff1b\u4e0d\u81ea"
            "\u52a8\u91cd\u8bd5\u3002"
        ),
    ),
    "companion_reflection_interval_minutes": (
        "\u9ed8\u8ba4\u5185\u90e8\u590d\u76d8\u95f4\u9694",
        (
            "\u5df2\u542f\u7528\u8303\u56f4\u7684\u9ed8\u8ba4\u590d\u76d8\u95f4\u9694\uff08\u5206\u949f\uff09"
            "\uff1b\u590d\u76d8\u4e0d\u7b49\u4e8e\u53d1\u9001\u3002"
        ),
    ),
    "companion_daily_reflections": (
        "\u6bcf\u65e5\u81ea\u4e3b\u590d\u76d8\u4e0a\u9650",
        (
            "\u6309\u4e0a\u6d77\u65f6\u533a\u6301\u4e45\u8bb0\u5f55\u7684\u6bcf\u8303\u56f4\u6bcf\u65e5\u590d"
            "\u76d8\u6a21\u578b\u8bf7\u6c42\u4e0a\u9650\u3002"
        ),
    ),
    "companion_daily_contacts": (
        "\u6bcf\u65e5\u81ea\u4e3b\u8054\u7cfb\u4e0a\u9650",
        (
            "\u9632\u5931\u63a7\u515c\u5e95\u4e0a\u9650\uff0c\u9ed8\u8ba4\u6bcf\u6210\u5458\u6bcf\u8303\u56f4"
            "\u6bcf\u65e5 24 \u6b21\uff0c\u4e0d\u662f\u53d1\u9001\u76ee\u6807\uff1b"
            "\u53ef\u8bbe\u4e3a\u4efb\u610f\u975e\u8d1f\u6574\u6570\uff0c"
            "\u5305\u542b\u7ed3\u679c\u672a\u77e5\u7684\u53d1\u9001\uff1b"
            "0 \u4ec5\u5173\u95ed\u4e3b\u52a8\u8054\u7cfb\u3002"
        ),
    ),
    "companion_contact_interval_minutes": (
        "\u81ea\u4e3b\u8054\u7cfb\u6700\u5c0f\u95f4\u9694",
        (
            "\u51fa\u7ad9\u8054\u7cfb\u6700\u5c0f\u95f4\u9694\uff08\u5206\u949f\uff09\uff1b"
            "\u53ea\u7528\u4e8e\u77ed\u65f6\u9632\u91cd\u590d\uff0c\u4e0d\u56e0\u672a\u56de\u590d\u5ef6\u957f\u3002"
        ),
    ),
    "companion_member_idle_days": (
        "\u81ea\u4e3b\u8054\u7cfb\u4ea4\u4e92\u6709\u6548\u671f",
        ("\u53ea\u8003\u8651\u6b64\u5929\u6570\u5185\u6709\u771f\u5b9e\u4ea4\u4e92\u7684\u6210\u5458\u3002"),
    ),
    "companion_input_chars": (
        "\u81ea\u4e3b\u590d\u76d8\u8f93\u5165\u4e0a\u9650",
        (
            "\u89d2\u8272\u72b6\u6001\u4e0e\u8131\u654f\u5bf9\u8bdd\u8bc1\u636e\u5408\u8ba1\u5b57\u7b26\u4e0a"
            "\u9650\u3002"
        ),
    ),
    "companion_output_tokens": (
        "\u81ea\u4e3b\u590d\u76d8\u8f93\u51fa\u4e0a\u9650",
        ("\u5355\u6b21\u5185\u90e8\u7ed3\u6784\u5316\u590d\u76d8\u7684\u8f93\u51fa Token \u4e0a\u9650\u3002"),
    ),
    "max_input_tokens": ("模型输入 Token 上限", "单次主聊天模型请求允许使用的最大输入 Token 数。"),
    "output_reserve_tokens": ("输出预留 Token", "从输入预算中预留给模型输出的 Token 数。"),
    "context_rollover_ratio": ("会话切换阈值", "当前会话上下文达到可用输入预算的比例后自动生成交接并切换。"),
    "context_min_recent_turns": ("最少保留轮次", "超出正常预算时仍以完整轮次保留的最近对话数量。"),
    "context_inline_event_chars": ("事件内联字符上限", "工具参数或结果超过该值时仅在上下文中放置事件引用。"),
    "session_idle_minutes": ("会话空闲切换时间", "空闲达到该分钟数后，下一轮开始前切换上下文会话。"),
    "session_max_turns": ("单会话轮次上限", "当前会话达到该完整轮次数后生成交接并切换。"),
    "session_handoff_timeout": ("会话交接超时", "生成结构化会话交接的单次模型请求超时（秒）。"),
    "session_handoff_source_max_chars": ("交接输入字符上限", "生成交接时最多读取的事件摘要字符数。"),
    "session_handoff_max_chars": ("交接结果字符上限", "持久化结构化会话交接的最大字符数。"),
    "archived_session_read_limit": ("归档会话读取上限", "模型单次查询最多返回的归档会话数量。"),
    "event_payload_delivery_max_chars": ("事件内容返回上限", "模型单次读取已存事件内容时允许返回的最大字符数。"),
    "ask_enabled": (
        "\u6301\u4e45\u5316\u8ffd\u95ee",
        (
            "\u5141\u8bb8\u5728\u771f\u5b9e\u6210\u5458\u5bf9\u8bdd\u4e2d\u4fdd\u5b58\u8ffd\u95ee"
            "\u5e76\u7b49\u5f85\u56de\u7b54\uff1b\u7b49\u5f85\u65f6\u4e0d\u8f6e\u8be2\u6a21\u578b\u3002"
        ),
    ),
    "ask_expiry_hours": (
        "\u8ffd\u95ee\u6709\u6548\u671f",
        (
            "\u672a\u56de\u7b54\u95ee\u9898\u7684\u6709\u6548\u5c0f\u65f6\u6570\uff081\u2013168\uff09\uff0c"
            "\u9ed8\u8ba4 24 \u5c0f\u65f6\uff1b\u8fc7\u671f\u4e0d\u4f1a\u81ea\u52a8\u56de\u7b54\u6216\u91cd\u53d1\u3002"
        ),
    ),
    "web_artifacts_public_url": (
        "\u7f51\u9875\u4f5c\u54c1\u516c\u7f51\u5730\u5740",
        "\u72ec\u7acb\u7684 HTTPS \u9884\u89c8\u57df\u540d"
        "\uff1b\u7559\u7a7a\u65f6\u5173\u95ed\u4f5c\u54c1\u53d1\u5e03\u4e0e\u6e90\u7801\u5de5"
        "\u5177\uff0c\u4e0d\u5f97\u4f7f\u7528 Bot \u7ba1\u7406\u57df"
        "\u540d\u3002",
    ),
    "web_artifacts_capture_url": (
        "\u4f5c\u54c1\u622a\u56fe\u5185\u90e8\u63a5\u53e3",
        "\u72ec\u7acb\u9884\u89c8\u8fdb\u7a0b\u7684\u56de\u73af\u622a\u56fe\u63a5\u53e3\uff0c"
        "\u4ec5\u4f9b Bot \u8c03\u7528\uff0c\u4e0d\u5bf9\u516c\u7f51"
        "\u5f00\u653e\u3002",
    ),
    "web_artifacts_capture_token": (
        "\u4f5c\u54c1\u622a\u56fe\u8bbf\u95ee\u5bc6\u94a5",
        "\u901a\u8fc7\u73af\u5883\u53d8\u91cf\u6ce8\u5165\u5185\u90e8\u622a\u56fe\u5bc6\u94a5"
        "\uff1b\u4e0d\u8981\u5728\u8868\u5355\u4e2d\u586b\u5199\u660e\u6587\u5bc6\u94a5\u3002",
    ),
    "web_artifacts_ttl_hours": (
        "\u4f5c\u54c1\u94fe\u63a5\u6709\u6548\u671f",
        "\u6bcf\u4e2a\u7248\u672c\u7684\u9884\u89c8\u4e0e\u6e90\u7801\u4e0b\u8f7d\u6709\u6548"
        "\u671f\uff0c\u5355\u4f4d\u5c0f\u65f6\uff1b\u9ed8\u8ba4 24\uff0c\u6700"
        "\u591a 168\u3002",
    ),
    "merged_forward_fetch_timeout": ("合并转发读取超时", "单次调用 OneBot get_forward_msg 的超时时间（秒）。"),
    "merged_forward_max_messages": ("合并转发节点上限", "单次生成最多读取的合并转发消息节点数。"),
    "merged_forward_max_chars_per_message": ("单节点字符上限", "每个合并转发节点规范化后最多保留的字符数。"),
    "merged_forward_max_total_chars": ("合并转发总字符上限", "单次生成中合并转发内容的总字符上限。"),
    "merged_forward_max_images": (
        "\u5408\u5e76\u8f6c\u53d1\u56fe\u7247\u8bfb\u53d6\u4e0a\u9650",
        "\u5355\u6b21\u751f\u6210\u6700\u591a\u8bfb\u53d6\u7684\u8f6c\u53d1\u539f\u56fe\u6570\u91cf\uff0c\u89c6\u89c9\u6a21\u578b\u76f4\u63a5\u4f7f\u7528\u539f\u56fe\u3002",
    ),
    "channel_message_max_images": ("频道历史图片上限", "每页频道历史中最多作为本轮引用暴露的图片数。"),
    "channel_context_enabled": (
        "\u542f\u7528\u81ea\u52a8\u9891\u9053\u4e0a\u4e0b\u6587",
        (
            "\u9ed8\u8ba4\u5173\u95ed\uff1b\u4ec5\u5728\u666e\u901a\u5df2\u5bfb\u5740\u516c\u5f00"
            "\u7fa4\u804a\u8f6e\u6b21\u4e2d\u9644\u5e26\u89e6\u53d1\u6d88\u606f\u4e4b\u524d"
            "\u7684\u8fd1\u671f\u9891\u9053\u6d88\u606f\uff0c\u4e0d\u6539\u53d8\u63d0\u53ca"
            "\u6216\u56de\u590d\u89e6\u53d1\u89c4\u5219\uff0c\u4e0d\u81ea\u52a8\u8bc6\u522b"
            "\u56fe\u7247\uff0c\u5e76\u53d7\u5b57\u7b26\u4e0e Token \u8054\u5408\u9884\u7b97"
            "\u9650\u5236\u3002"
        ),
    ),
    "channel_context_messages": (
        "\u81ea\u52a8\u9891\u9053\u4e0a\u4e0b\u6587\u6d88\u606f\u4e0a\u9650",
        (
            "\u666e\u901a\u5df2\u5bfb\u5740\u516c\u5f00\u7fa4\u804a\u8f6e\u6b21\u4e2d\u6700"
            "\u591a\u9644\u5e26\u7684\u8fd1\u671f\u5148\u524d\u6d88\u606f\u6570\uff0c\u9ed8"
            "\u8ba4 10\uff0c\u5fc5\u987b\u4e3a 1 \u81f3 50 \u7684\u6574\u6570\uff1b\u5b9e"
            "\u9645\u5185\u5bb9\u8fd8\u53d7\u5b57\u7b26\u4e0e Token \u8054\u5408\u9884\u7b97"
            "\u9650\u5236\uff0c\u4e0d\u81ea\u52a8\u8bc6\u522b\u56fe\u7247\u3002"
        ),
    ),
    "model": ("主聊天模型", "会话使用的模型别名；留空时使用 LLM 插件默认模型。"),
    "eval_model": ("关系评估模型", "关系评估使用的模型别名；留空时使用主聊天模型。"),
    "model_request_timeout": ("主模型请求超时", "普通聊天模型单次请求的超时时间（秒）。"),
    "media_request_timeout": ("媒体请求超时", "用户明确请求媒体时，单次模型请求的超时时间（秒）。"),
    "image_generation_model": (
        "图片生成与编辑模型",
        "原创图片生成和当前图片编辑使用的独立模型别名；留空时不注册 generate_image 与 edit_image 工具。",
    ),
    "image_generation_timeout": ("图片生成与编辑超时", "单次图片生成或编辑请求的最长等待时间（秒）。"),
    "image_generation_quality": (
        "\u56fe\u7247\u751f\u6210\u4e0e\u7f16\u8f91\u8d28\u91cf",
        "\u751f\u56fe\u4e0e\u7f16\u8f91\u7684\u9ed8\u8ba4\u8d28\u91cf\uff1b\u5de5\u5177\u53ef\u9010\u6b21\u8986"
        "\u76d6\u4e3a auto\u3001low\u3001medium\u3001high\u3001xhigh \u6216 max\u3002auto \u4e0d\u53d1\u9001\u8d28"
        "\u91cf\u53c2\u6570\uff1bxhigh/max \u53ef\u80fd\u589e\u52a0\u8d39\u7528\u4e0e\u8017\u65f6\u3002",
    ),
    "image_generation_output_format": (
        "\u56fe\u7247\u8f93\u51fa\u683c\u5f0f",
        "\u751f\u56fe\u4e0e\u7f16\u8f91\u7684\u9ed8\u8ba4\u8f93\u51fa\u683c\u5f0f\uff1b\u5de5\u5177\u53ef\u9010"
        "\u6b21\u9009\u62e9 PNG\u3001JPEG \u6216 WebP\u3002\u900f\u660e\u80cc\u666f\u4e0d\u53ef\u4f7f\u7528 JPEG"
        "\u3002",
    ),
    "image_generation_output_compression": (
        "图片输出压缩率",
        "\u751f\u56fe\u4e0e\u7f16\u8f91\u7684\u9ed8\u8ba4 JPEG/WebP \u538b\u7f29\u767e\u5206\u6bd4\uff080\u2013100"
        "\uff09\uff0c\u5de5\u5177\u53ef\u9010\u6b21\u8986\u76d6\uff1bPNG \u4e0d\u53d1\u9001\u538b\u7f29\u53c2\u6570"
        "\u3002",
    ),
    "eval_request_timeout": ("评估请求超时", "关系评估模型单次请求的超时时间（秒）。"),
    "relationship_eval_batch_size": (
        "\u5173\u7cfb\u8bc4\u4f30\u6279\u6b21\u4e0a\u9650",
        "\u6bcf\u6b21\u540e\u53f0\u8bc4\u4f30\u6700\u591a\u5904\u7406\u7684\u5b8c\u6574\u4e92\u52a8\u8f6e\u6b21\u6570\uff0c\u4e0d\u662f\u8df3\u8fc7\u4e2d\u95f4\u6d88\u606f\u7684\u89e6\u53d1\u95f4\u9694\u3002",
    ),
    "relationship_eval_debounce_seconds": (
        "\u5173\u7cfb\u8bc4\u4f30\u5408\u5e76\u7a97\u53e3",
        "\u540e\u53f0\u5408\u5e76\u77ed\u65f6\u95f4\u5185\u4e92\u52a8\u7684\u7b49\u5f85\u79d2\u6570\uff0c\u4ece\u9996\u6761\u4e92\u52a8\u5f00\u59cb\u8ba1\u65f6\uff0c\u4e0d\u963b\u585e\u56de\u590d\u3002",
    ),
    "memory_enabled": ("启用长期记忆", "是否启用用户画像与语义记忆的检索和更新。"),
    "memory_embedding_model": (
        "记忆嵌入模型",
        "用于画像和记忆向量化的嵌入模型；名称包含 -vision- 时使用 Ark 多模态接口。",
    ),
    "memory_embedding_api_key": (
        "记忆嵌入 API 密钥",
        "嵌入服务 API 密钥，建议通过 entari.yml 的环境变量注入。",
    ),
    "memory_embedding_base_url": ("记忆嵌入 API 地址", "嵌入服务的基础 URL。"),
    "memory_top_profile_facts": ("画像事实注入上限", "主聊天提示词最多注入的稳定画像事实数。"),
    "memory_top_memories": ("相关记忆注入上限", "主聊天提示词最多注入的语义相关记忆数。"),
    "memory_min_importance": ("记忆最低重要度", "持久化并允许进入提示词的情景记忆最低重要度。"),
    "memory_min_similarity": ("记忆最低相似度", "检索相关情景记忆时要求的最低余弦相似度。"),
    "memory_dedup_similarity": ("记忆去重相似度", "将新记忆视为已存记忆重复项的余弦相似度阈值。"),
    "memory_prompt_dedup_similarity": (
        "提示词记忆去重相似度",
        "仅在提示词读取视图中折叠相似记忆的余弦相似度阈值。",
    ),
    "profile_alias_similarity": ("画像别名相似度", "读取时将同类别画像值归为别名的余弦相似度阈值。"),
    "memory_eval_profile_fact_limit": ("评估画像事实上限", "关系评估器最多接收的分组画像事实数。"),
    "profile_value_similarity": (
        "画像值相同阈值",
        "将画像补丁值视为同一事实并增强置信度的余弦相似度阈值。",
    ),
    "profile_fact_min_confidence": ("画像事实最低置信度", "存储并注入稳定画像事实所需的最低置信度。"),
    "memory_max_records_per_user": ("每用户记忆保留上限", "每个用户和频道最多保留的情景记忆记录数。"),
    "web_search_enabled": ("启用网页工具", "是否为 llm_chat 注册 Exa 搜索和网页正文读取工具。"),
    "web_search_max_calls_per_generation": ("单轮搜索调用上限", "单次生成允许调用 web_search 的最大次数。"),
    "web_page_max_calls_per_generation": (
        "单轮网页读取上限",
        "单次生成允许调用网页读取和截图工具的最大次数。",
    ),
    "web_total_max_calls_per_generation": ("单轮网页工具总上限", "单次生成允许调用全部网页工具的总次数上限。"),
    "exa_api_key": ("Exa API 密钥", "Exa API 密钥，建议通过 entari.yml 的环境变量注入。"),
    "exa_search_type": ("Exa 搜索模式", "web_search 使用的 Exa 搜索算法。"),
    "exa_search_category": ("Exa 搜索类别", "应用于每次搜索的可选 Exa 数据类别。"),
    "exa_include_domains": ("Exa 包含域名", "Exa 搜索允许包含的域名列表；留空表示不限制。"),
    "exa_exclude_domains": ("Exa 排除域名", "Exa 搜索需要排除的域名列表。"),
    "exa_start_published_date": ("发布日期下限", "搜索结果发布日期的可选起始时间，使用 ISO 8601 格式。"),
    "exa_end_published_date": ("发布日期上限", "搜索结果发布日期的可选结束时间，使用 ISO 8601 格式。"),
    "web_search_max_results": ("搜索结果数量", "每次搜索最多返回给模型的结果数。"),
    "web_search_timeout": (
        "网页请求超时",
        "单次 Exa 请求的超时时间（秒），运行时会限制在供应商允许范围内。",
    ),
    "web_page_max_chars": ("网页正文字符上限", "单个网页最多返回给模型的正文字符数。"),
    "delivery_min_interval_seconds": ("发送最小间隔", "两次消息交付尝试之间允许的最小节拍间隔（秒）。"),
    "delivery_default_interval_seconds": ("发送默认间隔", "模型未指定节拍时使用的默认消息间隔（秒）。"),
    "delivery_max_interval_seconds": ("发送最大间隔", "模型可请求的最大消息节拍间隔（秒）。"),
    "delivery_max_text_messages_per_generation": ("单轮文本消息上限", "单次生成最多允许发送的普通文本消息数。"),
    "delivery_max_text_chars_per_message": ("单条文本字符上限", "每条普通文本消息规范化后的最大字符数。"),
    "delivery_max_forward_nodes": ("合并转发节点发送上限", "单次合并转发最多包含的规范化节点数。"),
    "delivery_max_forward_chars_per_node": ("转发节点字符上限", "每个合并转发节点规范化后的最大字符数。"),
    "delivery_max_total_text_chars_per_generation": (
        "单轮文本总字符上限",
        "单次生成通过工具交付的文本总字符上限。",
    ),
    "delivery_max_media_messages_per_generation": (
        "单轮媒体消息上限",
        "单次生成在文字交付前最多允许发送的媒体消息数。",
    ),
    "plugin_workshop_enabled": (
        "\u542f\u7528\u63d2\u4ef6\u5de5\u574a\u5de5\u5177",
        "\u9700\u5148\u52a0\u8f7d\u5de5\u574a\uff1b\u4ec5\u5f53\u524d\u8d85\u7ea7\u7528\u6237\u53ef\u4f7f\u7528\u3002\u6a21\u578b\u5206\u6b65\u9a8c\u6536\u548c\u6fc0\u6d3b\uff0c\u65e0\u9700\u4eba\u5de5\u5ba1\u6279\u3002",
    ),
    "tts_enabled": ("启用语音合成", "安装 tts_service 插件时，是否启用语音合成工具。"),
    "tts_max_chars": ("语音合成字符上限", "synthesize_speech 工具单次合成最多保留的字符数，优先在句子边界截断。"),
    "image_tags_enabled": ("启用图片标注", "启动时是否使用视觉模型为本地图片生成检索标签。"),
    "image_tag_model": ("图片标注模型", "图片标注使用的模型别名或名称；留空时使用 LLM 插件默认模型。"),
    "image_tag_prompt": ("图片标注提示词", "视觉模型提取图片标签时使用的系统提示词。"),
    "image_understanding_enabled": (
        "启用图片理解",
        "是否启用入站图片理解；支持视觉的聊天模型会直接接收图片。",
    ),
    "image_describe_prompt": ("图片描述提示词", "聊天模型无法直接接收图片时，视觉描述使用的备用提示词。"),
    "image_describe_max_per_message": (
        "单条消息图片理解上限",
        "每条入站消息最多附加或描述的图片数，超出部分仅保留占位符。",
    ),
    "tag_batch_size": ("图片标注批次上限", "每次启动标注流程最多处理的图片数。"),
    "tag_concurrency": ("图片标注并发数", "图片标注和嵌入请求的最大并发数。"),
    "image_match_min_similarity": ("图片匹配最低相似度", "语义检索本地图片时要求的最低余弦相似度。"),
    "image_top_candidates": ("图片候选池大小", "语义检索后用于随机选择的高相关候选数量。"),
    "allowed_commands": ("工具命令白名单", "call_plugin 工具允许调用的插件命令列表。"),
}

_PERSONA_SCHEMA_TEXT = {
    "name": ("角色名称", "聊天与会话检查器中展示的角色名称。"),
    "prompt": ("人格设定", "角色身份、性格、口吻、拒绝表达与媒体偏好；不得覆盖系统安全或工具交付规则。"),
    "reference_image": ("角色参考图", "resources/image 下已有图片的安全相对路径；无参考图的角色请留空。"),
    "appearance": ("外观设定", "可选的外观与主要识别特征，只对当前角色生效。"),
}


def _validate_schema_translations() -> None:
    missing = {field.name for field in fields(LLMChatConfig)} - _CONFIG_SCHEMA_TEXT.keys()
    if missing:
        names = ", ".join(sorted(missing))
        raise ValueError(f"Missing WebUI translations for llm_chat config fields: {names}")
    if {field.name for field in fields(PersonaConfig)} != _PERSONA_SCHEMA_TEXT.keys():
        raise ValueError("PersonaConfig fields must have matching WebUI translations")


_validate_schema_translations()


def localize_llm_chat_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Localize the runtime model through its owning plugin's native schema fragment."""
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        raise TypeError("LLMChatConfig schema properties must be an object")
    config_names = {name for name in properties if not name.startswith(("$", "."))}
    missing = config_names - _CONFIG_SCHEMA_TEXT.keys()
    if missing:
        names = ", ".join(sorted(missing))
        raise ValueError(f"Missing WebUI translations for llm_chat config fields: {names}")
    for name in config_names:
        property_schema = properties[name]
        if not isinstance(property_schema, dict):
            raise TypeError(f"Schema for llm_chat config field {name!r} must be an object")
        title, description = _CONFIG_SCHEMA_TEXT[name]
        property_schema["title"] = title
        property_schema["description"] = description
    properties["companion_decision_api_key"].update(format="password", writeOnly=True)
    properties["companion_speaking_threshold"].update(minimum=0, maximum=100)
    properties["companion_decision_timeout"].update(exclusiveMinimum=0, maximum=30)
    properties["companion_daily_contacts"].update(minimum=0)
    properties["channel_context_messages"].update(minimum=1, maximum=50)
    properties["ask_expiry_hours"].update(minimum=1, maximum=168)
    persona_ref = properties["personas"]["additionalProperties"]["$ref"]
    persona_name = persona_ref.rsplit("/", 1)[-1].replace("~1", "/").replace("~0", "~")
    persona_schema = schema.get("$defs", {}).get(persona_name)
    if not isinstance(persona_schema, dict):
        raise TypeError("PersonaConfig schema definition must be an object")
    persona_properties = persona_schema.get("properties", {})
    if set(persona_properties) != _PERSONA_SCHEMA_TEXT.keys():
        raise ValueError("PersonaConfig fields must have matching WebUI translations")
    for name, property_schema in persona_properties.items():
        title, description = _PERSONA_SCHEMA_TEXT[name]
        property_schema["title"] = title
        property_schema["description"] = description
    persona_schema["title"] = "角色设定"
    persona_schema["description"] = "一个独立角色的人格、外观与参考图。"
    schema["title"] = "LLM 聊天配置"
    schema["description"] = "群聊会话、记忆、网页工具、交付、语音与图片能力配置。"
    return schema
