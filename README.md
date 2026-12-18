# BaseAgent

白盒 agent 框架：单任务内核、可回放的工具账本、审批与预算，附带一个带引用的代码 RAG 应用（Project Assistant）。
目标是让一个编码 agent 的每一步都能被检查、回放和计量。

不需要密钥、费用 0 就能看全貌：

- 三分钟演示：[docs/demo.md](docs/demo.md)
- 离线总评测：`python scripts/evaluate_suite.py offline`
- 离线 harness 验收：`uv run baseagent --eval-harness`

<!-- plan/vision: BEGIN -->
## 施工中 / 本分支需求：Agent 看工作区里的图片（`view_image`）

> **状态：已实现，离线验收 V1–V15 通过（2026-12-13）；付费冒烟未跑；未合入 master。** 说明见 [docs/vision.md](docs/vision.md)。V16：新增的 59 个视觉测试在 Windows 本机和干净检出里都通过；本机全量测试有 105 个失败 / 错误，除下面的语料版本外，在分叉点 `de97066` 上同样失败（Docker 假后端、git、文件权限等 Windows 环境问题）；另有 2 个 Project Assistant 用例只因本机检出的 fixture 是 CRLF 换行而失败，同一提交的干净检出里通过。没有本分支引起的回归，但本机达不到「全部测试通过」。`test_retrieval_evaluation` 的 `corpus_version` 检查从本章节写入 README 起就失败，按下文合入后重新绑定。
>
> 2026-12-13 从 `origin/master` `de970665a560be915c6137d9e90e6b86339da4b9` 开分支，实现在另一个会话进行。本分支只做离线验收；付费冒烟需用户单独授权；合入 master 前先问用户。合入后删除本章节，并按惯例重新绑定评测语料版本（本章节改了 README，`questions.json` 的 `corpus_version` 会过期）。

### What / Why

让编码 Agent 能看工作区里的图片（截图、设计稿、测试生成的图表）：新增只读工具 `view_image(path)`，图片以供应商原生的图片块发给模型。默认关闭，用 `--vision` 打开。

用户在对话里直接发图（`/image`、Web 上传）是阶段二，不在本分支。

### 硬约束：图片绝不以文字形式进入上下文

背景：用户以前用 LangChain 连 DeepSeek，图片被转成 base64 后当文字塞进上下文，一张图花了约 10 万 token。图片当文字发时，模型按字符计 token；当原生图片块发时，按尺寸计费（DeepSeek `deepseek-flash` 官方文档：每张图最多 1024 token）。图片块在 HTTP 请求里本身也是 base64 编码，这只是传输格式，服务端会还原成像素，不按文字计费。所以约束是"图片数据只能出现在图片块里"，而不是"请求里不能有 base64"。

1. **只发原生图片块。** 整个系统只有"接图"一步能往请求里放图片数据，而且只产出图片块（OpenAI 兼容的 `image_url`、Anthropic 的 `image`）。消息文字、工具结果 JSON、文本片段里永远不出现图片数据。对话记录、会话库、事件、检查点、录像里只存元数据。
2. **模型不支持就不给，不降级。** 不开 `--vision` 就没有看图工具。供应商因不支持图片返回 400 时报错，绝不改成把图片当文字重发。
3. **发送前检查。** 去掉图片块后，文字部分里的 `data:image/...;base64,` 和超过 4 KB 的连续 base64 串换成"[已省略 N KB base64 数据]"（拦的是用户粘贴或工具输出里的）；最后断言图片数据只在图片块里、文字部分不超过字节预算，不满足就不发请求，本轮以 failed 结束。
4. **图片 token 有上限、可见。** 每次请求最多附最近 4 张图；事件里记录张数和估算 token。
5. **先试探，再对账。** 会话第一次发真图前，先用一张程序生成的小测试图试探一次是否按图片计费；之后每次带图的请求都用 `usage.prompt_tokens` 对账，异常就停下并关闭发图。目的是挡住"中间代理网关把图片偷偷转成文字"这类情况，最坏只损失一次小试探的几千 token。

### 已核实的外部事实（2026-12-12/13）

