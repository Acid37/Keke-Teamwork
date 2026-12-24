# Keke Teamwork (CLI-only)

一个本地单 Agent 编码助手：命令行下发任务，Agent 通过工具调用读写/搜索/执行本地代码，支持文件变更审查、命令审批、异常回滚与会话持久化。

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

# 跳过命令审批（谨慎）
keke "修复 bug" --work-dir . --yolo

# 交互模式（连续任务）
keke

# 会话管理
keke --list-sessions

# 调试
keke "任务" --verbose
```

也可直接运行 `python -m backend.cli ...`。

## 配置

环境变量覆盖（或写入 `~/.keke-teamwork/config.json`）：

| 变量 | 说明 |
|---|---|
| `CT_API_KEY` | LLM API Key |
| `CT_BASE_URL` | OpenAI 兼容 Base URL，如 `https://api.deepseek.com` |
| `CT_MODEL` | 默认模型 |

用户配置、会话、Agent 定义保存在 `~/.keke-teamwork`。

## 测试

```bash
pip install -e ".[test]"
pytest -q
```

测试全部为确定性单元测试，不依赖真实 LLM/API 调用。
