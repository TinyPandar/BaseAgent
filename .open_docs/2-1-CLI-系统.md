# CLI 系统

**导航**: [Wiki 目录](index.md) | 上一页: [架构设计](2-架构设计.md) | 下一页: [配置系统](2-2-配置系统.md)

<details>
<summary>相关源码文件</summary>

- `src/baseagent/main.py`
- `src/baseagent/__init__.py`
- `src/baseagent/__main__.py`
- `src/baseagent/cli_chat.py`
- `src/baseagent/chat/session.py`
- `src/baseagent/chat/events.py`
- `src/baseagent/tui/app.py`
- `src/baseagent/web/server.py`
- `src/baseagent/ui/launch.py`
- `src/baseagent/output.py`
- `applications/project_assistant/app.py`
- `docs/ui.md`
- `docs/output.md`

</details>

## 入口

| 入口 | 定义 | 说明 |
| --- | --- | --- |
| `baseagent` | `pyproject.toml` → `baseagent:main` | `src/baseagent/__init__.py` 从 `.main` 导出 `main` |
| `python -m baseagent` | `src/baseagent/__main__.py` | `raise SystemExit(main())` |
| `baseagent-ui` | `baseagent.ui.launch:main` | 启动 Chainlit 界面（需 `ui` extra） |
| `python -m applications.project_assistant` | `applications/project_assistant/__main__.py` | 仅从仓库 checkout 运行；子命令 `index`、`status`、`ask`、`history` |

`main()` 是「CLI 组合根」，签名为：

```python
def main(argv=None, *, configure_parser=None, capability_factory=None,
         model_factory=None, system_prompt=SYSTEM_PROMPT, backend_factory=None, reviewer_factory=None) -> int
```

文档字符串说明：应用只能扩展解析与组合。`backend_factory` 替换 `--backend docker` 的 `DockerBackend` 构造（测试与 Terminal-Bench fixture 注入假 Docker），`reviewer_factory` 替换 `--auto-review` 的评审模型，`model_factory` 用于注入模型（Project Assistant 的离线测试用它注入 `ScriptedModel`）。

## 命令路由

`main()` 的解析分两步：

1. **引导解析**：一个只认 `--config`、`--allow-write`、`--allow-command`、`--auto-approve` 的小解析器先读出 `--config`，用 `load_harness_config()` 加载为默认值，并只把**命令行上显式出现**的权限标志用于 `--mode` 冲突检查。
2. **完整解析**：`parser.set_defaults(**defaults)` 后正式解析；`--tool-package` / `--skills-dir` 若在命令行出现则整体替换配置中的列表。

随后按参数决定运行哪条路径：

```mermaid
flowchart TD
    A[解析参数] --> B{互斥运维操作?}
    B -- "--eval-harness" --> E1[离线评测场景]
    B -- "--list-tool-packages" --> E2[列出工具包]
    B -- "--mcp-trust / --mcp-untrust" --> E3[信任/撤销 .mcp.json]
    B -- "--list-sessions / --backup-db / --cleanup-days" --> E4[数据库级运维<br/>不带 --session]
    B -- "--resume / --inspect-session / --approve-tool / --events / ..." --> E5[会话级操作<br/>必须带 --session]
    B -- 否 --> C{有 prompt?}
    C -- 是 --> F[一次性任务<br/>默认 8/8/32，单 Agent]
    C -- 否 --> G[连续对话<br/>默认 16/16，wrap-up 提示 2]
    G --> H{--ui}
    H -- cli --> H1[cli_chat.run_chat]
    H -- tui --> H2[tui.app.run_tui]
    H -- web --> H3[web.server.serve]
```

`main.py` 中的关键约束（参数错误统一退出码 2）：