- DeepSeek 官方 [Vision 文档](https://api-docs.deepseek.com/guides/vision/)：`deepseek-flash` 原生接受图片；`image_url` 支持 base64 data URL 和公网 URL，另有 Files API 的 `file_id`；`detail: "low"` 先缩到 512×512；每张图最多 1024 token；图片可以放在 user / system / tool 消息里，放 assistant 消息返回 400；格式 JPEG / PNG / GIF / WebP，按内容识别；单图上限 32 MiB，每边 8192 像素（一个请求超过 15 张图时降到 4096），请求体上限 48 MiB。
- DeepSeek 官方[首页](https://api-docs.deepseek.com/)只列 `deepseek-flash` 和 `deepseek-v4-pro`；写明仍接受的旧名是 `deepseek-v4-flash`、`deepseek-v4-flash-vision-exp`，没有 `deepseek-chat`。第三方迁移指南称 `deepseek-chat` / `deepseek-reasoner` 已于 2026-07-24 停用（停用前分别路由到 V4 Flash 非思考 / 思考模式）。这一点没有在官方页面直接确认，也没有发请求验证。
- 仓库里默认模型名不一致：10 月录的三个真实 DeepSeek 录像、`llm/deepseek.py:11`、`llm/bounds.py:21` 用 `deepseek-flash`；`main.py:111`、`main.py:1018`、`main.py:1025`、`tbench/harbor_agent.py:122`、`scripts/record_cassettes.py`、`scripts/smoke_real_model.py`、README、`docs/providers.md` 仍写 `deepseek-chat`。**本分支不修**，另议。
- 因为别名路由会变，是否能看图不按模型名单判断，以试探结果为准。

### 影响设计的代码现状（`de97066`）

- `kernel/messages.py` 的 `RawPart` 已能原样保存图片片段，存储格式不用迁移。
- kernel 把工具结果统一 JSON 序列化成字符串写进 tool 消息（`kernel/agent.py:408`、`:434`）。
- 上下文预算按 UTF-8 字节：默认总共 96 KB、单个工具结果 4 KB（`kernel/context.py:53`），而且以最后一条 user 消息为本轮起点（`kernel/context.py:101`）。所以图片不能作为 user 消息写进 `state.messages`（插话 `InboxMiddleware.before_model`，`agent/inbox.py:329`，就是这样中途追加 user 消息的）。
- 请求链路：`project_history` → `ContextPolicy.build`（`agent/agent.py:542`）→ 预留 / 估算 → `model_started` 检查点 → `request_observer` 的 `sent`（`:577`）→ 模型调用 → `scope.model_returned`（`:629`）。
- Anthropic `_payload` 只接受字符串内容（`llm/adapters.py:143`）；OpenAI 兼容 `Model` 原样透传消息（`llm/model.py:91`）。
- `read_file` 按 UTF-8 解码（`tools/workspace.py:181`），后端 `read_bytes` 默认上限 200 KB。
- MCP 工具返回的图片只留类型和 URI（`mcp/client.py:96`）。
- `/side` 的 `RequestTap`（`agent/side.py:79`）保存并复用最近一次发出的请求原文；冷启动渲染 `_render`（`agent/side.py:293`）会把非字符串内容 `json.dumps` 成文字——带图请求进入侧聊时必须先处理。
- 只读 Worker 按 `retry_safe` 拿工具（`agent/workers.py:571`），主 Agent 没有文件工具。
- `--background-jobs` 的接法是开了才注册、才写能力契约（`tools/workspace.py:425`、`:463`，`capabilities/assembly.py:29`），关闭时契约不变。
- 溢出文件在持久会话库旁的 `spill/<会话 id>/`（`agent/spill.py:105`），删除会话时不清理。
- 内置审查器的额外模型调用不计入预算（`docs/permission-classifier.md:80`）；试探请求**不能**照搬，必须计入。

### 实现方案

1. **`view_image` 工具**（新文件 `tools/images.py`）
   - 参数只有 `path`。路径检查沿用 `read_file` 的 `_read_path`，经后端 `read_bytes` 读取，所以工作区限制、受保护路径、Docker 后端都与 `read_file` 一致。
   - 用标准库按文件头识别 PNG / JPEG / GIF / WebP 并读出宽高，不看扩展名、不解码像素。上限：文件 3.75 MB（base64 后不超过 5 MB）、每边 8000 像素。
   - 图片按 sha256 存进会话图片目录：持久会话库时为数据库旁的 `images/<会话 id>/`（与 `spill/` 并列），内存会话用临时目录；读回时校验哈希。
   - 工具结果只有元数据：`{path, sha256, media_type, width, height, bytes}`。标为只读（`READ`）、`retry_safe`。工具说明写明"只有最近 N 次查看的图片会附给你，更早的要看就再调用一次"。
   - 照搬 `--background-jobs`：开了 `--vision` 才注册、才在能力契约写 `vision: true`。只读 Worker 自动拿到，主 Agent 拿不到。
2. **接图**（新文件 `agent/vision.py`，接在 `agent/agent.py:542` 之后）
   - 在本次请求的副本里找出成功的 `view_image` 结果，在那批工具结果之后插一条 user 消息：一行短标签（调用 id、文件路径）加 `image_url` 图片块（data URL）。同一批多张合成一条。
   - 只认 `view_image` 的成功结果，并且只按 sha256 从图片目录取。其它工具返回数据里伪造的字段不起作用。
   - 只附最近 4 张（`--vision-max-images`）。开 `--vision` 时，`ContextPolicy` 的字节预算预留短标签的空间，保证接图后文字部分仍在预算内。
   - 插入只发生在请求副本里，不写进 `state.messages`。
3. **发送前检查**（同一文件）：见硬约束第 3 条。
4. **首次试探**（同一文件）
   - 会话第一次要发真图前，先单独发一次：一张标准库 zlib 生成的 96×96 噪点 PNG（约 27 KB）加一句"回复 OK"。
   - 和正常调用一样记账：`scope.admit_model` / `model_started` / `model_returned`，计入调用次数、token 和 `--budget-cny`，记事件。
   - 判定：`prompt_tokens ≤ 文字字节数 + 2048` 通过；超过判"按文字计费"；`BadRequestError` 判"不支持图片"；没有用量判不通过。传输错误照常抛出，交给现有重试。
   - 不通过：本会话关闭发图，真图一张不发；之后 `view_image` 直接返回错误说明原因；发出 `vision_disabled` 事件，前端打印一行提示。
   - 结果按"供应商 + 接口地址 + 模型 + detail 设置"记在会话元数据里；同一进程里的 Worker 共用，不重复试探。
5. **发送后对账**（`agent/agent.py:629` 附近）
   - 带图请求返回后检查 `prompt_tokens ≤ 文字字节数 + 图片张数 × 单图上限 + 余量`（余量覆盖每条消息的模板开销）。
   - 单图上限：DeepSeek 官方接口用文档的 1024，其它默认 4096，`--image-token-cap` 可改。要抓的是十几倍的异常，所以上限放宽。
   - 超出：用量照常入账，本会话关闭发图，本轮以 `failed` 结束，错误信息写明"供应商把图片按文字计费：prompt_tokens X，上限 Y"。不新增 `RunStatus`。
6. **适配器**
   - Anthropic（`llm/adapters.py:138`）：user 消息允许片段列表；`image_url` 的 data URL 转成 `{"type": "image", "source": {"type": "base64", "media_type": ..., "data": ...}}`；tool_result 块在前、图片块在后合进同一条 user 消息（现有合并逻辑保证顺序）；其它片段类型报 `BadRequestError`。无图时请求逐字节不变。
   - OpenAI 兼容（含 DeepSeek）：不改，原样透传；`--image-detail low` 时图片块加 `detail: "low"`。
7. **配套**
   - 录像（`testing/cassette.py`）：录制和请求哈希里把 data URL 换成 `sha256:<哈希>`；旧录像不受影响。
   - 侧聊（`agent/side.py`）：复用的请求和冷启动渲染里，图片块都换成"[图片：路径，侧聊不附图]"。
   - CLI / 配置（`main.py`、`config.py`）：`--vision`、`--vision-max-images`（默认 4）、`--image-detail auto|low`、`--image-token-cap` 及对应 `run.*`；设置写进会话元数据（参照 `spill_config`）和运行时契约，续跑改了会提示。
   - 事件：`vision_probe`、`images_attached`、`vision_disabled`，只记张数、估算 token、判定结果，不记图片内容。
   - 文档：新增 `docs/vision.md`，更新 README 状态表、`docs/providers.md`、`docs/reference.md`、ROADMAP。

### 改动边界

- **会动：** 新增 `tools/images.py`、`agent/vision.py`、四个测试文件、`scripts/vision_smoke.py`、`docs/vision.md`；修改 `tools/workspace.py`、`capabilities/assembly.py`、`agent/agent.py`、`agent/side.py`、`llm/adapters.py`（仅 Anthropic）、`testing/cassette.py`、`main.py`、`config.py` 和上面列的文档。
- **保证不变：** `kernel/` 一行不动；关闭 `--vision` 时工具列表、能力契约、请求、事件逐字节不变；`read_file` 行为不变。
- **明确不做：**
  - 用户在对话里发图（阶段二）。
  - 缩放 / 转码；不引入 Pillow，图太大直接报错。
  - 公网 URL、DeepSeek Files API 等其它传图方式；只用图片块里的 data URL。
  - MCP 工具返回的图片（仍只留类型和 URI）。
  - `--vision` 与 `--preauthorize-model`、`--estimate-model` 同时使用：直接报参数错误（试探请求的预留 / 估算第一版不做）。
  - Chainlit 界面、TUI / Web 缩略图、不经 CLI 的 kernel 单任务循环。
  - 删除会话时清理图片目录（溢出文件现在也不清理，一起另列待办）。
  - 默认模型名 `deepseek-chat` 的修正。

### Done：可离线证伪的验收标准

全部用脚本模型离线跑。新增测试文件：`test_vision_images.py`（识别、存储、工具）、`test_vision_request.py`（接图、检查、试探、对账）、`test_vision_adapters.py`（适配器、录像、侧聊）、`test_vision_cli.py`（参数、契约、端到端）。

- **V1｜关闭时不变。** 不开 `--vision` 时，一次性任务、连续对话、Worker 三种情况下工具列表、能力契约、发给模型的请求和事件都与现在逐字节一致。
- **V2｜图片不以文字进上下文（核心）。** 2 MB PNG 走完整流程：最终请求去掉图片块后没有 `data:image`、没有 ≥ 4 KB 的 base64 串、文字不超预算；图片数据只出现在图片块里；会话库文件、事件、检查点、溢出目录里搜不到这张图的 base64 片段。
- **V3｜格式识别。** 四种格式宽高正确；扩展名造假按文件头识别；SVG / BMP / PDF / 文本 / 截断文件被拒（`invalid_arguments`）；超 3.75 MB 或超 8000 像素报 `limit_exceeded`。
- **V4｜路径安全。** 越出工作区、`..`、符号链接逃逸、受保护路径与 `read_file` 报同样的错；假 Docker 后端能经后端读到。
- **V5｜只认真的看图结果。** 其它工具（含模拟的 MCP 结果）在返回数据里伪造 sha256 不会接图；失败的 `view_image` 不接图。
- **V6｜接图位置和数量。** 图片消息紧跟那批工具结果；一批三张合成一条；连看 6 张只附最近 4 张。
- **V7｜粘贴的 base64。** 开 `--vision` 时用户消息里的 data URL / 10 KB base64 被换成占位；关闭时原样。
- **V8｜试探。** 正常计费→通过，同会话和同进程 Worker 不再试探；`prompt_tokens` 2 万→判为按文字计费，且脚本模型从头到尾没收到真图；400→判为不支持；无用量→不通过；试探计入调用次数和 token。
- **V9｜对账。** 真图请求返回虚高的 `prompt_tokens`→本轮 `failed`，错误信息含实际值和上限，发图关闭，用量照常入账。
- **V10｜续跑。** 新进程续跑后图片目录里的图照样接上；图片文件被改动（哈希不符）不接；开着 `--vision` 的未完成回合不带它续跑→提示配置变化。
- **V11｜Anthropic 适配器。** tool_result 在前、图片块在后；媒体类型正确；无图时请求逐字节不变。
- **V12｜OpenAI 兼容 / 流式。** 图片块原样透传；`--image-detail low` 生效；流式和非流式请求一致。
- **V13｜录像。** 新录像里是 sha256 占位而不是 base64；回放严格匹配；已有录像照常回放。
- **V14｜侧聊。** 有图的回合之后开 `/side`，请求里没有图片块，也没有 base64 文字。
- **V15｜工具归属。** 只读 Worker 有 `view_image`，主 Agent 没有。
- **V16｜全量回归。** 全部测试通过（`uv run pytest -q`），`git diff --check` 通过。

**付费冒烟（另需用户授权）：** `scripts/vision_smoke.py --yes-spend-money`，用 `deepseek-flash`，最多 4 次请求，带 `--budget-cny` 上限。通过标准：试探通过；同一问题带图比不带图多出的 token ≤ 1024；模型答对图里的内容（标准库生成左红右蓝的图，问左半边颜色）。

### 开发约定

- 在本分支开发，小步提交，提交信息沿用 `领域: 描述` 格式并带 `Assisted-by: Cindy (https://cindy.app)`；推送本分支，不 force-push，不合入 master。
- 第一步先写 V1、V2 的测试，确保"关闭时不变"和"图片不以文字进上下文"从一开始就被守住。
<!-- plan/vision: END -->

## 状态

### 已交付（master，离线测试覆盖）

| 能力 | 要点 | 文档 |
| --- | --- | --- |
| 单任务内核与持久会话 | SQLite 检查点、工具账本（`pending → running → completed`）、中断后保守恢复与人工对账、步数 / 模型调用 / 工具调用 / token / 时长预算 | [参考手册](docs/reference.md) |
| 一次性任务与连续对话 | `baseagent "task"` 一次性；不带任务进入连续对话；`/status`、`/continue [N]`、`Ctrl+C` 只取消当前轮 | 下文「快速上手」 |
| 插话与统一收件箱 | Agent 回复中可以继续输入：普通一行在下一次模型调用前送达本轮（只在整批工具调用都有结果之后），`/queue <text>` 排到下一轮；本轮结束时没送达的自动作为下一轮，输入不会丢。开启 `--background-jobs` 的适用本地 `run_command` 在本 Agent 收到用户 steer、命令已运行 1 秒后，可将同一个进程提前交给后台，不等原超时；整批工具结果齐备后才送达插话，不重启命令。`/queue`、`/tell` 与其他来源通知不触发此交接；普通主线输入不自动转向 subagent。subagent 结果、`/tell`、后台任务通知走同一个收件箱；未送达的内容随会话保存。终端 CLI 在后台线程跑回合、继续读输入，审批时下一行就是回答（`y` 允许；`n`/回车拒绝；其它文字拒绝并作为插话交给 Agent）。管道输入保持逐行顺序执行 | [docs/inbox.md](docs/inbox.md) |
| Agent + 按需 subagent | 连续对话默认：Agent 自己读写、跑命令（按入口授权），需要并行或隔离时派后台 subagent（子 agent），立刻拿回 id 继续干活，结果自动推送；`--max-workers` 默认 2，只读 subagent 可并行，同一时间只有一个写入者（Agent 自己也算），subagent 不能再派一层。`--no-main-agent` 是不能派工的单 Agent；`--main-agent` 是旧的只派工主 Agent（兼容保留，不推荐）。Agent 和当轮 subagent 共用步数、模型调用和可选的 `--budget-cny`；续跑不清零，恢复不出已用额度则拒绝。CNY 是软上限，在途请求可能超支。 | [docs/router_worker.md](docs/router_worker.md) |
| 三个对话前端 | `--ui cli\|tui\|web`，共用同一层会话和事件；Web 一个进程一个会话 | [docs/ui.md](docs/ui.md) |
| 连续对话默认流式 | 支持流式的供应商上，CLI / TUI / Web 连续对话默认边生成边显示，不必加 `--stream`；一次性任务仍要显式 `--stream`；Anthropic 当前整段到达，开始时说明一次；中途取消不当终稿，已看见的文字作为「已中断、未完成」留下。已做离线验收，未跑付费 API。 | [docs/ui.md「流式回复」](docs/ui.md#流式回复) |
| 侧聊 `/side` | `/side <问题>` 开独立侧聊，答案不回写主线；`/side-stop`、`/side-retry`、`/side-end` | [docs/side.md](docs/side.md) |
| 权限与审批 | `--mode read-only\|edit\|full`；`full` 下命令类工具默认先询问，`--auto-approve` 关闭；`--tool-policy` 只能再收紧；审批绑定单次调用 | 下文「权限与审批」 |
| 命令级规则 | `--tool-policy` 条件规则支持 `argv_prefix`（如允许 `git status`、询问 `git push`、拒绝 `rm`）；可选 `"precedence": "strictest"`（deny > ask > allow）；放行 shell / 解释器前缀会告警。前缀规则只是弱黑名单，建议默认 `ask` / `deny` | [docs/command_rules.md](docs/command_rules.md) |
| 工具属性与关键路径保护 | 每个工具标注 `read_only` / `destructive` / `idempotent` / `open_world`，`--tool-policy` 可按属性设 `ask` / `deny`（如所有破坏性工具都要询问）；MCP 服务器自带的提示不放宽权限。内置的关键路径保护始终生效，拒绝删除磁盘根、工作区根、家目录、`.git`、`.baseagent` 的命令（argv 层面的尽力检查，不是沙箱） | [docs/tool_annotations.md](docs/tool_annotations.md) |
| OS 沙箱 | `--sandbox read-only\|workspace-write`（默认 `off`）：命令只能写工作区和临时目录，保护路径只读，默认断网（`--sandbox-network` 打开）；macOS `sandbox-exec`、Linux `bwrap`，**只做了单元测试，未在真机验证**；原生 Windows 不支持。不可用时退出码 3，不会退回不受限执行 | [docs/sandbox.md](docs/sandbox.md) |
| 后台任务 | `--background-jobs`（默认关闭，需 `--allow-command`）增加 `start_job` / `job_list` / `job_output` / `job_kill` / `job_wait` / `job_settle`；任务不随轮次结束或取消而终止；可打断地安静等待一个任务并按负责人接回结果（[docs/job_wait.md](docs/job_wait.md)）；`run_command` 超时转为后台任务而不是被杀；重启后可查到以前的任务（防 PID 复用）；`keep_running=true` 的任务在退出后继续运行；可在 OS 沙箱里运行；仅 LocalBackend | [docs/background_jobs.md](docs/background_jobs.md) |
| 看图（`view_image`） | `--vision`（默认关闭）增加只读工具 `view_image`：PNG / JPEG / GIF / WebP（≤ 3.75 MB、每边 ≤ 8000 像素）以供应商原生图片块发送，绝不当文字进上下文；只附最近 4 张（`--vision-max-images`）；会话首次发真图前用一张小图试探计费，之后每个带图请求按 `prompt_tokens` 对账，异常即关闭发图；会话库、事件、录像里只有元数据。关闭时请求与事件逐字节不变。只读 Worker 有，主 Agent 没有；对话里直接发图尚未支持 | [docs/vision.md](docs/vision.md) |
| 检查点与撤销 | 每轮一个文件快照；`/checkpoints`、`/undo`、`/rewind N`；只撤文件工具的写入，撤不回命令 | [docs/checkpoints.md](docs/checkpoints.md) |
| 多文件原子补丁 | `apply_patch` 一次最多 50 个文件，全有或全无，失败按快照回滚 | [docs/patch.md](docs/patch.md) |
| 机器可读输出 | 一次性任务和 `--resume` 支持 `--output-format json\|jsonl`，`schema_version` 1 | [docs/output.md](docs/output.md) |
| 项目规则文件 | 根目录 `AGENTS.md` 作为参考数据交给模型；单文件 20 KB、合计 40 KB，超出截断；不读 `CLAUDE.md`；`--no-project-rules` 关闭 | [参考手册](docs/reference.md) |
| MCP 客户端 | 只支持 stdio 和工具调用（`initialize` / `tools/list` / `tools/call`），默认关闭；有副作用的 MCP 工具每次审批；项目 `.mcp.json` 首次使用要确认信任 | [docs/mcp.md](docs/mcp.md) |
| 上下文管理 | 超大工具结果溢出到会话文件（默认开）；接近窗口上限时确定性摘要旧轮次，不调用模型 | [参考手册](docs/reference.md) |
| Watchdog | 任务级停滞 / 重复 / 预算 / 超时巡检，默认关闭 | [docs/watchdog.md](docs/watchdog.md) |
| HarnessKnight 适配层 | 可选的外部安全审查服务，默认关闭 | 下文「安全边界」 |
| Docker 沙箱 | CLI `--backend docker`：一次运行一个容器（对话的各轮和 Worker 共用），命令和文件读写都在容器里；默认断网，工作区挂到 `/workspace`。Docker 起不来时调用模型前退出码 3，不会退回 local。默认仍是 LocalBackend，它不是沙箱。离线测试用假 Docker，真实冒烟尚未跑。 | [docs/docker_backend.md](docs/docker_backend.md) |
| Harbor / Terminal-Bench 官方接入 | Harbor 0.26.0 外部 agent + ExecBackend；容器生命周期与评分由 Harbor 管理；固定 18 题 id。假环境与离线故障回归已验，真 Docker fixture、完整 dry-run 和真实成绩仍未验证。 | [docs/terminal_bench.md](docs/terminal_bench.md) |
| Project Assistant（代码 RAG） | 文档 / 代码入库、带 `path:start-end` 引用的检索；默认 vector + BM25 混合检索，rerank 默认关闭 | [应用说明](applications/project_assistant/README.md) |

### 只有离线管道，没有真实结果

| 项目 | 已有 | 没有 |
| --- | --- | --- |
| 看图（`--vision`） | 离线验收 V1–V15（脚本模型、假 Anthropic 负载、录像）；`scripts/vision_smoke.py` | 真实 DeepSeek 冒烟（需授权付费） |
| 流式输出、并行只读工具 | 连续对话默认流式（OpenAI 兼容 / DeepSeek；Anthropic 整段到达并说明），一次性任务仍要 `--stream`；`--parallel-readonly-tools`；离线测试和本机假供应商 | 付费冒烟、真实首字延迟 |
| Trigger（定时 / 文件变化唤醒 Worker） | 库 + `scripts/demo_triggers.py` | CLI 入口 |
| 生成答案质量 | 分层打分管道，用合成答案验证 | 真实模型 80 题结果 |
| Terminal-Bench | `--synthetic` 为合成报告；`--fixture` 走 Harbor；`--fixture --backend docker` 保留独立的本地 CLI 容器链路冒烟（默认假 Docker）。两条 fixture 的真 Docker 路径均未实测 | 真实子集成绩、真 Docker fixture 与完整 dry-run |

## 评测数据

| 项目 | 结果 | 样本与条件 | 来源 |
| --- | --- | --- | --- |
| 检索 hybrid MRR | 0.845（vector 0.678，BM25 0.759） | 80 题集的 test 划分，28 道可答题；参数在 tune 划分上选定；2026-10-21，当时的语料 | [报告](applications/project_assistant/evaluation/reports/bailian-80q-summary-2026-10-21.md) |
| 受控 coding 任务成功率 | 改动前 2/3 → 改动后 5/5 | 同一个夹具任务；qwen-plus 录像，改动前 3 次、改动后 5 次；2026-11-02 | [报告](docs/reports/m1_coding_comparison-20261102T111829Z-b21f9bdd6a3745a4b572a5e3dcf309e1.md) |
| 该任务平均总 token | 80780 → 36185.4（−55.2%） | 同上；改动后平均约 0.030 元/次 | 同上 |
| 离线 harness 场景 | 6/6 | 脚本化模型，测的是框架机制，不是模型能力 | `baseagent --eval-harness` |

检索各模式（test 划分，只计可答题）：

| 模式 | R@1 | R@5 | MRR |
| --- | ---: | ---: | ---: |
| vector | 0.378 | 0.710 | 0.678 |
| BM25 | 0.407 | 0.734 | 0.759 |
| hybrid（默认） | 0.567 | 0.782 | 0.845 |
| hybrid + qwen3-rerank | 0.583 | 0.770 | 0.857 |

真实 80 题生成质量、Terminal-Bench 真实子集，以及流式 / 并行 / 主 Agent 对话的付费冒烟都还没跑。付费命令要单独授权并带 `--budget-cny` 上限，见 [docs/eval.md](docs/eval.md)。

## 失败与取舍

- rerank 默认关闭：MRR 只高约 0.012，R@5 反而从 0.782 降到 0.770，每次查询多约 1.4 万 token。
- MRR 只说明找到了证据，不说明答对了；生成质量只验证过打分管道。
- coding 数字来自一个受控夹具任务的少量录像，不代表通用编码能力。
- LocalBackend（默认）不是沙箱。需要隔离时用 `--backend docker`：默认断网，工作区挂到 `/workspace`；它是容器不是虚拟机（共享内核），工作区是 bind mount，命令对工作区的改动 `/undo` 撤不回，MCP 服务器仍在宿主上跑。Docker 起不来不会退回 local，退出码 3。真实 Docker 冒烟尚未跑，见 [docs/docker_backend.md](docs/docker_backend.md)。
- `/undo` 只撤文件工具的写入，撤不回命令的副作用。
- `--budget-cny` 是软上限：一次已放行的请求返回后可能把总额推过上限，这部分照样计费；`/continue` 和 `--resume` 不会清零或自动提高金额上限。
- Watchdog 的停滞规则只把写入和验证命令算作进展，只读任务可能被提前停止（见「安全边界」）。

## 快速上手

### 1. 安装

需要 Python `>=3.12`。推荐 [uv](https://docs.astral.sh/uv/)（仓库含 `uv.lock`）：

```bash
git clone https://github.com/TinyPandar/BaseAgent.git && cd BaseAgent
uv sync                     # 核心依赖
uv sync --extra frontends   # 可选：TUI + Web 两个对话前端（也可分别 --extra tui / --extra web）
uv sync --extra ui          # 可选：Chainlit 浏览器界面
```

也可用 venv：`python3 -m venv .venv && .venv/bin/python -m pip install -e .`。Windows 下把 `.venv/bin/python` 换成 `.\.venv\Scripts\python.exe`。

### 2. 配置模型

在仓库根目录建 `.env`（已被 `.gitignore` 忽略）：

```dotenv
DEEPSEEK_API_KEY=你的密钥
DEEPSEEK_BASE_URL=https://api.deepseek.com
# DEEPSEEK_MODEL=deepseek-chat
```

也可以用 `BASEAGENT_LLM_BASE_URL`、`BASEAGENT_LLM_API_KEY`、`BASEAGENT_LLM_MODEL` 指定任意 OpenAI 兼容模型；设置任一 `BASEAGENT_LLM_*` 后不再混用 DEEPSEEK 凭据，`BASEAGENT_LLM_EXTRA_BODY` 可传 JSON 对象。

| 变量 | 说明 |
| --- | --- |
| `DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` | 使用 DeepSeek 配置时必需 |
| `DEEPSEEK_MODEL` | 默认 `deepseek-chat`；`--model` 优先 |
| `OPENAI_API_KEY` | RAG embedding 凭据回退项（`RAG_EMBEDDING_API_KEY` 优先）；`--mock-embedding` 时不需要 |
| `RAG_EMBEDDING_PROVIDER` / `RAG_EMBEDDING_MODEL` | 默认 `openai` / `text-embedding-3-small` |
| `RAG_INDEX_DIR` / `RAG_COLLECTION_NAME` | 默认 `.baseagent/rag_index` / `baseagent_docs` |
| `BASEAGENT_CASSETTE_MODE` | 测试用，默认 `replay` |

CLI 和 `python -m applications.project_assistant` 会加载 `.env`；`scripts/build_knowledge_base.py`、`scripts/query_knowledge_base.py` 只读进程环境变量。

Anthropic：`--provider anthropic`（或配置 `run.provider`），只读 `ANTHROPIC_API_KEY`（必需）、`ANTHROPIC_BASE_URL`、`ANTHROPIC_MODEL`（默认 `claude-opus-5-5`），不会混用其它供应商的凭据；`--thinking` / `--effort` 只对它生效，思考块随会话保存并原样回传；`--stream` 暂不支持（连续对话里回复整段出现，开始时说明一次）。**目前只有离线测试，真实 API 尚未验证**（`scripts/anthropic_smoke.py --yes-spend-money`，需要密钥，最多 3 次请求）。见 [docs/providers.md](docs/providers.md)。

### 3. 不需要密钥的命令

```bash
uv run baseagent --list-tool-packages
uv run baseagent --eval-harness          # 六个脚本化场景，临时工作区里跑
python -B scripts/demo_offline.py        # 假模型走真实 harness：流式、审批、恢复
python -B scripts/demo_duplex.py         # 假模型演示默认 Agent 派两个后台 subagent
```

### 4. 一次性任务

```bash
uv run baseagent "Explain the project structure" --root .                    # 默认只读
uv run baseagent "Fix the failing test and verify it" --root . --mode full   # 允许写文件和跑命令；命令先询问，一次性任务会停在第一条命令
uv run baseagent "Fix the failing test and verify it" --root . --mode full --auto-approve   # 命令不询问（以前的行为）
uv run baseagent "Explain the project structure" --root . --output-format json
uv run baseagent "Fix the failing test" --root . --mode full --auto-approve --backend docker
# 命令和文件读写在容器里，默认断网；先 docker pull python:3.12-slim
# Docker 不在或缺镜像时退出码 3，不会退回 local
```

默认上限：8 步、8 次模型调用、32 次工具调用。撞上限后用 `baseagent --session ID --resume --max-steps 32 --max-model-calls 32` 接着做，已用计数不清零。会话默认存在 `.baseagent/sessions.sqlite3`（`--db` 可改）。

### 5. 连续对话

```bash
uv run baseagent --root . --mode edit                          # 终端逐行对话
uv run --extra tui baseagent --ui tui --root . --session demo  # 终端界面
uv run --extra web baseagent --ui web --root . --session demo  # http://127.0.0.1:8765/，非本机地址必须带 --token
```

- 默认上限放宽到 16 步、16 次模型调用，剩 2 步时提示模型收尾；显式参数或 `--config` 优先。
- 支持流式的供应商上，回复默认边生成边显示，不必加 `--stream`；`--no-stream` 关闭。中途停下时，已看见的文字作为「已中断、未完成」留下。细节见 [docs/ui.md「流式回复」](docs/ui.md#流式回复)。
- 撞上限时输入 `/continue [N]` 在对话里提高本轮步数和模型调用上限，已用计数不清零、已完成的工具调用不重做；`--budget-cny` 不会因此清零或提高。
- 常用命令：`/status`、`/wait`、`/cancel <id|all>`、`/tell <id> <text>`、`/checkpoints`、`/undo`、`/rewind N`、`/exit`；侧聊 `/side <问题>`、`/side-stop`、`/side-retry`、`/side-end`（见 [docs/side.md](docs/side.md)）。
- 默认是能干活的 Agent：它自己读文件、改代码、跑命令（按 `--mode` / `--allow-write` / `--allow-command` / `--tool-policy` 授权），需要并行或隔离时再派后台 subagent（子 agent），不等它结束就继续，结果自动推送回对话。subagent 默认只拿只读工具，明确需要修改时才允许写入；同一时间只有一个写入者（Agent 自己也算）。Agent 这一轮和它派出的 subagent 共用步数、模型调用和可选的 `--budget-cny`；续跑沿用已花金额。`--no-main-agent` 是不能派 subagent 的单 Agent；`--main-agent` 是旧的只派工主 Agent，仅为兼容保留。完整规则见 [参考手册](docs/reference.md#共享预算) 和 [Agent 与 subagent](docs/router_worker.md)。
- `--session` 可以在三个前端之间接着用；连续对话也可以加 `--backend docker`。

完整行为（Worker 推送、检查点、MCP 首次信任、`AGENTS.md`、模型重试、时间戳约定）见 [参考手册](docs/reference.md)。

### 6. Project Assistant 离线演示

```bash
.venv/bin/python -B scripts/demo_knowledge_search.py
.venv/bin/python -B scripts/build_knowledge_base.py --mock-embedding
.venv/bin/python -B scripts/query_knowledge_base.py "kernel architecture" --mock-embedding
```

mock embedding 只验证流程，不代表检索质量。

## 权限与审批

`--mode` 是现有权限标志的简写，用于一次性任务、`--resume` 和三个对话前端；不传时等同 `read-only`。

| `--mode` | 等价标志 | 模型能看到的写 / 命令工具 |
| --- | --- | --- |
| `read-only` | （默认） | 无；读、`grep` / `glob`、`git_diff`、`git_status`、计划和记忆工具照常可用 |
| `edit` | `--allow-write` | `write_file`、`edit_file`、`apply_patch` |
| `full` | `--allow-write --allow-command`，外加"命令先询问" | 再加 `run_command`、`verify_command`；**这些命令类工具（同时是 destructive 和 open_world 的工具，含 `start_job` 和非只读 MCP 工具）默认先询问**，文件工具、`job_kill` 仍自动执行；`--auto-approve` 恢复不询问。LocalBackend 下 stderr 警告命令不在沙箱里，`/undo` 撤不回命令造成的改动；`--backend docker` 下改为说明命令在容器里、网络是否开启 |

- 未开启的工具不出现在发给模型的工具列表里，硬调用也会返回 `permission_denied`。`publish_memory` / `withdraw_memory` 另由 `--allow-memory-publish` 控制。
- 显式的 `--allow-write` / `--no-allow-write` 等标志与 `--mode` 矛盾时报错（退出码 2）。
- **`--mode full` 的命令默认询问**（见上表），一次性任务停在审批时会打印可直接复制的批准命令，JSON 输出带 `approval_hint`；`--tool-policy` 里对某个命令工具显式 `allow`（或命中的 `argv_prefix` 允许规则）会免去询问，`deny` 始终生效。**注意：** 显式写 `--allow-write --allow-command` 而不用 `--mode full` 时**不会**默认询问。改动前开始、尚未完成的 full 模式回合续跑时会提示配置已变化：加 `--auto-approve` 照旧，或 `--accept-config-changes` 接受新规则。见 [docs/tool_annotations.md](docs/tool_annotations.md)。
- **CLI / TUI / Web 下写文件默认不审批。** 要逐次批准，用 `--tool-policy` 把对应工具设为 `ask`；策略按工具名精确匹配，要拦住全部写入必须同时列出 `write_file`、`edit_file`、`apply_patch`。`--tool-policy` 只能收紧，写 `allow` 打不开 `--mode` 没给的能力。`--backend docker` 下 `--mode` 和 `--tool-policy` 的含义不变，docker 不放宽任何权限，只是命令和文件操作在容器里执行，见 [docs/docker_backend.md](docs/docker_backend.md)。
- 审批绑定调用 ID、轮次、工具名和参数原文、策略指纹；批准不会授予工作区没开的能力。
- **例外：Chainlit 界面**（`uv run --extra ui baseagent-ui`，默认端口 8000）启动时自动生成策略，写入、编辑、`apply_patch` 和命令每次都要点「允许」。它每条消息跑一次性 CLI，没有主 Agent / Worker 和 `/continue`，也不能传 `--mode`、`--tool-policy`、`--watchdog`、`--harness-url`。

## 机器可读输出

一次性任务和 `--resume` 可用 `--output-format json`（结束时 stdout 只有一个对象：`status`、`final_answer`、`error`、`session_id`、`usage`、`exit_code`、`pending_approval`、`schema_version`）或 `jsonl`（每行一个元数据事件，最后一行 `type: "result"`）。日志、trace 和 Worker 输出都走 stderr。退出码：`0` 本轮完成，`1` 未完成或会话错误，`2` 参数错误，`130` 被中断，`3` 是 `--backend docker` 起不来（调用模型之前，不会退回 local）。`--backend docker` 时结果多一个 `backend` 对象（jsonl 另有一行 `backend_ready`），没有这个键就是 local。对话模式和其他运维操作带这个参数会报错。字段和版本规则见 [docs/output.md](docs/output.md)。

```bash
baseagent --root . --mode edit --output-format json "Rename the helper"
baseagent --session S --resume --output-format jsonl | jq -c 'select(.type == "result") | .data.status'
```

## 安全边界

- **LocalBackend（默认）不是沙箱**：开了 `--allow-command`，命令就有当前系统账户的全部文件和网络权限。只在可信的任务和工作区里开启。
- **`--backend docker`**：一次运行一个容器，默认断网，工作区挂到 `/workspace`。Docker 起不来时退出码 3，不会退回 local。容器与宿主共享内核；工作区是 bind mount，命令改动 `/undo` 撤不回；MCP 服务器仍在宿主上跑。真实冒烟尚未跑。见 [docs/docker_backend.md](docs/docker_backend.md)。

| 组件 | 管什么 | 时机 | 默认 |
| --- | --- | --- | --- |
| Watchdog（内置） | 跨步骤的停滞、重复、预算、超时 | 先给提示，超限后以 `aborted_by_watchdog` 结束 | 关闭；`--watchdog` 打开，阈值见 [docs/watchdog.md](docs/watchdog.md) |
| HarnessKnight（外部服务，可选） | 单次提示 / 工具调用的安全判定 ALLOW / REVIEW / BLOCK | 工具进入账本之前；REVIEW 转为逐次审批；提示被 BLOCK 时不发模型请求 | 关闭；`--harness-url URL` 打开，`--harness-fail-mode` 默认 `closed`（服务不可用即拦截），`--harness-timeout` 默认 3 秒；需要鉴权时设 `HARNESS_API_TOKEN` |

两者职责不同、互不依赖：Watchdog 只读取 HarnessKnight 留下的决策计数，没有 HarnessKnight 也能用。

作用范围：两者都作用于一次性任务、连续对话的 Agent（默认模式、`--no-main-agent` 或旧的 `--main-agent`）和它派出的每个 subagent（subagent 继承入口的中间件、审批策略和 Watchdog 设置）；这条路径目前没有专门测试。

- Watchdog 按会话计数：每个 Worker 的 `--watchdog-max-*` 单独计算，不是整轮总额。
- 停滞规则只把写入（`write_file` / `edit_file` / `apply_patch`）和 `verify_command` 算作进展；只读 subagent、旧主 Agent（`--main-agent`），以及连续只读不写的 Agent，连续 5 步没有这两类调用会被停止（默认 Agent 自己写入就照常算进展，规则本身没变）。只读任务请设 `--watchdog-stall-abort-steps 0`。
- HarnessKnight 对 Worker 的调用判 REVIEW 时，Worker 进入等待审批，在对话里逐条确认。

## 库接口

内核 `iter_agent(model, state, *, tools, ...)` 只依赖标准库和 `jsonschema`；`run_agent(...)` 在其上提供持久化、审批、预算和完成门槛。模型适配器有 `OpenAICompatModel` 和 `AnthropicModel`，`CassetteModel` 提供严格的录制 / 回放。

```python
from baseagent.agent import KernelState, iter_agent
from baseagent.kernel import ToolRegistry

class Model:
    def complete(self, messages, tools):
        return {"content": "done"}

state = KernelState(messages=[{"role": "user", "content": "Say done."}])
for event in iter_agent(Model(), state, tools=ToolRegistry()):
    print(event.type)
print(state.status, state.final_answer)
```

适配器、重试与限流、录制回放、子任务、事件日志、取消、完成门槛、会话记忆、工具策略规则和 `WorkspaceBackend` 协议见 [参考手册](docs/reference.md)；模块地图和路线见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 文档索引

| 主题 | 文档 |
| --- | --- |
| 完整行为契约、默认值与限制 | [docs/reference.md](docs/reference.md) |
| Agent 与 subagent（含旧主 Agent 模式） | [docs/router_worker.md](docs/router_worker.md) |
| TUI / Web 前端 | [docs/ui.md](docs/ui.md) |
| 可打断等待、接回后台任务 | [docs/job_wait.md](docs/job_wait.md) |
| 看工作区图片（`--vision`） | [docs/vision.md](docs/vision.md) |
| 检查点与撤销 | [docs/checkpoints.md](docs/checkpoints.md) |
| `apply_patch` | [docs/patch.md](docs/patch.md) |
| JSON / JSONL 输出 | [docs/output.md](docs/output.md) |
| MCP | [docs/mcp.md](docs/mcp.md) |
| 流式与并行 | [docs/async_react_streaming.md](docs/async_react_streaming.md) |
| Watchdog | [docs/watchdog.md](docs/watchdog.md) |
| Trigger | [docs/triggers.md](docs/triggers.md) |
| Docker 沙箱 / `--backend docker` | [docs/docker_backend.md](docs/docker_backend.md) |
| 评测入口 | [docs/eval.md](docs/eval.md) |
| Terminal-Bench | [docs/terminal_bench.md](docs/terminal_bench.md) |
| Project Assistant | [applications/project_assistant/README.md](applications/project_assistant/README.md) |
| 架构与路线 | [ARCHITECTURE.md](ARCHITECTURE.md) |

## 运行测试

测试不需要密钥，不联网。全量用 pytest（`uv sync` 默认装上 dev 依赖组里的 pytest）：有 9 个模块用了 pytest 的 fixture，`unittest` 加载不了它们；其余用 `unittest` 写的模块 pytest 也照常运行。

```bash
.venv/bin/python -B -m pytest tests -q                                     # 全量
.venv/bin/python -B -m unittest discover -s tests -p "test_kernel*.py" -v  # 内核
.venv/bin/python -B -m unittest discover -s tests -p "test_rag*.py" -v     # RAG
```

`unittest discover` 仍能跑用 `unittest` 写的模块，但会把那 9 个 pytest 模块报成导入失败，不能当全量。两种跑法都不会写真实的 MCP 信任库（`tests/config_isolation.py`）。
