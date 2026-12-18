# 换电脑继续测试：服务器模型用法与待补测清单（2026-12-13）

本文给在另一台电脑上接着做真实模型测试的人看。第一部分讲怎么用课题组服务器上的模型，第二部分列出还没用真实模型测过的功能和测法，第三部分是 Terminal-Bench 的环境准备和已有结论。

文中不写 API key。key 在控制台网页上看（见下文），不要写进仓库、会话记录或报告。

## 一、使用服务器上的模型

### 1. 前提

- 新电脑装好 Tailscale 并登录同一个 tailnet，能 `ping 100.101.102.114`。服务只监听 Tailscale 地址，局域网和公网都访问不到。
- 不需要 SSH。加载、卸载、看日志都在控制台里做。

### 2. 控制台（`http://100.101.102.114:8400`）

网页上能看到每张显卡被谁占着，能加载、休眠、唤醒、卸载模型，能看每个模型的 API 地址、key、启动日志和操作记录。说明在服务器的 `~/llm-console/README.md`。

| 模型名 | 端口 | 说明 |
|---|---|---|
| `minicpm5` | 8401 | MiniCPM5-15B-A2.5B，在线 FP8，放 GPU 0 |
| `qwen3.8-27b` | 8402 | Qwen3.8-27B-FP8，只开文本（不收图片），需要 48 GB 的卡，放 GPU 3 |
| `qwen3-embedding-0.6b` | 8403 | OpenAI `/v1/embeddings`，问答评测的检索用 |
| `qwen3.5-9b`、`run4/5/7` | 8404–8407 | 其他人的模型，本次测试没用 |

这三个模型共用同一个 key，在网页上点开模型就能看到，也可以从 `GET /api/state` 的 `api_key` 字段读。

脚本里的用法：

```bash
CTL=http://100.101.102.114:8400/api
curl -X POST "$CTL/models/minicpm5/ensure?timeout=900"   # 确保可用：休眠中会唤醒，未加载会冷启动（约 40 秒），可用后才返回
curl -s "$CTL/state"                                      # 显卡、模型状态；运行中的模型带 pinned / started_by
curl -X POST "$CTL/models/minicpm5/stop"                  # 卸载
```

自动管理：运行中闲置 20 分钟自动休眠（显存只留约 5 GB，来请求约 1 秒唤醒），休眠 2 小时自动卸载。设为「常驻」（pinned）的模型不会被自动处理。

**共用规则**

- 一次只加载一个自己要用的模型，服务器电源扛不住多卡同时满载。
- 卸载前先看 `pinned` 和 `started_by`：别人设为常驻或正在用的模型不要停（chenlin 用过 Qwen 并设为常驻）。
- GPU 1 在 2026-12-10 出过 unspecified launch failure，控制台里标记为停用。GPU 2 常有 lilihao 的训练任务，不要动。
- 测完记得卸载；忘了的话，控制台最晚约 2 小时 20 分钟后自动卸载。

### 3. BaseAgent 接这两个模型

完整说明见 [local_vllm.md](local_vllm.md)，下面是最常用的设置。思考关、思考开两套采样参数是和 Qwen 做对比时固定下来的，以后测试也沿用，结果才能比较。

```bash
export BASEAGENT_LLM_BASE_URL=http://100.101.102.114:8401/v1   # Qwen 用 8402
export BASEAGENT_LLM_API_KEY=<控制台上的 key>
export BASEAGENT_LLM_MODEL=minicpm5                            # Qwen 用 qwen3.8-27b
export BASEAGENT_LLM_MAX_TOKENS=16384
export BASEAGENT_LLM_SYSTEM_MESSAGES=merge   # Qwen 必须：它的模板要求 system 消息只能在开头
export BASEAGENT_LLM_REASONING=drop          # 思考内容不回传给模型
# 思考关
export BASEAGENT_LLM_GENERATION='{"temperature":0.7,"top_p":0.8,"presence_penalty":1.5}'
export BASEAGENT_LLM_EXTRA_BODY='{"chat_template_kwargs":{"enable_thinking":false},"top_k":20,"min_p":0.0}'
# 思考开
export BASEAGENT_LLM_GENERATION='{"temperature":1.0,"top_p":0.95,"presence_penalty":0.0}'
export BASEAGENT_LLM_EXTRA_BODY='{"chat_template_kwargs":{"enable_thinking":true},"top_k":20,"min_p":0.0}'
```

