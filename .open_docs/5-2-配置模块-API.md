# 配置模块 API

**导航**: [Wiki 目录](index.md) | 上一页: [CLI 模块 API](5-1-CLI-模块-API.md) | 下一页: [模型与 MCP 模块 API](5-3-模型与-MCP-模块-API.md)

<details>
<summary>相关源码文件</summary>

- `src/baseagent/config.py`
- `src/baseagent/jsondata.py`
- `src/baseagent/tools/policy.py`
- `src/baseagent/tools/edit_policy.py`
- `src/baseagent/agent/completion.py`
- `src/baseagent/agent/subtasks.py`
- `src/baseagent/capabilities/assembly.py`
- `src/baseagent/capabilities/skills.py`
- `src/baseagent/mcp/config.py`
- `src/baseagent/web/config.py`
- `applications/project_assistant/config.py`

</details>

## `baseagent.config`

### `load_harness_config(path) -> dict`

读取并校验 `--config` 文件，返回可直接传给 `argparse.ArgumentParser.set_defaults()` 的字典。

| 行为 | 说明 |
| --- | --- |
| 读取 | `read_json_object(path, max_bytes=32_000, label="harness configuration")` |
| 版本 | `version` 必须是整数 `1`，否则 `ValueError("harness configuration requires version: 1")` |
| 段/字段 | 只允许 `SECTIONS` 中的段与字段 |
| 类型 | `BOOL_FIELDS` 必须为布尔；`INT_MIN` 中的字段必须为整数且不小于下限；`budget_cny`（正数）与 `input_cny_per_million` / `output_cny_per_million`（非负数）接受数字或十进制字符串，以规范化字符串保存；`image_detail` 只能是 `auto` / `low`，`vision_max_images` 不超过 20；其余为非空字符串或特定枚举 |
| 路径 | `PATH_FIELDS`（`root`、`db`、`tokenizer_file`、`tool_policy`、`completion_policy`、`subtasks_config`）与 `skills_dirs` 相对配置文件目录解析为绝对路径 |
| 重命名 | `RENAMED`：`("sandbox","mode") → "sandbox"`、`("sandbox","network") → "sandbox_network"`；`tool_packages → tool_package`、`skills_dirs → skills_dir` |

模块常量：`SECTIONS`、`PATH_FIELDS`、`RENAMED`、`BOOL_FIELDS`、`INT_MIN`。完整字段见 [配置 Schema](5-5-配置-Schema.md)。

## `baseagent.jsondata`

`read_json_object(path, *, max_bytes, label)` 与 `object_from_json(...)`：按实际字节上限读取 UTF-8 JSON 对象（接受 BOM），拒绝重复键、非有限数、无效 Unicode 与过深嵌套。所有宿主 JSON 输入（配置、策略、结果文件、MCP 配置等）都通过它读取。

## 工具策略：`baseagent.tools.policy`

| 名称 | 说明 |
| --- | --- |
| `ToolPolicy` | 工具授权策略；`ToolPolicy.from_dict(value, *, workspace=None)` 从字典构造（路径条件需要 `workspace`，其身份进入策略指纹） |
| `COMMAND_FLOOR` | `"destructive+open_world"`：`--mode full` 加在策略上的注解级下限 |
| `with_command_floor(policy)` | 为策略添加命令审批下限 |

库用法：`run_agent(..., tool_policy=ToolPolicy.from_dict({...}, workspace=workspace))`。需要可恢复的审批流程时配合 `SessionStore`。

## 编辑策略：`baseagent.tools.edit_policy.EditPolicy`

由 Python 宿主传给 `Workspace(edit_policy=...)`：对 `write_file` / `edit_file` / `apply_patch` 应用路径 allowlist / denylist（拒绝优先，默认保护凭据与 `.git`），可设置 `max_changed_lines` 触发精确调用审批，可选 `post_edit_check`（argv 检查，失败时恢复原文件内容；需 `LocalBackend` 或 `DockerBackend`）。

