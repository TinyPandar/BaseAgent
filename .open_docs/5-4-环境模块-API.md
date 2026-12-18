# 环境模块 API

**导航**: [Wiki 目录](index.md) | 上一页: [模型与 MCP 模块 API](5-3-模型与-MCP-模块-API.md) | 下一页: [配置 Schema](5-5-配置-Schema.md)

<details>
<summary>相关源码文件</summary>

- `src/baseagent/main.py`（`model_configuration`、`anthropic_configuration`、`anthropic_target`）
- `src/baseagent/backends/protocol.py`
- `src/baseagent/backends/local.py`
- `src/baseagent/backends/docker.py`
- `src/baseagent/backends/exec_backend.py`
- `src/baseagent/backends/sandbox.py`
- `src/baseagent/tools/workspace.py`
- `src/baseagent/mcp/trust.py`
- `docs/reference.md`（「Workspace backend 接口」）
- `docs/docker_backend.md`、`docs/sandbox.md`

</details>

> 本页包含两部分：**环境变量解析函数**（宿主如何从环境读取模型配置）与**执行环境（backend）API**——`ARCHITECTURE.md` 将「执行环境」列为独立一层，负责文件、指令、命令、哈希和环境身份。

## 一、环境变量解析函数（`baseagent.main`）

| 函数 | 签名 | 行为 |
| --- | --- | --- |
| `model_configuration` | `model_configuration(model_name=None, *, generic_only=False, provider=None)` | 返回完整供应商配置，不混用凭据。`provider=None` 保持原选择逻辑（有任一 `BASEAGENT_LLM_*` 用它，否则 `DEEPSEEK_*`）；`"openai-compatible"` / `"deepseek"` 强制命名空间；`"anthropic"` 只读 `ANTHROPIC_*`；`BASEAGENT_LLM_EXTRA_BODY` 必须是 JSON 对象 |
| `anthropic_configuration` | `anthropic_configuration(model_name=None)` | 缺 `ANTHROPIC_API_KEY` 抛 `ValueError`；返回 `{"provider": "anthropic", "model_name", "api_key_env": "ANTHROPIC_API_KEY", "base_url"}`（密钥本身留在环境中，由适配器读取） |
| `anthropic_target` | `anthropic_target(model_name=None)` | 返回 `(模型 ID, 端点)`，只读 `ANTHROPIC_MODEL` / `ANTHROPIC_BASE_URL`，从不读取凭据 |

MCP 信任库目录（`mcp/trust.py`）：`$BASEAGENT_CONFIG_HOME` → `$XDG_CONFIG_HOME/baseagent` 或 `~/.config/baseagent`（Windows：`%APPDATA%\baseagent`），文件 `mcp-trust.json`。

## 二、执行环境 API（`baseagent.backends`）

### `WorkspaceBackend` 协议

```python
@runtime_checkable
class WorkspaceBackend(Protocol):
    root: Path
    protected_paths: tuple[Path, ...]

    def contract(self) -> dict: ...
    def resolve_path(self, path: str) -> Path: ...
    def read_bytes(self, path: str, limit: int = 200_000) -> bytes: ...
    def file_hash(self, path: str) -> str: ...
    def get_instructions(self, path: str = ".") -> dict: ...
    def search_files(self, query: str, glob: str = "**/*") -> dict: ...
    def write_file(self, path: str, content: str, expected_sha256: str | None,
                   expected_instructions: str | None) -> dict: ...
    def delete_file(self, path: str, expected_sha256: str,
                    expected_instructions: str | None) -> dict: ...
    def execute(self, argv: list[str], *, timeout: float, output_limit: int = 20_000,
                cancellation=None) -> ToolResult: ...
```

实现约定（`backends/protocol.py` 与 `docs/reference.md`）：

- 操作参数使用相对项目路径；`root` / `resolve_path` 返回的是稳定的**命名空间标识**，消费方不得对其做宿主文件 I/O。
- 后端是可信扩展，负责字节读取限额、受保护路径与搜索过滤、指令范围及限额、原子写入（CAS、锁、原子发布必须在目标环境内完成）、命令期限/取消/输出限额与后代进程清理。
- `execute` 接收 argv，不自行拼成 shell 字符串。
- `delete_file` 只在文件仍是 `expected_sha256` 时删除（CAS），仅供 `apply_patch` 的 `delete` 使用，不是模型工具。
- `contract()` 返回不含凭据的实现版本、环境身份与配置；工具恢复契约绑定此信息，环境变化时拒绝恢复。
- 可选能力（`DockerBackend` 提供）：`restore_bytes`、`stat_files`、`file_mode`、`list_files`、`read_many`、`observe_many`；撤销、补丁回滚、`post_edit_check`、`grep`/`glob` 与漂移检查按「有没有这个方法」使用。

### 实现

| 类 | 构造 | 说明 |
| --- | --- | --- |
| `LocalBackend` | `LocalBackend(root, *, protected_paths=(), sandbox=None)` | 默认后端，本机文件与子进程；**不是沙箱**。Windows 用 kill-on-close Job Object 管理进程树，POSIX 用进程组 |
| `DockerBackend` | `DockerBackend(root, *, image=DEFAULT_IMAGE, network="none", cpus=..., memory=..., pids=..., protected_paths=(), runner=None, start=True, name=None, owner=None, check=True)` | 每次运行一个容器；工作区挂载到 `/workspace`，`.git` 只读，`.baseagent` 为 tmpfs |
| `ExecBackend` | `ExecBackend(channel, root, *, cancellation=None, file_op_timeout=...)` | Harbor 外部 agent 使用；`root` 必须是环境内的绝对 POSIX 路径；所有操作经 `environment.exec` |

### 沙箱（`backends/sandbox.py`）

| 名称 | 说明 |
| --- | --- |
| `MODES` | `("off", "read-only", "workspace-write")` |
| `PROTECTED_PARTS` | `(".git", ".venv", ".baseagent")`，与 Docker 后端一致 |
| `SandboxPolicy(mode="off", network=False)` | 传给 `LocalBackend(sandbox=...)`；在 `execute` 启动进程前套上 macOS `sandbox-exec` 或 Linux `bwrap` |
| `SandboxUnavailable` | 本机无法执行时抛出（CLI 退出码 3） |

### `Workspace` 与工具注册

```python
from baseagent.backends import LocalBackend
from baseagent.tools.workspace import Workspace, coding_tools

backend = LocalBackend("项目目录")
workspace = Workspace(backend=backend, allow_write=True, allow_command=True)
tools = coding_tools(workspace)
```

`Workspace(root=None, *, backend=None, allow_write=False, allow_command=False, allow_memory_publish=False, protected_paths=(), edit_policy=None, project_rules=True, max_command_timeout=60, background_jobs=False, shell_string_argv=False, vision=False, vision_max_images=4)` 保留工具权限、观察记录、编辑流程与验证记录；所有指令读取、漂移检查、`verify_command` 与完成门槛都通过同一个 backend 执行。`vision=True` 时能力装配追加 `view_image`（经同一个 backend 读图）；`shell_string_argv=True` 让 `run_command` 也接受整条 shell 命令字符串（按 `["bash", "-lc", ...]` 执行），只在 Terminal-Bench 适配器里打开，CLI 不用。
