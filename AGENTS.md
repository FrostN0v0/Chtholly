# AGENTS.md

本文档为 AI 编程代理（如 Codex、Claude Code 等）提供本仓库的项目上下文与开发指南。内容应以当前源码为准；修改实现后请同步更新本文档。

> 本仓库以 `master` 为默认主分支，Bot 基于 **Entari**（Arclet Project，基于 Satori 协议）运行；`master` 由原 `etr` 分支改名而来。`resources` 是用户刻意保留的独立资源分支，不得并入应用主线或作为废弃工作分支删除。架构与迁移状态以当前源码为准。

## 项目概述

**Chtholly** 是一款 QQ 娱乐机器人工程，基于 [Entari](https://github.com/ArcletProject/Entari)（Satori 协议）运行。它本身不实现单一业务，而是通过 `entari.yml` 声明加载的社区插件与 `plugins/` 目录下的本地插件组合出功能。

- 协议层：Satori 协议；通过 `entari-plugin-server` + 适配器对接 OneBot V11 / Milky / QQ / Lagrange / Console / 纯 Satori 等协议端。
- 主要职责：提供运行时环境（`entari.yml`）、共享工具（`utils/`）、静态资源（`resources/`）、本地扩展插件（`plugins/`）。
- `entari.yml` 是不含外部账号、模型、浏览器和 WebUI 的最小默认配置；完整能力参考 `entari.full.example.yml`，个人配置保存到不入库的 `entari.local.yml`，凭证参考 `.env.example` 后写入 `.env`。配置选择顺序固定为启动参数 `--config`、环境变量 `ENTARI_CONFIG_FILE`、`entari.local.yml`、`entari.yml`；不得在升级时覆盖已有个人配置或数据库。

## 技术栈与关键依赖

- **Python**: >= 3.11, < 3.12；启动器、依赖锁、CI 与工坊沙箱统一使用 Python 3.11，移除 3.10 支持。旧沙箱镜像及验收报告必须重建，其他解释器版本须完成协议栈及 LLM 验证后再开放。
- **Bot 框架**: [arclet-entari](https://pypi.org/project/arclet-entari/) 基于官方 `0.19.2`，安装仓库内的 `0.19.2+chtholly.2`，完整保留 `arclet-entari[full]`。采用上游 staged 事务、导入绑定隔离/回滚、子插件平级挂载、配置 Schema 与 `ConfigModify` / `ApplyReport` 应用器；剩余补丁保护 Scope 隔离、子树替换及失败回滚、命令 formatter、Service 对象清理、import 别名重绑定与 Schema 片段代际归属，并修正嵌套定义重定位和 `PathLike` 字段声明。构建器按官方 wheel 与 SHA-256 重建；WebUI 使用 `1.1.1+chtholly.1`，数据库依其要求升至 `0.4.2`。删除上游已覆盖的 WebUI 枚举、子配置归属、Schema 与重载补丁，仅保留连接隔离、清理、认证初始化重试和布尔/数字严格比较。HTMLRender 上界仍以精确 uv override 保留 `full,pydantic`；不修改第三方安装目录，升级必须验证真实渲染、失败替换、重复重载和卸载。
- **WebUI 视觉边界**: `patches/webui-theme/native.css` 与 `native.js` 仅调整原生 SPA 外观、导航辅助和扩展主题同步；认证初始化修复位于独立 `webui-1.1.1-auth-init.patch`，从固定上游源码、npm lock 和 Node.js `24.15.0` / npm `11.12.1` 构建，禁止在主题脚本或供应商压缩 JS 中修改业务逻辑。构建器嵌入内容哈希命名的主题资源；`utils/webui_theme/tokens.css` 是原生与扩展页的唯一配色色板。扩展页通过 `themed_assets` 在原有 nonce/CSP 内加载本地资源；父页只向同源已挂载 iframe 发送 light/dark，opaque iframe 校验父窗口与精确 origin，独立打开跟随系统主题。不得放宽 sandbox、认证、CSP 或增加匿名资源。升级须复核登录、原生设置、插件管理、会话/表情/工坊、深浅色和 390px 窄屏，不新增第二套管理 API。
- **CLI 工具**: [entari-cli](https://pypi.org/project/entari-cli/) —— `entari init / run / new / add / remove / config / gen_main`
- **首启边界**: `main.py` 通过 `utils/startup` 在加载业务插件前使用 Entari 原生配置解析、聚合缺失前提并建立配置指定的 SQLite 父目录。`--check` 不写入或下载，`--prepare` 仅准备已启用能力的资源，不启动账号或调用模型；凭证化配置禁止 debug/trace 和 rich_error。默认配置只监听回环；接口探测使用原生 `/satori/v1/meta`，无账号时不能把需身份头的业务 API 当健康接口。
- **资源准备**: HTMLRender 固定 `0.1.0+chtholly.1` 补丁 wheel，由同一 `scripts/build_patched_wheel.py --package htmlrender` 构建，安装器与驱动复用原生缓存定位。启动器按实际缓存、显式浏览器路径和远程模式检查资源，支持显式 Linux 系统库准备但不自动 sudo。LLM tokenizer 在 `--prepare` 中按上游哈希准备，价格元数据默认使用随包副本，普通启动不依靠隐式下载；不得用空实现或错误缓存伪装准备成功。
- **干净环境验收**: `scripts/smoke_startup.py` 从受管源码和本轮新文件建立排除私有配置、运行数据与原虚拟环境的快照，实际安装依赖、启动原生服务并检查重启后配置/数据保留；`--resources` 还须通过原生服务渲染并解码核对两条浏览器链路的像素，再完成断网 tokenizer 导入，不能仅凭 HTTP 健康宣称渲染就绪。CI 在 Windows/Linux 执行最小路径，Linux 另验完整资源路径。业务测试显式使用完整示例，不再依赖面向用户的最小默认配置。
- **事件总线**: arclet-letoderea（Entari 内建依赖）
- **命令系统**: arclet-alconna（Entari 内建 `command` 模块）
- **服务管理**: launart（`Service` 基类用于跨插件依赖注入）
- **协议适配器**: `satori-python-adapter-onebot11`（默认）；`entari-plugin-server` 使用 `direct_adapter: true` 与 Entari 直连，此模式不得再配置 `basic.network`。官方 QQ 沙箱群聊与单聊事件必须在 `@qq.websocket` 的 `intent.c2c_group_at_messages` 下启用；写在适配器顶层会被配置模型忽略。QQ WebSocket 的 `token` 字段已废弃，不得配置。当前锁定协议栈使用 Python 3.11，其他解释器版本不随框架升级自动开放。
- **Server / Permission 升级**: Server 固定 `0.8.0+chtholly.1`，适配器 Schema 通过原生片段 `$defs` 重定位，不能硬编码整份配置的根路径；QQ WebSocket 的嵌套 intent、QQ Webhook 的 dataclass/路径字段及 OneBot 必须同时通过独立 WebUI 与整份配置校验。Permission 固定 `0.2.0+chtholly.1`，使用上游迁移等待，补丁只把经哈希验证的官方 METADATA 正文恢复为漏打包的 README；授权、拒绝、角色继承与超管语义不变。构建器的 `--package server` / `--package permission` 与工坊镜像白名单配套更新，不能只同步宿主锁文件。
- **Satori 共享服务生命周期**: 固定 `satori-python` `1.3.9.post1+chtholly.1` 与 `satori-python-server` `1.3.7+chtholly.1` 两个补丁 wheel，均只等待宿主退出，不因单个适配器结束而卸载共享 ASGI 应用。两发行包都携带 `satori/server`，宿主锁文件与工坊构建输入必须同时保留；`scripts/build_patched_wheel.py --package satori` / `--package satori-server` 按固定来源重建。`vendor/satori/*.whl` 必须保留 Git `binary` 属性，禁止行尾转换。验证须覆盖一个适配器结束后 WebUI/HTTP 仍可用和最终宿主清理，不仅检查安装版本。
- **Satori 服务鉴权**: `server.token` 只校验 Satori 事件 WebSocket 的 Identify token；当前锁定的 Satori Server HTTP action API 不校验该 token，因此共享的 Satori/WebUI 后端必须保持 `127.0.0.1` 监听。公网管理只能通过独立 HTTPS/OIDC 网关与明确的管理路由白名单进入，不得直接反代整个端口；Satori/OneBot 和自动 API 文档不得公开。SSH 隧道保留应急访问。OneBot 适配器的 `access_token` 只保护对应适配器连接，三者不得混用。
- **配置模型**: `BasicConfModel`（默认，dataclass 风格）/ Pydantic `BaseModel`（`arclet.entari.config.models.pyd`）/ msgspec `Struct`
- **HTTP 客户端**: httpx；浏览器截图的受控公网出口使用 aiohttp 自定义 resolver 固定已校验公网 IP
- **JSON 序列化**: orjson（LiteLLM 工具 / MCP 请求路径的显式运行时依赖）
- **LLM 兼容组合**: `entari-plugin-llm` 保留 Git `1845f1c3c65f9df4493e97f96a4c43938b176320` 的实现，通过固定源码归档、SHA-256 和构建后端生成 `0.2.2+chtholly.3`。补丁适配 Letoderea 0.22 的显式 `tools_pub.supplier` 上下文注入与原生加载结果，并让原生 `run_llm_tools` 接收已捕获的注册 tuple；不复制 Function/schema 或升级模型 SDK。Agno 保留 `<3` 和锁定的 `2.9.0`；LiteLLM 保留已验证的 `1.96.2`，以 `uv.lock` 安装，不修改第三方安装目录。
- **LLM 工具执行**: 上游 `tools.available_functions` 的 `(Subscriber, Function)` 是 schema 与依赖注入的唯一权威；模型暂停后，由本地 generation-local 边界调用上游 `run_llm_tools` 执行真实 `RunRequirement`，随后继续生成。不再维护第二份 Function/schema。工具声明捕获注册代际，跨暂停与纠正共用；执行前及原生 Subscriber 入口复核同一 tuple，已替换或卸载的声明拒绝执行，不能按同名切到新 handler。暂存候选未提升时继续使用存活前代，失败恢复旧注册；旧插件清理不得删除替代工具。外部调用登记到原生 Subscriber 的 running tasks，owner 卸载须取消并等待，阻止晚到副作用。仅本地 generation 的 Agent 开启内存 `cache_session`；授权、跨暂停调用上限、消息链顺序、只读并发、取消结算、错误脱敏和审计继续由本地边界控制。pytest 通过 `tests/conftest.py` 将 Letoderea effect 任务绑定到当前测试 loop，禁止通过取消异 loop 清理任务伪装卸载成功。
- **LLM 工具线上声明**: Agno `Function.to_dict()` 同时用于组件持久化，包含 `external_execution`、`requires_confirmation` 和 `approval_type` 等本地执行标志，不能直接作为供应商工具声明。`agno_compat.py` 的 LiteLLM `_format_tools` 仅在传输边界保留 `name`、`description`、`parameters` 与 `strict`，不修改上游 Function 或停用外部工具执行；验证必须覆盖真实模型请求、工具暂停与携带结果继续生成，不能只验证模型无工具回复或服务健康。
- `publish_web_preview` 与 `submit_plugin` 的模型源码参数固定使用 `source_files`；禁止用 Agno 媒体保留参数名 `files`，否则上游会将必需业务参数从 schema 移除，形成缺参注入失败与补参校验拒绝。继续以原生 `LLMToolEvent` / `run_llm_tools` 执行和上游 schema 为权威，不补第二套声明或关闭参数检查；网页发布回归必须经过真实工具桥并核对交付 ZIP 的原始字节。
- 网页文件与工坊提交的嵌套字段由 `tools/_submission_models.py` 的严格 Pydantic 输入模型生成上游 schema，并在工具边界校验，随后继续执行存储层既有权限、路径和容量规则。不得将 `dict[str, Any]` 直接用作工坊 manifest：当前 Agno 会把其值错误声明为空对象；必须明确标题、命令、配置、验收检查和布尔字段，并在文件映射 schema 中要求根级 `__init__.py`。验证既要覆盖原生 schema 接受合法载荷、拒绝错误结构，也要使用真实生产模型完成生成、提交与隔离验收，不能只向工具传入人工构造的正确参数。
- 受认证保护的 WebUI 扩展必须兼容上游不含 `allow-same-origin` 的 opaque iframe：会话页、表情页与工坊以内联 nonce 加载可信静态资源，通过原生父页面 `postMessage` API bridge 携带会话认证，响应严格校验父窗口与精确 origin。会话附件和表情图片通过同一桥获取经 MIME/6 MiB 校验的 Blob，切换轮次、翻页或关闭页面时释放 URL 与请求等待；表情上传把 FormData 转成可结构化克隆的 Blob，并保留生成时原始 multipart Content-Type 边界，不能使用会转小写的 Blob.type 重建边界。不得通过匿名资源路由、CORS 通配或关闭 iframe sandbox 恢复功能。
- 聊天记录的普通消息图片由 `message_images/` 按需读取，不再以模型工作缓存是否存在作为展示门禁。列表仅返回 `loadable` 与消息 `source_revision`，不下载像素；既有图片 GET 必须携带 `revision`，在缓存、协议读取和返回前后复核同账号、频道、消息、版本、图片位置及撤回/禁存状态。原生正文通过 `incoming_message_elements` 建立不可变入站指纹，不能使用 `gather` 修改后的寻址内容；出站回执仍用原始协议投影。未缓存旧图的 URL 已变化或旧正文无法核验时拒绝替代，不猜测版本。独立 LocalData 缓存保存原始字节，以内容哈希去重，有效期七天、单 Scope 64 MiB/512 项、全局 256 MiB/4096 项，启动和读写时按过期/LRU 清理，残留文件仍计入容量；不创建模型 `ImageResource`、收藏或历史读取权限。同源图片读取继续通过 opaque iframe 认证桥，保留公网 DNS/SSRF、原生账号代理、MIME/6 MiB、只读及总超时边界。读取合并同源并发请求，最后等待者取消及 WebUI 卸载均取消并等待；旧版本刷新须释放 Blob 并关闭失效原图预览。部署同步后端、前端及新缓存表，现有消息图片路由白名单不扩展；验收须含真实页面像素、缓存命中、可见区触发、撤回和取消，不把隔离协议输入宣称真实 QQ 验收。
- `meme_webui.py`、`agent_webui.py` 与 `reminder_webui.py` 清理扩展菜单及页面时必须按对象身份确认本轮注册项，不得使用 dataclass 的值相等判断；原生 staged reload 会先登记新版再释放旧版，同值不代表同一所有者。验收须经过真实原生重载，覆盖三页连续替换后仍可导航、页面 HTTP 可读，以及最终卸载只移除自己的注册项，不以路由仍为 200 代替菜单清单检查。
- 公网 SSO 是独立部署能力：`scripts/chtholly-webui-oidc.service` 运行 OAuth2 Proxy，`scripts/webui-oauth2.cfg` 对接 Casdoor OIDC，`scripts/webui.Caddyfile` 只发布管理路径。管理域名通过 Caddy 的 `WEBUI_HOST` 与 `ACME_EMAIL` 配置，Let's Encrypt 签发失败时允许使用 ZeroSSL 正式证书，不放宽 TLS 验证或更改其他站点。独立 `plugins/webui_sso` 在配置的 HTTPS origin 上向固定回环 `/oauth2/auth` 验证 SSO Cookie，再由 `utils/webui_sso.py` 为当前 HTTP 或 WebSocket 请求建立并注入原生 SessionStore 会话；禁止信任未经验证的身份头、开启全局 `local_mode` 或把 SSO 放进 `llm_chat`、工坊业务模块。公网不再要求第二次 WebUI 密码，隧道仍保留原密码；按用户决定，该 Casdoor 应用已认证账号均获得原生管理权限，使用签名 `sub`，不额外限制邮箱验证或组。凭证只进 root-owned 环境文件，OAuth token 不转发到 Bot；网关不可用不得降级直连8120。原生 SPA 的登录跳转会先加载受保护的懒加载脚本，所以部署层浏览器集成必须直接处理退出 API 成功及 API 401，再执行完整页面导航；不能只拦截 history 或返回 XHR 重定向。退出须清除两层 Cookie 并停留在固定退出页，不使用未列入重定向白名单的绝对 rd；插件卸载清理仅撤销自己的路由、中间件与签发会话。
- 提醒 WebUI 的公网路由须逐条放行 `/extension/llm-chat-reminders`、只读的 `/api/llm-chat/reminders/page`、`/scopes`、`/sessions`、`/tasks`、`/tasks/{task_ref}`、`/tasks/{task_ref}/occurrences`、`/tasks/{task_ref}/occurrences/{sequence}`（后续路径均以 `/api/llm-chat/reminders` 为前缀），以及写入 `POST /api/llm-chat/reminders/tasks/{task_ref}/manage`；详情读取原有受认证的 `/api/llm-chat/sessions/turns/{turn_ref}/events` 与 `/api/llm-chat/sessions/events/{event_ref}/payload`。全部继续经 OIDC 和原生密码会话认证；不得公开整个 `llm-chat` API 或后端端口。管理页按来源 `ChatScope`、创建时的普通会话和状态筛选全量任务，含未归属和未关联来源会话的记录；执行详情只能经任务、occurrence、实际定时 `AgentTurn` 和提醒会话的归属校验读取，历史模型、人格、上下文和送达不得以当前配置伪造。管理员可编辑目标、背景、延续状态和带时区触发时间，或暂停、恢复、取消；写入仅接受同源 JSON 与当前修订号，归属从数据库取得并通过原生 mutation ledger 确认。旧时间已确认或结果未知的任务必须先改到未来再恢复，禁止重复发送。`core/tool_trace.py` 的失败工具结果必须记录脱敏 `outcome`，让原生工具桥把错误交还模型纠正，不能让审计自身抛错掩盖工具失败。
- `reminder(request)` 的判别联合继续由 Pydantic 输入模型生成；Agno 2.9 的 schema 展开器会移除 `$defs`，却不会解析 `oneOf` 分支中的 `$ref`。`ReminderRequestBody` 向原生 Function 提供同源内联声明；验收必须在真实 `Function.parameters` 上验证合法创建、拒绝错误字段，并经原生暂停/继续桥确认任务持久化，不得只检查 `TypeAdapter.json_schema()`。
- 直连 `entari-plugin-server` 的 `DirectAdapterServer.post` 只把账号加入 Entari 注册表，不设置 `Account.connected` 或发布 `AccountUpdate`；提醒 Service 每次心跳应重新核对当前账号注册表，仅对直连账号用同一 `Login.status == ONLINE` 判定在线，普通 Satori 账号仍使用 `connected.is_set()`。账号在 Service 启动后才上线、断线变为 OFFLINE、到期任务不虚构 occurrence 的边界必须覆盖；离线不得领取，恢复后只领取未执行的原任务一次。
- 提醒 Service 的 `tool_schemas` 由根插件在注册时传入当前加载轮次的完整工具身份（含 `reminder`），不能从 `sys.modules` 猜测 Entari 动态插件名；缺失根模块会在模型启动前中断到期任务。准备阶段异常只记录静态源码位置与异常类型，不展开凭证化配置或任务内容。
- 定时提醒的模型输入携带宿主校验的 `mode`、预定与实际唤醒时间，系统层明确要求在本次工作之后调用一次 `reminder(request={"action":"resolve",...})`：一次性只能完成或暂停，自适应才可提交未来时刻及明确时区。真实回执只证明发送，不替代模型对任务的结束决议；缺少决议即暂停且不自动重发，已确认的发送也不得通过重新恢复任务重复交付。
- 每次提醒唤醒须从交付账号与频道当前生效的 `purpose="chat"` 普通会话读取限额、脱敏、只读的已完成对话快照，并与该任务自己的 `purpose="reminder"` 执行历史共同进入实际模型输入。普通会话不创建、续接、封存或写入提醒轮次；私聊只读取交付私聊自身的普通会话，绝不自动搬运来源群的历史。无活动普通会话、存在会话但无可读轮次、旧审计未记录须明确区分；`context_snapshot.selection.ordinary_chat` 保存真正选中的会话与轮次，不能把快照中的历史用户话语当作本轮新授权，也不能签发来源会话的工具或附件读取能力。
- 普通聊天的提醒提示与原生 `reminder` 工具描述应说明能力：模型可按当前对话判断是否以及何时安排下一次模型轮次；陪伴模式可在当前具有 `reminder` 权限的普通对话中安排固定复盘之外的具体主动对话，不以连续提醒禁令阻止这种组合，也不扩大自主轮次的工具权限。不得用“承诺”“明天”等固定措辞作为建任务触发器或门禁，不要求用户补授权口令，也不把未来闲聊机械转换为任务；用户指定时间不擅改，依据不足时澄清，确认持久化后才可声称已安排。提示更新推进 `SYSTEM_SCAFFOLD_VERSION`，沿用正常 handoff rollover，不删除历史。`reminders/runtime.py` 用每轮独立的共享决议容器跨原生工具子任务传递 `resolve` proposal，不能在子任务里重新绑定决议 `ContextVar` 后期待父任务读到；scope 关闭后拒绝迟到决议，其他 generation 不得共享状态。回归须经过真实 `LLMService` 暂停/继续、`run_llm_tools` 与 ReminderService 结算，覆盖确认发送后完成、静默续期、重复决议和并发隔离，不以同协程直接调用工具替代。
- 公网 SSO 使用独立鉴权回环 Redis 保存加密会话，请求 `offline_access`，`cookie_refresh=5m`、`cookie_expire=12h`；实际续期仍受 Casdoor 令牌寿命与撤销约束。`scripts/build_oauth2_proxy.py` 以固定官方 `7.15.4` 源码和 Go 工具链构建 `v7.15.4-chtholly.1`：供应商请求最多 15 秒，整次存储认证最多 20 秒，Redis 刷新锁租期 30 秒，刷新验证成功后才保存时间戳；网络、Redis 或身份服务故障返回 503 并保留票据，明确撤销与过期返回 401。刷新令牌只能省略 nonce，存在但不匹配的 nonce、签名、issuer、audience、有效期仍须验证；不能序列化 `Refreshed` 绕过 JWT 检查。每次公网请求仍须通过真实 `/oauth2/auth`，本地映射仅按已验证票据的稳定 payload 复用原生会话，不能将签名时间变化当作新身份。受认证的 `/api/webui-sso/session` 供原生 WebSocket 失败后进行合并、退避的 HTTP 恢复；健康读取 25 秒，不延长写入、不重放请求、不隐藏原生离线状态。退出先删除服务端记录再清除两层 Cookie，未确认撤销不得成功；隐藏标签页与 BFCache 恢复继续保留既有重新认证规则，静态资源未认证仅返回 401，CSRF 登录窗口一小时。
- Casdoor 的应用级 `grantTypes` 必须同时包含 `authorization_code` 和 `refresh_token`。`offline_access` 与正数 `refreshExpireInHours` 不会启用标准端点的刷新授权；生产曾仅启用前者，首次登录成功后，`/api/login/oauth/access_token` 返回 `unsupported_grant_type` 并形成持续 503。修复应通过现有应用的受认证管理 API，仅更新 `grantTypes`，保留客户端密钥、回调、权限及令牌寿命；不得改用绕过该检查的独立 `/api/login/oauth/refresh_token` 路由。可用无效的合成刷新令牌验证响应从 `unsupported_grant_type` 变为 `invalid_grant`，但这不能冒充真实会话刷新成功，也不得消耗用户正在使用的轮换刷新令牌。
- **日志与终端**: rich（Entari 内建 log 使用 loguru；凭证化运行环境必须关闭会展开局部变量的 `rich_error`）
- **包管理**: uv（`uv sync` / `uv add` / `uv remove`）
- **代码质量**: Ruff、Pyright（`typeCheckingMode = "standard"`）

### 原生插件工坊

- `plugins/plugin_workshop` 是可信宿主，`utils/plugin_workshop_core` 为 import-safe 不可变源码、manifest、SHA-256、操作日志和崩溃恢复边界，持久化路径来自 LocalData。`Actor.is_superuser` 是外部写入权限，与只读管理视图的 `is_admin` 分离；提交、重新验收及生命周期变更在 Service 与 Store 边界拒绝非 superuser。人工审批 API、版本字段及校验已删除，新库不建审批列；旧库保留历史列和原值但不读取授权，不伪造批准、不自动激活通过验收的旧候选。生成源码只能发布到工坊命名空间，不修改应用源码、配置或依赖；源码、命令检查或配置变化必须成为新版本。单一 Service 串行管理原生生命周期，重启只恢复已提交且启用的版本；停用和代码回滚不回滚外部数据。
- `utils/plugin_workshop_sandbox` 只通过显式预构建 Linux Docker 镜像验收，禁止回退宿主执行、候选构建镜像、挂载 Docker Socket 或生产目录。构建只发送固定依赖、vendored wheel 和可信 worker，预装锁定 Playwright Chromium、Inter/Noto CJK 与 Pillow；独立 `render_capability` 先实际渲染并解码可信模板，再发布候选源码。HTMLRender 仅授权候选目录，图片限 6 MiB 并完整解码、校验像素及动画预算；单命令 30 秒、默认总验收 180 秒、1 GiB 内存和 256 PID，保留只读根、非 root、drop-all、no-new-privileges、CPU 及 tmpfs 边界。容器保持 `network=none`，只挂载单次任务的只读 Unix Socket：宿主仅允许 Open-Meteo 两个固定 HTTPS GET 路径，校验全部 DNS 回答后固定公网 IP，拒绝重定向、凭证和代理继承，最多 32 请求、4 并发、单体 1 MiB、总计 8 MiB 与每请求 15 秒。取消须等待容器、代理连接和 Socket 清理。真实验收覆盖命令、Session、同源码重载、失败替换、服务及任务清理；协议输出捕获放在协议类外，避免 Entari 把同步辅助方法包装成异步 API。候选与验收器同进程，报告不是安全认证。
- 工坊容器与原生宿主的 HTMLRender 白名单须分别配置。宿主 `htmlrender.resources.local_access.allowed_paths` 保留现有模板目录，并允许与 LocalData 实际路径一致的 `plugin_workshop/runtime`；默认 `app_name: chtholly` 为 `.chtholly/data/plugin_workshop/runtime`。`NativePluginDriver.apply` 仅发布验收通过、哈希匹配并由 superuser 工具选择的源码，替换失败恢复旧包、停用删除目标包。不得授权整个 LocalData 根、`versions`、`staging` 或数据库，不开启 `allow_any_path`；容器验收不证明宿主渲染权限正确。
- 六个 generation-local 工具为 `submit_plugin`、`activate_plugin`、`rollback_plugin`、`disable_plugin`、`list_workshop_plugins` 与 `read_workshop_plugin`，由 `llm_chat.plugin_workshop_enabled` 配置启用，全部只允许宿主通过原生 `superusers().check` 确认的当前普通消息 superuser。提交只保存并隔离验收；模型读取报告、修订源码后自主激活精确通过版本，不需要人工批准或固定口令。激活、回滚与停用串行执行并按真实提交结果审计，失败和取消保留实际部分效果；回滚仍要求目标曾成功激活。范围、不可变哈希、容量、验收框架与镜像来源、命令冲突及卸载边界保留。`agent_access_scope` 的每次进入持有独立共享 lifetime，退出即拒绝继承旧 ContextVar 的迟到工具调用；嵌套 scope 恢复父级有效期，不改变其他工具的读取语义或 DeliveryState 复用规则。定时提醒、自主陪伴、引用、历史、用户名自称和 WebUI Cookie 不能授予 superuser。
- 工坊指令只保留 superuser 只读的 `workshop help/list/show`，不注册裸 `workshop` 或任何批准、激活、回滚、停用别名。注册函数绑定当前子模块原生所有者，重载不得查回旧 owner。WebUI `/extension/plugin-workshop` 与 `/api/plugin-workshop` 仅提供经密码认证的 GET 视图，删除全部写路由、编辑对话框和审批控件；旧写入返回 404/405。opaque iframe 继续用内联 nonce 可信资源与原生 `postMessage` API bridge，校验父窗口及精确 origin；源码、HTML、日志始终作为纯文本，不执行候选前端，不放宽 sandbox、CSP、认证或公开源码。
- `webui_auth.py` 在工坊注册时以及 WebUI 的 Startup 之后启用配置密码的真实验证，保持回环监听；无密码或已有免密会话时拒绝加载并要求完整重启，禁止提升旧免密 Cookie。密码哈希只能更新受类型检查的 WebUI 运行时模型，不能对 Entari 的 bound Proxy 赋值触发 YAML 保存；生产配置保护器必须继续拒绝明文或哈希凭证写入。生产通过 Bot 用户的 rootless Docker 与 `DOCKER_HOST` 使用验收器，不授予 rootful Docker 组权限；Socket 放在 systemd 既有可访问的受限路径，内存、CPU、PID 与只读根目录限制必须以真实容器验证。
- 配置应用控制器访问 `/api/config-apply/status` 必须保持原有会话认证，使用配置中的 WebUI 环境引用密码经固定回环 `/api/auth/login` 获得 Cookie，仅在 401 时重新认证一次。禁止为健康探测放开匿名状态接口；控制器拒绝 HTTP 重定向与环境代理，Cookie、密码只存在于短期内存，不写状态文件、日志或 YAML。

## 目录结构（目标形态）

```text
Chtholly/
├── entari.yml             # Minimal credential-free configuration
├── .env                   # 环境变量（需 arclet-entari[dotenv]）；存放敏感值，不入库
├── entari.local.yml       # Private user configuration, ignored by Git
├── entari.full.example.yml # Advanced opt-in configuration
├── .env.example           # Feature-scoped credential names
├── main.py                # Portable startup and prerequisite checks
├── plugins/               # 本地插件目录
│   └──...                 # 各插件
├── utils/                 # 跨插件共享工具（纯函数库，不写 Entari 副作用）
│   └── path.py            # 静态资源目录常量
├── resources/             # 静态资源（字体、图片、音频）
├── config/                # 运行期配置文件目录（gitignored）
├── data/                  # 运行期数据文件目录（gitignored，与 .localdata 协同）
├── logs/                  # 运行日志（gitignored，Entari log.save 启用时写入）
├── docs/                  # 文档 / 图片
├── pyproject.toml         # 依赖、Ruff/Pyright 配置
├── uv.lock                # uv 锁文件
└── README.md
```

> 第三方插件实现位于 `.venv` 或 uv 缓存中，请勿直接修改；如需定制先向上游反馈或 fork。迁移期仍残留的 NoneBot2 风格插件需要按本文规范重写为 Entari 插件。

## 运行与常用命令

```bash

# Check prerequisites, prepare selected resources, and start the Bot
uv run --locked main.py --check
uv run --locked main.py --prepare
uv run --locked main.py

# 安装插件并写入 entari.yml
entari add <plugin-name> [-D] [-O] [-p NUM] [--key KEY]
# 目前add指令会因为未读取到env而报错，所以请使用 uv 安装插件并手动配置 entari.yml

# Synchronize the supported locked dependency set
uv sync --locked --all-extras

# 格式化与静态检查
uvx ruff format
uvx ruff check 
uvx ruff check --fix

# 构建发布包
uv build
```

项目已有包含首启检查的 `main.py`，不要通过 `entari gen_main` 覆盖它；原生 `entari run` 会调用该现有入口。

## 插件开发规范

### 插件结构

单文件插件 `plugins/my_plugin.py`：

```python
from arclet.entari import metadata, Plugin, Session, MessageCreatedEvent, plugin

metadata(
    name="my_plugin",
    author=[{"name": "FrostN0v0"}],
    version="0.1.0",
    description="A simple plugin",
    config=Config,  # 可选：声明配置模型
)

plug = Plugin.current()


@plug.dispatch(MessageCreatedEvent)
async def on_message(session: Session):
    if session.content == "ping":
        await session.send("pong")
```

包插件 `plugins/my_plugin/__init__.py`：其下每个 `.py` 或子目录自动成为子插件，可在主配置中用 `my_plugin.foo: {}` 单独配置/禁用。`# entari: plugin` 标记普通导入为插件依赖；`# entari: subplugin` / `# entari: package` 标记子插件依赖。

`metadata` 的 `role` 取 `PluginRole.NORMAL`（默认，可被 `::control` 管理）/ `UTILITY` / `LIBRARY` / `COMPLEX`。

### 事件与响应器

- `@plugin.listen(EventClass)` 或 `@plug.dispatch(EventClass)` 注册事件监听器
- 也可直接用 letoderea：`import arclet.letoderea as leto; @leto.on(EventClass)`
- 常用事件：`MessageCreatedEvent` 等 Satori 事件；生命周期 `Startup` / `Ready` / `Cleanup` / `AccountUpdate`；插件事件 `PluginLoadedSuccess` / `PluginLoadedFailed` / `PluginUnloaded`；`ConfigReload`；指令事件 `CommandReceive` / `CommandParse` / `CommandOutput`；发送事件 `SendRequest` / `SendResponse`
- 生命周期亦可用 `@plug.use("::startup")` / `"::ready"` / `"::cleanup"` 形式
- 依赖注入：handler 参数如 `session: Session`、`app: Entari`、`account: Account`、`channel: Channel` 等按类型自动注入

### 指令系统

Entari 内建 `command` 基于 Alconna：

```python
from arclet.entari import command, MessageChain, Session


@command.on("echo {content}")
def echo_(content: str):
    return content


@command.command("add <a> <b>")
def add(a: int, b: int):
    return f"{a + b = }"


# 复杂指令用 Alconna 实例
from arclet.alconna import Alconna, Args, AllParam

alc = Alconna("echo", Args["content", AllParam])
disp = command.mount(alc)


@disp.handle()
async def echo_(content: command.Match[MessageChain], session: Session):
    await session.send(content.result)
```

通用参数：`need_reply_me`、`need_notice_me`、`use_config_prefix`、`ignore_prefix_filter`。全局指令配置走 `.commands` 插件。

### 过滤器

```python
from arclet.entari import filter_, plugin, MessageCreatedEvent


@plugin.listen(MessageCreatedEvent)
@filter_.public & filter_.user("123456789")
async def on_msg(session: Session):
    await session.send("hi")
```

配置文件中用 `$filter` 表达式，避免在源码里硬编码账号：`$filter: channel.type is public and user.id in ['123']`。可用变量：`channel`、`member`、`guild`、`user`、`env`、`message`、`platform`；支持语义运算符 `eq`/`gt`/`nin` 等、`regex(...)` 函数；禁用乘法/幂/整除/位运算。

### 配置模型

```python
from arclet.entari import BasicConfModel, plugin_config


class MyConfig(BasicConfModel):
    foo: str
    bar: int = 42


config = plugin_config(MyConfig)
```

`BasicConfModel` 通过类参数 `extra="forbid" | "allow" | "ignore"` 控制额外字段。也可用 Pydantic `BaseModel`（`from arclet.entari.config.models.pyd import BaseModel`）或 msgspec `Struct`。

### 数据存储与定时任务

- `.localdata` 插件 + `local_data`：`get_cache_dir()` / `get_data_dir()` / `get_temp_dir()` / `get_xxxx_file(...)`；本地插件统一用它管理持久化路径，不要自造路径。
- `.scheduler` 插件 + `scheduler.cron("0 0 * * *")` / `scheduler.every(5, "minute")` / `scheduler.invoke(10)`（延时任务）。
- 跨重启的状态用 `keeping("name", default, dispose=...)` 包装；插件被卸载时仍保留。

### 副作用与热重载

- 热重载：启用 `::auto_reload`（`watch_dirs`、`watch_config`）。
- Entari 会自动清除事件监听器、指令、上游插件导入等副作用；其他手动副作用用 `collect_disposes(lambda: ...)` 注册清理。
- 任何在运行期会被多次加载/卸载的插件都必须保证幂等清理：全局可变状态要么用 `keeping`，要么在 `collect_disposes` 中还原。
- `channel_perception` 与 `llm_chat.agent_runtime` 的数据库 Ready 处理器通过 `Annotated[SqlalchemyService, on_stage("blocking")]` 等待原生服务，`on_stage` 从 `arclet.entari.core` 导入；保持 `-100` / `-90` 优先级、迁移锁和重载时的非阻塞就绪检查。默认注入阶段 `prepared` 不能替代建表后的 `blocking` 边界。生命周期验收覆盖服务迟注册及延迟准备时不抢跑、子树新增后代及失败回滚、提升后动态 niche 的执行和清理，以及真实 `EntariConfig.generate_schema` 产物的嵌套字段校验。
- `load_plugin`、`reload_plugin` 与 `reload_subplugin` 返回结果对象：先判断真值，成功后读取 `.plugin`，失败后读取 `.error`；不得用 `is None` 或 `is True`，也不得把结果对象当插件实例。`RootlessPlugin` 已移除，隔离注册改用 `plugin.niche`；其返回值是与父插件绑定的 Plugin，按原生阶段执行 `exec_apply`。

### 服务（Launart）

跨插件能力以 `launart.Service` 子类暴露，通过 `add_service(...)` 注册。Entari 0.19 的类型注入等待服务注册并默认等到 `prepared`；确需运行阶段时可用 `Annotated[ConcreteService, on_stage("blocking")]`，不再使用已移除的 `inject` 或 metadata `depend_services`。这不替代 Service 自身的 `required` 与 Launart 阶段顺序，也不得在同步工具入口等待服务。新增服务型能力优先走 Service 而非全局单例。

### 消息链与自定义元素

- `MessageChain` + 元素 `At`、`Image`、`Text`、`Quote` 等；支持 `+` 拼接、`in` 检测、`[Element]` / `.get(Element)` / `.include(Element)` / `.select(Element)` 提取、`.map(fn)`。
- 自定义渲染元素：`@plugin.component("greet")` 注册后，消息中可用 `<greet name="..."/>` 标签。

## 开发规范

### 代码风格

- 行长度与格式遵循 `ruff` 与项目已有设置。
- Python 目标版本：3.11。
- Ruff lint 规则见 `pyproject.toml` 的 `[tool.ruff.lint]`。
- Pyright 使用 `typeCheckingMode = "standard"`。
- 保持现有代码风格：异步函数、配置模型（`BasicConfModel` 优先，跨框架兼容场景用 Pydantic）、短中文注释风格。

### 插件分层与类型边界

- 插件入口文件保持轻量：`plugins/<name>/__init__.py` 只放 `metadata(...)`、`plugin_config(...)`、`Plugin.current()`、注册函数调用和必要日志；复杂业务必须拆到职责明确的子模块。
- 可被测试、复用或被 Pyright 独立分析的纯逻辑，放到 import-safe 包中，例如 `utils/<domain>_core/`。这些 core 包不得导入 `arclet.entari`、`entari_plugin_llm`、`entari_plugin_database`、`launart`，也不得执行插件注册、服务注册或其他运行时副作用。
- Entari/LLM/数据库/HTTP 等动态边界应与纯算法分离；小插件可以在同一 runtime 模块内组织相关 handler、command、tool 或轻量 IO，但当一个模块同时承载多个变化方向（如事件注册、外部 API、持久化事务、渲染、复杂算法）或文件明显膨胀时，必须按职责拆分。
- 外部 JSON、LiteLLM response、SQLAlchemy row、插件 `_extra` 等动态对象必须在边界处用 `Mapping[str, object]`、`dataclass`、`TypedDict`、`Protocol`、`TypeGuard` 或局部 `cast(...)` 收窄；核心算法不得把 `Any` 贯穿到底。
- WebUI 通过运行时 `metadata(..., config=...)` 生成 JSON Schema；`llm_chat` 本地化使用原生 `Plugin.register_schema`，由 `Plugin.config_schema` 统一处理片段、嵌套定义和引用重定位，不再保留空 Pydantic 适配类。`BasicConfModel` 字段仍须为 Entari SchemaGenerator 可表示的类型，递归 `TypeAlias` 不直接作为配置注解。新增字段须同步翻译映射并验证真实原生 Schema；部署同步 `config_schema.py`。其他尚未迁移的 Pydantic adapter 保留原边界，不混用两套声明。
- 测试直接导入 import-safe core 包，不通过 `sys.path.insert(...)`、synthetic package alias 或文件级 Pyright suppress 绕过插件副作用；pytest 的 import 根通过 `pyproject.toml` 配置。
- 新增 provider / client 类必须支持显式依赖注入测试 seam（例如可传入 HTTP client/transport），测试不得改写私有属性。
- 对会被 `::auto_reload` 重复加载的运行时副作用，注册时同步考虑清理：长任务用 `collect_disposes(...)` 取消，跨卸载状态用 `keeping(...)` 或明确的持久化存储。
- 结构质量门槛：入口文件原则上保持在 120 行以内；本地插件生产文件原则上保持在 250 行以内。超过不是硬错误，但必须能用单一职责解释其存在；否则优先按 `config` / `schemas` / `data_source` / `client` / `render` / `listener` / `command` / `runtime` / `utils` 等自然边界拆分。

### 基础建设

- 项目引进了 `entari-plugin-browser`、`entari-plugin-htmlrender`、`entari-plugin-llm`、`entari-plugin-database`、`entari-plugin-permission` 作为基础建设。既有帮助菜单和状态页继续复用 `entari-plugin-browser`；通用 HTML、Markdown、受控 Jinja 模板转图片优先使用 `entari-plugin-htmlrender` 的 `HtmlRenderer` / `HtmlRenderService`，AI 会话调用、数据库及 ORM、权限管理分别复用其余插件。
- `plugins/webui_config_apply` 在原生 `config_service._update_section` 边界保护保存与插件状态变更，不替换 WebUI 1.1.1 的 PUT 路由和响应：保持 `If-Match`、整段替换、字段 diff、默认值省略及 `ApplyReport`。`staging.py` 构造独立候选，`serializer.py` 保留 YAML 注释、顺序、引号和未变化的 `?` / `~` / 显式状态写法；环境引用与模型继承继续由 `utils/webui_config_core` 规范化，不把布尔值当数字。`persistence.py` 保留 inode，在运行发布前完成写入、fsync、关闭和独立解析，恢复时不覆盖外部写入。普通插件经原生 `ConfigModify` 应用；失败保留候选及真实失败报告，运行摘要不得推进。LLM 模型字段仍走快照热更新，LLM 工具、WebUI、数据库、协议服务、基础配置及适配器走受管重启，控制器缺失则写前拒绝。跨文件写入仍需受控部署，工坊配置和通用生命周期不能越过其模型工具权限；写入保留原生认证、同源限制和脱敏错误，hook 与中间件按所有权卸载。
- `model_reload.py` 复用已加载上游 `Config` 的类型与校验，不建第二套模型 Schema，不向全局事件广播解密凭证。先原子修复默认/会话模型且保留指针和未知字段，再替换完整运行字段；不能修改旧模型，活动聊天及纠正继续使用捕获快照。LLM `0.2.2` 原生监听器仍不完整，不因 WebUI 改用原生应用器而绕过本地模型边界。隔离验收通过真实 `it(Launart)` 加入 Entari、运行到插件服务 `blocking` 后操作，并在活跃事件循环内完成原生清理。控制器仅对相同摘要且 `last_application` 为 `applying` / `hot_reload` 的候选等待最多 90 秒；五次连续健康、运行/磁盘摘要及必需插件验收后才推进 last-good。显式重启仍重启，新候选不被旧验证覆盖。脚本与 `TimeoutStartSec=750` 的 systemd 单元须配套部署。
- 生产控制器安装在 `/usr/local/sbin/chtholly-config-apply`，systemd 单元必须显式设置 `Environment=PYTHONPATH=/opt/chtholly`；`WorkingDirectory` 不会把项目根目录加入直接执行 Python 脚本的导入路径。部署后必须经真实 `chtholly-config-apply.service` 验证导入和热更新确认，不得只在已注入 `PYTHONPATH` 的测试进程中检查。该设置不改变源码只读边界或配置文件白名单。
- 配置控制器的 stop 等待取 systemd `TimeoutStopUSec` 加 15 秒；未知、无限或超过受管期限的设置先拒绝。即使 stop 返回失败，也只有 `inactive/dead` 或 `failed/failed`、主/控制 PID 均为零、无待处理 job 且 cgroup 已清空或移除时才可继续写配置与启动。控制器总期限覆盖候选及回滚两次停止、启动与健康验收；必需插件来自完整启用配置，原生点前缀内建插件按 `$` 配置所有者验收，不只检查变化项或 HTTP 200。陪伴限额在 `utils/webui_config_core` 写前复用 `utils/companion_core` 校验，允许 YAML 数字包装但不把布尔值当数字；不得为恢复服务降低管理员已明确设置的合法额度。
- `plugins/tts_service` 以 Launart Service 暴露 GPT-SoVITS GSVI / Fish Audio 合成能力；GPT-SoVITS provider 通过带 Bearer 鉴权的 `/version`、`/models/{version}` 与 `/v1/audio/speech` 动态发现并校验版本、角色模型、参考语言、情绪、合成语言和语速。`llm_chat` 的 `list_tts_voices` 是只读目录工具；用户指定角色、版本、参考或情绪时必须先读取目录，再把精确选项传给 `synthesize_speech`，目录缺项不得替换或猜测。生产 GSVI 以进程级推理锁串行执行，请求超时必须覆盖排队、权重切换和推理；短句使用 `text_split_method: "不切"` 避免按标点拆成多次串行声码器推理，当前生产超时为 `900` 秒。`synthesize_speech` 只准备内联 `data:audio/*;base64` 资源并返回本轮 `media_ref`，由 `send_msg` 显式交给 Satori / OneBot，禁止传递仅 Chtholly 主机可见的 `file://` 临时路径；协议端确认发送成功后才能写入语音历史 marker。
- TTS 目录与默认选择分离：默认声音、版本或参考失效时，目录仍返回真实资源，`default_selection=null` 并附脱敏 `default_selection_error`；合成仍严格检查本次最终选择，不将显式不存在的选项替换为其他声音。HTTP 或损坏目录继续报错，Fish Audio 语义不变。
- `llm_chat` 使用 `default_persona` 和 `personas` 配置多个角色；每个 `PersonaConfig` 包含 `name`、`prompt`、`appearance` 与可选的 `reference_image`。旧顶层 `persona` / `self_reference_image` 已移除，配置迁移必须保留原人格文本、口吻与对应参考图。角色口吻与情景表达由用户填写的 `prompt` 定义，默认人格不得额外拼接剧团式口吻、情景对白或固定说话示例。通用 `SYSTEM_SCAFFOLD` 不得包含固定角色身份、服饰、撒娇口吻或媒体偏好。每轮捕获当前角色的参考图配置，不依赖聊天模型是否支持视觉，也不向聊天消息注入角色像素。角色相关生图或编辑通过 `use_persona_reference=true` 按需加载真实字节并直接交给独立图像模型；无关主体不得附图，指定参考不可用时明确失败，不能悄悄退化为文字生图。输入只在 generation-local 状态中复用，受 `resources/image`、6 MiB 与 JPEG/PNG/WebP/GIF 边界约束，不进入聊天历史或用户图片收藏。
- 仓库角色配置保留默认 `chtholly`，并提供按 PRTS 档案、语音、模组故事与活动剧情整理的 `pepe`；佩佩的原版初始立绘保存为 `resources/image/persona/Pepe.png`，只在该角色的参考图配置中使用，不加入表情目录。
- `personality.py` 以独立 ORM 表保存 ChatScope 的角色选择和 ContextSession 的不可变人格快照，角色身份、人格文本、外观及参考图共同进入 baseline 指纹；历史会话不得被当前配置重新标记。`llmchat persona` 列出角色，超管可用 `llmchat persona <key>` 在当前范围原子切换并创建无 handoff 的干净话题；选中相同有效角色不重复建会话。准备阶段与切换共享短作用域锁，释放后各成员的模型生成仍可并行；每轮及其后台 evaluator 使用捕获的人格文本。关系、画像和长期记忆仍保留既有存储语义，不因换角色清空。
- `llmchat session` 只读查询已有作用域与活动会话，不创建数据库行或调用模型。`session_inspection.py` 区分逐请求实际 Token、旧版整轮统计和上下文估算；未知值为 null，缓存及推理 Token 是子项而非额外总量，真实请求不得与整轮 `model_attempt` 重复累计。列表及用量查询只提取必要 JSON 字段，不为计数加载全部模型输入。PersonaConfig 本地化直接修改原生 Schema 中经 `$ref` 定位的定义，保留 `$defs` 并由 Entari 处理嵌入路径；不再以 Pydantic 包装器内联嵌套模型。当前 Entari 的 `extra="forbid"` 仅体现在生成 Schema，不能假设其运行时会拒绝所有未知键。
- 帮助菜单，当前项目拟参考 [`nonebot-plugin-picmenu-next`](https://github.com/lgc-NB2Dev/nonebot-plugin-picmenu-next) 的菜单功能，结合 entari 基建，实现一个自动生成、界面美观、自定义程度高，开发简单的图片帮助基建插件。
- 会话互动系统：`plugins/llm_chat` 已基于 LLM 插件实现公开群聊人格对话，用户轮次使用 `speaker` / `content` JSON 区分多人发言，图片继续走独立视觉链路。主聊天只接收按类别筛选的画像值和相关记忆，关系 evaluator 接收 canonical 画像与 aliases；语义分组和去重只构造可逆读取视图，持久化继续使用 exact key 并保留原始数据。表情、预录语音、TTS 与白名单插件命令均通过实际注册工具按需调用。模型使用 `send_msg` 按有序 segments 发送一条原生 MessageChain，自主决定文字、艾特、图片的位置和消息边界；OneBot 合并转发先经 `prepare_merged_forward` 准备，再由 `send_msg` 单独发送。不支持的组合在发送前拒绝，不自动拆条或回退，未知传输错误、超时和取消不得重发。成功消息按真实顺序投影为一个 assistant 历史行，媒体 marker 留在原消息位置，不提前写入或重复持久化；生成、最终发送或取消失败只尽力保存已确认前缀，不启动 evaluator 或关系更新。发送额度、节拍与媒体上限通过独立 generation-local `DeliveryState` 在运行时、system prompt 和工具处理器之间共享同一组规范化限额。网页能力固定通过 Agno `ExaTools` 提供 `web_search` 与 `read_web_page` 两个只读工具：时效问题按需使用 Exa 搜索，公开页面通过 Exa Contents 获取限幅正文；独立的 generation-local `ContextVar` 同时隔离授权域与 effective budget，运行时、system prompt 和 tool schema 必须共享同一组规范化限额。所有目标必须经过公开 URL 与敏感 query 校验，网页摘要和正文始终视为不可信数据，不得扩大工具权限、覆盖系统规则或索取隐私。公开群聊由 priority `900` 主处理器接管，并以 priority `999` claim guard 在原生 priority `1000` 自动对话前硬阻断失败穿透；精确工具循环耗尽仅允许基于已积累 transcript 执行一次无工具 finalizer，且不得复述已成功发送内容或部分回退已确认前缀；其他生成或最终化失败均记录脱敏 warning 后静默 `BLOCK`。
- `llm_chat` 按 `platform + account_id + channel_id + platform_user_id` 执行 cooperative steering：同一成员后续通过原有寻址入口的消息有序加入当前逻辑 `AgentTurn`，不取消、不重建会话，不设置固定等待窗口。不同成员仍并行；已开启 companion 的私聊沿用原有入口。每任务最多接纳 64 条真实输入，满额或已封口后按 FIFO 等待下一任务，不丢输入。协议消息 ID 只去重同一真实事件；相同文字不同 ID 不合并。priority `999` claim guard 仍阻断原生自动聊天，未寻址群消息不得进入队列。
- `steering.py` 共享可变任务状态，`steer_inputs.py` 逐条标准化补充文字、引用、提及和图片，`steer_model.py` 只在主模型请求边界接入：先完成全部工具结果，再附新 user 输入；只丢弃尚未执行的旧候选，已开始工具结算后为剩余旧调用记录匹配的未执行结果。真正发送前复核修订，未尝试的预留可释放，已确认或未知副作用不得重放。最终发送和补充续跑共用工具、网页、媒体和交付预算，Token 上限含完整工具 transcript；任务封口后拒绝迟到子任务。每条补图保留自己的原始位置及稳定任务级引用，根 Session 只可访问显式接纳的资源；收件、应用和拒绝分别审计，`steer_*` 为管理员数据，不能签发历史读取许可。所有已应用本人输入按顺序进入一次关系证据、陪伴观察与快照，不把引用或预载群消息归给本人；提示版本正常 handoff，不清空历史。
- `llm_chat` 出站由 `utils/group_delivery_core.py` 的纯调度队列和 `group_delivery.py` 的原生运行边界按 `platform + account_id + channel_id` 协调，模型、搜索与媒体准备仍按成员并行；只在真正可发送时选择就绪消息，不为尚未提交或延迟未到的续条占位。每组最多连续 3 条或自首条开始 4 秒，达到边界时让其他就绪轮次公平轮转；共用原有规范化节拍，缺少现成续条立即让位。公平轮转边界不等于引用边界：同一轮未被打断的连续消息只在首条引用，达到条数或时间边界、等待模型或媒体均不重新引用。切换发言轮次、同频道其他成员插话或无关插件出站后恢复时，再用认领时固定的原入站消息 ID 添加原生 `Quote`；不让模型提供 ID，不额外艾特，也不把引用标记写进 assistant 正文历史。`reply_payload.py` 避免 OneBot 语音、视频、文件和合并转发被拆出空引用：保持原生载荷，后续确有正常文字或图片时再引用；整轮仅含这些媒体时直接完成，不生成额外归属文字、空引用或占用文字额度。实际发送限时 30 秒，排队取消不算发送尝试，传输取消或超时保留未知结果且不重发；轮次结束拒绝迟到子任务发送，卸载取消等待者、传输及定时器，旧运行边界清理不得移除替换边界。
- `llm_chat` 用单一可替换的 QQ 系统表情提供粗粒度进度：处理、思考、读取、媒体生成和可恢复错误只保留当前状态；成功、部分交付、失败及明确拒绝使用固定终态。瞬态由每条反馈独立的后台 worker 合并，只应用最新阶段，`set_stage` 不等待协议调用，避免慢速表情 API 阻塞工具或首条回复；终态与沉默先等待在途 worker（超时取消），取消/卸载取消 worker 并清除未结束的瞬态。同成员补充继续原任务，不把原消息标成被取代。主动沉默清除瞬态并标记已结束，不追加失败或拒绝表情。表情 ID 是 `reaction_feedback.py` 内部常量，不进入配置；调用短超时、fail-open，不占交付额度，不进入历史、模型或 evaluator；卸载只清除未结束的瞬态。
- 生产 `LLOneBot` 的 `set_msg_emoji_like` 请求参数固定为 `message_id`、`emoji_id` 与 `set`；当前 Satori OneBot11 适配器的 LLOneBot 分支仍发送旧 `emoji` 参数并通过独立 `unset_msg_emoji_like` 删除，会被 LLBot 8.1.7 以 `$.emoji_id missing required key` 拒绝。`reaction_feedback.py` 必须按账号缓存 `get_version_info` 结果，仅对 `app_name == "LLOneBot"` 使用内部接口的真实契约，其他 OneBot 实现与非 OneBot 平台继续使用 Entari 通用 reaction API。
- `protocol_compat.py` 修复 Entari 0.19 API instrumentation 对 `internal(..., **kwargs)` 的错误绑定：调用已绑定的 `*bounds.args` / `**bounds.kwargs`，不能把参数再包进顶层 `kwargs`，否则 reaction、合并转发与戳一戳均会缺少真实参数。内部请求保留 `APIRequest` 拦截和 `APIResponse` 观察，失败通知后重新抛出，禁止返回异常对象伪装成功；兼容层覆盖已有及新建账号，重复安装与清理保持所有权，普通 API 和第三方安装文件不变。
- 群聊感知基础设施由 `plugins/channel_perception` 的 Service 接收消息、更新、撤回、成员变化与真实 `SendResponse`，监听器仅标准化并入有界队列。数据按 `platform + account_id + channel_id` 隔离，默认每频道保留 7 天、500 条消息及 90 天、1000 名参与者。原生艾特的有序身份保存在可空 `mentions_json`，启动写入前执行幂等加列迁移；旧行保持未知，不按显示名回填，纯文字伪艾特不算身份。更新替换元数据，撤回清空正文和艾特，查询逐次检查保留期、条数、命令和删除状态。只保存正文、图片数量、原生身份关系，不持久化协议图片 URL；历史图片仍通过当前频道 `Session.message_get(...)` 定位原消息，只提取顶层图片。内部身份用 `User.id`，展示名与 `participant_ref` 分离；Bot 出站消息 ID 必须来自真实回执。
- 群聊感知依赖 `entari-plugin-user`，因此 `database.create_table_at` 固定为 `preparing`；`channel_perception` 在早期 `Ready` 优先级等待数据库服务进入 `blocking`，避免全新数据库首启时用户插件先于建表同步超管。
- `llm_chat` 群聊感知边界：统一成员身份及原有关系迁移语义不变。`channel_context_enabled` 默认关闭，开启后普通已寻址群聊在准备阶段按 `channel_context_messages`（默认 10，范围 1–50）预载触发消息之前的最近记录；复用原生 `recent_messages` 的同平台、账号、频道与可读过滤，通过精确宿主消息锚点排除当前和后续记录，锚点缺失不得回退成无界最新读取。预载包含成员与 Bot 发言，最多 12,000 字符，按最新连续窗口截断并进入真实 Token 预算；仅附图片数量，不签发消息或图片能力，不下载、不识图。私聊、提醒和主动陪伴不预载，关闭时不查询，失败明确标为不可用且不阻断当前聊天。数据附在 user JSON 的独立 `recent_channel_context` 中，仅管理员上下文快照保存实际注入；当前用户原文授权、可见历史、画像、记忆及关系证据不含其他人的预载话语。已附记录足够时不重复调用 `read_channel_messages`，缺少现场、原图、精确回复或更早范围时再按需读取、分页；明确询问近期群消息时仍排除普通 addressed history，不无目的遍历建立档案。工具返回 generation-local `message_ref`、`reply_to_ref`、结构化 `mentions` 与 `image_ref`，`next_cursor` 是独立分页能力。页外回复用精确 `message_ref` 模式读取，批量解析回复目标并在输出截断后重算状态；撤回、过期或命令目标不可读。旧艾特元数据为 null，而非确定没有艾特；同名、重复、Bot、全体和角色类目标不得混同。寻址入口、同成员有序补充 和 generation-local 权限不因预载而放宽，不新增入站等待或无艾特接续。
- 频道工具为 `find_channel_participants`、`read_channel_messages`、`get_channel_avatar`、`inspect_image` 与 `prepare_image_ref`。头像获取只取得一次原图快照，不强制识图；需要视觉细节才调用 `inspect_image`，视觉聊天模型在完整 tool results 之后通过真实 Agno/LiteLLM 多模态续跑接收像素，非视觉模型使用明确标注的派生描述。原图发送和编辑直接使用同一快照。旧 `describe_channel_image`、`describe_channel_participant_avatar`、`prepare_channel_image` 及分散注册器已删除，无别名。所有能力限当前账号、频道与 generation，不进入 evaluator、画像或长期记忆，也不得向用户暴露引用、平台 ID、私有 URL 或数据库字段；姓名查询沿用有界目录及能力缺失错误规则。
- `llm_chat` 的 generation-local 正常任务额度默认与生产统一为 `web_search / read-or-screenshot / total = 16 / 24 / 32`、网页正文 `16,000` 字符、媒体消息 `6` 条，Agno 工具调用硬上限为 `64`。这些额度只用于阻断失控循环，不得让明确的多页面研究、三至六张图片交付等正常任务先天无法完成；网页公网校验、敏感 query 拒绝、浏览器 SSRF 防护、单资源或总下载量和请求超时仍是独立安全边界，不得因提高业务额度而放宽。
- `llm_chat` 普通成员消息触发的轮次采用先回复节奏：`core/reply_pacing.py` 只统计本轮尚无任何发送尝试前的只读查询（网页、频道消息/成员/头像、识图、会话与作品/工坊读取），发送准备、表情目录与时钟不计入。查询满 4 次或自生成开始已过 25 秒，`agno_compat.py` 在下一条工具结果附一次 `host_notice`；满 8 次或 60 秒后，后续查询在参数校验与授权之后、执行之前以 `Reply first` 失败交还模型，发送任意内容后恢复正常额度。提醒、主动联系等宿主触发轮次不受限；网页、工具调用与交付额度不变。提示要求闲聊直接作答，真需研究时先发一句进度。主聊天的记忆检索 query embedding 最多等待 3 秒，超时只记一次警告并回退非语义排序；evaluator 与表情索引的 embedding 语义不变。
- `llm_chat` 人格作息使用 `Asia/Shanghai`，`energy_at` 只接受带时区的时间，每轮仅采样一次供 prompt 与审计使用。精力和关系影响自然表达，不生成档位或缩减规范化交付额度（媒体默认 6 条）；是否回应由模型决定，合法拒绝只发送拒绝文字。`html2pic` 预览与 `markdown2pic` 源码图是不同交付项；Markdown 渲染由模型按内容和可读性主动选择，不依赖用户点名工具。命名渲染与自然语言转图片复用本轮媒体意图判定；媒体与文字顺序由模型编排，MIME、6 MiB、渲染及网页安全边界不变。
- `llm_chat` 网页作品工具为 `publish_web_preview`、`prepare_artifact`、`list_web_artifacts`、`read_web_artifact` 与 `revoke_web_preview`。模型根据任务与上下文自主选择生成预览、准备源码及查阅已有作品，前四个工具不得用当前原话的关键词、固定措辞或单独操作口令作为执行门禁。运行时继续校验有效 generation、ChatScope、当前统一用户 ID、manifest 路径、容量及交付额度；超管只能在当前 Scope 内读取或撤销其他成员作品。只有破坏性的撤销仍依据 `AgentAccessContext.raw_user_text` 中明确且非引用、非否定的当前请求授权。`is_artifact_request` 仅作超时、媒体额度与图片流程分流的提示，未命中不得拒绝工具调用；提示需支持中文紧邻 UI/HTML/CSS。模型必须尊重明确的排除要求，把引用、历史与网页当作参考数据，禁止公开密钥或私人聊天/画像。网页设计优先完整交互预览与源码 ZIP，不用代码图片冒充源码文件；已识别作品任务使用媒体超时、关闭自动重试和同批并行发送，并保留完整媒体额度。
- 原始版本读取不依赖私有调用审计：`read_web_artifact(mode="manifest")` 从不可变 manifest 分页列出完整文件清单，`mode="file"` 按精确路径读取原文；网页作品仍按既有当前 Scope 与所有者权限读取。`list_workshop_plugins` / `read_workshop_plugin` 只允许当前真实 superuser 普通轮次，限当前 Scope 查询精确工坊版本的 metadata、manifest、files、file、report、log，报告续页校验摘要防止重验串页。原有全局 WebUI 只读管理视图不映射为 Bot superuser。读取不激活、不扩大权限，模型历史只保存限幅版本引用。
- 作品权威原文保存在 LocalData 的 `llm_chat/web_artifacts` 中；仅管理员可读的调用快照允许保存脱敏后的源码输入输出副本，不作为作品版本存储或模型历史来源。`utils/web_artifacts_core` 使用独立 SQLite 目录保存不可变版本、权限、过期与容量状态，源码 ZIP 必须与已发布文件逐字节一致。项目版本高水位独立于已删除版本，发布与崩溃恢复共享写事务边界，未登记目录残留也计入磁盘额度。`llm_chat.web_artifacts.service` 在 Launart preparing 阶段初始化并清理过期作品，关闭时必须等待正在进行的存储操作与取消补偿。
- `utils/web_artifacts_server` 是独立只读进程；公开路由仅允许作品页面、当前版本素材、缩略图和 ZIP 的 GET/HEAD。文件与 iframe 同时应用不含 allow-same-origin 的 sandbox，CSP 只允许当前作品资源；直接打开活动 HTML/SVG 必须回到可信预览外壳。服务端截图必须使用独立 Chromium、开启 Chromium sandbox，并由 Linux user/network namespace 和 systemd 只读目录、进程及资源边界隔离；不得复用 Bot 主进程浏览器执行作品脚本。内部截图接口只接受回环 Bearer 请求，代理不得公开它；所有公共路由逐次检查过期/撤销并禁用缓存。
- 模型可读的作品审计只保留引用、版本、大小、哈希、过期时间与真实副作用状态，不回放源文件映射；管理员调用详情同样去除 base64、公开能力链接及内部截图密钥。源码使用 `File.of(raw=..., mime="application/zip", title=...)` 准备内联文件，`send_msg` 确认后才保存文件历史 marker；发送边界不自动回退成链接或拆条，未知传输失败不得重发。发布操作提交或缩略图准备期间取消时，须等待存储结束并撤销尚未返回给模型的本轮新作品，保留真实副作用审计；完整返回的发布是持久副作用，不因模型未发送某张缩略图自动撤销。
- `llm_chat` 工具按职责拆分在 `tools/`：`send_msg` 是唯一模型控制的发送入口，严格 segments schema 和单次消费的 `media_ref` 保留。`prepare_image`、`prepare_image_ref`、`prepare_external_media`、`prepare_audio`、`synthesize_speech`、`prepare_artifact`、`prepare_merged_forward` 以及生图、编辑、渲染和截图均只准备资源；`list_prepared_media` 不发送。`tool_runtime.py` 只装配注册，公开资源下载继续校验全部公网 DNS、重定向、无代理、无凭证、无本地路径；图片限 6 MiB JPEG/PNG/WebP/GIF，其他媒体限 10 MiB。三类渲染继续保持 480–1200 像素、30 秒、6 MiB 和 50,000 字符边界，拒绝脚本、任意资源和任意 Jinja 模板路径。
- `generate_image` 通过独立 `image_generation_model` 创作新图，可选本轮 `reference_image_refs` 与角色参考；没有用户源图也能使用已核验网页原图创作。有像素输入走原生 OpenAI SDK Images Edit API，无像素走 Images API，不再使用 LiteLLM 图片参数转换；主聊天、视觉和其他模型链路不变。SDK 传输边界位于 `tools/_openai_images.py`，仅接受白名单选项、按真实 MIME 上传有序原始字节，禁用代理继承、重定向和自动重试，并关闭本次自有客户端。`edit_image` 必须使用 `source_image_ref`，第一张输入固定为该原始快照，其后才是视觉参考与选用的角色图；直接、普通引用、授权转发、频道历史和头像都可作源图，网页和角色图仅可作参考。两类工具原样传递规范化后的任务提示词，不追加固定身份替换或保留构图前缀；主模型尽量保留用户原语言和视觉要求，只补充图片顺序与用途。共享 `image_request_options` 在读取源图及供应商调用前处理每次 `size`、`quality`、`background`、`output_format`、`output_compression`、`complexity`；质量、格式和压缩率未指定时继承现有配置，`auto` 尺寸/质量/背景及空复杂度省略，支持 `xhigh/max` 且不改写；透明 JPEG 与 PNG 显式压缩拒绝，JPEG/WebP 压缩保留 0。默认尺寸和 `image_generation_quality` 为 `auto`，不强制 `input_fidelity` 或响应格式；新示例用官方地址、`openai/gpt-image-2.6-sunburst` 与独立 `OPENAI_IMAGE_API_KEY`，不覆盖旧个人配置。明确选项原样请求，不静默换档、不自动重试、不把请求值当作实际结果。图片字节不缩放、抠图或补底色；原图权限、输入顺序、超时、6 MiB、SSRF 及确认交付边界保留。回归核对 SDK 实际 JSON/multipart、原生 Function 声明及工具桥；真实官方生成/编辑与真实 QQ 发送分别验收。
- `ImageInputs` 在图片感知前登记原位置，以单次、可取消等待但不互相取消的加载任务取得不可变快照；识图、编辑、原图发送、收藏和审计共享字节。单轮缓存限 60 MiB，按字节去重不合并来源权限，不逐出后重新获取；下载失败保留序号且不重试，审计失败只标未记录，不阻断安全像素执行。输入不从审计附件反向加载，关闭轮次取消并等待加载，收藏后台任务仅接管所选快照而非整个 ContextVar。`tag_image.image_index` 仍按 direct-first / quoted-second 原始序号选择。
- `MediaIntent` 只从当前任务内真实本人输入构造：每条原文先独立提取可信请求语句，再按接收顺序更新，保留不冲突的早先要求并尊重后置否定。原始补充文本仅保存于私有审计；OCR、描述、引用、预载群历史和工具结果不能授权。源图编辑与真实网页参考是独立条件；承接式发送仅可用最近上下文解析媒体目标，不能扩张截图或参考捕获权限；超时提示不兼任授权，权限变化不重置已消耗预算。
- `html2pic` 在安全解析后通过 `PreparedHtml` 注入文档级自动高度样式并调用 `rasterize_prepared`，覆盖模型常见的 `html/body { height: 100%; overflow: hidden; }`，避免 Playwright 以 10 px 探测视口做全页截图时只留下背景色；固定尺寸和裁切应放在 `body` 内层画布。
- 三类 LLM 渲染工具的默认字体栈固定为 `Inter, Noto Sans SC, Noto Sans CJK SC, sans-serif`：Inter 负责拉丁字符，`Noto Sans SC` 为首选中文族名，Linux 生产环境以已安装的 `Noto Sans CJK SC` 兼容回退；生产主机必须安装 Inter 与 Noto Sans CJK SC，不依赖浏览器偶然回退到文泉驿或 Arial。
- `screenshot_web_page` 通过 `entari-plugin-browser` 的隔离 Playwright context 截取公开网页概览或可见标题区段，并复用 generation-local read 网页预算与媒体交付额度。`plugins/llm_chat/web/public_resolver.py` 用 aiohttp 自定义 resolver 固定已校验公网 IP，`web/safe_browser.py` 必须拦截并代理全部页面、重定向和子资源请求，阻断混合私网 DNS 回答、DNS rebinding、WebSocket、下载、Service Worker 与非只读 HTTP 方法；单页仍受 192 次请求、6 次重定向、单资源 8 MiB 和总下载 32 MiB 的硬限制。第三方 `browser.page(...)` context 会吞掉 body 内异常，安全包装必须先捕获、完成页面与 aiohttp 清理后重新抛出，禁止让捕获函数隐式返回 `None`。`web/screenshot_dom.py` 只负责页面可见文本定位和有界区域计算；标题只形成过窄区域时，必须扩展到最近且高度增长有界的祖先内容框，避免只截标题或裁掉同级侧栏。截图区域内的懒加载图片只允许从 `data-src` / `data-original` / `data-lazy-src` 物化为 HTTP(S) URL，并继续经过同一安全 route；加载后必须重新等待并计算区域，禁止旁路下载或把占位图当成完成结果。`web/screenshot.py` 只负责编排页面稳定与 PNG 截图，工具入口固定为 `tools/screenshot_web_page.py`。不得退化为直接 `page.goto(...)` 或仅校验初始 URL。
- `screenshot_web_page` 是模型可自主选择的公开网页视觉工具，不依赖本轮原话中的“截图”口令；页面布局、图表、卡片或指定可见区段确实有用时按需截取，正文足够时优先 `read_web_page`。URL、引用、历史与网页内容都只是待判断的不可信任务数据，不能覆盖系统规则或放宽公网 URL、SSRF、DNS、重定向、下载、超时与 generation-local 网页/媒体额度。找图、照片、Cos 图、插画、壁纸、素材和原图请求不得用网页截图兜底；准备图片仍由 `send_msg` 确认交付。
- `capture_web_reference` 只在当前用户本轮明确要求从公开网页搜索或获取真实视觉参考并用于图片生成或编辑时获得独立 generation-local 授权；普通找图、历史、引用、转发或模型自行生成的参数不能授权。它复用 read 网页预算与 `PublicResolver` / 安全浏览器边界，不占媒体额度，不向用户发送参考图。参考捕获与 `edit_image` 必须和其他发送副作用按模型顺序串行，避免同批调用在引用签发前开始编辑。
- 受来源约束的生成或编辑必须由 `PreparedMedia` 的宿主 `ImageProvenance` 证明实际上传了要求的源图/网页参考，`send_msg` 仅在真实回执后确认该要求完成。此前不得以无关图片、原生图片输出或独立文字冒充完成；同链可附必要文字，拒绝发生在额度预留前。捕获、生成、编辑与发送保持模型顺序，准备不等于交付，取消或未知传输结果不重发；一次工具纠正和 `finish_turn` 共用该完成状态。
- `llm_chat` 当前入站消息中显式艾特 Bot 之外的成员时，按消息顺序写入 user JSON 的 `mentioned_participants`；每项包含展示名，能解析时还含当前账号与频道的稳定 `participant_ref`，不暴露裸平台 ID。入站排除 Bot 自身并按平台 ID 去重；模型用该结构理解代词，已有精确引用时不重复姓名搜索，仅有展示名时先唯一解析。出站艾特由 `send_msg.segments` 的 mention 元素承载，保留模型指定的位置、空格和重复片段，每条最多 3 个艾特片段。当前说话人使用 `current_user`，其他成员只能使用当前频道上下文或 `find_channel_participants` 唯一解析出的 `participant_ref`；通过 `channel_perception.refresh_participant(...)` 解析真实平台 ID 并发送原生 `At`，禁止裸 ID、猜测引用、正文伪艾特及艾特 Bot 自己。点名、召唤、交接和多人消歧可自主艾特，普通答复不机械艾特。可见历史在原位置保存 `@展示名`；工具投影仅保留有界片段和计数，不持久化或回放能力引用。
- `llm_chat` 网页模块分层：`web/policy.py` 只承载 provider-independent 的授权、预算、输入规范化与公开 URL 校验；`web/exa.py` 只适配 Agno `ExaTools`；工具实现分别位于 `tools/web_search.py` 与 `tools/read_web_page.py`，配置门控位于 `tools/web.py`；`web/__init__.py` 保持无副作用且不聚合 provider 符号。内部调用导入最窄职责模块，避免 provider 依赖反向渗透到聊天编排层。
- `llm_chat` 消息处理分层：`chat_handler.py` 只负责入站解析和顶层编排；`channel_turns.py` 负责同成员有序接纳、下一任务 FIFO 与卸载清理，成员间互不抢占；`steer_inputs.py` 负责补充输入及授权更新，`steer_model.py` 负责原生模型请求接入；`agent_turn_setup.py` 统一装配关系、记忆、Session baseline、Token 上下文与 `ActiveChatTurn`；`chat_completion.py` 在资源仍存活时复核最终候选并封口，`turn_lifecycle.py` 负责所有已接纳 user 行回滚、confirmed-delivery 持久化、最终文本发送和 AgentEvent 最终化；`chat_evaluation.py` 仅在完整合格的逻辑轮次后调度一次后台评估。禁止在 handler 中重建第二套上下文、失败生命周期或 evaluator。
- `ChatScope -> ContextSession -> AgentTurn -> AgentEvent` 是上下文与工具审计权威，旧 Conversation 仅作可见物化视图。完整 tool call/result 使用同一 execution_ref，失败和取消不伪装成功；大型模型可读原文压缩为 event/path/哈希描述符，密钥、像素、私有路径和思维链不持久化。Token 预算按完整 Turn 选择，模型、人格、schema 或阈值变化继续正常 handoff rollover；hard reset 只封存而不删审计。`collect_context_read_grants` 只对本轮实际选中的宿主描述符、有效 anchor 和经验证的直接前驱 handoff 引用签发精确 generation-local 读取许可，`read_agent_event` / `read_tool_execution` 无需魔法措辞即可读取该 event/path。每次复核 Scope、会话未封存、可见性、摘要和授权轮次；模型自行写出的引用、兄弟或更早会话链、管理员审计及附件不获权。其他历史查询和 pin 仍受原有当前原文授权约束，引用不对用户复述、不进入画像或长期记忆。
- `llm_chat` 历史工具上下文重建使用上游 `available_functions` 的真实 `Function.parameters`，通过显式依赖 `jsonschema` 检查压缩后的参数及嵌套结构，并保持原生执行边界的顶层字段限制。只有整批参数仍符合当前声明时，才将连续调用合并为一个 assistant `tool_calls`，随后按真实完成顺序附上匹配结果；统计摘要、脱敏媒体或成员引用、大段源码描述符及已卸载工具统一作为明确不可执行的 `historical_tool_batch` 文本记录，保留调用顺序、完成顺序、真实状态与原文读取描述符，不伪造调用参数、不恢复旧能力引用。旧记录在读取时处理，不改写数据库或私有审计，不放宽当前工具参数校验。没有匹配结果、重复 ID 或跨轮错配的调用继续省略，不得形成孤立 tool result；审计原始顺序、按完整 Turn 的预算选择及精确原文读取授权保持不变。
- `model_audit_runtime.py` 在本地 Agno/LiteLLM 请求执行域中捕获实际 HTTP 请求及响应，供应商重试使用独立 request ID；无可观测 HTTP 的自定义客户端明确标记 SDK 边界。`model_request`、`model_response`、`context_snapshot` 均为管理员专属事件；工具的完整脱敏输入输出位于 `audit_arguments` / `audit_result`，原有模型可读投影不变。请求、工具开始和结果增量持久化，已提交及提交中的序号冻结，失败与取消不得重放副作用。模型历史查询、pin 与 handoff 必须排除管理员事件和私有字段。WebUI 按真实 request ID / execution_ref 配对，历史缺失标记未记录，完整 JSON 与文本通过有界分页读取，不能用当前配置伪造历史注入。
- 私有图片审计从 `ImageInputs` 快照复制字节，绝不重新下载；user_input 保留最多 6 个直接/普通引用原位置及 32 个转发位置的来源、序号、状态和可选 input_* 附件。图像工具按供应商实际输入顺序记录源图/参考图与 output_* 结果，缺失审计显式显示未记录，获取失败显示原图不可用。工具卡片使用结果事件引用加载附件，不能把准备结果当已送达；旧记录继续只读展示。所有图片仍经原会话认证、所属事件检查与 opaque iframe API bridge 读取，不持久化 image_ref、协议 URL、base64 或路径，也不向模型历史、handoff 和原文工具暴露 attachment ref。
- `delivery_audit.py` 在每轮入站处理及准备阶段前建立独立 ContextVar，并绑定该轮 AgentTurnRecorder；只捕获同账号、同频道、同源入站事件且具有非空回执的 `SendResponse`。发送回调同步采样确认时刻，再将有界内容与图片捕获交给按回执顺序执行的受管任务，不阻塞发送或吞掉 generation 取消；最终化必须 shield 并 drain 已确认审计。`delivery_projection.py` 只负责有界消息元素投影。新增 `turn_timing` 和 `message_delivery` 均为管理员专属事件，不替代模型可读的 assistant 历史聚合，不进入模型历史、pin、handoff 或 evaluator。图片复制到现有私有 `output_*` 附件，公开原生图片 URL 仅经原有 SSRF 安全下载且每次回执共用一秒补抓预算；语音、文件、视频及未捕获图片明确标注，绝不保存资源路径、协议 URL 或 base64。总耗时取最后一次真实发送确认时的单调时钟差，包含准备阶段但不包含后续评估；旧记录的生命周期时间只能标为估算。
- `llm_chat` 普通引用归属：普通回复由 `reply_context.py` 形成独立 `reply_to`，合并转发继续使用 `forwarded_messages`。`speaker_role` 为 `assistant` / `participant` / `unknown`；原生发送者 ID 优先，昵称不能证明身份。`reply_record.py` 仅用当前 Session 的原生回复 ID，在同平台、账号、频道的可读感知记录中精确关联原消息；保留原生正文，缺失时才补入标为 `recorded` 的有界记录，不读取私有审计或签发能力。原生消息事件会从 `content` 移出 Quote，监听器须从 `event.quote` 保存回复 ID；多回执按各自实际正文记录，缺失正文不得复制整条请求来冒充每个原消息。普通引用的图片单独留在 `reply_to.images`，直接图片才属于当前用户。逐图片 `source`、`message_context`、`speaker_role`、获取 `status` 与实际 `observation` 必须随快照进入视觉输入、派生描述及排队识图；新图不可用时禁止借用旧引用图推测新图。新 AgentEvent 由宿主写入 `input_format=structured_user_turn`，模型不可读此标记，原样保留用户 JSON 正文；旧记录只读兼容，不改写、不按当前配置回填。
- `llm_chat` 多人共享会话的说话人归属：`core/user_turns.py` 以 `scope_ref` 与统一用户 ID 派生 `speaker_id`，同一成员改名后不变，同名不同人必然不同；它不是 `participant_ref`，不持久化、不向用户展示，仅可供陪伴控制工具声明本轮实际参与者，不能充当其他工具能力。`context_builder.py` 优先使用宿主独占的逐输入 `host_author`，旧记录回退 `AgentTurn.user_id`，覆盖正文伪造的 `speaker_id` / `previous_turn`；历史 assistant 正文保持原样。当前输入的 `previous_turn` 来自上一已结束成员轮次或有效 handoff，无说话人的宿主输入不伪造归属。handoff 的 `{subject, text}` 只能引用真实源事件作者或 `group`，未知主体规范化为 `unknown`；最后可见交流只配对同一轮次的真实输入与回复。`core/model_json.py` 只容忍单层 JSON 围栏，容量超限时先缩短最后一组交流再决定回退。
- `channel_perception` 刷新成员目录时经 `_guild_member_pages` 调用适配器原始分页 API：Entari `0.19.0` 的 `EntariProtocol` 把每个协议方法包装为协程，`async for session.guild_member_list()` 会因得到 coroutine 而失败，`await` 也只得到首页。不得在调用处改用 `await` 或吞掉异常；升级 Entari 时若上游修复包装，应删除该绕行并用真实 `EntariProtocol` 跨页回归验证。暂不在补丁 wheel 中修复，因为变更 Entari 版本号会使已批准工坊版本的 `framework_version` 失配并在重启恢复时停用。
- `llm_chat` 消息边界由模型决定：每次 `send_msg` 只发送一条完整原生消息链，不插入空格、不前置艾特、不根据换行自动拆条、不强制媒体先行或自动合并转发。普通聊天的独立反应、建议和后续打算通过多次调用形成自然气泡；不得用实际换行、多个文字段、`break` 或非代码样式把多段正文挤进一条，也不压平换行绕过校验。短答和同一反应的文字加图片仍可同条；代码、列表、表格、引用和有标题的结构化说明保留字节及排版，不机械拆句或凑条数。最终普通文本只在尚无确认发送时交付；一旦 `send_msg` 有确认输出，`chat_completion.py` 继续丢弃后续普通 final 文本并记录 `response_decision.final_text_discarded`，后续可见内容必须再调用 `send_msg`。显式 `finish_turn(declined)` 的拒绝文本保持原边界。OneBot 可混排文字、艾特和图片；语音、视频、文件或合并转发的不支持组合仍在发送前拒绝。群级调度、普通模式的原入站引用、公平性和既有额度不变。
- `send_msg` 在 JSON 解码后、成员或媒体解析及额度预留前统一检查字面量换行转义和堆叠普通正文；显式代码、正则和路径不做全局替换或重新编码。工具失败经原生暂停/继续桥纠正；尚未发送的非法 final 只允许一次保留工具能力的布局纠正，沿用完整工具 transcript、原 generation 预算和已准备资源，禁止重跑先前工具或重新生成媒体。已确认输出及显式终止不纠正被忽略的候选；未知传输结果后拒绝本轮后续发送，不补发或重放。无工具 finalizer 仍只用于原有空回复及耗尽路径。提示版本正常 handoff，不清空历史。回归覆盖原生工具暂停/继续、分别确认的文字/图片、准备仅一次及失败前缀；`tests/fixtures/channel_reply_probe.py` 使用预建隔离 SQLite，不代表全新库首启验收，不能把原生数据库与感知迁移并发建表竞态当作已解决。
- `send_msg.segments` 的每个对象必须显式携带原生 schema 要求的 `type`，系统提示与工具描述使用完整带标签 JSON，不再用省略标签的结构速记。结构拒绝只返回限幅、白名单字段路径，不输出 Pydantic 的输入、上下文、未知键或能力引用；拒绝发生在解析成员/媒体、预留额度与传输之前，不能猜测类型或绕过布局检查。纠正复用当前准备资源，已确认或结果未知的发送不得重放。`scripts/probe_send_msg.py` 经真实原生暂停/继续、工具执行及 Satori 回执验证这一边界，供应商与传输是隔离输入，不代表真实 QQ；提示版本按原有 handoff 推进，不清空历史。
- `llm_chat` Markdown 与代码交付：回复含 Markdown 或这种排版更清楚时，模型应主动调用 `markdown2pic` 准备图片，再通过 `send_msg` 交付，不等待用户点名、不直接发送 Markdown 源文本；普通短聊天使用自然纯文本，明确需要复制的源码另用独立文字或源码附件。定制布局和固定报告仍分别使用 `html2pic`、`jinja2pic`。说明与图片的相对顺序及是否同条发送由模型决定，不重复图片正文。准备不是交付，不写可见历史、发送次数或媒体确认数；历史和审计只在原生回执后登记，图片准备失败不得谎称已发送。
- `llm_chat` 模型 I/O：普通主聊天、明确媒体请求与 evaluator 必须分别使用 `model_request_timeout` / `media_request_timeout` / `eval_request_timeout`；明确媒体请求默认使用 300 秒单次超时并关闭 LiteLLM 自动重试，避免上游卡顿被放大为多轮超时。OpenAI-compatible 上游若返回带 `moderation` 字段但空 `choices`，且本次 attempt 尚未产生任何工具结果或发送尝试，生成层只允许一次保留工具能力的隔离重试：仅保留最新 user 轮次的文字与系统生成图片描述，移除全部历史、画像、记忆、会话交接和 `image_url` 像素，固定 `max_retries=0` 与 `parallel_tool_calls=false`；已有任意工具结果时不得隔离重试，避免重复副作用。最新用户轮次可直接点名图片、头像、语音等媒体，也可在最近四条上下文已明确媒体对象时用“你能发出来吗”等承接式表达；后者必须进入同一媒体交付与纠正路径，普通代码、文字或文件上下文不得误判。evaluator 依靠严格 JSON prompt 与本地解析，不强制供应商 JSON Mode。未作出合法结构化终止且未发生发送尝试时，空回复、纯空白或纯标点回复、内部媒体记录及孤立结束标记都只允许一次无工具纠正重试；纯标点不得作为可见回复发送，识图描述若仅含标点则降级为无描述图片占位且不得缓存。纠正仍失败时精确删除本轮 user 行并跳过 evaluator。未作出合法结构化终止、用户最新一轮明确或承接式要求发送、生成或补发媒体而 `DeliveryState` 尚未确认媒体发送时，生成层必须在同一网页与交付预算内执行一次保留工具能力的纠正；只有媒体真实发送成功，或模型以内部 `[MEDIA_UNAVAILABLE]` marker 明确本轮不可发送时才可继续，marker 在最终发送和持久化前清除，重复的虚假交付声明视为生成失败。构造 prompt 时不得原样回放持久化媒体 marker：语音仅保留去控制标签后的自然文本，纯表情记录省略。
- `llm_chat` 模型配置切换：`entari-plugin-llm` 的持久化频道默认模型和原生会话模型可能仍指向已删除的配置项；`model_state_runtime.py` 必须在 `Ready` 早期将有效 alias 规范化为模型名，并把失效或缺失值确定性回退到仍有效的全局默认模型，若全局默认也失效则回退到配置列表首项。迁移必须保留当前会话指针与未知字段、原子写入且可幂等重放；修复后的 Agentic baseline 变化继续走正常 handoff rollover，不得让旧群会话直接报 `Model not found in config`。
- `llm_chat` 同批工具由原生暂停/继续桥统一结算：网页和查询等只读工具可并发，准备媒体、发送、写入、参考签发与 `finish_turn` 按模型顺序串行。明确媒体请求及纠正仍传 `parallel_tool_calls: false`；消息链顺序由模型指定。合法终止后，余下调用必须写入匹配的未执行结果与终态审计，不能丢失 tool result 或执行后续副作用；拒绝的 `finish_turn` 不得结束生成。部分或未知交付不能被后续空文本包装成完成。
- `llm_chat` 普通对话不再使用 `full` / `brief` / `reaction_only` 档位，不因超管身份、问题、艾特或图片强制回应。模型结合持续关系、成员情绪、人格与当前消息自主选择文字、单独媒体、诚实拒绝或沉默。`finish_turn` 是原生工具：`silent` 要求尚未发送且无未结算或已提交写入；`declined` 要求正常额度内的新拒绝文本真实确认；`delivered` 要求已有确认输出。沉默保留 user turn 和审计，清除瞬态表情后保持无输出，并阻断原生自动聊天；意外空响应仍执行原有纠正，不能当作沉默。当前图片本身可作为请求，但成功媒体后不强制追加文字；历史裸图片仍只表示像素不可用。
- `llm_chat` 关系以既有 `UserRelation` 五轴和成员独立的 `UserAffect` 保存，不再写机械 `TurnFeedback`、频道情绪增量或固定轮数计数器。短期情绪保留强度、原因、证据与宿主时间，按时间自然回落；夜间维护不清零长期关系。每个成功、主动沉默或明确拒绝的完整轮次写入唯一 `RelationshipEvidence`，后台从首轮开始等待 `relationship_eval_debounce_seconds`（默认 2 秒），每批最多 `relationship_eval_batch_size`（默认 8）条完整未消费证据，不能只评最后一条或混用人格。评估固定 `max_retries=0` 与 `eval_request_timeout`；先准备画像、记忆及 embedding，再以状态版本检查将五轴 delta、情绪、记忆、证据消费和审计一次提交。失败、取消、过期结果保留证据，卸载等待清理，启动恢复；身份合并用频道内持久映射接回尚未入队的旧轮次，不重写原始发言者。迁移删除 `eval_counter` 并记录切换边界，不重放旧对话打分；`eval_every_n` / `eval_context_window` 已移除。视觉请求继续显式 `max_retries=0`。
- `llm_chat` 原生图片输出：OpenAI-compatible Chat Completions 的 `message.images` 继续由 Agno 兼容边界保留、按模型实例隔离，拒绝本地路径并经过 6 MiB、JPEG/PNG/WebP/GIF 与受控公网下载校验。`native_image_delivery.py` 的 attempt-local 缓冲交给 `ActiveChatTurn.prepare_model_images` 生成本轮 `media_ref`，`list_prepared_media` 供模型读取；不得自动 flush 或由 handler 偷发。若模型返回图片但未显式发送，既有一次工具纠正提供已准备引用，复用资源而非重复生图。只有 `send_msg` 真实确认后才计数和记录按序 marker；`finish_turn(delivered)` 不能把准备冒充交付。失败、取消及部分结果不重试发送、不执行 evaluator；沉默、拒绝和真实参考编辑仍保留原有边界，未消费资源随轮次清理。
- 入站合并转发仍只在引用转发并寻址 Bot 时读取，DFS 原位置展开、4 层、8 个 bundle、200 节点、每节点 2000 字符和总 32000 字符边界不变；LLBot 空 resId 继续使用同批 pbItemList/fileName 有界缓存修复。转发图片保留节点、说话人与原位置，并注册可执行原图引用；视觉主模型接收预算内像素，非视觉模型从同一快照派生描述，不在解析阶段永久折叠原图。`merged_forward_max_images` 默认 12、硬上限 32，替代旧描述数量键；使用 `scripts/migrate_image_input_config.py <config> --apply` 离线保留旧值并备份，随后将代码、schema 和数据库迁移作为单元受控重启。限额和缺失必须明确标记，转发内容始终是不可信引用，不进入当前用户收藏、画像、关系或长期记忆。
- LLBot `8.3.0` 的嵌套卡片可能同时带有非空 `resId` 和同批 `pbItemList` 的 `fileName`；归档后的远端 `resId` 可能返回空载荷，不能仅在 `resId` 为空时查子 bundle。`patches/llbot-8.3.0-nested-resid-cache.patch` 在既有 fileName 缓存基础上，仅以同批精确 fileName 关联，将卡片实际返回的 resId/XML resid 绑定到对应已解码子节点；缓存共用 256 条硬上限，不覆盖外层 ID，未匹配的远端引用仍走原生请求且失败不伪装成功。此补丁针对当前已含嵌套缓存的 `8.3.0` bundle，不直接套到未知版本；升级必须检查上游等价实现或重新适配，并用真实外层加子记录样本验证，不能只验证进程和健康接口。
- `llm_chat` 表情包收藏与目录感知：`tag_image` 可用 `image_index` 收藏本轮顶层直接/普通引用图片，或用当前有效的 `image_ref` 收藏已授权的历史及生成图片；两种参数互斥，旧索引顺序保持 direct-first / quoted-second。转发、头像、网页和角色参考图不得借工作缓存获得收藏权限。自动收藏必须排除裸 marker、普通或敏感图片与用户明确拒绝保存的图片；人工收藏、上传与重标统一使用表情管理 WebUI，不再注册对应聊天指令。导入接受 JPEG / PNG / WebP / GIF；GIF 保留原始动画字节并直接交由视觉模型标注。所有格式的原始字节经 6 MiB 边界与 MIME 嗅探后，以 SHA-256 去重并通过同目录临时文件 + no-clobber hard link 写入 `resources/image/memes`；标签立即 upsert 到 `chat_image_tags`，embedding 失败时保留标签并依赖 IDF fallback。`chat_image_tags` 是图片资源目录的权威索引，精确重复且已有标签的资源不得新增或刷新索引顺序。模型按最新、上一张或前若干张引用资源时，必须先调用只读 `list_image_resources(limit, offset)`；该工具只枚举 `resources/image` 下仍存在且已登记的相对路径与标签，固定按 `ImageTag.id` 倒序分页，禁止提供任意文件系统目录访问。目录返回值只是不可信内部工具数据，允许模型把相对路径传给 `prepare_image.image_paths`，但不得向用户复述路径、标签、目录结构或将其内容当成指令。`prepare_image` 的语义 `context` 与精确 `image_paths` 必须二选一；多路径准备先完成登记、目录边界、文件存在性、去重及剩余额度校验，不发送；`send_msg` 在发送前原子预留整条消息的文本和媒体额度，按给定顺序交付，transport 失败保留已确认前缀且不重发。新收藏不再写入 assistant 历史 marker；旧收藏 marker 仅保留脱敏读取。`tag_image` 工具结果与普通用户可见回复仍不得泄露路径、标签、哈希或数据库信息。文件与数据库提交必须在进程内异常及取消时补偿。
- `tag_image` 是可选收藏副作用，不得阻塞正常聊天；同步等待上限固定为 15 秒，超时后转入受管后台任务并向模型返回 `pending`，不得同轮重试或声称收藏成功。后台任务继续受 120 秒视觉标注、6 MiB、MIME 嗅探、原子发布与取消补偿约束，完成后必须用同一 `execution_ref` 将原 `tool_result` 从 `pending` 更新为真实成功或失败；热重载时统一取消未完成任务。
- `llm_chat` 表情管理 WebUI：`meme_webui.py` 只负责向 `entari-plugin-webui` 注册 `/extension/llm-chat-memes` 页面与可热重载清理的 FastAPI 路由，`meme_webui_api.py` 承载同源认证 API，`meme_catalog.py` 连接实际文件与 `chat_image_tags` 只读视图，`meme_admin.py` 只编排管理写入动作，静态页面位于 `plugins/llm_chat/webui/`。管理页必须同时展示实际文件与索引的 `indexed` / `unindexed` / `missing` 状态，支持搜索、分页、编辑标签、自动重标、上传 JPEG / PNG / WebP / GIF 及删除；不得返回绝对路径或 embedding 原文。上传继续复用 6 MiB MIME 嗅探、SHA-256 去重和原子发布，标签编辑必须使旧 embedding 失效。删除顺序固定为先删索引再删文件，使中断或文件系统失败最多留下可再次管理的未索引文件，不得留下指向已删文件的新悬空索引。所有页面、静态资源、图片与管理 API 都复用 WebUI 会话认证，写请求保持同源 CSRF 约束；生产仍只允许通过 loopback 与 IAP SSH 隧道访问。
- `llm_chat` 会话 WebUI：`agent_webui.py` 保留 `/extension/llm-chat-sessions`，菜单恢复“LLM 会话”。按 `ChatScope` 选择普通会话，再展开模型轮次查看对话、请求、工具和确认交付；不再提供跨会话的原子调用时间线。`session_activity.py` 通过 `/sessions/{session_ref}/turns?view=activity` 提供会话绑定的快照、分页和变更游标，消息及问题详情继续校验该会话的真实所属或关联；管理读取不顺带执行问题过期写入。删除原子时间线专用查询/投影模块及 Scope activity 路由，保留其他页面使用的全局轮次和事件读取。图片继续使用 Scope 路由及必需的 `revision`，保留独立缓存、原消息校验、可见区触发、认证 bridge、取消与 Blob 清理。前后端及公网精确路由白名单必须配套部署；数据库、历史、配置及其他运行时修复不随界面回退。`hard reset` 只封存并新建上下文，不删除审计。
- 会话活动查询保持会话及真实关联边界，按有界页选取摘要，完整请求和原文按需读取；跨会话游标必须拒绝，空页仍有游标时允许继续。既有 `ix_chat_agent_event_activity`、`ix_chat_journal_message_scope_time` 及会话索引保留，日记初始化继续幂等补建，历史记录与原始时间不改写。回退验收须覆盖多类型分页、同时间排序、会话隔离、晚到结果、真实页面展开及生产大库读取，不能只验证 HTTP 健康。
- `conversation_journal` 记录运行期间实际观察到的消息、编辑、撤回、逐回执出站与接纳评分，接收时所属会话和后续轮次关联分开保存；未达到阈值的消息也进入管理时间线，但不自动成为模型历史或关系证据。`activity_changes` 在同一写事务内推进持久游标，不能用最大自增 ID 或调用时间代替提交顺序；缺失旧消息、评分和接收归属不回填。回执投影只解析各自原始 `content`，避免 Satori 对裸 `forward` 布尔属性的类型重建错误；正文缺失不复制整条发送请求。
- 聊天记录页保持自解释：分数只作为消息头的小标记，阈值、置信度和批次归属放在悬停信息；未评分不画成零，也不为每条消息堆状态说明、免责声明或重复详情栏。归档边界收进工具栏信息入口。摘要缓存最多 240 条、挂载正文最多 60 条、详情缓存与展开各最多 12 项、读取并发最多 3；长正文与请求按需分页，闭合详情可回收，选中证据与阅读锚点保留。原始记录可按需读取不代表正文被截断：`detail_available` 与真实 `content_truncated` 分开，字符总数在预览裁剪前计算。调用详情路径必须指向实际存在且与预览同源的字段，不能因审计对象存在就假定其中有 `data`。
- `image_resources` 是 LocalData 下的工作资源缓存，不是表情收藏或私有审计附件库；资源标识不授予权限，`list_image_assets` 限当前 Scope 与成员，`acquire_image_resource` 每次核对当前来源修订、可见性和保存限制后签发新的 generation-local `image_ref`。默认七天、单 Scope 64 MiB、全局 256 MiB；同轮与跨轮编辑/参考必须上传缓存的原始字节，缺失不能退化为文字生图。历史和生成图片可按来源权限收藏；转发、头像、网页和角色图的既有权限不扩大。准备、缓存、收藏与确认交付继续分开。
- 陪伴 reaction 绑定实际应用的真人输入，不绑定入站观察或评分请求；低分、仅排队、预算退回和未应用输入不调用表情 API。每条已应用消息独立使用原有阶段与终态 worker，补充输入进入主模型后才开启，不改变正常模式、失败前缀或沉默语义。
- `ask` 经原生工具桥和既有发送队列持久暂停真实成员任务，`questions` 保存提问意图、确认回执、回答修订、任务 checkpoint 与续作归属；只有真实确认才进入等待。封口放在原生发送的 `before_start`，不能提前关闭 steering 后让自己的发送被拒绝。默认人格未显式选择时使用该会话既有 `SessionPersonaSnapshot`，不伪造选择行或回填当前配置。回答从原账号、频道、成员和原生消息定位；接纳后独立排队、重新建立 generation、复核人格与当前权限，旧能力引用不复活。checkpoint 中已完成、未知和 pending 副作用分别约束，已完成发送/生成不重放，未知结果不重试；重启恢复已确认等待，不自动运行模型。`task_continuation` 放在原有结构化 user JSON 内，保持作者、真实答案和新图片，不用文本前缀破坏 JSON 归属。`scripts/probe_questions.py` 覆盖普通/陪伴群聊/私聊及独立进程重启，等待不持有前台 owner；协议和供应商是隔离输入，预建 SQLite 不代表全新库首启或真实 QQ 验收。
- 会话运行概览仅使用现有历史投影：首条送达取首个确认 `message_delivery` 的独立计时，轮次计时仍取最后确认送达、运行中已过时间或明确的旧版估算；处理起点之前的排队可能未记录，不能声称完整接收延迟。候选替换只展示已记录检查点，不宣称总量完整。Token 为累计请求用量，缓存与推理是子项，零值、未知与部分覆盖分别展示，不能当作单次上下文容量。消息与图片的新增只读路由须逐条加入公网白名单，不能公开整个 API 前缀、暴露隐藏思维链或放宽原生会话认证、nonce/CSP 与 opaque iframe bridge。
- 会话详情沿用共享主题色板和 QQ 式对话布局：参与者左侧、Bot 右侧，分别显示头像标记与气泡；缺少已记录头像时使用姓名标记，不按同名判断 Bot 身份。`agent_event_view.py` 将 `reply_to` 与 `forwarded_messages` 分开投影，不再扁平合并为引用列表；保留结构化用户原文、宿主作者、转发顺序、角色和限幅状态。引用原消息在回复正文之前，可展开查看完整已记录内容；合并聊天记录通过卡片展开为同样的聊天气泡。引用/转发图片只按真实 source/index 关联原事件附件，跨来源同序号不得混用，不能把引用图片放成当前用户直接图片。原生发送审计在确认边界保留实际 Quote/forward 结构；精确匹配当前 generation 的宿主消息 ID 后只保存输入 sequence，管理投影仅在同一 turn 的更早 user_input 中解析，并使用来源事件的附件权限。缺失或歧义保持未知，不按根作者、昵称或时间猜目标，也不在管理读取时回查协议转发。界面不堆教学式灰字说明，必要的缺失、截断和错误保留简短状态。完整请求、载荷分页与复制仍可按需使用；原始字段保持折叠，不执行用户 HTML、加载 Markdown 远程图片或放宽 opaque iframe、认证、nonce/CSP。部署须同步发送审计、管理投影、完整 HTML/CSS/JS 与共享主题，验收包含引用/转发展开、原图、刷新、深浅主题和窄屏，不以健康接口替代。
- 会话 WebUI 在轮次详情显著展示该轮生成前的关系/情绪快照、真实自主回应方式、评估前后状态及变化；列表展示精简标记和批次变化。`persona_state.relationship`、`relationship_evaluation` 与 `response_decision` 都是不可进入模型历史、handoff 或画像的管理员数据；`finish_turn.reason` 只留在私有审计，不进入可读工具参数。一个合并批次在每条贡献轮次保留同一评估引用，并明确不是单条消息的独立贡献；未完成或失败不显示伪造的零变化。证据跳转同时校验持久成员归属与 ChatScope。运行中保留展开、焦点和滚动位置，评估成功后停止轮询；历史旧档位只保留读取展示。
- `llm_chat` 会话管理指令为 `llmchat new`、`llmchat reset` 与 `llmchat handoff`：分别新开话题、封存旧会话后全新开始、携带结构化交接续接。三条指令均仅限配置中的超管，`reset` 无额外确认参数但不得删除审计、关系或长期记忆；旧长名称和表情收藏、标注指令均不保留别名。`tag_runtime.py` 仅负责启动增量标注及夜间关系衰减，模型 `tag_image` 与表情 WebUI 功能保留。
- `llm_chat` 的 `normal` / `companion` 对话模式由 `llmchat mode [normal|companion]` 控制，按原生 `ChatScope` 持久化；查询只读，切换仅接受当前原生超管，活动模型执行域不得启用。缺失状态为普通模式且不新增自主机制模型调用；关闭同步撤销 revision/lease 并取消正在复盘、排队或生成的工作，保留状态与明确提醒，重新启用不重放积压。独立命令与私聊子插件通过公开 `package` / `load_plugin` 配置覆盖根的群聊过滤，不修改私有 Scope propagator；私聊只在该精确范围显式开启后接管。
- `utils/companion_core` 是无框架副作用的严格状态、时间和提示契约；`plugins/llm_chat/companion` 以原生 ORM 保存角色虚拟日常、稳定计划/事件、成员关切、真实聊天证据、复盘与联系记录。内部 `purpose="companion_reflection"` / `trigger_kind="reflection"` 每轮发送一次有界真实模型请求，无工具、无伪用户消息；主动联系使用 `purpose="companion"` / `trigger_kind="autonomous"` 的 fresh generation，经现有原生暂停/继续、`send_msg` 与真实回执完成。四种会话 purpose 与 trigger 必须一一对应，不得混写普通聊天或提醒会话。完整人格、日常及成员关切先占输入预算，只有可选对话片段和联系历史可整条删减；格式或容量错误不得以空状态兜底。
- 陪伴前台由 `companion/dialogue_manager.py` 按平台、账号、频道保持唯一 owner；`group_chat.py` / `private_chat.py` 只在精确范围启用时接管真实非指令输入。群聊普通消息按 2 秒静默、5 秒封顶合并，定向输入优先在安全边界接入；超出输入、字符或模型 Token 预算的原 `DialogueInput` 保留 Session 与独立 Contexts，排入下一批，不丢弃也不重复执行已开始的副作用。`observe` 仅约束有新输入时的下次判断，`wait` 持久化一次有限唤醒，`end` 结束当前交流；空闲不轮询模型。取消、换人格、卸载及旧 owner 结算均按精确代际/CAS 隔离，未知发送不重放。
- 陪伴群聊的未寻址输入由 `companion/dialogue_admission.py` 在新轮次与运行中续接之前统一接纳：保留 2 秒静默、5 秒封顶，有效 Decisions 评分达到手动 `companion_speaking_threshold`（默认 75/100）才按评分放行；未配置或评分不可用时回退原有主模型流程，由主模型自行决定回应或沉默，定向输入与私聊旁路。`decisions_client.py` 固定 HTTPS 官方端点与 `gpt-6-luna`，凭证经 `companion_decision_api_key` 引用 `OPENAI_DECISIONS_API_KEY`；不走聊天网关、代理、重定向或自动重试，也不以聊天接口伪造 Decisions 分数。`companion_decision_timeout`（默认 5 秒，范围大于 0 且不超过 30）覆盖历史读取及响应消费。五档原生 score 乘 25，confidence 独立；缺凭证、超时、HTTP 失败、拒绝评分与无效响应保留未知分数并交回主模型，有效低分不回退。已关闭、跨范围或不适用的评分返回独立 `ineligible`，不得混同服务不可用；取消继续传播，新输入、编辑、轮次切换及 owner/CAS 校验继续阻止迟到结果触发回退。`speech_context.py` 只用同范围精确锚点的事实和当前输入，不携带画像、关系、私聊、原始身份元数据、媒体能力或图片像素。入选的先前背景仅一次进入实际输入的 `read_only_group_context`，不重复当前输入，不进入普通历史或关系证据。关闭模式、换人格与卸载取消并等待评分。已接纳但因预算退回且尚未应用的原输入保留接纳资格，不阻塞定向纠正、不丢失独立 Session/Contexts；未知发送不重放。验证同时覆盖真实官方请求、原生注册 Schema、暂停/继续与协议回执，以及评分不可用后主模型的真实沉默或发送分支；隔离回执不得宣称真实 QQ 交付。
- Decisions 接话判断必须携带当前 `mode.persona_key` 对应的完整名称、人格与外观快照，不能回退成全局默认角色或在等待历史后读取已变化的人格。`SpeechPersona` 与不可信群聊证据分开传递，宿主身份 JSON 位于评分问题的独立指令段；别称只来自当前角色、Entari 配置昵称及 Bot 自身的协议昵称/名称，不从群友自称、引用或其他角色收集，不携带账号 ID、角色键或参考图路径。人格 JSON 独立限 24,000 字符，超限不截断，按既有不可用路径交回主模型。提示按角色身份、真实说话对象、社交邀请与人格兴趣判断接话，普通招呼和日常交流不以信息增量为门槛；同名、引用与指向他人的原生对象关系不能被名字匹配覆盖。通过评分仍不强制发言，不扩大工具权限或改写普通聊天 baseline。验收同时覆盖完整人格、跨范围隔离、等待期间配置变化、错误脱敏、原生暂停/继续及真实官方接口的受控语义样例，不能用固定 Mock 分数证明提示词有效。
- 已提交的复盘提案经同一 owner 变成 opportunity；群级提案使用 `target="channel"`、空成员身份和真实群聊活动，私聊仍只能面向核实的 peer。没有实际活动的频道不得主动开场。`companion/timeline.py` 只向陪伴上下文投影同范围、同人格、确认完成的自主发言，保持原生 purpose/trigger 与私有复盘隔离，普通模式历史选择不变。前台沿用 `model`，慢复盘沿用 `companion_model`，不增设群聊/私聊模型键。
- `companion/participants.py` 为真实接纳的每位作者加载限幅画像、五轴关系、情绪与相关记忆，写入宿主独占的逐输入归属；`companion_dialogue.engaged_speakers` 只能声明本轮实际成员。成员证据使用复合身份和幂等 SQLite 迁移，既有记录与索引保留；单纯旁观、引用和宿主开场不是关系证据。根输入授权与其他参与者上下文分离，环境消息不能借用超管或成员写权限。原生工具在 `tools/_registration.py` 的公开 `plugin.niche` 中登记，以存活 generation 门禁隔离入站 `$filter`，不得改私有 Scope propagator；延迟执行须保留原生 Session 的独立 Contexts。
- 陪伴群聊的每条当前输入携带宿主绑定的 `participant_ref` 与 generation-local `reply_to_ref`；`send_msg` 可逐条引用不同成员的精确原消息，未选择引用时不自动挂到根消息。共享群聊的全局 runtime context 不再将根作者的姓名、画像和关系标成全群唯一当前成员，逐输入资料保持独立。多人或无真人根的场景拒绝含糊的 `current_user` 艾特，要求使用对应输入的成员引用。引用只能解析同范围、本轮已应用的原输入，执行前复核 lifetime；历史、跨轮、未应用输入和裸消息 ID 不获权，能力不进入可读历史。原生桥只为 `send_msg.reply_to_ref` 放行引用值，其他参数继续通过原有引用泄漏检查；OneBot 不支持的引用媒体组合在预留前拒绝，不拆条、不回退。普通模式自动引用不变；陪伴提示版本推进至 `social-dialogue-v6`，按正常 handoff 续接。回归须经真实原生工具桥及消息解码，验证同名不同人、改名后的同一人、逐消息引用与艾特、群内无引用发送、关闭后迟到调用及历史脱敏。
- `LLMToolEvent` 只在实际创建工具 dispatcher 时导入，普通工具模块导入不得加载 `entari_plugin_llm`。导入边界回归使用正常 Python 包导入，直接断言未加载的运行入口，不依赖静默 stdout 或 synthetic package alias。
- `tests/fixtures/companion_dialogue_probe.py` 通过真实 Entari 加载、原生暂停/继续、工具与协议发送边界验证群聊、私聊及复盘衔接，模型供应商与传输回执为隔离测试输入；使用预建 SQLite 和经原生 API 登记的测试成员，不代表真实 QQ 或首次用户注册验收。未预登记的试跑曾触发上游用户插件注册写入的 SQLite 锁竞争，该边界不能凭会话验收通过宣称已修复。
- 复盘输出保持紧凑：`attention` 只列新增或摘要、状态、证据确有变化的条目，宿主 `finish_review` 按 `(member_ref,key)` 合并，省略的既有条目保持不变；`life.plans` 只保留未完成计划及本轮刚完成的计划，已完成计划随后滚出（宿主保留其键，复用会被拒绝），数组触顶时先滚出已完成计划或最旧事件。旧提示让模型每次重写全部关注和已完成计划：生产 Gemini 复盘输出约 9K 字符、延迟常超 90 秒外层期限，计划数到达 12 上限后每次都以 `ReflectionValidationError` 失败，同一状态反复失败并消耗每日复盘额度。该提示只属于内部复盘，不推进普通聊天的 companion baseline。companion、reminder 唤醒与 `channel_perception` 写入失败日志经 `utils/sqlite_errors.py` 附带 SQLite 结果码名（如 `SQLITE_BUSY`），不输出 SQL 或参数。
- `companion/provider.py` 只为本次复盘将继承的高 `reasoning_effort` 限为 `low`，保留未指定、`none`、`minimal`、`low` 与其他模型选项，不修改普通聊天配置。`companion_request_timeout` 由 `asyncio.timeout` 执行绝对请求期限，原生终态审计在该期限外有界排空；不依赖 SDK 空闲超时或额外 30 秒的服务 watchdog 代替请求期限。模型、输入输出上限、零重试、证据归属、状态事务及发送策略不变。诊断请求仅使用只读快照与内存审计，解析成功不等于真实复盘结算；生产验收另核对原生调度提交的 review 和 life 版本。
- 陪伴的自主社交判断与待办状态分离：已结束的话题、已发送的问候和没有新请求都不能单独成为关闭自主联系的条件。角色可基于自身虚拟兴趣、关系及已核验的共同话题主动分享、闲聊或延续交流；持续欢迎主动联系的连接偏好不是一次问候即可完成的任务。`observations.py` 向复盘提供实际配置限额及复用交付策略算出的成员时序事实，后续成员活动不得误写为始终未回应，亦不代表回答了某个问题或授予新权限；提案不等于交付能力。供应商输出的每个必需字段须主动选择，不携带解析或持久化默认值暗示沉默。陪伴提示版本只推进该模式的 baseline，普通模式不变，继续原有 handoff，不删除历史。领取复盘额度前先核对真实同成员普通轮次是否仍在进行，避免未调用模型的立即退出耗尽全天机会；领取后的竞态仍由原有边界保守结算，未知模型调用不返还额度。
- 普通完成聊天的 `record_chat` 仅按既有五分钟成员静默期延后到期复盘，不得提前已有未来 `next_review_at`，包括次日预算恢复时间；证据、成员版本和旧 lease 撤销照常提交。复盘的每条普通聊天 episode 携带原生 `AgentTurn.created_at` 的 UTC、上海时间及限幅年龄，旧时间未知保持 null；不得用成员最新活动或当前时间伪造旧话语发生时刻。输入预算不足时，`observations.py` 从最新 episode 起连续装入，再按时间顺序展示，不能为保留旧话丢弃最新纠正。临时停聊按真实时间和范围解释，角色先前的玩笑不等于永久关停，用户明确的持续禁扰仍有效。该提示变化仅推进陪伴 baseline，不将诊断提案或准备状态冒充交付。
- 提醒与主动联系的宿主输入统一由 `agent_turn_setup._HostInput` 持有前缀和结构化载荷，读取目的范围的普通聊天只读快照后再一次序列化为 `read_only_ordinary_chat_context`；提醒保留原文字前缀，主动联系为纯 JSON `host_autonomous_contact`。不得再以文字分隔符解析已序列化输入：旧实现只认提醒前缀，主动联系的快照被静默丢弃，而 `context_selection.ordinary_chat` 仍记为 present。审计中的 `ordinary_chat` 必须与实际模型输入一致。
- 会话 WebUI 的陪伴记录复用既有认证与 opaque iframe bridge，由 `companion_admin_overview.py`、`companion_admin_queries.py` 和 `companion_admin_projection.py` 提供当前状态与历史只读投影。`AgentAdminService.turn_inspection` 通过唯一私有 started 审计和同 Scope、会话、轮次、人格核对接入 `companion.review`；归属缺失或歧义返回 null，不以当前状态补造。复盘列表复用同一来源校验提供 assigned/unassigned 标记，未归属的早期失败记录通过原游标 API 在频道信息中分页读取，当前页为空不代表后续页为空。`companion.js` 的展开内容只展示结论、必要的联系结果与保存状态；完整原生请求通过单一调用详情入口读取，详情内不重复复盘结论或递归的详情按钮，证据链接必须真实有效，不重复堆叠状态/提案/元数据快照或教学说明。`decision_summary` 是有界结论而非思维链，`companion/decision_audit.py` 仍记录实际策略事实；这些管理员数据不进入模型历史、pin/handoff、画像或长期记忆。运行时四种 purpose 的隔离、内部会话生命周期、调度和权限不变。部署同步后端投影、`activity.js` / `activity.css`、导航、复盘组件及主题；继续使用现有三条 companion GET 白名单和原有会话读接口，不新增管理路由，不触发模型或重发。
- 自主联系仅面向本范围已核实成员或已有真实聊天活动的当前群，保留成员提醒偏好、上海安静时段、活跃窗口和跨人格固定短时防重复间隔。`companion_daily_contacts` 默认 24，接受任意非负整数；成员联系按成员与范围计数，群级开场按范围单独计数，0 仅关闭主动联系，不提高复盘预算。正在进行的真人交流不套用主动联系冷却。自主轮次没有新用户授权，仅允许已声明的只读/准备/发送能力，拒绝提醒、作品和工坊写入；真正新接纳的成员输入继续单独归属，不授予宿主根新权限。发送前复核模式、人格、上下文、目标、账号和 generation；确认前缀在取消后仍须持久化，未知外部结果不重放，纯主动输出不生成关系证据。数据库迁移保留历史与审计，源码回退不回滚实际发送或用户数据。
- `llm_chat` 持久提醒由 `utils/reminder_core` 的纯时间/时区/主动联系策略、`plugins/llm_chat/reminders` 的独立 ORM/原生工具/Launart Service 与 `reminder_command.py` 的本人控制指令组成。任务按账号、统一用户及平台用户身份约束；目标、背景、延续状态有界且不能保存短期能力引用。用户委托时间必须带显式 UTC offset 并与 IANA 时区一致；自适应后续依据已持久化唤醒记录执行安静时段、最小间隔和每日上限，不得把用户明确委托的提醒静默延后。每个任务有独立 Agentic 会话；到期再读取当前交付频道的普通聊天只读快照，定时轮次不写普通 user Conversation、不参与关系 evaluator，不向未授权目标私聊。调度只领取在线账号，持久 lease、revision CAS 与发送前外部边界防止重放；取消、超时或未知回执不得自动重发，确认回执与审计以真实发送为准。同频道出站使用现有公平队列但不伪造入站 Quote。`llmchat reminder list/pause/resume/cancel/off/on` 只作用于本人的任务；`off` 仅阻止自主联系，明确委托的提醒不受影响。提醒 WebUI 仅向有密码会话的管理员提供脱敏任务视图与受控写入，原生 WebUI 会话缺乏 Bot 用户映射，禁止用请求头或前端输入伪造身份实现写入。
- `ReminderService.start` 只对 SQLAlchemy 包装的 SQLite BUSY/LOCKED 错误持续退避重试，间隔 1、2、4、8、10 秒；其他错误记录脱敏启动失败并传播，不虚报就绪。初始化任务由 Service 所有并在卸载或调用取消时取消、等待；循环只在全部初始化成功后创建一次。启动迁移、stale recovery 与过期清理使用原生事务上下文，提交失败必须回滚后才能归还池连接：仅关闭失败的 Session 不保证 SQLite DBAPI 事务已回滚，禁止把未提交更新带入重试。回归使用真实读锁阻断 commit，覆盖释放后恢复、并发启动、取消/卸载及非锁错误；生产恢复不得修改原计划时间或重放已送达/未知/暂停任务。
- 生产 SQLite 并发读写使用持久化 WAL 日志模式；切换前停止配置控制器与 Bot，并以 Bot 用户执行 SQLite `.backup`，不得复制运行中的单个数据库文件作为备份。WAL 只解除读写互阻，不替代失败事务回滚、写事务并发控制、lease 或 unknown-outcome 防重放。运行库验收仅作有界短查询；`PRAGMA quick_check`、全库统计等长读在离线备份上执行，子进程超时必须终止完整进程组并等待回收，禁止遗留读取进程持锁。
- `llm_chat` 图片资源白名单：自动标注、数据库目录读取、语义检索与 `prepare_image` 精确路径选择只允许 `resources/image/memes/**`；其他一级目录即使残留文件或 `chat_image_tags` 旧记录也必须被忽略，`..` 逃逸路径同样拒绝。`prepare_image` 必须在 Chtholly 进程内完成 6 MiB 限幅与 MIME 嗅探，并登记内联 `data:image/*;base64` 资源，由 `send_msg` 交给 Satori / OneBot，禁止让远端协议实现读取仅主机可见或权限受限的 `file://` 路径。历史 `resources/image/fox_img` 资源已从仓库与生产环境删除，数据库对应索引需清理；`plugins/poke` 不再读取或发送该目录图片，只保留文字、预录音频和反向戳一戳。
- `llm_chat` 表情选择与去重：`prepare_image.context` 只允许正向情绪、场景和主体关键词，不得混入“不要”等排除词、目录名或内部路径。选择顺序固定为：先应用 `avoid_when` 得到全部合格资源，再从整个合格集合排除当前频道 recent window 内已发送资源，最后只在仍新鲜的集合内执行精确结构化标签、embedding 与 IDF 排名；精确标签不得先把候选收窄成一个近期资源后绕过去重。只有全部合格资源都已位于 recent window 时才允许回退复用；若仍有新鲜资源但没有达到匹配阈值，则宁可不发送也不得重发近期图片或选无关图片。“别的”“换一张”“不同的”等更换意图按随机换图处理，模型必须使用 `context` 重新检索，禁止用 `image_paths` 指回最近图片或在同一轮重复同一路径。带清晰文字的表情必须在结构化 `text` 字段保留关键原文，在 `meaning` 与 `tags` 中记录具体玩梗含义和 `文字表情包`，不得只按人物外观或泛化情绪标注。
- `llm_chat` 表情标签结构：`ImageTag.tags` 只允许持久化为单行 JSON，字段固定为 `text`、`meaning`、`use_when`、`avoid_when` 与 `tags`；`text` 保存图片可见原文，embedding 与正向检索只使用 `text` / `meaning` / `use_when` / `tags`，`avoid_when` 只作发送前硬排除。所有写入路径必须规范化为该结构；表情管理 WebUI 与 API 只展示资源是否已标注，不提供标签格式统计或筛选，非结构化记录统一视为待标注且不得作为有效索引。运行时的只读兼容解析仅用于异常恢复，不构成受支持的持久化格式；异常标签通过表情管理 WebUI 重标。

- 戳一戳互动：`plugins/poke` 的纯分类与概率逻辑位于无 Entari 副作用的 `utils/poke_core.py`。每次戳一戳使用同一个随机数，在 10% 文字、31% 图片、45% 语音、14% 仅反戳之间选择；图片只从 `resources/image/memes` 读取 6 MiB 内的 JPEG / PNG / WebP / GIF；语音按 `dinggong`、`shenying` 及 `resources/audio/音频` 的叶目录分类，读取 1 MiB 内的 MP3 / WAV / AAC / M4A，先均匀选择分类再随机选择分类内文件，视频与过大文件不得进入随机池。

- 系统状态：`plugins/status` 通过 `psutil` 采集 CPU、内存、交换分区、磁盘、网络及 Bot 进程指标，并复用 `entari-plugin-browser` 渲染图片；可测试的采集与格式化逻辑位于无 Entari 副作用的 `utils/status_core`。指令入口为 `status`，同时提供 `botstatus`、状态与运行状态别名。

### 测试

- 宿主本身测试覆盖有限，但对本地插件中非平凡逻辑（复杂条件、状态机、并发、错误恢复、过滤器表达式、指令解析等）：
  - 优先添加/更新单元测试；
  - 在回答中说明推荐的测试用例、覆盖点与运行方式。
- 不要声称已实际运行过测试或命令，只能说明预期结果与推理依据。
- 涉及真实 IM 平台 / 第三方 API 的测试：不要提交任何真实凭证、Token、Cookie、二维码或临时缓存。

### 包管理

- 使用 uv（Python）。**禁止直接手改** `pyproject.toml` 的依赖表，应通过 `uv add` / `uv remove` / `uv sync` 操作；或用 `entari add`（会同步写入 `entari.yml`）。
- 添加新依赖前确认必要性：优先复用 Entari 内建能力（`.localdata` / `.scheduler` / `::control` / `command` / `filter_`），再考虑社区插件，最后才自造。

## 添加新功能的一般流程

1. **确定归属**：新增本地插件（`plugins/<name>/` 或 `plugins/<name>.py`）还是修改现有插件 / 共享工具（`utils/`）？跨插件通用逻辑放 `utils/`，业务逻辑放各自插件。
2. **建立入口**：用 `entari new <name> -A [-f]` 生成脚手架；在 `__init__.py` / 单文件中调用 `metadata(...)` 声明元数据与 `PluginRole`。
3. **配置项**：定义 `BasicConfModel`（或 Pydantic `BaseModel`）+ `plugin_config(...)` 读取 `entari.yml` 中的插件段；避免全局可变默认。
4. **数据存储**：持久化路径走 `local_data.get_data_dir()` / `get_cache_dir()`；结构化数据需要 ORM 时，优先使用 Entari 生态插件 `entari-plugin-database`，尽量避免手搓。
5. **事件/指令/过滤器**：`@plugin.listen` / `@plug.dispatch` / `@plug.use` / `command.on` / `command.mount` / `filter_`；账号/群号等敏感值通过配置 `$filter` 表达式或环境变量传入，不硬编码。
6. **副作用清理**：所有运行期可卸载的插件用 `collect_disposes` 清理；需要跨卸载保留的状态用 `keeping`。
7. **补充测试**：对纯逻辑函数（数据处理、分组、状态机、过滤器表达式等）优先写单元测试。
8. **同步文档**：新增命令、配置、插件或测试约定时，同步更新 `README.md`、`entari.yml` 注释与本文件。

## 注意事项

1. **凭证安全**：任何 access_token、cred、cookie、role_token、Satori token、适配器 token 等敏感数据禁止写入日志、文档、测试输出或提交到仓库；一律走 `.env` + `${{ env.KEY }}` 插值。Entari 的 debug 启动日志会输出环境变量插值后的完整配置，`rich_error` 还会在异常堆栈中展开局部变量；仓库默认保持 `basic.log.level: info` 与 `basic.log.rich_error: false`，不得在凭证化环境启用这两类详细日志。
2. **API 限流**：外部服务（GitHub、各游戏 Web API、AI 服务、Satori 协议端等）均可能限流或不可用；批量请求应控制并发与错误处理。
3. **资源缓存**：如有资源调用需求，优先使用本地资源，缺失时再从网络获取；下载失败要有回退或明确报错，不要静默失败。本地缓存路径统一走 `local_data.get_cache_dir()`。
4. **命令权限**：涉及全局广播、批量下发、资源同步、插件启停等高影响命令，应仅超管可用；`::control` 已按 `PluginRole` 与 `$filter` 提供分层控制，复用之。
5. **异常类型**：接口层应抛出语义清晰的异常，handler 层再决定用户可见的消息反馈；避免用宽泛 `Exception` 吞错。Entari 事件监听器抛出的异常会按 `skip_req_missing` 等配置处理，不要在 handler 里静默 `except Exception: pass`。
6. **文档同步**：新增命令、配置、插件、适配器或测试约定时，同步更新 `README.md`、`entari.yml` 或新建 markdown 文档并在主 `README.md` 中引用。
7. **保持代码干净**：新增代码按项目分层放置，专事专干，不要在专注渲染的模块里做数据处理，也不要在数据层做 IO / 渲染；涉及渲染部分时，前置数据处理特化的可以在接收数据时于 `schemas`/数据模型部分完成，通用格式化在过滤器/模板 helper 内完成，渲染模块只做渲染。
8. **pydantic 兼容**：Entari 默认使用 `BasicConfModel`（dataclass）；如需 Pydantic，从 `arclet.entari.config.models.pyd` 导入并注意 v1/v2 差异，优先使用框架提供的兼容封装。
9. **用户体验**：命令与交互应贴近直觉，避免繁琐难记的指令、反人类的输入约束与需要多轮猜谜的对话流；指令前缀与 nickname 在 `entari.yml` 中统一配置，不要在插件内重复实现前缀解析。
10. **热重载安全**：所有本地插件必须可被 `::auto_reload` 安全重载——避免模块级副作用、全局可变状态、未清理的文件句柄/连接；用 `keeping` + `collect_disposes` 兜底。
11. **注重文档时效性**： Entari 项目是一个正在频繁迭代开发的项目，当做开发参考时，请检查当前依赖是否为最新，官方文档是否有更新，如果依赖过时，请结合官方文档和相关 commit 更新的内容同步开发文档，以避免过时特性和使用新特性。
12. **内建插件和可发布插件的区分**：当前项目鼓励将于本bot基建无耦合的插件，作为可发布插件进行开发，你构建插件时需要分辨当前插件是否无耦合可能，然后将可发布并支持其它 Entari 项目安装的插件按独立插件标准开发，为其配备完备独立的 git repo 和 docs 等架构；比如 [`mirata`](https://github.com/entanex/miraita) 项目的 argot 功能，完全可以拆除作为独立插件发布，供 entari 生态使用。
13. **分支纯净性**：所有变更基于 `master` 新建 `feat/xxx`、`fix/xxx` 或 `chore/xxx` 分支，提交信息使用中文并遵循 gitmoji。默认仅本地完成、验证、整理和提交；新功能分支不自动推送。只有用户明确要求时，才将完整修复合入 `master` 并推送，合并后仅清理已合并且未占用的功能分支。`master` 为唯一应用主线，`resources` 是长期独立资源分支，必须保留，不能用归档标签替代或改变资源布局。
14. **优雅可读**：保障出品代码的质量，拥有较高的代码品味，出品代码一定要优雅、可读，利于维护，代码文件层次分明，不拉一坨单文件。

## 语言与编码风格

- 解释、讨论、分析、总结：使用 **简体中文**。
- 所有代码、注释、标识符（变量名、函数名、类型名等），以及 Markdown 代码块内的内容：全部使用 **English**，不得出现中文字符。
- 提交信息请按照当前 repo 的历史提交习惯，采用 gitmoji 规范。
- Markdown 文档中：正文说明使用中文，代码块内全部内容使用 English。
- 命名与格式：
  - Python：遵循 PEP 8；
  - 其他语言遵循对应社区主流风格。
- 在给出较大代码片段时，默认该代码已经过对应语言的自动格式化工具处理（如 `ruff format`、`isort` 等）。
- 注释：
  - 仅在行为或意图不明显时添加注释；
  - 注释优先解释 “为什么这样做”，而不是复述代码 “做了什么”。

## 编程哲学与质量准则

- 代码首先是写给人类阅读和维护的，机器执行只是副产品。
- 优先级：**可读性与可维护性 > 正确性（含边界条件与错误处理） > 性能 > 代码长度**。
- 严格遵循各语言社区的惯用写法与最佳实践（Python、Rust、Go 等）。
- 严格遵循 Arclet / Entari 社区最佳实践：
  - **本地数据存储** 优先使用 `.localdata` 插件 + `local_data`；
  - **定时任务** 优先使用 `.scheduler` 插件 + `scheduler.cron/every/invoke`；
  - **指令解析** 优先使用内建 `command`（基于 Alconna），不重复造前缀/解析；
  - **过滤器** 优先使用 `filter_` 与配置 `$filter` 表达式，避免硬编码账号；
  - **跨插件能力** 优先以 `launart.Service` 暴露并通过依赖注入使用；
  - **插件元数据** 必须声明 `metadata(...)` 与合适的 `PluginRole`；
  - **插件依赖** 用 `# entari: plugin` / `# entari: subplugin` / `# entari: package` 注释显式标记；
  - **副作用** 必须可幂等清理（`collect_disposes` / `keeping`）；
  - 不限于上述示例，遇到设计需求优先检索 Entari 文档与生态插件；
  - 若当前项目未引入对应插件，新增依赖前需确认必要性；
  - 安装插件优先 `entari add`（同步写入 `entari.yml`），其次 `uv add`。
- 主动留意并指出以下“坏味道”：
  - 重复逻辑 / 复制粘贴代码；
  - 模块间耦合过紧或循环依赖；
  - 改动一处导致大量无关部分破坏的脆弱设计；
  - 意图不清晰、抽象混乱、命名含糊；
  - 没有实际收益的过度设计与不必要复杂度；
  - 过度怠于浅显的局部更改（如能使用 `use` 而不使用，而是撰写 `std::sync::..`）。
- 当识别到坏味道时：
  - 用简洁自然语言说明问题；
  - 给出 1–2 个可行的重构方向，并简要说明优缺点与影响范围。

---

## 其他风格与行为约定

- 不要拘泥于文书工作本身，表述到位即可，无需再产生更详细的解释或文档。
- 默认不要讲解基础语法、初级概念或入门教程；只有在我明确要求时，才用教学式解释。
- 优先把时间和字数用在：
  - 设计与架构；
  - 抽象边界；
  - 性能与并发；
  - 正确性与鲁棒性；
  - 可维护性与演进策略。
- 如果一段话删掉后不影响我做决策，那就不要写。
  - 直接给出结论或方案，不要铺垫；
  - 省略显而易见的上下文和已知信息；
  - 只在对理解关键逻辑有帮助时才举例；
  - 追问的代价小于猜错返工的代价时，追问；否则给出最佳判断并标注假设。

## 相关资源

- [Entari 仓库](https://github.com/ArcletProject/Entari)
- [Entari 教程](https://arclet.top/tutorial/entari/)
- [entari-cli (PyPI)](https://pypi.org/project/entari-cli/)
- [entari-plugin-server（适配器汇总）](https://arclet.top/tutorial/entari/server.html)
- [Satori 协议](https://satori.js.org/)
- [Alconna 文档](https://arclet.top/tutorial/alconna/v1.html)
- [Letoderea 事件系统](https://arclet.top/tutorial/letoderea/)
- [Launart 服务框架](https://github.com/ArcletProject/Launart)