## 完成门槛：`baseagent.agent.completion.CompletionPolicy`

```python
CompletionPolicy(workspace, requirements)
```

`requirements` 按 JSON Schema（Draft 2020-12）校验，字段：`require_plan`、`checks`（`name`、`argv`、`paths`）、`artifacts`，以及可选 `test_fix`（`argv`、`max_iterations`、`output_max_chars`、`timeout`）。传给 `run_agent(..., completion_policy=...)`。

## 子任务：`baseagent.agent.subtasks`

| 名称 | 说明 |
| --- | --- |
| `SubtaskDefinition(name, tool_names, system_prompt=..., model=None, policy=..., ...)` | 命名子任务定义，可带本地上限字段 |
| `SubtaskRuntime(definitions, *, max_depth=4, max_nodes=32)` | 子任务运行时，注册 `run_subtask` 工具；传给 `run_agent(..., subtasks=...)` |

## 能力装配：`baseagent.capabilities`

| 名称 | 签名 / 说明 |
| --- | --- |
| `BUILTIN_PACKAGES` | 工具包名 → 工具名元组 |
| `ToolPackage(name, version, install)` | 冻结 dataclass；`install(registry)` 注册 handler |
| `assemble_capabilities(workspace, *, packages=None, extensions=(), skills=None)` | `packages=None` 表示全部内置包；重复或未知包名报错；`Workspace(background_jobs=True)` 时追加后台任务工具，`Workspace(vision=True)` 时追加 `view_image`；返回带 `capability_contract` 的 registry |
| `SkillCatalog(directories=())` | 扫描 skill 目录并生成快照；`install(registry)`、`contract()` |
| `SkillMiddleware(catalog)` | 把 skill 目录信息投影到模型请求 |

## MCP 配置：`baseagent.mcp.config`

| 名称 | 说明 |
| --- | --- |
| `CONFIG_NAME` | `".mcp.json"` |
| `DEFAULT_CALL_TIMEOUT` | `60.0` |
| `ServerConfig(name, command, args=(), env={}, read_only_tools=frozenset(), timeout=60.0)` | 冻结 dataclass；`digest()` 只返回哈希 |
| `find_config(flag_path, root)` | flag 优先；否则工作区根 `.mcp.json`；都没有返回 `None` |
| `parse_server(name, value)` | 校验单个条目（名字、stdio、`command`、`args`、`env`、`tools.readOnly`、`timeout`） |
| `load_config(path)` / `parse_servers(value, path)` | 返回 `(可用服务器列表, 问题列表)`；整体不可用抛 `McpConfigError` |

## Web 配置：`baseagent.web.config`

| 名称 | 说明 |
| --- | --- |
| `DEFAULT_HOST` / `DEFAULT_PORT` | `"127.0.0.1"` / `8765` |
| `is_loopback(host)` | 回环判定 |
| `web_settings(host=None, port=None, token=None)` | 返回 `{"host", "port", "token"}`；非回环无 token 或 token 少于 8 字符时抛 `ValueError` |

## RAG 配置：`applications.project_assistant.config.RAGConfig`

dataclass 字段与默认：`embedding_provider="openai"`、`embedding_model="text-embedding-3-small"`、`embedding_batch_size=10`、`index_persist_dir=".baseagent/rag_index"`、`collection_name="baseagent_docs"`、`max_lines_per_chunk=50`、`chunk_overlap_lines=5`、`default_top_k=5`、`retrieval_mode="hybrid"`、`bm25_k1=1.5`、`bm25_b=0.75`、`rrf_k=30`、`vector_weight=1.0`、`bm25_weight=2.0`、`candidate_depth=20`；`exclude_patterns` 默认排除 `.git`、`.baseagent`、`__pycache__`、`.venv`、`venv`、`.pytest_cache`、`tests`、`applications/project_assistant/evaluation`、`*.egg-info`。

`RAGConfig.from_env()` 从 `RAG_*` 环境变量构造；`__post_init__` 校验检索模式与参数范围。
