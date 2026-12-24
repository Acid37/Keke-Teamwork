"""Agent 定义存储——agents.json 的 CRUD 操作。"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import asdict
from pathlib import Path

from backend.types import AgentDefinition

logger = logging.getLogger(__name__)

# ─── 默认 Agent（首次运行时写入） ───

_DEFAULT_AGENTS: list[dict] = [
    {
        "agent_id": "main",
        "name": "通用助手",
        "role": "assistant",
        "system_prompt": "",  # filled dynamically by build_system_prompt
        "provider": None,
        "model": None,
        "temperature": 0.7,
        "tools": [
            "read_file", "write_file", "edit_file",
            "run_console", "grep_search", "find_files", "list_directory",
            "memory_search", "memory_note", "memory_reverify",
        ],
        "max_tool_rounds": 50,
        "max_context": None,
        "color": "#4a9eff",
        "description": "通用编程助手，拥有全部工具权限与记忆重验权",
        "permissions": None,  # None = 无额外限制（含记忆重验权，向后兼容）
    },
]


class AgentStore:
    """管理持久化在 agents.json 中的 Agent 定义。"""

    def __init__(self, data_dir: Path):
        self._data_dir = data_dir
        self._file = data_dir / "agents.json"
        self._agents: dict[str, AgentDefinition] = {}
        self._load()

    # ─── 公开接口 ───

    def list_agents(self) -> list[AgentDefinition]:
        return list(self._agents.values())

    def get_agent(self, agent_id: str) -> AgentDefinition | None:
        return self._agents.get(agent_id)

    def save_agent(self, definition: AgentDefinition) -> None:
        self._agents[definition.agent_id] = definition
        self._persist()
        logger.info("Agent saved: %s", definition.agent_id)

    def delete_agent(self, agent_id: str) -> bool:
        if agent_id not in self._agents:
            return False
        if agent_id == "main":
            raise ValueError("不能删除默认的 'main' Agent")
        del self._agents[agent_id]
        self._persist()
        logger.info("Agent 已删除: %s", agent_id)
        return True

    # ─── 内部方法 ───

    def _load(self) -> None:
        if self._file.exists():
            try:
                data = json.loads(self._file.read_text(encoding="utf-8"))
                for item in data:
                    agent = AgentDefinition.from_dict(item)
                    self._agents[agent.agent_id] = agent
                # 合并缺失的默认角色：只补齐缺失项，绝不覆盖用户已有的
                # 自定义定义（默认 roster 目前只有 main）。
                loaded_ids = set(self._agents)
                missing = [
                    item for item in _DEFAULT_AGENTS
                    if item["agent_id"] not in loaded_ids
                ]
                if missing:
                    for item in missing:
                        agent = AgentDefinition.from_dict(item)
                        self._agents[agent.agent_id] = agent
                    self._persist()
                    logger.info(
                        "Merged missing default agents: %s",
                        [m["agent_id"] for m in missing],
                    )
                # 渐进迁移：默认 main 角色补齐新增的基础设施工具，不改动用户自定义角色
                main_def = self._agents.get("main")
                default_tools = _DEFAULT_AGENTS[0]["tools"]
                if main_def is not None and any(t not in main_def.tools for t in default_tools):
                    for t in default_tools:
                        if t not in main_def.tools:
                            main_def.tools.append(t)
                    self._persist()
                    logger.info("Merged missing default tools into main agent")
                logger.info("Loaded %d agents from %s", len(self._agents), self._file)
            except Exception:
                logger.warning("加载 agents.json 失败，使用默认值", exc_info=True)
                self._write_defaults()
        else:
            self._write_defaults()

    def _write_defaults(self) -> None:
        for item in _DEFAULT_AGENTS:
            agent = AgentDefinition.from_dict(item)
            self._agents[agent.agent_id] = agent
        self._persist()
        logger.info("Created default agents.json with %d agents", len(self._agents))

    def _persist(self) -> None:
        """原子写入：临时文件 + os.replace。"""
        self._data_dir.mkdir(parents=True, exist_ok=True)
        data = [a.to_dict() for a in self._agents.values()]
        tmp_fd, tmp_path = tempfile.mkstemp(
            dir=str(self._data_dir), suffix=".tmp"
        )
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, str(self._file))
        except Exception:
            # Clean up temp file on failure
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
