# 维护约定

本分支为纯 CLI 形态，不引入 Web 框架、前端或工作流引擎。

- 入口：`backend/cli.py`（`keke` 命令），单 Agent 主链路在 `backend/orchestrator.py`
- 展示逻辑统一放 `backend/cli_display.py`，不要在 `cli.py` 内拼 ANSI
- 所有新增后端行为必须带不依赖真实 LLM/API 的单元测试
- 不恢复 `frontend/`、`ws_server.py`、`backend/workflow/` 或 FastAPI / uvicorn 依赖
- 详细约定见 `docs/编码规范.md`
