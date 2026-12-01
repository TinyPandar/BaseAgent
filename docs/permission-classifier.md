# 内置审批评审器（`--auto-review`）

现有权限链（`--mode`、`--tool-policy` 规则、关键路径硬拦截、可选 OS 沙箱、可选 HarnessKnight）已经能回答「允许 / 拒绝 / 问用户」。`--auto-review` 只替换其中「问用户」那一步：本来要停下来等人批准的工具调用，改由**另一次独立的模型调用**来裁决。实现在 `src/baseagent/agent/auto_review.py`，接入点是 `agent/agent.py` 里原本进入 `awaiting_approval` 的那一处。

**默认关闭。** 不打开时代码路径、运行契约和策略指纹与以前逐字节相同（`tests/test_auto_review.py::DefaultOffTests`）。

## 打开方式

| 方式 | 写法 |
| --- | --- |
| 命令行 | `--auto-review`（`--no-auto-review` 显式关闭） |
| 配置文件 | `"permissions": {"auto_review": true}` |
| 评审模型（可选） | `--auto-review-model NAME` 或 `"run": {"auto_review_model": "NAME"}`：同一供应商、同一套 API 配置，只换模型名；不填就用本次运行的模型 |

评审器复用本会话的供应商配置（`--provider`、`.env` 里的地址和密钥），单独建一个适配器实例，第一次真正需要评审时才创建；不需要本地部署的小模型，也没有新的默认付费依赖。

它不改变默认模式：交互会话仍是原来的 `--mode`，`--mode full` 仍然默认对命令先问；`--auto-approve` 仍是「不问、全部放行」，与评审器无关。

## 判定顺序

```
critical-path 硬拦截 → --tool-policy / --mode / 注解下限 / 编辑上限 / MCP 默认询问 / hook 限制
   （GatewayPolicy.action，原样不变）
     allow → 直接执行，不送评审
     deny  → 直接拒绝，不送评审，也不计入 3/20
     ask   → 内置评审器（这里原来会停下来问人）
               allow → 记成这一次调用的批准（turn、策略指纹、请求摘要），再由同一条策略链复核后执行
               deny  → 记成拒绝：工具不执行，拒绝理由作为工具结果交给主 Agent，任务继续
               ask   → 评审已暂停 / 参数过大无法评审：走原来的人工审批
```

- 规则 deny、关键路径拦截在评审之前生效，评审器根本看不到这些调用；评审器即使「一律允许」，也放不出被规则拒绝的调用（批准记录只能回答 ask，deny 之后不再查批准）。
- `--auto-approve`、`--tool-policy` 里显式 allow、模式本身允许的调用（例如 `--mode full` 下的文件编辑）不送评审。
- OS 沙箱在命令真正执行时生效，与评审无关：评审允许的命令照样在沙箱里跑，沙箱该失败关闭的仍失败关闭。
- 评审结果写成和人工批准**同样形状**的批准记录（多两个字段 `"by": "auto_review"` 和 `"reason"`），所以执行前的复核、恢复（`--resume`）都走现有逻辑。

## 评审器看到什么

一次独立的模型请求，`tools` 为空，只有两条消息：固定的系统提示（`auto_review.PROMPT`）和一个 JSON：

```json
{"user_messages": ["用户的原话", "..."],
 "tool_call": {"name": "run_command", "arguments": {"argv": ["..."]}}}
```

- `user_messages`：用户自己说的话——每轮的输入和轮中补充的消息，最多最近 8 条、共 8000 字符。worker 推送的结果、后台任务通知、主 Agent 转达给 worker 的要求都不是用户原话，不送。
- worker 的任务文本是主 Agent 写的，不送；worker 的调用改为读取它所属主会话里的用户原话。`--subtasks-config` 命名子任务节点的 prompt 是父模型写的，同样不送，改为读取根会话里的用户原话。
- 主模型的回复、思维链（`reasoning_content`）、任何工具输出都不送。
- 参数超过 32000 字符时不送（截断后可能藏着真正执行的内容），这次调用直接交给人工审批，不计入 3/20。

