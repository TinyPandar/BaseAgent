# 代理模块 API

**导航**: [Wiki 目录](index.md) | 上一页: [配置模块 API](5-2-配置模块-API.md) | 下一页: [环境模块 API](5-4-环境模块-API.md)

<details>
<summary>相关源码文件</summary>

- `src/baseagent/llm/adapters.py`
- `src/baseagent/llm/model.py`
- `src/baseagent/llm/response.py`
- `src/baseagent/llm/streaming.py`
- `src/baseagent/llm/estimation.py`
- `src/baseagent/llm/bounds.py`
- `src/baseagent/middleware/retry.py`
- `src/baseagent/middleware/ratelimit.py`
- `src/baseagent/agent/gateway.py`
- `src/baseagent/mcp/manager.py`
- `src/baseagent/mcp/client.py`
- `src/baseagent/testing/cassette.py`

</details>

> **说明**：仓库中没有名为「代理（proxy）」的模块。本页记录在模型与工具调用路径上起「中介 / 转换」作用的 API：模型适配器（`baseagent.llm`）、重试与限流中间件（`baseagent.middleware`）、MCP 网关与管理器（`agent/gateway.py`、`baseagent.mcp`），以及录制回放包装器（`baseagent.testing`）。

## 模型适配器（`baseagent.llm`）

### `OpenAICompatModel`

```python
OpenAICompatModel(model, *, api_key_env="OPENAI_API_KEY", base_url=None, timeout=30.0,
                  max_completion_tokens=512, generation=None, token_counter=None,
                  request_bound=None, token_estimator=None, extra_body=None)
```

返回脱离 SDK 的字典消息，应用其配置的输出上限；从 `api_key_env` 指定的环境变量读取密钥（不自动加载 `.env`）。

### `AnthropicModel`

```python
AnthropicModel(model, *, api_key_env="ANTHROPIC_API_KEY", base_url="https://api.anthropic.com",
               timeout=30.0, max_completion_tokens=512, generation=None)
```

用标准库 `urllib` 实现；支持文本/system 消息、分组工具结果、多工具调用、报告用量（含缓存输入）与扩展思考（`generation` 接受 `thinking` 与 `output_config`）。不支持流式与多模态内容。

### `Model`（旧接口）

`Model(model_name, api_key, ...)` 保持兼容：返回 SDK 消息；支持 `token_counter=`、`max_completion_tokens=`、`request_bound=`、`token_estimator=`（不能同时使用 `request_bound` 与 `token_counter`）。CLI 的 OpenAI 兼容 / DeepSeek 路径使用它。

### 响应与流式

| 名称 | 说明 |
| --- | --- |
| `ModelResponse(message, TokenUsage(...))` | 统一响应信封，支持 `to_dict()` / `from_dict()` |
| `TokenUsage` | 输入 / 输出 / 总 token（经校验） |
| `StreamDelta`、`StreamAssembler`、`drain_stream` | OpenAI chat completion 分块的流式组装 |
| `TokenizerEstimator(path)`（`llm/estimation.py`） | 本地分词估算 |
| `request_bound_profile(...)`（`llm/bounds.py`） | `deepseek-context-v1` 上界 profile |

### 使用示例（摘自 `docs/reference.md`）

```python
from baseagent.agent import run_agent
from baseagent.kernel import ToolRegistry
from baseagent.llm import OpenAICompatModel
from baseagent.middleware import RetryMiddleware, RateLimiter, RateLimitMiddleware

limiter = RateLimiter(requests_per_second=2, capacity=1)
layers = [RetryMiddleware(model_retries=2, jitter=0.2), RateLimitMiddleware(limiter)]
with OpenAICompatModel("deepseek-chat", api_key_env="DEEPSEEK_API_KEY",
                       base_url="https://api.deepseek.com", timeout=30,
                       max_completion_tokens=512, generation={"temperature": 0}) as model:
    state = run_agent(model, "Reply briefly.", tools=ToolRegistry(), middleware=layers)
```

## 重试与限流（`baseagent.middleware`）

| API | 签名 / 行为 |
| --- | --- |
| `RetryMiddleware(*, model_retries=0, tool_retries=0, delay=0.25, jitter=0.0, ...)` | 次数 0–4；`delay` 0–8 秒；`jitter` 0–1。模型重试条件：`TimeoutError`、`ConnectionError` 或状态码 408/409/429/500/502/503/504；工具重试需注册时 `retry_safe=True` 且失败显式可重试 |
| `RateLimiter(requests_per_second, *, capacity=1, ...)` | 线程安全令牌桶；限制请求速率，不限制在途数量 |
| `RateLimitMiddleware(limiter)` | 每次实际尝试取令牌；应放在 `RetryMiddleware` 内层 |

## MCP 网关与管理器

### `GatewayPolicy`（`agent/gateway.py`）

包在原有策略链最外层，**只收紧**：

- 非只读 MCP 工具每次调用需要审批（fail closed）；`--tool-policy` 可以拒绝它，但不能关闭审批。
- 钩子通过 `restrict` 记录的限制作用于该次调用。
- 内置关键路径保护：任何 argv 参数中对关键路径（工作区根、家目录、文件系统/盘符根、`.git`、`.baseagent`）的递归删除一律拒绝；这是代码而非配置，不进入契约。
- 被包装的策略能看到调用的 `ToolAnnotations`。

没有 MCP 工具时，契约与指纹与被包装策略相同。

### `McpManager`（`baseagent.mcp`）

```python
McpManager(servers, *, cwd=None, strict=False, warn=None, transport_factory=_stdio,
           startup_timeout=STARTUP_TIMEOUT, client_version="0", source=None)
McpManager.from_arguments(flag_path, root, *, strict=False, warn=None, **options)
```

| 方法 | 作用 |
| --- | --- |
| `start()` | 启动服务器进程，握手并列出工具 |
| `register(registry, *, allow_write)` | 将工具以 `mcp__<server>__<tool>` 名注册进 `ToolRegistry`；只读模式下只注册 `readOnly` 工具 |
| `contract()` | 运行时契约（只含哈希） |
| `close()` | 关闭进程 |

相关：`McpClient`（`initialize` / `tools/list` / `tools/call`，`PROTOCOL_VERSION = "2025-11-25"`）、`StdioTransport`（JSON-RPC 2.0 over stdio）、`tool_name(server, tool)`、`McpStartupError`、`McpError`。

## 录制回放（`baseagent.testing`）

```python
CassetteModel(path, model=None, *, mode=None, model_name=None, generation=None, redactor=None)
```

| 参数 | 说明 |
| --- | --- |
| `mode` | `"record"` 或 `"replay"`；缺省读 `BASEAGENT_CASSETTE_MODE`，再缺省 `replay` |
| `model` | 录制时包装的真实适配器（调用方负责关闭） |
| `redactor` | `Redactor(patterns=[...])`，录制与回放需使用相同规则 |

相关：`CassetteMismatch`（指出首个不同字段，不回显原值）、`assert_all_consumed()`、`comparable_events()`、`comparable_state()`。
