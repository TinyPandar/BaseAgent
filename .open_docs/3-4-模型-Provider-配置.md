# 模型/Provider 配置

**导航**: [Wiki 目录](index.md) | 上一页: [环境变量](3-3-环境变量.md) | 下一页: [故障排查](3-5-故障排查.md)

<details>
<summary>相关源码文件</summary>

- `docs/providers.md`
- `docs/local_vllm.md`
- `src/baseagent/main.py`
- `src/baseagent/llm/model.py`
- `src/baseagent/llm/adapters.py`
- `src/baseagent/llm/bounds.py`
- `src/baseagent/llm/estimation.py`
- `examples/download_tokenizer.py`
- `scripts/anthropic_smoke.py`
- `applications/project_assistant/config.py`
- `applications/project_assistant/README.md`

</details>

## 前置条件

- 一个可用的模型 API 密钥与端点。
- 凭据写在仓库根目录 `.env` 或进程环境中（`.env` 已被 Git 忽略）。
- 了解计费：每次模型请求（包括自动重试）都会计费，且计入 `--max-model-calls`。

## 供应商配置

### DeepSeek（默认路径）

```dotenv
DEEPSEEK_API_KEY=你的密钥
DEEPSEEK_BASE_URL=https://api.deepseek.com
# DEEPSEEK_MODEL=deepseek-chat
```

没有设置任何 `BASEAGENT_LLM_*` 时，CLI 使用这一组；也可以 `--provider deepseek` 强制。

### 任意 OpenAI 兼容端点

```dotenv
BASEAGENT_LLM_BASE_URL=https://your-endpoint/v1
BASEAGENT_LLM_API_KEY=...
BASEAGENT_LLM_MODEL=your-model
# BASEAGENT_LLM_EXTRA_BODY={"key": "value"}
```

设置任一 `BASEAGENT_LLM_*` 后（未指定 `--provider`）即走这一组，不再混用 DeepSeek 凭据；`--provider openai-compatible` 显式指定。

### 自托管服务（vLLM 等）

本地或内网的 OpenAI 兼容服务也走 `BASEAGENT_LLM_*`，另有几项只对这一组生效的设置：

```dotenv
BASEAGENT_LLM_BASE_URL=http://127.0.0.1:8000/v1     # 示意；明文 HTTP 只用于回环或 Tailscale 地址
BASEAGENT_LLM_API_KEY=...
BASEAGENT_LLM_MODEL=minicpm5
BASEAGENT_LLM_MAX_TOKENS=16384
BASEAGENT_LLM_EXTRA_BODY={"chat_template_kwargs": {"enable_thinking": false}}
BASEAGENT_LLM_INPUT_CNY_PER_MILLION=0
BASEAGENT_LLM_OUTPUT_CNY_PER_MILLION=0
```

未设 `BASEAGENT_LLM_TIMEOUT` 时，回环、私网和 Tailscale 地址默认 600 秒超时。采样、system 消息合并、`reasoning` 回传、64K 上下文配置与冒烟脚本见 [自托管模型](6-7-自托管模型.md)。



### Anthropic

```bash
export ANTHROPIC_API_KEY=...            # 或写进 .env
baseagent --provider anthropic "总结 README"
baseagent --provider anthropic --model claude-sonnet-5-5 --effort medium "..."
baseagent --provider anthropic --model claude-haiku-5-5 --thinking adaptive --root . --session demo
```

| 项 | 行为 |
| --- | --- |
| 凭据 | 只读 `ANTHROPIC_API_KEY`、`ANTHROPIC_BASE_URL`、`ANTHROPIC_MODEL`；不读 `BASEAGENT_LLM_*`、`DEEPSEEK_*`（包括 `BASEAGENT_LLM_MODEL`） |
| 默认模型 | `claude-opus-5-5` |
| `--max-completion-tokens` | 默认 16000（思考也计入） |
| `--effort` | `low`/`medium`/`high`/`xhigh`/`max` → `output_config.effort` |
| `--thinking` | `adaptive`、`disabled` 或整数 N（≥ 1024，适用于仍支持 `budget_tokens` 的旧模型）；省略则由模型决定 |
| 超时 | 600 秒（回合截止时间仍生效） |
| 不支持 | `--stream`、`--preauthorize-model`、`--request-bound-profile`、`--estimate-model`、`--tokenizer-file`（解析阶段报错） |

