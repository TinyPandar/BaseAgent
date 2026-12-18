# Windows 平台支持

**导航**: [Wiki 目录](index.md) | 上一页: [模型与 MCP 协议细节](6-2-模型与-MCP-协议细节.md) | 下一页: [多环境部署](6-4-多环境部署.md)

<details>
<summary>相关源码文件</summary>

- `src/baseagent/tools/_windows_job.py`
- `src/baseagent/tools/process.py`
- `src/baseagent/tools/jobs.py`
- `src/baseagent/tools/editing.py`
- `src/baseagent/tools/critical_paths.py`
- `src/baseagent/session/store.py`
- `src/baseagent/mcp/transport.py`
- `src/baseagent/mcp/manager.py`
- `src/baseagent/mcp/trust.py`
- `src/baseagent/backends/sandbox.py`
- `.gitattributes`
- `docs/reference.md`、`docs/sandbox.md`

</details>

BaseAgent 在原生 Windows 上可以运行（不支持的只有 OS 命令沙箱 `--sandbox`）。本页记录与 Windows 相关的进程管理、文件锁、持久化位置和使用注意。BaseAgent 不读写注册表，也不修改系统环境变量，所有状态都存在文件里。

## 平台差异一览

| 关注点 | Windows 实现 | POSIX 实现 | 位置 |
| --- | --- | --- | --- |
| 命令进程树管理 | kill-on-close **Job Object**（`ctypes` 调用 kernel32），启动后立即附加 | 进程组 | `tools/_windows_job.py`、`tools/process.py` |
| 终止进程树 | `taskkill /PID <pid> /T /F`（`CREATE_NO_WINDOW`） | 向进程组发信号 | `tools/process.py`、`mcp/transport.py` |
| 会话锁 | `msvcrt.locking(..., LK_NBLCK, 1)` | `fcntl.flock(LOCK_EX \| LOCK_NB)` | `session/store.py` |
| 文件写锁 | `msvcrt.locking` | `fcntl.flock` | `tools/editing.py` |
| 后台任务存活检查 | `OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION)` | — | `tools/jobs.py` |
| 后台任务进程容器 | 通过 `_windows_job.py` 的 `WindowsJob` | 进程组 / 会话 | `tools/jobs.py` |
| MCP 服务器进程组 | `CREATE_NEW_PROCESS_GROUP \| CREATE_NO_WINDOW` | `start_new_session=True` | `mcp/transport.py` |
| SIGTERM 处理 | 不安装（Windows 下跳过） | 先停 MCP 服务器再按原信号退出 | `mcp/manager.py` |
| 用户配置目录 | `%APPDATA%\baseagent`（缺省 `~\AppData\Roaming\baseagent`） | `$XDG_CONFIG_HOME/baseagent` 或 `~/.config/baseagent` | `mcp/trust.py` |
| 关键路径识别 | Git Bash 风格 `/c/...` 转为 `c:/...`；`C:` 视为盘符根 | — | `tools/critical_paths.py` |
| OS 命令沙箱 | **不支持**（`win32`/`cygwin`/`msys` 抛 `SandboxUnavailable`，退出码 3） | macOS `sandbox-exec`、Linux `bwrap` | `backends/sandbox.py` |

## 持久化机制

BaseAgent 在所有平台上都用**文件**持久化：

| 数据 | 位置 |
| --- | --- |
| 会话、账本、事件、文件检查点 | SQLite 文件，默认 `.baseagent/sessions.sqlite3` |
| 会话锁 | 会话库旁的小锁文件（删除会话时保留，避免产生两个锁所有者） |
| spill 文件 | `<db 父目录>/spill/<session id>/` |
| 看图的图片 | `<db 父目录>/images/<session id>/`（`--vision`） |
| MCP 信任记录 | `<config home>/mcp-trust.json` |
| 模型凭据 | 进程环境或 `.env`（只读，不写回） |

导出、备份与新建文件使用**硬链接**实现不覆盖的原子发布；文档说明已在 Windows NTFS 工作区上测试通过，不支持硬链接的文件系统上操作会失败而不是替换已有产物（`docs/reference.md`）。

## Windows 使用注意

- 路径：README 与文档中的 `.venv/bin/python` 在 Windows 下换成 `.\.venv\Scripts\python.exe`；`docs/reference.md` 提供了 PowerShell 示例。
- 换行：`.gitattributes` 强制 `* text=auto eol=lf`。检索语料版本、金标证据哈希与若干字节比对测试依赖 LF，`core.autocrlf=true` 下的 CRLF 检出曾导致 Windows 测试失败。
- 隔离：原生 Windows 无 `--sandbox`；需要隔离时用 `--backend docker`。
- Job Object 只管理**进程生命周期**，不限制文件系统或网络访问；它在启动后才附加，因此不是对抗性的进程隔离保证（`docs/reference.md`「Tool execution contract」）。
- Skill 目录与 `AGENTS.md`：符号链接与目录联接（junction）一律拒绝（`ARCHITECTURE.md` 提到测试覆盖了「真实 Windows 目录联接拒绝」）。
