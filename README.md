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

本地聊天使用固定的 `Entari 0.19.2+chtholly.3`、`Launart 0.8.2+chtholly.1`、`entari-plugin-llm 0.5.0rc4` 与 `Agno 3.1.8`，由上游创建模型、注册工具和暂停／续跑 Agent。本地负责本轮授权、工具预算、输入归属、交付与审计，不再安装旧 `agno_compat.py` 桥。事实提取、图片理解、会话交接、主动联系规划和问题分类共用严格无工具入口；该入口也隔离 Skills 和 provider 内建工具。

自定义 OpenAI 兼容服务应显式设置 `provider: openai-compatible`，`name` 使用服务实际接受的模型 ID，不额外添加旧 `openai/` 前缀；API 地址、密钥和额外参数仍由原生模型配置提供。独立 Images API、图片资源来源授权和显式 `send_msg` 不变，原生模型返回图片只准备资源，不自动发送。LiteLLM 仍用于 embedding／计数及上游可选后端，不作为本地备用 Agent 引擎。

补丁 wheel 只通过 `scripts/build_patched_wheel.py` 从固定归档重建；源码 SHA256、Node/npm 和前端 lock 均由 builder 校验。WebUI 固定 `1.1.1+chtholly.4`，同时构建 Python 接缝与原生 Vue，不修改压缩产物。

```shell
uv run --locked python scripts/build_patched_wheel.py --package entari
uv run --locked python scripts/build_patched_wheel.py --package launart
uv run --locked python scripts/build_patched_wheel.py --package llm
uv run --locked python scripts/build_patched_wheel.py --package webui
uv run --locked python -m scripts.probe_send_msg
uv run --locked python -m scripts.probe_questions
uv run --locked python scripts/smoke_startup.py
```

隔离 probes 使用真实 Entari／Agno／SDK 和受控 transport；它们验证本地工具、交付回执及跨进程续跑，不代表真实模型质量或 QQ 平台已收到消息。

启动 smoke 使用临时目录、自建无账号配置和独立数据库，不复制本地 `entari.yml` 或 `.env`；检查真实启动、重新安装后的数据保留以及无效配置在写盘前被拒绝。

真实成员输入与问题答案进入同一启动初始化边界；范围策略和事实记忆迁移完成前，不创建新范围或认领答案。服务进入 `blocking` 阶段不等于迁移完成。

## 配置与 WebUI

`llm_chat` 使用分组配置：角色、聊天、上下文、事实记忆、群聊参与、主动联系、媒体、网页、消息交付和工具。配置校验与中文表单共用同一 Pydantic 模型；完整受管示例见 `entari.full.example.yml`。旧平铺键不再自动兼容，先对自己的配置执行一次性迁移：

```shell
uv run --locked python scripts/migrate_llm_chat_config.py entari.yml
uv run --locked python scripts/migrate_llm_chat_config.py entari.yml --apply --backup-dir backups/config-before-grouping
```

第一条只检查，不写入；第二条保存完整配置集备份后迁移。已有原生 `$files` 来源会保留，只有显式 `--externalize llm_chat=config/llm_chat.yml` 才拆出文件，目标目录须已存在。迁移保留已有注释、环境变量引用及显式 `0`、`false`、`null`、空列表，不填充未设置的默认值；新旧键混用、未知键或不合法值必须先人工解决。备份含原始配置内容，应按敏感文件保护。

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

会话页左侧按会话序号、时间和角色分页，默认不为标题检索历史消息。需要按原话查找时，可组合正文、真实发言人和 UTC 日期筛选；点击结果定位到对应消息或旧事件。

右侧「对话正文」按发生顺序串起聊天和调用，例如「模型请求 1 → web_search → 模型请求 2」。消息、引用和图片随滚动显示。工具行标出工具名、状态和耗时；`web_search` 有留存的搜索词就直接显示，展开可看结果标题。`send_msg` 和 `finish_turn` 不再重复消息或列参数；需要排查执行细节时看「轮次详情」。

气泡里的图片随阅读位置自动显示，点击才放大；关掉大图后仍能看到原来的缩略图。多张图片保持在原本的文字位置。未留存、不可访问或已失效的原图会标为不可用，不用别的图片替代。

Bot 发出的图片有确切来源时，图片下方显示来源域名、生成提示词或复用标记。展开生成工具可看留存的提示词。没有逐张来源凭据就只显示图片，不用附近的搜索调用猜测来源。

请求编号在每个轮次内从 1 开始。旧档缺少关联索引时，响应单列，不按相邻位置猜测配对；展开请求时可按留存的请求标识核对。只有尝试摘要的旧档不显示请求数。每轮就地列出前 32 步，其余从「轮次详情」查看；「完整动态」保留提醒、复盘和完整审计。归档消息优先，缺少送达凭据的旧回复仍单独标记。

实时更新复用原生登录态，只订阅提交后的变更通知，再由持久游标补齐内容；这不是模型逐 Token 流式输出。断线重连会追赶遗漏，隐藏或离开页面会释放订阅。向上滚动立即退出末尾跟随，更新保留焦点、展开状态和阅读位置；左下角气泡跳到首条未读内容，而不是直接跳到末尾。前置代理需要允许 `/api/llm-chat/sessions/updates` 的同源 WebSocket 升级，受管 Caddy 示例已包含该路径。

频道设置仅调整角色、群聊参与方式和主动联系；普通保存不把继承角色固定下来，私聊不显示群聊参与选择，也不提供频道级模型覆盖。设置冲突须重新读取后由管理员决定，页面不会自动重放旧修改。
历史消息先按所属会话限定检索范围，再解析正文。列表或筛选的临时读取错误会在对应自动刷新成功后清除；其他读取、操作或新产生的日期校验错误不会因此被覆盖。

