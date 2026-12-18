# 模型与 MCP 协议细节

**导航**: [Wiki 目录](index.md) | 上一页: [自定义代理配置](6-1-自定义代理配置.md) | 下一页: [Windows 平台支持](6-3-Windows-平台支持.md)

<details>
<summary>相关源码文件</summary>

- `src/baseagent/llm/adapters.py`
- `src/baseagent/llm/_common.py`
- `src/baseagent/llm/model.py`
- `src/baseagent/llm/streaming.py`
- `src/baseagent/kernel/messages.py`
- `src/baseagent/kernel/errors.py`
- `src/baseagent/middleware/retry.py`
- `src/baseagent/mcp/client.py`
- `src/baseagent/mcp/transport.py`
- `src/baseagent/mcp/manager.py`
- `docs/providers.md`
- `docs/mcp.md`
- `docs/reference.md`

</details>

本页深入说明 [模型适配器与 MCP 协议层](2-4-模型适配器与-MCP-协议层.md) 中两个转换层的细节。

## Anthropic 消息映射

### 思考块的保存与回传

Anthropic 要求在「思考 + 工具调用」的多步回合中，把上一条 assistant 回复的 `thinking` / `redacted_thinking` 块原样（含 `signature` / `data`）传回。实现（`docs/providers.md`）：

1. 响应含思考块时，assistant 消息除 `content`（文本块以 `\n` 拼接）与 `tool_calls` 外，增加 `anthropic_content`：API 返回的完整 `content` 数组，**按原顺序逐字节保存**。无思考块时不加这个键。
2. 回放时，若 `content` / `tool_calls` 与 `anthropic_content` 中的文本和 `tool_use` 一致，原样发回整个数组；若消息被修改过，先按原顺序放思考块，再放由当前 `content` / `tool_calls` 生成的文本与 `tool_use` 块。
3. `Message.from_dict(...).to_dict()` 无损往返（未知键进 `meta` 并保序）；工具配对检查只看 `tool_calls` / `tool_call_id`。
4. OpenAI 兼容路径发请求前去掉 `anthropic_content`；没有消息带这个键时直接传原列表，请求逐字节不变。

代价：带思考的 assistant 消息多存一份文本/工具参数，计入 `--max-context-bytes`。

### 图片（`--vision`）

user 消息里的文字和图片片段转成 `text` / `image`（base64 source）块；同一批 `view_image` 的 `tool_result` 块在前、图片块在后，合进同一条 user 消息。其它片段类型报 `BadRequestError`。没有图片时请求与以前逐字节相同。见 [看图（--vision）](6-6-看图-vision.md)。



### 用量

`output_tokens` 本身已含思考 token；若 `usage.output_tokens_details` 报告 `thinking_tokens`（或 `reasoning_tokens`）且不超过 `output_tokens`，记入 `ModelResponse.reasoning_tokens`，否则为 0（该字段名尚未用真实 API 核实）。

### `stop_reason` 处理

| `stop_reason` | 处理 |
| --- | --- |
| `end_turn` / `tool_use` / `stop_sequence` | 正常；`end_turn` 且无文本 → 空回答 `content: ""` |
| `max_tokens`，有文本、无工具调用 | 返回截断文本（与 OpenAI `length` 一致） |
| `max_tokens`，含工具调用 | `ResponseParseError`（工具参数可能不完整），提示调高 `--max-completion-tokens` |
| `max_tokens`，无文本 | `ResponseParseError` |
| `model_context_window_exceeded` | 同 `max_tokens`；无文本时 `ContextLengthError` |
| `refusal` | `BadRequestError`，不重试 |
| `pause_turn` | `ResponseParseError`（只在服务端工具时出现，本适配器不发送服务端工具） |
| 其它 / 缺失且无文本和工具调用 | `ResponseParseError` |

### `thinking` / `effort` 映射

| CLI | 请求字段 |
| --- | --- |
| `--thinking adaptive` | `thinking: {type: "adaptive"}` |
| `--thinking disabled` | `thinking: {type: "disabled"}` |
| `--thinking N`（≥ 1024 且小于 `--max-completion-tokens`） | `thinking: {type: "enabled", budget_tokens: N}` |
| `--effort X` | `output_config.effort = X` |

