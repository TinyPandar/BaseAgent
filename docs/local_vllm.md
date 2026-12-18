# 自托管 OpenAI 兼容服务（vLLM，以 MiniCPM5 为例）

本地或内网的 vLLM 服务走 `BASEAGENT_LLM_*` 命名空间（OpenAI 兼容），不读 `DEEPSEEK_*`。`--provider openai-compatible`（或配置文件 `run.provider`）可以强制只读这一组变量。

## 环境变量

| 变量 | 作用 |
|---|---|
| `BASEAGENT_LLM_BASE_URL` | 例如 `http://100.101.102.114:8401/v1`（Tailscale 直连） |
| `BASEAGENT_LLM_API_KEY` | 服务端的 key；只在发请求时读，不写进会话、元数据或日志 |
| `BASEAGENT_LLM_MODEL` | `minicpm5` |
| `BASEAGENT_LLM_EXTRA_BODY` | 原样并入请求体。思考开关：`{"chat_template_kwargs":{"enable_thinking":false}}` / `true`；vLLM 专有采样参数（`top_k`、`min_p`、`repetition_penalty`）也放这里 |
| `BASEAGENT_LLM_GENERATION` | 标准采样参数 JSON：`temperature`、`top_p`、`seed`、`stop`、`frequency_penalty`、`presence_penalty` |
| `BASEAGENT_LLM_MAX_TOKENS` | 每次请求的 `max_tokens`。不设则不发送，由服务端用「上下文剩余」做上限 |
| `BASEAGENT_LLM_TIMEOUT` | 单次请求超时（秒）。不设时：回环、私网、Tailscale（`100.64.0.0/10`）地址默认 **600 秒**，其它地址仍是 30 秒 |
| `BASEAGENT_LLM_INPUT_CNY_PER_MILLION` / `BASEAGENT_LLM_OUTPUT_CNY_PER_MILLION` | `--budget-cny` 计费单价；本地模型设 `0` |
| `BASEAGENT_LLM_SYSTEM_MESSAGES` | `keep`（默认）原样发送；`merge` 只发一条开头的 system：开头连续的 system 合并，对话中间的 system（如上下文裁剪提示）改成标明来自 harness 的 user 消息。Qwen3.5/3.8 的模板遇到非开头的 system 会返回 400 |
| `BASEAGENT_LLM_REASONING` | `keep`（默认）保存回复里的 `reasoning` 字段并在后续请求里发回（DeepSeek 思考模式需要）；`drop` 不保存、不发回，只记 reasoning token 数。流式路径本来就不保存 |

`BASEAGENT_LLM_TIMEOUT` / `MAX_TOKENS` / `GENERATION` / `SYSTEM_MESSAGES` / `REASONING` / `*_CNY_PER_MILLION` 只在使用 `BASEAGENT_LLM_*` 时生效，不影响 DeepSeek / Anthropic。

### 端点

明文 HTTP 只允许回环地址和 Tailscale 地址（`100.64.0.0/10`，WireGuard 加密）。普通局域网 IP 要用 HTTPS（或经 SSH 隧道走 `127.0.0.1`）。

### 超时与重试

OpenAI SDK 自身不重试（`max_retries=0`），重试由 `--model-retries` 负责（默认 2，示例配置里是 1）。超时按「每次读」计算；回合截止时间 `--max-duration-seconds` 和 Terminal-Bench 的题目墙钟始终是更紧的上限。

### 计费

本地模型不计费：单价设为 0 后，`--budget-cny` 永远不会拦截。两个单价都是 0 时，没有上报 usage 的调用也不会让预算判定为「花费未知」。优先级：命令行 `--input-cny-per-million` / `--output-cny-per-million` > 配置文件 `run.input_cny_per_million` / `run.output_cny_per_million` > 环境变量 > 默认 qwen-plus 单价（0.8 / 2）。

## 64K 上下文

`--context-window-tokens 65536` 可以从窗口推出下表的字节上限、压缩触发点和单条工具结果上限（显式设置优先），配合 `--context-layout layered` 还会成批清理旧工具结果，见 [context.md](context.md)。

MiniCPM5 的 `max_model_len` 是 65536。实测分词：代码 / 英文约 4.2 字节/token，JSON 转义后的工具输出约 3.9 字节/token，中文约 5 字节/token。`examples/harness.minicpm5-local.json`：

| 设置 | 值 | 说明 |
|---|---|---|
| `max_context_bytes` | 150000 | 单次请求输入（含工具 schema）的字节上限；超出时先删整段旧回合，再删当前回合中间的交换。按 3.9 B/token ≈ 38K token，按保守的 3.2 B/token ≈ 47K token |
| `BASEAGENT_LLM_MAX_TOKENS` | 16384 | 生成空间；47K + 16K < 65536 |
| `compaction_window_tokens` | 65536 | 跨回合自动摘要（只摘要已完成的旧回合） |
| `compaction_reserve_tokens` / `compaction_safety_tokens` | 16384 / 12288 | 触发点 (65536 − 16384 − 12288) × 4 = 147456 字符，在 150000 字节的硬上限之前 |
| `max_tool_context_bytes` | 16000 | 单条工具结果进上下文的摘录上限（默认 4000） |

单个回合内（Terminal-Bench 每题就是一个回合）不做摘要，靠 `max_context_bytes` 裁剪。

## 跑通