表情库、会话与提醒页面由 `llm_chat` 插件统一持有；重载或卸载应针对所属插件，不单独装配内部页面模块。

帮助和能力查询以当前实际加载的注册状态为准；工具命令白名单不替代原生权限检查，卸载或停用后旧轮次不能继续调用失效能力。聊天 Skills 仅提供按需读取的说明与参考文档，不执行随附脚本，也不能授予命令或工具权限；严格无工具的内部辅助调用不加载 Skills。

`send_msg` 在普通对话中沿用宿主的引用规则，不传 `reply_to_ref`；只有本轮确有可引用的共享输入时，工具才提供这个字段。`finish_turn` 同样只在相应上下文提供续接与参与成员参数。已确认或回执未知的消息不会因参数纠正而重发。

升级运行依赖后，使用 `scripts/build_workshop_sandbox.py` 重建工坊验收镜像，使其包含锁定的全部受管 wheel（包括 Launart）。构建上下文仍只包含受信任依赖与 worker 文件，不包含项目配置、凭证或运行数据。系统库使用固定 Debian 快照；Inter 字体使用相同固定版本的官方镜像包，并校验 SHA-256，避免快照下载故障改变依赖版本。工坊 worker 的本地存储由原生插件生命周期注册，不另行重复装配。

### 群聊参与与联系偏好

管理员使用 `/llmchat participation directed|followup|ambient` 设置当前群的参与方式：仅点名回应、连续对话或自由参与。新群默认连续对话；旧普通群及没有旧模式记录的群迁为仅点名回应，旧陪伴群迁为自由参与，不扩大旧群权限。

连续对话只接续当前真实成员的交流，不把引用作者、同名成员或旁人自动加入。不同成员的定向交流互不取消；明确结束、失败、取消、未知送达或角色／策略变更关闭交流。无人输入时，交流监听不会调用模型。

`/llmchat proactive on|off` 独立控制当前范围的主动联系；成员用 `/llmchat contact on|off` 修改自己的联系偏好。主动参与旁人话题不等于允许无人输入时联系；这些开关不取消明确委托的提醒。

### 主动联系凭证

主动联系规划只保存真实成员的关注事项、可空的联系提案、下次复核时间和简短决议，不再生成或续写虚构生活。关切跟进需要同一成员的真实对话证据；分享话题与自然闲聊不必编造待办或困扰。参与群聊与无人输入时主动联系使用独立策略，成员联系偏好仍沿用原有账户／成员键；明确委托的提醒不受主动联系开关影响。

新规划使用独立 review 表，提交完整提案、范围策略／上下文版本、稳定摘要与 committed review ref，再经现有机会、原生轮次和发送回执链执行。旧生活与旧 review 只保留历史读取；迁移不重置当日已消耗额度、冷却或成员绑定，不重放旧 wait、claim 和结果未知的发送。规划选择 `contact=null` 不会发送消息。

联系提案可以附带真实证据支持的行动时间窗口，截止时间与运行租约分开保存；认领和取得发送队列许可后都会检查。过期只停止剩余发送，保留已确认前缀与结果未知的状态，不自动重试。修改旧摘要、强化记忆或成员无关的新活动不会延长原窗口或重放旧跟进；相关的新证据可以形成修订。

### 角色与事实记忆

角色设定、外观、自然表达、偏好、真实亲属关系等事实画像继续保留。聊天、提醒和主动联系的准备与送达不再读取或更新五轴关系、模拟情绪、群心情、时段精力或虚构生活，也不会把这些旧状态注入模型。旧表与旧审计仍供历史读取，不把缺少模拟字段当成新轮次的异常。

新事实只由 `memory.worker` 消费真实作者证据并写入画像／事件记忆；批次以记忆自己的 owner revision 认领，记忆写入、证据消费和审计在同一事务提交。遇到 SQLite 写锁时，后台按有上限的退避间隔重试，空闲时也会继续；重试提交会使用同一认领和已有提取结果，不会再次调用模型。插件停止时会取消提取任务并尝试归还认领；若锁持续到补偿结束，启动恢复会重新启用未提交的证据。

聊天、提醒和主动联系均区分当前时间、源消息时间、宿主观察时间与实际应用时间。`Asia/Shanghai` 是策略时区，不冒充成员时区；旧证据缺少时间时保持未知，不用处理日期伪造事件日期。模型只接收受限时间投影与不透明来源引用，完整作者和原始消息标识留在宿主校验链。

事实记忆保留来源和“计划／已发生”的区别；“明天”等相对日期锚定原话时间，记忆强化不会把旧事件变成新事件。没有统一的事实过期时限，时间流逝也不会自动证明事项已经完成。

## 💖 感谢

- [Entari](https://github.com/ArcletProject/Entari)：基于 Satori 协议的 IM 框架
- [Satori 协议](https://satori.js.org/)：跨平台即时消息协议
- [Entari 社区插件](https://pypi.org/search/?q=entari-plugin)：开发者们贡献的插件生态

## 📢 声明

此项目仅用于学习交流，请勿用于非法用途。

## 📄 许可证

本项目使用 [GNU AGPLv3](https://choosealicense.com/licenses/agpl-3.0/) 作为开源许可证。

这意味着你可以运行本项目，并向你的用户提供服务，如后续有对本项目源码的修改，你需要向用户公开修改后的此项目的源码。