> Anthropic 路径**目前只有离线测试**，真实 API 尚未验证。可用 `ANTHROPIC_API_KEY=... python scripts/anthropic_smoke.py --yes-spend-money` 做最多 3 次请求的冒烟（脚本不读 `.env`）。

### 通过 `--config` 设置

```json
{"version": 1, "run": {"provider": "anthropic", "model": "claude-sonnet-5-5", "effort": "medium", "thinking": "adaptive"}}
```

## Token 预算相关能力

| 模式 | 参数 | 说明 |
| --- | --- | --- |
| 记账上限（默认） | `--max-total-tokens N` | 按报告用量累计，单次请求可能超出；用量未知时以 `usage_unavailable` 停止 |
| 严格预授权 | `--preauthorize-model --request-bound-profile deepseek-context-v1 --max-completion-tokens 4096 --max-total-tokens ...` | 仅官方 DeepSeek `deepseek-flash` / `deepseek-v4-pro`；每次请求按 1,048,576 token 的整窗上界预留 |
| 本地估算 | `--estimate-model --tokenizer-file .baseagent/tokenizers/deepseek-v4.json --max-total-tokens 20000 --max-completion-tokens 2048` | 对完整请求 JSON 分词，加 20% 与 256 token 余量；是工程估算，不是上界 |
| 金额软上限 | `--budget-cny N` | 按报告用量估算，派发前检查；默认 qwen-plus 单价（输入 0.8、输出 2 元/百万 token），可用 `--input-cny-per-million` / `--output-cny-per-million` 或 `BASEAGENT_LLM_*_CNY_PER_MILLION` 改 |

分词器下载：`uv run python examples/download_tokenizer.py`（固定官方 ZIP 校验和，不执行归档代码）。

## RAG（Project Assistant）的 embedding 与重排

```bash
# 离线：mock embedding，只验证流程
python -m applications.project_assistant index --corpus-root . --output-dir .baseagent/rag_index --metadata-file .baseagent/corpus_metadata.json --mock-embedding
```

真实 embedding 需要 `RAG_EMBEDDING_API_KEY`（或 `OPENAI_API_KEY`），可配 `RAG_EMBEDDING_BASE_URL`、`RAG_EMBEDDING_MODEL`、`RAG_EMBEDDING_DIMENSIONS`。默认检索模式 `hybrid`（BM25 + 向量，RRF `rrf_k=30`，vector:bm25 权重 `1:2`，`candidate_depth=20`）；重排默认关闭。问答模型沿用 CLI 的 `BASEAGENT_LLM_*` / `DEEPSEEK_*` 配置。

## 验证清单

- [ ] `uv run baseagent --eval-harness` 通过（确认安装，无需密钥）
- [ ] `uv run baseagent "Reply briefly." --root . --output-format json` 返回 `status: completed`，`usage.unknown_usage_calls` 为 0
- [ ] stderr 中的 `Session:` 与用量行正常；`--trace` 可看到模型步与工具名
- [ ] 换供应商后若要续跑旧的未完成轮次，确认已理解 `--accept-config-changes` 的含义
- [ ] RAG：`python -m applications.project_assistant status ...` 显示 `matches_current_corpus: true`

## 常见模式

| 场景 | 建议 |
| --- | --- |
| 多家供应商并存 | 始终显式 `--provider`，避免 `BASEAGENT_LLM_*` 隐式接管 |
| 自托管模型 | 单价设 0；`--max-context-bytes` 按模型窗口设置，参考 `examples/harness.minicpm5-local.json` |
| 看图 | 先确认供应商支持原生图片块；`--vision` 首次会发一次小试探请求，失败即本会话关闭发图 |
| 控制费用 | 同时使用 `--max-model-calls`、`--max-total-tokens` 或 `--budget-cny`；必要时 `--model-retries 0` |
| 慢速思考模型 | Anthropic 用 `--effort` 控制深度；配合 `--max-duration-seconds` 限制墙钟 |
| 共享配额的多个任务（库用法） | 共享一个 `RateLimiter`，`RetryMiddleware` 放在 `RateLimitMiddleware` 外层，使每次实际尝试都取令牌 |
