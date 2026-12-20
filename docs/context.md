# 上下文工程：一次请求由什么组成、怎么排、怎么省、怎么找回

实现：`src/baseagent/agent/assembly.py`（清单、分层组装、锚点、subagent 上下文、token 估算）、`agent/spill.py` 的 `clear` 预算、`agent/compaction.py`（带编号的骨架摘要、`HybridSummarizer`）、`tools/memory.py` 的 `search_history`、`main.py` 的统一预算。离线基准：`scripts/evaluate_context.py`。

## 五层

| 层 | 内容 | 来源 |
| --- | --- | --- |
| 1 instructions | 系统提示词、执行规则、工具定义 | `messages[0]`、`ExecutionGuidanceMiddleware`、工具 schema |
| 2 project | 仓库规则（AGENTS.md）、技能目录 | `RepositoryMiddleware`、`SkillMiddleware` |
| 3 anchor | 已被摘要的那些轮次里的用户原话（只在 layered 布局） | `assembly.anchor_text` |
| 4 history | 旧轮次摘要、最近轮次原文、工具结果（spill 存根、清理后的指针）、收件箱消息、历史里的 harness 提示 | `project_history`、spill |
| 5 state | 计划和检查记录、未结束的后台任务、防循环/剩余步数提醒、完成要求、裁剪说明 | `RepositoryMiddleware`（计划）、`JobOwnerMiddleware`、`LoopGuard`、`agent.py` |

## 两种布局

`--context-layout legacy`（默认）原样发送中间件拼出来的请求，和以前逐字节相同，只多记一份清单。`--context-layout layered`：

```text
[system：系统提示词 + 执行规则 + 技能目录 + 布局说明]          ← 1，整个会话基本不变
[user：项目参考资料（AGENTS.md）+ 被摘要轮次的用户原话（锚点）]   ← 2、3，只在压缩时变化
[assistant：旧轮次摘要][最近轮次原文……本轮新增]                    ← 4，只在末尾追加
[user：当前状态（计划、任务、提醒……）]                              ← 5，每次重算，放最后
```

- **前缀缓存**：会变的内容都在最后，两次压缩/清理之间，一次请求和上一次相比只有末尾不同。legacy 把计划和检查记录插在系统提示词后面，计划一更新，后面整段的前缀缓存都失效。
- **角色**：只有一条 system 消息且在开头；历史里存着的 system 提示（Watchdog 提示、撤销通知）发送时改成带 `[harness 提示]` 标注的 user 消息，所以 Qwen 不再依赖 `BASEAGENT_LLM_SYSTEM_MESSAGES=merge`。
- **中间件不用改**：各中间件照旧插入消息，组装器按它们固定的开头（`assembly.classify`）认出来再归位；`tests/test_context_assembly.py` 钉住这些开头，改名会让测试失败。
- **裁剪**：历史（第 4 层）照旧交给 `ContextPolicy`，其余各层先拿出、裁剪后放回，限额扣掉它们的大小，所以整次请求仍不超过 `--max-context-bytes`。
- 布局记在会话里（`metadata.context_config`），继续同一会话时沿用；中途换布局属于运行配置变化，未完成的轮次需要 `--accept-config-changes`。

## 清单（两种布局都有）

每次请求在 `metadata["context"]["manifest"]` 记一份：每层和每个来源的消息数、字节、估算 token；工具定义；`prefix_reuse`（和本进程里上一次请求从开头起相同的字节数和比例，即前缀缓存最多能复用的部分；重启后的第一次请求没有可比的）；`first_volatile`（第一条每次都会变的消息的位置）。只记数字和来源名，不记正文。

- `baseagent --session S --context-report`（`--output-format json` 输出原始清单），对话里 `/context`。
- layered 布局（或 `--context-events`）每次请求另记一条 `context_manifest` 事件。
- token 是估算：有 `--tokenizer-file` 时可用 `TokenCounter(tokenizer)`；否则按字符类别（ASCII 约 4 字符/token，中日韩约 1.5 字符/token，其他约 2）。只用于报告和预算推导，不作为硬上限。

## 统一预算：`--context-window-tokens`

给出模型窗口（例如 MiniCPM5 的 65536），没有显式设置的限额由它推出：

| 推出的值 | 规则 |
| --- | --- |
| `--max-context-bytes` | (窗口 − 输出上限 − 余量) × 3.2 字节/token；输出上限取 `BASEAGENT_LLM_MAX_TOKENS` 或 `--max-completion-tokens`（默认 4096），余量 max(1024, 窗口/16) |
| `--max-tool-context-bytes` | min(16000, 字节上限 / 10) |
| 压缩窗口 | 触发点设在字节上限的 80%，在硬裁剪之前；压缩只保留最近轮次，这就是低水位，压完之后能连续追加好几轮 |
| spill 总量 | 字节上限 |
| 清理水位（layered） | 见下节 |

显式给出的值优先。3.2 字节/token 是保守值（实测代码/JSON 3.9–4.2，中文约 5），所以实际 token 用量低于窗口。

