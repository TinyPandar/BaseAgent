# 配置 Schema

**导航**: [Wiki 目录](index.md) | 上一页: [环境模块 API](5-4-环境模块-API.md) | 下一页: [高级主题](6-高级主题.md)

<details>
<summary>相关源码文件</summary>

- `src/baseagent/config.py`
- `src/baseagent/main.py`（各参数的 argparse 定义与默认值）
- `src/baseagent/capabilities/assembly.py`（`BUILTIN_PACKAGES`）
- `src/baseagent/backends/sandbox.py`（`MODES`）
- `examples/harness.coding.json`
- `examples/harness.readonly.json`
- `docs/reference.md`（「Capability packages and local skills」）

</details>

本页描述 `--config` 宿主配置文件（version 1）的完整结构，来源为 `src/baseagent/config.py` 的 `SECTIONS` 与校验逻辑。

## Schema 结构图

```mermaid
classDiagram
    class HarnessConfig {
        +int version = 1
        +Workspace workspace
        +Capabilities capabilities
        +Permissions permissions
        +Run run
        +Sandbox sandbox
        +Policies policies
    }
    class Workspace { +path root; +path db }
    class Capabilities { +string[] tool_packages; +path[] skills_dirs }
    class Permissions { +bool allow_write; +bool allow_command; +bool allow_memory_publish; +bool auto_approve; +bool auto_review }
    class Sandbox { +string mode; +bool network }
    class Policies { +path tool_policy; +path completion_policy; +path subtasks_config; +string[] test_command; +int test_fix_max_iterations; +int test_fix_output_max_chars }
    class Run { 模型 · 上限 · 金额 · 上下文 · spill · compaction · 守护 · 估算 · 看图 }
    HarnessConfig --> Workspace
    HarnessConfig --> Capabilities
    HarnessConfig --> Permissions
    HarnessConfig --> Run
    HarnessConfig --> Sandbox
    HarnessConfig --> Policies
```

## 字段说明

### 顶层

| 字段 | 类型 | 必需 | 说明 |
| --- | --- | --- | --- |
| `version` | 整数 | 是 | 必须为 `1` |

### `workspace`

| 字段 | 类型 | 对应参数 |
| --- | --- | --- |
| `root` | 路径（相对配置文件目录） | `--root` |
| `db` | 路径 | `--db` |

### `capabilities`

| 字段 | 类型 | 对应参数 | 规则 |
| --- | --- | --- | --- |
| `tool_packages` | 字符串数组 | `--tool-package` | 元素唯一且属于 `coding` / `memory` / `shared-memory`；空数组表示不启用内置工具；省略表示全部 |
| `skills_dirs` | 字符串数组 | `--skills-dir` | 元素唯一、非空；`[]` 在该 profile 中禁用 skill |

### `permissions`（全部为布尔）

| 字段 | 对应参数 | 说明 |
| --- | --- | --- |
| `allow_write` | `--allow-write` | 文件写入 |
| `allow_command` | `--allow-command` | 子进程命令 |
| `allow_memory_publish` | `--allow-memory-publish` | 发布/撤回共享笔记 |
| `auto_approve` | `--auto-approve` | 仅 `--mode full` 生效，其它模式下忽略 |
| `auto_review` | `--auto-review` | 内置审批评审器 |

### `sandbox`

| 字段 | 类型 | 对应参数 | 规则 |
| --- | --- | --- | --- |
| `mode` | 字符串 | `--sandbox` | `off` / `read-only` / `workspace-write` |
| `network` | 布尔 | `--sandbox-network` | |

### `policies`

| 字段 | 类型 | 对应参数 | 规则 |
| --- | --- | --- | --- |
| `tool_policy` | 路径 | `--tool-policy` | |
| `completion_policy` | 路径 | `--completion-policy` | |
| `subtasks_config` | 路径 | `--subtasks-config` | |
| `test_command` | 字符串数组 | `--test-command` | 非空 argv，元素为非空字符串 |
| `test_fix_max_iterations` | 整数 ≥ 0 | `--test-fix-max-iterations` | |
| `test_fix_output_max_chars` | 整数 ≥ 1 | `--test-fix-output-max-chars` | |

### `run`

