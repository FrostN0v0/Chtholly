<!-- markdownlint-disable MD033 MD036 MD041 -->
<div align="center">
<p>
  <img src="./docs/ChthollyBot.png" width="420" alt="Chtholly">
</p>
  <p>✨ 基于 <a href="https://github.com/ArcletProject/Entari">Entari</a> 与 <a href="https://satori.js.org/">Satori</a> 的 QQ 娱乐机器人 ✨</p>
</div>
<p align="center">
  <a href="https://raw.githubusercontent.com/FrostN0v0/Chtholly/master/LICENSE">
    <img src="https://img.shields.io/github/license/FrostN0v0/Chtholly" alt="license">
  </a>
    <img src="https://img.shields.io/badge/python-3.11-blue?logo=python&logoColor=edb641" alt="python">

</p>

# 𝓒𝓱𝓽𝓱𝓸𝓵𝓵𝔂

>_我曾经发誓要永远和他在一起，能够如此发誓，让我无比幸福。_  
>_——我曾经发誓要永远和她在一起，能够如此发誓，让我心获安详。_  
>_我曾经认为自己喜欢这个人。_  
>_我曾经觉得自己非常珍视她。_  
>_能有如此感受，让我无比幸福_  
>_——能有如此感受，让我无比喜悦。_  
>_他曾经对我说，我一定会让你幸福。_  
>_——我曾经对她说，我一定会让你幸福。_  
>_能够听到他那样说，让我无比幸福。_  
>_——能够对她那么说，让我心获满足。_  
>_那个人，分了这么多的幸福给我。_  
>_——我从她那，得到了这么多的东西，可是我却……_  
>_所以，我敢肯定，现在的我，不管别人怎么说，都一定是世界上最幸福的女孩。_

## 📖 简介

珂朵莉是世界上最幸福的女孩，也是一款基于 Entari 与 Satori 协议构建的 QQ 娱乐机器人。