## 统一压缩器（layered）

layered 布局下，所有「把内容变小」的决定都由一个压缩器做（`agent/budget.py` 的 `ContextBudgeter`），取代 spill 的 single / total / age 预算、按水位清理和 `batch_fit`。每次请求前：

1. **一个预算**：字节上限减去上一次请求里其他各层的大小（来自清单：指令、工具定义、项目参考、锚点、状态块），剩下的是历史能用的。第一次请求按 14 KB 估。
2. **量一次**：按将要显示的样子量历史（工具结果按单条上限计）。不超过预算的 85% 就什么都不动（压缩自己的触发条件照常生效）。
3. **超过就按一条阶梯降级**，从代价最小、最容易找回的开始，一直降到 60%：

| 步骤 | 对象 | 变成 | 怎么找回 |
| --- | --- | --- | --- |
| 1 | 不是最新一步的旧工具结果（从最旧的开始） | 约 300 字节的指针 | `read_file` 指针里的路径、`read_history` |
| 2 | 最新一步的结果（从最大的开始） | 先变摘录（开头 + 结尾），不够再变指针 | 分段 `read_file` |
| 3 | 已经结束的早期轮次 | 跨轮摘要（强制压缩） | `read_history`、`search_history` |
| 4 | 当前这一轮较早的交换（最近 3 次保持原样） | 一段轮内摘要，每次调用一行：`[#编号] 工具 参数 -> 结论` | `read_history`、`search_history` |
| 5 | 轮内摘要太长或相邻 | 合并成一段，只留失败的调用和最近的几行，其余注明「用 search_history 查」 | `search_history` |

- **只降不升**：每个决定都记在会话里（spill 记录、`history_summary`、`turn_summaries`），之后不会撤回。所以两次降级之间，请求只在末尾增长，前缀缓存一直有效；降级是成批发生的，不是每步改一点。
- **轮内摘要**替换的是整段完整的交换（一次调用和它的全部结果），不会拆开调用和结果，不碰用户在回合中插的话。一轮结束后它仍然有效，直到被跨轮摘要覆盖（刚结束的那一轮太新，跨轮压缩不会动它）。
- **硬上限只是最后的检查**：`ContextPolicy` 仍在最后把关；如果阶梯没能降到预算以内，`context_budget` 事件里会记 `overflow: true`。正常情况下不该出现。
- 事件：`context_budget`（预算、前后大小、各步做了多少）、`tool_result_spilled`（reason `pointer` / `excerpt`）、`turn_summarized`、`turn_summary_merged`。
- **存下来的文件**在 `<会话库所在目录>/spill/<会话 id>/`，会话还在时一直保留（指针要靠它们找回原文）；`--delete-session` 和 `--cleanup-days --apply-cleanup` 删除会话时一并删除（2026-12-20 起；以前会一直留在磁盘上）。只在内存里运行（没有会话库）时用临时目录，进程退出即删除。
- legacy 布局不经过它，spill 的旧预算照旧；库用法里 spill 的 `clear_*` 和 `batch_fit` 选项仍只对 legacy 有效。

## 锚点：用户原话（layered）

摘要会转述、会丢东西，用户原话不会。锚点每次从只追加的原始记录里现取（`inbox.direct_inputs`：每轮的提问和回合中插话，不含 subagent 推送和任务通知），只放**已被当前摘要覆盖**的那些轮次的话（还在原文里的不重复放），所以：没压缩过的对话没有锚点；锚点只在压缩时变化。超出 `--context-anchor-chars`（默认 8000）时保留第一条和最近能放下的几条，中间的注明「用 search_history / read_history 查看」；单条超过 1500 字符截断并附编号。不需要额外存储，重启后结果相同。

## 摘要：带编号的骨架 + 可选模型补写

- layered 布局下 `StructuredSummarizer(indexed=True)`：每个步骤带原文编号（`[#12] read_file {...} -> ok: ...`），失败的调用另列「Failed attempts」，不随步骤窗口滚掉。legacy 摘要不变。
- `--compaction-model-notes`（可配 `--compaction-notes-model`）：`HybridSummarizer` 在骨架后面让模型按固定 JSON 字段补写「决策和理由 / 放弃的方案 / 下一步」，校验格式和长度，标明「模型撰写，可能有误」；任何失败（网络、超时、非 JSON、过长）都退回纯骨架，压缩本身不会因此失败。路径、编号、用户原话只来自骨架。每次压缩多一次模型调用，**还没有计入轮次预算**，所以不能和 `--budget-cny` / `--max-total-tokens` / `--preauthorize-model` / `--estimate-model` 同用（和 `--auto-review` 相同的限制）。

## 找回：`search_history`（layered）

在本会话的原始记录里搜索（包括被摘要的轮次、被清理或 spill 的工具结果，它们在原始记录里都是完整的）：多个词都出现（不区分大小写）或正则；可限定角色；返回消息编号和片段，再用 `read_history(编号)` 读全文。只在 layered 布局注册，默认工具列表不变。

