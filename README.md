# Keke Teamwork (CLI-only)

本地单 Agent 编码助手：命令行下发任务，Agent 通过工具调用读写/搜索/执行本地代码，支持命令风险分级、文件变更暂存与回滚、会话持久化。

> 本分支 `clean/cli-only` 由 2026-08 归档版清洗而来：已移除 Web UI、WebSocket 服务与 v0.4 工作流流水线，只保留单 Agent 主链路。`main` 分支保留原始归档状态。

## 环境要求

- Python 3.11+
- 一个可用的 LLM API Key（OpenAI 兼容接口，可选 Anthropic / Gemini）

## 安装

```bash
pip install -e .
```

可选 provider 与测试依赖：

```bash
pip install -e ".[all,test]"
```

## 用法

```bash
# 单次任务（默认当前工作目录）
keke "统计目录下的图片数量"
keke "修复 bug" -w /path/to/project

# 放行高危命令（默认拒绝）
keke "修复 bug" --yolo

# 交互模式（连续任务）
keke

# 列出会话
keke list
keke list --json

# headless 一次性执行（stdout 仅最终答案，产出清单与过程走 stderr）
keke -p "任务"

# JSON Lines 事件流（供脚本 / 定时任务消费，stdout 仅输出事件）
keke "任务" --json

# 调试 / 彩色开关（环境变量）
KEKE_VERBOSE=1 keke "任务"
KEKE_NO_COLOR=1 keke "任务"
keke --version
```

起始目录优先级：`-w` > 配置 `default_work_dir` > 当前目录。它只是相对路径基准与项目上下文扫描起点，不限制 Agent 访问范围——绝对路径和 `../` 均可自由访问。

也可直接运行 `python -m backend.cli ...`。

交互模式支持 `/workdir <路径>`、`/yolo`、`/list`、`/help`，输入 `exit` 退出。

## 内置能力

- **工具**：`list_directory`、`find_files`、`grep_search`、`read_file`、`edit_file`、`write_file`、`run_console`、`memory_search`、`memory_note`
- **编排**：单 `main` agent 直答，一条主链路完成所有任务
- **共享记忆**：跨任务事实库，按来源定信任、按角色控写入、带证据重验与追加式审计版本链，无需人工逐条确认
- **安全与产出**：命令风险分级（read_only / normal / dangerous）、`~/.keke-teamwork` 自保护目录、惰性产出账本（跨目录绝对路径清单与回滚）
- **模型**：OpenAI 兼容（含 DeepSeek）、可选 Anthropic / Gemini；按 Agent 定义解析模型与上下文上限
- **持久化**：会话、Agent 定义、配置与共享记忆保存在 `~/.keke-teamwork`

## 共享记忆

`~/.keke-teamwork/memory/journal.jsonl` 是追加式事件日志，既是记忆库也是审计。任务不靠显式续轮共享上下文，Agent 按需检索、用完写回：

| 来源 | 信任 | 行为 |
|---|---|---|
| `observed` 工具/产出账本直接观测 | 直接 `confirmed` | 任务结束自动提炼文件产出 |
| `derived` 独立任务重复观测同一结论 | 自动升为 `confirmed` | 同一 `subject + scope` 出现两个不同任务的相同观测 |
| `claimed` `memory_note` 写入 | `provisional` | 可查可用但不冒充事实，不覆盖已确认条目 |

冲突时新观测把旧条目标为 `superseded` 并保留版本链，不静默覆盖、不直接删除。系统提示词会按当前任务检索未过期的已确认记忆注入（默认最多 8 条、1500 字）；Agent 也可用 `memory_search` 查更多、`memory_note` 记录结论。

**重验**：已确认事实超过 24 小时未复核即不再默认注入，避免旧观测冒充现状。Agent 用 `memory_reverify` 附实际核查证据作出 `confirmed`（刷新时效）、`stale`（标待复核）或 `contradicted`（作废）结论；`memory_search(only_stale=true)` 可列出待重验条目。全部重验写入 journal 并保留证据。

**角色写入边界**：在 `agents.json` 的 `permissions` 中声明：

| 字段 | 作用 |
|---|---|
| `memory_write: none` | 只读角色，不能写记忆或重验 |
| `memory_write: claimed` | 仅可写 `provisional` 声称级记忆（显式声明权限时的默认） |
| `memory_write: observed` | 可用 `memory_reverify` 复核事实（`permissions` 为 `null` 的主 Agent 默认具备） |
| `memory_scopes: ["host:hk"]` | 限制可写入的 scope 前缀 |

记忆条目的 `author` 与 `source` 均绑定角色与任务，防止多 Agent 场景下猜测或自刷污染事实库。

## 命令风险策略

不中断等待人工确认，按命令风险与 Agent 风险预算直接放行或拒绝：

| 风险等级 | 默认行为 | `--yolo` |
|---|---|---|
| `read_only` | 放行 | 放行 |
| `normal` | 放行 | 放行 |
| `dangerous` | 拒绝 | 放行 |

Agent 可通过 `permissions.max_command_risk` 收紧预算（如 `read_only` 只允许只读命令）。

## JSON Lines 模式

`--json` 下 stdout 每行一个合法 JSON 对象 `{"type": "...", "payload": {...}}`，初始化提示与日志一律走 stderr。主要事件：`agent.started`、`agent.text`、`agent.thinking`、`agent.completed`、`tool.call`、`files.changed`、`error`。

`files.changed` 的 `files[]` 是本次任务的产出清单（`path` 为绝对路径，`action` 为 create / modify / delete），仅记录工具实际触及过的文件。

`keke list --json` 直接输出会话数组，不需要配置 API Key。

`-p` / `--print` 是 headless 模式：stdout 只给最终答复（可直接 `result=$(keke -p "任务")`），起始目录、产出清单与错误走 stderr；成功退出码 0、失败非 0。与 `--json` 互斥——需要机器解析完整事件流与结构化产出清单时用 `--json`，只要答案时用 `-p`。

## 配置

环境变量覆盖（或写入 `~/.keke-teamwork/config.json`）：

| 变量 | 说明 |
|---|---|
| `CT_PROVIDER` | 默认 provider |
| `CT_API_KEY` | LLM API Key |
| `CT_BASE_URL` | OpenAI 兼容 Base URL，如 `https://api.deepseek.com` |
| `CT_MODEL` | 默认模型 |
| `CT_TITLE_MODEL` | 会话标题模型 |
| `CT_CONSOLE_TIMEOUT` | 命令输出超时（秒） |
| `default_work_dir` | JSON 配置项：未传 `-w` 时的工作目录（支持 `~`） |
| `CT_WORK_DIR` | 覆盖默认工作目录 |
| `KEKE_NO_COLOR` | 设为 `1` 禁用彩色输出（非 TTY 自动禁用） |
| `KEKE_VERBOSE` | 设为 `1` 开启 DEBUG 日志 |

## 测试

```bash
pip install -e ".[test]"
pytest -q
```

测试全部为确定性单元测试，不依赖真实 LLM/API 调用。