```bash
export BASEAGENT_LLM_BASE_URL=http://100.101.102.114:8401/v1
export BASEAGENT_LLM_API_KEY=...            # 服务端 key
export BASEAGENT_LLM_MODEL=minicpm5
export BASEAGENT_LLM_MAX_TOKENS=16384
export BASEAGENT_LLM_EXTRA_BODY='{"chat_template_kwargs":{"enable_thinking":false}}'

baseagent --eval-harness                     # 离线脚本模型，检查 harness 本身
python scripts/smoke_local_model.py --thinking both --report smoke-minicpm5.json
baseagent --config examples/harness.minicpm5-local.json --root ./proj --allow-write --allow-command "..."
```

`scripts/smoke_local_model.py` 在临时目录里用真实模型跑两个小任务（按规格写模块、修 bug 让 unittest 通过），结果由脚本自己导入 / 跑测试核对。报告逐轮记录耗时、prompt / completion token、该轮请求的工具调用，以及回传给模型的错误工具结果。

CLI 每个回合把 `run_settings`（模型、思考开关、`extra_body`、采样、`max_tokens`、请求超时、`model_retries`、单价、`budget_cny`、生效的步数 / 调用 / 上下文上限和摘要配置）写进会话元数据，不含密钥。

### 2026-12-09 实测（MiniCPM5-15B-A2.5B FP8，经 Tailscale）

| 任务 | 思考 | 结果 | 模型调用 | 工具调用 | 每轮耗时 均值 / 最大 | 总耗时 |
|---|---|---|---|---|---|---|
| fix-bug | 关 | 通过 | 8 | 8 | 0.60 / 1.25 s | 5.1 s |
| write-function | 关 | 通过 | 7 | 7 | 0.78 / 1.11 s | 5.7 s |
| fix-bug | 开 | 通过 | 7 | 9 | 1.02 / 1.99 s | 7.6 s |
| write-function | 开 | 通过 | 8 | 8 | 0.97 / 1.36 s | 8.1 s |

生成约 200–250 token/s。错误工具结果（`argv` 传成字符串、编辑前文件已变、测试退出码 1）都正常回传，模型随后自行纠正。另有一次直接探测里，思考关闭时模型没调工具就编了答案；思考开启时正确调用了工具。

## Terminal-Bench

见 [terminal_bench.md](terminal_bench.md)「自托管模型」。

## 模型对比的统一设置（MiniCPM5 vs Qwen3.8-27B，2026-12-10）

两个模型使用同一组设置，每次运行的 `*.run.json` 与每题的 `metadata.model_settings` / `limits` / `harness` 都有记录：

| 项 | 思考关 | 思考开 |
|---|---|---|
| `temperature` / `top_p` | 0.7 / 0.8 | 1.0 / 0.95 |
| `top_k` / `min_p` / `presence_penalty` | 20 / 0 / 1.5 | 20 / 0 / 0 |
| `max_tokens` | 16384 | 16384 |
| 服务端上下文 | 65536（两边都按 MiniCPM5 的上限） | 同左 |
| `SYSTEM_MESSAGES` / `REASONING` | `merge` / `drop` | 同左 |

采样取两个模型官方推荐值的交集（两家的非思考、思考推荐几乎一致）。Terminal-Bench 上限：`max_steps` 150、`max_tool_calls` 300、`max_command_timeout_sec` 600、`max_context_bytes` 150000、`max_tool_context_bytes` 16000、并发 4。最初的 60 步上限在 2–4 分钟内就被用完（题目墙钟 15 分钟到 3 小时），改成由墙钟约束。

Terminal-Bench 适配器里的 harness 选项（两个模型相同）：

- `run_command` 也接受一整条 shell 命令字符串，按 `["bash", "-lc", ...]` 执行（`Workspace(shell_string_argv=True)`，只在 Terminal-Bench 打开；CLI 仍是不经 shell 的 argv 列表）。思考关闭时 MiniCPM5 有 58% 的命令把 `argv` 写成字符串，并会在同一个错误上原地重复直到步数用完。
- 参数校验错误会说明期望的类型、缺少的字段、允许的字段 / 取值 / 格式（只给类型和字段名，从不回显参数值），例如 `argv: schema rule 'type' failed: expected array, got string`。
- 每题在 `agent/baseagent-transcript.json` 保存脱敏后的完整对话。

## 2026-12-10 夜间运行记录：GPU 故障

- 00:12 Qwen3.8-27B 所在的 GPU 1（RTX 4090，PCI 0000:27:00.0）出现 `CUDA error: unspecified launch failure`，随后 `nvidia-smi` 报 `Unable to determine the device handle for GPU1: Unknown Error`。
- 之后这台服务器上任何新进程都无法初始化 CUDA（`CUDA unknown error`，GPU 0 / 3 都一样）；00:30 已在运行的 MiniCPM5（GPU 0）也以 `Triton Error [CUDA]: unknown error` 退出。另一个用户在 GPU 2 上的训练进程没有受影响。
- 恢复需要 root：重置 GPU 1 或重启服务器（没有免密 sudo，也不应在别人训练时重启）。
- 恢复后：`scripts/serve_minicpm5_gpu0.sh`、`~/serve-qwen27b.sh`（GPU 3；`~/vllm-gpu1-workaround` 只为跳过 vLLM 对 GPU 1 的 NVML 查询，GPU 1 恢复后可删掉那一行 `PYTHONPATH`）、`~/serve-embed.sh`（CPU 上的 Qwen3-Embedding-0.6B，给 `evaluate_answers.py --live` 用）；然后在 WSL 里 `setsid nohup ~/baseagent/jobs/run-all-tb.sh > ~/baseagent/jobs/run-all-tb.log 2>&1 < /dev/null &`。
- 故障前完成的、因 harness 修改而作废的运行都保留在 `jobs/terminal-bench/ABORTED-*` / `INVALID-*`，不计入结果。