- 会话级操作需要 `--session` 且不能带 prompt；数据库级操作不能带 `--session` 或 prompt。
- `--main-agent`、`--max-workers` 只适用于连续对话，与一次性 prompt 一起使用是参数错误；用一次性 prompt 续接能派 subagent 的会话会被拒绝（退出码 1）。
- `--subtasks-config` 与 `--main-agent` 互斥；带 `--subtasks-config` 的新对话是单 Agent（它是命名子任务的调试入口）。
- `--vision-max-images`、`--image-detail`、`--image-token-cap` 只能与 `--vision` 一起用；`--vision` 不能与 `--preauthorize-model` 或 `--estimate-model` 同时使用。
- `--resolve-tool` 必须与 `--result-file` 成对；`--approve-tool` / `--deny-tool` 必须与 `--approval-digest` 成对。
- `--task-id` 只能与审批、对账、边界确认或取消操作一起使用。
- `--eval-harness` 使用隔离夹具，不能带 prompt、`--session`、`--root`。
- `--output-format json|jsonl` 只用于一次性任务与 `--resume`。

## 典型命令流

### 一次性任务

`baseagent "task" --root . [--mode ...]`：组装工具与中间件 → `run_agent`（单 Agent，不能派 subagent）→ 按 `--output-format` 输出。默认文本输出；`json` 在 stdout 只打印一个结果对象，`jsonl` 逐行输出元数据事件，最后一行 `type: "result"`。日志和 trace 走 stderr。

### 连续对话

三个前端共用 `baseagent.chat.ChatSession`（`docs/ui.md`）。新对话默认是能自己干活的 Agent、按需派 subagent（`--no-main-agent` 单 Agent，`--main-agent` 旧主 Agent），见 [Agent 与 subagent](6-5-Agent-与-subagent.md)；支持流式的供应商上回复默认边生成边显示（`--no-stream` 关闭）。

| 前端 | 实现 | 交互 |
| --- | --- | --- |
| CLI | `cli_chat.run_chat` | 逐行输入；审批 `Allow ...? [y/N]`；回合在后台线程运行，回复中可继续输入（插话） |
| TUI | `tui/app.py`（Textual） | 对话区、Subagents 面板、审批弹窗；F2 取消选中的 subagent，F3 取消全部，F4 停止本轮，F5 状态，Ctrl+Q 退出 |
| Web | `web/server.py`（FastAPI + SSE） | 默认 `http://127.0.0.1:8765/`；非本机地址必须 `--token`（或 `BASEAGENT_WEB_TOKEN`）；一个进程一个会话 |

对话内命令由 `ChatSession` 统一处理：`/status`、`/wait`、`/cancel <id|all>`、`/tell <id> <text>`、`/queue <text>`、`/continue [N]`、`/checkpoints`、`/undo [--force]`、`/rewind N [--force]`、`/jobs`、`/kill <id>`、`/side <问题>`、`/side-stop`、`/side-retry`、`/side-end`、`/exit`（`/quit`）。

### 运维操作（不需要模型密钥）

`--inspect-session`、`--task-tree`、`--events`、`--follow-events`、`--list-sessions`、`--export-session`、`--backup-db`、`--delete-session`、`--cleanup-days`、`--checkpoints`、`--rewind`、`--approve-tool` / `--deny-tool`、`--resolve-tool`、`--resolve-usage`、`--cancel-session` / `--clear-cancel`、`--shared-memory`。完整说明见 [命令参考](3-1-命令参考.md)。

## 集成点

| 集成对象 | 方式 |
| --- | --- |
| 配置 | `--config` → `baseagent.config.load_harness_config()`（见 [配置系统](2-2-配置系统.md)） |
| 环境变量 | `load_dotenv()` 加载 `.env`；`model_configuration()` 按命名空间读取凭据（见 [环境变量管理](2-3-环境变量管理.md)） |
| 模型 | `Model` / `AnthropicModel`，CLI 内部以延迟构造的 `LazyModel` 包装 |
| 能力 | `assemble_capabilities()`、`SkillCatalog` / `SkillMiddleware`、MCP 管理器 |
| 中间件 | `RepositoryMiddleware`（`AGENTS.md` 与漂移检查）、`ExecutionGuidanceMiddleware`、`RetryMiddleware`、共享预算的 `SharedBudgetMiddleware`、单写者的 `SingleWriterMiddleware` 等 |
| 会话 | `SessionStore`（SQLite），会话锁冲突时 `SessionBusy` |
| 执行环境 | `LocalBackend`（可选 `SandboxPolicy`）或 `DockerBackend` |