## subagent 继承上下文：`delegate_task(with_context=...)`

| 值 | subagent 拿到的 |
| --- | --- |
| `none`（默认） | 只有任务描述（和以前一样） |
| `brief` | 用户原话（最早 3 条 + 最近 9 条，每条 600 字符内）、当前计划、历史摘要 |
| `recent:N` | brief 再加最近 N 轮的文字版：消息、工具调用和参数、每个结果一行结论（不含工具原文） |

上限 12000 字符，超出时先去掉最早的部分。上下文放在任务前面，标明「参考资料，不是新的任务」；`/status` 和推送里显示的仍是原来的任务描述。

## 评测

离线基准（`python scripts/evaluate_context.py --report r.json`，不调模型，2026-12-20，统一压缩器）：

| 场景 | 布局 | 事实保住 | 平均 token | 前缀复用 | 触发硬裁剪的请求 |
| --- | --- | --- | --- | --- | --- |
| 14 轮长对话（多次压缩） | legacy | 4/6 | 6837 | 0.81 | 0 |
| | layered | **6/6** | **6481** | **0.85** | 0 |
| 90 步单轮长任务 | legacy | 1/2 | 22790 | 0.54 | 78 |
| | layered | **2/2** | **17058** | **0.78** | **0** |
| 一步并行读 10 个 9 KB 文件（上限 45 KB） | legacy | 0/1（全部缩成预览） | 6584 | 0.23 | 0 |
| | layered | **1/1**（摘录 + 指针，内容都在文件里） | **4425** | 0.47 | 0 |
| 150 步单轮任务（上限 40 KB，指针本身就放不下） | legacy | 0/2 | 10154 | 0.31 | 143 |
| | layered | **2/2**（轮内摘要） | **7563** | **0.71** | **0** |

legacy 丢掉的是第 8 轮的早期决定（摘要只保留前 6 条用户原话）和只在早期工具结果里出现的标记；layered 前者在锚点里原样保留，后者能用 `search_history` 找回。长对话里 layered 平均多 7% token（参考块和锚点）。

真实模型对照（MiniCPM5 思考开，`--context-window-tokens 32768`，每种布局 2 次，2026-12-18；`.baseagent/live-tests/lt.py` 的 `ctx_*`）：

| 场景 | 布局 | 结果 | vLLM 前缀缓存命中率（`/metrics`） | 离线代理「前缀复用」 |
| --- | --- | --- | --- | --- |
| 15 轮对话，最后问目标、约束、第 8 轮的决定、早期文件里的值 | legacy | 2 次都答不出决定和文件值（「没有记录，无法确认」） | 0.862 / 0.947 | 0.887 / 0.945 |
| | layered | 2 次都答对决定（锚点）；1 次用 `search_history` + `read_history` 找回文件值，1 次因用户说了「不要读文件」没去查 | 0.879 / 0.787 | 0.879 / 0.800 |
| 单轮读 31 个文件再回答 | legacy | 2 次都完成；硬裁剪 27、28 次 | 0.399 / 0.306 | 0.572 / 0.390 |
| | layered | 1 次完成（裁剪 26 次）；1 次模型只读了 5 个文件就声称读完（裁剪 0 次，命中率 0.758） | 0.758 / 0.393 | 0.773 / 0.494 |

- 离线代理和 vLLM 实测命中率基本一致（差距多在 0.03 以内），可以用离线基准评估缓存影响。
- 长对话：layered 保住了早期决定，这是锚点的直接效果；命中率两种布局相当（各有高低，压缩时都会断一次）。
- `--compaction-model-notes`（`ctx_notes`）：压缩摘要里出现了模型补写的「Approaches ruled out: 方案 A（加缓存层）：缓存失效难处理」，最后问「为什么不用方案 A」答对。
- `delegate_task(with_context=...)`（`ctx_inherit`，agent 模式）：用户要求「把目标和约束一起交给 subagent」时，模型自己选了 `with_context="brief"`，subagent 收到了用户原话，结果回来后 Agent 接着给出结论。
- 长任务：MiniCPM5 喜欢在一步里并行发出 10 个左右的 `read_file`，一批结果就超过 32K 窗口的输入上限，成批清理只能处理已经变旧的结果，管不到同一批，所以 layered 也触发了硬裁剪；那次模型偷懒只读 5 个文件，是模型行为，不是布局造成的（同一布局另一次读全了）。

## 还没做

- 极长的单轮任务已由压缩器第 4、5 步（轮内摘要及其合并）处理（2026-12-20）；还没用真实模型验证。
- 一步并行返回的结果放不下的情况由压缩器第 2 步处理，还没有用真实模型重跑长任务验证。
- 模型补写摘要的用量没有进入轮次预算。
- 估算 token 不是分词器计数；vLLM 目前不回传缓存命中的 token 数，前缀复用是离线代理指标（可与 vLLM `/metrics` 的前缀缓存命中率对照）。
- layered 还不是默认：等真实模型对照稳定后再切换。