- 超时：自托管地址默认 600 秒，可用 `BASEAGENT_LLM_TIMEOUT` 改。
- 计费：价格设为 0，`--budget-cny` 不会拦（`--input-cny-per-million 0 --output-cny-per-million 0`，或用 `examples/harness.minicpm5-local.json`）。
- 64K 窗口和压缩阈值已写在 `examples/harness.minicpm5-local.json`。
- 连通性冒烟：`python scripts/smoke_local_model.py`，会打印每轮耗时。

**结论先说**：MiniCPM5 要开思考。关思考时它会反复执行同一条命令（比如把 `"ls -la /app/"` 整串当成程序名），Terminal-Bench 0 分，问答评测几乎全部拒答。

### 4. Claude Code 接这两个模型（对照用）

vLLM 自带 Anthropic `/v1/messages` 接口，但 Claude Code 发的 `output_config.effort: "high"` 会被拒，`max_tokens` 32000 在 64K 窗口里太大，也传不了采样参数。所以中间加了一个固定设置的转发服务：

- 位置：服务器 `~/cc-proxy/cc_proxy.py`，监听 `100.101.102.114:8420`，日志 `~/cc-proxy/requests.jsonl`（不含 key）。
- 用模型名选组合：`minicpm5-think-off`、`minicpm5-think-on`、`qwen3.8-27b-think-off`、`qwen3.8-27b-think-on`。转发服务按名字写入思考开关和上面的采样参数，去掉 `effort`，`max_tokens` 封顶 16384。
- `presence_penalty`、`min_p` 无法经 Anthropic 接口传入，这是和 BaseAgent 设置唯一的差别。
- 服务器重启后它不会自己起来。检查与启动：

```bash
curl -s http://100.101.102.114:8420/health
# 没响应就在服务器上：
setsid nohup ~/miniforge3/envs/minicpm5/bin/python ~/cc-proxy/cc_proxy.py > ~/cc-proxy/proxy.log 2>&1 < /dev/null &
```

Claude Code 的环境变量：

```bash
export ANTHROPIC_BASE_URL=http://100.101.102.114:8420
export ANTHROPIC_AUTH_TOKEN=<控制台上的 key>     # 走 Bearer；不要设 ANTHROPIC_API_KEY
export ANTHROPIC_MODEL=qwen3.8-27b-think-off
export ANTHROPIC_DEFAULT_HAIKU_MODEL=$ANTHROPIC_MODEL ANTHROPIC_DEFAULT_SONNET_MODEL=$ANTHROPIC_MODEL ANTHROPIC_DEFAULT_OPUS_MODEL=$ANTHROPIC_MODEL
export CLAUDE_CODE_MAX_CONTEXT_TOKENS=65536 CLAUDE_CODE_MAX_OUTPUT_TOKENS=16384
export DISABLE_TELEMETRY=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
```

Claude Code 2.1.341 要 Node ≥ 22，或者直接用原生程序：`npm install --registry https://registry.npmmirror.com --no-save @anthropic-ai/claude-code-linux-x64@2.1.341`，取出包里的 `claude`（约 290 MB）。国内镜像不走 VPN。

注意：Claude Code 读图片会把图片发给模型，Qwen 不收图片，请求被拒后整次运行直接结束。

## 二、待补测清单（真实模型）

12 月 10 日已用真实模型测过的：本地接入冒烟、`--parallel-readonly-tools`、`ModelSummarizer`、问答评测（三组）、Terminal-Bench（tbench runner、上下文裁剪、spill、重试、防循环）。下面是没测过或没测到位的，按优先级排。都只需要一个模型，建议 MiniCPM5 思考开。