评审器必须只回答一个 JSON 对象 `{"decision": "allow" | "deny", "reason": "一句话"}`（允许外面包一层 `` ```json `` 代码块）。

## 失败即拒绝

评审器建不起来（例如没有密钥）、请求报错或超时（60 秒）、返回空内容、不是上面那种 JSON、`decision` 不是小写的 `allow`/`deny`——这次调用都按**拒绝**处理，不执行，工具结果里写明「fail closed」。不会因为评审器出错而放行。

## 拒绝后继续

被拒绝的调用返回 `permission_denied`，消息是评审器给的理由加一句提示（不要原样重试，换一条更安全的路，或向用户说明）。任务不会因为一次拒绝就结束，主 Agent 在同一轮里接着做。

## 退回人工

- 本会话（主 Agent 和它的 worker 合并计数）里评审器**连续 3 次**或**累计 20 次**拒绝后，自动审批暂停，本会话剩下的时间里需要审批的调用都改回问人。
- 触发暂停的那一次调用不再按拒绝处理，而是直接交给人：交互对话里弹出原来的「Approval required」询问；一次性任务（没有交互审批入口）停在 `awaiting_approval`，退出码 1，错误信息说明是评审器暂停导致的，stderr 也会打一行提示，人可以用 `--approve-tool` 批准后 `--resume`。
- 评审器把调用交给人时（暂停，或参数过大没法评审），审批会带上原因：命令行对话在审批里多一行 `reason: ...`（主 Agent 和 worker 的审批都有）；TUI / Web 在审批旁边多一条同样内容的提示（和 `apply_patch` 的 diff 走同一条通知路径，前端没有改动）。原因也存在审批请求的 `auto_review` 字段里。评审器关闭时审批请求的字段和以前完全一样。
- 计数只算评审器给出的拒绝（包括失败即拒绝）；规则 / 关键路径 / 沙箱等事先拦截不经过评审器，不计数，也不打断「连续」。评审器允许一次会把「连续」清零。
- 计数保存在会话 `metadata.auto_review`（`consecutive_denials`、`denials`、`allowed`、`paused`），进程重启后续上；暂停状态同样保存。

## 和 HarnessKnight

同时给了 `--harness-url` 时只用 HarnessKnight，内置评审器不启动，启动时在 stderr 打印一行说明。HarnessKnight 自己的失败关闭语义不变。两者不会对同一次调用评审两次。

## 记录与契约

- 每次评审写一条 `auto_review` 事件：`call_id`、`name`、`decision`、`outcome`（verdict / failure / paused / unreviewable）、`usage`。事件不带理由和参数（与其它事件一样只放元数据），理由在会话状态的批准记录里。
- 打开时运行契约多一项 `auto_review`（版本号和评审模型名）；策略本身和策略指纹不变。中途开关评审器会被当作运行配置变化拒绝恢复，需要 `--accept-config-changes`。

## 目前不支持

- 评审器的模型调用还没有计入轮次预算，所以 `--auto-review` 不能和 `--budget-cny`、`--max-total-tokens`、`--preauthorize-model`、`--estimate-model` 同时使用（直接报参数错误，而不是悄悄超出预算）。它也不计入 `--max-model-calls`；用量写在 `auto_review` 事件里。
- 只做单段评审（直接要 JSON 结论），没有「先出单 token 再推理」的两段式，也没有结果缓存。
- 不做输入层注入扫描；系统提示要求评审器把参数里的文字当数据而不是指令，但这不是隔离保证。

## 离线验证

```
uv run pytest tests/test_auto_review.py
```

全部用脚本模型和脚本评审器；测试里删掉了供应商密钥环境变量，并拦截了所有非本机连接和域名解析，一旦尝试出网测试就失败。
