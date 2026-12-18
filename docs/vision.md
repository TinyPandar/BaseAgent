# 看工作区里的图片（`--vision` / `view_image`）

开启 `--vision` 后，Agent 多一个只读工具 `view_image(path)`，可以看工作区里的截图、设计稿、测试生成的图表。图片以供应商**原生的图片块**发给模型，绝不当文字塞进上下文。默认关闭；关闭时工具列表、能力契约、请求和事件与没有这个功能时逐字节一致。

```bash
baseagent --vision "看一下 docs/images/flow.png，说说流程图有几个分支"
baseagent --vision --image-detail low --vision-max-images 2      # 连续对话
```

用户在对话里直接发图（`/image`、Web 上传）尚未支持。

## 为什么要这么严

把图片 base64 后当文字发，模型按字符计 token：一张截图能花掉约 10 万 token。当原生图片块发，按尺寸计费（DeepSeek `deepseek-flash` 官方文档：每张最多 1024 token）。图片块在 HTTP 请求里本身也是 base64，这只是传输格式，服务端会还原成像素。所以规则是**图片数据只能出现在图片块里**，而不是"请求里不能有 base64"。

## 工具

| 项目 | 行为 |
| --- | --- |
| 参数 | 只有 `path`。路径检查与 `read_file` 相同：越出工作区、`..`、符号链接逃逸、`.git` / `.env` / 会话库等受保护路径给出同样的错误；经工作区后端读取，Docker 后端同样适用 |
| 格式 | PNG / JPEG / GIF / WebP，按文件头识别并读出宽高，不看扩展名、不解码像素；SVG、BMP、PDF、文本、截断文件报 `invalid_arguments` |
| 上限 | 文件 3.75 MB（base64 后不超过 5 MB）、每边 8000 像素，超出报 `limit_exceeded`；不缩放、不转码（不依赖 Pillow），图太大请先自行缩小 |
| 结果 | 只有元数据：`{path, sha256, media_type, width, height, bytes}`；只读（`READ`）、`retry_safe` |
| 存储 | 图片按 sha256 存在会话图片目录：持久会话库旁的 `images/<会话 id>/`（与 `spill/` 并列）；没有数据库时用进程临时目录。读回时校验哈希 |
| 归属 | 一次性任务和单 Agent 对话（`--no-main-agent`）、默认对话里的 Agent 及它开出的只读子 Agent 有这个工具；只派活的主 Agent（`--main-agent`）没有。同一进程里的子 Agent 共用一次试探结果 |

## 每次请求怎样带上图片

都在发送前的**请求副本**里做，会话里保存的消息不变：

1. **接图。** 在每批成功的 `view_image` 结果之后插一条 user 消息：每张图一行短标签 `[view_image <调用 id>: <路径>]` 加一个图片块（OpenAI 兼容格式的 `image_url` data URL；Anthropic 适配器转成 `image` 块）。同一批多张合成一条。只认 `view_image` 的成功结果，并且只按 sha256 从图片目录取——别的工具（包括 MCP）返回里伪造的字段不起作用；图片文件丢失或被改动（哈希不符）时只放一行说明，请模型重新调用。
2. **只附最近 N 张**（`--vision-max-images`，默认 4）。更早的图要看就再调用一次，工具说明里写明了这一点。字节预算（`--max-context-bytes`）为标签预留了空间，接图后文字部分仍在预算内。
3. **清理粘贴的图片数据。** 文字里的 `data:image/...;base64,...` 和 4 KB 以上的连续 base64 串换成 `[已省略 N KB base64 数据]`（只在开启 `--vision` 时；关闭时原样发送）。会话里仍保存用户原话。
4. **发送前检查。** 图片块只能在 user 消息里、文字部分不能有图片数据、文字部分不超过字节预算；不满足就不发请求，本轮以 `failed` 结束。

## 先试探，再对账

目的是挡住"代理网关把图片偷偷转成文字"这类情况，最坏只损失一次小试探的几千 token。