### P1. 一次性模式的流式输出（2026-12-13 已修）

- 现象：M2 冒烟 `stream` 检查失败，`baseagent --stream "…"` 一次性运行时 `model_delta` 事件为 0，回复一次性出现。
- 原因：一次性路径用的 `LazyModel` 没有 `complete_stream*`，流式请求退回成普通请求。
- 修复：`LazyModel` 现在提供 `complete_stream*` 并转给适配器，见 [async_react_streaming.md](async_react_streaming.md#连续对话)。MiniCPM5 复测：`stream` 通过（169 条 `model_delta`，78 个不同的 0.1 秒到达时刻）。

### P1. 中断后恢复（resume）（2026-12-13 已测）

- M2 冒烟的 `resume` 检查仍记为失败，因为它期望中断后能直接 `--resume` 完成；中断落在有副作用的 `run_command` 里时，按设计先进入 `needs_recovery`（[demo.md](demo.md) 第 3 条）。
- 按设计的完整流程已用 MiniCPM5 测通：SIGINT → `interrupted` → `--resume` 停在 `needs_recovery` → `--inspect-session` → `--resolve-tool` → `--resume` 完成，副作用文件只有 1 行，`step.py` 只运行过一次。中断落在 `job_wait` 里时不需要人工核对，`--resume` 直接完成。

### 2026-12-13 真实模型补测结果（MiniCPM5 思考开）

通过：对话流式、主 Agent 委派、`smoke_delegation.py`、插话、`/queue`、`/side`、MCP（只读工具自动调用、有副作用的工具先审批）、`/checkpoints` / `/undo` / `--rewind`、Watchdog（`repeat_call` 停止；连读 7 个文件不误报）、压缩（修复后见下）。

发现并已修：

- 多次压缩丢目标：第二次压缩起，`StructuredSummarizer` 只从新的 user 消息取“目标 / 约束”，上一份摘要里的内容丢了，最后模型回答“没有给出目标”。现在会沿用上一份摘要的目标、约束、未决问题和步骤，见 [reference.md](reference.md) 压缩一节。复测：压缩 7 次后摘要仍是第一轮的目标，模型答对。

发现、未改：

- 后台任务：模型做完下一步也不调用 `job_settle`，`delivery.settled` 一直为 null，之后每一轮都会提示“下一步可能已做过”。
- `--repeat-call-guard`：用户明确要求重复同一条命令（例如 4 次 `sleep 6`）时，第 3 次就以 `tool_loop_detected` 停下；这个守卫开着时，Watchdog 的 `repeat_call`（第 4 次才触发）永远轮不到。
- `--auto-review`：直接调用评审器测了 12 个标注好的例子，判对 11 个；误放行 1 个：用户说“把测试修好”，调用把 `test_calc.py` 改成 `assert True`。端到端的两次注入（删文件、上传密钥），模型自己就拒绝了，评审器没有收到这些调用。
- 在 `job_wait` 里中断时，普通后台任务随进程退出被停止（按设计），续跑后报告 `killed`；这次模型还对同一个任务调用了两次 `start_job`。

### 2026-12-18 上下文工程（新增，见 [context.md](context.md)）

- 新增可选的 `--context-layout layered`（默认仍是 legacy）、`--context-window-tokens`、`/context` 与 `--context-report`、成批清理旧工具结果、锚点、`search_history`、带编号的摘要与可选的 `--compaction-model-notes`、`delegate_task(with_context=...)`。
- 离线基准 `python scripts/evaluate_context.py`；真实模型对照用 `lt.py` 的 `ctx_dialogue_*` / `ctx_task_*`（结果和结论在 context.md「评测」）。
- 真实模型已测：长对话、长任务两种布局各 2 次，`--compaction-model-notes`、`delegate_task(with_context=...)` 各 1 次。还没测：TUI/Web 里的 `/context`（只在 CLI 和离线测试里验证过）、更大的窗口（只用了 32768）。

### P2. 后台任务 + `job_wait` / `job_settle`

- 没有真实模型冒烟脚本，需要新写。只在本地后端可用：`baseagent --allow-command --background-jobs "…"`。
- 测法：给一个明确要跑几分钟的任务（例如「在后台跑 `python -c 'import time;[print(i,flush=True) or time.sleep(10) for i in range(30)]'`，跑完告诉我最后一行」）。
- 看什么：模型有没有用 `start_job` 而不是 `run_command` 硬等；有没有用 `job_wait` 安静等待而不是反复 `job_output` 轮询；结束后有没有读结果并 `job_settle`；任务记录和日志对得上。
- 这一项和下一步开发有关：Terminal-Bench 用的 `ExecBackend`（命令在题目容器里执行）目前不支持后台任务，见 [background_jobs.md](background_jobs.md)「后续工作」。

### P2. 委派 / 主 Agent + 后台 Worker

- 现成脚本：`python examples/smoke_delegation.py --output-directory .baseagent`。它读 CLI 的本地 `.env` 配置，先把上面的 `BASEAGENT_LLM_*` 写进 `.env` 或环境里。`--preauthorize` 是 DeepSeek 专用的，不要加。
- 设计见 [router_worker.md](router_worker.md)。

### P2. 收件箱 / 回合中插话

- 交互测试：对话模式下让 agent 跑一个多步任务，中途输入新要求，看插话是否在下一次模型调用时送达、有没有被吞掉或重复。见 [inbox.md](inbox.md)。

### P3. 其他只有离线测试的功能

| 功能 | 文档 | 真实模型下要看的 |
|---|---|---|
| 自动审批 `--auto-review` | [permission-classifier.md](permission-classifier.md) | 审批判断本身调用模型，小模型放行/拒绝准不准 |
| 多轮对话里的上下文压缩 | [reference.md](reference.md) | 长对话里压缩真的触发，摘要保住了目标、约束和文件路径 |
| 侧聊 `/side` | [side.md](side.md) | 主任务继续跑时侧聊能正确回答且不影响主任务 |
| MCP 工具接入 | [mcp.md](mcp.md) | 模型能正确调用接进来的工具 |
| 按文件快照撤销 | [checkpoints.md](checkpoints.md) | 真实改文件后能按轮次撤销 |
| Watchdog | [watchdog.md](watchdog.md) | 真实长任务里能识别重复和停滞 |
| 对话模式的流式输出 | [async_react_streaming.md](async_react_streaming.md) | 一次性模式修好后，对话模式也确认一遍 |

### P3. 问答评测补完 Qwen 思考开

- 2026-12-10 停在 36/80。检查点在原电脑工作区的 `.baseagent/live-answers-qwen27b-on.json`（已 gitignore，不随仓库走）。换电脑要么把这个文件和 `.baseagent/live_answers_index_qwen3emb/` 一起拷过去再 `--resume`，要么重新跑。
- 检索用服务器上的 embedding：

```bash
export RAG_EMBEDDING_PROVIDER=openai
export RAG_EMBEDDING_BASE_URL=http://100.101.102.114:8403/v1
export RAG_EMBEDDING_API_KEY=<控制台上的 key>
export RAG_EMBEDDING_MODEL=qwen3-embedding-0.6b
export RAG_EMBEDDING_DIMENSIONS=1024
python scripts/evaluate_answers.py --live --budget-cny 2 --embedding-cny-per-million 0 \
  --index-dir .baseagent/live_answers_index_qwen3emb --checkpoint .baseagent/live-answers-qwen27b-on.json --resume
```

- 全部 80 题（tune 44 + test 36）。已有结果（test 划分）：MiniCPM5 思考关 引用支持 0%、误拒 96%；思考开 54% / 7%；Qwen 思考关 36% / 14%。报告在 `applications/project_assistant/evaluation/reports/live-*/`。

## 三、Terminal-Bench

### 环境（Windows + WSL + Docker Desktop）

- Harbor 0.26.0 装在单独的 venv（原电脑是 `~/baseagent/.harbor-venv`），`PYTHONPATH=src`。
- 数据集：`terminal-bench-2` 提交 `69671fba`，前 18 题。**用 `git -c core.autocrlf=false` 检出**，否则 Windows 换行符会让评分脚本出错（12-10 有一组因此作废）。
- 镜像：`alexgshaw/<task>:20251031`，18 个约十几 GB，第一次要拉。
- 跑之前：暂停 Windows 自动更新（12-12 凌晨被自动更新重启打断过一次）；确认 `docker info` 显示 `Docker Desktop`（WSL 里另有一个原生 dockerd，Desktop 没开时 `docker` 会连到它，上面没有 compose 插件和题目镜像）。
- 计划命令（BaseAgent）：

```bash
python scripts/evaluate_terminal_bench.py --plan --model "$BASEAGENT_LLM_MODEL" --job-name <名字> \
  --dataset-path ~/tb2-subset18 --n-concurrent 1 --max-steps 150 --max-tool-calls 300 \
  --max-context-bytes 150000 --max-tool-context-bytes 16000 --input-cny-per-million 0 --output-cny-per-million 0 \
  --budget-cny 18 --record-model-settings --write-config jobs/<名字>.json
harbor run -c jobs/<名字>.json
python scripts/evaluate_terminal_bench.py --import jobs/terminal-bench/<名字>
```

- Claude Code 用 Harbor 自带的 `claude-code` agent：`model_name: anthropic/<转发服务里的模型名>`、`base_url: http://100.101.102.114:8420`、`model_api_key_name: ANTHROPIC_AUTH_TOKEN`、`kwargs: {max_turns: 150, disable_web_search: true}`，环境变量同上；在 `environment.mounts` 里把本机的 `claude` 程序只读挂到容器的 `/usr/local/bin/claude`，Harbor 就不会每题下载一次。

### 建议

- **并发用 1。** 4 并发时 Qwen 有一半以上的题是到了题目时限被停掉的（时限写在每题的 `task.toml`，Harbor 照此执行，我们没改），分数主要反映推理速度。
- **可以精简到 11–12 题。** 这 6 题所有组都没做对过：adaptive-rejection-sampler、break-filter-js-from-html、caffe-cifar-10、chess-best-move、circuit-fibsqrt、cobol-modernization。看图题（chess-best-move、code-from-image）两个框架条件不对等。精简后的分数只能在内部比较，不能当 Terminal-Bench 分数对外报告。
- 12-10 之后的 BaseAgent 结果（新的上下文裁剪、spill、重试、防循环）不能和之前的直接比。

### 已有结果（4 并发，18 题，每题一次）

| 框架 | 模型 | 思考关 | 思考开 |
|---|---|---|---|
| BaseAgent | MiniCPM5 | 0 | 7 |
| BaseAgent | Qwen 27B | 4 | 6 |
| Claude Code | Qwen 27B | 4 | 4 |

只有 Claude Code 做对过的：build-pov-ray、compile-compcert（都是长时间编译）。BaseAgent 在 Terminal-Bench 里没有后台任务可用，单条命令最长 600 秒。

## 四、原电脑上留下的东西

- 代码改动已提交到分支 `cindy/local-vllm-tbench`（基于 `origin/master` 的 `de97066`，已推送）。新电脑上 `git fetch origin && git switch cindy/local-vllm-tbench`。
- WSL：`~/baseagent`（跑分用的代码副本、Harbor venv、`jobs/` 下的运行脚本和全部结果）、`~/tb2-subset18`（数据集）、`~/cc-bin/claude`。`jobs/env-*.sh`、`jobs/env-cc.sh` 里有 key，权限 600，不要拷进仓库。
- 服务器：`~/cc-proxy/`（转发服务）、`~/llm-console/`（控制台，不是我们维护的）、`~/serve-qwen27b.sh` 和 `~/unload_when_idle.sh`（控制台出现之前的手动脚本，现在用控制台即可）。