| 分组 | 字段 | 类型与下限 |
| --- | --- | --- |
| 模型 | `model`（非空字符串）、`provider`（`openai-compatible` / `deepseek` / `anthropic`）、`thinking`（`adaptive` / `disabled` / 整数 ≥ 1024）、`effort`（`low` / `medium` / `high` / `xhigh` / `max`）、`auto_review_model`（字符串） | |
| 上限 | `max_steps` ≥ 1、`max_model_calls` ≥ 1、`max_tool_calls` ≥ 0、`max_total_tokens` ≥ 1、`max_completion_tokens` ≥ 1 | 整数 |
| 时长 | `max_duration_seconds` | 正的有限数 |
| 重试 | `model_retries`、`tool_retries` | 整数 0–4 |
| 上下文 | `max_context_bytes` ≥ 256、`max_tool_context_bytes` ≥ 256、`project_rules`（布尔） | |
| compaction | `compaction_max_chars` ≥ 0、`compaction_keep_turns` ≥ 1、`compaction_window_tokens` ≥ 0、`compaction_reserve_tokens` ≥ 0、`compaction_safety_tokens` ≥ 0、`compaction_tail_chars` ≥ 0、`compaction_min_tail_items` ≥ 1、`compaction_max_tail_items` ≥ 1、`compaction_min_prefix_chars` ≥ 0、`compaction_max_input_chars` ≥ 1 | 整数 |
| spill | `spill_enabled`（布尔）、`spill_threshold_tokens`、`spill_single_chars`、`spill_total_chars`、`spill_max_age_turns`、`spill_old_preview_chars`、`spill_preview_chars`、`spill_head_lines`、`spill_tail_lines` | 整数 ≥ 0 |
| 守护 | `wrapup_hint_steps` ≥ 0、`repeat_call_guard`（布尔）、`dedupe_reads`（布尔） | |
| 估算与预授权 | `estimate_model`（布尔）、`preauthorize_model`（布尔）、`tokenizer_file`（路径）、`estimate_margin_percent` ≥ 0、`estimate_fixed_margin` ≥ 0、`request_bound_profile`（只能是 `deepseek-context-v1`） | |
| 金额预算 | `budget_cny`（正数）、`input_cny_per_million`、`output_cny_per_million`（非负数，自托管模型可为 0） | 数字或十进制字符串，以规范化字符串保存 |
| 看图 | `vision`（布尔）、`vision_max_images`（1–20）、`image_detail`（`auto` / `low`）、`image_token_cap` ≥ 1 | 后三项要求 `vision` 为真，否则启动时参数错误；`vision` 不能与 `estimate_model` / `preauthorize_model` 同时为真 |
| 其它 | `trace`（布尔）、`background_jobs`（布尔） | |

## 示例配置

```json
{
  "version": 1,
  "workspace": {"root": "..", "db": "../.baseagent/sessions.sqlite3"},
  "capabilities": {"tool_packages": ["coding", "memory"], "skills_dirs": ["skills"]},
  "permissions": {"allow_write": true, "allow_command": true, "auto_approve": false},
  "sandbox": {"mode": "workspace-write", "network": false},
  "run": {
    "provider": "deepseek",
    "max_steps": 16,
    "max_tool_calls": 64,
    "model_retries": 2,
    "background_jobs": false
  },
  "policies": {"tool_policy": "tool-policy.commands.json"}
}
```

## 校验规则

1. 文件 ≤ 32 KB，UTF-8 JSON 对象；任意层级重复键、非有限数（含指数溢出）被拒绝。
2. `version` 必须为整数 `1`。
3. 顶层只允许 `version` 与上述六个段；各段只允许列出的字段，否则报 `invalid or unknown fields in configuration section <段名>`。
4. 布尔字段必须是 JSON `true`/`false`（不接受 0/1）；整数字段必须是整数（不接受布尔或小数）且不小于下限。
5. 金额字段接受有限的数字或十进制字符串（`budget_cny` 必须大于 0，单价可以为 0）；`image_detail` 只能是 `auto` / `low`。
6. 未列入布尔/整数/特殊规则的字段必须是非空字符串。
7. 路径字段与 `skills_dirs` 相对配置文件目录解析为绝对路径。
8. 所有校验在访问数据库或模型**之前**完成；错误通过 `parser.error` 报出（退出码 2）。
9. 配置不能保存 API key，也不能引用任意 Python 模块。
