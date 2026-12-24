# Keke Teamwork (CLI-only)

本地单 Agent 编码助手：命令行下发任务，Agent 通过工具调用读写/搜索/执行本地代码，支持内部角色委派、命令风险分级与审批、文件变更暂存与回滚、会话持久化。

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
# 单次任务
keke "统计目录下的图片数量" --work-dir /path/to/project

# 跳过普通命令审批（高危命令仍需确认）
keke "修复 bug" --work-dir . --yolo

# 交互模式（连续任务）
keke

# 会话管理
keke --list-sessions
keke --list-sessions --json

# JSON Lines 事件流（供脚本 / 定时任务消费，stdout 仅输出事件）
keke "任务" --json

# 其他
keke --no-color          # 禁用彩色输出（非 TTY 自动禁用）
keke "任务" --verbose    # DEBUG 日志
keke --version
```

也可直接运行 `python -m backend.cli ...`。

交互模式支持 `/workdir <路径>`、`/yolo`、`/list`、`/help`，输入 `exit` 退出。

## 内置能力

- **工具**：`list_directory`、`find_files`、`grep_search`、`read_file`、`edit_file`、`write_file`、`run_console`、`delegate_agent`
- **编排**：`main` agent 直答，复杂任务通过 `delegate_agent` 内部委派给 researcher / coder 等角色，并支持并行研究
- **安全**：命令风险分级（read_only / normal / dangerous）、路径边界守卫、文件变更暂存与回滚、命令审批
- **模型**：OpenAI 兼容（含 DeepSeek）、可选 Anthropic / Gemini；按 Agent 定义解析模型与上下文上限
- **持久化**：会话、Agent 定义与配置保存在 `~/.keke-teamwork`

## 命令审批行为

| 环境 | 行为 |
|---|---|
| 交互终端（TTY） | 高风险/普通命令打印 `[风险等级] 命令`，等待 `y/N` 确认 |
| 非交互（管道 / `--json` / 定时任务） | 需审批的命令**立即拒绝**，不等待超时；`--json` 模式补发 `approval.resolved` 事件 |
| `--yolo` | 自动放行 `normal` 命令；`dangerous` 命令始终需要明确审批 |

## JSON Lines 模式

`--json` 下 stdout 每行一个合法 JSON 对象 `{"type": "...", "payload": {...}}`，初始化提示与日志一律走 stderr。主要事件：`agent.started`、`agent.text`、`agent.thinking`、`agent.completed`、`tool.call`、`files.changed`、`approval.request`、`approval.resolved`、`error`。

`--list-sessions --json` 直接输出会话数组，不需要配置 API Key。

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

## 测试

```bash
pip install -e ".[test]"
pytest -q
```

测试全部为确定性单元测试，不依赖真实 LLM/API 调用。