- **首次试探。** 会话第一次要发真图前，先单独发一次：一张程序生成的 96×96 噪点 PNG（约 27 KB）加一句"回复 OK"。它和正常调用一样记账：计入模型调用次数、token 和 `--budget-cny`，有 `model_started` / `model_returned` 事件（`purpose: "vision_probe"`）和 `vision_probe` 事件。
  - `prompt_tokens ≤ 文字字节数 + 2048`：通过。超过：判为按文字计费。HTTP 400：判为不支持图片（被拒的请求按 0 用量记账，不算未知用量，所以设了 `--max-total-tokens` 时本轮也能继续）。没有报告用量：不通过。传输错误照常抛出，交给已有的重试。
  - 试探占一次模型调用：之后的真实请求重新检查 `--max-model-calls`，额度不够就以 `max_model_calls_exceeded` 结束。
  - 结果按"供应商 + 接口地址 + 模型 + detail 设置"记在会话元数据里；同一进程里的子 Agent 共用，续跑也不重复试探。
- **发送后对账。** 每个带图请求返回后检查 `prompt_tokens ≤ 文字字节数 + 图片张数 × 单图上限 + 余量`。单图上限：官方 DeepSeek 接口（`api.deepseek.com`）为 1024，其它默认 4096，可用 `--image-token-cap` 改。要抓的是十几倍的异常，所以上限放得宽。超出（或带图请求没有用量）时：用量照常入账，本轮以 `failed` 结束，错误信息写明 `供应商把图片按文字计费：prompt_tokens X，上限 Y`。
- **关闭发图。** 试探或对账失败后，本会话不再发任何真图：之后的请求在原位置放一行"未附图"的说明，`view_image` 直接返回 `permission_denied` 并说明原因；记 `vision_disabled` 事件，stderr 打印一行提示。

## 选项

| 选项 | `--config` 的 `run.*` | 说明 |
| --- | --- | --- |
| `--vision` / `--no-vision` | `vision` | 开启 / 关闭（默认关闭） |
| `--vision-max-images N` | `vision_max_images` | 一次请求最多附几张，1–20，默认 4 |
| `--image-detail auto\|low` | `image_detail` | `low` 时图片块带 `detail: "low"`（DeepSeek 先缩到 512×512） |
| `--image-token-cap N` | `image_token_cap` | 对账用的单图 token 上限 |

后三个选项只能与 `--vision` 一起用。`--vision` 不能与 `--preauthorize-model`、`--estimate-model` 同时使用（试探请求还没有预留 / 估算），会直接报参数错误。设置写进会话元数据和运行时契约：带着 `--vision` 的未完成回合，续跑时换了设置或去掉 `--vision`，会按配置变化提示（需要 `--accept-config-changes`）。

## 不落盘的地方

对话记录、会话库、事件、检查点、溢出文件只有元数据；录像（`testing/cassette.py`）在录制和请求哈希里把图片块的 data URL 换成 `sha256:<图片字节的哈希>`，没有图片的请求哈希不变，已有录像照常回放。侧聊（`/side`）复用的请求和冷启动渲染里，图片块都换成 `[图片：路径，侧聊不附图]`。

## 供应商

- **OpenAI 兼容 / DeepSeek：** 消息原样透传，流式与非流式相同。DeepSeek 文档：图片可以放在 user / system / tool 消息里，放 assistant 消息返回 400；单图上限 32 MiB、每边 8192 像素。是否真能看图不按模型名单判断，以试探结果为准（别名路由会变）。
- **Anthropic：** user 消息里的文字和图片片段转成 `text` / `image`（base64 source）块，tool_result 在前、图片在后合进同一条 user 消息；其它片段类型报 `BadRequestError`。没有图片时请求与以前逐字节相同。

## 付费冒烟（需单独授权）

```bash
DEEPSEEK_API_KEY=... python scripts/vision_smoke.py --yes-spend-money --budget-cny 0.05
```

最多 3 次请求（试探、同一问题不带图、带图），每次发送前确认最坏花费不超过剩余预算。通过标准：试探通过；带图比不带图多出的 prompt token ≤ 1024；模型答对图里左半边的颜色（标准库生成的左红右蓝图）。

## 不做的事

- 用户在对话里发图（阶段二）。
- 缩放 / 转码；公网 URL、DeepSeek Files API 等其它传图方式。
- MCP 工具返回的图片（仍只保留类型和 URI）。
- Chainlit 界面、TUI / Web 缩略图；不经 CLI 的 kernel 单任务循环和 `--subtasks-config` 子任务节点（工具结果仍是元数据，但不接图）。
- 删除会话时清理 `images/` 目录（`spill/` 现在也不清理，另列待办）。
