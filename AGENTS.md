# 维护约定

本分支为纯 CLI 形态，不引入 Web 框架、前端、壁纸资源或工作流引擎。

- 入口：`backend/cli.py`（`keke` 命令），单 Agent 主链路在 `backend/orchestrator.py`
- 终端事件渲染由 `cli.py` 的 `_ConsoleBroadcast` / `_make_json_broadcast` 负责；基础展示原语放 `backend/cli_display.py`，不要在 `cli.py` 内直接 print 裸 LLM 文本
- `--json` 模式下 stdout 必须是纯净 JSON Lines，所有提示与日志走 stderr；新增事件同样要在 JSON 广播中可消费
- 命令审批：TTY 下询问 y/N，非 TTY 立即拒绝；`dangerous` 命令即使在 `--yolo` 下也需审批
- 所有新增后端行为必须带不依赖真实 LLM/API 的单元测试
- 不恢复 `frontend/`、`ws_server.py`、`backend/workflow/`、`backend/assets/` 或 FastAPI / uvicorn 依赖
- 详细约定见 `docs/编码规范.md`