`AnthropicModel` 接受的生成参数为 `temperature`、`top_p`、`top_k`、`stop_sequences`、`thinking`、`output_config`（`adapters.py` 中的 `generation_params` 白名单）。

## OpenAI 兼容路径

- 使用官方 `openai` SDK，`max_retries=0`（重试由 `RetryMiddleware` 统一负责）。HTTP 超时：未显式设置时回环、私网、Tailscale 端点 600 秒，其它 30 秒（`BASEAGENT_LLM_TIMEOUT` 可改），并受剩余截止时间约束。
- 可选设置（只在 `BASEAGENT_LLM_*` 时生效）：`BASEAGENT_LLM_MAX_TOKENS` 发送 `max_tokens`；`BASEAGENT_LLM_GENERATION` 发送标准采样参数；`BASEAGENT_LLM_SYSTEM_MESSAGES=merge` 时只发一条开头的 system，对话中间的 system 改成标明来自 harness 的 user 消息；`BASEAGENT_LLM_REASONING=drop` 时不保存、不回传回复里的 `reasoning` 字段（默认 `keep`，DeepSeek 思考模式需要）。
- 图片（`--vision`）：user 消息里的 `image_url` data URL 原样透传，`--image-detail low` 时带 `detail: "low"`，流式与非流式相同。
- 不检查 `finish_reason`：`length` 截断的文本照样作为回复。
- 流式只解析 OpenAI chat completion 分块（`StreamDelta` / `StreamAssembler`），一次性任务以 `model_delta` 事件输出。

## HTTP 错误分类（`llm/_common.py` 的 `http_error`）

```mermaid
flowchart TD
    S[HTTP 状态] --> A{401/403}
    A -- 是 --> Auth[AuthError]
    A -- 否 --> B{429}
    B -- 是 --> RL[RateLimitError]
    B -- 否 --> C{408/504}
    C -- 是 --> TO[ModelTimeoutError]
    C -- 否 --> D{409 或 5xx}
    D -- 是 --> TR[TransientError]
    D -- 否 --> E{400/413/422 且错误体含上下文超长关键词}
    E -- 是 --> CL[ContextLengthError]
    E -- 否 --> BR[BadRequestError]
```

- 错误体只用于分类，**不插入**诊断文本；`Retry-After` 头（秒或 HTTP 日期）被解析并传给重试层。
- 上下文超长关键词：`context_length`、`context length`、`context window`、`too many tokens`、`prompt is too long`。
- 前三类（限流、瞬时、超时）可重试，其余不重试。

## MCP 协议细节

| 项 | 实现 |
| --- | --- |
| 传输 | stdio，JSON-RPC 2.0（`{"jsonrpc": "2.0", "id", "method", "params"}`） |
| 握手 | `initialize`，`protocolVersion: "2025-11-25"`，`capabilities: {}`；随后 `tools/list` |
| 调用 | `tools/call`，每服务器超时默认 60 秒 |
| 命名 | `mcp__<server>__<tool>`（`manager.tool_name`） |
| 进程组 | POSIX：`start_new_session=True`；Windows：`CREATE_NEW_PROCESS_GROUP \| CREATE_NO_WINDOW`；关闭时停止整个进程组（Windows 用 `taskkill /T /F`） |
| 只读声明 | 只信配置中的 `tools.<名字>.readOnly: true`；服务器自带的注解提示**不放宽**权限 |
| 不支持 | `url` / 非 stdio 传输、资源、提示词等工具以外的 MCP 能力 |

## 录制回放中的协议边界

`CassetteModel` 在**模型协议层**记录（不记录 HTTP 头）：请求按排序 JSON 匹配（完整消息/工具、模型身份、生成参数、输出上限、预留类型与值），工具 ID 与配对有意义；取消对象与传输超时是运行时控制，不进入请求哈希。未知异常类按固定安全白名单回放为 `ModelError`。
