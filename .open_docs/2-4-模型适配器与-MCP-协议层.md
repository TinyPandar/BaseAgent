# 模型适配器与 MCP 协议层

**导航**: [Wiki 目录](index.md) | 上一页: [环境变量管理](2-3-环境变量管理.md) | 下一页: [模型选择](2-5-模型选择.md)

<details>
<summary>相关源码文件</summary>

- `src/baseagent/llm/adapters.py`
- `src/baseagent/llm/model.py`
- `src/baseagent/llm/_common.py`
- `src/baseagent/llm/streaming.py`
- `src/baseagent/llm/response.py`
- `src/baseagent/kernel/errors.py`
- `src/baseagent/kernel/messages.py`
- `src/baseagent/agent/gateway.py`
- `src/baseagent/mcp/client.py`
- `src/baseagent/mcp/transport.py`
- `docs/providers.md`
- `docs/mcp.md`
- `docs/vision.md`、`docs/local_vllm.md`

</details>

BaseAgent 在进程内有两处协议层，都不是独立运行的网络服务：**模型适配器**把内部消息格式转换为 OpenAI 兼容 / Anthropic 的 HTTP 协议，**MCP 工具网关**把内部工具调用转换为 MCP JSON-RPC。本页按这两部分说明，更细的映射见 [模型与 MCP 协议细节](6-2-模型与-MCP-协议细节.md)。

## 架构与生命周期

```mermaid
graph LR
    subgraph 内部统一格式
        msg["消息 dict<br/>role / content / tool_calls / tool_call_id"]
        tr["ToolResult<br/>ok / data / error"]
    end
    msg --> oai["Model / OpenAICompatModel<br/>→ OpenAI chat completions"]
    msg --> ant["AnthropicModel (urllib)<br/>→ Anthropic Messages API"]
    oai --> resp["ModelResponse(message, TokenUsage)"]
    ant --> resp
    tr <--> gw["GatewayPolicy + MCP handler<br/>→ JSON-RPC 2.0 tools/call (stdio)"]
```

| 组件 | 生命周期 |
| --- | --- |
| 模型适配器 | CLI 中以 `LazyModel` 延迟构造；库调用时需显式 `close()` 或使用上下文管理器（`with OpenAICompatModel(...) as model:`）。OpenAI 兼容路径未设超时时：回环、私网、Tailscale 地址 600 秒，其它 30 秒（`BASEAGENT_LLM_TIMEOUT` 可改）；Anthropic 600 秒 |
| MCP 客户端 | 配置启用时，为每个服务器启动 stdio 子进程，完成 `initialize` 握手（`protocolVersion` 为 `2025-11-25`）与 `tools/list`，工具以 `mcp__<server>__<tool>` 名注册进 `ToolRegistry` |

## 请求 / 响应映射

### 模型侧

| 内部 | OpenAI 兼容 | Anthropic |
| --- | --- | --- |
| `system` 消息 | `messages` 中的 system 条目 | `system` 字段 |
| assistant `tool_calls` | `tool_calls` | `tool_use` 内容块 |
| `tool` 回复 | `role: tool` + `tool_call_id` | 分组的 `tool_result` 块 |
| 生成参数 | `generation`（如 `temperature`）、`BASEAGENT_LLM_EXTRA_BODY` | `max_tokens`、`thinking`、`output_config.effort` |
| 思考块 | 发送前移除 `anthropic_content` 键 | 原样保存在 `anthropic_content` 并回传 |
| 图片（`--vision`） | user 消息里的 `image_url` data URL 原样透传；`--image-detail low` 时带 `detail: "low"` | 文字与图片片段转成 `text` / `image`（base64 source）块，`tool_result` 在前、图片在后 |
| `reasoning` 字段 | 默认保存并在后续请求发回（`BASEAGENT_LLM_REASONING=drop` 时不保存、不发回） | — |
| 用量 | `TokenUsage` | `TokenUsage`（含缓存输入；思考 token 记入 `reasoning_tokens`） |

两类适配器的输出都统一为 `ModelResponse(message, TokenUsage(...))`；`OpenAICompatModel` 返回脱离 SDK 的字典消息，旧 `Model` 保持 SDK 消息返回行为（`docs/reference.md`）。

### 工具侧（MCP）

模型点名 `mcp__notes__add` 这类工具时，调度路径与内置工具完全一致：`before_tool` → `GatewayPolicy` → 账本 → `wrap_tool_call` → 同一个 `ToolRegistry.execute` 里的 MCP handler 发送 `tools/call` → `after_tool` / `on_tool_failure`。MCP handler 只认 harness 调度传入的上下文（带 call id 与策略），其它途径调用一律 `permission_denied`。

## 流式处理

- `llm/streaming.py`（`StreamDelta`、`StreamAssembler`、`drain_stream`）只解析 **OpenAI chat completion 分块**。
- 一次性任务需显式 `--stream`（以 `model_delta` 事件输出）；连续对话在支持流式的供应商上默认流式，`--no-stream` 关闭。
- Anthropic 适配器**不支持流式**：`--stream` 与 `--provider anthropic` 同用直接报错（退出码 2）；连续对话中 Agent 的回复整段出现（旧 `--main-agent` 会话说「主 Agent」），开始时说明一次。subagent 不流式。
- MCP 工具调用不流式。

## 错误处理与重试

供应商错误统一转换为 `baseagent.kernel.errors` 中的类型（`llm/_common.py` 的 `http_error`）：

| HTTP 状态 | 错误类型 | 可重试 |
| --- | --- | --- |
| 401 / 403 | `AuthError` | 否 |
| 429 | `RateLimitError` | 是 |
| 408 / 504 | `ModelTimeoutError` | 是 |
| 409、5xx | `TransientError` | 是 |
| 400 / 413 / 422 且错误体指示上下文超长 | `ContextLengthError` | 否 |
| 其它 | `BadRequestError` | 否 |
| 响应无法解析 | `ResponseParseError` | 否 |

`RetryMiddleware` 对传输超时、连接错误以及状态 408/409/429/500/502/503/504 重试；等待从 0.25 秒开始指数翻倍、最多 8 秒，遵守 `Retry-After`（秒数或 HTTP 日期），等待可中断并受轮次截止时间约束。SDK 自带的隐式重试被关闭。**每次重试都是一次计费请求，也计入 `--max-model-calls`**。

MCP 侧：服务器错误、超时（每服务器 `timeout`，默认 60 秒，范围 0–3600）都转换为失败的 `ToolResult`。

## 安全：鉴权与密钥处理

- 适配器在发请求时从**指定的环境变量名**读取密钥；诊断信息不包含供应商响应体与密钥（`http_error` 只用响应体分类，不插入诊断文本）。
- `repr`、日志、异常不泄漏凭据；录制回放（`CassetteModel`）记录协议调用而非 HTTP 头，并对请求/响应/错误脱敏。
- MCP 服务器 `env` 值只参与哈希；项目 `.mcp.json` 首次使用前要求信任确认。
- 非只读 MCP 工具每次调用都需审批（网关策略，fail closed）；`--tool-policy` 可以拒绝它但不能关闭审批。

更深入的映射细节见 [模型与 MCP 协议细节](6-2-模型与-MCP-协议细节.md)。