点击链接加入群聊【[𝓢𝓬𝓪𝓻𝓫𝓸𝓻𝓸𝓾𝓰𝓱 𝓕𝓪𝓲𝒓🥧](https://qm.qq.com/q/egWCtfdJrU)】。

## 🛠️ 快速开始

当前支持 **Python 3.11**，使用 [uv](https://docs.astral.sh/uv/) 按 `.python-version` 和锁文件安装，不复用其他 Python 版本的虚拟环境。Entari 0.19.0 已移除 Python 3.10 支持，本项目不再保留 3.10 兼容路径。

```shell
git clone https://github.com/FrostN0v0/Chtholly.git
cd Chtholly
uv sync --locked --all-extras
uv run --locked main.py --check
uv run --locked main.py
```

聊天图片单张支持最大 **10 MiB**，原图下载最多等待 **60 秒**；网络较慢时请耐心等待，超过大小限制的图片需先压缩。

生图与编辑支持 GIF 动图，可按需选择帧数（2–16）和每帧时长（20–2000 毫秒），不把动图转成静态图。尺寸使用明确的 `WIDTHxHEIGHT`，例如 2K `2048x2048`、4K 横图 `3840x2160` 或竖图 `2160x3840`；仍受上游模型权限、容量及单张 10 MiB 限制。

纯生图还支持 SVG，以原始 `.svg` 文件单独交付，不内联执行或转换成 PNG；SVG 不支持图片编辑和参考图输入。`media.images.generation.svg_model` 指定同一图片接口上的 SVG 作者模型，默认 `gpt-6.1-sol`，独立于聊天模型并产生额外作者模型用量。PNG、GIF、SVG 均不发送压缩参数，JPEG/WebP 保留原有压缩设置。

## 运行内核

本地聊天使用固定的 `Entari 0.19.4+chtholly.1`、`Launart 0.8.2+chtholly.1`、`entari-plugin-llm 0.5.0rc4+chtholly.2` 与 `Agno 3.1.8`，由上游创建模型、注册工具和暂停／续跑 Agent。本地负责本轮授权、工具预算、输入归属、交付与审计。事实提取、图片理解、会话交接和问题分类共用严格无工具入口；该入口也隔离 Skills 和 provider 内建工具。

自定义 OpenAI 兼容服务应显式设置 `provider: openai-compatible`，`name` 使用服务实际接受的模型 ID，不额外添加旧 `openai/` 前缀；API 地址、密钥和额外参数仍由原生模型配置提供。独立 Images API、图片资源来源授权和显式 `send_msg` 不变，原生模型返回图片只准备资源，不自动发送。LiteLLM 仍用于 embedding／计数及上游可选后端，不作为本地备用 Agent 引擎。

直接请求 GPT-6.3 Astra 时使用 Fast（优先处理），不改变推理强度。频道设置显示请求档位，实际服务等级由上游决定。其他模型和图像服务沿用原有设置。

补丁 wheel 只通过 `scripts/build_patched_wheel.py` 从固定归档重建；源码 SHA256、Node/npm 和前端 lock 均由 builder 校验。WebUI 固定 `1.1.2+chtholly.1`，同时构建 Python 接缝与原生 Vue，不修改压缩产物。HTMLRender 的受管包仅声明与本项目验证过的 Entari 版本兼容，不全局覆盖其他插件的依赖约束。

```shell
uv run --locked python scripts/build_patched_wheel.py --package entari
uv run --locked python scripts/build_patched_wheel.py --package launart
uv run --locked python scripts/build_patched_wheel.py --package llm
uv run --locked python scripts/build_patched_wheel.py --package webui
uv run --locked python scripts/build_patched_wheel.py --package server
uv run --locked python scripts/build_patched_wheel.py --package satori
uv run --locked python scripts/build_patched_wheel.py --package satori-server
uv run --locked python scripts/build_patched_wheel.py --package satori-onebot11
uv run --locked python scripts/build_patched_wheel.py --package satori-qq
uv run --locked python scripts/build_patched_wheel.py --package htmlrender
uv run --locked python -m scripts.probe_send_msg
uv run --locked python -m scripts.probe_questions
uv run --locked python scripts/smoke_startup.py
```

隔离 probes 使用真实 Entari／Agno／SDK 和受控 transport；它们验证本地工具、交付回执及跨进程续跑，不代表真实模型质量或 QQ 平台已收到消息。

启动 smoke 使用临时目录、自建无账号配置和独立数据库，不复制本地 `entari.yml` 或 `.env`；检查真实启动、重新安装后的数据保留以及无效配置在写盘前被拒绝。

真实成员输入与问题答案进入同一启动初始化边界；范围策略和事实记忆迁移完成前，不创建新范围或认领答案。服务进入 `blocking` 阶段不等于迁移完成。

### 升级已有适配器

- **OneBot V11**：先停止所有共享数据库的旧实例，做好一致性备份，并同步升级远端 Satori／OneBot 适配器。平台从 `onebot` 改为 `qq-client`，适配器 `$path` 仍为 `@onebot11.reverse` 或 `@onebot11.forward`。将旧 `basic.superusers`、`llm.chance_of_full_chat` 和自定义 `$filter` 中的 OneBot 平台选择器改为 `qq-client`；保留官方 `qq`／`qqguild` 配置。
- `main.py --check` 和 `--prepare` 不改数据库。正常启动在监听器和提醒工作器运行前事务迁移旧身份，保留成员绑定、会话、权限与提醒回执；旧原生 LLM 群会话继续使用原存储键。新旧绑定或频道冲突时回滚并停止，须核对归属后再启动，不要删除冲突记录强行合并。代码回退到旧适配器时应配套恢复升级前数据库，避免旧实例重新分配身份。
- **官方 QQ**：新版不提供旧沙箱开关。原 `is_sandbox: true`、含义不明确的开关或 `sandbox_api_base` 会阻止启用；请停用该适配器，或先确认测试环境的 `api_base` **和** `auth_base` 再移除旧字段，不要直接删开关让测试流量进入正式环境。原正式环境的 `is_sandbox: false` 可移除。旧 `token` 须改为应用 ID 与密钥；Webhook 支持 `access` 列表，也保留原 `secrets` 映射。受管示例不会替你选择 QQ 环境；不用官方 QQ 可移除该适配器。

## 配置与 WebUI

`llm_chat` 使用分组配置，完整示例见 `entari.full.example.yml`。使用旧平铺键、主动联系、Decisions 评分、工具命令白名单或旧的交付与读取额度时，升级前执行一次性迁移：

```shell
uv run --locked python scripts/migrate_llm_chat_config.py entari.yml
uv run --locked python scripts/migrate_llm_chat_config.py entari.yml --apply --backup-dir backups/config-before-grouping
```

第一条只检查，第二条保存完整配置集备份后迁移。迁移清除已退役的配置字段，保留有效的参与模式、注释和环境变量引用。使用 `--externalize llm_chat=config/llm_chat.yml` 可将内联配置拆到已有目录。迁移要求配置来源唯一、字段和值有效。备份含原始配置内容，应按敏感文件保护。

```shell
uv run --locked python scripts/migrate_llm_chat_config.py entari.yml --restore backups/config-before-grouping --apply
```

恢复会校验当前完整配置集是否仍为迁移后的版本；后续人工修改不会被无条件覆盖。普通保存同样校验根配置、外部分文件及目录成员的版本，过期页面必须重新读取后再编辑。项目写入锁协调 WebUI、迁移和受控恢复；不要同时绕过这些入口直接编辑正在保存的文件。

WebUI 只保留原生设置编辑器。`llm_chat` 以配置模型生成的功能分组导航，内部运行子插件不单独列出；其他插件仍使用原生设置树。分组切换共用完整草稿和配置版本，代码模式始终编辑整个配置，而不是当前分组。窄屏通过“选择配置”打开分组导航。

短字段并排显示，长文本独占一行，说明按需展开。表单显示未设置字段的有效默认值，但代码模式和保存内容仍是实际配置；恢复默认值会移除显式配置，密钥继续使用环境变量引用。重复字典键或无效 JSON 会阻止保存并保留输入，错误可定位到对应字段。

`llm_chat` 管理员数值配置不再附加业务上下限，也不在运行时按旧默认值封顶或静默改写。字段类型、有限数值、配置结构、身份权限与网络安全校验仍保留；模型工具继续受管理员设置的预算约束，上游协议和存储可表示范围也仍有效。管理员负责参数之间的合理关系；过大配置会增加资源消耗，不合理配置可能导致超时、无结果或执行失败。

页面区分“已保存”和“已应用”，模型及基础服务等变更需要完整进程重启；没有受控重启服务时，保存后需手动重启。

受控部署使用 `scripts/chtholly-config-files.example.json` 声明允许的来源，`scripts/chtholly_config_apply.py --sync-systemd` 根据受控清单生成精确文件权限与监听，不开放整个源码目录写权限。配置集恢复、控制器和 Bot 共用 `CHTHOLLY_CONFIG_SET_STATE_DIR`；安装 Bot drop-in 和控制器 unit 时均须保留 `PYTHONPATH=/opt/chtholly`，供特权恢复助手加载项目模块。这些部署文件不会由本地迁移自动安装。

原生侧栏按 WebUI 的菜单顺序显示，包括「实时日志」`/logs`；会话记录是独立的 `llm_chat` 扩展页面，不取代原生日志。原生「聊天室」`/chat` 用于模型／消息链路测试，不等于 QQ 人格聊天、真实平台送达或本地会话归档验收。
首页“连接平台”入口跟随实际适配器配置来源；“已配置”只描述配置状态，不代表协议账号已经在线。
底部状态栏显示已安装的 Entari 与 WebUI 版本；展开账号可按平台、适配器查看在线状态与最近一分钟收发数。账号在线和本地发送计数不等于对方收到了消息。

会话页左侧按会话序号、时间和角色分页，默认不为标题检索历史消息。需要按原话查找时，可组合正文、真实发言人和 UTC 日期筛选；点击结果定位到对应消息或旧事件。

右侧按时间线显示消息、本人补充、群友协作和模型调用，例如「模型请求 1 → web_search → 模型请求 2」。展开工具后才显示参数和结果；结束回合只显示状态。当前成员的关系变化在「轮次详情」里查看。

气泡里的图片随阅读位置自动显示，点击才放大；关掉大图后仍能看到原来的缩略图。多张图片保持在原本的文字位置。未留存、不可访问或已失效的原图会标为不可用，不用别的图片替代。

Bot 发出的图片有确切来源时，图片下方显示来源域名、生成提示词或复用标记。展开生成工具可看留存的提示词。没有逐张来源凭据就只显示图片，不用附近的搜索调用猜测来源。

请求编号在每个轮次内从 1 开始。旧档缺少关联索引时，响应单列，不按相邻位置猜测配对；展开请求时可按留存的请求标识核对。只有尝试摘要的旧档不显示请求数。每轮就地列出前 32 步，其余从「轮次详情」查看；「完整动态」保留提醒、复盘和完整审计。归档消息优先，缺少送达凭据的旧回复仍单独标记。

实时更新复用原生登录态，只订阅提交后的变更通知，再由持久游标补齐内容；这不是模型逐 Token 流式输出。断线重连会追赶遗漏，隐藏或离开页面会释放订阅。向上滚动立即退出末尾跟随，更新保留焦点、展开状态和阅读位置；左下角气泡跳到首条未读内容，而不是直接跳到末尾。前置代理需要允许 `/api/llm-chat/sessions/updates` 的同源 WebSocket 升级，受管 Caddy 示例已包含该路径。

频道设置支持切换聊天模型、角色和群聊参与方式。模型和角色可分别跟随默认；修改其他选项不会将它们固定下来。私聊不显示群聊参与方式。设置冲突须重新读取后由管理员决定，页面不会自动重放旧修改。
历史消息先按所属会话限定检索范围，再解析正文。列表或筛选的临时读取错误会在对应自动刷新成功后清除；其他读取、操作或新产生的日期校验错误不会因此被覆盖。

表情库、会话与提醒页面由 `llm_chat` 插件统一持有；重载或卸载应针对所属插件，不单独装配内部页面模块。

帮助和能力查询显示当前实际加载的注册。`call_plugin` 使用发起请求的成员身份，由原生命令解析器和权限检查决定是否执行。聊天 Skills 提供按需读取的说明与参考文档。

群内可分别引用本轮不同成员的原消息回复。普通聊天按语意分条，列表、代码和富消息保持完整。耗时任务不再按等待时间或查询次数自动发消息。珂朵莉可以先说有用的新发现，最后只补充未交付的内容。已确认或回执未知的消息不会因参数纠正而重发。追问后继续原任务，已有底图和参考图不会被回答中新附的图片自动替换。

直接回复图片要求修改时，以被回复的图片为准。回复文字追问时，可以直接选图或说「两张都改」，不用重新艾特或重发原图。珂朵莉会从仍可读取的原任务和群记录中找图，分别编辑和发送；找不到原图或指代不明时才会追问。

QQ 客户端通道（`qq-client`）的合成语音需要 PATH 上的 FFmpeg；该通道会在语音末尾加 0.8 秒静音，避免 QQ 吃掉尾音。语音后端可使用 MP3 或 WAV，不要为此通道选择裸 PCM。其他通道不调整音频。

升级运行依赖后，使用 `scripts/build_workshop_sandbox.py` 重建工坊验收镜像，使其包含锁定的全部受管 wheel（包括 Launart）。构建上下文仍只包含受信任依赖与 worker 文件，不包含项目配置、凭证或运行数据。系统库使用固定 Debian 快照；Inter 字体使用相同固定版本的官方镜像包，并校验 SHA-256，避免快照下载故障改变依赖版本。工坊 worker 的本地存储由原生插件生命周期注册，不另行重复装配。

### 聊天指令

用 `/聊天帮助` 查看常用指令。`/会话` 显示当前话题、角色和模型，`/会话详情` 查看用量。`/角色` 列出角色。超级用户可用 `/角色 名称或角色键` 切换角色，`/新会话` 另起话题，`/续接会话` 携带交接摘要，`/重置会话` 封存旧会话。

`/模型` 列出本频道可选的聊天模型。超级用户直接发送 `/模型 2`、`/模型 别名` 或 `/切换模型 完整模型名`，下一轮开始使用；`/模型 默认` 恢复跟随默认。也可用 `/llmchat model`。选择按平台、Bot 账号和频道分别保存，和会话页「频道设置」互通，不改变其他频道或原生 `/llm` 的会话。

默认优先使用 `operations.routes.chat` 的主备顺序，再看 `chat.model`，均未设置时取配置顺序中首个兼容聊天的模型。路由首位的 `$current` 使用 `chat.model` 或上述首个兼容模型。手动指定会固定普通和带图聊天的模型，不支持看图的模型走图片描述路径。切回默认后恢复配置的路由。独立生图、提取记忆等专用路由不变。

### 群聊回应

超级用户用 `/群聊模式 点名`、`/群聊模式 连续`、`/群聊模式 自然` 或「频道设置」切换群聊参与方式，也可用 `/llmchat participation directed|followup|ambient`。已有频道设置保持不变。新群默认 `followup`，私聊不受影响。

- `directed`：点名、回复机器人或匹配附加规则后开始对话。处理期间本人可直接补充，不必重复点名。补充会更新尚未执行的计划，不重做已完成的工作。
- `followup`：还可在回复确认送达后继续对话，最长五分钟，不超过会话空闲期限。群友引用正在处理的成员原消息可补充同一话题，不能替发起人授权操作。
- `ambient`：在连续对话基础上，对未触发其他规则的新群消息判断是否适合自然接话。同一话题不会反复插话，不会定时发言。

对话按成员接续，不因同名或引用而继承他人的身份和关系。不同成员的定向请求互不取消；明确结束、失败、取消、未知送达或角色／策略变更关闭续聊。无人输入时，交流监听不会调用模型。

引用较早的答复时，只带入仍可读取的旧轮次内容，并参考近期群消息和当前发言人的记忆。撤回只停止对应轮次尚未交付的工作。附加关键词规则按频道、规则和成员独立冷却，可在频道设置中试跑。

成员明确委托的提醒仍按约定执行。旧主动联系、复盘及自主安排的提醒仅供查阅；升级不会重放未执行或结果未知的发送。

### 角色与事实记忆

珂朵莉会根据眼前发生的事表达喜怒，不需要先积累好感或熟悉度。开启记忆后，近 45 天内至少三个不同日期的有效互动才会影响长期相处的口吻。熟悉度、好感与信任按账号、频道、成员和角色分别积累；重复内容不叠加，撤回或修改过的旧内容不再计入。关系不改变权限，也不会触发主动联系或生活模拟。

新版默认值不会覆盖已保存的人设。要换用新版珂朵莉人设，把 `entari.full.example.yml` 中珂朵莉的 `prompt` 复制到实际配置的 `plugins.llm_chat.persona.personas.chtholly.prompt`，保留原有角色键、外观和参考图。修改人设后，下一轮会开启新会话。

新事实只由 `memory.worker` 消费真实作者证据并写入画像／事件记忆；批次以记忆自己的 owner revision 认领，记忆写入、证据消费和审计在同一事务提交。遇到 SQLite 写锁时，后台按有上限的退避间隔重试，空闲时也会继续；重试提交会使用同一认领和已有提取结果，不会再次调用模型。插件停止时会取消提取任务并尝试归还认领；若锁持续到补偿结束，启动恢复会重新启用未提交的证据。

聊天和提醒均区分当前时间、源消息时间、宿主观察时间与实际应用时间。策略时区不冒充成员时区；旧证据缺少时间时保持未知，不用处理日期伪造事件日期。模型只接收受限时间投影与不透明来源引用，完整作者和原始消息标识留在宿主校验链。

事实记忆保留来源和“计划／已发生”的区别；“明天”等相对日期锚定原话时间，记忆强化不会把旧事件变成新事件。没有统一的事实过期时限，时间流逝也不会自动证明事项已经完成。

### 群聊阅读、治理与隔离作业

- 群知识按频道保留，可以按成员或来源遗忘。`guardrails.groups` 可按群控制并发与发送审核。
- 普通聊天可读取获准的群记录、引用、附件和公开网页。PDF 与图片识别依赖相应的模型能力。启用 `tools.mermaid_enabled` 前需运行 `uv run --locked python -m scripts.install_mermaid_assets` 并安装 Chromium。
- `qq` 可启用 Milky 和 OneBot 11 的当前群工具。文件传输、撤回和互动仍需在配置中开启，并遵循当前群和实际成员权限。
- `workspaces` 默认关闭。先用 Linux 容器环境运行 `docker build -t chtholly-workspace:local utils/topic_workspace`，再指定镜像和允许的群。工作区只对原话题中的提交者可见。动态发布另需独立于管理站的 HTTPS 通配域名和明确允许的端口。

## 💖 感谢

- [Entari](https://github.com/ArcletProject/Entari)：基于 Satori 协议的 IM 框架
- [Satori 协议](https://satori.js.org/)：跨平台即时消息协议
- [Entari 社区插件](https://pypi.org/search/?q=entari-plugin)：开发者们贡献的插件生态

## 📢 声明

此项目仅用于学习交流，请勿用于非法用途。

## 📄 许可证

本项目使用 [GNU AGPLv3](https://choosealicense.com/licenses/agpl-3.0/) 作为开源许可证。

这意味着你可以运行本项目，并向你的用户提供服务，如后续有对本项目源码的修改，你需要向用户公开修改后的此项目的源码。
