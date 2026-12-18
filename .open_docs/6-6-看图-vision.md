# 看图（--vision）

**导航**: [Wiki 目录](index.md) | 上一页: [Agent 与 subagent](6-5-Agent-与-subagent.md) | 下一页: [自托管模型](6-7-自托管模型.md)

<details>
<summary>相关源码文件</summary>

- `docs/vision.md`
- `docs/providers.md`（「图片（`--vision`）」）
- `docs/reference.md`（「Images (`--vision`)」）
- `src/baseagent/tools/images.py`（`view_image`、格式识别、会话图片目录）
- `src/baseagent/agent/vision.py`（接图、试探、对账、关闭发图）
- `src/baseagent/llm/adapters.py`（Anthropic 图片块映射）
- `src/baseagent/config.py`（`run.vision*`、`run.image_*`）
- `scripts/vision_smoke.py`
- `tests/test_vision_*.py`

</details>

`--vision`（默认关闭）给 Agent 加一个只读工具 `view_image(path)`，用来看工作区里的截图、设计稿、测试生成的图表。图片以供应商**原生的图片块**发给模型，绝不当文字塞进上下文。关闭时工具列表、能力契约、请求和事件与没有这个功能时逐字节一致。

```bash
baseagent --vision "看一下 screenshots/login.png，页面上报了什么错误"
baseagent --vision --image-detail low --vision-max-images 2      # 连续对话
```

用户在对话里直接发图（`/image`、Web 上传）尚未支持。

## 为什么要这么严

把图片 base64 后当文字发，模型按字符计 token，一张截图可能花掉约 10 万 token；当原生图片块发则按尺寸计费（DeepSeek 文档：每张最多 1024 token）。所以规则是：**图片数据只能出现在图片块里**。

## 工具

| 项目 | 行为 |
| --- | --- |
| 参数 | 只有 `path`；路径检查与 `read_file` 相同（越界、`..`、符号链接逃逸、受保护路径），经工作区后端读取，Docker 后端同样适用 |
| 格式 | PNG / JPEG / GIF / WebP，按文件头识别并读出宽高，不看扩展名、不解码像素；SVG、BMP、PDF 等报 `invalid_arguments` |
| 上限 | 文件 3.75 MB、每边 8000 像素，超出报 `limit_exceeded`；不缩放、不转码（不依赖 Pillow） |
| 结果 | 只有元数据 `{path, sha256, media_type, width, height, bytes}`；注解 `READ`、`retry_safe` |
| 存储 | 按 sha256 存在会话图片目录（会话库旁的 `images/<会话 id>/`，与 `spill/` 并列），读回时校验哈希 |
| 归属 | 一次性任务、单 Agent 对话、默认对话里的 Agent 及其只读 subagent 有；只派工的旧主 Agent（`--main-agent`）没有 |

## 每次请求怎样带上图片

都在发送前的**请求副本**里完成，会话中保存的消息不变：

```mermaid
flowchart LR
    A[view_image 成功结果] --> B[按 sha256 从图片目录取图<br/>哈希不符只放一行说明]
    B --> C[插入 user 消息：短标签 + 图片块]
    C --> D[只保留最近 N 张<br/>--vision-max-images，默认 4]
    D --> E[文字里的 data:image / 长 base64 串换成占位]
    E --> F{发送前检查<br/>图片只在 user 消息、文字无图片数据、<br/>文字在字节预算内}
    F -- 通过 --> G[发请求]
    F -- 不通过 --> H[不发请求，本轮 failed]
```

- 只认 `view_image` 的成功结果；其它工具（包括 MCP）返回里伪造的字段不起作用。
- 更早的图要看就再调用一次 `view_image`；字节预算（`--max-context-bytes`）为标签预留了空间。

## 先试探，再对账

目的是挡住「代理网关把图片偷偷转成文字计费」这类情况，最坏只损失一次小试探。

| 阶段 | 行为 |
| --- | --- |
| 首次试探 | 会话第一次发真图前，单独发一张程序生成的 96×96 噪点 PNG 加「回复 OK」。计入模型调用、token 和 `--budget-cny`（事件 `purpose: "vision_probe"`）。`prompt_tokens ≤ 文字字节数 + 2048` 为通过；超过判为按文字计费；HTTP 400 判为不支持图片；没有报告用量不通过。结果按「供应商 + 端点 + 模型 + detail」记在会话元数据，同一进程的 subagent 共用，续跑不重复 |
| 发送后对账 | 每个带图请求返回后检查 `prompt_tokens ≤ 文字字节数 + 图片张数 × 单图上限 + 余量`。单图上限：官方 DeepSeek 接口 1024，其它 4096，可用 `--image-token-cap` 改。超出时用量照常入账，本轮以 `failed` 结束 |
| 关闭发图 | 试探或对账失败后，本会话不再发真图：请求里放一行「未附图」说明，`view_image` 返回 `permission_denied`；记 `vision_disabled` 事件，stderr 提示一行 |

## 选项

| 选项 | `--config` 的 `run.*` | 说明 |
| --- | --- | --- |
| `--vision` / `--no-vision` | `vision` | 开启 / 关闭（默认关闭） |
| `--vision-max-images N` | `vision_max_images` | 一次请求最多附几张，1–20，默认 4 |
| `--image-detail auto\|low` | `image_detail` | `low` 时图片块带 `detail: "low"`（DeepSeek 先缩到 512×512） |
| `--image-token-cap N` | `image_token_cap` | 对账用的单图 token 上限 |

- 后三个选项只能与 `--vision` 一起用，否则是参数错误。
- `--vision` 不能与 `--preauthorize-model`、`--estimate-model` 同时使用（试探请求还没有预留 / 估算）。
- 设置进入会话元数据和运行时契约：未完成的轮次续跑时换了设置或去掉 `--vision`，需要 `--accept-config-changes`。

## 供应商映射

| 供应商 | 处理 |
| --- | --- |
| OpenAI 兼容 / DeepSeek | 图片块是 `image_url` data URL，消息原样透传，流式与非流式相同；能否看图以试探结果为准，不按模型名单判断 |
| Anthropic | user 消息里的文字和图片片段转成 `text` / `image`（base64 source）块，`tool_result` 在前、图片在后合进同一条 user 消息；没有图片时请求与以前逐字节相同 |

## 不落盘的地方

对话记录、会话库、事件、检查点、spill 文件只有元数据；录像把图片块的 data URL 换成 `sha256:<哈希>`，没有图片的请求哈希不变；侧聊（`/side`）里图片块换成 `[图片：路径，侧聊不附图]`。

## 验证状态与不做的事

- 已有离线验收（脚本模型、假 Anthropic 负载、录像）；真实 DeepSeek 冒烟需单独授权：`DEEPSEEK_API_KEY=... python scripts/vision_smoke.py --yes-spend-money --budget-cny 0.05`（最多 3 次请求）。
- 不做：用户在对话里发图、缩放 / 转码、公网 URL 传图、MCP 工具返回的图片、Chainlit / TUI / Web 缩略图、`--subtasks-config` 子任务节点接图、删除会话时清理 `images/` 目录。
